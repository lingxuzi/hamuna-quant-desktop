// Package accountmirror 维护一份 tracker 账号库的本地镜像, 用于中心的数据面鉴权。
//
// 为什么是镜像而不是每请求回调 tracker:
//   - 数据面是热路径 (每分钟数千次 /v1/*), 多一跳公网往返不可接受;
//   - tracker 一抖, 整个数据面跟着 401 —— 不能让它成为数据面的单点。
//
// 一致性: 每 sync 间隔拉一次全量。吊销的最坏延迟 = sync 间隔 (默认 60s)。
// 拉取失败时保留上一份好快照继续服务: 账号数据是单调的, 旧一分钟总比全挂强。
package accountmirror

import (
	"encoding/json"
	"log/slog"
	"net/http"
	"sync"
	"time"

	"github.com/hmcz/hquant-data-center/internal/account"
)

// Account 与 tracker 的账号结构逐字段对齐 (只取鉴权需要的部分)。
type Account struct {
	Username  string    `json:"username"`
	APIKey    string    `json:"api_key"`
	CreatedAt time.Time `json:"created_at"`
	Revoked   bool      `json:"revoked"`
}

type fileFormat struct {
	Accounts []*Account `json:"accounts"`
}

// Mirror 是只读快照, 并发安全。
type Mirror struct {
	mu     sync.RWMutex
	byKey  map[string]*Account
	byName map[string]*Account
	at     time.Time // 最后一次成功同步
}

func New() *Mirror {
	return &Mirror{byKey: map[string]*Account{}, byName: map[string]*Account{}}
}

// Len 供「账号面是否启用」判断 (与中心原 Store.Len 语义一致)。
func (m *Mirror) Len() int {
	m.mu.RLock()
	defer m.mu.RUnlock()
	return len(m.byName)
}

// VerifyKey 按 API Key 找账号名, 吊销视为无效。
func (m *Mirror) VerifyKey(key string) (string, bool) {
	if key == "" {
		return "", false
	}
	m.mu.RLock()
	defer m.mu.RUnlock()
	a := m.byKey[key]
	if a == nil || a.Revoked {
		return "", false
	}
	return a.Username, true
}

// List 返回脱敏副本 (管理面列表)。类型用 account.Account 以复用中心管理面。
func (m *Mirror) List() []account.Account {
	m.mu.RLock()
	defer m.mu.RUnlock()
	out := make([]account.Account, 0, len(m.byName))
	for _, a := range m.byName {
		out = append(out, account.Account{
			Username: a.Username, APIKey: MaskKey(a.APIKey),
			CreatedAt: a.CreatedAt, Revoked: a.Revoked,
		})
	}
	return out
}

// Revoke/Delete 只作用于本地镜像 —— 权威在 tracker, 下一次同步会覆盖。
// 保留它们是为了让既有管理面端点不 404; 真正的吊销要在 tracker 上做。
// ponytail: 镜像里的吊销最多维持 60s。需要即时吊销时, 把管理面端点改成回调
// tracker 的 /v1/admin/accounts/{name}/revoke。
func (m *Mirror) Revoke(username string, revoked bool) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	a := m.byName[username]
	if a == nil {
		return account.ErrNoAccount
	}
	a.Revoked = revoked
	return nil
}

func (m *Mirror) Delete(username string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	a := m.byName[username]
	if a == nil {
		return account.ErrNoAccount
	}
	delete(m.byName, username)
	delete(m.byKey, a.APIKey)
	return nil
}

// Replace 原子整体替换 (构建新 map 后换指针, 避免刷新过程中短暂为空)。
func (m *Mirror) Replace(items []*Account) {
	byKey := make(map[string]*Account, len(items))
	byName := make(map[string]*Account, len(items))
	for _, a := range items {
		if a == nil || a.Username == "" {
			continue
		}
		cp := *a
		byName[cp.Username] = &cp
		if cp.APIKey != "" {
			byKey[cp.APIKey] = &cp
		}
	}
	m.mu.Lock()
	m.byKey, m.byName = byKey, byName
	m.at = time.Now()
	m.mu.Unlock()
}

// Run 每 interval 从 tracker 拉一次全量账号镜像。
// Token 是 tracker 的运维令牌; URL 形如 http://<tracker>/v1/account/export。
func (m *Mirror) Run(url, token string, interval time.Duration, client *http.Client) {
	if url == "" {
		slog.Info("账号镜像未启用 (未配置 tracker 地址)")
		return
	}
	if client == nil {
		client = &http.Client{Timeout: 10 * time.Second}
	}
	fetch := func() {
		req, err := http.NewRequest(http.MethodGet, url, nil)
		if err != nil {
			return
		}
		if token != "" {
			req.Header.Set("Authorization", "Bearer "+token)
		}
		resp, err := client.Do(req)
		if err != nil {
			slog.Warn("账号镜像同步失败, 沿用上一份", "err", err)
			return
		}
		defer resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			slog.Warn("账号镜像同步被拒", "status", resp.StatusCode)
			return
		}
		var f fileFormat
		if err := json.NewDecoder(resp.Body).Decode(&f); err != nil {
			slog.Warn("账号镜像解析失败, 沿用上一份", "err", err)
			return
		}
		m.Replace(f.Accounts)
	}
	fetch()
	go func() {
		t := time.NewTicker(interval)
		defer t.Stop()
		for range t.C {
			fetch()
		}
	}()
}

// MaskKey 只露头尾。
func MaskKey(k string) string {
	if len(k) <= 10 {
		return "***"
	}
	return k[:6] + "…" + k[len(k)-4:]
}

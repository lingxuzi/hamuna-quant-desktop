package api

import (
	"crypto/sha256"
	"encoding/hex"
	"net"
	"net/http"
	"sort"
	"strings"
	"sync"
	"time"
)

// clientStats 记录「谁在拉数据」。只在 guard 通过后记一笔。
//
// 不存明文 key: 用 sha256 前 8 字节做指纹当 map 键。目的是「看出有几台机器在拉、
// 各自最后一次什么时候、累计多少请求」, 而不是还原凭证。
//
// ponytail: 纯内存, 重启清零。用户要的是运行期概览, 不需要历史曲线;
// 真要做持久化审计, 换 Store 落盘比加数据库便宜。
type clientStats struct {
	mu    sync.Mutex
	byKey map[string]*clientEntry
}

type clientEntry struct {
	Role      string // "admin" | "user"
	User      string // 全局 token 为 ""
	KeyMask   string // 脱敏凭证, 供页面展示
	LastIP    string
	Requests  int64
	FirstSeen time.Time
	LastSeen  time.Time
}

type clientItem struct {
	Role      string    `json:"role"`
	User      string    `json:"user"`
	KeyMask   string    `json:"key_mask"`
	LastIP    string    `json:"last_ip"`
	Requests  int64     `json:"requests"`
	FirstSeen time.Time `json:"first_seen"`
	LastSeen  time.Time `json:"last_seen"`
}

type clientsView struct {
	Active5m  int          `json:"active_5m"`
	SeenTotal int          `json:"seen_total"`
	Items     []clientItem `json:"items"`
}

func newClientStats() *clientStats {
	return &clientStats{byKey: map[string]*clientEntry{}}
}

func fingerprint(key string) string {
	sum := sha256.Sum256([]byte(key))
	return hex.EncodeToString(sum[:8])
}

// record 记一笔。ident 是 guard 已经解析出的身份, 免得再验一遍凭证。
func (s *clientStats) record(key, role, user, mask, ip string, now time.Time) {
	s.mu.Lock()
	defer s.mu.Unlock()
	id := fingerprint(key)
	e := s.byKey[id]
	if e == nil {
		e = &clientEntry{Role: role, User: user, KeyMask: mask, FirstSeen: now}
		s.byKey[id] = e
	}
	e.LastIP = ip
	e.Requests++
	e.LastSeen = now
}

// snapshot 返回最近 active 窗口内活跃的客户端, 按最后活跃倒序。
func (s *clientStats) snapshot(now time.Time, active time.Duration) clientsView {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := clientsView{SeenTotal: len(s.byKey)}
	cutoff := now.Add(-active)
	for _, e := range s.byKey {
		if e.LastSeen.Before(cutoff) {
			continue
		}
		out.Items = append(out.Items, clientItem{
			Role: e.Role, User: e.User, KeyMask: e.KeyMask, LastIP: e.LastIP,
			Requests: e.Requests, FirstSeen: e.FirstSeen, LastSeen: e.LastSeen,
		})
	}
	sort.Slice(out.Items, func(i, j int) bool {
		return out.Items[i].LastSeen.After(out.Items[j].LastSeen)
	})
	out.Active5m = len(out.Items)
	return out
}

// ── 限流 ────────────────────────────────────────────────────────────
//
// 滑动窗口计数, 按 IP。只保护登录/注册两个公开端点, 不需要通用限流中间件。
// ponytail: 单进程内存, 防暴力猜密码与批量注册足矣; 真要抗分布式爆破, 前置
// 网关或换持久化桶。

type rateLimiter struct {
	mu     sync.Mutex
	window time.Duration
	max    int
	hits   map[string][]time.Time
}

func newRateLimiter(window time.Duration, max int) *rateLimiter {
	return &rateLimiter{window: window, max: max, hits: map[string][]time.Time{}}
}

// allow 判断该 IP 此刻能否再试一次; 能则记一笔。
func (r *rateLimiter) allow(ip string, now time.Time) bool {
	r.mu.Lock()
	defer r.mu.Unlock()
	cutoff := now.Add(-r.window)
	list := r.hits[ip]
	// 丢弃窗口外的
	kept := list[:0]
	for _, t := range list {
		if t.After(cutoff) {
			kept = append(kept, t)
		}
	}
	if len(kept) >= r.max {
		r.hits[ip] = kept
		return false
	}
	r.hits[ip] = append(kept, now)
	return true
}

// reset 清空该 IP 的计数 (登录成功后调用)。
func (r *rateLimiter) reset(ip string) {
	r.mu.Lock()
	defer r.mu.Unlock()
	delete(r.hits, ip)
}

// clientIP 取请求来源 IP。只有来自回环/内网时才信 X-Forwarded-For (前面可能有
// 反代); 公网直连一律用 RemoteAddr, 否则任何人伪造 XFF 就能绕过限流。
func clientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		host = r.RemoteAddr
	}
	if host == "" || !isPrivateOrLoopback(host) {
		return host
	}
	if xff := r.Header.Get("X-Forwarded-For"); xff != "" {
		// 取最后一跳 (最靠近本服务的那个代理写进去的)
		parts := strings.Split(xff, ",")
		if last := strings.TrimSpace(parts[len(parts)-1]); last != "" {
			return last
		}
	}
	if xr := r.Header.Get("X-Real-IP"); xr != "" {
		return xr
	}
	return host
}

func isPrivateOrLoopback(host string) bool {
	ip := net.ParseIP(host)
	if ip == nil {
		return false
	}
	return ip.IsLoopback() || ip.IsPrivate()
}

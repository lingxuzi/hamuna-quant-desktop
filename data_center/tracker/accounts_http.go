// 账号与入网配置的 HTTP 面: 注册 / 登录 / 账号镜像导出。
//
// 登录返回的东西就是客户端启动所需的全部: api_key (数据面+心跳)、mesh 配置
// (入网)、以及当前候选节点 (登录时中心往往还没被看见)。
package main

import (
	"crypto/sha256"
	"encoding/json"
	"errors"
	"log/slog"
	"net"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"time"
)

// rateLimiter 是极简的按 IP 滑动窗口, 用于注册/登录防爆破。
// tracker 无状态, 限流器也只在内存 —— 重启清零可以接受 (攻击者也得跟着重启)。
type rateLimiter struct {
	mu     sync.Mutex
	hits   map[string][]time.Time
	window time.Duration
	limit  int
}

func newRateLimiter(window time.Duration, limit int) *rateLimiter {
	return &rateLimiter{hits: map[string][]time.Time{}, window: window, limit: limit}
}

func (l *rateLimiter) allow(ip string, now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	cut := now.Add(-l.window)
	kept := l.hits[ip][:0]
	for _, t := range l.hits[ip] {
		if t.After(cut) {
			kept = append(kept, t)
		}
	}
	if len(kept) >= l.limit {
		l.hits[ip] = kept
		return false
	}
	l.hits[ip] = append(kept, now)
	return true
}

func clientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}

type authIn struct {
	Username   string `json:"username"`
	Password   string `json:"password"`
	InviteCode string `json:"invite_code"`
}

// meshOut 是登录/注册响应里的入网参数, 字段名与客户端解析一一对应。
type meshOut struct {
	NetworkName   string   `json:"network_name"`
	NetworkSecret string   `json:"network_secret"`
	Peers         []string `json:"peers"`
	IPv4          string   `json:"ipv4"`
	MTU           int      `json:"mtu"`
}

type authOut struct {
	Username  string           `json:"username"`
	APIKey    string           `json:"api_key"`
	CreatedAt time.Time        `json:"created_at"`
	Mesh      *meshOut         `json:"mesh,omitempty"`
	Nodes     []map[string]any `json:"nodes,omitempty"`
}

// 网段地址空间: 10.144.1.2 – 10.144.1.255 给客户端 (254 个槽位)。
// 模数保持 254 与历史分配逐字节一致: 老客户端 (不带设备头) 重登后 IP 不变。
const (
	meshIPFirst = 2
	meshIPSlots = 254
)

// deviceHeader 是客户端上报的稳定设备标识 (data/device-id 的内容)。
// 带它就按「账号 + 设备」分地址, 同一账号的多台机器各拿一个; 不带则退回
// 纯 api_key 哈希 —— 老客户端的地址一个字节都不变。
const deviceHeader = "X-Device-Id"

// meshIP 算出客户端在 /16 内的地址。
//
// 为什么必须带设备: api_key 是账号级的, 同一账号在两台机器登录会哈希出同一个
// IP。两台机器同时进网段时, 它们的 /32 在路由表里互相打架 (同一个 IP 两条
// DIRECT), 回包只到其中一台, 表现为进程都在、ping 时通时断。设备标识来自
// 客户端本地持久化的随机 UUID, 一台机器一个。
//
// ponytail: 纯哈希, 没做冲突检测。同账号两台设备撞同一槽位的概率是 1/254;
// 真撞了再加盐重试, 现在不值得引入一张「谁占了哪个 IP」的状态表。
func meshIP(key, device string) string {
	seed := key
	if device != "" {
		// 加分隔符, 防止 ("ab","c") 与 ("a","bc") 撞到一起。
		seed = "hquant-mesh-ip\x00" + key + "\x00" + device
	}
	h := sha256.Sum256([]byte(seed))
	n := int(h[0])<<8 | int(h[1])
	return "10.144.1." + strconv.Itoa(meshIPFirst+n%meshIPSlots)
}

// deviceOf 取客户端上报的设备标识; 非法值 (过长/含控制字符) 视为未上报。
//
// 只允许 [A-Za-z0-9._-]: 它是客户端生成的 UUID, 收紧字符集后不会把任意
// 用户输入原样带进哈希/日志, 也挡住超长 header 撑爆内存的廉价攻击。
func deviceOf(r *http.Request) string {
	d := strings.TrimSpace(r.Header.Get(deviceHeader))
	if d == "" || len(d) > 64 {
		return ""
	}
	for _, c := range d {
		ok := c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '.' || c == '_' || c == '-'
		if !ok {
			return ""
		}
	}
	return d
}

// authResponse 组装登录/注册返回。mesh 未配置时不带 mesh 字段 (客户端回落到
// 「只从中心取数」), 与中心原 /v1/mesh/config 的 503 语义对齐。
func (s *server) authResponse(a Account, device string) authOut {
	out := authOut{Username: a.Username, APIKey: a.APIKey, CreatedAt: a.CreatedAt}
	if s.meshSecret != "" {
		peers := s.meshPeers
		if len(peers) == 0 {
			peers = []string{"tcp://127.0.0.1:12010"}
		}
		mtu := s.meshMTU
		if mtu <= 0 {
			mtu = 1380
		}
		out.Mesh = &meshOut{
			NetworkName:   s.networkName,
			NetworkSecret: s.meshSecret,
			Peers:         peers,
			IPv4:          meshIP(a.APIKey, device) + "/16",
			MTU:           mtu,
		}
	}
	out.Nodes = s.snapshotNodes()
	return out
}

// snapshotNodes 是 candidates 的精简版, 给「刚登录、还没心跳」的客户端一个起点。
func (s *server) snapshotNodes() []map[string]any {
	nodes := s.reg.candidates("", "", 50)
	out := make([]map[string]any, 0, len(nodes))
	for _, n := range nodes {
		out = append(out, nodeJSON(n))
	}
	return out
}

func (s *server) register(w http.ResponseWriter, r *http.Request) {
	if !s.allowReg {
		writeJSON(w, http.StatusForbidden, map[string]string{"error": "注册已关闭"})
		return
	}
	if !s.regLimit.allow(clientIP(r), time.Now()) {
		writeJSON(w, http.StatusTooManyRequests, map[string]string{"error": "注册过于频繁，请稍后再试"})
		return
	}
	var in authIn
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<10)).Decode(&in); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "请求体不是合法 JSON"})
		return
	}
	acct, err := s.accts.Register(in.Username, in.Password, in.InviteCode)
	if err != nil {
		code := http.StatusBadRequest
		switch {
		case errors.Is(err, errExists):
			code = http.StatusConflict
		case errors.Is(err, errInviteCode):
			code = http.StatusForbidden
		}
		writeJSON(w, code, map[string]string{"error": err.Error()})
		return
	}
	slog.Info("账号注册", "user", acct.Username, "ip", clientIP(r))
	writeJSON(w, http.StatusCreated, s.authResponse(acct, deviceOf(r)))
}

func (s *server) login(w http.ResponseWriter, r *http.Request) {
	if !s.loginLimit.allow(clientIP(r), time.Now()) {
		writeJSON(w, http.StatusTooManyRequests, map[string]string{"error": "尝试过于频繁，请稍后再试"})
		return
	}
	var in authIn
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<10)).Decode(&in); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "请求体不是合法 JSON"})
		return
	}
	acct, err := s.accts.Login(in.Username, in.Password)
	if err != nil {
		code := http.StatusUnauthorized
		if errors.Is(err, errRevoked) {
			code = http.StatusForbidden
		}
		writeJSON(w, code, map[string]string{"error": err.Error()})
		return
	}
	slog.Info("账号登录", "user", acct.Username, "ip", clientIP(r))
	writeJSON(w, http.StatusOK, s.authResponse(acct, deviceOf(r)))
}

// meshConfig 凭 api_key 换网段配置。登录响应里已带一份; 这个端点给
// 「已登录但 TUN 掉了 / 重装后 secrets.json 里还有 key」的自愈路径用。
// 不用登录: 客户端启动时没有密码, 只有落盘的 key。
func (s *server) meshConfig(w http.ResponseWriter, r *http.Request) {
	if s.meshSecret == "" {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "网段未配置"})
		return
	}
	key := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	name, ok := s.accts.VerifyKey(key)
	if !ok && !(s.token != "" && s.authed(r)) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "令牌无效"})
		return
	}
	if name == "" {
		name = key // 运维令牌没有对应账号, 用令牌本身派生地址
	}
	// 地址必须由 key 派生: 这里只有 key 没有密码; 设备头同理, 缺了退回纯 key 哈希。
	out := s.authResponse(Account{Username: name, APIKey: key}, deviceOf(r))
	if out.Mesh == nil {
		writeJSON(w, http.StatusServiceUnavailable, map[string]string{"error": "网段未配置"})
		return
	}
	writeJSON(w, http.StatusOK, out.Mesh)
}

// exportAccounts 给中心拉账号镜像用 (含 bcrypt 哈希), 只认运维令牌。
// 中心每 60s 同步一次, 本地校验 api_key —— tracker 挂了数据面照样能用。
func (s *server) exportAccounts(w http.ResponseWriter, r *http.Request) {
	if !s.authed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "令牌无效"})
		return
	}
	writeJSON(w, http.StatusOK, accountFile{Accounts: s.accts.Export()})
}

func nodeJSON(n *Node) map[string]any {
	return map[string]any{
		"node_id": n.ID, "ip": n.IP, "port": n.Port, "kind": n.Kind,
		"ds_caps": n.DS, "ago_s": int(time.Since(n.LastHb).Seconds()),
		"joined_at": n.Joined, "version": n.Version,
	}
}

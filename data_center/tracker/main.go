// 节点控制器 (tracker) —— 公网 VPS 上的一个独立小服务。
//
// 职责只有两件：
//  1. 收节点心跳，维护「哪个 (运营商, 地域) 桶里现在有哪些活节点」；
//  2. 回报候选列表，让客户端自己对候选发 HEAD / 测速选源。
//
// 刻意不做的事：
//   - 不记录节点持有哪个分区。客户端 HEAD 探测实时准确，tracker 维护一份
//     清单只会引入过期状态（P2P 方案 §3.3 的最大简化）。
//   - 不分发 manifest。manifest 由主节点生成，客户端直连主节点取；
//     tracker 转发只会让哈希信任链变长。
//   - 不存节点集合。节点集合是 3 分钟生命周期的易失状态，进程重启后靠心跳自愈。
//
// 唯一落盘的是账号库 (accounts.json): 客户端只配 tracker 地址, 注册/登录都在这,
// 也就不必先知道中心在哪 (中心在家宽后面, 公网不可达)。
//
// 部署：单二进制 + systemd，监听 :42100（EasyTier 协调器 42010 旁边开一个口）。
package main

import (
	"crypto/subtle"
	_ "embed"
	"encoding/json"
	"flag"
	"log/slog"
	"net"
	"net/http"
	"os"
	"sort"
	"strings"
	"sync"
	"time"
)

// NodeTTL: 心跳 60s 一次，连续 3 次未上报即淘汰（与方案 §3.3 一致）。
const NodeTTL = 3 * time.Minute

type Node struct {
	ID      string    `json:"node_id"`
	IP      string    `json:"ip"`
	Port    int       `json:"port"` // 节点做种端点端口 (桌面版是动态端口, 不能写死 3018)
	Kind    string    `json:"kind"` // "center" 走 /v1/files+令牌; "slave" 走 /api/node/files 免鉴权
	ISP     string    `json:"isp"`
	Region  string    `json:"region"`
	DS      []string  `json:"ds_caps"`
	Joined  string    `json:"joined_at"`
	LastHb  time.Time `json:"-"`
	Version string    `json:"version"`
}

// maxOffline: 监控台展示用的离线墓碑上限。心跳淘汰的节点挪进 offline 保留
// 最近心跳信息，超过这个数按最旧淘汰，进程内存不会被历史节点撑大。
const maxOffline = 200

type registry struct {
	mu      sync.RWMutex
	nodes   map[string]*Node
	offline map[string]*Node // 已超时淘汰的节点, 只给监控台看, 不参与候选
	now     func() time.Time
}

func newRegistry() *registry {
	return &registry{
		nodes:   map[string]*Node{},
		offline: map[string]*Node{},
		now:     func() time.Time { return time.Now() },
	}
}

// prune 清掉超时节点。调用方须持写锁。
// 淘汰的节点不是直接丢掉: 挪进 offline 墓碑, 监控台要区分「在线/离线」，
// 而候选取源只认 nodes。墓碑在下次心跳时清除。
func (r *registry) pruneLocked() {
	cut := r.now().Add(-NodeTTL)
	for id, n := range r.nodes {
		if n.LastHb.Before(cut) {
			r.offline[id] = n
			delete(r.nodes, id)
		}
	}
	// 一次 prune 可能同时淘汰多个节点, 所以要循环, 不是只删一个。
	for len(r.offline) > maxOffline {
		var oldestID string
		var oldest time.Time
		for id, n := range r.offline {
			if oldestID == "" || n.LastHb.Before(oldest) {
				oldestID, oldest = id, n.LastHb
			}
		}
		delete(r.offline, oldestID)
	}
}

// all 返回在线与离线节点快照（值拷贝，出锁后编码安全），最近心跳在前。
func (r *registry) all() (online, offline []Node) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.pruneLocked()
	online = make([]Node, 0, len(r.nodes))
	for _, n := range r.nodes {
		online = append(online, *n)
	}
	sort.Slice(online, func(i, j int) bool {
		if !online[i].LastHb.Equal(online[j].LastHb) {
			return online[i].LastHb.After(online[j].LastHb)
		}
		return online[i].ID < online[j].ID
	})
	offline = make([]Node, 0, len(r.offline))
	for _, n := range r.offline {
		offline = append(offline, *n)
	}
	sort.Slice(offline, func(i, j int) bool { return offline[i].LastHb.After(offline[j].LastHb) })
	return
}

func (r *registry) heartbeat(n *Node) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.pruneLocked()
	delete(r.offline, n.ID)
	old := r.nodes[n.ID]
	if old != nil {
		// 入网时间与版本是「首次上报即定」的元数据，后续心跳不能覆盖成空。
		n.Joined = old.Joined
		if n.Version == "" {
			n.Version = old.Version
		}
	}
	if n.Joined == "" {
		n.Joined = r.now().UTC().Format(time.RFC3339)
	}
	n.LastHb = r.now()
	r.nodes[n.ID] = n
}

// candidates 返回同桶活节点，最近心跳优先，最多 limit 个。
// isp/region 为空表示不限该维度。
func (r *registry) candidates(isp, region string, limit int) []*Node {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.pruneLocked()
	out := make([]*Node, 0, len(r.nodes))
	for _, n := range r.nodes {
		if isp != "" && !strings.EqualFold(n.ISP, isp) {
			continue
		}
		if region != "" && !strings.EqualFold(n.Region, region) {
			continue
		}
		out = append(out, n)
	}
	// 最近的在前；同刻按 ID 排，保证响应稳定（客户端缓存/对账友好）。
	sort.Slice(out, func(i, j int) bool {
		if !out[i].LastHb.Equal(out[j].LastHb) {
			return out[i].LastHb.After(out[j].LastHb)
		}
		return out[i].ID < out[j].ID
	})
	if len(out) > limit {
		out = out[:limit]
	}
	return out
}

func (r *registry) stats() (total int, buckets map[string]int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.pruneLocked()
	buckets = map[string]int{}
	for _, n := range r.nodes {
		buckets[n.ISP+"/"+n.Region]++
	}
	return len(r.nodes), buckets
}

// ── HTTP ──────────────────────────────────────────────────────────

type server struct {
	reg   *registry
	token string // 运维令牌 (统计/导出/迁移用)
	accts *accountStore
	// mesh 配置随登录一起下发 —— 客户端只配 tracker 地址, 入网参数只能从这里拿。
	networkName  string   // 网段名
	meshSecret   string   // 网段密钥
	meshPeers    []string // 初始 peer
	meshMTU      int
	allowReg     bool
	loginLimit   *rateLimiter
	regLimit     *rateLimiter
	consolePass  string // 监控台密码; 空 = 监控台禁用
	consoleLimit *rateLimiter
	llm          *llmStore // 默认 LLM 端点, 监控台可改
}

func (s *server) authed(r *http.Request) bool {
	if s.token == "" {
		return true
	}
	key := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	return subtle.ConstantTimeCompare([]byte(key), []byte(s.token)) == 1
}

// nodeAuthed 心跳/候选的鉴权: 运维令牌 或 有效账号 api_key。
//
// 账号库就在这里, 所以不再需要「中心签发 HMAC、tracker 无状态验签」那一层:
// 单一凭证 (api_key) 同时用于取候选和中心数据面, 少一张票、少一处过期时间。
func (s *server) nodeAuthed(r *http.Request) bool {
	if s.token == "" && s.accts.Len() == 0 {
		return true // 双空 = 内网自用
	}
	if s.token != "" && s.authed(r) {
		return true
	}
	key := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	_, ok := s.accts.VerifyKey(key)
	return ok
}

func envStr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

func splitCSV(s string) []string {
	var out []string
	for _, p := range strings.Split(s, ",") {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}

func writeJSON(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(v)
}

type heartbeatReq struct {
	NodeID  string   `json:"node_id"`
	IP      string   `json:"ip"`
	Port    int      `json:"port"`
	ISP     string   `json:"isp"`
	Region  string   `json:"region"`
	DSCaps  []string `json:"ds_caps"`
	Kind    string   `json:"kind"`
	Version string   `json:"version"`
}

func (s *server) heartbeat(w http.ResponseWriter, r *http.Request) {
	if !s.nodeAuthed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "令牌无效"})
		return
	}
	var req heartbeatReq
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8<<10)).Decode(&req); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "请求体不是合法 JSON"})
		return
	}
	if req.NodeID == "" {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "缺少 node_id"})
		return
	}
	ip := req.IP
	if ip == "" {
		// 客户端在 NAT 后面，回连地址取不到真实内网 IP；用链路源地址兜底。
		host, _, err := net.SplitHostPort(r.RemoteAddr)
		if err == nil {
			ip = host
		}
	}
	port := req.Port
	if port <= 0 || port > 65535 {
		port = 3018 // 老版本没上报端口, 按历史默认值兜底
	}
	kind := req.Kind
	switch kind {
	case "center", "slave":
	case "client":
		kind = "slave" // 老客户端报 client, 统一成 slave
	default:
		kind = "slave" // 缺省按从节点处理, 路径与鉴权都不同
	}
	s.reg.heartbeat(&Node{
		ID: req.NodeID, IP: ip, Port: port, Kind: kind, ISP: req.ISP, Region: req.Region,
		DS: req.DSCaps, Version: req.Version,
	})
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "ttl_s": int(NodeTTL.Seconds())})
}

func (s *server) candidates(w http.ResponseWriter, r *http.Request) {
	if !s.nodeAuthed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "令牌无效"})
		return
	}
	q := r.URL.Query()
	limit := 20
	if v := q.Get("limit"); v != "" {
		if n, err := json.Number(v).Int64(); err == nil && n > 0 && n <= 100 {
			limit = int(n)
		}
	}
	nodes := s.reg.candidates(q.Get("isp"), q.Get("region"), limit)
	// 只回客户端需要的字段：ID / IP / 数据集能力 / 上次心跳时刻。
	out := make([]map[string]any, 0, len(nodes))
	for _, n := range nodes {
		out = append(out, nodeJSON(n))
	}
	writeJSON(w, http.StatusOK, map[string]any{"nodes": out, "total": len(out)})
}

func (s *server) stats(w http.ResponseWriter, r *http.Request) {
	if !s.authed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "令牌无效"})
		return
	}
	total, buckets := s.reg.stats()
	writeJSON(w, http.StatusOK, map[string]any{
		"nodes": total, "buckets": buckets, "ttl_s": int(NodeTTL.Seconds()),
	})
}

// ── 运维监控台 ────────────────────────────────────────────────────
//
// 单文件 HTML (console.html) 内嵌进二进制, 只认监控台密码。鉴权方式:
//   - 浏览器首次访问 /console 输入密码, 校验通过后种 HttpOnly Cookie;
//   - 之后的 /console/api/* 只读 Cookie 或 Bearer 头 (密码本身)。
//
// 为何不用 Bearer 头: 浏览器手输地址时没法带自定义头, 而把 api_key 或密码
// 塞进前端存储比 HttpOnly Cookie 更容易泄漏。

//go:embed console.html
var consoleHTML []byte

const consoleCookie = "hq_tracker_ops"

// consoleLogin 校验监控台密码并种 Cookie。
func (s *server) consoleLogin(w http.ResponseWriter, r *http.Request) {
	if s.consolePass == "" {
		writeJSON(w, http.StatusServiceUnavailable,
			map[string]string{"error": "未配置监控台密码，监控台不可用"})
		return
	}
	if !s.consoleLimit.allow(clientIP(r), time.Now()) {
		writeJSON(w, http.StatusTooManyRequests, map[string]string{"error": "尝试过于频繁，请稍后再试"})
		return
	}
	var in struct {
		Password string `json:"password"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<10)).Decode(&in); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "请求体不是合法 JSON"})
		return
	}
	if subtle.ConstantTimeCompare([]byte(in.Password), []byte(s.consolePass)) != 1 {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "密码错误"})
		return
	}
	http.SetCookie(w, &http.Cookie{
		Name: consoleCookie, Value: s.consolePass, Path: "/console",
		HttpOnly: true, SameSite: http.SameSiteStrictMode,
		// 公网默认走 TLS 反代; 直接 http 调试时 Secure 会让 Cookie 不生效,
		// 所以按请求 TLS 状态决定。
		Secure: r.TLS != nil,
		MaxAge: 12 * 3600,
	})
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *server) consolePage(w http.ResponseWriter, r *http.Request) {
	if s.consolePass == "" {
		writeJSON(w, http.StatusServiceUnavailable,
			map[string]string{"error": "未配置监控台密码，监控台不可用"})
		return
	}
	// 页面本身不鉴权: 未登录时前端渲染密码框, 数据接口各自 401 拦截。
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(consoleHTML)
}

// consoleAuthed: 只认监控台密码 (Cookie 或 Bearer), 不认账号 api_key ——
// 账号能看到别人的节点和其余账号, 是越权。
func (s *server) consoleAuthed(r *http.Request) bool {
	if s.consolePass == "" {
		return false
	}
	if c, err := r.Cookie(consoleCookie); err == nil &&
		subtle.ConstantTimeCompare([]byte(c.Value), []byte(s.consolePass)) == 1 {
		return true
	}
	key := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	return subtle.ConstantTimeCompare([]byte(key), []byte(s.consolePass)) == 1
}

// consoleNodeJSON 在 nodeJSON 基础上补运营商/地域: 候选响应不需要它
// (查询时已按桶过滤), 监控台要在表格里显示。
func consoleNodeJSON(n *Node) map[string]any {
	m := nodeJSON(n)
	m["isp"], m["region"] = n.ISP, n.Region
	return m
}

// consoleNodes 在线/离线全量节点, 给监控台首屏。
func (s *server) consoleNodes(w http.ResponseWriter, r *http.Request) {
	if !s.consoleAuthed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "未授权"})
		return
	}
	online, offline := s.reg.all()
	on := make([]map[string]any, 0, len(online))
	for i := range online {
		on = append(on, consoleNodeJSON(&online[i]))
	}
	off := make([]map[string]any, 0, len(offline))
	for i := range offline {
		off = append(off, consoleNodeJSON(&offline[i]))
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"online": on, "offline": off,
		"ttl_s": int(NodeTTL.Seconds()),
		"now":   s.reg.now().UTC().Format(time.RFC3339),
	})
}

func (s *server) consoleUsers(w http.ResponseWriter, r *http.Request) {
	if !s.consoleAuthed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "未授权"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"users": s.accts.List()})
}

type revokeReq struct {
	Username string `json:"username"`
	Revoked  bool   `json:"revoked"`
}

func (s *server) consoleRevoke(w http.ResponseWriter, r *http.Request) {
	if !s.consoleAuthed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "未授权"})
		return
	}
	var in revokeReq
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<10)).Decode(&in); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "请求体不是合法 JSON"})
		return
	}
	if err := s.accts.SetRevoked(in.Username, in.Revoked); err != nil {
		writeJSON(w, http.StatusNotFound, map[string]string{"error": err.Error()})
		return
	}
	slog.Info("账号状态变更", "user", in.Username, "revoked", in.Revoked)
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func (s *server) healthz(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func main() {
	addr := flag.String("addr", ":42100", "监听地址")
	token := flag.String("token", os.Getenv("TRACKER_TOKEN"), "运维令牌；空=不启用")
	accounts := flag.String("accounts", os.Getenv("TRACKER_ACCOUNTS"),
		"账号文件路径; 空=内存态(重启清空, 仅联调)")
	consolePass := flag.String("console-password",
		envStr("TRACKER_CONSOLE_PASSWORD", "hmcz1234"), "监控台登录密码; 空=监控台禁用")
	noRegister := flag.Bool("no-register", os.Getenv("TRACKER_NO_REGISTER") == "1",
		"关闭注册端点 (已有账号不受影响)")
	meshSecret := flag.String("mesh-secret", os.Getenv("TRACKER_MESH_SECRET"),
		"EasyTier 网段密钥, 随登录下发; 空=不下发入网配置")
	meshName := flag.String("mesh-name", envStr("TRACKER_MESH_NAME", "HMCZ-MESH"), "网段名")
	meshPeers := flag.String("mesh-peers",
		envStr("TRACKER_MESH_PEERS", "tcp://116.62.181.59:12010"), "初始 peer, 逗号分隔")
	meshMTU := flag.Int("mesh-mtu", 1380, "网段 MTU")
	flag.Parse()

	slog.SetDefault(slog.New(slog.NewTextHandler(os.Stdout, &slog.HandlerOptions{Level: slog.LevelInfo})))

	accts, err := openAccounts(*accounts)
	if err != nil {
		// 账号库坏了不能静默降级成空库: 所有人会突然登不上, 却看不出原因。
		slog.Error("账号文件加载失败", "path", *accounts, "err", err)
		os.Exit(1)
	}
	llm, err := openLLMStore(*accounts)
	if err != nil {
		// 与账号库同理: llm.json 坏了不能静默当成「未配置」。
		slog.Error("默认 LLM 端点加载失败", "err", err)
		os.Exit(1)
	}
	s := &server{
		reg:          newRegistry(),
		token:        *token,
		accts:        accts,
		llm:          llm,
		networkName:  *meshName,
		meshSecret:   *meshSecret,
		meshPeers:    splitCSV(*meshPeers),
		meshMTU:      *meshMTU,
		allowReg:     !*noRegister,
		consolePass:  *consolePass,
		consoleLimit: newRateLimiter(5*time.Minute, 5),
		loginLimit:   newRateLimiter(5*time.Minute, 5),
		regLimit:     newRateLimiter(time.Hour, 5),
	}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/account/register", s.register)
	mux.HandleFunc("POST /v1/account/login", s.login)
	mux.HandleFunc("GET /v1/account/export", s.exportAccounts)
	mux.HandleFunc("GET /v1/mesh/config", s.meshConfig)
	mux.HandleFunc("POST /v1/node/heartbeat", s.heartbeat)
	mux.HandleFunc("GET /v1/candidates", s.candidates)
	mux.HandleFunc("GET /v1/stats", s.stats)
	mux.HandleFunc("GET /console", s.consolePage)
	mux.HandleFunc("POST /console/login", s.consoleLogin)
	mux.HandleFunc("GET /console/nodes", s.consoleNodes)
	mux.HandleFunc("GET /console/users", s.consoleUsers)
	mux.HandleFunc("POST /console/users/revoke", s.consoleRevoke)
	mux.HandleFunc("GET /console/llm", s.consoleLLM)
	mux.HandleFunc("POST /console/llm", s.consoleLLM)
	mux.HandleFunc("GET /v1/llm/default", s.llmDefault)
	mux.HandleFunc("GET /healthz", s.healthz)

	slog.Info("tracker 启动", "addr", *addr,
		"运维令牌", *token != "", "监控台", *consolePass != "", "账号库", *accounts != "",
		"账号数", accts.Len(), "注册", !*noRegister,
		"网段下发", *meshSecret != "")
	srv := &http.Server{
		Addr:              *addr,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      15 * time.Second,
	}
	if err := srv.ListenAndServe(); err != nil {
		slog.Error("tracker 退出", "err", err)
		os.Exit(1)
	}
}

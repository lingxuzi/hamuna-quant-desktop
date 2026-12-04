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

type registry struct {
	mu    sync.RWMutex
	nodes map[string]*Node
	now   func() time.Time
}

func newRegistry() *registry {
	return &registry{nodes: map[string]*Node{}, now: func() time.Time { return time.Now() }}
}

// prune 清掉超时节点。调用方须持写锁。
func (r *registry) pruneLocked() {
	cut := r.now().Add(-NodeTTL)
	for id, n := range r.nodes {
		if n.LastHb.Before(cut) {
			delete(r.nodes, id)
		}
	}
}

func (r *registry) heartbeat(n *Node) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.pruneLocked()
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
	networkName string   // 网段名
	meshSecret  string   // 网段密钥
	meshPeers   []string // 初始 peer
	meshMTU     int
	allowReg    bool
	inviteCode  string
	loginLimit  *rateLimiter
	regLimit    *rateLimiter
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

func (s *server) healthz(w http.ResponseWriter, r *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

func main() {
	addr := flag.String("addr", ":42100", "监听地址")
	token := flag.String("token", os.Getenv("TRACKER_TOKEN"), "运维令牌；空=不启用")
	accounts := flag.String("accounts", os.Getenv("TRACKER_ACCOUNTS"),
		"账号文件路径; 空=内存态(重启清空, 仅联调)")
	inviteCode := flag.String("invite-code", os.Getenv("TRACKER_INVITE_CODE"),
		"注册邀请码; 空=开放注册")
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
	accts.InviteCode = *inviteCode

	s := &server{
		reg:         newRegistry(),
		token:       *token,
		accts:       accts,
		networkName: *meshName,
		meshSecret:  *meshSecret,
		meshPeers:   splitCSV(*meshPeers),
		meshMTU:     *meshMTU,
		allowReg:    !*noRegister,
		inviteCode:  *inviteCode,
		loginLimit:  newRateLimiter(5*time.Minute, 5),
		regLimit:    newRateLimiter(time.Hour, 5),
	}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/account/register", s.register)
	mux.HandleFunc("POST /v1/account/login", s.login)
	mux.HandleFunc("GET /v1/account/export", s.exportAccounts)
	mux.HandleFunc("GET /v1/mesh/config", s.meshConfig)
	mux.HandleFunc("POST /v1/node/heartbeat", s.heartbeat)
	mux.HandleFunc("GET /v1/candidates", s.candidates)
	mux.HandleFunc("GET /v1/stats", s.stats)
	mux.HandleFunc("GET /healthz", s.healthz)

	slog.Info("tracker 启动", "addr", *addr,
		"运维令牌", *token != "", "账号库", *accounts != "",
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

package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func newTestServer(token string) (*server, *time.Time) {
	reg := newRegistry()
	now := time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC)
	reg.now = func() time.Time { return now }
	accts, err := openAccounts("") // 内存态
	if err != nil {
		panic(err)
	}
	return &server{
		reg: reg, token: token, accts: accts, allowReg: true,
		loginLimit: newRateLimiter(time.Minute, 100),
		regLimit:   newRateLimiter(time.Minute, 100),
	}, &now
}

func hb(t *testing.T, s *server, body map[string]any) *httptest.ResponseRecorder {
	t.Helper()
	b, _ := json.Marshal(body)
	r := httptest.NewRequest("POST", "/v1/node/heartbeat", bytes.NewReader(b))
	w := httptest.NewRecorder()
	s.heartbeat(w, r)
	return w
}

func TestHeartbeatThenCandidate(t *testing.T) {
	s, _ := newTestServer("")
	if w := hb(t, s, map[string]any{
		"node_id": "n1", "ip": "10.126.1.5", "isp": "联通", "region": "北方",
		"ds_caps": []string{"minute"},
	}); w.Code != 200 {
		t.Fatalf("心跳应 200, 实际 %d (%s)", w.Code, w.Body)
	}

	w := httptest.NewRecorder()
	s.candidates(w, httptest.NewRequest("GET", "/v1/candidates?isp=联通&region=北方", nil))
	var resp struct {
		Nodes []map[string]any `json:"nodes"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	if len(resp.Nodes) != 1 || resp.Nodes[0]["node_id"] != "n1" {
		t.Fatalf("应命中 n1: %s", w.Body)
	}
}

func TestCandidateBucketIsolation(t *testing.T) {
	s, _ := newTestServer("")
	hb(t, s, map[string]any{"node_id": "bg", "isp": "联通", "region": "北方", "ip": "1.1.1.1"})
	hb(t, s, map[string]any{"node_id": "bg2", "isp": "联通", "region": "南方", "ip": "2.2.2.2"})

	w := httptest.NewRecorder()
	s.candidates(w, httptest.NewRequest("GET", "/v1/candidates?isp=联通&region=北方", nil))
	if !bytes.Contains(w.Body.Bytes(), []byte(`"bg"`)) ||
		bytes.Contains(w.Body.Bytes(), []byte(`"bg2"`)) {
		t.Fatalf("只应命中同地域: %s", w.Body)
	}

	// isp 留空 = 该维度不限
	w = httptest.NewRecorder()
	s.candidates(w, httptest.NewRequest("GET", "/v1/candidates?region=北方", nil))
	if !bytes.Contains(w.Body.Bytes(), []byte(`"bg"`)) {
		t.Fatalf("isp 空应不限运营商: %s", w.Body)
	}
}

func TestNodeExpiresAfterTTL(t *testing.T) {
	s, now := newTestServer("")
	hb(t, s, map[string]any{"node_id": "n1", "isp": "a", "region": "b"})

	*now = now.Add(NodeTTL - time.Second)
	w := httptest.NewRecorder()
	s.candidates(w, httptest.NewRequest("GET", "/v1/candidates", nil))
	if !bytes.Contains(w.Body.Bytes(), []byte(`"n1"`)) {
		t.Fatalf("TTL 内应存活: %s", w.Body)
	}

	*now = now.Add(2 * time.Second)
	w = httptest.NewRecorder()
	s.candidates(w, httptest.NewRequest("GET", "/v1/candidates", nil))
	if bytes.Contains(w.Body.Bytes(), []byte(`"n1"`)) {
		t.Fatalf("超过 TTL 应淘汰: %s", w.Body)
	}
}

func TestHeartbeatKeepsJoinedAndVersion(t *testing.T) {
	s, _ := newTestServer("")
	hb(t, s, map[string]any{"node_id": "n1", "version": "2.4.5"})
	first := s.reg.nodes["n1"].Joined
	hb(t, s, map[string]any{"node_id": "n1", "isp": "联通"})
	n := s.reg.nodes["n1"]
	if n.Joined != first {
		t.Fatalf("入网时间不该被后续心跳改写: %q != %q", n.Joined, first)
	}
	if n.Version != "2.4.5" {
		t.Fatalf("版本不该被空值覆盖: %q", n.Version)
	}
}

func TestAuthRequired(t *testing.T) {
	s, _ := newTestServer("sekret")
	w := hb(t, s, map[string]any{"node_id": "n1"})
	if w.Code != 401 {
		t.Fatalf("无令牌应 401, 实际 %d", w.Code)
	}

	r := httptest.NewRequest("GET", "/v1/candidates", nil)
	r.Header.Set("Authorization", "Bearer sekret")
	w = httptest.NewRecorder()
	s.candidates(w, r)
	if w.Code != 200 {
		t.Fatalf("正确令牌应 200, 实际 %d", w.Code)
	}
}

func TestRejectsBadBodyAndMissingID(t *testing.T) {
	s, _ := newTestServer("")
	r := httptest.NewRequest("POST", "/v1/node/heartbeat", bytes.NewReader([]byte("not json")))
	w := httptest.NewRecorder()
	s.heartbeat(w, r)
	if w.Code != 400 {
		t.Fatalf("非法 JSON 应 400, 实际 %d", w.Code)
	}

	if w := hb(t, s, map[string]any{"isp": "x"}); w.Code != 400 {
		t.Fatalf("缺 node_id 应 400, 实际 %d", w.Code)
	}
}

// 心跳里的端口要原样回传: 桌面版是动态端口, 客户端按这个值连做种端点。
func TestPortRoundTripAndDefault(t *testing.T) {
	s, _ := newTestServer("")
	hb(t, s, map[string]any{"node_id": "p1", "ip": "10.144.1.5", "port": 3042})
	hb(t, s, map[string]any{"node_id": "p2", "ip": "10.144.1.6"}) // 老版本不上报

	w := httptest.NewRecorder()
	s.candidates(w, httptest.NewRequest("GET", "/v1/candidates", nil))
	var resp struct {
		Nodes []map[string]any `json:"nodes"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	got := map[string]float64{}
	for _, n := range resp.Nodes {
		got[n["node_id"].(string)] = n["port"].(float64)
	}
	if got["p1"] != 3042 {
		t.Fatalf("p1 端口应 3042, 实际 %v", got["p1"])
	}
	if got["p2"] != 3018 {
		t.Fatalf("未上报端口应兜底 3018, 实际 %v", got["p2"])
	}
}

// ── 账号与鉴权 (原 HMAC 方案已废弃: 账号库搬到 tracker, 单一 api_key) ───

func registerProbe(t *testing.T, s *server, user string) string {
	t.Helper()
	b, _ := json.Marshal(map[string]any{"username": user, "password": "secret123"})
	w := httptest.NewRecorder()
	s.register(w, httptest.NewRequest("POST", "/v1/account/register", bytes.NewReader(b)))
	if w.Code != 201 {
		t.Fatalf("注册应 201, 实际 %d (%s)", w.Code, w.Body)
	}
	var out authOut
	if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil {
		t.Fatal(err)
	}
	return out.APIKey
}

func TestRegisterReturnsKeyAndMesh(t *testing.T) {
	s, _ := newTestServer("")
	s.meshSecret = "net-secret"
	s.networkName = "HMCZ-MESH"
	s.meshMTU = 1380
	key := registerProbe(t, s, "alice")
	if !strings.HasPrefix(key, "hqc_") {
		t.Fatalf("api_key 前缀不对: %s", key)
	}
	b, _ := json.Marshal(map[string]any{"username": "bob", "password": "secret123"})
	w := httptest.NewRecorder()
	s.register(w, httptest.NewRequest("POST", "/v1/account/register", bytes.NewReader(b)))
	var out authOut
	_ = json.Unmarshal(w.Body.Bytes(), &out)
	if out.Mesh == nil {
		t.Fatal("配置了网段密钥就必须下发入网配置")
	}
	if out.Mesh.NetworkSecret != "net-secret" || out.Mesh.NetworkName != "HMCZ-MESH" {
		t.Fatalf("mesh 字段不对: %+v", out.Mesh)
	}
	if !strings.HasSuffix(out.Mesh.IPv4, "/16") {
		t.Fatalf("应下发 /16 地址: %s", out.Mesh.IPv4)
	}
	if out.Mesh.IPv4 != meshIP(out.APIKey)+"/16" {
		t.Fatalf("IP 应由 api_key 哈希得到: %s", out.Mesh.IPv4)
	}
}

func TestNoMeshSecretOmitsMesh(t *testing.T) {
	s, _ := newTestServer("")
	registerProbe(t, s, "carol")
	b, _ := json.Marshal(map[string]any{"username": "dave", "password": "secret123"})
	w := httptest.NewRecorder()
	s.register(w, httptest.NewRequest("POST", "/v1/account/register", bytes.NewReader(b)))
	var out authOut
	_ = json.Unmarshal(w.Body.Bytes(), &out)
	if out.Mesh != nil {
		t.Fatalf("未配置网段密钥不该下发 mesh: %+v", out.Mesh)
	}
}

func TestLoginReturnsSameKey(t *testing.T) {
	s, _ := newTestServer("")
	key := registerProbe(t, s, "erin")
	b, _ := json.Marshal(map[string]any{"username": "erin", "password": "secret123"})
	w := httptest.NewRecorder()
	s.login(w, httptest.NewRequest("POST", "/v1/account/login", bytes.NewReader(b)))
	if w.Code != 200 {
		t.Fatalf("登录应 200, 实际 %d (%s)", w.Code, w.Body)
	}
	var out authOut
	_ = json.Unmarshal(w.Body.Bytes(), &out)
	if out.APIKey != key {
		t.Fatal("登录必须返回同一把 key, 否则老客户端凭证作废")
	}
}

func TestLoginWrongPassword401(t *testing.T) {
	s, _ := newTestServer("")
	registerProbe(t, s, "frank")
	b, _ := json.Marshal(map[string]any{"username": "frank", "password": "wrong"})
	w := httptest.NewRecorder()
	s.login(w, httptest.NewRequest("POST", "/v1/account/login", bytes.NewReader(b)))
	if w.Code != 401 {
		t.Fatalf("密码错应 401, 实际 %d", w.Code)
	}
}

func TestHeartbeatRequiresAccountOrOpsToken(t *testing.T) {
	s, _ := newTestServer("")
	key := registerProbe(t, s, "grace")
	// 无票 → 401
	if w := hb(t, s, map[string]any{"node_id": "n", "ip": "10.144.1.5"}); w.Code != 401 {
		t.Fatalf("有账号库时应要求凭证, 实际 %d", w.Code)
	}
	// 账号 key → 200
	b, _ := json.Marshal(map[string]any{"node_id": "n", "ip": "10.144.1.5"})
	r := httptest.NewRequest("POST", "/v1/node/heartbeat", bytes.NewReader(b))
	r.Header.Set("Authorization", "Bearer "+key)
	w := httptest.NewRecorder()
	s.heartbeat(w, r)
	if w.Code != 200 {
		t.Fatalf("账号 key 应放行, 实际 %d (%s)", w.Code, w.Body)
	}
	// 假 key → 401
	r = httptest.NewRequest("POST", "/v1/node/heartbeat", bytes.NewReader(b))
	r.Header.Set("Authorization", "Bearer hqc_bogus")
	w = httptest.NewRecorder()
	s.heartbeat(w, r)
	if w.Code != 401 {
		t.Fatalf("假 key 应 401, 实际 %d", w.Code)
	}
}

func TestLegacyClientKindNormalizedToSlave(t *testing.T) {
	s, _ := newTestServer("")
	hb(t, s, map[string]any{"node_id": "old", "ip": "10.144.1.9", "kind": "client"})
	N := s.reg.nodes["old"]
	if N == nil || N.Kind != "slave" {
		t.Fatalf("老客户端报 client 应归一成 slave: %+v", N)
	}
}

func TestKindRoundTripAndDefault(t *testing.T) {
	s, _ := newTestServer("")
	hb(t, s, map[string]any{"node_id": "c", "ip": "10.144.1.5", "kind": "center"})
	hb(t, s, map[string]any{"node_id": "u", "ip": "10.144.1.6"}) // 缺省

	w := httptest.NewRecorder()
	s.candidates(w, httptest.NewRequest("GET", "/v1/candidates", nil))
	var resp struct {
		Nodes []map[string]any `json:"nodes"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	kinds := map[string]string{}
	for _, n := range resp.Nodes {
		kinds[n["node_id"].(string)] = n["kind"].(string)
	}
	if kinds["c"] != "center" {
		t.Fatalf("center 应原样带回: %v", kinds)
	}
	if kinds["u"] != "slave" {
		t.Fatalf("缺省应为 slave: %v", kinds)
	}
}

func TestMeshConfigByAPIKey(t *testing.T) {
	s, _ := newTestServer("ops")
	s.meshSecret = "s3cret"
	s.meshPeers = []string{"tcp://1.2.3.4:12010"}
	acct, _ := s.accts.Register("alice", "secret123", "")
	get := func(bearer string) *httptest.ResponseRecorder {
		req := httptest.NewRequest("GET", "/v1/mesh/config", nil)
		if bearer != "" {
			req.Header.Set("Authorization", "Bearer "+bearer)
		}
		rr := httptest.NewRecorder()
		s.meshConfig(rr, req)
		return rr
	}
	if rr := get(acct.APIKey); rr.Code != 200 {
		t.Fatalf("账号 key 应换到配置: %d %s", rr.Code, rr.Body)
	} else if !strings.Contains(rr.Body.String(), `"ipv4":"10.144.1.`) {
		t.Fatalf("缺 ipv4: %s", rr.Body)
	}
	if rr := get(""); rr.Code != http.StatusUnauthorized {
		t.Fatalf("无凭证应 401, got %d", rr.Code)
	}
	if rr := get("hqc_bad"); rr.Code != http.StatusUnauthorized {
		t.Fatalf("假 key 应 401, got %d", rr.Code)
	}
	s.meshSecret = ""
	if rr := get(acct.APIKey); rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("未配网段应 503, got %d", rr.Code)
	}
}

func TestMigrateFromCenterFile(t *testing.T) {
	src := filepath.Join(t.TempDir(), "center.json")
	body := `{"accounts":[{"username":"old1","password_hash":"$2a$10$xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx","api_key":"hqc_old1","created_at":"2026-01-01T00:00:00Z","revoked":false}]}`
	if err := os.WriteFile(src, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	dst := filepath.Join(t.TempDir(), "accounts.json")
	t.Setenv("TRACKER_MIGRATE_FROM", src)
	st, err := openAccounts(dst)
	if err != nil {
		t.Fatal(err)
	}
	if name, ok := st.VerifyKey("hqc_old1"); !ok || name != "old1" {
		t.Fatalf("迁移后 key 应可用: %q %v", name, ok)
	}
	if _, err := os.Stat(dst); err != nil {
		t.Fatalf("迁移后应落盘: %v", err)
	}
	// 再次打开不得重复导入/覆盖
	st2, err := openAccounts(dst)
	if err != nil {
		t.Fatal(err)
	}
	if st2.Len() != 1 {
		t.Fatalf("重复打开后账号数 = %d, want 1", st2.Len())
	}
}

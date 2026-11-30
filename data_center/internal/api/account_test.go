package api

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"testing"
	"time"

	"github.com/hmcz/hquant-data-center/internal/account"
	"github.com/hmcz/hquant-data-center/internal/snapshot"
)

func newAccountServer(t *testing.T, token string) (*Server, *account.Store) {
	t.Helper()
	st, err := account.Open(filepath.Join(t.TempDir(), "acc.json"))
	if err != nil {
		t.Fatalf("account.Open: %v", err)
	}
	s := New(snapshot.NewTestSnapshot(nil, 0), "", Options{Token: token, Accounts: st})
	return s, st
}

func postJSON(t *testing.T, h http.Handler, path string, body any, bearer string) *httptest.ResponseRecorder {
	t.Helper()
	var buf bytes.Buffer
	if body != nil {
		if err := json.NewEncoder(&buf).Encode(body); err != nil {
			t.Fatal(err)
		}
	}
	req := httptest.NewRequest("POST", path, &buf)
	req.Header.Set("Content-Type", "application/json")
	if bearer != "" {
		req.Header.Set("Authorization", "Bearer "+bearer)
	}
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	return w
}

func TestRegisterThenLoginThenFetchWithKey(t *testing.T) {
	s, _ := newAccountServer(t, "root-token")
	h := s.Handler()

	w := postJSON(t, h, "/v1/account/register", map[string]string{
		"username": "alice", "password": "secret123",
	}, "")
	if w.Code != http.StatusCreated {
		t.Fatalf("register = %d: %s", w.Code, w.Body.String())
	}
	var reg accountOut
	if err := json.Unmarshal(w.Body.Bytes(), &reg); err != nil {
		t.Fatal(err)
	}
	if reg.APIKey == "" || reg.Username != "alice" {
		t.Fatalf("register 返回不对: %+v", reg)
	}

	// 登录拿同一把 key
	w = postJSON(t, h, "/v1/account/login", map[string]string{
		"username": "alice", "password": "secret123",
	}, "")
	if w.Code != http.StatusOK {
		t.Fatalf("login = %d: %s", w.Code, w.Body.String())
	}
	var li accountOut
	_ = json.Unmarshal(w.Body.Bytes(), &li)
	if li.APIKey != reg.APIKey {
		t.Fatalf("login key 与注册不一致")
	}

	// 用账号 key 拉数据面 —— 应通过 (不是 401)
	req := httptest.NewRequest("GET", "/v1/partitions?dataset=daily", nil)
	req.Header.Set("Authorization", "Bearer "+li.APIKey)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code == http.StatusUnauthorized {
		t.Fatalf("账号 key 拉数据被拒: %s", rec.Body.String())
	}

	// 账号 key 访问管理面 —— 应 403
	req = httptest.NewRequest("GET", "/v1/admin/accounts", nil)
	req.Header.Set("Authorization", "Bearer "+li.APIKey)
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("账号 key 访问管理面 = %d, want 403", rec.Code)
	}

	// 全局 token 访问管理面 —— 200
	req = httptest.NewRequest("GET", "/v1/admin/accounts", nil)
	req.Header.Set("Authorization", "Bearer root-token")
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("管理员访问管理面 = %d: %s", rec.Code, rec.Body.String())
	}
	var list struct {
		Total int `json:"total"`
		Items []struct {
			APIKey string `json:"api_key"`
		} `json:"items"`
	}
	_ = json.Unmarshal(rec.Body.Bytes(), &list)
	if list.Total != 1 {
		t.Fatalf("账号列表 total = %d", list.Total)
	}
	if list.Items[0].APIKey == li.APIKey {
		t.Fatal("管理面泄露明文 key")
	}
}

func TestLoginWrongPassword401AndRateLimit429(t *testing.T) {
	s, st := newAccountServer(t, "")
	if _, err := st.Register("bob", "secret123", ""); err != nil {
		t.Fatal(err)
	}
	h := s.Handler()
	// 5 次错密码 → 401; 第 6 次被限流 → 429
	for i := 0; i < 5; i++ {
		w := postJSON(t, h, "/v1/account/login", map[string]string{
			"username": "bob", "password": "wrong",
		}, "")
		if w.Code != http.StatusUnauthorized {
			t.Fatalf("第 %d 次错密码 = %d, want 401", i+1, w.Code)
		}
	}
	w := postJSON(t, h, "/v1/account/login", map[string]string{
		"username": "bob", "password": "wrong",
	}, "")
	if w.Code != http.StatusTooManyRequests {
		t.Fatalf("超限登录 = %d, want 429", w.Code)
	}
}

func TestLoginSuccessResetsRateLimit(t *testing.T) {
	s, st := newAccountServer(t, "")
	if _, err := st.Register("carl", "secret123", ""); err != nil {
		t.Fatal(err)
	}
	h := s.Handler()
	for i := 0; i < 4; i++ {
		postJSON(t, h, "/v1/account/login", map[string]string{"username": "carl", "password": "x"}, "")
	}
	// 第 5 次正确 → 200, 并清零
	w := postJSON(t, h, "/v1/account/login", map[string]string{"username": "carl", "password": "secret123"}, "")
	if w.Code != http.StatusOK {
		t.Fatalf("登录 = %d: %s", w.Code, w.Body.String())
	}
	// 清零后还能继续试, 不是 429
	w = postJSON(t, h, "/v1/account/login", map[string]string{"username": "carl", "password": "x"}, "")
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("成功登录后应重置计数, got %d", w.Code)
	}
}

func TestAccountsDisabledReturns503(t *testing.T) {
	s := New(snapshot.NewTestSnapshot(nil, 0), "", Options{}) // Accounts=nil
	h := s.Handler()
	w := postJSON(t, h, "/v1/account/register", map[string]string{"username": "x", "password": "yyyyyy"}, "")
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("账号关闭时注册 = %d, want 503", w.Code)
	}
}

func TestRevokeViaAdminBlocksKey(t *testing.T) {
	s, st := newAccountServer(t, "root-token")
	h := s.Handler()
	acct, _ := st.Register("dora", "secret123", "")

	w := postJSON(t, h, "/v1/admin/accounts/dora/revoke", nil, "root-token")
	if w.Code != http.StatusOK {
		t.Fatalf("revoke = %d: %s", w.Code, w.Body.String())
	}
	// 吊销后 key 拉数 → 401
	req := httptest.NewRequest("GET", "/v1/partitions?dataset=daily", nil)
	req.Header.Set("Authorization", "Bearer "+acct.APIKey)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("吊销后 key = %d, want 401", rec.Code)
	}
	// 不存在账号 → 404
	w = postJSON(t, h, "/v1/admin/accounts/ghost/revoke", nil, "root-token")
	if w.Code != http.StatusNotFound {
		t.Fatalf("吊销不存在账号 = %d, want 404", w.Code)
	}
}

func TestConsolePageAndSummary(t *testing.T) {
	s, st := newAccountServer(t, "root-token")
	if _, err := st.Register("erin", "secret123", ""); err != nil {
		t.Fatal(err)
	}
	h := s.Handler()

	// 页面公开, 是 text/html
	req := httptest.NewRequest("GET", "/console", nil)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("/console = %d", rec.Code)
	}
	if ct := rec.Header().Get("Content-Type"); ct == "" || ct[:9] != "text/html" {
		t.Fatalf("/console Content-Type = %q", ct)
	}

	// summary 未带 token → 401
	req = httptest.NewRequest("GET", "/v1/console/summary", nil)
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("summary 无 token = %d", rec.Code)
	}

	// 带 token → 200, 含四块
	req = httptest.NewRequest("GET", "/v1/console/summary", nil)
	req.Header.Set("Authorization", "Bearer root-token")
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("summary = %d: %s", rec.Code, rec.Body.String())
	}
	var sum struct {
		GeneratedAt     time.Time `json:"generated_at"`
		AccountsEnabled bool      `json:"accounts_enabled"`
		Data            struct {
			Root     string        `json:"root"`
			Datasets []datasetStat `json:"datasets"`
			Errors   []string      `json:"errors"`
		} `json:"data"`
		Snapshot snapshotView `json:"snapshot"`
		Clients  clientsView  `json:"clients"`
		Users    usersView    `json:"users"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &sum); err != nil {
		t.Fatalf("summary 解析: %v", err)
	}
	if sum.GeneratedAt.IsZero() {
		t.Fatal("generated_at 为空")
	}
	if !sum.AccountsEnabled || sum.Users.Total != 1 {
		t.Fatalf("users = %+v", sum.Users)
	}
	if len(sum.Data.Datasets) == 0 {
		t.Fatal("datasets 为空")
	}
	if sum.Snapshot.Rows == nil {
		t.Fatal("snapshot.rows 为空")
	}
}

func TestClientStatsNotPlaintext(t *testing.T) {
	s, st := newAccountServer(t, "root-token")
	acct, _ := st.Register("fay", "secret123", "")
	h := s.Handler()

	req := httptest.NewRequest("GET", "/v1/partitions?dataset=daily", nil)
	req.Header.Set("Authorization", "Bearer "+acct.APIKey)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)

	view := s.stats.snapshot(time.Now(), 5*time.Minute)
	if view.Active5m != 1 {
		t.Fatalf("active = %d", view.Active5m)
	}
	if view.Items[0].KeyMask == acct.APIKey {
		t.Fatal("统计里出现了明文 key")
	}
	if view.Items[0].User != "fay" {
		t.Fatalf("user = %q", view.Items[0].User)
	}
	if view.Items[0].Requests < 1 {
		t.Fatal("requests 未计数")
	}
}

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

func TestMirrorKeyFetchesDataPlane(t *testing.T) {
	s, st := newAccountServer(t, "root-token")
	h := s.Handler()
	acct, err := st.Register("alice", "secret123", "")
	if err != nil {
		t.Fatal(err)
	}
	// 账号 key 直接用于数据面（生产由 tracker 镜像提供同一把 key）
	req := httptest.NewRequest("GET", "/v1/partitions?dataset=daily", nil)
	req.Header.Set("Authorization", "Bearer "+acct.APIKey)
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code == http.StatusUnauthorized {
		t.Fatalf("账号 key 应通过鉴权: %s", rec.Body)
	}
	// 管理面用运维令牌
	req = httptest.NewRequest("GET", "/v1/admin/accounts", nil)
	req.Header.Set("Authorization", "Bearer root-token")
	rec = httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("管理面应 200: %d %s", rec.Code, rec.Body)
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

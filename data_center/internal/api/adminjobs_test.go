package api

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
)

// fakeIngest 冒充 Python ingest 的任务端点，记录被打了什么。
func fakeIngest(t *testing.T) (*httptest.Server, *[]string) {
	t.Helper()
	var calls []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		calls = append(calls, r.Method+" "+r.URL.Path)
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == "GET":
			_, _ = w.Write([]byte(`{"allowed":["daily_pipeline"],"jobs":{}}`))
		default:
			w.WriteHeader(http.StatusAccepted)
			_, _ = w.Write([]byte(`{"ok":true,"message":"已受理"}`))
		}
	}))
	t.Cleanup(srv.Close)
	return srv, &calls
}

func jobServer(t *testing.T, ingestURL string) http.Handler {
	t.Helper()
	s := New(snapshot.NewTestSnapshot(nil, 0), "", Options{Token: "root", RealtimeURL: ingestURL})
	return s.Handler()
}

func TestAdminJobsProxiesIngest(t *testing.T) {
	ingest, calls := fakeIngest(t)
	h := jobServer(t, ingest.URL)

	req := httptest.NewRequest("GET", "/v1/admin/jobs", nil)
	req.Header.Set("Authorization", "Bearer root")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("GET /v1/admin/jobs = %d: %s", w.Code, w.Body.String())
	}
	var body struct {
		Allowed []string `json:"allowed"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if len(body.Allowed) != 1 || body.Allowed[0] != "daily_pipeline" || !strings.Contains(w.Body.String(), "daily_pipeline") {
		t.Fatalf("状态未透传: %s", w.Body.String())
	}
	if len(*calls) != 1 || (*calls)[0] != "GET /api/internal/jobs" {
		t.Fatalf("回源调用不对: %v", *calls)
	}
}

func TestAdminStartJobForwardsTaskAndStatus(t *testing.T) {
	ingest, calls := fakeIngest(t)
	h := jobServer(t, ingest.URL)

	req := httptest.NewRequest("POST", "/v1/admin/jobs/minute_history", nil)
	req.Header.Set("Authorization", "Bearer root")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != http.StatusAccepted {
		t.Fatalf("POST /v1/admin/jobs/{task} = %d: %s", w.Code, w.Body.String())
	}
	if !strings.Contains(w.Body.String(), "已受理") {
		t.Fatalf("响应体未透传: %s", w.Body.String())
	}
	if len(*calls) != 1 || (*calls)[0] != "POST /api/internal/jobs" {
		t.Fatalf("回源调用不对: %v", *calls)
	}
}

func TestAdminSetAutoForwardsToggle(t *testing.T) {
	var gotPath, gotBody string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.Method + " " + r.URL.Path
		b, _ := io.ReadAll(r.Body)
		gotBody = string(b)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusAccepted)
		_, _ = w.Write([]byte(`{"ok":true,"message":"已关闭自动同步"}`))
	}))
	t.Cleanup(srv.Close)
	h := jobServer(t, srv.URL)

	req := httptest.NewRequest("POST", "/v1/admin/jobs/financial/auto",
		strings.NewReader(`{"enabled":false}`))
	req.Header.Set("Authorization", "Bearer root")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != http.StatusAccepted {
		t.Fatalf("POST /auto = %d: %s", w.Code, w.Body.String())
	}
	if gotPath != "POST /api/internal/toggle" {
		t.Fatalf("回源路径不对: %s", gotPath)
	}
	var sent map[string]any
	if err := json.Unmarshal([]byte(gotBody), &sent); err != nil {
		t.Fatalf("回源体非法 JSON: %s", gotBody)
	}
	if sent["task"] != "financial" || sent["enabled"] != false {
		t.Fatalf("回源体不对: %s", gotBody)
	}
}

func TestAdminSetAutoRejectsBadBody(t *testing.T) {
	ingest, calls := fakeIngest(t)
	h := jobServer(t, ingest.URL)
	req := httptest.NewRequest("POST", "/v1/admin/jobs/financial/auto",
		strings.NewReader(`not-json`))
	req.Header.Set("Authorization", "Bearer root")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != http.StatusBadRequest {
		t.Fatalf("坏请求体 = %d, want 400", w.Code)
	}
	if len(*calls) != 0 {
		t.Fatalf("坏请求体不该打到 ingest: %v", *calls)
	}
}

func TestAdminJobsRequiresAdminToken(t *testing.T) {
	ingest, calls := fakeIngest(t)
	s := New(snapshot.NewTestSnapshot(nil, 0), "", Options{Token: "root", RealtimeURL: ingest.URL})
	h := s.Handler()

	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest("GET", "/v1/admin/jobs", nil))
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("无令牌 = %d, want 401", w.Code)
	}
	if len(*calls) != 0 {
		t.Fatalf("未鉴权就打到了 ingest: %v", *calls)
	}
}

func TestAdminJobsWithoutUpstream(t *testing.T) {
	h := jobServer(t, "")
	req := httptest.NewRequest("GET", "/v1/admin/jobs", nil)
	req.Header.Set("Authorization", "Bearer root")
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("未配上游 = %d, want 503", w.Code)
	}
}

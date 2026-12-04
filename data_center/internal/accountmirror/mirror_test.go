package accountmirror

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func exportHandler(t *testing.T, items []*Account) http.Handler {
	t.Helper()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(fileFormat{Accounts: items})
	})
}

func TestRunReplacesAndKeepsLastGood(t *testing.T) {
	var fail bool
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if fail {
			w.WriteHeader(http.StatusInternalServerError)
			return
		}
		exportHandler(t, []*Account{
			{Username: "alice", APIKey: "hqc_a", CreatedAt: time.Now()},
			{Username: "bob", APIKey: "hqc_b", Revoked: true},
		}).ServeHTTP(w, r)
	}))
	defer srv.Close()

	m := New()
	m.Run(srv.URL, "", time.Hour, srv.Client())
	if name, ok := m.VerifyKey("hqc_a"); !ok || name != "alice" {
		t.Fatalf("有效 key 应通过: %q %v", name, ok)
	}
	if _, ok := m.VerifyKey("hqc_b"); ok {
		t.Fatal("吊销账号不该通过")
	}
	if _, ok := m.VerifyKey(""); ok {
		t.Fatal("空 key 不该通过")
	}
	if got := len(m.List()); got != 2 {
		t.Fatalf("List 应含 2 条, got %d", got)
	}
	if m.List()[0].APIKey == "hqc_a" || m.List()[1].APIKey == "hqc_a" {
		t.Fatal("列表应脱敏")
	}

	// tracker 故障: 沿用上一份, 数据面不 401
	fail = true
	m.Run(srv.URL, "", time.Hour, srv.Client())
	if _, ok := m.VerifyKey("hqc_a"); !ok {
		t.Fatal("同步失败不该清空镜像")
	}
}

func TestReplaceIsAtomicSnapshot(t *testing.T) {
	m := New()
	m.Replace([]*Account{{Username: "a", APIKey: "k1"}})
	m.Replace([]*Account{{Username: "b", APIKey: "k2"}})
	if _, ok := m.VerifyKey("k1"); ok {
		t.Fatal("旧 key 应随快照一起被替换")
	}
	if name, ok := m.VerifyKey("k2"); !ok || name != "b" {
		t.Fatalf("新 key 应生效: %q %v", name, ok)
	}
}

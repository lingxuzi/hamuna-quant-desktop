package heartbeat

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestSendPostsCenterKind(t *testing.T) {
	var got map[string]any
	var auth string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		auth = r.Header.Get("Authorization")
		_ = json.NewDecoder(r.Body).Decode(&got)
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	// 只调 send 保证同步; Start 会额外起 goroutine (另有 TestStartNoopWithoutConfig 覆盖)
	send(Config{TrackerURL: srv.URL, Token: "tk"}, map[string]any{
		"node_id": "h-10.144.0.2", "ip": "10.144.0.2", "port": 3020,
		"kind": "center", "version": "9.9", "ds_caps": []string{"daily"},
	})
	if got == nil {
		t.Fatal("未发出心跳")
	}
	if got["kind"] != "center" {
		t.Fatalf("kind 应为 center, 实际 %v", got["kind"])
	}
	if got["ip"] != "10.144.0.2" || got["port"].(float64) != 3020 {
		t.Fatalf("上报地址/端口不对: %v", got)
	}
	if auth != "Bearer tk" {
		t.Fatalf("应带节点令牌, 实际 %q", auth)
	}
}

func TestStartNoopWithoutConfig(t *testing.T) {
	Start(Config{})                       // 不应 panic、不应起线程
	Start(Config{TrackerURL: "http://x"}) // 缺 mesh IP 同样跳过
}

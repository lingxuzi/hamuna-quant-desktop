package api

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// index_realtime 必须按 symbols 参数回源到 Python 的指数端点。全市场快照里
// 没有指数, 缺这条链路时客户端指数缓存恒空。
func TestIndexRealtimeProxiesSymbols(t *testing.T) {
	var gotPath, gotSymbols string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotSymbols = r.URL.Query().Get("symbols")
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`[{"symbol":"000001.SH","last_price":3476.9}]`))
	}))
	defer upstream.Close()

	s := &Server{rt: newRealtimeCache(upstream.URL, 3*time.Second)}
	rec := &recorder{}
	req := httptest.NewRequest("GET", "/v1/index_realtime?symbols=000001.SH,399001.SZ", nil)
	s.indexRealtime(rec, req)

	if gotPath != "/api/internal/index-quote-raw" {
		t.Fatalf("应回源到指数端点, 实际 %q", gotPath)
	}
	if gotSymbols != "000001.SH,399001.SZ" {
		t.Fatalf("symbols 未透传, 实际 %q", gotSymbols)
	}
	if rec.status != http.StatusOK {
		t.Fatalf("状态码应 200, 实际 %d", rec.status)
	}
}

func TestIndexRealtimeRequiresSymbols(t *testing.T) {
	s := &Server{rt: newRealtimeCache("http://unused", time.Second)}
	rec := &recorder{}
	s.indexRealtime(rec, httptest.NewRequest("GET", "/v1/index_realtime", nil))
	if rec.status != http.StatusBadRequest {
		t.Fatalf("缺 symbols 应 400, 实际 %d", rec.status)
	}
}

// 上游返回 HTML (代理层报错页) 不能当 JSON 透传出去。
func TestIndexRealtimeRejectsNonJSON(t *testing.T) {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write([]byte("<html>oops</html>"))
	}))
	defer upstream.Close()

	s := &Server{rt: newRealtimeCache(upstream.URL, 3*time.Second)}
	rec := &recorder{}
	s.indexRealtime(rec, httptest.NewRequest("GET", "/v1/index_realtime?symbols=000001.SH", nil))
	if rec.status != http.StatusBadGateway {
		t.Fatalf("非法 JSON 应 502, 实际 %d", rec.status)
	}
}

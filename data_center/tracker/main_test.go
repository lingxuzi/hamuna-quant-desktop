package main

import (
	"bytes"
	"encoding/json"
	"net/http/httptest"
	"testing"
	"time"
)

func newTestServer(token string) (*server, *time.Time) {
	reg := newRegistry()
	now := time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC)
	reg.now = func() time.Time { return now }
	return &server{reg: reg, token: token}, &now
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

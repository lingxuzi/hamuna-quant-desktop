package main

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
)

// accountKey 取原始 api_key: List() 给的是脱敏值。
func accountKey(t *testing.T, s *server, name string) string {
	t.Helper()
	for _, a := range s.accts.Export() {
		if a.Username == name {
			return a.APIKey
		}
	}
	t.Fatalf("account %s not found", name)
	return ""
}

func llmServer(t *testing.T, store *llmStore) *server {
	t.Helper()
	accts, err := openAccounts("")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := accts.Register("alice", "pw123456"); err != nil {
		t.Fatal(err)
	}
	return &server{reg: newRegistry(), accts: accts, llm: store, consolePass: "admin"}
}

func TestLLMDefaultRequiresKey(t *testing.T) {
	store, _ := openLLMStore("")
	s := llmServer(t, store)
	w := httptest.NewRecorder()
	s.llmDefault(w, httptest.NewRequest("GET", "/v1/llm/default", nil))
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("want 401, got %d", w.Code)
	}
}

func TestLLMDefaultDisabledWhenUnset(t *testing.T) {
	store, _ := openLLMStore("")
	s := llmServer(t, store)
	key := accountKey(t, s, "alice")
	r := httptest.NewRequest("GET", "/v1/llm/default", nil)
	r.Header.Set("Authorization", "Bearer "+key)
	w := httptest.NewRecorder()
	s.llmDefault(w, r)
	if w.Code != 200 {
		t.Fatalf("want 200, got %d", w.Code)
	}
	var out map[string]any
	_ = json.Unmarshal(w.Body.Bytes(), &out)
	if out["enabled"] != false {
		t.Fatalf("want enabled=false, got %v", out["enabled"])
	}
}

func TestConsoleLLMSetThenClientSees(t *testing.T) {
	store, _ := openLLMStore("")
	s := llmServer(t, store)
	body := `{"ai_base_url":"https://relay.example/v1/","ai_model":"gpt-x"}`
	r := httptest.NewRequest("POST", "/console/llm", bytes.NewReader([]byte(body)))
	r.Header.Set("Authorization", "Bearer admin")
	w := httptest.NewRecorder()
	s.consoleLLM(w, r)
	if w.Code != 200 {
		t.Fatalf("save failed: %d %s", w.Code, w.Body.String())
	}

	key := accountKey(t, s, "alice")
	r2 := httptest.NewRequest("GET", "/v1/llm/default", nil)
	r2.Header.Set("Authorization", "Bearer "+key)
	w2 := httptest.NewRecorder()
	s.llmDefault(w2, r2)
	var out map[string]any
	_ = json.Unmarshal(w2.Body.Bytes(), &out)
	// 尾部斜杠被规范掉: 客户端直接写进 ai_base_url, 多一个斜杠会拼出双斜杠 URL。
	if out["ai_base_url"] != "https://relay.example/v1" || out["enabled"] != true {
		t.Fatalf("unexpected: %v", out)
	}
}

func TestConsoleLLMRejectsJunkURL(t *testing.T) {
	store, _ := openLLMStore("")
	s := llmServer(t, store)
	r := httptest.NewRequest("POST", "/console/llm",
		bytes.NewReader([]byte(`{"ai_base_url":"ftp://x"}`)))
	r.Header.Set("Authorization", "Bearer admin")
	w := httptest.NewRecorder()
	s.consoleLLM(w, r)
	if w.Code != 400 {
		t.Fatalf("want 400, got %d", w.Code)
	}
}

func TestConsoleLLMUnauthorized(t *testing.T) {
	store, _ := openLLMStore("")
	s := llmServer(t, store)
	w := httptest.NewRecorder()
	s.consoleLLM(w, httptest.NewRequest("GET", "/console/llm", nil))
	if w.Code != 401 {
		t.Fatalf("want 401, got %d", w.Code)
	}
}

func TestLLMStorePersists(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "accounts.json")
	store, err := openLLMStore(path)
	if err != nil {
		t.Fatal(err)
	}
	if err := store.set(llmConfig{BaseURL: "https://a/v1", Model: "m"}); err != nil {
		t.Fatal(err)
	}
	// 重新打开: 配置必须还在 (监控台改完重启不丢)。
	again, err := openLLMStore(path)
	if err != nil {
		t.Fatal(err)
	}
	if again.get().BaseURL != "https://a/v1" || again.get().Model != "m" {
		t.Fatalf("not persisted: %+v", again.get())
	}
	if fi, _ := os.Stat(filepath.Join(dir, "llm.json")); fi.Mode().Perm() != 0o600 {
		t.Fatalf("want 0600, got %v", fi.Mode().Perm())
	}
}

func TestLLMClear(t *testing.T) {
	store, _ := openLLMStore("")
	_ = store.set(llmConfig{BaseURL: "https://a/v1"})
	if err := store.clear(); err != nil {
		t.Fatal(err)
	}
	if store.public()["enabled"] != false {
		t.Fatal("clear should disable")
	}
}

func TestLLMKeyDeliveredAndMasked(t *testing.T) {
	store, _ := openLLMStore("")
	s := llmServer(t, store)
	body := `{"ai_base_url":"https://relay/v1","ai_model":"m","ai_api_key":"sk-secret-123456789"}`
	r := httptest.NewRequest("POST", "/console/llm", bytes.NewReader([]byte(body)))
	r.Header.Set("Authorization", "Bearer admin")
	w := httptest.NewRecorder()
	s.consoleLLM(w, r)
	if w.Code != 200 {
		t.Fatalf("save: %d %s", w.Code, w.Body.String())
	}

	// 客户端拿到完整密钥
	r2 := httptest.NewRequest("GET", "/v1/llm/default", nil)
	r2.Header.Set("Authorization", "Bearer "+accountKey(t, s, "alice"))
	w2 := httptest.NewRecorder()
	s.llmDefault(w2, r2)
	var out map[string]any
	_ = json.Unmarshal(w2.Body.Bytes(), &out)
	if out["ai_api_key"] != "sk-secret-123456789" {
		t.Fatalf("client should get full key, got %v", out["ai_api_key"])
	}

	// 监控台读到的是脱敏值
	r3 := httptest.NewRequest("GET", "/console/llm", nil)
	r3.Header.Set("Authorization", "Bearer admin")
	w3 := httptest.NewRecorder()
	s.consoleLLM(w3, r3)
	var admin map[string]any
	_ = json.Unmarshal(w3.Body.Bytes(), &admin)
	if admin["ai_api_key"] == "sk-secret-123456789" || admin["key_set"] != true {
		t.Fatalf("console must mask: %v", admin)
	}
}

func TestLLMKeyKeptWhenPlaceholderResubmitted(t *testing.T) {
	store, _ := openLLMStore("")
	s := llmServer(t, store)
	_ = store.set(llmConfig{BaseURL: "https://relay/v1", Model: "m", APIKey: "sk-orig-1234567890"})
	masked := maskSecret("sk-orig-1234567890")
	body := `{"ai_base_url":"https://relay/v1","ai_model":"m2","ai_api_key":"` + masked + `"}`
	r := httptest.NewRequest("POST", "/console/llm", bytes.NewReader([]byte(body)))
	r.Header.Set("Authorization", "Bearer admin")
	w := httptest.NewRecorder()
	s.consoleLLM(w, r)
	if w.Code != 200 {
		t.Fatalf("save: %d %s", w.Code, w.Body.String())
	}
	// 只改模型不该把 key 抹掉
	if store.get().APIKey != "sk-orig-1234567890" || store.get().Model != "m2" {
		t.Fatalf("key lost: %+v", store.get())
	}
}

func TestLLMKeyRequiresBaseURL(t *testing.T) {
	store, _ := openLLMStore("")
	if err := store.set(llmConfig{APIKey: "sk-x"}); err == nil {
		t.Fatal("key without url should be rejected")
	}
}

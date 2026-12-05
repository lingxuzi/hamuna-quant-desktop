// 默认 LLM 端点 —— 管理员在监控台配置, 客户端启动时拉取作为默认值。
//
// 为什么放 tracker 而不是中心: 客户端拿到网段之前连不上中心, 却已经能连
// tracker (登录/网段配置都走它)。默认端点要在「首次启动、还没入网」时就能
// 下发, 只有 tracker 这个位置满足。
//
// 存储: 与账号库同一目录下的 llm.json (0600, 含上游 API Key)。
//
// 密钥为什么是明文而不是密文: 解密得由客户端做, 而每台客户端的主密钥各自不同,
// tracker 根本拿不到能加密到「指定客户端」的密钥。写死一把共享密钥等于把密钥
// 连同密文一起发出去, 没有任何防护收益。所以这里只做「静态文件不外泄」
// (0600 + 不进镜像/Git), 传输走 HTTPS; 客户端收到后按自己的主密钥加密落盘。
//
// 安全边界: /v1/llm/default 的调用方是所有有效账号 (含自助注册的)。注册开着
// 就等于把这把 key 公开 —— 期望部署方式是把注册关掉 (TRACKER_NO_REGISTER=1)。
package main

import (
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// llmConfig 是可下发的默认端点。字段名与客户端 secrets.json 的 ai_* 键一致,
// 客户端拿到后直接写盘, 不需要再翻译一层。
type llmConfig struct {
	BaseURL string `json:"ai_base_url"`
	Model   string `json:"ai_model"`
	// APIKey 随端点下发给客户端。客户端自己加密保存, tracker 侧只靠 0600 挡静态文件。
	APIKey string `json:"ai_api_key,omitempty"`
	// Provider 固定 openai_compat —— tracker 只做 OpenAI 兼容端点。
	Provider string `json:"ai_provider"`
	// UpdatedAt 只用于监控台显示「上次改了什么时候」。
	UpdatedAt string `json:"updated_at,omitempty"`
}

type llmStore struct {
	path string

	mu  sync.RWMutex
	cfg llmConfig
}

// openLLMStore 读 llm.json。文件不存在是正常状态 (管理员还没配), 不是错误。
func openLLMStore(accountsPath string) (*llmStore, error) {
	s := &llmStore{cfg: llmConfig{Provider: "openai_compat"}}
	if accountsPath == "" {
		return s, nil // 内存态账号库 = 联调模式, 配置也不落盘
	}
	s.path = filepath.Join(filepath.Dir(accountsPath), "llm.json")
	raw, err := os.ReadFile(s.path)
	if errors.Is(err, os.ErrNotExist) {
		return s, nil
	}
	if err != nil {
		return nil, err
	}
	var cfg llmConfig
	if err := json.Unmarshal(raw, &cfg); err != nil {
		// 配置文件坏了要显式报错: 静默当成空配置会让所有人的默认端点突然消失。
		return nil, fmt.Errorf("llm.json 解析失败: %w", err)
	}
	cfg.Provider = "openai_compat"
	s.cfg = cfg
	return s, nil
}

func (s *llmStore) get() llmConfig {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return s.cfg
}

// set 校验后落盘。地址必须是 http(s), 不然后端 SDK 启动时才炸。
func (s *llmStore) set(cfg llmConfig) error {
	cfg.BaseURL = strings.TrimSpace(strings.TrimRight(cfg.BaseURL, "/"))
	cfg.Model = strings.TrimSpace(cfg.Model)
	cfg.APIKey = strings.TrimSpace(cfg.APIKey)
	if cfg.BaseURL == "" && cfg.Model == "" {
		return errors.New("地址与模型至少填一项 (都留空请用「清除」)")
	}
	// 只发 key 不发地址 = 客户端拿到一把不知道该发往哪的 key。
	if cfg.APIKey != "" && cfg.BaseURL == "" {
		return errors.New("填了密钥就必须填地址")
	}
	if cfg.BaseURL != "" && !strings.HasPrefix(cfg.BaseURL, "http://") &&
		!strings.HasPrefix(cfg.BaseURL, "https://") {
		return errors.New("地址必须以 http:// 或 https:// 开头")
	}
	cfg.Provider = "openai_compat"
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.path != "" {
		raw, err := json.MarshalIndent(cfg, "", "  ")
		if err != nil {
			return err
		}
		if err := os.MkdirAll(filepath.Dir(s.path), 0o755); err != nil {
			return err
		}
		// 原子写: 客户端可能正好在拉, 读到半个 JSON 会让它按「未配置」处理。
		tmp := s.path + ".tmp"
		if err := os.WriteFile(tmp, raw, 0o600); err != nil {
			return err
		}
		if err := os.Rename(tmp, s.path); err != nil {
			return err
		}
	}
	s.cfg = cfg
	return nil
}

// clear 直接清空, 不走 set 的「至少填一项」校验 —— 清除本来就是两项都空。
func (s *llmStore) clear() error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.path != "" {
		if err := os.Remove(s.path); err != nil && !errors.Is(err, os.ErrNotExist) {
			return err
		}
	}
	s.cfg = llmConfig{Provider: "openai_compat"}
	return nil
}

// llmPublic 是给客户端 /v1/llm/default 的响应体。空配置下 enabled=false,
// 客户端据此保留自己的设置, 不会被一个空对象覆盖。
func (s *llmStore) public() map[string]any {
	cfg := s.get()
	return map[string]any{
		"enabled":     cfg.BaseURL != "" || cfg.Model != "",
		"ai_base_url": cfg.BaseURL,
		"ai_model":    cfg.Model,
		"ai_api_key":  cfg.APIKey,
		"ai_provider": "openai_compat",
	}
}

// consoleLLM 读写默认端点 (监控台)。GET 与 POST 共用一个路径。
func (s *server) consoleLLM(w http.ResponseWriter, r *http.Request) {
	if !s.consoleAuthed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "未授权"})
		return
	}
	if r.Method == http.MethodGet {
		cfg := s.llm.get()
		// 密钥回显脱敏值: 监控台页面不摆明文 (肩窥/截图泄露)。
		writeJSON(w, http.StatusOK, map[string]any{
			"ai_base_url": cfg.BaseURL,
			"ai_model":    cfg.Model,
			"ai_api_key":  maskSecret(cfg.APIKey),
			"key_set":     cfg.APIKey != "",
		})
		return
	}
	var in struct {
		BaseURL string `json:"ai_base_url"`
		Model   string `json:"ai_model"`
		APIKey  string `json:"ai_api_key"`
		Clear   bool   `json:"clear"`
	}
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8<<10)).Decode(&in); err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": "请求体不是合法 JSON"})
		return
	}
	var err error
	if in.Clear {
		err = s.llm.clear()
	} else {
		key := strings.TrimSpace(in.APIKey)
		// 提交的仍是脱敏占位 (前端原样回传) 时保留原密钥, 否则一改模型就把 key 抹了。
		if key == maskSecret(s.llm.get().APIKey) {
			key = s.llm.get().APIKey
		}
		err = s.llm.set(llmConfig{BaseURL: in.BaseURL, Model: in.Model, APIKey: key})
	}
	if err != nil {
		writeJSON(w, http.StatusBadRequest, map[string]string{"error": err.Error()})
		return
	}
	cfg := s.llm.get()
	slog.Info("默认 LLM 端点变更", "base_url", cfg.BaseURL, "model", cfg.Model,
		"密钥", cfg.APIKey != "")
	writeJSON(w, http.StatusOK, map[string]any{"ok": true})
}

// llmDefault 给客户端拉默认端点。
//
// 鉴权: 与 /v1/mesh/config 同一套 —— api_key 或运维令牌。不带密钥的开放端点
// 会让内网地址变成公开情报。未配置时返回 enabled=false 而不是 404: 客户端
// 少一条错误分支。
func (s *server) llmDefault(w http.ResponseWriter, r *http.Request) {
	if !s.nodeAuthed(r) {
		writeJSON(w, http.StatusUnauthorized, map[string]string{"error": "令牌无效"})
		return
	}
	if s.allowReg && s.llm.get().APIKey != "" {
		// 注册开着 + 有密钥 = 任何人注册即可拿 key。只提示不阻止, 但必须留痕。
		slog.Warn("默认 LLM 端点含密钥而注册开放: 任何新注册账号都能拿到; 建议 TRACKER_NO_REGISTER=1")
	}
	writeJSON(w, http.StatusOK, s.llm.public())
}

// maskSecret 只露头尾。监控台读与前端回传都用它, 做到「不显示明文也能保留」。
func maskSecret(k string) string {
	if k == "" {
		return ""
	}
	if len(k) <= 10 {
		return strings.Repeat("*", len(k))
	}
	return k[:4] + "…" + k[len(k)-4:]
}

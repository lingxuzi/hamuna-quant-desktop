package api

import (
	"encoding/json"
	"net/http"
	"time"
)

// 账号注册/登录已搬到 tracker (客户端只配 tracker 地址就能开户入网)。
// 中心只保留管理面: 列表 / 吊销 / 删除, 作用于本地镜像; 权威在 tracker。

// accountOut 保留给管理面与既有测试。
type accountOut struct {
	Username  string    `json:"username"`
	APIKey    string    `json:"api_key"`
	CreatedAt time.Time `json:"created_at"`
}

func (s *Server) accountsDisabled(w http.ResponseWriter) bool {
	if s.opt.Accounts == nil {
		writeErr(w, http.StatusServiceUnavailable, "账号功能未启用（服务未配置账号存储）")
		return true
	}
	return false
}

// ── 管理面（adminGuard）──────────────────────────────────────────────

func (s *Server) listAccounts(w http.ResponseWriter, r *http.Request) {
	if s.accountsDisabled(w) {
		return
	}
	items := s.opt.Accounts.List()
	revoked := 0
	for _, a := range items {
		if a.Revoked {
			revoked++
		}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"total":   len(items),
		"revoked": revoked,
		"items":   items,
	})
}

func (s *Server) revokeAccount(w http.ResponseWriter, r *http.Request) {
	if s.accountsDisabled(w) {
		return
	}
	name := r.PathValue("name")
	// revoked 允许显式传 false 撤销吊销; 缺省按 true（吊销）。
	revoked := true
	var body struct {
		Revoked *bool `json:"revoked"`
	}
	if r.ContentLength > 0 {
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4<<10)).Decode(&body); err != nil {
			writeErr(w, http.StatusBadRequest, "请求体解析失败: "+err.Error())
			return
		}
		if body.Revoked != nil {
			revoked = *body.Revoked
		}
	}
	if err := s.opt.Accounts.Revoke(name, revoked); err != nil {
		writeErr(w, http.StatusNotFound, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "username": name, "revoked": revoked})
}

func (s *Server) deleteAccount(w http.ResponseWriter, r *http.Request) {
	if s.accountsDisabled(w) {
		return
	}
	name := r.PathValue("name")
	if err := s.opt.Accounts.Delete(name); err != nil {
		writeErr(w, http.StatusNotFound, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"ok": true, "username": name})
}

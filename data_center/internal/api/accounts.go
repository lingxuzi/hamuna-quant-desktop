package api

import (
	"encoding/json"
	"errors"
	"net/http"
	"time"

	"github.com/hmcz/hquant-data-center/internal/account"
)

// ── 账号自助端点（公开 + IP 限流）────────────────────────────────────

type registerIn struct {
	Username   string `json:"username"`
	Password   string `json:"password"`
	InviteCode string `json:"invite_code"`
}

type loginIn struct {
	Username string `json:"username"`
	Password string `json:"password"`
}

// accountOut 是注册/登录的返回。APIKey 明文只在此刻下发一次 ——
// 之后 List 只给脱敏值, 客户端丢了就得换账号。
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

func (s *Server) register(w http.ResponseWriter, r *http.Request) {
	if s.accountsDisabled(w) {
		return
	}
	ip := clientIP(r)
	if !s.regLimiter.allow(ip, time.Now()) {
		writeErr(w, http.StatusTooManyRequests, "注册过于频繁，请稍后再试")
		return
	}
	var in registerIn
	if !decodeJSON(w, r, &in) {
		return
	}
	acct, err := s.withBcrypt(func() (account.Account, error) {
		return s.opt.Accounts.Register(in.Username, in.Password, in.InviteCode)
	})
	if err != nil {
		switch {
		case errors.Is(err, account.ErrExists):
			writeErr(w, http.StatusConflict, err.Error())
		case errors.Is(err, account.ErrInviteCode):
			writeErr(w, http.StatusForbidden, err.Error())
		default: // 用户名/密码格式错误
			writeErr(w, http.StatusBadRequest, err.Error())
		}
		return
	}
	writeJSON(w, http.StatusCreated, accountOut{
		Username: acct.Username, APIKey: acct.APIKey, CreatedAt: acct.CreatedAt,
	})
}

func (s *Server) login(w http.ResponseWriter, r *http.Request) {
	if s.accountsDisabled(w) {
		return
	}
	ip := clientIP(r)
	if !s.loginLimiter.allow(ip, time.Now()) {
		writeErr(w, http.StatusTooManyRequests, "尝试过于频繁，请稍后再试")
		return
	}
	var in loginIn
	if !decodeJSON(w, r, &in) {
		return
	}
	acct, err := s.withBcrypt(func() (account.Account, error) {
		return s.opt.Accounts.Login(in.Username, in.Password)
	})
	if err != nil {
		switch {
		case errors.Is(err, account.ErrRevoked):
			writeErr(w, http.StatusForbidden, err.Error())
		default: // ErrNoAccount
			writeErr(w, http.StatusUnauthorized, "账号或密码错误")
		}
		return
	}
	// 登录成功: 限流计数清零, 免得正常用户被自己之前的失败拖累。
	s.loginLimiter.reset(ip)
	writeJSON(w, http.StatusOK, accountOut{
		Username: acct.Username, APIKey: acct.APIKey, CreatedAt: acct.CreatedAt,
	})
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
		if !decodeJSON(w, r, &body) {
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

// ── 工具 ────────────────────────────────────────────────────────────

func decodeJSON(w http.ResponseWriter, r *http.Request, v any) bool {
	dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<16))
	dec.DisallowUnknownFields()
	if err := dec.Decode(v); err != nil {
		writeErr(w, http.StatusBadRequest, "请求体解析失败: "+err.Error())
		return false
	}
	return true
}

// withBcrypt 在并发闸内跑 bcrypt 相关操作。bcrypt cost 10 ≈ 50ms 纯 CPU,
// 不限并发时几十个登录请求就能把 GOMAXPROCS 吃满, 拖垮数据分发。
func (s *Server) withBcrypt(fn func() (account.Account, error)) (account.Account, error) {
	s.bcryptSem <- struct{}{}
	defer func() { <-s.bcryptSem }()
	return fn()
}

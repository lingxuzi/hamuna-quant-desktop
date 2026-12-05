// 账号体系 —— 从「中心签发令牌」改成「tracker 自己管账号」后新增的部分。
//
// 为什么搬来这里: 客户端只配 tracker 地址、在 tracker 注册, 就不用先知道中心
// 在哪 (中心在家宽后面, 公网不可达)。注册 → 拿 mesh 配置 → 入网 → 才能看见
// 中心, 顺序天然成立。
//
// 存储: 单个 JSON 文件 (0600), 密码 bcrypt, api_key 明文 —— 同一账号可能多机
// 使用, 每次登录都原样下发, 无法只存哈希。与中心原实现语义一致。
package main

import (
	"crypto/rand"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"

	"golang.org/x/crypto/bcrypt"
)

var nameRE = regexp.MustCompile(`^[A-Za-z0-9_.-]{3,32}$`)

const (
	minPasswordLen = 6
	maxPasswordLen = 128
	bcryptCost     = bcrypt.DefaultCost
	keyBytes       = 32
)

var (
	errBadUsername = errors.New("账号名需 3-32 位, 仅字母数字与 _ - .")
	errBadPassword = errors.New("密码需 6-128 位")
	errExists      = errors.New("账号已存在")
	errNoAccount   = errors.New("账号或密码错误")
	errRevoked     = errors.New("账号已被吊销, 请联系管理员")
	errInviteCode  = errors.New("邀请码无效")
)

// Account 是一个账号。APIKey 明文存储, 见包注释。
type Account struct {
	Username string `json:"username"`
	// omitempty 只为对外副本: 那份不填哈希。
	Password  string    `json:"password_hash,omitempty"`
	APIKey    string    `json:"api_key"`
	CreatedAt time.Time `json:"created_at"`
	Revoked   bool      `json:"revoked"`
}

type accountFile struct {
	Accounts []*Account `json:"accounts"`
}

// accountStore 是账号存储。读路径 (VerifyKey) 走读锁, 每请求一次。
type accountStore struct {
	path string
	// InviteCode 非空时注册必须带上该码。
	InviteCode string

	mu     sync.RWMutex
	byName map[string]*Account
	byKey  map[string]*Account
}

func openAccounts(path string) (*accountStore, error) {
	s := &accountStore{
		path:   path,
		byName: map[string]*Account{},
		byKey:  map[string]*Account{},
	}
	if path == "" {
		return s, nil // 内存态: 重启即清, 仅供联调
	}
	// 一次性迁移: 目标文件还不存在时, 从中心旧账号库导入并落盘。
	if from := os.Getenv("TRACKER_MIGRATE_FROM"); from != "" {
		if _, statErr := os.Stat(path); os.IsNotExist(statErr) {
			if err := s.importFrom(from); err != nil {
				return nil, err
			}
		}
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return s, nil // 首次注册才落盘
		}
		return nil, err
	}
	var f accountFile
	if err := json.Unmarshal(raw, &f); err != nil {
		return nil, fmt.Errorf("账号文件 %s 解析失败: %w", path, err)
	}
	for _, a := range f.Accounts {
		if a == nil || a.Username == "" {
			continue
		}
		s.byName[a.Username] = a
		if a.APIKey != "" {
			s.byKey[a.APIKey] = a
		}
	}
	return s, nil
}

func (s *accountStore) Len() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.byName)
}

func newKey() (string, error) {
	b := make([]byte, keyBytes)
	if _, err := rand.Read(b); err != nil {
		return "", err
	}
	return "hqc_" + base64.RawURLEncoding.EncodeToString(b), nil
}

func (s *accountStore) Register(username, password, inviteCode string) (Account, error) {
	if s.InviteCode != "" && subtle.ConstantTimeCompare(
		[]byte(inviteCode), []byte(s.InviteCode),
	) != 1 {
		return Account{}, errInviteCode
	}
	if !nameRE.MatchString(username) {
		return Account{}, errBadUsername
	}
	if n := len(password); n < minPasswordLen || n > maxPasswordLen {
		return Account{}, errBadPassword
	}
	hash, err := bcrypt.GenerateFromPassword([]byte(password), bcryptCost)
	if err != nil {
		return Account{}, err
	}
	key, err := newKey()
	if err != nil {
		return Account{}, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if _, ok := s.byName[username]; ok {
		return Account{}, errExists
	}
	a := &Account{Username: username, Password: string(hash), APIKey: key, CreatedAt: time.Now().UTC()}
	s.byName[username] = a
	s.byKey[key] = a
	if err := s.saveLocked(); err != nil {
		delete(s.byName, username)
		delete(s.byKey, key)
		return Account{}, err
	}
	return *a, nil
}

func (s *accountStore) Login(username, password string) (Account, error) {
	s.mu.RLock()
	a := s.byName[username]
	var snap Account
	if a != nil {
		snap = *a
	}
	s.mu.RUnlock()
	if a == nil {
		// 假比对, 让「账号不存在」与「密码错误」耗时一致。
		_ = bcrypt.CompareHashAndPassword(
			[]byte("$2a$10$N9qo8uLOickgx2ZMRZoMyeIjZAgcfl7p92ldGxad68LJZdL17lhWy"),
			[]byte(password),
		)
		return Account{}, errNoAccount
	}
	if err := bcrypt.CompareHashAndPassword([]byte(snap.Password), []byte(password)); err != nil {
		return Account{}, errNoAccount
	}
	if snap.Revoked {
		return Account{}, errRevoked
	}
	return snap, nil
}

// VerifyKey 按 API Key 找账号名。吊销的账号视为无效。
func (s *accountStore) VerifyKey(key string) (string, bool) {
	if key == "" {
		return "", false
	}
	s.mu.RLock()
	defer s.mu.RUnlock()
	a := s.byKey[key]
	if a == nil || a.Revoked {
		return "", false
	}
	return a.Username, true
}

// Export 返回全量账号 (含哈希与吊销状态), 给中心做镜像。
// 只经管理令牌暴露 —— 内含 bcrypt 哈希。
func (s *accountStore) Export() []*Account {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make([]*Account, 0, len(s.byName))
	for _, a := range s.byName {
		cp := *a
		out = append(out, &cp)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CreatedAt.Before(out[j].CreatedAt) })
	return out
}

// importFrom 把中心旧 accounts.json 原样并入 (字段格式一致), 并落盘。
// 调用方保证目标文件尚不存在, 所以不会有覆盖风险。
func (s *accountStore) importFrom(path string) error {
	raw, err := os.ReadFile(path)
	if err != nil {
		return fmt.Errorf("读取迁移源 %s: %w", path, err)
	}
	var f accountFile
	if err := json.Unmarshal(raw, &f); err != nil {
		return fmt.Errorf("解析迁移源 %s: %w", path, err)
	}
	for _, a := range f.Accounts {
		if a == nil || a.Username == "" {
			continue
		}
		cp := *a
		s.byName[cp.Username] = &cp
		if cp.APIKey != "" {
			s.byKey[cp.APIKey] = &cp
		}
	}
	return s.saveLocked()
}

func (s *accountStore) saveLocked() error {
	if s.path == "" {
		return nil
	}
	accounts := make([]*Account, 0, len(s.byName))
	for _, a := range s.byName {
		accounts = append(accounts, a)
	}
	sort.Slice(accounts, func(i, j int) bool { return accounts[i].CreatedAt.Before(accounts[j].CreatedAt) })
	raw, err := json.MarshalIndent(accountFile{Accounts: accounts}, "", "  ")
	if err != nil {
		return err
	}
	dir := filepath.Dir(s.path)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	tmp, err := os.CreateTemp(dir, ".accounts-*.json")
	if err != nil {
		return err
	}
	tmpName := tmp.Name()
	defer os.Remove(tmpName)
	if err := tmp.Chmod(0o600); err != nil {
		tmp.Close()
		return err
	}
	if _, err := tmp.Write(raw); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Sync(); err != nil {
		tmp.Close()
		return err
	}
	if err := tmp.Close(); err != nil {
		return err
	}
	return os.Rename(tmpName, s.path)
}

// SetRevoked 吊销/恢复账号。吊销后 api_key 立即失效 (VerifyKey 拒绝),
// 已建立的数据面连接不受影响 —— 下次心跳/取候选才会被拒。
func (s *accountStore) SetRevoked(username string, revoked bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	a := s.byName[username]
	if a == nil {
		return errNoAccount
	}
	prev := a.Revoked
	a.Revoked = revoked
	if err := s.saveLocked(); err != nil {
		a.Revoked = prev
		return err
	}
	return nil
}

// AccountView 是管理面用的账号视图, 不暴露密码哈希与完整 key。
type AccountView struct {
	Username  string    `json:"username"`
	APIKey    string    `json:"api_key_masked"`
	CreatedAt time.Time `json:"created_at"`
	Revoked   bool      `json:"revoked"`
}

func (s *accountStore) List() []AccountView {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make([]AccountView, 0, len(s.byName))
	for _, a := range s.byName {
		out = append(out, AccountView{
			Username: a.Username, APIKey: maskKey(a.APIKey),
			CreatedAt: a.CreatedAt, Revoked: a.Revoked,
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CreatedAt.Before(out[j].CreatedAt) })
	return out
}

// maskKey 只露头尾, 给管理面列表用。
func maskKey(k string) string {
	if len(k) <= 10 {
		return strings.Repeat("*", len(k))
	}
	return k[:6] + "…" + k[len(k)-4:]
}

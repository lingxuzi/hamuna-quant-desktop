// Package account 是中心数据服务的账号体系。
//
// 为什么中心自己管账号: 数据层是唯一的数据出口, 凭证必须由它自己校验 ——
// 让客户端面板代发凭证, 等于把出口的锁交给消费者。
//
// 存储: 单个 JSON 文件 (0600)。密码用 bcrypt 哈希; API Key 明文存 ——
// Key 就是客户端持有的 bearer 凭证, 同一账号可能被多台机器使用, 每次登录都要
// 原样下发, 所以无法只存哈希。明文 + 0600 与客户端 secrets.json 的既有做法
// 一致 (那里也是明文存数据源 Key)。
//
// 语义 (与产品约定一致):
//   - 注册开放 (可选用邀请码收紧, 见 Store.InviteCode);
//   - API Key 永久有效, 只有管理员吊销才失效 —— 凌晨的无人值守同步不该因为
//     凭证过期静默失败;
//   - 吊销后该账号所有旧 Key 立即失效, 客户端下一次拉取会收到 401。
package account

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

// 账号名: 3-32 位, 字母数字加 _ - . ; 不允许空白与路径分隔符。
var nameRE = regexp.MustCompile(`^[A-Za-z0-9_.-]{3,32}$`)

// 密码下限与客户端面板一致 (6 位); 上限防止 bcrypt 被超长输入拖慢。
const (
	minPasswordLen = 6
	maxPasswordLen = 128
	// bcrypt 默认 cost 10 ≈ 50ms, 登录路径可接受; 再高会拖慢脚本化注册。
	bcryptCost = bcrypt.DefaultCost
	keyBytes   = 32
)

var (
	ErrBadUsername = errors.New("账号名需 3-32 位, 仅字母数字与 _ - .")
	ErrBadPassword = errors.New("密码需 6-128 位")
	ErrExists      = errors.New("账号已存在")
	ErrNoAccount   = errors.New("账号或密码错误")
	ErrRevoked     = errors.New("账号已被吊销, 请联系管理员")
	ErrInviteCode  = errors.New("邀请码无效")
)

// Account 是一个账号。APIKey 明文存储, 见包注释。
type Account struct {
	Username string `json:"username"`
	// omitempty 只为 List() 的对外副本: 那份不填哈希, 不该出现空字段;
	// 落盘文件里的哈希永不为空, 照常序列化。
	Password  string    `json:"password_hash,omitempty"`
	APIKey    string    `json:"api_key"`
	CreatedAt time.Time `json:"created_at"`
	Revoked   bool      `json:"revoked"`
}

// Store 是账号存储。读路径 (VerifyKey) 走 RWMutex 读锁, 每请求一次。
type Store struct {
	path string
	// InviteCode 非空时注册必须带上该码; 空 = 开放注册。
	InviteCode string

	mu     sync.RWMutex
	byName map[string]*Account
	byKey  map[string]*Account
}

type fileFormat struct {
	Accounts []*Account `json:"accounts"`
}

// Open 加载 (或新建) 账号文件。文件不存在时返回空库, 不落盘 —— 第一次注册
// 才写, 免得只读部署产生空文件。
func Open(path string) (*Store, error) {
	s := &Store{
		path:   path,
		byName: map[string]*Account{},
		byKey:  map[string]*Account{},
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		if os.IsNotExist(err) {
			return s, nil
		}
		return nil, err
	}
	var f fileFormat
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

// Len 返回账号总数 (含已吊销) —— 服务用它判断「是否已启用鉴权」。
func (s *Store) Len() int {
	s.mu.RLock()
	defer s.mu.RUnlock()
	return len(s.byName)
}

// Register 创建账号并返回其 API Key。返回副本 —— 调用方拿到后不代表库里那份，
// 否则与 Revoke 的写锁相撞成 data race。
func (s *Store) Register(username, password, inviteCode string) (Account, error) {
	if s.InviteCode != "" && subtle.ConstantTimeCompare(
		[]byte(inviteCode), []byte(s.InviteCode),
	) != 1 {
		return Account{}, ErrInviteCode
	}
	if !nameRE.MatchString(username) {
		return Account{}, ErrBadUsername
	}
	if n := len(password); n < minPasswordLen || n > maxPasswordLen {
		return Account{}, ErrBadPassword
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
		return Account{}, ErrExists
	}
	a := &Account{
		Username:  username,
		Password:  string(hash),
		APIKey:    key,
		CreatedAt: time.Now().UTC(),
	}
	s.byName[username] = a
	s.byKey[key] = a
	if err := s.saveLocked(); err != nil {
		delete(s.byName, username)
		delete(s.byKey, key)
		return Account{}, err
	}
	return *a, nil
}

// Login 校验密码并返回账号副本 (含可下发的 API Key)。
//
// 副本而非指针: 库里的 *Account 会被 Revoke 在写锁下改 Revoked, 而这里若在
// 读锁外读它, 就是 data race。哈希/吊销状态都在锁内一次取齐。
func (s *Store) Login(username, password string) (Account, error) {
	s.mu.RLock()
	a := s.byName[username]
	var snap Account
	if a != nil {
		snap = *a
	}
	s.mu.RUnlock()
	if a == nil {
		// 走一次假的 bcrypt 比对, 让「账号不存在」与「密码错误」耗时一致,
		// 不通过响应时间泄露账号是否存在。
		_ = bcrypt.CompareHashAndPassword(
			[]byte("$2a$10$N9qo8uLOickgx2ZMRZoMyeIjZAgcfl7p92ldGxad68LJZdL17lhWy"),
			[]byte(password),
		)
		return Account{}, ErrNoAccount
	}
	if err := bcrypt.CompareHashAndPassword([]byte(snap.Password), []byte(password)); err != nil {
		return Account{}, ErrNoAccount
	}
	if snap.Revoked {
		return Account{}, ErrRevoked
	}
	return snap, nil
}

// VerifyKey 按 API Key 找账号名。吊销的账号视为无效 —— 吊销要立刻生效。
// 只返回名: guard 需要的就这一个字段, 不把可下发凭证往外递。
func (s *Store) VerifyKey(key string) (string, bool) {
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

// Revoke 吊销账号 (可恢复)。吊销即失效, 不需要客户端重新登录。
func (s *Store) Revoke(username string, revoked bool) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	a := s.byName[username]
	if a == nil {
		return ErrNoAccount
	}
	prev := a.Revoked
	a.Revoked = revoked
	if err := s.saveLocked(); err != nil {
		a.Revoked = prev
		return err
	}
	return nil
}

// Delete 删除账号, 其 API Key 立即失效。
func (s *Store) Delete(username string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	a := s.byName[username]
	if a == nil {
		return ErrNoAccount
	}
	delete(s.byName, username)
	delete(s.byKey, a.APIKey)
	if err := s.saveLocked(); err != nil {
		s.byName[username] = a
		s.byKey[a.APIKey] = a
		return err
	}
	return nil
}

// List 返回全部账号 (按创建时间升序)。不返回密码哈希。
func (s *Store) List() []Account {
	s.mu.RLock()
	defer s.mu.RUnlock()
	out := make([]Account, 0, len(s.byName))
	for _, a := range s.byName {
		out = append(out, Account{
			Username: a.Username, CreatedAt: a.CreatedAt, Revoked: a.Revoked,
			APIKey: MaskKey(a.APIKey),
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].CreatedAt.Before(out[j].CreatedAt) })
	return out
}

// saveLocked 原子写账号文件 (需持写锁)。
func (s *Store) saveLocked() error {
	accounts := make([]*Account, 0, len(s.byName))
	for _, a := range s.byName {
		accounts = append(accounts, a)
	}
	sort.Slice(accounts, func(i, j int) bool {
		return accounts[i].CreatedAt.Before(accounts[j].CreatedAt)
	})
	raw, err := json.MarshalIndent(fileFormat{Accounts: accounts}, "", "  ")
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

func newKey() (string, error) {
	buf := make([]byte, keyBytes)
	if _, err := rand.Read(buf); err != nil {
		return "", err
	}
	return "hqc_" + base64.RawURLEncoding.EncodeToString(buf), nil
}

// MaskKey 脱敏: 保留前缀与末 4 位, 供管理面/统计展示。
func MaskKey(key string) string {
	if len(key) <= 12 {
		return strings.Repeat("*", len(key))
	}
	return key[:8] + "…" + key[len(key)-4:]
}

package account

import (
	"os"
	"path/filepath"
	"sync"
	"testing"
)

func openTemp(t *testing.T) (*Store, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "accounts.json")
	s, err := Open(path)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	return s, path
}

func TestRegisterLoginVerify(t *testing.T) {
	s, _ := openTemp(t)

	a, err := s.Register("alice", "secret123", "")
	if err != nil {
		t.Fatalf("Register: %v", err)
	}
	if a.Username != "alice" || a.APIKey == "" {
		t.Fatalf("bad register result: %+v", a)
	}
	if len(a.APIKey) < 8 || a.APIKey[:4] != "hqc_" {
		t.Fatalf("api key 形状不对: %q", a.APIKey)
	}

	// 注册即登录: 密码能换回同一把 key。
	got, err := s.Login("alice", "secret123")
	if err != nil {
		t.Fatalf("Login: %v", err)
	}
	if got.APIKey != a.APIKey {
		t.Fatalf("Login 的 key 与注册不一致: %q vs %q", got.APIKey, a.APIKey)
	}

	if name, ok := s.VerifyKey(a.APIKey); !ok || name != "alice" {
		t.Fatalf("VerifyKey = %q,%v", name, ok)
	}
}

func TestRegisterRejectsDuplicateAndBadInput(t *testing.T) {
	s, _ := openTemp(t)
	if _, err := s.Register("bob", "secret123", ""); err != nil {
		t.Fatalf("Register: %v", err)
	}
	if _, err := s.Register("bob", "other1234", ""); err != ErrExists {
		t.Fatalf("重复注册应 ErrExists, got %v", err)
	}
	for _, u := range []string{"ab", "has space", "../evil", ""} {
		if _, err := s.Register(u, "secret123", ""); err != ErrBadUsername {
			t.Fatalf("用户名 %q 应 ErrBadUsername, got %v", u, err)
		}
	}
	if _, err := s.Register("carol", "12345", ""); err != ErrBadPassword {
		t.Fatalf("短密码应 ErrBadPassword, got %v", err)
	}
}

func TestInviteCodeRequired(t *testing.T) {
	s, _ := openTemp(t)
	s.InviteCode = "topsecret"
	if _, err := s.Register("dave", "secret123", ""); err != ErrInviteCode {
		t.Fatalf("无邀请码应 ErrInviteCode, got %v", err)
	}
	if _, err := s.Register("dave", "secret123", "wrong"); err != ErrInviteCode {
		t.Fatalf("错邀请码应 ErrInviteCode, got %v", err)
	}
	if _, err := s.Register("dave", "secret123", "topsecret"); err != nil {
		t.Fatalf("正确邀请码应通过: %v", err)
	}
}

func TestLoginWrongPasswordAndUnknownUser(t *testing.T) {
	s, _ := openTemp(t)
	if _, err := s.Register("erin", "secret123", ""); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Login("erin", "nope"); err != ErrNoAccount {
		t.Fatalf("错密码应 ErrNoAccount, got %v", err)
	}
	if _, err := s.Login("ghost", "whatever"); err != ErrNoAccount {
		t.Fatalf("不存在账号应 ErrNoAccount, got %v", err)
	}
}

func TestRevokeInvalidatesKeyAndLogin(t *testing.T) {
	s, _ := openTemp(t)
	a, err := s.Register("frank", "secret123", "")
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Revoke("frank", true); err != nil {
		t.Fatalf("Revoke: %v", err)
	}
	if _, ok := s.VerifyKey(a.APIKey); ok {
		t.Fatal("吊销后 key 应立即失效")
	}
	if _, err := s.Login("frank", "secret123"); err != ErrRevoked {
		t.Fatalf("吊销后登录应 ErrRevoked, got %v", err)
	}
	// 可恢复
	if err := s.Revoke("frank", false); err != nil {
		t.Fatal(err)
	}
	if _, ok := s.VerifyKey(a.APIKey); !ok {
		t.Fatal("解除吊销后 key 应恢复")
	}
}

func TestDeleteRemovesKey(t *testing.T) {
	s, _ := openTemp(t)
	a, err := s.Register("gina", "secret123", "")
	if err != nil {
		t.Fatal(err)
	}
	if err := s.Delete("gina"); err != nil {
		t.Fatalf("Delete: %v", err)
	}
	if _, ok := s.VerifyKey(a.APIKey); ok {
		t.Fatal("删除后 key 应失效")
	}
	if s.Len() != 0 {
		t.Fatalf("Len = %d, want 0", s.Len())
	}
	if err := s.Delete("gina"); err != ErrNoAccount {
		t.Fatalf("删除不存在账号应 ErrNoAccount, got %v", err)
	}
}

// 返回值必须是副本: 调用方改它不能影响库内那份。
func TestReturnedAccountIsCopy(t *testing.T) {
	s, _ := openTemp(t)
	a, err := s.Register("hank", "secret123", "")
	if err != nil {
		t.Fatal(err)
	}
	a.Revoked = true
	a.Username = "hijacked"
	if name, ok := s.VerifyKey(a.APIKey); !ok || name != "hank" {
		t.Fatalf("改副本污染了库里账号: %q,%v", name, ok)
	}

	got, _ := s.Login("hank", "secret123")
	got.Revoked = true
	if name, ok := s.VerifyKey(a.APIKey); !ok || name != "hank" {
		t.Fatalf("Login 返回值非副本: %q,%v", name, ok)
	}
}

func TestListMasksKeyAndHidesHash(t *testing.T) {
	s, _ := openTemp(t)
	a, _ := s.Register("ivy", "secret123", "")
	items := s.List()
	if len(items) != 1 {
		t.Fatalf("List len = %d", len(items))
	}
	it := items[0]
	if it.APIKey == a.APIKey {
		t.Fatal("List 不应返回明文 key")
	}
	if it.APIKey != MaskKey(a.APIKey) {
		t.Fatalf("List key = %q, want %q", it.APIKey, MaskKey(a.APIKey))
	}
	if it.Password != "" {
		t.Fatal("List 不应返回密码哈希")
	}
}

// 落盘用 0600; 重启后账号仍在 (含 key 与吊销状态)。
func TestPersistRoundTripAndMode(t *testing.T) {
	s, path := openTemp(t)
	a, _ := s.Register("jack", "secret123", "")
	if err := s.Revoke("jack", true); err != nil {
		t.Fatal(err)
	}

	info, err := os.Stat(path)
	if err != nil {
		t.Fatalf("账号文件未落盘: %v", err)
	}
	if perm := info.Mode().Perm(); perm != 0o600 {
		t.Fatalf("账号文件权限 = %o, want 600", perm)
	}

	s2, err := Open(path)
	if err != nil {
		t.Fatalf("重新 Open: %v", err)
	}
	if s2.Len() != 1 {
		t.Fatalf("重启后 Len = %d", s2.Len())
	}
	// 吊销状态随文件保留: key 仍应无效
	if _, ok := s2.VerifyKey(a.APIKey); ok {
		t.Fatal("重启后吊销未保留")
	}
}

func TestOpenMissingFileIsEmptyAndDoesNotWrite(t *testing.T) {
	path := filepath.Join(t.TempDir(), "nested", "accounts.json")
	s, err := Open(path)
	if err != nil {
		t.Fatalf("Open: %v", err)
	}
	if s.Len() != 0 {
		t.Fatalf("Len = %d", s.Len())
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("空库不应落盘")
	}
}

// 并发读写: Login/VerifyKey/List 与 Revoke 并行, race detector 下不应报警。
func TestConcurrentReadWriteNoRace(t *testing.T) {
	s, _ := openTemp(t)
	a, err := s.Register("kate", "secret123", "")
	if err != nil {
		t.Fatal(err)
	}
	var wg sync.WaitGroup
	for i := 0; i < 8; i++ {
		wg.Add(3)
		go func() {
			defer wg.Done()
			_, _ = s.Login("kate", "secret123")
		}()
		go func() {
			defer wg.Done()
			_, _ = s.VerifyKey(a.APIKey)
		}()
		go func() {
			defer wg.Done()
			_ = s.Revoke("kate", true)
			_ = s.Revoke("kate", false)
			_ = s.List()
		}()
	}
	wg.Wait()
}

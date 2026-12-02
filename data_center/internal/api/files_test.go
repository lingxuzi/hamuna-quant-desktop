package api

import (
	"crypto/sha256"
	"encoding/hex"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/store"
)

// mkPartition 造一个 date=/part.parquet 假分区。
func mkPartition(t *testing.T, root, dsDir, date, content string) {
	t.Helper()
	d := filepath.Join(root, dsDir, "date="+date)
	if err := os.MkdirAll(d, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(d, "part.parquet"), []byte(content), 0o644); err != nil {
		t.Fatal(err)
	}
}

// 文件端点：命中回归原字节 + sha 头；不存在 404；日期注入被拒。
func TestFilesServesPartition(t *testing.T) {
	root := t.TempDir()
	want := "PARQUET-BYTES"
	mkPartition(t, root, "kline_minute", "2026-08-17", want)
	s := &Server{root: root, cat: store.NewCatalog(root)}

	w := &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=minute&date=2026-08-17", nil))
	if w.status != 200 {
		t.Fatalf("应 200, 实际 %d (%s)", w.status, w.buf)
	}
	if string(w.buf) != want {
		t.Fatalf("字节不一致: %q", w.buf)
	}
	sum := sha256.Sum256([]byte(want))
	if got := w.Header().Get("X-Content-SHA256"); got != hex.EncodeToString(sum[:]) {
		t.Fatalf("sha 头不符: %s", got)
	}

	// 不存在的日期 → 404
	w = &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=minute&date=2026-01-01", nil))
	if w.status != 404 {
		t.Fatalf("缺日期应 404, 实际 %d", w.status)
	}

	// 路径注入（date 含 ..）→ 400，且绝不落到磁盘
	w = &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=minute&date=../../etc", nil))
	if w.status != 400 {
		t.Fatalf("非法 date 应 400, 实际 %d", w.status)
	}

	// dataset 越权（未知数据集）→ 400
	w = &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=../kline_minute&date=2026-08-17", nil))
	if w.status != 400 {
		t.Fatalf("非法 dataset 应 400, 实际 %d", w.status)
	}
}

// index：只回日期清单，绝不把未算过的 sha 编出来。
func TestFilesIndexListsDates(t *testing.T) {
	root := t.TempDir()
	mkPartition(t, root, "kline_minute", "2026-08-16", "a")
	mkPartition(t, root, "kline_minute", "2026-08-17", "b")
	s := &Server{root: root, cat: store.NewCatalog(root)}

	w := &recorder{}
	s.filesIndex(w, httptest.NewRequest("GET", "/v1/files/index?dataset=minute", nil))
	if w.status != 200 {
		t.Fatalf("应 200, 实际 %d (%s)", w.status, w.buf)
	}
	body := string(w.buf)
	for _, want := range []string{"2026-08-16", "2026-08-17", `"latest":"2026-08-17"`} {
		if !strings.Contains(body, want) {
			t.Fatalf("index 缺 %q: %s", want, body)
		}
	}
	// 没算过 sha 的日子，sha 表里不应出现
	if strings.Contains(body, `"2026-08-16":"`) {
		t.Fatalf("未计算 sha 不应出现: %s", body)
	}
}

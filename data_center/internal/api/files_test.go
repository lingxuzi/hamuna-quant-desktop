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

// 单文件数据集（除权 / 财务表）走同一端点，不带 date。
func TestFilesServesSingleFileDatasets(t *testing.T) {
	root := t.TempDir()
	// 除权：data/adj_factor/all.parquet
	if err := os.MkdirAll(filepath.Join(root, "adj_factor"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "adj_factor", "all.parquet"), []byte("ADJ"), 0o644); err != nil {
		t.Fatal(err)
	}
	// 财务：data/financials/income/part.parquet
	if err := os.MkdirAll(filepath.Join(root, "financials", "income"), 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(root, "financials", "income", "part.parquet"), []byte("INC"), 0o644); err != nil {
		t.Fatal(err)
	}
	s := &Server{root: root, cat: store.NewCatalog(root)}

	w := &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=adj_factor", nil))
	if w.status != 200 || string(w.buf) != "ADJ" {
		t.Fatalf("除权应 200+ADJ, 实际 %d %q", w.status, w.buf)
	}

	w = &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=financial&table=income", nil))
	if w.status != 200 || string(w.buf) != "INC" {
		t.Fatalf("财务应 200+INC, 实际 %d %q", w.status, w.buf)
	}

	// 表名注入 → 400，且绝不落到磁盘
	w = &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=financial&table=../../etc/passwd", nil))
	if w.status != 400 {
		t.Fatalf("非法 table 应 400, 实际 %d", w.status)
	}

	// table 只对 financial 有意义
	w = &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=adj_factor&table=x", nil))
	if w.status != 400 {
		t.Fatalf("非财务带 table 应 400, 实际 %d", w.status)
	}

	// 不存在的财务表 → 404
	w = &recorder{}
	s.files(w, httptest.NewRequest("GET", "/v1/files?dataset=financial&table=balance_sheet", nil))
	if w.status != 404 {
		t.Fatalf("缺表应 404, 实际 %d", w.status)
	}

	// index 标明 single，客户端据此不做日期差集
	w = &recorder{}
	s.filesIndex(w, httptest.NewRequest("GET", "/v1/files/index?dataset=adj_factor", nil))
	if w.status != 200 || !strings.Contains(string(w.buf), `"single":true`) {
		t.Fatalf("单文件 index 应标 single: %d %s", w.status, w.buf)
	}
}

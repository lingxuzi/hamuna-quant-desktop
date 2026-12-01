package watcher

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

// 稳定后重建的时间窗 — 全量回补时每分钟都有分区被改写, 若每 5s 就重建,
// 一次重建要几分钟, 重建会连轴转把 7.7G 的机器拖死。这里锁住两条闸门。
func TestShouldRebuildNeedsQuietAndInterval(t *testing.T) {
	now := time.Now()
	cases := []struct {
		name       string
		changed    bool
		lastChange time.Duration // 距上次变化
		lastBuild  time.Duration // 距上次重建
		want       bool
	}{
		{"无变化", false, 0, time.Hour, false},
		{"刚变化", true, 1 * time.Second, time.Hour, false},
		{"安静了但离上次重建太近", true, time.Minute, time.Minute, false},
		{"安静够久且间隔够", true, time.Minute, 10 * time.Minute, true},
	}
	for _, c := range cases {
		got := shouldRebuild(now, c.changed, now.Add(-c.lastChange), now.Add(-c.lastBuild))
		if got != c.want {
			t.Fatalf("%s: got %v want %v", c.name, got, c.want)
		}
	}
}

// 财务表 (financials/<table>/part.parquet) 不在 partition/single 清单里,
// 必须单独纳入 scan —— 否则新写入的财务表永远不触发重建, 客户端一直 404。
func TestScanTracksFinancialTables(t *testing.T) {
	root := t.TempDir()
	write := func(table, name string) {
		dir := filepath.Join(root, "financials", table)
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, name), []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
	}
	write("shares", "part.parquet")

	w := New(nil, root)
	seen := w.scan()
	if _, ok := seen["financial/shares"]; !ok {
		t.Fatalf("scan 未纳入 financials/shares, got %v", seen)
	}

	// 新加一张财务表 → changed() 应判定为新增变化
	w.seed()
	write("metrics", "part.parquet")
	if changed, reason := w.changed(); !changed {
		t.Fatalf("新增财务表 metrics 未触发变更, reason=%q", reason)
	}
}


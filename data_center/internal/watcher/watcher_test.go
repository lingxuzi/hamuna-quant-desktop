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
		name      string
		pending   bool
		lastChange time.Duration // 距上次变化
		lastBuild time.Duration // 距上次重建
		want      bool
	}{
		{"无未吸收写入", false, 0, time.Hour, false},
		{"刚变化", true, 1 * time.Second, time.Hour, false},
		{"安静了但离上次重建太近", true, time.Minute, time.Minute, false},
		{"安静够久且间隔够", true, time.Minute, 10 * time.Minute, true},
	}
	for _, c := range cases {
		got := shouldRebuild(now, c.pending, now.Add(-c.lastChange), now.Add(-c.lastBuild))
		if got != c.want {
			t.Fatalf("%s: got %v want %v", c.name, got, c.want)
		}
	}
}

// 回归: 写入停止后必须能等到安静窗口并重建。
//
// 旧实现把「与上次重建基线是否为同一份」当作「本轮有没有新变化」, 基线又只在
// 重建时推进 —— 于是那批未吸收的写入让 changed 永远为 true, lastChange 每轮被
// 重置, 快照再也不会重建 (线上 center 23 小时只建了 1 次, /v1/daily 停在昨天,
// /v1/files 已是今天)。这里按 5s 一轮模拟: 写 3 轮 → 停 → 应在 settleDelay 后重建。
func TestQuietAfterWritesStillRebuilds(t *testing.T) {
	root := t.TempDir()
	w := New(nil, root)
	base := time.Now()
	w.seed(base)

	write := func() {
		dir := filepath.Join(root, "kline_daily", "date=2026-12-03")
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		f := filepath.Join(dir, "part.parquet")
		if err := os.WriteFile(f, []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
		// Catalog.Partitions 读的是 part.parquet 的 mtime；显式改它, 免得同秒内
		// 多次写入看起来没变
		mt := base.Add(time.Duration(len(w.observed)) * time.Second)
		if err := os.Chtimes(f, mt, mt); err != nil {
			t.Fatal(err)
		}
	}

	interval := 5 * time.Second
	// 上界 = 3 轮写入 + settleDelay + minInterval, 留 10 轮余量
	rounds := 3 + int((settleDelay+minInterval)/interval) + 10
	got := false
	for i := 1; i <= rounds; i++ {
		now := base.Add(time.Duration(i) * interval)
		if i <= 3 {
			write()
		}
		if w.step(w.scan(), now) {
			got = true
			// 不得早于两闸中最长的那条
			if now.Sub(base) < minInterval {
				t.Fatalf("第 %d 轮就重建, 应至少隔 %v", i, minInterval)
			}
			break
		}
	}
	if !got {
		t.Fatalf("%d 轮内始终未重建: 快照会永远落后于 /v1/files", rounds)
	}
}

// 写入持续进行时不得重建 —— 否则重建与取数抢内存, 7.7G 机器会 OOM。
func TestContinuousWritesDoNotRebuild(t *testing.T) {
	root := t.TempDir()
	w := New(nil, root)
	base := time.Now()
	w.seed(base)

	interval := 5 * time.Second
	for i := 1; i <= 200; i++ { // 1000s 一直在写
		now := base.Add(time.Duration(i) * interval)
		dir := filepath.Join(root, "kline_minute", "date=2026-12-03")
		if err := os.MkdirAll(dir, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(dir, "part.parquet"), []byte("x"), 0o644); err != nil {
			t.Fatal(err)
		}
		mt := now.Add(-interval) // 每轮都在变
		if err := os.Chtimes(filepath.Join(dir, "part.parquet"), mt, mt); err != nil {
			t.Fatal(err)
		}
		if w.step(w.scan(), now) {
			t.Fatalf("持续写入时第 %d 轮触发了重建", i)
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

	// 新加一张财务表 → 视为未吸收的写入, 安静窗口过后应触发重建
	base := time.Now()
	w.seed(base)
	write("metrics", "part.parquet")
	// 两轮: 第一轮记录变化时刻, 第二轮 (安静够久) 才该重建
	w.step(w.scan(), base.Add(time.Second))
	now := base.Add(settleDelay + minInterval + time.Second)
	if !w.step(w.scan(), now) {
		t.Fatal("新增财务表 metrics 未触发重建")
	}
}

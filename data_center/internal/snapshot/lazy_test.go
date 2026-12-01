package snapshot

import (
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/hmcz/hquant-data-center/internal/store"
	"github.com/parquet-go/parquet-go"
)

// writePart 在 <root>/<ds>/date=<day>/part.parquet 写一个分区。
func writePart(t *testing.T, root, ds, day string, rows []store.DailyRow) string {
	t.Helper()
	dir := filepath.Join(store.NewCatalog(root).DatasetDir(ds), "date="+day)
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	p := filepath.Join(dir, "part.parquet")
	if err := parquet.WriteFile(p, rows); err != nil {
		t.Fatal(err)
	}
	return p
}

func daily(sym string, day int32) store.DailyRow {
	return store.DailyRow{Symbol: sym, Date: day, Close: float64(day)}
}

// Len / MaxDate 必须只读元信息，不触发解码。
func TestLazyVecMetadataNoDecode(t *testing.T) {
	root := t.TempDir()
	writePart(t, root, store.DatasetDaily, "2026-01-02", []store.DailyRow{daily("A", 20455)})
	parts, _ := store.NewCatalog(root).Partitions(store.DatasetDaily)

	decoded := 0
	v := newLazyVec(store.DatasetDaily, parts, func(r *store.DailyRow) string { return r.Symbol },
		costDaily, false, newPartCache(1<<30), newRowCounts())
	v.parts[0].lazy.symOf = func(r *store.DailyRow) string { decoded++; return r.Symbol }

	if v.Len() != 1 {
		t.Fatalf("Len=%d", v.Len())
	}
	if v.MaxDate() == 0 {
		t.Fatal("MaxDate 为 0")
	}
	if decoded != 0 {
		t.Fatalf("Len/MaxDate 触发了 symbol 解码 %d 次", decoded)
	}
	// 真正的 Walk 才解码
	n := 0
	v.Walk(nil, 0, 0, func(*store.DailyRow) bool { n++; return true })
	if n != 1 || decoded != 1 {
		t.Fatalf("Walk n=%d decoded=%d", n, decoded)
	}
}

// 预算小到装不下两个分区时，先访问的会被淘汰。
func TestLazyVecEviction(t *testing.T) {
	root := t.TempDir()
	writePart(t, root, store.DatasetDaily, "2026-01-02", []store.DailyRow{daily("A", 20455)})
	writePart(t, root, store.DatasetDaily, "2026-01-03", []store.DailyRow{daily("B", 20456)})
	parts, _ := store.NewCatalog(root).Partitions(store.DatasetDaily)

	// 预算 = 一个分区（1 行 × costDaily）
	cache := newPartCache(costDaily)
	v := newLazyVec(store.DatasetDaily, parts, func(r *store.DailyRow) string { return r.Symbol },
		costDaily, false, cache, newRowCounts())

	walk := func() {
		v.Walk(nil, 0, 0, func(*store.DailyRow) bool { return true })
	}
	walk()
	if _, _, n := cache.stats(); n != 1 {
		t.Fatalf("预算仅容一个分区, 驻留应为 1, 实际 %d", n)
	}
	// 再走一遍仍能拿到全部 2 行数据（淘汰不影响正确性）
	total := 0
	v.Walk(nil, 0, 0, func(*store.DailyRow) bool { total++; return true })
	if total != 2 {
		t.Fatalf("淘汰后遍历仍应返回 2 行, 实际 %d", total)
	}
}

// 分区被改写（mtime 变）后 key 变，读到的是新内容。
func TestLazyVecMTimeInvalidation(t *testing.T) {
	root := t.TempDir()
	ds := store.DatasetDaily
	p := writePart(t, root, ds, "2026-01-02", []store.DailyRow{daily("A", 20455)})
	cache := newPartCache(1 << 30)
	rc := newRowCounts()

	parts, _ := store.NewCatalog(root).Partitions(ds)
	v1 := newLazyVec(ds, parts, func(r *store.DailyRow) string { return r.Symbol }, costDaily, false, cache, rc)
	var got string
	v1.Walk(nil, 0, 0, func(r *store.DailyRow) bool { got = r.Symbol; return true })
	if got != "A" {
		t.Fatalf("首读 = %q", got)
	}

	// 改写分区：内容换成 B，并把 mtime 往前推以免同纳秒
	if err := parquet.WriteFile(p, []store.DailyRow{daily("B", 20455)}); err != nil {
		t.Fatal(err)
	}
	future := time.Now().Add(2 * time.Second)
	_ = os.Chtimes(p, future, future)

	parts2, _ := store.NewCatalog(root).Partitions(ds)
	v2 := newLazyVec(ds, parts2, func(r *store.DailyRow) string { return r.Symbol }, costDaily, false, cache, rc)
	v2.Walk(nil, 0, 0, func(r *store.DailyRow) bool { got = r.Symbol; return true })
	if got != "B" {
		t.Fatalf("分区改写后应读到 B, 实际 %q", got)
	}
}

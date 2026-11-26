package snapshot

import (
	"fmt"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/store"
)

// 造两个分区：day10 / day11，各两只票。
func fixture() []*partEntry[store.DailyRow] {
	mk := func(day int32, syms ...string) *partEntry[store.DailyRow] {
		rows := make([]store.DailyRow, len(syms))
		for i, s := range syms {
			rows[i] = store.DailyRow{Symbol: s, Date: day, Close: float64(day)}
		}
		return &partEntry[store.DailyRow]{rows: rows, bySym: indexBySymbol(rows,
			func(r *store.DailyRow) string { return r.Symbol })}
	}
	return []*partEntry[store.DailyRow]{
		mk(10, "A.SZ", "B.SZ"),
		mk(11, "A.SZ", "B.SZ"),
	}
}

func collect(v *Vec[store.DailyRow], syms []string, start, end int32) []string {
	var out []string
	v.Walk(syms, start, end, func(r *store.DailyRow) bool {
		out = append(out, fmt.Sprintf("%s@%d", r.Symbol, r.Date))
		return true
	})
	return out
}

func eq(a, b []string) bool {
	if len(a) != len(b) {
		return false
	}
	for i := range a {
		if a[i] != b[i] {
			return false
		}
	}
	return true
}

func TestVecWalk(t *testing.T) {
	v := newVec(fixture(), func(r *store.DailyRow) int32 { return r.Date })

	cases := []struct {
		name  string
		syms  []string
		start int32
		end   int32
		want  []string
	}{
		{"全部", nil, 0, 0, []string{"A.SZ@10", "B.SZ@10", "A.SZ@11", "B.SZ@11"}},
		{"单日", nil, 10, 10, []string{"A.SZ@10", "B.SZ@10"}},
		{"只给 start", nil, 11, 0, []string{"A.SZ@11", "B.SZ@11"}},
		{"只给 end", nil, 0, 10, []string{"A.SZ@10", "B.SZ@10"}},
		{"只给 symbol", []string{"A.SZ"}, 0, 0, []string{"A.SZ@10", "A.SZ@11"}},
		{"symbol + 单日", []string{"B.SZ"}, 11, 11, []string{"B.SZ@11"}},
		{"不存在的 symbol", []string{"Z.SZ"}, 0, 0, nil},
		{"区间外", nil, 20, 30, nil},
	}
	for _, c := range cases {
		got := collect(v, c.syms, c.start, c.end)
		if !eq(got, c.want) {
			t.Errorf("%s: got %v want %v", c.name, got, c.want)
		}
	}
}

// Walk 必须在 fn 返回 false 时立刻停下 —— 分页和 limit 都依赖这一点。
func TestVecWalkEarlyStop(t *testing.T) {
	v := newVec(fixture(), func(r *store.DailyRow) int32 { return r.Date })
	n := 0
	v.Walk(nil, 0, 0, func(*store.DailyRow) bool {
		n++
		return n < 2
	})
	if n != 2 {
		t.Errorf("提前停止应只访问 2 行, 实际 %d", n)
	}
}

func TestVecLen(t *testing.T) {
	v := newVec(fixture(), func(r *store.DailyRow) int32 { return r.Date })
	if v.Len() != 4 {
		t.Errorf("Len 应为 4, 实际 %d", v.Len())
	}
	var nilVec *Vec[store.DailyRow]
	if nilVec.Len() != 0 {
		t.Error("nil Vec 的 Len 应为 0")
	}
}

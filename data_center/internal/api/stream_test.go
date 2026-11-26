package api

import (
	"encoding/json"
	"fmt"
	"net/http"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

// fakeVec 造一个 n 行、同一天的 Vec，用于测试分页与序列化。
func fakeVec(n int) *snapshot.Vec[store.DailyRow] {
	rows := make([]store.DailyRow, n)
	for i := range rows {
		rows[i] = store.DailyRow{Symbol: fmt.Sprintf("S%d.SZ", i), Date: 20743}
	}
	return snapshot.NewTestVec(rows)
}

func parse(t *testing.T, body []byte) []dailyOut {
	t.Helper()
	var out []dailyOut
	if err := json.Unmarshal(body, &out); err != nil {
		t.Fatalf("非法 JSON %q: %v", body, err)
	}
	return out
}

func TestStreamWalkPagination(t *testing.T) {
	v := fakeVec(10)

	w1 := &recorder{}
	if n := streamWalk(w1, v, nil, 0, 0, 4, 0, toDailyOut); n != 4 {
		t.Fatalf("第 1 页应有 4 行, 实际 %d", n)
	}
	w2 := &recorder{}
	if n := streamWalk(w2, v, nil, 0, 0, 4, 4, toDailyOut); n != 4 {
		t.Fatalf("第 2 页应有 4 行, 实际 %d", n)
	}
	// 末页只剩 2 行，少于 limit 即表示结束
	w3 := &recorder{}
	if n := streamWalk(w3, v, nil, 0, 0, 4, 8, toDailyOut); n != 2 {
		t.Fatalf("末页应有 2 行, 实际 %d", n)
	}
	w4 := &recorder{}
	if n := streamWalk(w4, v, nil, 0, 0, 4, 100, toDailyOut); n != 0 {
		t.Fatalf("越界应返回 0 行, 实际 %d", n)
	}
	if string(w4.buf) != "[]" {
		t.Fatalf("越界应返回空数组, 实际 %q", w4.buf)
	}
}

// 分页不能漏行也不能重行。
func TestStreamWalkNoOverlap(t *testing.T) {
	v := fakeVec(9)
	seen := map[string]int{}
	for off := 0; off < 12; off += 3 {
		w := &recorder{}
		streamWalk(w, v, nil, 0, 0, 3, off, toDailyOut)
		for _, r := range parse(t, w.buf) {
			seen[r.Symbol]++
		}
	}
	if len(seen) != 9 {
		t.Fatalf("应覆盖 9 只票, 实际 %d", len(seen))
	}
	for sym, c := range seen {
		if c != 1 {
			t.Errorf("%s 出现 %d 次, 应为 1", sym, c)
		}
	}
}

func TestStreamWalkEmpty(t *testing.T) {
	w := &recorder{}
	if n := streamWalk(w, fakeVec(0), nil, 0, 0, 100, 0, toDailyOut); n != 0 {
		t.Fatalf("空 Vec 应返回 0 行, 实际 %d", n)
	}
	if string(w.buf) != "[]" {
		t.Fatalf("空 Vec 应输出 [], 实际 %q", w.buf)
	}
}

// 序列化输出必须是扁平数组，且日期是 YYYY-MM-DD。
func TestStreamWalkShape(t *testing.T) {
	w := &recorder{}
	streamWalk(w, fakeVec(2), nil, 0, 0, 100, 0, toDailyOut)
	rows := parse(t, w.buf)
	if len(rows) != 2 {
		t.Fatalf("应有 2 行, 实际 %d", len(rows))
	}
	if rows[0].Date != "2026-10-17" {
		t.Errorf("日期格式应为 YYYY-MM-DD, 实际 %q", rows[0].Date)
	}
	if rows[0].Symbol != "S0.SZ" {
		t.Errorf("symbol 不对: %q", rows[0].Symbol)
	}
}

// streamSlice 的分页契约与 streamWalk 一致: offset 跳过前 N 行, limit 封顶。
func TestStreamSlicePagination(t *testing.T) {
	rows := []adjOut{{Symbol: "A"}, {Symbol: "B"}, {Symbol: "C"}, {Symbol: "D"}, {Symbol: "E"}}

	w1 := &recorder{}
	if n := streamSlice(w1, rows, 2, 0); n != 2 {
		t.Fatalf("第 1 页应有 2 行, 实际 %d", n)
	}
	w2 := &recorder{}
	if n := streamSlice(w2, rows, 2, 2); n != 2 {
		t.Fatalf("第 2 页应有 2 行, 实际 %d", n)
	}
	// 末页 1 行 < limit 即结束
	w3 := &recorder{}
	if n := streamSlice(w3, rows, 2, 4); n != 1 {
		t.Fatalf("末页应有 1 行, 实际 %d", n)
	}
	// 越界 → 空数组
	w4 := &recorder{}
	if n := streamSlice(w4, rows, 2, 99); n != 0 {
		t.Fatalf("越界应返回 0 行, 实际 %d", n)
	}
	if string(w4.buf) != "[]" {
		t.Fatalf("越界应返回空数组, 实际 %q", w4.buf)
	}

	// 翻完两页不能漏行也不能重行
	seen := map[string]int{}
	for _, off := range []int{0, 2, 4} {
		w := &recorder{}
		streamSlice(w, rows, 2, off)
		for _, r := range parse(t, w.buf) {
			seen[r.Symbol]++
		}
	}
	if len(seen) != 5 {
		t.Fatalf("应覆盖 5 行, 实际 %d", len(seen))
	}
	for sym, c := range seen {
		if c != 1 {
			t.Errorf("%s 出现 %d 次, 应为 1", sym, c)
		}
	}
}

// recorder 是最小的 ResponseWriter 替代品。
type recorder struct {
	hdr    http.Header
	buf    []byte
	status int
}

func (r *recorder) Header() http.Header {
	if r.hdr == nil {
		r.hdr = http.Header{}
	}
	return r.hdr
}
func (r *recorder) WriteHeader(code int) { r.status = code }
func (r *recorder) Write(b []byte) (int, error) {
	r.buf = append(r.buf, b...)
	return len(b), nil
}

package api

import (
	"encoding/json"
	"net/http/httptest"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

// 带 symbols 的财务请求不能就地过滤快照里的共享切片。
//
// rows[:0] + append 会改写底层数组 —— 全市场分批同步（5584 只切成多批）时，
// 每批都拿上一批的结果做基础，实测丢 883 只标的。这里断言：① 带过滤请求返回
// 正确行；② 再查一次不带过滤，快照仍是完整的。
func TestFinancialSymbolFilterDoesNotMutateSnapshot(t *testing.T) {
	rows := []map[string]any{
		{"symbol": "000001.SZ", "roe": 12.5},
		{"symbol": "000002.SZ", "roe": 3.1},
		{"symbol": "600519.SH", "roe": 30.2},
	}
	s := &Server{snap: snapshot.NewTestSnapshotWithFinancial(
		map[string][]map[string]any{"metrics": rows},
	)}

	w := &recorder{}
	s.financial(w, httptest.NewRequest("GET",
		"/v1/financial?table=metrics&symbols=000002.SZ&limit=10", nil))
	var got []map[string]any
	if err := json.Unmarshal(w.buf, &got); err != nil {
		t.Fatalf("非法 JSON %q: %v", w.buf, err)
	}
	if len(got) != 1 || got[0]["symbol"] != "000002.SZ" {
		t.Fatalf("过滤结果错误: %v", got)
	}

	// 快照必须完好：过滤请求不该动它
	saved := s.snap.Current().Financial["metrics"]
	if len(saved) != 3 {
		t.Fatalf("快照被就地改写: 剩 %d 行, 应为 3", len(saved))
	}
	if saved[0]["symbol"] != "000001.SZ" || saved[2]["symbol"] != "600519.SH" {
		t.Fatalf("快照内容被污染: %v", saved)
	}

	// 再来一次不带 symbols 的请求，应看到全部 3 行
	w2 := &recorder{}
	s.financial(w2, httptest.NewRequest("GET", "/v1/financial?table=metrics&limit=10", nil))
	var all []map[string]any
	if err := json.Unmarshal(w2.buf, &all); err != nil {
		t.Fatalf("非法 JSON %q: %v", w2.buf, err)
	}
	if len(all) != 3 {
		t.Fatalf("全量请求应返回 3 行, 实际 %d", len(all))
	}
}

// 未知财务表必须 404，且不能把 table 拼进文件路径（曾可 ../../ 逃出 data/）。
func TestFinancialUnknownTable(t *testing.T) {
	s := &Server{snap: snapshot.NewTestSnapshotWithFinancial(
		map[string][]map[string]any{"metrics": {{"symbol": "000001.SZ"}}},
	)}
	for _, table := range []string{"../../etc", "income", "..%2F..%2Fetc"} {
		w := &recorder{}
		s.financial(w, httptest.NewRequest("GET", "/v1/financial?table="+table, nil))
		if w.status != 404 {
			t.Errorf("table=%s 应 404, 实际 %d", table, w.status)
		}
	}
}

var _ = store.DatasetFinancial

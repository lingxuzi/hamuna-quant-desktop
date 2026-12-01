package store

import (
	"path/filepath"
	"testing"

	"github.com/parquet-go/parquet-go"
)

// 构造按 symbol 有序、跨多个行组的 MinuteRow 文件, 验证 ReadRowsBySymbols 只取目标
// symbol 且结果与全量过滤一致 (行组统计跳读不能漏数据)。
func TestReadRowsBySymbolsMatchesFullFilter(t *testing.T) {
	symbols := []string{"000001.SZ", "000002.SZ", "000004.SZ", "600000.SH", "600519.SH"}
	var rows []MinuteRow
	for _, s := range symbols {
		for m := 0; m < 20; m++ { // 每个 symbol 20 分钟
			rows = append(rows, MinuteRow{Symbol: s, Datetime: int64(m), Close: float64(m)})
		}
	}
	path := filepath.Join(t.TempDir(), "part.parquet")
	// 每行组 15 行 → 100 行拆成多个行组, 逼出跨行组场景
	if err := parquet.WriteFile(path, rows, parquet.MaxRowsPerRowGroup(15)); err != nil {
		t.Fatal(err)
	}

	symOf := func(r *MinuteRow) string { return r.Symbol }

	// 全量读作基准
	full, err := ReadRows[MinuteRow](path)
	if err != nil {
		t.Fatal(err)
	}

	cases := []map[string]struct{}{
		{"600519.SH": {}},                  // 单个靠后 symbol
		{"000001.SZ": {}},                  // 单个靠前
		{"000001.SZ": {}, "600519.SH": {}}, // 跨首尾 (多行组)
		{"000004.SZ": {}, "600000.SH": {}}, // 中间相邻
		{"999999.XX": {}},                  // 不存在 → 空
	}
	for _, want := range cases {
		got, err := ReadRowsBySymbols(path, want, symOf)
		if err != nil {
			t.Fatalf("want=%v: %v", want, err)
		}
		// 期望: 全量里 symbol ∈ want 的行
		var exp []MinuteRow
		for _, r := range full {
			if _, ok := want[r.Symbol]; ok {
				exp = append(exp, r)
			}
		}
		if len(got) != len(exp) {
			t.Fatalf("want=%v 行数 got=%d exp=%d", want, len(got), len(exp))
		}
		for i := range got {
			if got[i] != exp[i] {
				t.Fatalf("want=%v 第%d行 got=%v exp=%v", want, i, got[i], exp[i])
			}
		}
	}
}

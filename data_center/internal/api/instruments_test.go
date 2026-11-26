package api

import (
	"encoding/json"
	"net/http/httptest"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

func strp(s string) *string   { return &s }
func f64p(f float64) *float64 { return &f }

// instruments 的可空列必须「NULL 就不出现」，不能变成 ""/0。
// 本机维表里 listing_date 有 2655 行、tick_size 有 2910 行是 NULL；少了这个约束，
// 客户端会把「源里没有」写成「中心说不存在」，新股无涨跌幅窗口判定直接失效。
func TestInstrumentsOmitsNullColumns(t *testing.T) {
	s := &Server{snap: snapshot.NewTestSnapshotWithInstruments([]store.InstrumentRow{
		{
			Symbol: "000001.SZ", Name: "平安银行", Code: "000001",
			Exchange: "SZ", Region: "CN", Type: "stock",
			// 全 NULL：三列都不该出现
		},
		{
			Symbol: "920992.BJ", Name: "中科美菱", Code: "920992",
			Exchange: "BJ", Region: "CN", Type: "stock",
			ListingDate: strp("2022-10-18"), TotalShares: f64p(96730934),
			FloatShares: f64p(49017283), TickSize: f64p(0.01),
		},
	})}

	w := &recorder{}
	s.instruments(w, httptest.NewRequest("GET", "/v1/instruments?limit=10", nil))

	var rows []map[string]any
	if err := json.Unmarshal(w.buf, &rows); err != nil {
		t.Fatalf("非法 JSON %q: %v", w.buf, err)
	}
	if len(rows) != 2 {
		t.Fatalf("应有 2 行, 实际 %d", len(rows))
	}
	for _, k := range []string{"listing_date", "total_shares", "float_shares", "tick_size"} {
		if _, ok := rows[0][k]; ok {
			t.Errorf("NULL 的 %s 不该出现在 JSON 里, 实际 %v", k, rows[0][k])
		}
		if _, ok := rows[1][k]; !ok {
			t.Errorf("有值的 %s 必须出现, 实际缺失", k)
		}
	}
	if rows[1]["listing_date"] != "2022-10-18" || rows[1]["tick_size"] != 0.01 {
		t.Errorf("有值列内容错误: %v", rows[1])
	}
}

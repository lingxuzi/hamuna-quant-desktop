package api

import (
	"encoding/json"
	"net/http/httptest"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

// 资产路由：?asset=index 必须真的切到指数向量，不能静默返回股票数据。
// 这条锁死「daily?asset=index ≠ daily」，也锁死不支持的 asset 要 400。
func TestDailyRoutesByAsset(t *testing.T) {
	stock := snapshot.NewTestVecDated(
		[][]store.DailyRow{{{Symbol: "600000.SH", Date: 20000, Close: 10}}},
		func(r *store.DailyRow) int32 { return r.Date }, nil,
	)
	index := snapshot.NewTestVecDated(
		[][]store.DailyRow{{{Symbol: "000001.SH", Date: 20000, Close: 3000}}},
		func(r *store.DailyRow) int32 { return r.Date }, nil,
	)
	s := &Server{snap: snapshot.NewTestSnapshotDated(stock, index)}
	day := formatDate(20000)
	q := "&start=" + day + "&end=" + day

	// asset 缺省 = 股票
	var rows []map[string]any
	w := &recorder{}
	s.daily(w, httptest.NewRequest("GET", "/v1/daily?"+q, nil))
	if err := json.Unmarshal(w.buf, &rows); err != nil {
		t.Fatalf("非法 JSON %q: %v", w.buf, err)
	}
	if len(rows) != 1 || rows[0]["symbol"] != "600000.SH" {
		t.Fatalf("缺省 asset 应返回股票, 实际 %v", rows)
	}

	// asset=index → 指数
	w = &recorder{}
	s.daily(w, httptest.NewRequest("GET", "/v1/daily?asset=index&"+q, nil))
	rows = nil
	if err := json.Unmarshal(w.buf, &rows); err != nil {
		t.Fatalf("非法 JSON %q: %v", w.buf, err)
	}
	if len(rows) != 1 || rows[0]["symbol"] != "000001.SH" {
		t.Fatalf("asset=index 应返回指数, 实际 %v", rows)
	}

	// 不支持的 asset → 400
	w = &recorder{}
	s.daily(w, httptest.NewRequest("GET", "/v1/daily?asset=bond", nil))
	if w.status != 400 {
		t.Fatalf("不支持的 asset 应 400, 实际 %d (%s)", w.status, w.buf)
	}
}

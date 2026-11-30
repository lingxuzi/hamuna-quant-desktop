package api

import (
	"net/http/httptest"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

// ETF 分钟与股票同构：/v1/minute?asset=etf 读正式分区，
// /v1/full_minute?asset=etf 走「当日瞬态优先、正式兜底」。

func etfRows(day int32, n int) []store.MinuteRow {
	rows := make([]store.MinuteRow, 0, n)
	for i := 0; i < n; i++ {
		rows = append(rows, store.MinuteRow{
			Symbol:   "510300.SH",
			Datetime: int64(day)*86400*1_000_000 + int64(i)*60*1_000_000,
		})
	}
	return rows
}

func etfSnapshot(formalDays, intradayDays [][]store.MinuteRow) *snapshot.Snapshot {
	dateOf := func(r *store.MinuteRow) int32 { return int32(r.Datetime / (86400 * 1_000_000)) }
	symOf := func(r *store.MinuteRow) string { return r.Symbol }
	var formal, intraday *snapshot.Vec[store.MinuteRow]
	if len(formalDays) > 0 {
		formal = snapshot.NewTestVecDated(formalDays, dateOf, symOf)
	}
	if len(intradayDays) > 0 {
		intraday = snapshot.NewTestVecDated(intradayDays, dateOf, symOf)
	}
	return snapshot.NewTestSnapshotETF(formal, intraday)
}

func TestMinuteAssetETFReadsFormalPartitions(t *testing.T) {
	s := &Server{snap: etfSnapshot([][]store.MinuteRow{etfRows(20000, 3), etfRows(20001, 2)}, nil)}

	w := &recorder{}
	s.minute(w, httptest.NewRequest("GET",
		"/v1/minute?asset=etf&symbols=510300.SH&start="+formatDate(20001), nil))
	rows := parseMinutes(t, w.buf)
	if len(rows) != 2 || rows[0].Symbol != "510300.SH" {
		t.Fatalf("asset=etf 应读到正式分区 2 行, 实际 %d: %s", len(rows), w.buf)
	}
}

func TestFullMinuteAssetETFPrefersIntraday(t *testing.T) {
	s := &Server{snap: etfSnapshot(
		[][]store.MinuteRow{etfRows(20000, 3)},
		[][]store.MinuteRow{etfRows(20001, 5)},
	)}

	// 无日期 → 瞬态最新一天
	w := &recorder{}
	s.fullMinute(w, httptest.NewRequest("GET", "/v1/full_minute?asset=etf&symbols=510300.SH", nil))
	rows := parseMinutes(t, w.buf)
	if len(rows) != 5 || rows[0].Datetime[:10] != formatDate(20001) {
		t.Fatalf("asset=etf 无日期应取瞬态 %s 的 5 行, 实际 %d: %s",
			formatDate(20001), len(rows), w.buf)
	}

	// 历史日期 → 瞬态没有就退到正式分区
	w2 := &recorder{}
	s.fullMinute(w2, httptest.NewRequest("GET",
		"/v1/full_minute?asset=etf&symbols=510300.SH&date="+formatDate(20000), nil))
	if rows2 := parseMinutes(t, w2.buf); len(rows2) != 3 {
		t.Fatalf("asset=etf 历史日应退到正式分区 3 行, 实际 %d: %s", len(rows2), w2.buf)
	}
}

func TestFullMinuteAssetETFFallsBackWhenNoIntraday(t *testing.T) {
	s := &Server{snap: etfSnapshot([][]store.MinuteRow{etfRows(20000, 3), etfRows(20001, 2)}, nil)}

	w := &recorder{}
	s.fullMinute(w, httptest.NewRequest("GET", "/v1/full_minute?asset=etf&symbols=510300.SH", nil))
	rows := parseMinutes(t, w.buf)
	if len(rows) != 2 || rows[0].Datetime[:10] != formatDate(20001) {
		t.Fatalf("无瞬态应退到正式分区最新一天 2 行, 实际 %d: %s", len(rows), w.buf)
	}
}

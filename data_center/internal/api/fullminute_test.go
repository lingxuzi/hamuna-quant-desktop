package api

import (
	"encoding/json"
	"net/http/httptest"
	"testing"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

func parseMinutes(t *testing.T, body []byte) []minuteOut {
	t.Helper()
	var out []minuteOut
	if err := json.Unmarshal(body, &out); err != nil {
		t.Fatalf("非法 JSON %q: %v", body, err)
	}
	return out
}

// fakeSnapshot 造两天分钟数据（各 4 行），最新日 = day(20001)。
func fakeMinuteServer() *Server {
	day := func(d int32) []store.MinuteRow {
		rows := make([]store.MinuteRow, 0, 4)
		for i := 0; i < 4; i++ {
			rows = append(rows, store.MinuteRow{
				Symbol:   "000001.SZ",
				Datetime: int64(d)*86400*1_000_000 + int64(i)*60*1_000_000,
			})
		}
		return rows
	}
	dateOf := func(r *store.MinuteRow) int32 { return int32(r.Datetime / (86400 * 1_000_000)) }
	symOf := func(r *store.MinuteRow) string { return r.Symbol }
	v := snapshot.NewTestVecDated(
		[][]store.MinuteRow{day(20000), day(20001)}, dateOf, symOf,
	)
	return &Server{snap: snapshot.NewTestSnapshot(v, 20001)}
}

// fullMinute 必须锚到单日：无 date 时取最新分区，绝不能退化成全历史。
func TestFullMinuteAnchorsToSingleDay(t *testing.T) {
	s := fakeMinuteServer()

	// 无 date/start/end → 最新分区
	w := &recorder{}
	s.fullMinute(w, httptest.NewRequest("GET", "/v1/full_minute?symbols=000001.SZ&limit=10", nil))
	rows := parseMinutes(t, w.buf)
	if len(rows) != 4 {
		t.Fatalf("应只返回最新一天的 4 行, 实际 %d", len(rows))
	}
	if rows[0].Datetime[:10] != formatDate(20001) {
		t.Errorf("应锚到最新分区 %s, 实际 %s", formatDate(20001), rows[0].Datetime[:10])
	}

	// 显式 date → 该日
	w2 := &recorder{}
	s.fullMinute(w2, httptest.NewRequest("GET",
		"/v1/full_minute?symbols=000001.SZ&date="+formatDate(20000)+"&limit=10", nil))
	rows2 := parseMinutes(t, w2.buf)
	if len(rows2) != 4 || rows2[0].Datetime[:10] != formatDate(20000) {
		t.Fatalf("应返回 %s 的 4 行, 实际 %d 行", formatDate(20000), len(rows2))
	}

	// 无数据的日子 → 空数组，不能回退成全历史
	w3 := &recorder{}
	s.fullMinute(w3, httptest.NewRequest("GET", "/v1/full_minute?symbols=000001.SZ&date=1999-01-01", nil))
	if string(w3.buf) != "[]" {
		t.Fatalf("无数据日应返回 [], 实际 %q", w3.buf)
	}
}

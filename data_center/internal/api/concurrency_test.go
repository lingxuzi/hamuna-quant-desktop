package api

import (
	"net/http/httptest"
	"testing"
)

func TestMinuteRequestHeavy(t *testing.T) {
	cases := []struct {
		name    string
		symbols []string
		start   int32
		end     int32
		heavy   bool
	}{
		{"单票短窗=轻", []string{"600519.SH"}, 20000, 20002, false},
		{"全市场无日期=重", nil, 0, 0, true},
		{"只给start=重", []string{"600519.SH"}, 20000, 0, true},
		{"1000票×1日=轻", make([]string, 1000), 20000, 20000, false},
		{"1000票×5日=重", make([]string, 1000), 20000, 20004, true},
		{"5000票×1日=重", make([]string, 5000), 20000, 20000, true},
	}
	for _, c := range cases {
		if got := minuteRequestHeavy(c.symbols, c.start, c.end); got != c.heavy {
			t.Errorf("%s: got heavy=%v want %v", c.name, got, c.heavy)
		}
	}
}

// 重请求在槽耗尽后必须立即被拒(非阻塞), 释放后又能拿到。
func TestAcquireMinuteSlotNonBlocking(t *testing.T) {
	cap := cap(minuteSem)
	// 占满所有槽
	releases := make([]func(), 0, cap)
	for i := 0; i < cap; i++ {
		rel, ok := acquireMinuteSlot(true)
		if !ok {
			t.Fatalf("第 %d 个重请求应拿到槽", i)
		}
		releases = append(releases, rel)
	}
	// 再要一个: 必须立即失败, 不能阻塞
	rel, ok := acquireMinuteSlot(true)
	if ok {
		t.Fatalf("槽满时重请求应被拒, 却拿到了")
	}
	_ = rel
	// 释放一个后可再拿
	releases[0]()
	rel2, ok2 := acquireMinuteSlot(true)
	if !ok2 {
		t.Fatalf("释放后应能再拿到槽")
	}
	// 清理: 释放全部已占槽, 避免污染后续测试 (共享包级 minuteSem)
	for _, r := range releases[1:] {
		r()
	}
	rel2()
}

// 小请求从不抢槽、从不阻塞, 即便槽被占满。
func TestAcquireMinuteSlotLightAlwaysPasses(t *testing.T) {
	capc := cap(minuteSem)
	for i := 0; i < capc; i++ {
		acquireMinuteSlot(true) // 占满
	}
	if _, ok := acquireMinuteSlot(false); !ok {
		t.Fatalf("小请求应在槽满时仍然放行")
	}
	// 清理: 排空
	for i := 0; i < capc; i++ {
		<-minuteSem
	}
}

func TestWriteBusySetsRetryAfter(t *testing.T) {
	w := httptest.NewRecorder()
	writeBusy(w)
	if w.Code != 503 {
		t.Fatalf("got %d want 503", w.Code)
	}
	if w.Header().Get("Retry-After") == "" {
		t.Fatalf("缺 Retry-After 头")
	}
}

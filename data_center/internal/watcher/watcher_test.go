package watcher

import (
	"testing"
	"time"
)

// 稳定后重建的时间窗 — 全量回补时每分钟都有分区被改写, 若每 5s 就重建,
// 一次重建要几分钟, 重建会连轴转把 7.7G 的机器拖死。这里锁住两条闸门。
func TestShouldRebuildNeedsQuietAndInterval(t *testing.T) {
	now := time.Now()
	cases := []struct {
		name       string
		changed    bool
		lastChange time.Duration // 距上次变化
		lastBuild  time.Duration // 距上次重建
		want       bool
	}{
		{"无变化", false, 0, time.Hour, false},
		{"刚变化", true, 1 * time.Second, time.Hour, false},
		{"安静了但离上次重建太近", true, time.Minute, time.Minute, false},
		{"安静够久且间隔够", true, time.Minute, 10 * time.Minute, true},
	}
	for _, c := range cases {
		got := shouldRebuild(now, c.changed, now.Add(-c.lastChange), now.Add(-c.lastBuild))
		if got != c.want {
			t.Fatalf("%s: got %v want %v", c.name, got, c.want)
		}
	}
}


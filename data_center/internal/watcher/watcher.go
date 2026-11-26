// Package watcher 轮询 parquet 目录，发现变化时触发快照重建。
//
// 为什么用轮询而不是 inotify：数据写入是「每天一次、每次若干分区」，5s 延迟
// 完全够用；inotify 在容器里跨 bind mount 不可靠，且 Python 侧的原子写是
// 临时文件 + rename，会触发 CREATE/MOVED_TO 两种事件，处理起来比轮询复杂。
package watcher

import (
	"context"
	"log/slog"
	"os"
	"time"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

// 轮询间隔 — 5s 是「客户端几乎无感」与「服务端开销可忽略」的折中。
const defaultInterval = 5 * time.Second

type Watcher struct {
	snap     *snapshot.Snapshot
	cat      *store.Catalog
	interval time.Duration
	// 上次见到的 (dataset, date) → mtime，用于判断新分区与历史修正
	seen map[string]time.Time
}

func New(snap *snapshot.Snapshot, root string) *Watcher {
	return &Watcher{
		snap:     snap,
		cat:      store.NewCatalog(root),
		interval: defaultInterval,
		seen:     make(map[string]time.Time),
	}
}

// Run 阻塞运行直到 ctx 取消。启动时先全量构建一次，之后按间隔轮询。
func (w *Watcher) Run(ctx context.Context) {
	if err := w.snap.Rebuild(); err != nil {
		slog.Error("启动时快照构建失败（继续重试）", "err", err)
	}
	w.seed()

	t := time.NewTicker(w.interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-t.C:
			if changed, reason := w.changed(); changed {
				slog.Info("检测到数据变化，重建快照", "reason", reason)
				if err := w.snap.Rebuild(); err != nil {
					slog.Error("重建失败，保留旧快照", "err", err)
					continue
				}
				w.seed()
			}
		}
	}
}

// seed 记录当前全部分区的 mtime，作为下一次比对的基线。
func (w *Watcher) seed() {
	m := make(map[string]time.Time)
	for _, ds := range []string{
		store.DatasetDaily, store.DatasetMinute, store.DatasetDepth5,
	} {
		parts, err := w.cat.Partitions(ds)
		if err != nil {
			continue
		}
		for _, p := range parts {
			m[ds+"/"+p.Date] = p.MTime
		}
	}
	for _, ds := range []string{store.DatasetAdjFactor, store.DatasetInstruments} {
		if p, err := w.cat.SingleFile(ds); err == nil {
			if info, err := statMTime(p); err == nil {
				m[ds] = info
			}
		}
	}
	w.seen = m
}

// changed 比对当前分区与基线：新分区、分区消失、mtime 变大都算变化。
func (w *Watcher) changed() (bool, string) {
	now := make(map[string]time.Time)
	for _, ds := range []string{
		store.DatasetDaily, store.DatasetMinute, store.DatasetDepth5,
	} {
		parts, err := w.cat.Partitions(ds)
		if err != nil {
			continue
		}
		for _, p := range parts {
			now[ds+"/"+p.Date] = p.MTime
		}
	}
	for _, ds := range []string{store.DatasetAdjFactor, store.DatasetInstruments} {
		if p, err := w.cat.SingleFile(ds); err == nil {
			if info, err := statMTime(p); err == nil {
				now[ds] = info
			}
		}
	}

	for k, v := range now {
		old, ok := w.seen[k]
		if !ok {
			return true, "新增 " + k
		}
		if v.After(old) {
			return true, "改写 " + k
		}
	}
	for k := range w.seen {
		if _, ok := now[k]; !ok {
			return true, "移除 " + k
		}
	}
	return false, ""
}

func statMTime(path string) (time.Time, error) {
	info, err := os.Stat(path)
	if err != nil {
		return time.Time{}, err
	}
	return info.ModTime(), nil
}

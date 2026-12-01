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

// 批量写入时的退避：全量回补每分钟都在重写几十个分钟分区，而一次全量重建
// 要几分钟、瞬时堆到十几 GB。看到变化就重建等于让重建任务无缝连轴转，
// 7.7G 的机器会直接被拖死。所以要求「安静了」才重建，且两次重建之间留间隔。
const (
	settleDelay = 30 * time.Second
	minInterval = 5 * time.Minute
)

// 分区型数据集（date=*）与单文件数据集。集中一处，seed 与 changed 共用，
// 避免两份清单漂移 —— 曾经加数据集只改了一处，导致新数据永远不触发重建。
var (
	partitionDatasets = []string{
		store.DatasetDaily, store.DatasetDailyIndex, store.DatasetDailyETF,
		store.DatasetMinute, store.DatasetMinuteETF,
		store.DatasetMinuteIndex, store.DatasetIntradayMinute,
		store.DatasetETFIntradayMin,
		store.DatasetDepth5,
	}
	singleDatasets = []string{
		store.DatasetAdjFactor, store.DatasetAdjFactorETF,
		store.DatasetInstruments, store.DatasetInstrumentsIdx, store.DatasetInstrumentsETF,
	}
)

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
	lastBuild, lastChange := time.Now(), time.Time{}

	t := time.NewTicker(w.interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-t.C:
			changed, reason := w.changed()
			if changed {
				lastChange = now
			}
			if !shouldRebuild(now, changed, lastChange, lastBuild) {
				continue
			}
			slog.Info("数据已静止，重建快照", "reason", reason)
			if err := w.snap.Rebuild(); err != nil {
				slog.Error("重建失败，保留旧快照", "err", err)
				continue
			}
			lastBuild, lastChange = now, time.Time{}
			w.seed()
		}
	}
}

// shouldRebuild 决定这一轮要不要重建。
//
// 正在收数据时不要重建: 等写入安静下来再一次性吸收, 否则每 5s 一次全量重建
// 会与取数抢 CPU/内存, 且重建本身要几分钟, 永远追不上写入。
func shouldRebuild(now time.Time, changed bool, lastChange, lastBuild time.Time) bool {
	if !changed || now.Sub(lastChange) < settleDelay {
		return false
	}
	return now.Sub(lastBuild) >= minInterval
}

// seed 记录当前全部分区的 mtime，作为下一次比对的基线。
func (w *Watcher) seed() {
	w.seen = w.scan()
}

// changed 比对当前分区与基线：新分区、分区消失、mtime 变大都算变化。
func (w *Watcher) changed() (bool, string) {
	now := w.scan()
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

// scan 扫出「数据集/日期（或单文件）→ mtime」的当前全量视图。
func (w *Watcher) scan() map[string]time.Time {
	m := make(map[string]time.Time)
	for _, ds := range partitionDatasets {
		parts, err := w.cat.Partitions(ds)
		if err != nil {
			continue
		}
		for _, p := range parts {
			m[ds+"/"+p.Date] = p.MTime
		}
	}
	for _, ds := range singleDatasets {
		if p, err := w.cat.SingleFile(ds); err == nil {
			if info, err := statMTime(p); err == nil {
				m[ds] = info
			}
		}
	}
	// 财务表是 data/financials/<table>/part.parquet —— 既不是 date 分区也不是
	// single 文件, 漏扫会让新写/改写的财务表 (shares/metrics…) 永远不被 serve
	// 装载, 客户端一直 404。逐表按 mtime 纳入监控, key 前缀区分于上面的数据集。
	if tables, err := w.cat.FinancialTables(); err == nil {
		for _, t := range tables {
			if p, err := w.cat.FinancialPath(t); err == nil {
				if info, err := statMTime(p); err == nil {
					m["financial/"+t] = info
				}
			}
		}
	}
	return m
}

func statMTime(path string) (time.Time, error) {
	info, err := os.Stat(path)
	if err != nil {
		return time.Time{}, err
	}
	return info.ModTime(), nil
}

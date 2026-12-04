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
	// absorbed: 上次成功重建时吸收的视图。与它不同 = 有写入还没进快照。
	absorbed map[string]time.Time
	// observed: 上一轮轮询看到的视图。与它不同 = 数据还在变, 现在重建会追尾。
	//
	// 两个基线必须分开。用同一个基线（历史上的真实 bug）: 基线只在重建时推进,
	// 于是任何一次未吸收的写入都会让「与基线不同」在之后每一轮再次成立,
	// lastChange 被每 5s 重置一次, 安静窗口永远等不到 —— 快照 23 小时不重建,
	// /v1/daily 停在昨天而 /v1/files 已经是今天。
	observed   map[string]time.Time
	lastChange time.Time
	lastBuild  time.Time
}

func New(snap *snapshot.Snapshot, root string) *Watcher {
	return &Watcher{
		snap:     snap,
		cat:      store.NewCatalog(root),
		interval: defaultInterval,
		absorbed: make(map[string]time.Time),
		observed: make(map[string]time.Time),
	}
}

// Run 阻塞运行直到 ctx 取消。启动时先全量构建一次，之后按间隔轮询。
func (w *Watcher) Run(ctx context.Context) {
	if err := w.snap.Rebuild(); err != nil {
		slog.Error("启动时快照构建失败（继续重试）", "err", err)
	}
	w.seed(time.Now())

	t := time.NewTicker(w.interval)
	defer t.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case now := <-t.C:
			cur := w.scan()
			if !w.step(cur, now) {
				continue
			}
			slog.Info("数据已静止，重建快照")
			if err := w.snap.Rebuild(); err != nil {
				slog.Error("重建失败，保留旧快照", "err", err)
				continue
			}
			w.absorb(now)
		}
	}
}

// step 用本轮视图推进状态，返回是否应该重建。纯逻辑（不读盘、不重建），
// 测试按虚拟时钟逐轮喂入即可覆盖时序。
func (w *Watcher) step(cur map[string]time.Time, now time.Time) bool {
	if !sameTimes(cur, w.observed) {
		w.lastChange = now
		w.observed = cur
	}
	pending := !sameTimes(cur, w.absorbed)
	return shouldRebuild(now, pending, w.lastChange, w.lastBuild)
}

// absorb 重建成功后调用：这份视图已进快照，重建基线移到这。
func (w *Watcher) absorb(now time.Time) {
	w.absorbed, w.lastBuild = w.observed, now
	w.lastChange = time.Time{}
}

// shouldRebuild 决定这一轮要不要重建。
//
// 正在收数据时不要重建: 等写入安静下来再一次性吸收, 否则每 5s 一次全量重建
// 会与取数抢 CPU/内存, 且重建本身要几分钟, 永远追不上写入。
//
// pending（有未吸收的写入）与「本轮有没有新变化」是两件事: 写入停下来之后，
// 每一轮都不再有新变化，但快照仍然缺那批数据，必须继续走到这里。
func shouldRebuild(now time.Time, pending bool, lastChange, lastBuild time.Time) bool {
	if !pending || now.Sub(lastChange) < settleDelay {
		return false
	}
	return now.Sub(lastBuild) >= minInterval
}

// sameTimes 比较两次扫描的视图 (dataset/date → mtime)。
func sameTimes(a, b map[string]time.Time) bool {
	if len(a) != len(b) {
		return false
	}
	for k, v := range a {
		ov, ok := b[k]
		if !ok || !v.Equal(ov) {
			return false
		}
	}
	return true
}

// seed 记录当前视图为基线（启动或重建后）。
func (w *Watcher) seed(now time.Time) {
	w.observed = w.scan()
	w.absorbed = w.observed
	w.lastBuild = now
	w.lastChange = time.Time{}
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

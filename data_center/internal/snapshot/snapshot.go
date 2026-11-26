// Package snapshot 维护所有数据集的内存只读副本。
//
// 单进程内的读全部走原子指针交换（atomic.Pointer），读路径无锁：
// 请求拿到一个不可变快照，watcher 构建新快照后整体替换。这比 RWMutex 更适合
// 「读极多、写极少（每天一次）」的形态 —— 5000 QPS 下不会有任何锁竞争。
package snapshot

import (
	"log/slog"
	"os"
	"sync"
	"sync/atomic"
	"time"

	"github.com/hmcz/hquant-data-center/internal/store"
)

// microsPerDay 用于把分钟时间戳折算成日期。
const microsPerDay = 86400 * 1_000_000

// Data 是一份不可变的数据快照。字段全部只读，替换时整体丢弃。
type Data struct {
	Daily     *Vec[store.DailyRow]
	Minute    *Vec[store.MinuteRow]
	Depth5    *Vec[store.Depth5Row]
	AdjFactor []store.AdjFactorRow

	// 小表也放进快照。以前 instruments/financial 每个请求现读 parquet:
	// 维表 12.8ms、metrics 23.6ms —— 6s 轮询下等于每分钟几十次无谓解码,
	// 且和「读路径只碰内存」的设计自相矛盾。整表几十万行, 常驻更便宜。
	Instruments []store.InstrumentRow
	Financial   map[string][]map[string]any // 表名 → 行

	LoadedAt      time.Time
	DailyMinDate  int32
	DailyMaxDate  int32
	MinuteMinDate int32
	MinuteMaxDate int32
}

// Snapshot 持有当前有效的 Data，并负责按需重建。
type Snapshot struct {
	root    string
	cat     *store.Catalog
	ptr     atomic.Pointer[Data]
	mu      sync.Mutex // 只串行化重建，不参与读路径
	builds  atomic.Int64
	lastErr atomic.Pointer[error]

	// 分区级缓存：只重读 mtime 变了的分区。只在 mu 保护下访问。
	dailyParts  *partStore[store.DailyRow]
	minuteParts *partStore[store.MinuteRow]
	depth5Parts *partStore[store.Depth5Row]
	adjMTime    time.Time
	adjRows     []store.AdjFactorRow

	// 单文件小表：按 mtime 判断要不要重读。
	instrumentsMTime time.Time
	instruments      []store.InstrumentRow
	financialMTime   map[string]time.Time        // 表名 → mtime
	financial        map[string][]map[string]any // 表名 → 行
}

func New(root string) *Snapshot {
	s := &Snapshot{
		root:           root,
		cat:            store.NewCatalog(root),
		dailyParts:     newPartStore[store.DailyRow](),
		minuteParts:    newPartStore[store.MinuteRow](),
		depth5Parts:    newPartStore[store.Depth5Row](),
		financialMTime: make(map[string]time.Time),
		financial:      make(map[string][]map[string]any),
	}
	s.ptr.Store(&Data{LoadedAt: time.Now()})
	return s
}

// Current 返回当前快照 —— 读路径唯一入口，无锁。
func (s *Snapshot) Current() *Data { return s.ptr.Load() }

// NewTestSnapshot 仅供测试：用给定的分钟向量与最新日期造一份快照，
// 免去读盘。daily/depth5/adj 留空。
func NewTestSnapshot(minute *Vec[store.MinuteRow], minuteMax int32) *Snapshot {
	s := New("")
	s.ptr.Store(&Data{Minute: minute, MinuteMaxDate: minuteMax, LoadedAt: time.Now()})
	return s
}

// NewTestSnapshotWithInstruments 仅供测试：直接塞一份维表快照。
func NewTestSnapshotWithInstruments(rows []store.InstrumentRow) *Snapshot {
	s := New("")
	s.ptr.Store(&Data{Instruments: rows, LoadedAt: time.Now()})
	return s
}

// NewTestSnapshotWithFinancial 仅供测试：直接塞一份财务表快照。
func NewTestSnapshotWithFinancial(tables map[string][]map[string]any) *Snapshot {
	s := New("")
	s.ptr.Store(&Data{Financial: tables, LoadedAt: time.Now()})
	return s
}

// Builds 返回累计重建次数（用于 /healthz 判断 watcher 是否在工作）。
func (s *Snapshot) Builds() int64 { return s.builds.Load() }

// Err 返回最近一次构建失败的原因，nil 表示上次构建成功。
func (s *Snapshot) Err() error {
	if p := s.lastErr.Load(); p != nil {
		return *p
	}
	return nil
}

// Rebuild 重建快照。分区级缓存让「只有一天变了」的代价从 ~19s 降到毫秒级。
// 并发调用会串行化 —— 后到者直接返回，避免重复劳动。
func (s *Snapshot) Rebuild() error {
	if !s.mu.TryLock() {
		return nil // 已有构建在进行，跳过本次
	}
	defer s.mu.Unlock()

	start := time.Now()
	d, err := s.load()
	if err != nil {
		s.lastErr.Store(&err)
		slog.Error("快照重建失败", "err", err)
		return err
	}
	s.lastErr.Store(nil)
	s.ptr.Store(d)
	s.builds.Add(1)
	slog.Info("快照重建完成",
		"daily", d.Daily.Len(), "minute", d.Minute.Len(),
		"adj", len(d.AdjFactor), "depth5", d.Depth5.Len(),
		"耗时", time.Since(start).Round(time.Millisecond))
	return nil
}

func (s *Snapshot) load() (*Data, error) {
	d := &Data{LoadedAt: time.Now()}

	dparts, err := s.dailyParts.build(s.cat, store.DatasetDaily, true,
		func(r *store.DailyRow) string { return r.Symbol })
	if err != nil {
		return nil, err
	}
	d.Daily = newVec(dparts, func(r *store.DailyRow) int32 { return r.Date })

	mparts, err := s.minuteParts.build(s.cat, store.DatasetMinute, true,
		func(r *store.MinuteRow) string { return r.Symbol })
	if err != nil {
		return nil, err
	}
	d.Minute = newVec(mparts, func(r *store.MinuteRow) int32 { return int32(r.Datetime / microsPerDay) })

	// adj_factor：单文件，按 mtime 判断要不要重读
	if p, err := s.cat.SingleFile(store.DatasetAdjFactor); err == nil {
		if info, statErr := os.Stat(p); statErr == nil {
			if info.ModTime().Equal(s.adjMTime) && s.adjRows != nil {
				d.AdjFactor = s.adjRows
			} else if rows, rerr := store.ReadRows[store.AdjFactorRow](p); rerr == nil {
				d.AdjFactor = rows
				s.adjRows = rows
				s.adjMTime = info.ModTime()
			} else {
				slog.Warn("adj_factor 读取失败", "err", rerr)
			}
		}
	}

	// depth5：无 symbol 索引（日终定版，客户端按日期整批取）
	if kparts, err := s.depth5Parts.build(s.cat, store.DatasetDepth5, false, nil); err == nil {
		d.Depth5 = newVec(kparts, func(*store.Depth5Row) int32 { return 0 })
	} else {
		slog.Warn("depth5 读取失败", "err", err)
	}

	s.loadInstruments(d)
	s.loadFinancial(d)

	d.DailyMinDate, d.DailyMaxDate = spanOf(dparts, func(r *store.DailyRow) int32 { return r.Date })
	d.MinuteMinDate, d.MinuteMaxDate = spanOf(mparts,
		func(r *store.MinuteRow) int32 { return int32(r.Datetime / microsPerDay) })
	return d, nil
}

// loadInstruments 把小表读进快照，按 mtime 判断要不要重读。
//
// 读失败保留上一次的副本 —— 维表整表替换时 mtime 会先变后稳定, 中间那一瞬
// 读到半个文件不该让客户端突然拿不到标的池。
func (s *Snapshot) loadInstruments(d *Data) {
	p, err := s.cat.SingleFile(store.DatasetInstruments)
	if err != nil {
		d.Instruments = s.instruments
		return
	}
	info, err := os.Stat(p)
	if err != nil {
		d.Instruments = s.instruments
		return
	}
	if info.ModTime().Equal(s.instrumentsMTime) && s.instruments != nil {
		d.Instruments = s.instruments
		return
	}
	rows, err := store.ReadRows[store.InstrumentRow](p)
	if err != nil {
		slog.Warn("instruments 读取失败, 沿用上一份", "err", err)
		d.Instruments = s.instruments
		return
	}
	s.instruments = rows
	s.instrumentsMTime = info.ModTime()
	d.Instruments = rows
}

// loadFinancial 把各财务表读进快照。表清单每次重建都扫一遍（目录很小），
// 逐表按 mtime 决定要不要重读。
func (s *Snapshot) loadFinancial(d *Data) {
	tables, err := s.cat.FinancialTables()
	if err != nil {
		slog.Warn("财务表清单读取失败, 沿用上一份", "err", err)
		d.Financial = s.financial
		return
	}
	out := make(map[string][]map[string]any, len(tables))
	for _, table := range tables {
		p, perr := s.cat.FinancialPath(table)
		if perr != nil {
			continue
		}
		info, serr := os.Stat(p)
		if serr != nil {
			continue
		}
		if mt, ok := s.financialMTime[table]; ok && mt.Equal(info.ModTime()) {
			if rows, ok := s.financial[table]; ok {
				out[table] = rows
				continue
			}
		}
		rows, rerr := store.ReadDynamicRows(p)
		if rerr != nil {
			slog.Warn("财务表读取失败, 沿用上一份", "table", table, "err", rerr)
			if rows, ok := s.financial[table]; ok {
				out[table] = rows
			}
			continue
		}
		out[table] = rows
		s.financial[table] = rows
		s.financialMTime[table] = info.ModTime()
	}
	// 表被删掉时也要把缓存清掉，不留在内存里
	for table := range s.financial {
		if _, keep := out[table]; !keep {
			delete(s.financial, table)
			delete(s.financialMTime, table)
		}
	}
	d.Financial = out
}

// spanOf 返回分区列表的首末日期（分区按日期升序）。
func spanOf[T any](parts []*partEntry[T], dateOf func(*T) int32) (int32, int32) {
	if len(parts) == 0 {
		return 0, 0
	}
	first := partDate(parts[0], dateOf)
	last := partDate(parts[len(parts)-1], dateOf)
	return first, last
}

func partDate[T any](p *partEntry[T], dateOf func(*T) int32) int32 {
	if len(p.rows) == 0 {
		return 0
	}
	return dateOf(&p.rows[0])
}

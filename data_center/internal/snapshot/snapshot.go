// Package snapshot 维护所有数据集的只读视图。
//
// 单进程内的读全部走原子指针交换（atomic.Pointer），读路径无锁：
// 请求拿到一个不可变的快照，watcher 构建新快照后整体替换。这比 RWMutex 更适合
// 「读极多、写极少（每天一次）」的形态 —— 5000 QPS 下不会有任何锁竞争。
//
// 分区行数据不常驻：Vec 只持分区元信息，行数据按需解码进全局 LRU（见 cache.go）。
// 常驻的只有小表（维表 / 除权因子 / 财务）—— 它们几十万行，整表读比按需便宜。
package snapshot

import (
	"log/slog"
	"os"
	"strconv"
	"sync"
	"sync/atomic"
	"time"

	"github.com/hmcz/hquant-data-center/internal/store"
)

// microsPerDay 用于把分钟时间戳折算成日期。
const microsPerDay = 86400 * 1_000_000

// defaultBudgetBytes 默认内存预算 2GB。服务器有 7.6GB 但还有十几个别的容器，
// 给中心 2GB 留足余量；可通过 CENTER_SNAPSHOT_BUDGET_MB 调。
const defaultBudgetBytes int64 = 2 << 30

// 每行驻留字节的粗略估算（实测 MinuteRow 98B + 索引 17B，DailyRow ≈188B）。
// 只用于 LRU 预算换算，不追求精确。
const (
	costDaily   int64 = 200
	costMinute  int64 = 120
	costDepth5  int64 = 130
	costUnknown int64 = 200
)

// Data 是一份不可变的数据快照。字段全部只读，替换时整体丢弃。
type Data struct {
	Daily     *Vec[store.DailyRow]
	Minute    *Vec[store.MinuteRow]
	Depth5    *Vec[store.Depth5Row]
	AdjFactor []store.AdjFactorRow

	// 资产维度（指数 / ETF）。指数日K 563 只 × 258 天 ≈ 5.8 万行，ETF 65 天
	// ≈ 11 万行 —— 相比股票日K 都不大，但单独成 Vec 才能按资产路由。
	DailyIndex        *Vec[store.DailyRow]
	DailyETF          *Vec[store.DailyRow]
	MinuteETF         *Vec[store.MinuteRow]
	MinuteIndex       *Vec[store.MinuteRow] // 盘中瞬态；收盘后为空
	IntradayMinute    *Vec[store.MinuteRow] // 盘中瞬态；收盘后为空
	IntradayMinuteETF *Vec[store.MinuteRow] // ETF 盘中瞬态；收盘后为空
	AdjETF            []store.AdjFactorRow

	// 小表常驻：维表整表 12.8ms、财务表 23.6ms，6s 轮询下现读等于每分钟几十次
	// 无谓解码，且和「读路径只碰内存」的设计自相矛盾。
	Instruments      []store.InstrumentRow
	InstrumentsIndex []store.InstrumentsSlimRow
	InstrumentsETF   []store.InstrumentsSlimRow
	Financial        map[string][]map[string]any // 表名 → 行

	LoadedAt      time.Time
	DailyMinDate  int32
	DailyMaxDate  int32
	MinuteMinDate int32
	MinuteMaxDate int32
}

// Snapshot 持有当前有效的 Data，并负责按需重建。
type Snapshot struct {
	root   string
	cat    *store.Catalog
	ptr    atomic.Pointer[Data]
	mu     sync.Mutex // 只串行化重建，不参与读路径
	builds atomic.Int64
	// 构建失败的原因。atomic.Pointer[error] 会装一个 *error 包裹，这里用
	// atomic.Value 更直观；保持原来的公开语义（Err() 返回 error）。
	lastErr atomic.Pointer[error]

	cache  *partCache
	counts *rowCounts

	adjMTime            time.Time
	adjRows             []store.AdjFactorRow
	adjETFMTime         time.Time
	adjETFRows          []store.AdjFactorRow
	instrumentsMTime    time.Time
	instruments         []store.InstrumentRow
	instrumentsIdxMTime time.Time
	instrumentsIdx      []store.InstrumentsSlimRow
	instrumentsETFMTime time.Time
	instrumentsETF      []store.InstrumentsSlimRow
	financialMTime      map[string]time.Time        // 表名 → mtime
	financial           map[string][]map[string]any // 表名 → 行
}

// Options 是 New 的可选参数。
type Options struct {
	// BudgetBytes 是分区行数据的 LRU 预算；<=0 用默认 2GB。
	BudgetBytes int64
}

// New 创建快照服务。预算从 CENTER_SNAPSHOT_BUDGET_MB 读（命令行优先，见 main.go）。
func New(root string, opts ...Options) *Snapshot {
	budget := defaultBudgetBytes
	if v := os.Getenv("CENTER_SNAPSHOT_BUDGET_MB"); v != "" {
		if mb, err := strconv.ParseInt(v, 10, 64); err == nil && mb > 0 {
			budget = mb << 20
		} else {
			slog.Warn("CENTER_SNAPSHOT_BUDGET_MB 非法，用默认 2GB", "value", v)
		}
	}
	if len(opts) > 0 && opts[0].BudgetBytes > 0 {
		budget = opts[0].BudgetBytes
	}
	s := &Snapshot{
		root:           root,
		cat:            store.NewCatalog(root),
		cache:          newPartCache(budget),
		counts:         newRowCounts(),
		financialMTime: make(map[string]time.Time),
		financial:      make(map[string][]map[string]any),
	}
	s.ptr.Store(&Data{LoadedAt: time.Now()})
	return s
}

// Current 返回当前快照 —— 读路径唯一入口，无锁。
func (s *Snapshot) Current() *Data { return s.ptr.Load() }

// CacheStats 返回分区缓存占用（字节）、预算与驻留分区数，给控制台/健康检查。
func (s *Snapshot) CacheStats() (used, max int64, partitions int) {
	return s.cache.stats()
}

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

// NewTestSnapshotDated 仅供测试：塞入股票 / 指数两条日K向量，验证 asset 路由。
func NewTestSnapshotDated(stock, index *Vec[store.DailyRow]) *Snapshot {
	s := New("")
	s.ptr.Store(&Data{Daily: stock, DailyIndex: index, LoadedAt: time.Now()})
	return s
}

// NewTestSnapshotETF 仅供测试：塞入 ETF 正式分钟与 ETF 盘中瞬态两条向量，
// 验证 /v1/full_minute?asset=etf 的「瞬态优先、正式兜底」路由。
func NewTestSnapshotETF(formal, intraday *Vec[store.MinuteRow]) *Snapshot {
	s := New("")
	s.ptr.Store(&Data{MinuteETF: formal, IntradayMinuteETF: intraday, LoadedAt: time.Now()})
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

// Rebuild 重建快照。分区元信息（日期 / 行数）每次重建都重新扫，行数据仍留在
// LRU 里（key 带 mtime，未改写的分区直接命中）。并发调用会串行化 —— 后到者
// 直接返回，避免重复劳动。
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
	used, max, n := s.cache.stats()
	slog.Info("快照重建完成",
		"daily", d.Daily.Len(), "minute", d.Minute.Len(),
		"adj", len(d.AdjFactor), "depth5", d.Depth5.Len(),
		"缓存MB", used>>20, "预算MB", max>>20, "驻留分区", n,
		"耗时", time.Since(start).Round(time.Millisecond))
	return nil
}

func (s *Snapshot) load() (*Data, error) {
	d := &Data{LoadedAt: time.Now()}

	dparts, derr := s.cat.Partitions(store.DatasetDaily)
	if derr != nil {
		return nil, derr
	}
	minuteParts, merr := s.cat.Partitions(store.DatasetMinute)
	if merr != nil {
		return nil, merr
	}
	symOfDaily := func(r *store.DailyRow) string { return r.Symbol }
	symOfMinute := func(r *store.MinuteRow) string { return r.Symbol }

	d.Daily = newLazyVec(store.DatasetDaily, dparts, symOfDaily, costDaily, false, s.cache, s.counts)
	d.Minute = newLazyVec(store.DatasetMinute, minuteParts, symOfMinute, costMinute, true, s.cache, s.counts)

	// 指数/ETF/瞬态：数据量小或常空，同样按需解码即可，读失败不阻塞主数据。
	// 分钟类 filterable=true（大分区按 symbol 行组窄读）；日K 小分区走全量+缓存。
	d.DailyIndex = lazyOptional(s, store.DatasetDailyIndex, symOfDaily, costDaily, false)
	d.DailyETF = lazyOptional(s, store.DatasetDailyETF, symOfDaily, costDaily, false)
	d.MinuteETF = lazyOptional(s, store.DatasetMinuteETF, symOfMinute, costMinute, true)
	d.MinuteIndex = lazyOptional(s, store.DatasetMinuteIndex, symOfMinute, costMinute, true)
	d.IntradayMinute = lazyOptional(s, store.DatasetIntradayMinute, symOfMinute, costMinute, true)
	d.IntradayMinuteETF = lazyOptional(s, store.DatasetETFIntradayMin, symOfMinute, costMinute, true)

	// depth5：无 symbol 索引（日终定版，客户端按日期整批取）
	d.Depth5 = lazyOptional[store.Depth5Row](s, store.DatasetDepth5, nil, costDepth5, false)

	// adj_factor / adj_factor_etf：单文件，按 mtime 判断要不要重读
	d.AdjFactor, s.adjRows, s.adjMTime = loadAdjFile(s.cat, store.DatasetAdjFactor,
		s.adjRows, s.adjMTime)
	d.AdjETF, s.adjETFRows, s.adjETFMTime = loadAdjFile(s.cat, store.DatasetAdjFactorETF,
		s.adjETFRows, s.adjETFMTime)

	s.loadInstruments(d)
	s.loadFinancial(d)

	d.DailyMinDate, d.DailyMaxDate = spanOf(d.Daily)
	d.MinuteMinDate, d.MinuteMaxDate = spanOf(d.Minute)
	return d, nil
}

// lazyOptional 建一个按需解码的 Vec；分区清单读不到就是空 Vec。
func lazyOptional[T any](s *Snapshot, ds string, symOf func(*T) string, cost int64, filterable bool) *Vec[T] {
	parts, err := s.cat.Partitions(ds)
	if err != nil {
		slog.Warn("分区清单读取失败, 该数据集本轮为空", "dataset", ds, "err", err)
		return nil
	}
	return newLazyVec(ds, parts, symOf, cost, filterable, s.cache, s.counts)
}

// loadAdjFile 读单文件除权因子；文件缺失返回上一份（nil 也行）。
func loadAdjFile(cat *store.Catalog, dataset string, prev []store.AdjFactorRow,
	prevMTime time.Time) ([]store.AdjFactorRow, []store.AdjFactorRow, time.Time) {
	p, err := cat.SingleFile(dataset)
	if err != nil {
		return prev, prev, prevMTime
	}
	info, statErr := os.Stat(p)
	if statErr != nil {
		return prev, prev, prevMTime
	}
	if info.ModTime().Equal(prevMTime) && prev != nil {
		return prev, prev, prevMTime
	}
	rows, rerr := store.ReadRows[store.AdjFactorRow](p)
	if rerr != nil {
		slog.Warn(dataset+" 读取失败", "err", rerr)
		return prev, prev, prevMTime
	}
	return rows, rows, info.ModTime()
}

// loadInstruments 把小表读进快照，按 mtime 判断要不要重读。
//
// 读失败保留上一次的副本 —— 维表整表替换时 mtime 会先变后稳定, 中间那一瞬
// 读到半个文件不该让客户端突然拿不到标的池。
func (s *Snapshot) loadInstruments(d *Data) {
	if rows, mt, ok := loadSlimOrFull(s.cat, store.DatasetInstruments,
		s.instrumentsMTime, s.instruments); ok {
		s.instruments, s.instrumentsMTime = rows, mt
	}
	d.Instruments = s.instruments

	if rows, mt, ok := loadSlim(s.cat, store.DatasetInstrumentsIdx,
		s.instrumentsIdxMTime, s.instrumentsIdx); ok {
		s.instrumentsIdx, s.instrumentsIdxMTime = rows, mt
	}
	d.InstrumentsIndex = s.instrumentsIdx

	if rows, mt, ok := loadSlim(s.cat, store.DatasetInstrumentsETF,
		s.instrumentsETFMTime, s.instrumentsETF); ok {
		s.instrumentsETF, s.instrumentsETFMTime = rows, mt
	}
	d.InstrumentsETF = s.instrumentsETF
}

// loadSlimOrFull 读股票维表（13 列）。返回 (rows, mtime, 是否需要更新缓存)。
func loadSlimOrFull(cat *store.Catalog, dataset string, prevMTime time.Time,
	prev []store.InstrumentRow) ([]store.InstrumentRow, time.Time, bool) {
	p, err := cat.SingleFile(dataset)
	if err != nil {
		return prev, prevMTime, false
	}
	info, err := os.Stat(p)
	if err != nil {
		return prev, prevMTime, false
	}
	if info.ModTime().Equal(prevMTime) && prev != nil {
		return prev, prevMTime, false
	}
	rows, err := store.ReadRows[store.InstrumentRow](p)
	if err != nil {
		slog.Warn(dataset+" 读取失败, 沿用上一份", "err", err)
		return prev, prevMTime, false
	}
	return rows, info.ModTime(), true
}

// loadSlim 读 4 列窄维表（指数 / ETF）。
func loadSlim(cat *store.Catalog, dataset string, prevMTime time.Time,
	prev []store.InstrumentsSlimRow) ([]store.InstrumentsSlimRow, time.Time, bool) {
	p, err := cat.SingleFile(dataset)
	if err != nil {
		return prev, prevMTime, false
	}
	info, err := os.Stat(p)
	if err != nil {
		return prev, prevMTime, false
	}
	if info.ModTime().Equal(prevMTime) && prev != nil {
		return prev, prevMTime, false
	}
	rows, err := store.ReadRows[store.InstrumentsSlimRow](p)
	if err != nil {
		slog.Warn(dataset+" 读取失败, 沿用上一份", "err", err)
		return prev, prevMTime, false
	}
	return rows, info.ModTime(), true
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

// spanOf 返回首末非空分区的日期（分区按日期升序）。纯元信息，不解码。
func spanOf[T any](v *Vec[T]) (int32, int32) {
	if v == nil || len(v.parts) == 0 {
		return 0, 0
	}
	var first int32
	for i := range v.parts {
		if v.parts[i].count() > 0 {
			first = v.parts[i].date
			break
		}
	}
	return first, v.MaxDate()
}

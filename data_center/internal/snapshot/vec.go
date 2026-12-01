package snapshot

import (
	"log/slog"
	"strconv"
	"sync"
	"time"

	"github.com/hmcz/hquant-data-center/internal/store"
)

// part 是一个分区的句柄。rows 非 nil 表示行内驻留（测试构造）；
// lazy 非 nil 表示磁盘分区，首次 Walk 到它才解码。
type part[T any] struct {
	date  int32
	rows  []T
	bySym map[string][]int
	lazy  *lazyPart[T]
}

// count 返回分区行数。lazy 分区用 footer 行数，不触发解码 ——
// Len()/MaxDate()/spanOf() 全靠它，否则健康检查每次都要解 1.09 亿行。
func (p *part[T]) count() int {
	if p.lazy != nil {
		return p.lazy.nRows
	}
	return len(p.rows)
}

// load 取分区行与 symbol 索引；读失败或空分区返回 ok=false（跳过该分区）。
//
// want 非空且分区可窄读时（分钟大表），只解 symbol 落在 want 内的行组 —— 单只
// 查询从「解整个分区 134 万行」降到「解 1 个行组 ~12 万行」。窄读结果不进 LRU
// （它只含部分行，缓存会污染全量语义）；全量读仍走缓存。日K 分区只有 ~5000 行，
// 解码本就便宜，filterable=false 走全量 + 缓存。
func (p *part[T]) load(want map[string]struct{}) ([]T, map[string][]int, bool) {
	if p.lazy == nil {
		if len(p.rows) == 0 {
			return nil, nil, false
		}
		return p.rows, p.bySym, true
	}
	if p.lazy.filterable && len(want) > 0 && p.lazy.symOf != nil {
		rows, err := store.ReadRowsBySymbols(p.lazy.path, want, p.lazy.symOf)
		if err != nil {
			slog.Warn("分区窄读失败，跳过", "dataset", p.lazy.ds, "path", p.lazy.path, "err", err)
			return nil, nil, false
		}
		if len(rows) == 0 {
			return nil, nil, false
		}
		return rows, indexBySymbol(rows, p.lazy.symOf), true
	}
	d, err := p.lazy.get()
	if err != nil {
		slog.Warn("分区读取失败，跳过", "dataset", p.lazy.ds, "path", p.lazy.path, "err", err)
		return nil, nil, false
	}
	if len(d.rows) == 0 {
		return nil, nil, false
	}
	return d.rows, d.bySym, true
}

// partData 是 LRU 缓存的载荷：解码后的行 + 可选 symbol 索引。不可变。
type partData[T any] struct {
	rows  []T
	bySym map[string][]int
}

// lazyPart 描述一个尚未解码的磁盘分区。
type lazyPart[T any] struct {
	ds         string
	path       string
	mtime      time.Time
	nRows      int
	symOf      func(*T) string // nil = 不建 symbol 索引（depth5）
	cost       int64           // 每行估算字节数，只用于 LRU 预算
	filterable bool            // 是否按 symbol 行组窄读（分钟大表 true）
	cache      *partCache
}

func (lp *lazyPart[T]) get() (*partData[T], error) {
	read := func() (*partData[T], error) {
		rows, err := store.ReadRows[T](lp.path)
		if err != nil {
			return nil, err
		}
		d := &partData[T]{rows: rows}
		if lp.symOf != nil {
			d.bySym = indexBySymbol(rows, lp.symOf)
		}
		return d, nil
	}
	if lp.cache == nil {
		return read()
	}
	// key 带 mtime：分区被改写就是一个新 key，旧解码结果自然作废，
	// 不需要额外维护「哪些分区变了」。
	key := lp.path + "@" + strconv.FormatInt(lp.mtime.UnixNano(), 10)
	v, err := lp.cache.get(key, lp.nRows, lp.cost, func() (any, error) { return read() })
	if err != nil {
		return nil, err
	}
	return v.(*partData[T]), nil
}

// Vec 是按分区组织的只读向量视图。
//
// 分区只存元信息（日期 / 路径 / 行数），行数据在第一次被访问时解码并进入
// 全局 LRU。全市场分钟 1.09 亿行、日K 1715 万行，常驻要 15.8GB，而服务器
// 只有 7.6GB —— 见 cache.go 的篇幅说明。
//
// 隐含前提：一个 date= 分区只含一个交易日 —— 目录结构保证这一点。
type Vec[T any] struct {
	parts []part[T]
	rows  int
}

// Len 返回总行数（footer 元信息，不解码）。
func (v *Vec[T]) Len() int {
	if v == nil {
		return 0
	}
	return v.rows
}

// MaxDate 返回最新非空分区的日期（O(1)，只在尾部回退几个空分区）。
func (v *Vec[T]) MaxDate() int32 {
	if v == nil {
		return 0
	}
	for i := len(v.parts) - 1; i >= 0; i-- {
		if v.parts[i].count() > 0 {
			return v.parts[i].date
		}
	}
	return 0
}

// Walk 按「symbol 集合 × 日期区间」遍历，fn 返回 false 提前结束。
// symbols 为空表示全市场；start/end 为 0 表示该端不限。
//
// 不返回切片：全市场单日也有 5000 行，调用方边遍历边序列化比先复制再遍历省一次
// 大分配。分区是有序的，日期裁剪在分区粒度完成（比较的是目录名解析出的日期），
// 被区间排除的分区不会被解码。
func (v *Vec[T]) Walk(symbols []string, start, end int32, fn func(*T) bool) {
	if v == nil {
		return
	}
	var want map[string]struct{}
	if len(symbols) > 0 {
		want = make(map[string]struct{}, len(symbols))
		for _, s := range symbols {
			want[s] = struct{}{}
		}
	}
	for i := range v.parts {
		p := &v.parts[i]
		if day := p.date; (start != 0 && day < start) || (end != 0 && day > end) {
			continue
		}
		rows, bySym, ok := p.load(want)
		if !ok {
			continue
		}
		if len(symbols) == 0 {
			for j := range rows {
				if !fn(&rows[j]) {
					return
				}
			}
			continue
		}
		for _, s := range symbols {
			for _, j := range bySym[s] {
				if !fn(&rows[j]) {
					return
				}
			}
		}
	}
}

// rowCounts 缓存「路径 → (mtime, 行数)」，重建时只对新增/改写分区读 footer。
// 8828 个日K分区全读一遍要秒级，而 5 分钟就重建一次。
type rowCounts struct {
	mu sync.Mutex
	m  map[string]countEntry
}

type countEntry struct {
	mtime time.Time
	n     int64
}

func newRowCounts() *rowCounts {
	return &rowCounts{m: make(map[string]countEntry)}
}

func (rc *rowCounts) rows(path string, mtime time.Time) int {
	if rc == nil {
		return 0
	}
	rc.mu.Lock()
	e, ok := rc.m[path]
	rc.mu.Unlock()
	if ok && e.mtime.Equal(mtime) {
		return int(e.n)
	}
	n, err := store.CountRows(path)
	if err != nil {
		// 半个分区（写入中）：行数按 0 记，下次重建 mtime 变了会重读。
		slog.Warn("分区行数读取失败", "path", path, "err", err)
		return 0
	}
	rc.mu.Lock()
	rc.m[path] = countEntry{mtime: mtime, n: n}
	rc.mu.Unlock()
	return int(n)
}

// newLazyVec 根据分区清单构建按需解码的 Vec。不读任何分区内容，只读 footer 行数。
func newLazyVec[T any](ds string, parts []store.Partition, symOf func(*T) string,
	cost int64, filterable bool, cache *partCache, counts *rowCounts) *Vec[T] {
	v := &Vec[T]{parts: make([]part[T], 0, len(parts))}
	for _, p := range parts {
		n := counts.rows(p.Path, p.MTime)
		v.parts = append(v.parts, part[T]{date: dirDate(p.Date), lazy: &lazyPart[T]{
			ds: ds, path: p.Path, mtime: p.MTime, nRows: n,
			symOf: symOf, cost: cost, filterable: filterable, cache: cache,
		}})
		v.rows += n
	}
	return v
}

// dirDate 把 date=YYYY-MM-DD 目录名折算成 days since epoch，与行里的 date 同口径。
func dirDate(s string) int32 {
	t, err := time.Parse("2006-01-02", s)
	if err != nil {
		return 0
	}
	return int32(t.Unix() / 86400)
}

// NewTestVec 仅供测试：把一段连续行包装成单分区 Vec。
func NewTestVec[T any](rows []T) *Vec[T] {
	return newVec([]part[T]{{rows: rows}})
}

// NewTestVecDated 仅供测试：每个切片各自成分区，dateOf 决定它落在哪一天。
// symOf 非 nil 时按真实布局构建每分区的 symbol 索引。用于验证「按日期裁剪
// 在分区粒度完成」以及按 symbol 取数的行为。
func NewTestVecDated[T any](
	rows [][]T, dateOf func(*T) int32, symOf func(*T) string,
) *Vec[T] {
	parts := make([]part[T], 0, len(rows))
	for _, r := range rows {
		p := part[T]{rows: r}
		if len(r) > 0 {
			p.date = dateOf(&r[0])
		}
		if symOf != nil {
			p.bySym = indexBySymbol(r, symOf)
		}
		parts = append(parts, p)
	}
	return newVec(parts)
}

func newVec[T any](parts []part[T]) *Vec[T] {
	v := &Vec[T]{parts: parts}
	for i := range parts {
		v.rows += parts[i].count()
	}
	return v
}

// indexBySymbol 构建 symbol → 行下标列表。
func indexBySymbol[T any](rows []T, sym func(*T) string) map[string][]int {
	m := make(map[string][]int, len(rows)/4)
	for i := range rows {
		s := sym(&rows[i])
		m[s] = append(m[s], i)
	}
	return m
}

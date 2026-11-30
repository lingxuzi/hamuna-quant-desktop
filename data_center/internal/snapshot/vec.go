package snapshot

import (
	"log/slog"
	"time"

	"github.com/hmcz/hquant-data-center/internal/store"
)

// partEntry 是一个已解码的分区：行 + 可选 symbol 索引。
type partEntry[T any] struct {
	mtime time.Time
	rows  []T
	bySym map[string][]int
}

// Vec 是按分区组织的只读向量视图。
//
// 为什么不是一条大切片：全市场日线 560 万行 / 分钟 1240 万行，每次重建都
// 重新拼接并重建全局 symbol 映射要好几秒、造上 GB 垃圾。按分区保留解码后的
// 原生切片，日常增量（只新增一天）就只剩「换掉一个分区」的成本。
//
// 隐含前提：一个 date= 分区只含一个交易日 —— 目录结构保证这一点。
type Vec[T any] struct {
	parts  []*partEntry[T]
	dateOf func(*T) int32
	rows   int
}

// Len 返回总行数。
func (v *Vec[T]) Len() int {
	if v == nil {
		return 0
	}
	return v.rows
}

// MaxDate 返回最新分区日期（分区升序，取最后一个非空分区）。
// O(分区数)，不是 O(行数) —— 用来给「不传日期」的请求锚定当日。
func (v *Vec[T]) MaxDate() int32 {
	if v == nil {
		return 0
	}
	for i := len(v.parts) - 1; i >= 0; i-- {
		if len(v.parts[i].rows) > 0 {
			return v.dateOf(&v.parts[i].rows[0])
		}
	}
	return 0
}

// Walk 按「symbol 集合 × 日期区间」遍历，fn 返回 false 提前结束。
// symbols 为空表示全市场；start/end 为 0 表示该端不限。
//
// 不返回切片：全市场单日也有 5000 行，调用方边遍历边序列化比先复制再遍历省一次
// 大分配。分区是有序的，日期裁剪在分区粒度完成，与行数无关。
func (v *Vec[T]) Walk(symbols []string, start, end int32, fn func(*T) bool) {
	if v == nil {
		return
	}
	for _, p := range v.parts {
		if len(p.rows) == 0 {
			continue
		}
		if day := v.dateOf(&p.rows[0]); (start != 0 && day < start) || (end != 0 && day > end) {
			continue
		}
		if len(symbols) == 0 {
			for i := range p.rows {
				if !fn(&p.rows[i]) {
					return
				}
			}
			continue
		}
		for _, s := range symbols {
			for _, i := range p.bySym[s] {
				if !fn(&p.rows[i]) {
					return
				}
			}
		}
	}
}

// partStore 缓存各分区的解码结果，只重读 mtime 变了的分区。
type partStore[T any] struct {
	m map[string]*partEntry[T]
}

func newPartStore[T any]() *partStore[T] {
	return &partStore[T]{m: make(map[string]*partEntry[T])}
}

// build 返回按日期升序的分区列表，只重新解码新增/改写的分区。
// bySym 为 true 时同时维护 symbol → 行下标索引。
func (c *partStore[T]) build(cat *store.Catalog, ds string, bySym bool, symOf func(*T) string) ([]*partEntry[T], error) {
	parts, err := cat.Partitions(ds)
	if err != nil {
		return nil, err
	}
	keep := make(map[string]bool, len(parts))
	out := make([]*partEntry[T], 0, len(parts))
	for _, p := range parts {
		keep[p.Date] = true
		if e, ok := c.m[p.Date]; ok && e.mtime.Equal(p.MTime) {
			out = append(out, e)
			continue
		}
		rows, derr := store.ReadRows[T](p.Path)
		if derr != nil {
			slog.Warn("分区读取失败，跳过", "dataset", ds, "date", p.Date, "err", derr)
			delete(c.m, p.Date)
			continue
		}
		e := &partEntry[T]{mtime: p.MTime, rows: rows}
		if bySym && symOf != nil {
			e.bySym = indexBySymbol(rows, symOf)
		}
		c.m[p.Date] = e
		out = append(out, e)
	}
	for k := range c.m {
		if !keep[k] {
			delete(c.m, k)
		}
	}
	return out, nil
}

// NewTestVec 仅供测试：把一段连续行包装成单分区 Vec。
func NewTestVec[T any](rows []T) *Vec[T] {
	p := &partEntry[T]{rows: rows}
	return newVec([]*partEntry[T]{p}, func(*T) int32 { return 0 })
}

// NewTestVecDated 仅供测试：每个切片各自成分区，dateOf 决定它落在哪一天。
// symOf 非 nil 时按真实布局构建每分区的 symbol 索引。用于验证「按日期裁剪
// 在分区粒度完成」以及按 symbol 取数的行为。
func NewTestVecDated[T any](
	rows [][]T, dateOf func(*T) int32, symOf func(*T) string,
) *Vec[T] {
	parts := make([]*partEntry[T], 0, len(rows))
	for _, r := range rows {
		p := &partEntry[T]{rows: r}
		if symOf != nil {
			p.bySym = indexBySymbol(r, symOf)
		}
		parts = append(parts, p)
	}
	return newVec(parts, dateOf)
}

func newVec[T any](parts []*partEntry[T], dateOf func(*T) int32) *Vec[T] {
	v := &Vec[T]{parts: parts, dateOf: dateOf}
	for _, p := range parts {
		v.rows += len(p.rows)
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

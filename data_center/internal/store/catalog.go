package store

import (
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/parquet-go/parquet-go"
)

// Partition 是一个 date=YYYY-MM-DD 分区目录。
type Partition struct {
	Date  string    // 2026-11-25
	Path  string    // .../date=2026-11-25/part.parquet
	MTime time.Time // 用于判断历史修正
}

// Catalog 维护各数据集的分区清单，是 serve 侧「哪个数据集有哪些天」的唯一真相。
// 只读：Python ingest 负责写，这里只做目录扫描。
type Catalog struct {
	root string
}

func NewCatalog(root string) *Catalog {
	return &Catalog{root: root}
}

// DatasetDir 返回数据集在磁盘上的目录。
// financial 是 data/financials/<table>/part.parquet，不是 date 分区。
//
// 盘中瞬态目录以点开头，与正式分区目录（date=*）互不干扰：
// 中心的「正式历史」和「盘中分时」是两份数据，生命周期也不同（后者收盘即清）。
func (c *Catalog) DatasetDir(dataset string) string {
	switch dataset {
	case DatasetInstruments:
		return filepath.Join(c.root, "instruments")
	case DatasetInstrumentsIdx:
		return filepath.Join(c.root, "instruments_index")
	case DatasetInstrumentsETF:
		return filepath.Join(c.root, "instruments_etf")
	case DatasetDaily:
		return filepath.Join(c.root, "kline_daily")
	case DatasetDailyIndex:
		return filepath.Join(c.root, "kline_index_daily")
	case DatasetDailyETF:
		return filepath.Join(c.root, "kline_etf_daily")
	case DatasetAdjFactor:
		return filepath.Join(c.root, "adj_factor")
	case DatasetAdjFactorETF:
		return filepath.Join(c.root, "adj_factor_etf")
	case DatasetMinute, DatasetFullMinute:
		return filepath.Join(c.root, "kline_minute")
	case DatasetMinuteETF:
		return filepath.Join(c.root, "kline_etf_minute")
	case DatasetMinuteIndex:
		return filepath.Join(c.root, ".index_minute")
	case DatasetIntradayMinute:
		return filepath.Join(c.root, ".intraday_minute")
	case DatasetETFIntradayMin:
		return filepath.Join(c.root, ".etf_intraday_minute")
	case DatasetDepth5:
		return filepath.Join(c.root, "depth5")
	case DatasetFinancial:
		return filepath.Join(c.root, "financials")
	// eltdx 汇总三表：与 daily/minute 同构的按日分区目录。
	// 只要这里认得，/v1/files 与 /v1/partitions 就自动可用，不必另加 handler。
	case DatasetMarketStat:
		return filepath.Join(c.root, "market_stat")
	case DatasetPriceLimit:
		return filepath.Join(c.root, "price_limit")
	case DatasetMoneyFlow:
		return filepath.Join(c.root, "money_flow")
	}
	return ""
}

// Partitions 返回按日期升序的分区清单（仅 date-分区型数据集）。
func (c *Catalog) Partitions(dataset string) ([]Partition, error) {
	dir := c.DatasetDir(dataset)
	if dir == "" {
		return nil, fmt.Errorf("未知数据集: %s", dataset)
	}
	entries, err := os.ReadDir(dir)
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	var out []Partition
	for _, e := range entries {
		if !e.IsDir() || !strings.HasPrefix(e.Name(), "date=") {
			continue
		}
		p := filepath.Join(dir, e.Name(), "part.parquet")
		info, err := os.Stat(p)
		if err != nil {
			continue // 半个分区（写到一半）跳过
		}
		out = append(out, Partition{
			Date:  strings.TrimPrefix(e.Name(), "date="),
			Path:  p,
			MTime: info.ModTime(),
		})
	}
	sort.Slice(out, func(i, j int) bool { return out[i].Date < out[j].Date })
	return out, nil
}

// SingleFile 返回单文件数据集的路径。
func (c *Catalog) SingleFile(dataset string) (string, error) {
	switch dataset {
	case DatasetAdjFactor, DatasetAdjFactorETF:
		return filepath.Join(c.DatasetDir(dataset), "all.parquet"), nil
	case DatasetInstruments:
		return filepath.Join(c.DatasetDir(dataset), "instruments.parquet"), nil
	case DatasetInstrumentsIdx:
		return filepath.Join(c.DatasetDir(dataset), "instruments_index.parquet"), nil
	case DatasetInstrumentsETF:
		return filepath.Join(c.DatasetDir(dataset), "instruments_etf.parquet"), nil
	}
	return "", fmt.Errorf("%s 不是单文件数据集", dataset)
}

// FinancialTables 返回财务子表名。
func (c *Catalog) FinancialTables() ([]string, error) {
	entries, err := os.ReadDir(c.DatasetDir(DatasetFinancial))
	if err != nil {
		if os.IsNotExist(err) {
			return nil, nil
		}
		return nil, err
	}
	var out []string
	for _, e := range entries {
		if e.IsDir() {
			out = append(out, e.Name())
		}
	}
	sort.Strings(out)
	return out, nil
}

// FinancialPath 返回某张财务表的 parquet 路径。
func (c *Catalog) FinancialPath(table string) (string, error) {
	p := filepath.Join(c.DatasetDir(DatasetFinancial), table, "part.parquet")
	if _, err := os.Stat(p); err != nil {
		return "", fmt.Errorf("财务表 %s: %w", table, err)
	}
	return p, nil
}

// CountRows 只读 parquet footer 拿行数, 不解码数据 —— 控制台概览一次扫几百个
// 文件, 解码列代价不可接受 (全市场分钟表 39 分区 × 60 万行)。
func CountRows(path string) (int64, error) {
	f, err := os.Open(path)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return 0, err
	}
	pf, err := parquet.OpenFile(f, info.Size())
	if err != nil {
		return 0, err
	}
	return pf.NumRows(), nil
}

// Stat 返回文件的字节数与修改时间。
func Stat(path string) (int64, time.Time, error) {
	info, err := os.Stat(path)
	if err != nil {
		return 0, time.Time{}, err
	}
	return info.Size(), info.ModTime(), nil
}

// ReadRowsBySymbols 只读取 symbol 落在 want 集合内的行, 跳过不含目标的分区行组。
//
// 前提 (分钟/日K 表都满足): 文件按 symbol 列字典序全局有序, 且各 parquet 行组的
// symbol 统计区间单调不重叠 —— 实测分钟单分区 134 万行 / 11 个行组, 每行组
// ~12 万行, symbol 区间严格递增。据此只需解码覆盖目标 symbol 的行组, 而非整个
// 分区: 单只查询从「解 134 万行」降到「解 1 个行组 ~12 万行」, 快约一个数量级。
//
// want 为空时等价于 ReadRows (全量)。symbolOf 从行取 symbol; 行组内仍按 want 精确
// 过滤 (行组 symbol 区间可能含相邻 symbol)。统计缺失 (无 stats 的旧文件) 时退回全量。
func ReadRowsBySymbols[T any](path string, want map[string]struct{}, symbolOf func(*T) string) ([]T, error) {
	if len(want) == 0 {
		return ReadRows[T](path)
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, err
	}
	pf, err := parquet.OpenFile(f, info.Size())
	if err != nil {
		return nil, err
	}
	groups := pf.RowGroups()
	// 累加各命中行组的 [首行, 末行) 绝对行号区间; 行组顺序即文件顺序。
	type span struct{ start, stop int64 }
	var spans []span
	var offset int64
	for _, rg := range groups {
		n := rg.NumRows()
		if rgSymbolsOverlap(rg, want) {
			spans = append(spans, span{start: offset, stop: offset + n})
		}
		offset += n
	}
	if len(spans) == 0 {
		return nil, nil // 没有任何行组命中
	}

	reader := parquet.NewGenericReader[T](pf)
	defer reader.Close()

	out := make([]T, 0, 64)
	buf := make([]T, 1024)
	for _, sp := range spans {
		if err := reader.SeekToRow(sp.start); err != nil {
			// Seek 不可用 (极端文件): 退回全量读再过滤。
			return ReadRowsFiltered[T](path, want, symbolOf)
		}
		for row := sp.start; row < sp.stop; {
			remain := sp.stop - row
			n := len(buf)
			if int64(n) > remain {
				n = int(remain)
			}
			nRead, rerr := reader.Read(buf[:n])
			for i := 0; i < nRead; i++ {
				if _, ok := want[symbolOf(&buf[i])]; ok {
					out = append(out, buf[i])
				}
			}
			row += int64(nRead)
			if rerr != nil {
				if errors.Is(rerr, io.EOF) {
					break
				}
				return out, rerr
			}
			if nRead == 0 {
				break
			}
		}
	}
	return out, nil
}

// rgSymbolsOverlap 判断行组的第 0 列 (symbol) 统计区间是否覆盖 want 中任一 symbol。
// 无统计或统计非字符串时保守返回 true (退回解码整个行组, 结果仍正确)。
func rgSymbolsOverlap(rg parquet.RowGroup, want map[string]struct{}) bool {
	ccs := rg.ColumnChunks()
	if len(ccs) == 0 {
		return true
	}
	idx, err := ccs[0].ColumnIndex()
	if err != nil || idx == nil || idx.NumPages() == 0 {
		return true // 无列索引: 保守全读
	}
	// ColumnIndex 给每页的 min/max; 汇总成行组级 [lo, hi]。
	lo, hi := "", ""
	for p := 0; p < idx.NumPages(); p++ {
		mnv := idx.MinValue(p)
		mxv := idx.MaxValue(p)
		if mnv.IsNull() || mxv.IsNull() {
			return true // 空统计: 保守全读
		}
		mn := string(mnv.ByteArray())
		mxx := string(mxv.ByteArray())
		if lo == "" || mn < lo {
			lo = mn
		}
		if hi == "" || mxx > hi {
			hi = mxx
		}
	}
	for s := range want {
		if s >= lo && s <= hi {
			return true
		}
	}
	return false
}

// ReadRowsFiltered 全量读后按 symbol 过滤 —— Seek 不可用或行组无统计时的兜底。
func ReadRowsFiltered[T any](path string, want map[string]struct{}, symbolOf func(*T) string) ([]T, error) {
	all, err := ReadRows[T](path)
	if err != nil {
		return nil, err
	}
	out := all[:0]
	for i := range all {
		if _, ok := want[symbolOf(&all[i])]; ok {
			out = append(out, all[i])
		}
	}
	return out, nil
}

// ReadRows 用泛型 struct 读取一个 parquet 文件的全部行。
func ReadRows[T any](path string) ([]T, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	info, err := f.Stat()
	if err != nil {
		return nil, err
	}
	pf, err := parquet.OpenFile(f, info.Size())
	if err != nil {
		return nil, err
	}
	reader := parquet.NewGenericReader[T](pf)
	defer reader.Close()

	out := make([]T, 0, pf.NumRows())
	buf := make([]T, 1024)
	for {
		n, err := reader.Read(buf)
		if n > 0 {
			out = append(out, buf[:n]...)
		}
		if err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			return out, err
		}
	}
	return out, nil
}

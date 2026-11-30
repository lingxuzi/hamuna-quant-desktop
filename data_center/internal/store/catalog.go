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

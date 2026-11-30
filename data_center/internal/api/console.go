package api

import (
	_ "embed"
	"net/http"
	"os"
	"runtime"
	"sync"
	"time"

	"github.com/hmcz/hquant-data-center/internal/account"
	"github.com/hmcz/hquant-data-center/internal/store"
)

//go:embed console.html
var consoleHTML []byte

// consolePage 直接吐嵌入的单页。公开 —— 页面本身不含数据，数据靠 token 拉
// summary。这样浏览器先拿到壳，用户输 token 才看到东西。
func (s *Server) consolePage(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Content-Type", "text/html; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	_, _ = w.Write(consoleHTML)
}

// datasetSpec 描述控制台要展示的一个本地数据集。
type datasetSpec struct {
	Name    string // 对外名
	Dataset string // Catalog 数据集名
	Kind    string // "partition" | "single" | "financial"
	Asset   string // 资产维度标签（可空）
}

// consoleDatasets 是控制台列的数据集清单。与 watcher 的扫描清单同源 ——
// 加减数据集时两处一起改，否则控制台会展示一个永不更新的幽灵表。
var consoleDatasets = []datasetSpec{
	{"股票日K", store.DatasetDaily, "partition", "stock"},
	{"指数日K", store.DatasetDailyIndex, "partition", "index"},
	{"ETF日K", store.DatasetDailyETF, "partition", "etf"},
	{"股票分钟", store.DatasetMinute, "partition", "stock"},
	{"ETF分钟", store.DatasetMinuteETF, "partition", "etf"},
	{"指数分钟", store.DatasetMinuteIndex, "partition", "index"},
	{"盘中瞬态分钟", store.DatasetIntradayMinute, "partition", "transient"},
	{"ETF盘中瞬态分钟", store.DatasetETFIntradayMin, "partition", "transient"},
	{"盘口五档", store.DatasetDepth5, "partition", "stock"},
	{"复权因子", store.DatasetAdjFactor, "single", "stock"},
	{"ETF复权因子", store.DatasetAdjFactorETF, "single", "etf"},
	{"股票维表", store.DatasetInstruments, "single", "stock"},
	{"指数维表", store.DatasetInstrumentsIdx, "single", "index"},
	{"ETF维表", store.DatasetInstrumentsETF, "single", "etf"},
}

type datasetStat struct {
	Name     string    `json:"name"`
	Dataset  string    `json:"dataset"`
	Asset    string    `json:"asset"`
	Kind     string    `json:"kind"`
	Dir      string    `json:"dir"`
	Files    int       `json:"files"`
	Rows     int64     `json:"rows"`
	Bytes    int64     `json:"bytes"`
	First    string    `json:"first"`
	Last     string    `json:"last"`
	Modified time.Time `json:"modified"`
	Error    string    `json:"error,omitempty"`
}

// catalogCache 缓存本地数据扫描结果 —— 600+ 个 parquet footer 读下来几十 ms,
// 控制台 15s 刷一次, 没必要每次现扫。
type catalogCache struct {
	mu       sync.Mutex
	at       time.Time
	datasets []datasetStat
	errs     []string
	ttl      time.Duration
}

func (c *catalogCache) get(fn func() ([]datasetStat, []string)) ([]datasetStat, []string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if time.Since(c.at) < c.ttl {
		return c.datasets, c.errs
	}
	c.datasets, c.errs = fn()
	c.at = time.Now()
	return c.datasets, c.errs
}

var consoleCatalog = &catalogCache{ttl: 15 * time.Second}

func (s *Server) scanDatasets() ([]datasetStat, []string) {
	var out []datasetStat
	var errs []string
	for _, spec := range consoleDatasets {
		dir := s.cat.DatasetDir(spec.Dataset)
		st := datasetStat{
			Name: spec.Name, Dataset: spec.Dataset, Asset: spec.Asset,
			Kind: spec.Kind, Dir: dir,
		}
		switch spec.Kind {
		case "partition":
			parts, err := s.cat.Partitions(spec.Dataset)
			if err != nil {
				st.Error = err.Error()
				errs = append(errs, spec.Name+": "+err.Error())
			}
			st.Files = len(parts)
			for _, p := range parts {
				rows, err := store.CountRows(p.Path)
				if err != nil {
					continue
				}
				st.Rows += rows
				if size, _, err := store.Stat(p.Path); err == nil {
					st.Bytes += size
				}
			}
			if n := len(parts); n > 0 {
				st.First, st.Last = parts[0].Date, parts[n-1].Date
				st.Modified = parts[n-1].MTime
			}
		case "single":
			path, err := s.cat.SingleFile(spec.Dataset)
			if err != nil {
				st.Error = err.Error()
				errs = append(errs, spec.Name+": "+err.Error())
			} else if _, statErr := os.Stat(path); statErr != nil {
				// 小表还没产出是常态（空部署），不算错误
				st.Modified = time.Time{}
			} else {
				st.Files = 1
				if rows, err := store.CountRows(path); err == nil {
					st.Rows = rows
				}
				if size, mtime, err := store.Stat(path); err == nil {
					st.Bytes, st.Modified = size, mtime
				}
			}
		}
		out = append(out, st)
	}

	// 财务子表: 每张表一个 entry，合并成一行汇总 + 子表数。
	if tables, err := s.cat.FinancialTables(); err != nil {
		errs = append(errs, "财务: "+err.Error())
	} else {
		st := datasetStat{
			Name: "财务表", Dataset: store.DatasetFinancial, Kind: "financial",
			Dir: s.cat.DatasetDir(store.DatasetFinancial), Files: len(tables),
		}
		for _, t := range tables {
			path, err := s.cat.FinancialPath(t)
			if err != nil {
				continue
			}
			if rows, err := store.CountRows(path); err == nil {
				st.Rows += rows
			}
			if size, mtime, err := store.Stat(path); err == nil {
				st.Bytes += size
				if mtime.After(st.Modified) {
					st.Modified = mtime
				}
			}
		}
		out = append(out, st)
	}
	return out, errs
}

type snapshotView struct {
	LoadedAt  time.Time         `json:"loaded_at"`
	Builds    int64             `json:"builds"`
	LastError string            `json:"last_error,omitempty"`
	Rows      map[string]int64  `json:"rows"`
	Dates     map[string]string `json:"dates"`
	Memory    memView           `json:"memory"`
	// 分区 LRU：驻留字节 / 预算 / 分区数，用来判断要不要调预算。
	CacheUsedBytes int64 `json:"cache_used_bytes"`
	CacheBudget    int64 `json:"cache_budget_bytes"`
	CacheParts     int   `json:"cache_partitions"`
}

type memView struct {
	HeapAllocBytes uint64 `json:"heap_alloc_bytes"`
	HeapInuseBytes uint64 `json:"heap_inuse_bytes"`
	SysBytes       uint64 `json:"sys_bytes"`
	NumGC          uint32 `json:"num_gc"`
	Goroutines     int    `json:"goroutines"`
}

func (s *Server) snapshotView() snapshotView {
	d := s.snap.Current()
	v := snapshotView{
		LoadedAt: d.LoadedAt,
		Builds:   s.snap.Builds(),
		Rows: map[string]int64{
			"daily":            int64(d.Daily.Len()),
			"daily_index":      int64(d.DailyIndex.Len()),
			"daily_etf":        int64(d.DailyETF.Len()),
			"minute":           int64(d.Minute.Len()),
			"minute_etf":       int64(d.MinuteETF.Len()),
			"minute_index":     int64(d.MinuteIndex.Len()),
			"intraday_min":     int64(d.IntradayMinute.Len()),
			"intraday_min_etf": int64(d.IntradayMinuteETF.Len()),
			"depth5":           int64(d.Depth5.Len()),
			"adj_factor":       int64(len(d.AdjFactor)),
			"adj_etf":          int64(len(d.AdjETF)),
			"instruments":      int64(len(d.Instruments)),
		},
		Dates: map[string]string{
			"daily_min":  formatDate(d.DailyMinDate),
			"daily_max":  formatDate(d.DailyMaxDate),
			"minute_min": formatDate(d.MinuteMinDate),
			"minute_max": formatDate(d.MinuteMaxDate),
		},
	}
	if err := s.snap.Err(); err != nil {
		v.LastError = err.Error()
	}
	v.CacheUsedBytes, v.CacheBudget, v.CacheParts = s.snap.CacheStats()
	var ms runtime.MemStats
	runtime.ReadMemStats(&ms)
	v.Memory = memView{
		HeapAllocBytes: ms.HeapAlloc,
		HeapInuseBytes: ms.HeapInuse,
		SysBytes:       ms.Sys,
		NumGC:          ms.NumGC,
		Goroutines:     runtime.NumGoroutine(),
	}
	return v
}

type usersView struct {
	Total   int               `json:"total"`
	Revoked int               `json:"revoked"`
	Items   []account.Account `json:"items"`
}

func (s *Server) usersView() usersView {
	if s.opt.Accounts == nil {
		return usersView{Items: []account.Account{}}
	}
	items := s.opt.Accounts.List()
	revoked := 0
	for _, a := range items {
		if a.Revoked {
			revoked++
		}
	}
	return usersView{Total: len(items), Revoked: revoked, Items: items}
}

// consoleSummary 聚合控制台要的四块数据: 本地 parquet / 内存快照 / 客户端 / 账号。
func (s *Server) consoleSummary(w http.ResponseWriter, r *http.Request) {
	now := time.Now()
	datasets, errs := consoleCatalog.get(s.scanDatasets)
	if errs == nil {
		errs = []string{}
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"generated_at":     now,
		"accounts_enabled": s.opt.Accounts != nil,
		"data": map[string]any{
			"root":     s.root,
			"datasets": datasets,
			"errors":   errs,
		},
		"snapshot": s.snapshotView(),
		"clients":  s.stats.snapshot(now, 5*time.Minute),
		"users":    s.usersView(),
	})
}

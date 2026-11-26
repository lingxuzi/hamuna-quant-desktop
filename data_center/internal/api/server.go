// Package api 是中心数据服务的 HTTP 面。
//
// 契约（客户端 data/data_sources/center.yaml 依赖）：
//
//	全部响应体是扁平 JSON 数组或对象，字段名与 Python provider 契约一致。
//	错误统一 {"error": "..."}；启用鉴权时要求 Authorization: Bearer <token>。
package api

import (
	"crypto/subtle"
	"encoding/json"
	"log/slog"
	"net/http"
	"sort"
	"strings"
	"time"

	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

// Options 是服务配置。
type Options struct {
	Token       string        // 空 = 不鉴权（仅限内网自用）
	RealtimeURL string        // Python ingest 的实时端点基址，如 http://127.0.0.1:3019
	DepthTTL    time.Duration // depth5 缓存 TTL，默认 3s
}

type Server struct {
	snap *snapshot.Snapshot
	cat  *store.Catalog
	opt  Options
	rt   *realtimeCache
}

func New(snap *snapshot.Snapshot, root string, opt Options) *Server {
	if opt.DepthTTL <= 0 {
		opt.DepthTTL = 3 * time.Second
	}
	return &Server{
		snap: snap,
		cat:  store.NewCatalog(root),
		opt:  opt,
		rt:   newRealtimeCache(opt.RealtimeURL, opt.DepthTTL),
	}
}

// Handler 返回注册好全部端点的 mux。
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", s.healthz)
	mux.HandleFunc("GET /v1/partitions", s.guard(s.partitions))
	mux.HandleFunc("GET /v1/instruments", s.guard(s.instruments))
	mux.HandleFunc("GET /v1/daily", s.guard(s.daily))
	mux.HandleFunc("GET /v1/adj_factor", s.guard(s.adjFactor))
	mux.HandleFunc("GET /v1/minute", s.guard(s.minute))
	mux.HandleFunc("GET /v1/full_minute", s.guard(s.fullMinute))
	mux.HandleFunc("GET /v1/financial", s.guard(s.financial))
	mux.HandleFunc("GET /v1/realtime", s.guard(s.realtime))
	mux.HandleFunc("GET /v1/index_realtime", s.guard(s.indexRealtime))
	mux.HandleFunc("GET /v1/depth5", s.guard(s.depth5))
	mux.HandleFunc("POST /v1/admin/reload", s.guard(s.reload))
	return gzipMiddleware(mux)
}

// guard 包一层鉴权：配置了 Token 就必须带对。
func (s *Server) guard(h http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if s.opt.Token != "" {
			got := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
			if subtle.ConstantTimeCompare([]byte(got), []byte(s.opt.Token)) != 1 {
				writeErr(w, http.StatusUnauthorized, "令牌无效")
				return
			}
		}
		h(w, r)
	}
}

func (s *Server) healthz(w http.ResponseWriter, r *http.Request) {
	d := s.snap.Current()
	resp := map[string]any{
		"ok":              true,
		"loaded_at":       d.LoadedAt.Format(time.RFC3339),
		"builds":          s.snap.Builds(),
		"daily_rows":      d.Daily.Len(),
		"minute_rows":     d.Minute.Len(),
		"daily_min_date":  formatDate(d.DailyMinDate),
		"daily_max_date":  formatDate(d.DailyMaxDate),
		"minute_max_date": formatDate(d.MinuteMaxDate),
	}
	if err := s.snap.Err(); err != nil {
		resp["last_error"] = err.Error()
	}
	writeJSON(w, http.StatusOK, resp)
}

// ── 分区清单 / 增量水位 ─────────────────────────────────────────────

func (s *Server) partitions(w http.ResponseWriter, r *http.Request) {
	ds := r.URL.Query().Get("dataset")
	if ds == "" {
		writeErr(w, http.StatusBadRequest, "缺少 dataset 参数")
		return
	}
	parts, err := s.cat.Partitions(ds)
	if err != nil {
		writeErr(w, http.StatusBadRequest, err.Error())
		return
	}
	dates := make([]string, 0, len(parts))
	for _, p := range parts {
		dates = append(dates, p.Date)
	}
	// since 之前的分区视为"客户端已确认"，之后的全量返回；revised 需要客户端本地
	// 记录 mtime 才能判断，这里先只给日期清单 + 最新 mtime，客户端自己比对。
	since := r.URL.Query().Get("since")
	if since != "" {
		filtered := dates[:0]
		for _, d := range dates {
			if d > since {
				filtered = append(filtered, d)
			}
		}
		dates = filtered
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"dataset": ds,
		"dates":   dates,
		"latest":  lastOf(dates),
	})
}

// ── instruments ────────────────────────────────────────────────────

// instrumentOut 只输出 parquet 里真实存在的列。
// limit_up / limit_down 在 Python 侧是未填充的 NULL 列, 不输出 —— 免得客户端
// 拿到一个永远为 null 的字段, 以为中心算过涨跌停。
// listing_date / tick_size 等可空列用指针 + omitempty: NULL 就不出现在 JSON 里,
// 客户端 provider 用 row.get(k) 读到空 → 不覆盖本地已有值。
type instrumentOut struct {
	Symbol      string   `json:"symbol"`
	Name        string   `json:"name"`
	Code        string   `json:"code"`
	Exchange    string   `json:"exchange"`
	Region      string   `json:"region"`
	Type        string   `json:"type"`
	ListingDate *string  `json:"listing_date,omitempty"`
	TotalShares *float64 `json:"total_shares,omitempty"`
	FloatShares *float64 `json:"float_shares,omitempty"`
	TickSize    *float64 `json:"tick_size,omitempty"`
}

func (s *Server) instruments(w http.ResponseWriter, r *http.Request) {
	rows := s.snap.Current().Instruments
	assetType := r.URL.Query().Get("asset_type")
	out := make([]instrumentOut, 0, len(rows))
	for _, row := range rows {
		if assetType != "" && row.Type != assetType {
			continue
		}
		out = append(out, instrumentOut{
			Symbol: row.Symbol, Name: row.Name, Code: row.Code,
			Exchange: row.Exchange, Region: row.Region, Type: row.Type,
			ListingDate: row.ListingDate,
			TotalShares: row.TotalShares, FloatShares: row.FloatShares,
			TickSize: row.TickSize,
		})
	}
	streamSlice(w, out, rowLimit(r), rowOffset(r))
}

// ── daily ──────────────────────────────────────────────────────────

type dailyOut struct {
	Symbol string  `json:"symbol"`
	Date   string  `json:"date"`
	Open   float64 `json:"open"`
	High   float64 `json:"high"`
	Low    float64 `json:"low"`
	Close  float64 `json:"close"`
	Volume int64   `json:"volume"`
	Amount float64 `json:"amount"`
}

func (s *Server) daily(w http.ResponseWriter, r *http.Request) {
	symbols := splitSymbols(r.URL.Query().Get("symbols"))
	start := parseDate(r.URL.Query().Get("start"))
	end := parseDate(r.URL.Query().Get("end"))

	// 无 symbols 且无日期范围 = 全市场全历史，必须显式拒绝：
	// 5.6M 行 / 918MB 响应，单请求能打满内存。
	if len(symbols) == 0 && start == 0 && end == 0 {
		writeErr(w, http.StatusBadRequest,
			"全市场全历史查询请指定 start/end 或 symbols；单次上限 200000 行")
		return
	}

	d := s.snap.Current()
	streamWalk(w, d.Daily, symbols, start, end, rowLimit(r), rowOffset(r), toDailyOut)
}

func toDailyOut(row *store.DailyRow) dailyOut {
	return dailyOut{
		Symbol: row.Symbol, Date: formatDate(row.Date),
		Open: row.Open, High: row.High, Low: row.Low, Close: row.Close,
		Volume: row.Volume, Amount: row.Amount,
	}
}

// ── adj_factor ─────────────────────────────────────────────────────

type adjOut struct {
	Symbol     string  `json:"symbol"`
	TradeDate  string  `json:"trade_date"`
	ExFactor   float64 `json:"ex_factor"`
	Dividend   float64 `json:"dividend"`
	Bonus      float64 `json:"bonus"`
	Allot      float64 `json:"allot"`
	AllotPrice float64 `json:"allot_price"`
	PrevClose  float64 `json:"prev_close"`
}

func (s *Server) adjFactor(w http.ResponseWriter, r *http.Request) {
	want := splitSymbols(r.URL.Query().Get("symbols"))
	set := make(map[string]bool, len(want))
	for _, s := range want {
		set[s] = true
	}
	start := parseDate(r.URL.Query().Get("start"))
	end := parseDate(r.URL.Query().Get("end"))

	rows := s.snap.Current().AdjFactor
	out := make([]adjOut, 0, min(len(rows), maxRows))
	for _, row := range rows {
		if len(set) > 0 && !set[row.Symbol] {
			continue
		}
		if start != 0 && row.TradeDate < start {
			continue
		}
		if end != 0 && row.TradeDate > end {
			continue
		}
		out = append(out, adjOut{
			Symbol: row.Symbol, TradeDate: formatDate(row.TradeDate),
			ExFactor: row.ExFactor, Dividend: row.Dividend, Bonus: row.Bonus,
			Allot: row.Allot, AllotPrice: row.AllotPrice, PrevClose: row.PrevClose,
		})
	}
	// 单文件无分区序，按 (symbol, trade_date) 排一次；2 万行，成本可忽略。
	sort.Slice(out, func(i, j int) bool {
		if out[i].Symbol != out[j].Symbol {
			return out[i].Symbol < out[j].Symbol
		}
		return out[i].TradeDate < out[j].TradeDate
	})
	streamSlice(w, out, rowLimit(r), rowOffset(r))
}

// ── minute / full_minute ───────────────────────────────────────────

type minuteOut struct {
	Symbol   string  `json:"symbol"`
	Datetime string  `json:"datetime"`
	Open     float64 `json:"open"`
	High     float64 `json:"high"`
	Low      float64 `json:"low"`
	Close    float64 `json:"close"`
	Volume   float64 `json:"volume"`
	Amount   float64 `json:"amount"`
}

func (s *Server) minute(w http.ResponseWriter, r *http.Request) {
	symbols := splitSymbols(r.URL.Query().Get("symbols"))
	start := parseDate(r.URL.Query().Get("start"))
	end := parseDate(r.URL.Query().Get("end"))

	// 无 symbols 且无日期范围 = 全市场全历史分钟（12M 行），拒绝。
	if len(symbols) == 0 && start == 0 && end == 0 {
		writeErr(w, http.StatusBadRequest,
			"全市场全历史分钟查询请指定 start/end 或 symbols；单次上限 200000 行")
		return
	}

	d := s.snap.Current()
	streamWalk(w, d.Minute, symbols, start, end, rowLimit(r), rowOffset(r), toMinuteOut)
}

func toMinuteOut(row *store.MinuteRow) minuteOut {
	return minuteOut{
		Symbol: row.Symbol, Datetime: formatMicros(row.Datetime),
		Open: row.Open, High: row.High, Low: row.Low, Close: row.Close,
		Volume: row.Volume, Amount: row.Amount,
	}
}

// fullMinute 与 minute 同形（同一份数据），区别是必须锚定到单日。
//
// 语义是「当日全量修复轮」：客户端不传 date/start/end 时默认取最新分区，
// 绝不能退化成「全市场全历史分钟」—— 那是 1240 万行的响应。
func (s *Server) fullMinute(w http.ResponseWriter, r *http.Request) {
	symbols := splitSymbols(r.URL.Query().Get("symbols"))
	start := parseDate(r.URL.Query().Get("start"))
	end := parseDate(r.URL.Query().Get("end"))
	if day := r.URL.Query().Get("date"); day != "" {
		if d := parseDate(day); d != 0 {
			start, end = d, d
		}
	}
	if start == 0 && end == 0 {
		latest := s.snap.Current().MinuteMaxDate
		if latest == 0 {
			writeJSON(w, http.StatusOK, []minuteOut{})
			return
		}
		start, end = latest, latest
	}
	streamWalk(w, s.snap.Current().Minute, symbols, start, end,
		rowLimit(r), rowOffset(r), toMinuteOut)
}

// ── financial ──────────────────────────────────────────────────────

func (s *Server) financial(w http.ResponseWriter, r *http.Request) {
	table := r.URL.Query().Get("table")
	if table == "" {
		writeErr(w, http.StatusBadRequest, "缺少 table 参数")
		return
	}
	// 只在快照里查找, 不拼路径 —— table 直接拼 filepath.Join 会被 ../../ 逃出
	// data/financials, 而且每请求重读 parquet 与「读路径只碰内存」相悖。
	rows, ok := s.snap.Current().Financial[table]
	if !ok {
		writeErr(w, http.StatusNotFound, "财务表不存在: "+table)
		return
	}
	want := splitSymbols(r.URL.Query().Get("symbols"))
	if len(want) > 0 {
		set := make(map[string]bool, len(want))
		for _, s := range want {
			set[s] = true
		}
		// 必须新建切片: rows 是快照里的共享切片, rows[:0] + append 会就地改写
		// 底层数组 —— 带 symbols 的请求会抹掉中心内存里的财务行, 后续请求
		// (以及并发请求) 拿到的是被污染的数据。实测全市场分批同步时丢 883 只。
		filtered := make([]map[string]any, 0, len(want))
		for _, row := range rows {
			if sym, ok := row["symbol"].(string); ok && set[sym] {
				filtered = append(filtered, row)
			}
		}
		rows = filtered
	}
	streamSlice(w, rows, rowLimit(r), rowOffset(r))
}

func (s *Server) reload(w http.ResponseWriter, r *http.Request) {
	start := time.Now()
	if err := s.snap.Rebuild(); err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"ok": true, "耗时_ms": time.Since(start).Milliseconds(),
	})
}

// ── 工具 ───────────────────────────────────────────────────────────

func writeJSON(w http.ResponseWriter, status int, v any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	if err := json.NewEncoder(w).Encode(v); err != nil {
		slog.Warn("响应序列化失败", "err", err)
	}
}

func writeErr(w http.ResponseWriter, status int, msg string) {
	writeJSON(w, status, map[string]string{"error": msg})
}

// formatDate 把「1970-01-01 起的天数」转成 YYYY-MM-DD。0 表示未设置。
func formatDate(days int32) string {
	if days == 0 {
		return ""
	}
	return time.Unix(int64(days)*86400, 0).UTC().Format("2006-01-02")
}

// parseDate 把 YYYY-MM-DD 转成天数；空串或非法返回 0（表示不过滤）。
func parseDate(s string) int32 {
	if s == "" {
		return 0
	}
	t, err := time.Parse("2006-01-02", s)
	if err != nil {
		return 0
	}
	return int32(t.Unix() / 86400)
}

// formatMicros 把墙钟微秒值转成 "YYYY-MM-DD HH:MM:SS"。
// 关键：不加时区换算 —— parquet 里存的就是北京墙钟 naive 值。
func formatMicros(us int64) string {
	sec := us / 1_000_000
	return time.Unix(sec, 0).UTC().Format("2006-01-02 15:04:05")
}

func splitSymbols(s string) []string {
	if s == "" {
		return nil
	}
	parts := strings.Split(s, ",")
	out := make([]string, 0, len(parts))
	for _, p := range parts {
		if p = strings.TrimSpace(p); p != "" {
			out = append(out, p)
		}
	}
	return out
}

func lastOf(ss []string) string {
	if len(ss) == 0 {
		return ""
	}
	return ss[len(ss)-1]
}

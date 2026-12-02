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
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/hmcz/hquant-data-center/internal/account"
	"github.com/hmcz/hquant-data-center/internal/snapshot"
	"github.com/hmcz/hquant-data-center/internal/store"
)

// Options 是服务配置。
type Options struct {
	Token       string         // 全局令牌（admin）；空 = 该通道关闭
	Accounts    *account.Store // nil = 账号面关闭（登录/注册 503）
	RealtimeURL string         // Python ingest 的实时端点基址，如 http://127.0.0.1:3019
	DepthTTL    time.Duration  // depth5 缓存 TTL，默认 3s
}

type Server struct {
	snap *snapshot.Snapshot
	cat  *store.Catalog
	root string
	opt  Options
	rt   *realtimeCache

	stats        *clientStats
	loginLimiter *rateLimiter  // 5 次失败 / 5 分（按 IP）
	regLimiter   *rateLimiter  // 5 次 / 小时（按 IP）
	bcryptSem    chan struct{} // 限 bcrypt 并发，防登录风暴打满 CPU
}

func New(snap *snapshot.Snapshot, root string, opt Options) *Server {
	if opt.DepthTTL <= 0 {
		opt.DepthTTL = 3 * time.Second
	}
	return &Server{
		snap:         snap,
		cat:          store.NewCatalog(root),
		root:         root,
		opt:          opt,
		rt:           newRealtimeCache(opt.RealtimeURL, opt.DepthTTL),
		stats:        newClientStats(),
		loginLimiter: newRateLimiter(5*time.Minute, 5),
		regLimiter:   newRateLimiter(time.Hour, 5),
		bcryptSem:    make(chan struct{}, 4),
	}
}

// Handler 返回注册好全部端点的 mux。
func (s *Server) Handler() http.Handler {
	mux := http.NewServeMux()
	// 公开：探活、账号自助、控制台页面本身（页面内自带 token 输入）。
	mux.HandleFunc("GET /healthz", s.healthz)
	mux.HandleFunc("GET /console", s.consolePage)
	mux.HandleFunc("POST /v1/account/register", s.register)
	mux.HandleFunc("POST /v1/account/login", s.login)

	// 数据面：全局 token 或账号 key 任一通过。
	mux.HandleFunc("GET /v1/partitions", s.guard(s.partitions))
	// 整分区文件分发：客户端回补历史走这条，绕开逐请求固定开销。
	mux.HandleFunc("GET /v1/files", s.guard(s.files))
	mux.HandleFunc("HEAD /v1/files", s.guard(s.files))
	mux.HandleFunc("GET /v1/files/index", s.guard(s.filesIndex))
	mux.HandleFunc("GET /v1/instruments", s.guard(s.instruments))
	mux.HandleFunc("GET /v1/daily", s.guard(s.daily))
	mux.HandleFunc("GET /v1/adj_factor", s.guard(s.adjFactor))
	mux.HandleFunc("GET /v1/minute", s.guard(s.minute))
	mux.HandleFunc("GET /v1/full_minute", s.guard(s.fullMinute))
	mux.HandleFunc("GET /v1/financial", s.guard(s.financial))
	mux.HandleFunc("GET /v1/realtime", s.guard(s.realtime))
	mux.HandleFunc("GET /v1/index_realtime", s.guard(s.indexRealtime))
	mux.HandleFunc("GET /v1/depth5", s.guard(s.depth5))
	mux.HandleFunc("GET /v1/trading_calendar", s.guard(s.tradingCalendar))
	mux.HandleFunc("GET /v1/premarket", s.guard(s.premarket))
	mux.HandleFunc("GET /v1/us_overnight", s.guard(s.usOvernight))
	// 扶摇派生 (财务走 /v1/financial parquet, 其余三类是预抓好的 JSON)
	mux.HandleFunc("GET /v1/dragon_tiger", s.guard(s.dragonTiger))
	mux.HandleFunc("GET /v1/auction_benchmark", s.guard(s.auctionBenchmark))
	mux.HandleFunc("GET /v1/ext_board", s.guard(s.extBoard))

	// 管理面：只认全局 token。账号 key 拉数可以，管不了数据和账号。
	mux.HandleFunc("POST /v1/admin/reload", s.adminGuard(s.reload))
	mux.HandleFunc("GET /v1/admin/accounts", s.adminGuard(s.listAccounts))
	mux.HandleFunc("POST /v1/admin/accounts/{name}/revoke", s.adminGuard(s.revokeAccount))
	mux.HandleFunc("POST /v1/admin/accounts/{name}/delete", s.adminGuard(s.deleteAccount))
	mux.HandleFunc("GET /v1/console/summary", s.adminGuard(s.consoleSummary))
	// 手动同步：任务跑在 ingest 进程里，这里只做管理入口 + 状态回捞。
	mux.HandleFunc("GET /v1/admin/jobs", s.adminGuard(s.adminJobs))
	mux.HandleFunc("POST /v1/admin/jobs/{task}", s.adminGuard(s.adminStartJob))
	// 自动调度开关：关掉只停「按日程自动跑」，手动同步按钮照常可用。
	mux.HandleFunc("POST /v1/admin/jobs/{task}/auto", s.adminGuard(s.adminSetAuto))

	return gzipMiddleware(mux)
}

// identity 是一次鉴权通过后的身份。Open 为真表示本服务根本没开鉴权。
type identity struct {
	Role   string // "admin" | "user" | "open"
	User   string // 全局 token / open 为空
	Key    string // 出示的凭证，仅用于指纹统计，不外传
	KeyRef string // 脱敏展示
}

// identify 解析请求身份。返回 false 表示鉴权失败，调用方直接 401。
//
// 两通道并行：全局 CENTER_TOKEN 是 admin；账号 hqc_ key 是 user。
// Token 与 Accounts 都未配置 = 内网自用，视为 open，不拦。
func (s *Server) identify(r *http.Request) (identity, bool) {
	if s.opt.Token == "" && s.opt.Accounts == nil {
		return identity{Role: "open"}, true
	}
	key := strings.TrimPrefix(r.Header.Get("Authorization"), "Bearer ")
	if key == "" {
		return identity{}, false
	}
	if s.opt.Token != "" && subtle.ConstantTimeCompare([]byte(key), []byte(s.opt.Token)) == 1 {
		return identity{Role: "admin", Key: key, KeyRef: account.MaskKey(key)}, true
	}
	if s.opt.Accounts != nil {
		if name, ok := s.opt.Accounts.VerifyKey(key); ok {
			return identity{Role: "user", User: name, Key: key, KeyRef: account.MaskKey(key)}, true
		}
	}
	return identity{}, false
}

// guard 包一层鉴权并记一笔客户端统计。
func (s *Server) guard(h http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		id, ok := s.identify(r)
		if !ok {
			writeErr(w, http.StatusUnauthorized, "令牌无效")
			return
		}
		s.recordClient(id, r)
		h(w, r)
	}
}

// adminGuard 只放行全局 token；账号 key 一律 403。
func (s *Server) adminGuard(h http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		id, ok := s.identify(r)
		if !ok {
			writeErr(w, http.StatusUnauthorized, "令牌无效")
			return
		}
		if id.Role == "user" {
			writeErr(w, http.StatusForbidden, "该操作需要管理令牌")
			return
		}
		s.recordClient(id, r)
		h(w, r)
	}
}

// recordClient 在 guard 通过后登记一次访问。open 模式没有凭证，不记。
func (s *Server) recordClient(id identity, r *http.Request) {
	if id.Key == "" {
		return
	}
	s.stats.record(id.Key, id.Role, id.User, id.KeyRef, clientIP(r), time.Now())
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
		// 资产维度：探活时就能看出「指数/ETF 有没有装上」，不用一个个端点试。
		"index_daily_rows":         d.DailyIndex.Len(),
		"etf_daily_rows":           d.DailyETF.Len(),
		"etf_minute_rows":          d.MinuteETF.Len(),
		"index_minute_rows":        d.MinuteIndex.Len(),
		"etf_intraday_minute_rows": d.IntradayMinuteETF.Len(),
		"adj_etf_rows":             len(d.AdjETF),
	}
	used, budget, resident := s.snap.CacheStats()
	resp["cache_used_mb"] = used >> 20
	resp["cache_budget_mb"] = budget >> 20
	resp["cache_partitions"] = resident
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
	// 支持 ?dataset=daily&asset=index 这种语义化查询：先翻译成内部数据集名。
	// 非市场数据集（financial 等）没有 asset 维度，原样使用。
	if internal, ok := store.ResolveDataset(ds, r.URL.Query().Get("asset")); ok {
		ds = internal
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

// instrumentSlimOut 是 4 列窄维表（指数 / ETF）的输出形状。
// 源只给这 4 列，其余列如实缺席，不伪造。
type instrumentSlimOut struct {
	Symbol    string `json:"symbol"`
	Name      string `json:"name"`
	Code      string `json:"code"`
	AssetType string `json:"asset_type"`
}

func (s *Server) instruments(w http.ResponseWriter, r *http.Request) {
	assetType := r.URL.Query().Get("asset_type")

	// index / etf 走 4 列窄表；stock（缺省）走 13 列股票维表。
	switch assetType {
	case "index":
		streamSlim(w, r, s.snap.Current().InstrumentsIndex)
	case "etf":
		streamSlim(w, r, s.snap.Current().InstrumentsETF)
	default:
		rows := s.snap.Current().Instruments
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
}

func streamSlim(w http.ResponseWriter, r *http.Request, rows []store.InstrumentsSlimRow) {
	out := make([]instrumentSlimOut, 0, len(rows))
	for _, row := range rows {
		out = append(out, instrumentSlimOut{
			Symbol: row.Symbol, Name: row.Name, Code: row.Code, AssetType: row.AssetType,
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
	vec, ok := s.marketVec(w, r, "daily")
	if !ok {
		return
	}

	// 无 symbols 且无日期范围 = 全市场全历史，必须显式拒绝：
	// 5.6M 行 / 918MB 响应，单请求能打满内存。
	if len(symbols) == 0 && start == 0 && end == 0 {
		writeErr(w, http.StatusBadRequest,
			"全市场全历史查询请指定 start/end 或 symbols；单次上限 200000 行")
		return
	}
	streamWalk(w, vec, symbols, start, end, rowLimit(r), rowOffset(r), toDailyOut)
}

// marketVec 按 `asset` 参数选日K/分钟向量。资产不支持时写 400 并返回 false。
//
// asset 缺省 = stock，保持旧客户端（不传 asset）的行为不变。
func (s *Server) marketVec(w http.ResponseWriter, r *http.Request, dataset string) (
	*snapshot.Vec[store.DailyRow], bool) {
	asset := r.URL.Query().Get("asset")
	internal, ok := store.ResolveDataset(dataset, asset)
	if !ok {
		writeErr(w, http.StatusBadRequest, fmt.Sprintf(
			"%s 不支持 asset=%q（可用: %s）", dataset, asset,
			strings.Join(store.AssetsOf(dataset), "/")))
		return nil, false
	}
	d := s.snap.Current()
	switch internal {
	case store.DatasetDaily:
		return d.Daily, true
	case store.DatasetDailyIndex:
		return d.DailyIndex, true
	case store.DatasetDailyETF:
		return d.DailyETF, true
	}
	writeErr(w, http.StatusBadRequest, "未知资产组合: "+dataset+"/"+asset)
	return nil, false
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

	asset := r.URL.Query().Get("asset")
	internal, ok := store.ResolveDataset("adj_factor", asset)
	if !ok {
		writeErr(w, http.StatusBadRequest, fmt.Sprintf(
			"adj_factor 不支持 asset=%q（可用: %s）", asset,
			strings.Join(store.AssetsOf("adj_factor"), "/")))
		return
	}
	rows := s.snap.Current().AdjFactor
	if internal == store.DatasetAdjFactorETF {
		rows = s.snap.Current().AdjETF
	}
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

	// 并发闸: 重请求(批量×长窗)才抢槽, 小查询直放。抢不到快速 503 不排队,
	// 保证客户端回补不拖垮其他用户的日常看盘 (见 concurrency.go)。
	release, ok := acquireMinuteSlot(minuteRequestHeavy(symbols, start, end))
	if !ok {
		writeBusy(w)
		return
	}
	defer release()

	asset := r.URL.Query().Get("asset")
	internal, ok := store.ResolveDataset("minute", asset)
	if !ok {
		writeErr(w, http.StatusBadRequest, fmt.Sprintf(
			"minute 不支持 asset=%q（可用: %s）", asset,
			strings.Join(store.AssetsOf("minute"), "/")))
		return
	}

	// 无 symbols 且无日期范围 = 全市场全历史分钟（12M 行），拒绝。
	if len(symbols) == 0 && start == 0 && end == 0 {
		writeErr(w, http.StatusBadRequest,
			"全市场全历史分钟查询请指定 start/end 或 symbols；单次上限 200000 行")
		return
	}

	d := s.snap.Current()
	vec := d.Minute
	switch internal {
	case store.DatasetMinuteETF:
		vec = d.MinuteETF
	case store.DatasetMinuteIndex:
		vec = d.MinuteIndex
	}
	streamWalk(w, vec, symbols, start, end, rowLimit(r), rowOffset(r), toMinuteOut)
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

	asset := r.URL.Query().Get("asset")
	internal, ok := store.ResolveDataset("full_minute", asset)
	if !ok {
		writeErr(w, http.StatusBadRequest, fmt.Sprintf(
			"full_minute 不支持 asset=%q（可用: %s）", asset,
			strings.Join(store.AssetsOf("full_minute"), "/")))
		return
	}
	d := s.snap.Current()
	today := cnToday()

	// 指数没有「瞬态 + 正式」两段式（瞬态目录就是它的全部），直接走。
	if internal == store.DatasetMinuteIndex {
		if start == 0 && end == 0 {
			start, end = today, today
		}
		streamWalk(w, d.MinuteIndex, symbols, start, end,
			rowLimit(r), rowOffset(r), toMinuteOut)
		return
	}

	// 当日修复轮：当日分区由 ingest 写进瞬态目录，中心的正式分区永远到昨天为止。
	// 股票读 .intraday_minute，ETF 读 .etf_intraday_minute，收盘后两者都清空。所以:
	//   1. 未指定日期 → 优先取当日瞬态，瞬态空则退到正式分区最新一天；
	//   2. 指定日期 → 该日期有瞬态就用瞬态，否则读正式分区（历史在正式分区）。
	// 不这样做，客户端修复轮每天跑一次、每天拿到空，日志刷 warning 而没人能归因。
	intraday, formal := d.IntradayMinute, d.Minute
	if internal == store.DatasetETFIntradayMin {
		intraday, formal = d.IntradayMinuteETF, d.MinuteETF
	}

	if start == 0 && end == 0 {
		if latest := intraday.MaxDate(); latest != 0 {
			streamWalk(w, intraday, symbols, latest, latest,
				rowLimit(r), rowOffset(r), toMinuteOut)
			return
		}
		latest := formal.MaxDate()
		if latest == 0 {
			writeJSON(w, http.StatusOK, []minuteOut{})
			return
		}
		streamWalk(w, formal, symbols, latest, latest, rowLimit(r), rowOffset(r), toMinuteOut)
		return
	}
	if start == today && intraday.MaxDate() == today {
		streamWalk(w, intraday, symbols, start, end,
			rowLimit(r), rowOffset(r), toMinuteOut)
		return
	}
	streamWalk(w, formal, symbols, start, end, rowLimit(r), rowOffset(r), toMinuteOut)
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

// ── live JSON（ingest 落盘的三个小文件）──────────────────────────────
//
// ponytail: 直接 os.ReadFile，不做 mtime 缓存 —— 这三个文件几 KB，客户端
// 轮询频率低，文件系统 page cache 已兜住；真成热点再加缓存。

func (s *Server) tradingCalendar(w http.ResponseWriter, r *http.Request) {
	s.serveJSONFile(w, "trading_calendar.json")
}

func (s *Server) premarket(w http.ResponseWriter, r *http.Request) {
	s.serveJSONFile(w, "premarket.json")
}

func (s *Server) usOvernight(w http.ResponseWriter, r *http.Request) {
	s.serveJSONFile(w, "us_overnight.json")
}

func (s *Server) dragonTiger(w http.ResponseWriter, r *http.Request) {
	s.serveJSONFile(w, "dragon_tiger.json")
}

func (s *Server) auctionBenchmark(w http.ResponseWriter, r *http.Request) {
	s.serveJSONFile(w, "auction_benchmark.json")
}

// extBoard 吐出概念/行业成分表 (parquet)。只有两个固定 id，白名单查表，
// 不接受任意 id 路径拼接。
func (s *Server) extBoard(w http.ResponseWriter, r *http.Request) {
	id := r.URL.Query().Get("id")
	switch id {
	case "ext_gn_ths", "ext_hy_ths":
	default:
		writeErr(w, http.StatusBadRequest, "未知扩展表 id: "+id)
		return
	}
	path := filepath.Join(s.root, "ext_data", id, "part.parquet")
	if _, err := os.Stat(path); err != nil {
		writeErr(w, http.StatusNotFound, "扩展表尚未产出: "+id)
		return
	}
	// 扩展表行数很少 (全市场 ~5600 行), 每请求现读可接受; 且不进快照 ——
	// 它的列结构由用户配置决定, 不像财务有固定表。
	rows, err := store.ReadDynamicRows(path)
	if err != nil {
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	streamSlice(w, rows, rowLimit(r), rowOffset(r))
}

// serveJSONFile 原样吐出 data/<name>。文件名写死（不接受 query 拼路径），
// 避免 ../ 逃逸。文件还没产出时 404，让客户端知道「暂不可用」而不是空对象。
func (s *Server) serveJSONFile(w http.ResponseWriter, name string) {
	data, err := os.ReadFile(filepath.Join(s.root, name))
	if err != nil {
		if os.IsNotExist(err) {
			writeErr(w, http.StatusNotFound, name+" 尚未产出")
			return
		}
		writeErr(w, http.StatusInternalServerError, err.Error())
		return
	}
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(data)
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

// cnToday 返回北京时间的「今天」天数。
// 容器与服务器默认 UTC，直接 time.Now() 会在北京时间 00:00–08:00 之间算成昨天，
// 当日修复轮就会去拉昨天的分区。这里显式按 +08:00 取。
func cnToday() int32 {
	return int32(time.Now().UTC().Add(8*time.Hour).Unix() / 86400)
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

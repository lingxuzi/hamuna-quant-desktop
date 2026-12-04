// Package store 定义各数据集的 parquet 行结构与分区发现逻辑。
//
// 列名与 Python 侧写出的 parquet 严格一致（见 backend/app/data_providers/normalizer.py）。
// 改这里 = 改契约，客户端插件 YAML 的 field_map 要同步。
package store

// 数据集名 — 与客户端 provider 契约对应。
//
// ★ 资产维度编码在数据集名里（daily_index 而不是 daily+asset 参数）：
// Snapshot/Vec/Catalog 全是按「数据集字符串」寻址的，把资产拆成第二个维度会让
// 每一层都多一个参数，而实际收益只是少 7 个常量。客户端侧照旧用
// `/v1/daily?asset=index` 这种语义化 URL，由 handler 翻译成常量。
const (
	DatasetInstruments = "instruments"
	DatasetDaily       = "daily"
	DatasetAdjFactor   = "adj_factor"
	DatasetMinute      = "minute"
	DatasetFullMinute  = "full_minute"
	DatasetRealtime    = "realtime"
	DatasetDepth5      = "depth5"
	DatasetFinancial   = "financial"

	// 资产维度（指数 / ETF）
	DatasetDailyIndex     = "daily_index"
	DatasetDailyETF       = "daily_etf"
	DatasetAdjFactorETF   = "adj_factor_etf"
	DatasetMinuteETF      = "minute_etf"
	DatasetMinuteIndex    = "minute_index"        // 盘中瞬态 .index_minute
	DatasetIntradayMinute = "intraday_minute"     // 盘中瞬态 .intraday_minute
	DatasetETFIntradayMin = "etf_intraday_minute" // 盘中瞬态 .etf_intraday_minute
	DatasetInstrumentsIdx = "instruments_index"
	DatasetInstrumentsETF = "instruments_etf"

	// eltdx 汇总三表（整市场维度，无 symbol 批量语义）
	DatasetMarketStat = "market_stat"
	DatasetPriceLimit = "price_limit"
	DatasetMoneyFlow  = "money_flow"
)

// MarketDatasets 是需要 asset 参数的历史数据集 → 各资产对应的内部数据集名。
var MarketDatasets = map[string]map[string]string{
	"daily":      {"stock": DatasetDaily, "index": DatasetDailyIndex, "etf": DatasetDailyETF},
	"adj_factor": {"stock": DatasetAdjFactor, "etf": DatasetAdjFactorETF},
	"minute":     {"stock": DatasetMinute, "index": DatasetMinuteIndex, "etf": DatasetMinuteETF},
	"full_minute": {"stock": DatasetIntradayMinute, "index": DatasetMinuteIndex,
		"etf": DatasetETFIntradayMin},
	"instruments": {"stock": DatasetInstruments, "index": DatasetInstrumentsIdx, "etf": DatasetInstrumentsETF},
}

// ResolveDataset 把 (数据集, 资产) 翻译成内部数据集名。资产为空时取 stock。
// 不支持的资产组合返回 false —— 调用方据此 400，不做静默降级。
func ResolveDataset(dataset, asset string) (string, bool) {
	if asset == "" {
		asset = "stock"
	}
	byAsset, ok := MarketDatasets[dataset]
	if !ok {
		return "", false
	}
	name, ok := byAsset[asset]
	return name, ok
}

// AssetsOf 返回某数据集支持的资产列表（用于错误信息）。
func AssetsOf(dataset string) []string {
	byAsset, ok := MarketDatasets[dataset]
	if !ok {
		return nil
	}
	out := make([]string, 0, len(byAsset))
	for k := range byAsset {
		out = append(out, k)
	}
	return out
}

// DailyRow 对应 data/kline_daily/date=*/part.parquet。
// volume 单位是手（not 股），amount 是元。
type DailyRow struct {
	Symbol string  `parquet:"symbol" json:"symbol"`
	Date   int32   `parquet:"date" json:"-"` // days since epoch; 序列化时转 YYYY-MM-DD
	Open   float64 `parquet:"open" json:"open"`
	High   float64 `parquet:"high" json:"high"`
	Low    float64 `parquet:"low" json:"low"`
	Close  float64 `parquet:"close" json:"close"`
	Volume int64   `parquet:"volume" json:"volume"`
	Amount float64 `parquet:"amount" json:"amount"`
}

// AdjFactorRow 对应 data/adj_factor/all.parquet（单事件因子，非累积链）。
type AdjFactorRow struct {
	Symbol     string  `parquet:"symbol" json:"symbol"`
	TradeDate  int32   `parquet:"trade_date" json:"-"`
	ExFactor   float64 `parquet:"ex_factor" json:"ex_factor"`
	Dividend   float64 `parquet:"dividend" json:"dividend"`
	Bonus      float64 `parquet:"bonus" json:"bonus"`
	Allot      float64 `parquet:"allot" json:"allot"`
	AllotPrice float64 `parquet:"allot_price" json:"allot_price"`
	PrevClose  float64 `parquet:"prev_close" json:"prev_close"`
}

// MinuteRow 对应 data/kline_minute/date=*/part.parquet。
// Datetime 是北京墙钟 naive 微秒值 — 序列化直接格式化，不做时区换算。
type MinuteRow struct {
	Symbol   string  `parquet:"symbol" json:"symbol"`
	Datetime int64   `parquet:"datetime" json:"-"` // micros since epoch, 墙钟
	Open     float64 `parquet:"open" json:"open"`
	High     float64 `parquet:"high" json:"high"`
	Low      float64 `parquet:"low" json:"low"`
	Close    float64 `parquet:"close" json:"close"`
	Volume   float64 `parquet:"volume" json:"volume"`
	Amount   float64 `parquet:"amount" json:"amount"`
}

// Depth5Row 对应 data/depth5/date=*/part.parquet — 日终定版，只有一档 + 封板状态。
// 盘中真五档不落盘，由 realtime 通道单独提供。
type Depth5Row struct {
	Symbol     string  `parquet:"symbol" json:"symbol"`
	SealedUp   bool    `parquet:"sealed_up" json:"sealed_up"`
	SealedDown bool    `parquet:"sealed_down" json:"sealed_down"`
	Ask1Vol    int64   `parquet:"ask1_vol" json:"ask1_vol"`
	Bid1Vol    int64   `parquet:"bid1_vol" json:"bid1_vol"`
	Status     string  `parquet:"status" json:"status"`
	FetchedAt  float64 `parquet:"fetched_at" json:"fetched_at"`
}

// InstrumentsSlimRow 对应 data/instruments_index / instruments_etf 的 4 列窄表。
// 与股票维表不同，这里没有 exchange/region/listing_date 等列 —— 源只给 4 列。
type InstrumentsSlimRow struct {
	Symbol    string `parquet:"symbol"`
	Name      string `parquet:"name"`
	Code      string `parquet:"code"`
	AssetType string `parquet:"asset_type"`
}

// InstrumentRow 对应 data/instruments/instruments.parquet。
//
// listing_date / total_shares / float_shares / tick_size 都用指针：这三列在本机
// 维表里大量为 NULL（listing_date 2655 行、tick_size 2910 行、float_shares 5 行）。
// 用值类型会被 Go 零值伪装成 ""/0 发给客户端，客户端把它当真实值写进自己的
// instruments.parquet —— 「源里没有」变成「中心说不存在」，下游
// price_limits.is_no_limit_day 会丢掉新股无涨跌幅窗口判定。
//
// limit_up / limit_down 在 Python 侧是 NULL 类型（未填充），这里不声明，避免
// parquet-go 要求类型一致。
type InstrumentRow struct {
	Symbol      string   `parquet:"symbol"`
	Name        string   `parquet:"name"`
	Code        string   `parquet:"code"`
	Exchange    string   `parquet:"exchange"`
	Region      string   `parquet:"region"`
	Type        string   `parquet:"type"`
	ListingDate *string  `parquet:"listing_date"`
	TotalShares *float64 `parquet:"total_shares"`
	FloatShares *float64 `parquet:"float_shares"`
	TickSize    *float64 `parquet:"tick_size"`
	AsOf        int32    `parquet:"as_of"`
}

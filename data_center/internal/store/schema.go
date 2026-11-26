// Package store 定义各数据集的 parquet 行结构与分区发现逻辑。
//
// 列名与 Python 侧写出的 parquet 严格一致（见 backend/app/data_providers/normalizer.py）。
// 改这里 = 改契约，客户端插件 YAML 的 field_map 要同步。
package store

// 8 个数据集名 — 与客户端 GenericHTTPProvider 的 DATASETS 白名单对应。
const (
	DatasetInstruments = "instruments"
	DatasetDaily       = "daily"
	DatasetAdjFactor   = "adj_factor"
	DatasetMinute      = "minute"
	DatasetFullMinute  = "full_minute"
	DatasetRealtime    = "realtime"
	DatasetDepth5      = "depth5"
	DatasetFinancial   = "financial"
)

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

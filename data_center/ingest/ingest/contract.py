"""数据契约: 各数据集落盘时的列名与 dtype。

**这里是笔误防线**。Go serve 用 parquet-go 按列名+类型解码, 客户端 provider
用 polars 读回, 三方的唯一共同真相就是这份表。改这里 = 改契约, 必须同时核对:

  - ``data_center/internal/store/schema.go`` (Go 解码 struct)
  - ``backend/app/plugins/center/provider.py`` (client 读回)
  - ``ingest/selfcheck.py`` (自检断言, 与本文件同源)

实测口径 (2026-11-29 本机 data/):
  - 日K三表 volume 是 int64(手), amount 是 float64(元) —— 不是 double, 别抄错。
  - 分钟表 volume/amount 都是 float64 (分钟量可以是小数手)。
  - quote_ts 只出现在客户端实时 flush 的 kline_daily 分区, **ingest 不写**。
"""

from __future__ import annotations

import polars as pl

# ── 日K: kline_daily / kline_index_daily / kline_etf_daily 三表同构 ──────────
DAILY = {
    "symbol": pl.String, "date": pl.Date,
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
    "volume": pl.Int64, "amount": pl.Float64,
}

# ── 分钟: kline_minute / .index_minute(瞬态) / kline_etf_minute 同构 ────────
MINUTE = {
    "symbol": pl.String, "datetime": pl.Datetime("us"),
    "open": pl.Float64, "high": pl.Float64, "low": pl.Float64, "close": pl.Float64,
    "volume": pl.Float64, "amount": pl.Float64,
}

# ── 除权因子: adj_factor / adj_factor_etf 同构 (单事件比值, 非累积链) ──────
ADJ = {
    "symbol": pl.String, "trade_date": pl.Date, "ex_factor": pl.Float64,
    "dividend": pl.Float64, "bonus": pl.Float64, "allot": pl.Float64,
    "allot_price": pl.Float64, "prev_close": pl.Float64,
}

# ── 五档日终定版 ────────────────────────────────────────────────────────────
DEPTH5 = {
    "symbol": pl.String, "sealed_up": pl.Boolean, "sealed_down": pl.Boolean,
    "ask1_vol": pl.Int64, "bid1_vol": pl.Int64,
    "status": pl.String, "fetched_at": pl.Float64,
}

# ── 标的维表 (股票 11 列 / 指数与 ETF 4 列) ────────────────────────────────
# listing_date 是 String 不是 Date: 历史维表存的就是 "2022-10-18" 这样的字符串,
# 客户端 instrument_sync 也按字符串往返, Go 侧是 *string。写成 Date 会在三端
# 各自强转一次、口径微妙不一致 —— 保持 String 与现状一致。
# limit_up / limit_down 不进契约: 它们是客户端按交易日现算的, 历史维表里是
# 全 null 的死列 (Go struct 不声明、客户端不读)。ingest 不写这两列。
INSTRUMENTS = {
    "symbol": pl.String, "name": pl.String, "code": pl.String,
    "exchange": pl.String, "region": pl.String, "type": pl.String,
    "listing_date": pl.String, "total_shares": pl.Float64, "float_shares": pl.Float64,
    "tick_size": pl.Float64,
    "as_of": pl.Date,
}

INSTRUMENTS_SLIM = {
    "symbol": pl.String, "name": pl.String, "code": pl.String, "asset_type": pl.String,
}

# 数据集 → 契约 schema。写入前一律按此定型, 不许 polars 自行推断。
SCHEMAS: dict[str, dict[str, pl.DataType]] = {
    "kline_daily": DAILY,
    "kline_index_daily": DAILY,
    "kline_etf_daily": DAILY,
    "kline_minute": MINUTE,
    "kline_etf_minute": MINUTE,
    "adj_factor": ADJ,
    "adj_factor_etf": ADJ,
    "depth5": DEPTH5,
    "instruments": INSTRUMENTS,
    "instruments_index": INSTRUMENTS_SLIM,
    "instruments_etf": INSTRUMENTS_SLIM,
}

# 瞬态数据集 (点目录): 盘中写, 收盘清理。不进 SCHEMAS 的分区契约,
# 但列结构与正式表一致 —— 中心按同一 struct 解码。
INTRADAY_DATASETS = ("index_minute", "intraday_minute", "etf_intraday_minute")


def conform(df: pl.DataFrame, schema: dict[str, pl.DataType]) -> pl.DataFrame:
    """按 schema 裁剪列 + 强转 dtype。缺列补 null, 多列丢弃。

    全 null 列 polars 会推成 Null dtype, 直接写会与既有分区 schema 冲突,
    所以必须显式 cast (cast 到目标类型时 null 保持 null, 类型正确)。
    """
    if df.is_empty():
        return pl.DataFrame(schema=schema)
    out = df
    for col, dtype in schema.items():
        if col not in out.columns:
            out = out.with_columns(pl.lit(None, dtype=dtype).alias(col))
        elif out.schema[col] != dtype:
            out = out.with_columns(pl.col(col).cast(dtype, strict=False))
    return out.select(list(schema))
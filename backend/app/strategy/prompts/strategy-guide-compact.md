# AI 策略生成精简指南

只生成一个完整 Python 策略文件，直接输出代码，不要 Markdown 解释。

## 必须遵守

1. Polars/历史/分钟策略限用 `polars/datetime/math`；矩阵策略限用 `numpy/app.backtest.matrix`。
2. AI 策略位于 `data/strategies/ai/`，`META.id` 用指定的 `ai_` ID。
3. 禁止文件读写和 `open/exec/eval/__import__/getattr/…` 等危险调用；含 `__x__` 的名字/字符串(含拼接)与 `pl.os/np.lib` 等模块句柄一律禁用。
4. `META.params` 只放可调项：必填 `id/label/type/default`；数值项加 `min/max/step`，select 加 `options`。
5. `META.scoring` 使用真实数值字段或 `ma20_bias`；分钟策略可用函数返回的数值列，非空时权重和为 1.0。
6. `ENTRY_SIGNALS/EXIT_SIGNALS` 只选相关信号，无匹配项可为空。
7. `RULES` 用中文列出至少 3 条核心逻辑。
8. 优先 Polars 向量化；只用真实存在的方法（`rolling_mean/_sum/_std/_min/_max/_median`、`ewm_mean`；无 `rolling_count`）。
9. `META` 须为顶层字面量字典（可用 `META: dict = {...}`），禁止改名或动态构造。
10. 后端按规则自选：只有当日快照条件 → `polars_expr`；含上穿/下穿/金叉/死叉、
    连续 N 日、N 日新高、前高前低、最近 N 天内出现过等多日比较 → 仍是 `polars_expr`
    + 顶层 `LOOKBACK_DAYS = <最大滚动窗口>`（跨日算子带 `.over("symbol")`）；
    要物化辅助列或按行丢行（返回 DataFrame）时才用 `python_history_legacy`。
    若限定 QMT 可导出后端：`polars_expr` 仅在 `filter()` 只由 `ENTRY_SIGNALS` 的已注册信号
    组合时可用（QMT 侧无 polars，自算条件导出后整段丢失）；其余一律 `matrix_native`。

## 文件结构

```python
"""策略简短描述"""
import polars as pl

META = {
    "id": "ai_xxxxxxxxxxxx", "name": "策略中文名", "description": "一句话说明策略逻辑",
    "tags": ["标签"], "asset_types": ["stock"], "timeframes": ["1d"],
    "basic_filter": {
        "price_min": 3, "price_max": 200, "market_cap_min": 10e8,
        "amount_min": 0.5e8, "exclude_st": True, "exclude_new_days": 30,
    },
    "params": [],  # type: float/int/bool/select/date/string；float/int 带 min/max/step
    "scoring": {}, "order_by": "score", "descending": True, "limit": 100,
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20

RULES = """
1. 规则一
2. 规则二
3. 规则三
"""

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    return pl.lit(True)
```

`filter()` 不会先跑 `with_columns`，不能引用自造辅助列。默认只拿到「当日一行一标的」；
声明 `LOOKBACK_DAYS = N` 后输入变成「N 个交易日 × 全市场」，跨日算子才可用且必须带
`.over("symbol")`（不带会串票，静默算错）。`signal_*` 已含跨日语义，可直接引用。

## 何时用 filter_history

只有 `filter()` 表达不了的才用它（返回 DataFrame：输出辅助列、按行剔除/去重）。
仅仅「多日比较」不再是换后端的理由。

历史窗口策略要声明：

```python
LOOKBACK_DAYS = 8
EXECUTION_BACKEND = "python_history_legacy"

def filter_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    if df.is_empty() or "date" not in df.columns:
        return df
    hist = df.sort(["symbol", "date"]).with_columns([
        pl.col("close").shift(1).over("symbol").alias("_prev_close"),
    ])
    return hist.filter(pl.col("close") > pl.col("_prev_close"))
```

使用 `filter_history()` 时必须同时声明其读取的最终公开字段，例如：

```python
REQUIRED_FEATURES = {"ma20", "momentum_20d"}
```

`filter_history()` 必须返回所有匹配行，不要只过滤最新日期；回测需要全区间命中。
返回的帧不要 `select` 裁剪列：引擎要在返回帧上做基础过滤。

enriched 只内置 ma5/10/20/30/60，没有 MA100 等其它均线：窗口内自行计算，
`pl.col("close").rolling_mean(100).over("symbol")`（跨日算子必须带 `.over("symbol")`）。
`LOOKBACK_DAYS` 必须 ≥ 用到的最大窗口（引擎按交易日加载 `LOOKBACK_DAYS + 1` 根）。

## matrix_native 文件结构

使用 `matrix_native` 时，不得生成 `filter()` 或 `filter_history()`：

```python
import numpy as np
from app.backtest.matrix import (
    MarketDataMatrix, SignalMatrix, make_signal_matrix, matrix_feature,
    valid_shift as shift, valid_rolling_mean,
)

META = {
    "id": "custom_matrix_example", "name": "矩阵示例", "description": "...",
    "asset_types": ["stock"], "timeframes": ["1d"], "params": [], "scoring": {},
    "order_by": "score", "descending": True, "limit": 100,
}
EXECUTION_BACKEND = "matrix_native"

class ExampleMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset({"close", "ma20"})

    def required_warmup_bars(self, params: dict) -> int:
        return 60

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        ma5, ma20 = matrix_feature(market, "ma5"), matrix_feature(market, "ma20")
        entry = (ma5 > ma20) & (shift(ma5, 1) <= shift(ma20, 1))  # 上穿
        return make_signal_matrix(market.shape, entry=entry.astype(np.uint8))

MATRIX_STRATEGY = ExampleMatrixStrategy()
```

只有 OHLCV 是属性 `market.close/open/high/low/volume`（没有 `.data`），其它 enriched
列一律 `matrix_feature(market, "change_pct")`；有效掩码 `valid =
np.isfinite(market.close)`（没有 `"valid"` 特征），可交易看 `market.tradable`。
自定义窗口均线/极值用 `valid_rolling_mean/max/min/std/sum(values, valid, N)`；手搓
`np.cumsum` 差分必差一行。`valid_shift` 返回 float32（无效位 NaN），布尔序列平移后
要 `shift(b, 1) > 0.5` 再取反，直接 `~` 会报 ufunc invert 不支持。params 里的日期是
字符串：`date.fromisoformat(...)` 后再比较，直接比字符串永不命中。

## minute_filter 分钟策略

仅支持 A 股。输入是当日分钟 K 窗口，列为 `symbol/datetime/open/high/low/close/volume/amount`，
按 `symbol/datetime` 排序；datetime 是北京时间墙钟，volume 为手，amount 为元，价格沿用仓库复权口径。

```python
import polars as pl

META = {
    "id": "ai_minute_example", "name": "分钟示例", "asset_types": ["stock"],
    "timeframes": ["1m"], "params": [], "scoring": {}, "basic_filter": {"enabled": False},
}
EXECUTION_BACKEND = "minute_filter"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []

def filter_minute_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    return df.sort(["symbol", "datetime"]).group_by("symbol").agg(
        close=pl.col("close").last(), last_datetime=pl.col("datetime").last(),
    )
```

- 返回每标的一行，含 symbol、close、last_datetime；条件公式在函数内计算。
- 单分钟涨幅用本分钟收盘/上一分钟收盘-1；前20分钟均量用 volume.shift(1).rolling_mean(20)，分组后计算，不含当前根。
- 窗口按标的、交易日、上下午会话分组；不足根数、零基准或缺口时不触发。
- 实盘需按北京时间过滤当前分钟；回测只能用触发时刻及以前的数据。
- 日线指标不在分钟帧中。需要日线条件时声明 META.daily_history_bars（1..250），入口增加关键字参数 daily=None；由引擎注入日线窗口。
- 分钟 scoring 可引用函数返回的数值列，权重仍须和为1；不要用分钟帧没有的日线评分字段。

## 日线常用字段

通用：`symbol`, `date`, `name`

价格：`open`, `high`, `low`, `close`, `raw_close`, `raw_high`, `raw_low`, `prev_close`, `change_pct`, `change_amount`, `amount`, `amplitude`

均线：`ma5`, `ma10`, `ma20`, `ma30`, `ma60`, `ema5`, `ema10`, `ema20`, `ema30`, `ema60`

技术指标：`macd_dif`, `macd_dea`, `macd_hist`, `boll_upper`, `boll_lower`, `kdj_k`, `kdj_d`, `kdj_j`, `rsi_6`, `rsi_14`, `rsi_24`, `atr_14`

量能：`volume`, `vol_ma5`, `vol_ma10`, `vol_ratio_5d`, `turnover_rate`

动量与波动：`momentum_5d`, `momentum_10d`, `momentum_20d`, `momentum_30d`, `momentum_60d`, `annual_vol_20d`, `high_60d`, `low_60d`

虚拟评分：`ma20_bias = close / ma20 - 1`（仅内存计算）。

涨跌停：`consecutive_limit_ups`, `consecutive_limit_downs`

市值相关：`total_shares`, `float_shares`，可用 `close * total_shares` 估算总市值。

## 常用信号列

信号列是布尔值，用 `.fill_null(False)`；名字只能用下列的 (及自定义 `csg_*`/`csgi_*`)，编造的名字运行时报错。

- 均线交叉：`signal_ma_golden_5_20` / `signal_ma_dead_5_20`（MA5 上穿/下穿 MA20）、
  `signal_ma_golden_5_60` / `signal_ma_dead_5_60`、`signal_ma_golden_20_60`
- MACD：`signal_macd_golden` 金叉 / `signal_macd_dead` 死叉
- 均线突破：`signal_ma20_breakout` / `signal_ma20_breakdown`
- 新高低：`signal_n_day_high`（60 日新高）/ `signal_n_day_low`
- 布林：`signal_boll_breakout_upper` / `signal_boll_breakdown_lower`
- 量价与涨跌停：`signal_volume_surge` 放量、`signal_limit_up` 涨停、
  `signal_limit_down` 跌停、`signal_limit_down_recovery` 跌停翘板、
  `signal_broken_limit_up` 炸板

没有现成信号就在 filter_history 里算, 别用「缺列回退 True」兜底 (会静默买全市场)。
涨跌停策略优先用 `consecutive_limit_ups >= 1`。

## 不可直接引用的数据

不在 enriched 中, 不能引用：财务、扩展数据、概念/行业/人气排名/资金流向、盘中分时价、五档盘口。

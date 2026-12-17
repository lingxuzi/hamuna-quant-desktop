# AI 策略生成精简指南

只生成一个完整 Python 策略文件，直接输出代码，不要 Markdown 解释。

## 必须遵守

1. polars 策略限用 `polars/datetime/math`；矩阵策略限用 `numpy/app.backtest.matrix`。
2. AI 策略位于 `data/strategies/ai/`，`META.id` 用指定的 `ai_` ID。
3. 禁止文件读写和 `open/exec/eval/__import__/getattr/…` 等危险调用；含 `__x__` 的名字/字符串(含拼接)与 `pl.os/np.lib` 等模块句柄一律禁用。
4. `META.params` 只放可调项：必填 `id/label/type/default`；float/int 必须给 `min/max/step`，select 必须给 `options`。
5. `META.scoring` 必须是扁平的 `{"字段名": 权重}`（可留空 `{}`），禁止嵌套成 `{"features": {...}}` / `{"weights": {...}}`；使用真实数值字段或 `ma20_bias`；非空时权重和为 1.0。正权重=字段越大越优先，不要照抄示例或用 `ma20_bias`/`momentum_20d` 追高。
6. `ENTRY_SIGNALS/EXIT_SIGNALS` 只选文末「当前可用信号」中的相关信号，无匹配项可为空。
7. `RULES` 用中文列出至少 3 条核心逻辑。
8. `META.asset_types` 必须声明（如 `["stock"]`）；`META.timeframes` 必须声明：日线 `["1d"]`、分钟 `["1m"]`。
9. 优先 Polars 向量化；只用真实存在的方法（`rolling_mean/_sum/_std/_min/_max/_median`、`ewm_mean`；无 `rolling_count`）。
10. `META` 须为顶层字面量字典（可用 `META: dict = {...}`），禁止改名或动态构造。
11. 执行后端只能在 `polars_expr`、`matrix_native`、`minute_filter` 三档里选（必须导得进 QMT）：
    ① 用户要分钟/分时/盘中条件 → `minute_filter`（见下方小节）；
    ② 其余先答一句：**filter() 能不能只用 `ENTRY_SIGNALS` 里已注册的信号列拼出来？**
    能 → `polars_expr`（例：`ENTRY_SIGNALS = ["signal_limit_up"]`，
    `filter()` 返回 `pl.col("signal_limit_up")`）；
    不能（自算均线/量比/涨跌幅，或上穿下穿/金叉死叉、连续 N 日、N 日新高、
    涨停后第 X 日、前高前低、最近 N 天内出现过等多日比较）→ `matrix_native` + `MATRIX_STRATEGY`；
    不得用一个与规则无关的已注册信号凑 `filter()`（例如规则写 RSI 却填 `signal_boll_*`）；
    规则要求的指标族（均线/MACD/布林/量能/新高/涨跌停）没有对应已注册信号时必须用 `matrix_native`；
    ③ 不得出现 `filter_history`（python_history_legacy 不可用）。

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
    # scoring 扁平 {字段名: 权重}，可留空 {}；权重和=1.0；字段取 enriched 真实列或 ma20_bias
    # 按规则选字段；不要照抄或用 ma20_bias/momentum 追高
    "scoring": {},
    "order_by": "score", "descending": True, "limit": 100,
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []
# 仅在规则要求风控时设置，不要照抄
STOP_LOSS = None
MAX_HOLD_DAYS = None

RULES = """
1. 规则一
2. 规则二
3. 规则三
"""

def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    # 示例表达式（必须按策略规则替换，不得原样保留）：引用信号列或数据列
    return pl.col("signal_limit_up").fill_null(False)
```

`filter()` 一个数据列都不引用（照抄 `pl.lit(True)`）= 选全市场，引擎会判「选股逻辑为空」让模型重写。
不得照抄模板里的 `策略中文名` / 占位描述 / 占位 `RULES`；`META.params` 声明的每个参数都必须在
`filter()` / `compute_signals()` 中实际读取，不再需要的参数从 `META.params` 删除。

`filter()` 不会先跑 `with_columns`，不能引用自造辅助列。默认只拿到「当日一行一标的」；
声明 `LOOKBACK_DAYS = N` 后输入变成「N 个交易日 × 全市场」，跨日算子才可用且必须带
`.over("symbol")`（不带会串票，静默算错）。`signal_*` 已含跨日语义，可直接引用。
`ENTRY_SIGNALS` 最多 8 个（QMT 导出真值表校验上限），`filter()` 只能引用这些信号列。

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
RULES = """
1. MA5 上穿 MA20
2. 只做 A 股
3. 矩阵原生实现
"""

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
矩阵轴序是 **（交易日 × 标的）**，`market.shape == (T, A)`；不要写成（标的 × 交易日）。
`required_fields()` 必须列出 `compute_signals` 用到的所有非 OHLCV 字段；
`required_warmup_bars()` 必须 ≥ 用到的最大 rolling/shift 窗口（不足会静默丢早期信号）。
自定义窗口均线/极值用 `valid_rolling_mean/max/min/std/sum(values, valid, N)`；手搓
`np.cumsum` 差分必差一行。`valid_shift` 返回 float32（无效位 NaN），布尔序列平移后
要 `shift(b, 1) > 0.5` 再取反，直接 `~` 会报 ufunc invert 不支持。params 里的日期是
字符串：`date.fromisoformat(...)` 后再比较，直接比字符串永不命中。

### 矩阵 API 的参数名照抄, 不要臆造

`make_signal_matrix(shape, *, entry=None, exit=None, score=None,
entry_signal_code=None, exit_signal_code=None, entry_signal_ids=(),
exit_signal_ids=(), entry_price_low=None, entry_price_high=None)` —— 只有这些参数名。
`entry_price_low/high` 是可选盘中入场价格区间（形状同 `entry`，float32；NaN 表示该侧无界；
两侧都 NaN 或都省略 = 无盘中价格条件）。挂在 `entry != 0` 的格子上，引擎用该执行日分钟K
扫描：开盘在区间内按开盘价成交；低于下沿则等上触下沿按 `low` 成交；高于上沿则等回落
上沿按 `high` 成交；全天未进入区间则不买（不回退收盘价）；该日无分钟数据也不买。支持只设
单侧（另一侧 NaN）。若规则是「昨日指标 → 次日盘中价格触发」，在 `compute_signals` 里把
昨日的价格区间用 `shift(..., 1)` 对齐到信号行即可；涨跌停/停牌仍由引擎自动拦截。**打分由 `META.scoring` 决定**（引擎按权重
算），不要写 `scoring_features=`/`scoring=` 这类不存在的参数（会报 unexpected
keyword argument）。`matrix_feature(market, "列名")`；`valid_shift(values,
periods=1, valid_mask=None)`、`valid_rolling_mean/max/min/std/sum(values,
valid_mask, window)` —— 参数名照抄，别改成 `valid`/`N`。

### 矩阵策略通用契约（离场 / 打分 / 参数 / 规则一致性）

**离场分两层，不要混用：**

1. `exit` 掩码：无状态信号离场，只能表达「当日满足某条件就卖」，不能读取买入价；
   没有信号卖点时可留全零，但必须由下面的顶层风控常量覆盖规则里的离场要求。
2. 顶层风控常量（由撮合引擎按持仓成本执行，QMT 导出同口径）：
   - `STOP_LOSS = -0.10`（也接受正数，按 `abs` 当比例）：相对买入价亏损达到阈值即止损；
   - `EXIT_ON_PROFIT_OPEN = True`：持仓且非建仓日，开盘价 > 买入价即按开盘价卖出；
   - `TAKE_PROFIT = 0.10`：固定涨幅止盈（最小 1%，不能表达「任意浮盈开盘即卖」）；
   - `TRAILING_STOP`、`TRAILING_TAKE_PROFIT_ACTIVATE`、`TRAILING_TAKE_PROFIT_DRAWDOWN`、`MAX_HOLD_DAYS`。
   风控离场优先于 `exit` 信号 / `MAX_HOLD_DAYS` / 期末强平；`EXIT_ON_PROFIT_OPEN` 优先级最高。
   风控参数可选用 `META.params` 暴露成可调参数，id 必须是框架统一键名：`stop_loss`、
   `take_profit`、`exit_on_profit_open`、`trailing_stop`、`trailing_take_profit_activate`、
   `trailing_take_profit_drawdown`、`max_hold_days`。引擎会直接消费这些 id（优先级：本次
   回测 overrides > `META.params` > 顶层常量），不需要在 `compute_signals` 里再读它们；
   其他 id 仍必须在代码里真正读取使用。没有在 `META.params` 暴露的风控条件写顶层常量。

**打分与排序只有一份真相：**

- `META.scoring` 非空时，引擎按字段横截面归一化加权算分并覆盖 `compute_signals` 返回的
  `score`；此时不要再手算同权重 `score`。`META.scoring = {}` 且 `order_by = "score"` 时，
  才使用 `compute_signals` 返回的 `score`（可用于按自定义指标如 EHH 排序）。
- 规则要求「按某指标降序取前 N 只」必须体现在 `entry` 掩码截断或 `score` 排序里；
  `META.limit` 只影响选股展示，不影响回测持仓数（回测由 `max_positions` 控制）。
- `META.params` 每个参数都必须在 `compute_signals` / `required_warmup_bars` 中真正被使用。

**字段与有效性：**

- `required_fields()` 只列 `compute_signals` 真正用到的非 OHLCV 字段，不留未使用字段；
  OHLCV 直接 `market.open/high/low/close/volume`，其余一律 `matrix_feature`。
- rolling / shift 的 `valid_mask` 用 `np.isfinite(源数组)`（或 `ooo_valid` 这类派生有效掩码），
  不要用与源无关的 `valid`；`required_warmup_bars()` 覆盖最大窗口 + 所有 shift 的叠加。
- 代码条件与 `RULES` 必须一一对应：不要私自加 `ehh > 0`、`momentum > 0` 等规则未写的过滤，
  也不要漏掉规则里的排序 / 数量截断。规则里的「昨日决策 + 次日盘中价格区间触发」用
  `entry_price_low/high` 表达（无需写分钟扫描代码）；其他逐分钟形态条件才改用
  `minute_filter`。涨跌停/停牌由引擎自动拦截，不用手写。

## minute_filter 分钟策略

`META.timeframes` 必须是 `["1m"]`，`META.asset_types` 必须是 `["stock"]`，只定义
`filter_minute_history(df, params)`，返回值必须包含 `symbol/close/last_datetime`
（回测按触发分钟收盘价入场、按 last_datetime 记录触发时间）。
输入是当日分钟 K（`symbol/datetime/open/high/low/close/volume/amount`），引擎已注入
盘中信号列 `csgi_*`（当日条件上升沿）。导出 QMT 时函数不随脚本运行：入场只按
`ENTRY_SIGNALS` 里声明的 `csgi_*` 重算，所以：

- `ENTRY_SIGNALS` 必须非空且全是**已注册**的 `csgi_*`（「自定义信号」里 timeframe=intraday 的信号，见文末「当前可用信号」），最多 6 个（导出真值表校验上限）；不得编造未注册的 `csgi_*` 名字（如 `csgi_jjj_trigger`）；规则需要日线指标计算且清单里没有对应盘中信号时，改用 `matrix_native` 实现，不要用假信号冒充；
- 函数里只用 `pl.col("csgi_xxx")` 过滤和 `symbol/datetime/close` 等聚合列，
  不得写价格、量比、涨跌幅等自算条件（导出后会丢，买得比回测多）；
- `META.params` 的每个参数必须在函数里实际读取并参与计算，不得只赋值给从不读取的局部变量；
- `META.scoring` 只能用盘中特征：`price/vwap/pct_vs_prev_close/pct_from_open/
  vol_ratio_1m_today/vol_ratio_3m_today/vol_ratio_5m_today/day_high_dist/
  day_low_dist/open_30m_high_dist/open_30m_low_dist`；
- 不得声明 `daily_history_bars`（日线上下文导出后不存在）。

```python
EXECUTION_BACKEND = "minute_filter"
ENTRY_SIGNALS = ["csgi_xxx"]
EXIT_SIGNALS = []
RULES = """
1. 盘中信号触发入场
2. 只做 A 股
3. 按触发分钟收盘价成交
"""

def filter_minute_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    hit = df.filter(pl.col("csgi_xxx").fill_null(False))
    return hit.group_by("symbol").agg(
        close=pl.col("close").last(),
        last_datetime=pl.col("datetime").max(),
    )
```

## 日线常用字段

通用：`symbol`, `date`, `name`

价格：`open`, `high`, `low`, `close`, `raw_close`, `raw_high`, `raw_low`, `prev_close`, `change_pct`, `change_amount`, `amount`, `amplitude`

均线：`ma5`, `ma10`, `ma20`, `ma30`, `ma60`, `ema5`, `ema10`, `ema20`, `ema30`, `ema60`

技术指标：`macd_dif`, `macd_dea`, `macd_hist`, `boll_upper`, `boll_lower`, `kdj_k`, `kdj_d`, `kdj_j`, `rsi_6`, `rsi_14`, `rsi_24`, `atr_14`

量能：`volume`, `vol_ma5`, `vol_ma10`, `vol_ratio_5d`, `turnover_rate`

动量与波动：`momentum_5d`, `momentum_10d`, `momentum_20d`, `momentum_30d`, `momentum_60d`, `annual_vol_20d`, `high_60d`, `low_60d`

矩阵内置计算字段（`matrix_feature()` 可用）：`amihud_20d`, `amount_mean_20d`, `amount_ratio_5d`, `amplitude_trend_20_60`, `atr_pct`, `boll_position`, `boll_width`, `close_position`, `distance_from_low_60d`, `distance_to_high_240d`, `distance_to_high_60d`, `downside_vol_20d`, `gap_return`, `intraday_ret_20d`, `intraday_return`, `kdj_kd_diff`, `limit_up_count_20d`, `limit_up_count_60d`, `log_amount`, `log_float_mv`, `macd_dea_pct`, `macd_dif_pct`, `macd_hist_pct`, `max_ret_20d`, `mom_accel_20_60`, `obv_trend_20d`, `overnight_ret_20d`, `position_240d`, `ret_skew_20d`, `rsi_14_delta_5d`, `turnover_mean_20d`, `turnover_ratio_5d`, `turnover_std_20d`, `turnover_z_60d`, `up_days_20d`, `vol_ratio_10d`, `vol_regime_5_60`, `vol_trend_5_10`, `vol_trend_5_60`, `vol_price_corr_20d`, `vwap_bias`；也支持动态 `maN`/`emaN`/`rsi_N`/`momentum_Nd` 以及对应 `_bias`。

虚拟评分：`ma20_bias = close / ma20 - 1`（仅内存计算）。

涨跌停：`consecutive_limit_ups`, `consecutive_limit_downs`

市值相关：`total_shares`, `float_shares`，可用 `close * total_shares` 估算总市值。

## 信号使用

可用信号由文末的实时目录「当前可用信号」提供，只能用目录里的列名；编造或自行
创建的列名不能作为注册信号使用。`polars_expr` 的 `ENTRY_SIGNALS` 和 `EXIT_SIGNALS`
只填写目录中已注册的信号（最多 8 个），`filter()` 只引用这些信号列。信号列是布尔值，
用 `.fill_null(False)`；矩阵策略自己算，别用「缺列回退 True」兜底（会静默买全市场）。
涨跌停策略优先用 `consecutive_limit_ups >= 1`。

## 不可直接引用的数据

不在 enriched 中, 不能引用：财务、扩展数据、概念/行业/人气排名/资金流向、盘中分时价、五档盘口、
两融标的资格/融资融券余额、北向/沪深股通持股、股东户数/龙虎榜、停复牌状态。
不得编造 `is_margin_tradable` 这类字段名；规则依赖这些未接入数据时，不要用近似指标冒充，
在 `RULES` 里如实注明该条件因数据未接入未实现。

/**
 * 各执行后端的代码骨架。模板必须能通过后端 `/code/validate`，
 * 否则用户一进编辑器就看到「代码有问题」—— 起点必须是绿的。
 *
 * 只给 lite 能导出 QMT 的后端（见 lib/qmt.ts）：polars_expr / matrix_native / minute_filter。
 * python_history_legacy 导出的脚本 QMT 跑不动，不在这里出现。
 *
 * `basic_filter` 段与 frontend_v2 的默认基础参数同一份默认值（价格 5~200、
 * 流通市值 30~1500 亿、换手率 ≥1%、排除 ST、沪深主板/创业板/科创板）。
 * 用户要改就在设置页的默认基础参数里改，这里只负责填进骨架。
 */
import type { ExecutionBackend } from './api'
import {
  basicFilterPython,
  loadDefaultBasicFilter,
  type DefaultStrategyBasicFilter,
} from './basicFilterDefaults'

/** 写代码时的后端（必须有骨架）。auto_qmt 只在 AI 弹窗里选，编辑器不落地成代码。 */
export type LiteBackend = Extract<ExecutionBackend, 'polars_expr' | 'matrix_native' | 'minute_filter'>
/** AI 弹窗的后端：受限自选 + 两个具体档。全仓库 auto 不在 lite 出现 —— 它可能
 *  选到 python_history_legacy，而那一档导不出 QMT（lib/qmt.ts 的 QMT_BACKENDS）。 */
export type AiBackend = LiteBackend | 'auto_qmt'

export const LITE_BACKENDS: readonly { value: LiteBackend; label: string; hint: string }[] = [
  { value: 'polars_expr', label: 'Polars 表达式', hint: '逐日横截面筛选' },
  { value: 'matrix_native', label: '矩阵原生', hint: '跨日状态 / 自定义循环' },
  { value: 'minute_filter', label: '一分钟策略', hint: '盘中分钟信号触发' },
]

export const AI_BACKENDS: readonly { value: AiBackend; label: string; hint: string }[] = [
  { value: 'auto_qmt', label: '自动判断', hint: '按规则在下列三档中选' },
  ...LITE_BACKENDS,
]

// 骨架里的 basic_filter 由默认基础参数生成 (见 basicFilterDefaults), 不在模板里
// 写死 —— 用户在设置里改过默认参数后, 新骨架要跟着变。
const BASIC_FILTER_PLACEHOLDER = '__BASIC_FILTER__' 

const POLARS_TEMPLATE = `"""一句话说明策略逻辑"""

import polars as pl

META = {
    "id": "custom_starter",
    "name": "未命名策略",
    "description": "",
    "tags": [],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "basic_filter": {
${BASIC_FILTER_PLACEHOLDER}
    },
    "params": [],
    "scoring": {},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}

EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["signal_n_day_high"]
EXIT_SIGNALS = ["signal_ma20_breakdown"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20

RULES = """
1. 规则一
2. 规则二
3. 规则三
"""


def filter(df: pl.DataFrame, params: dict) -> pl.Expr:
    # 这里才是选股逻辑。必须真的引用数据列 —— 返回 pl.lit(True) 等于选全市场,
    # 回测结果和别的空策略没有区别, 引擎会判「选股逻辑为空」直接拒收。
    # 例: pl.col("signal_n_day_high") 只留创 N 日新高的票。
    return pl.col("signal_n_day_high")
`

const MATRIX_TEMPLATE = `"""矩阵原生策略：需要跨日状态时用它"""

import numpy as np

from app.backtest.matrix import MarketDataMatrix, SignalMatrix, make_signal_matrix, matrix_feature

META = {
    "id": "custom_matrix",
    "name": "未命名矩阵策略",
    "description": "",
    "tags": ["矩阵"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "basic_filter": {
${BASIC_FILTER_PLACEHOLDER}
    },
    "params": [],
    "scoring": {},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}

EXECUTION_BACKEND = "matrix_native"
ENTRY_SIGNALS = []
EXIT_SIGNALS = []
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20


class CustomMatrixStrategy:
    def required_fields(self) -> frozenset[str]:
        return frozenset({"close", "ma20"})

    def required_warmup_bars(self, params: dict) -> int:
        return 60

    def compute_signals(self, market: MarketDataMatrix, params: dict) -> SignalMatrix:
        # entry 是 bool 矩阵（日 × 票），True = 当日收盘选入。
        entry = market.close > matrix_feature(market, "ma20")
        return make_signal_matrix(market.shape, entry=entry.astype(np.uint8))


MATRIX_STRATEGY = CustomMatrixStrategy()
`

const MINUTE_TEMPLATE = `"""一分钟策略：盘中信号触发后买入"""

import polars as pl

META = {
    "id": "custom_minute_strategy",
    "name": "未命名分钟策略",
    "description": "",
    "tags": ["分钟"],
    "asset_types": ["stock"],
    "timeframes": ["1m"],
    "basic_filter": {
${BASIC_FILTER_PLACEHOLDER}
    },
    "params": [],
    "scoring": {},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}

EXECUTION_BACKEND = "minute_filter"
# 改成设置页「盘中信号」里创建的信号 id（列名 csgi_<id>）
ENTRY_SIGNALS = ["csgi_my_signal"]
EXIT_SIGNALS = []
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 1

def filter_minute_history(df: pl.DataFrame, params: dict) -> pl.DataFrame:
    hit = df.filter(pl.col("csgi_my_signal").fill_null(False))
    return hit.group_by("symbol").agg(
        close=pl.col("close").last(),
        last_datetime=pl.col("datetime").max(),
    )
`

const TEMPLATES: Record<LiteBackend, string> = {
  polars_expr: POLARS_TEMPLATE,
  matrix_native: MATRIX_TEMPLATE,
  minute_filter: MINUTE_TEMPLATE,
}

/** 后端 → 骨架。换后端时用它整份替换未改过的代码。 */
/** 把默认基础参数填进骨架的 basic_filter 段 */
export function applyBasicFilter(
  code: string,
  bf: DefaultStrategyBasicFilter = loadDefaultBasicFilter(),
): string {
  return code.split(BASIC_FILTER_PLACEHOLDER).join(basicFilterPython(bf))
}

export function templateFor(
  backend: LiteBackend,
  bf: DefaultStrategyBasicFilter = loadDefaultBasicFilter(),
): string {
  return applyBasicFilter(TEMPLATES[backend], bf)
}

/**
 * 是否仍是某份原样骨架（用户没动过）—— 只有这种情况换后端才敢整份替换。
 * 基础参数会随用户设置变化，比较时把它整段抹掉，只比骨架本身。
 */
export function isPristineTemplate(code: string): boolean {
  return Object.values(TEMPLATES).map(normalize).includes(normalize(code))
}

const BASIC_FILTER_LINE =
  /^\s*"(price_min|price_max|market_cap_min|market_cap_max|float_cap_min|float_cap_max|amount_min|amount_max|turnover_min|turnover_max|exclude_st|exclude_new_days|boards)":.*$/gm

function normalize(code: string): string {
  // 模板字面量保留了源文件的 CRLF, 而运行时填进去的行是 LF —— 先统一换行,
  // 否则「骨架 vs 已填参数」只差一个回车就判不出是同一份骨架。
  return code
    .replace(/\r\n/g, '\n')
    .replace(BASIC_FILTER_LINE, '')
    .replace(BASIC_FILTER_PLACEHOLDER, '')
    // 删完参数字段会留下连续空行, 折叠成一行 —— 模板里原来就只有一个占位行
    .replace(/\n{2,}/g, '\n')
}

/** 把 META 里的 id / name 换成用户当前填的值，避免两份真相 */
export function withMeta(code: string, id: string, name: string): string {
  return code
    .replace(/^(\s*"id"\s*:\s*)"[^"]*"/m, `$1${JSON.stringify(id || 'custom_starter')}`)
    .replace(/^(\s*"name"\s*:\s*)"[^"]*"/m, `$1${JSON.stringify(name.trim() || '未命名策略')}`)
}

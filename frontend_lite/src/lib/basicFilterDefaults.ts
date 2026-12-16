/**
 * 新建策略的默认基础过滤参数。
 *
 * 与完整版 frontend_v2 的「默认基础参数」同一套形状、默认值、存储键与 Python
 * 字面量 (renderBasicFilterPy): 内置一份兜底, 用户在设置里改过的直接以对象
 * 存在 localStorage (`default-strategy-basic-filter`), 读取时合并覆盖内置值。
 */
export interface DefaultStrategyBasicFilter {
  price_min: number | null
  price_max: number | null
  float_cap_min: number | null
  float_cap_max: number | null
  amount_min: number | null
  amount_max: number | null
  turnover_min: number | null
  turnover_max: number | null
  exclude_st: boolean
  boards: string[]
}

export const ALL_BOARDS = ['沪主板', '深主板', '创业板', '科创板', '北交所'] as const

export const BUILTIN_DEFAULT_BASIC_FILTER: DefaultStrategyBasicFilter = {
  price_min: 5,
  price_max: 200,
  float_cap_min: 30e8,
  float_cap_max: 1500e8,
  amount_min: null,
  amount_max: null,
  turnover_min: 1,
  turnover_max: null,
  exclude_st: true,
  boards: ['沪主板', '深主板', '创业板', '科创板'],
}

const STORAGE_KEY = 'default-strategy-basic-filter'

export function saveDefaultBasicFilter(bf: DefaultStrategyBasicFilter): void {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(bf))
}

export function loadDefaultBasicFilter(): DefaultStrategyBasicFilter {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return { ...BUILTIN_DEFAULT_BASIC_FILTER }
    const saved = JSON.parse(raw) as Partial<DefaultStrategyBasicFilter>
    return { ...BUILTIN_DEFAULT_BASIC_FILTER, ...saved }
  } catch {
    return { ...BUILTIN_DEFAULT_BASIC_FILTER }
  }
}

/** Python 字面量 (True/False/None), 供策略骨架里的 META.basic_filter 使用 */
function py(value: number | null | boolean): string {
  if (value === null) return 'None'
  if (typeof value === 'boolean') return value ? 'True' : 'False'
  return String(value)
}

/**
 * 生成 META 里 basic_filter 的缩进块内容 (不含外层大括号)。
 * 逐字对齐 frontend_v2 StrategyBuilderDialog.renderBasicFilterPy:
 * 固定补 market_cap_min: None 与 exclude_new_days: 30。
 */
export function basicFilterPython(bf: DefaultStrategyBasicFilter): string {
  const boards = bf.boards?.length ? bf.boards : [...ALL_BOARDS]
  return [
    `        "price_min": ${py(bf.price_min)}, "price_max": ${py(bf.price_max)},`,
    `        "market_cap_min": None,`,
    `        "float_cap_min": ${py(bf.float_cap_min)}, "float_cap_max": ${py(bf.float_cap_max)},`,
    `        "amount_min": ${py(bf.amount_min)}, "amount_max": ${py(bf.amount_max)},`,
    `        "turnover_min": ${py(bf.turnover_min)}, "turnover_max": ${py(bf.turnover_max)},`,
    `        "exclude_st": ${py(bf.exclude_st)}, "exclude_new_days": 30,`,
    `        "boards": [${boards.map((b) => `"${b}"`).join(', ')}],`,
  ].join('\n')
}

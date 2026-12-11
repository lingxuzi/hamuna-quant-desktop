/**
 * 新建策略的默认基础过滤参数。
 *
 * 与完整版的「默认基础参数」同一套语义: 内置一份兜底, 用户在设置里改过的
 * 存在 localStorage (`lite-default-basic-filter`), 读取时合并覆盖内置值。
 * lite 目前没有这套设置 UI, 但键和形状先对齐完整版, 以后补界面不用改数据。
 */
export interface DefaultStrategyBasicFilter {
  price_min: number | null
  price_max: number | null
  market_cap_min: number | null
  market_cap_max: number | null
  float_cap_min: number | null
  float_cap_max: number | null
  amount_min: number | null
  amount_max: number | null
  turnover_min: number | null
  turnover_max: number | null
  exclude_st: boolean
  exclude_new_days: number
}

export const BUILTIN_DEFAULT_BASIC_FILTER: DefaultStrategyBasicFilter = {
  price_min: 3,
  price_max: 200,
  market_cap_min: null,
  market_cap_max: null,
  float_cap_min: null,
  float_cap_max: null,
  amount_min: 50_000_000,
  amount_max: null,
  turnover_min: null,
  turnover_max: null,
  exclude_st: true,
  exclude_new_days: 30,
}

const STORAGE_KEY = 'lite-default-basic-filter'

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

/** 生成 META 里 basic_filter 的缩进块内容 (不含外层大括号) */
export function basicFilterPython(bf: DefaultStrategyBasicFilter): string {
  const line = (k: string, v: number | null | boolean) => `        ${JSON.stringify(k)}: ${py(v)},`
  return [
    line('price_min', bf.price_min),
    line('price_max', bf.price_max),
    line('market_cap_min', bf.market_cap_min),
    line('market_cap_max', bf.market_cap_max),
    line('float_cap_min', bf.float_cap_min),
    line('float_cap_max', bf.float_cap_max),
    line('amount_min', bf.amount_min),
    line('amount_max', bf.amount_max),
    line('turnover_min', bf.turnover_min),
    line('turnover_max', bf.turnover_max),
    line('exclude_st', bf.exclude_st),
    line('exclude_new_days', bf.exclude_new_days),
  ].join('\n')
}
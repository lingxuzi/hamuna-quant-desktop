/**
 * 统一工作台的标签。
 *
 * 回测 / 策略库 / 编辑器 / 选股 合并成一页后, 当前面板写进 URL (?tab=), 这样
 * 深链 (/?tab=editor&id=xxx) 还能用, 旧路径 /editor、/screener、/strategies
 * 重定向过来也落到同一个位置。
 */
export const TERMINAL_TABS = [
  { key: 'backtest', label: '回测' },
  // 策略库与编辑器合并成一页 (左栏策略、右栏代码), 不再分两个标签
  { key: 'strategies', label: '策略' },
  { key: 'screener', label: '选股' },
] as const

export type TerminalTabKey = (typeof TERMINAL_TABS)[number]['key']

const TAB_KEYS = new Set<string>(TERMINAL_TABS.map((t) => t.key))

/** 旧标签名 → 新标签 (编辑器已并入「策略」页, 老深链要落到同一处)。 */
const LEGACY_TAB_ALIAS: Record<string, TerminalTabKey> = {
  editor: 'strategies',
}

/** 地址栏里的 tab 值 → 面板 key; 不认识的一律回落到「回测」。 */
export function resolveTerminalTab(raw: string | null | undefined): TerminalTabKey {
  if (!raw) return 'backtest'
  if (TAB_KEYS.has(raw)) return raw as TerminalTabKey
  return LEGACY_TAB_ALIAS[raw] ?? 'backtest'
}

/** 地址栏里的 tab 是否合法 (旧别名算合法: 它会被 resolve 到新标签, 不该被纠正)。 */
export function isTerminalTab(raw: string | null | undefined): boolean {
  if (!raw) return false
  return TAB_KEYS.has(raw) || raw in LEGACY_TAB_ALIAS
}

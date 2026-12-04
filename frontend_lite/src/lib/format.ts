/** 数值格式化。全部按 A 股习惯：红涨绿跌由 CSS 类决定，这里只管符号和精度。 */

export const pct = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? '—' : `${v >= 0 ? '+' : ''}${(v * 100).toFixed(digits)}%`

export const rawPct = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? '—' : `${(v * 100).toFixed(digits)}%`

export const money = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v)
    ? '—'
    : v.toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })

export const int = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) ? '—' : v.toLocaleString('zh-CN')

export const fixed = (v: number | null | undefined, digits = 2): string =>
  v == null || !Number.isFinite(v) ? '—' : v.toFixed(digits)

/** 涨跌配色类：A 股红涨绿跌 */
export const tone = (v: number | null | undefined): string =>
  v == null || !Number.isFinite(v) || v === 0 ? '' : v > 0 ? 'up' : 'dn'

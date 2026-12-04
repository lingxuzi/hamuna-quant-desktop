/**
 * 选股结果的本地二次筛选。
 *
 * 后端只按策略条件出票；界面上的「现价 / 涨幅 / 市值…」是在结果集上再筛一刀，
 * 不必回后端重算 —— 结果集最多几百行，前端过滤是毫秒级。
 * 口径与 frontend_v2/src/components/screener/ScreenerFilter.tsx 保持一致，
 * 否则同一个条件在两套前端里会筛出不同的票。
 */
import type { ScreenerRow } from './api'

export const BOARDS = ['沪主板', '深主板', '创业板', '科创板', '北交所'] as const
export type BoardType = (typeof BOARDS)[number]

export function getBoardType(symbol: string): BoardType | null {
  if (/^(300|301)/.test(symbol)) return '创业板'
  if (/^688/.test(symbol)) return '科创板'
  if (/\.BJ$/.test(symbol)) return '北交所'
  if (/^60[0135]/.test(symbol)) return '沪主板'
  if (/^00[012]/.test(symbol)) return '深主板'
  return null
}

export interface ScreenerFilter {
  priceMin: string
  priceMax: string
  changePctMin: string
  changePctMax: string
  momentum5dMin: string
  momentum5dMax: string
  amountMin: string
  marketCapMin: string
  marketCapMax: string
  floatCapMin: string
  floatCapMax: string
  volRatioMin: string
  rsiMin: string
  rsiMax: string
  boards: string[]
  excludeST: boolean
}

export const defaultFilter: ScreenerFilter = {
  priceMin: '',
  priceMax: '',
  changePctMin: '',
  changePctMax: '',
  momentum5dMin: '',
  momentum5dMax: '',
  amountMin: '',
  marketCapMin: '',
  marketCapMax: '',
  floatCapMin: '',
  floatCapMax: '',
  volRatioMin: '',
  rsiMin: '',
  rsiMax: '',
  boards: [],
  excludeST: false,
}

export function filterActive(f: ScreenerFilter): boolean {
  if (f.boards.length > 0) return true
  if (f.excludeST) return true
  return Object.entries(f).some(
    ([k, v]) => k !== 'boards' && k !== 'excludeST' && v !== '' && v !== false,
  )
}

export function countActiveFilters(f: ScreenerFilter): number {
  let n = 0
  if (f.priceMin || f.priceMax) n++
  if (f.changePctMin || f.changePctMax) n++
  if (f.momentum5dMin || f.momentum5dMax) n++
  if (f.amountMin) n++
  if (f.marketCapMin || f.marketCapMax) n++
  if (f.floatCapMin || f.floatCapMax) n++
  if (f.volRatioMin) n++
  if (f.rsiMin || f.rsiMax) n++
  if (f.boards.length > 0) n++
  if (f.excludeST) n++
  return n
}

export function applyFilter(rows: ScreenerRow[], f: ScreenerFilter): ScreenerRow[] {
  if (!filterActive(f)) return rows
  const num = (v: string) => (v === '' ? null : Number(v))
  return rows.filter((r) => {
    // 五个板块全选等于不筛 —— 否则 getBoardType 返回 null 的边缘品种会被误删
    if (f.boards.length > 0 && f.boards.length < BOARDS.length) {
      const board = getBoardType(r.symbol)
      if (!board || !f.boards.includes(board)) return false
    }
    if (f.excludeST && /ST|退/i.test(String(r.name ?? ''))) return false

    const close = Number(r.close ?? 0)
    if (num(f.priceMin) != null && close < num(f.priceMin)!) return false
    if (num(f.priceMax) != null && close > num(f.priceMax)!) return false

    const chg = (r.change_pct ?? 0) * 100
    if (num(f.changePctMin) != null && chg < num(f.changePctMin)!) return false
    if (num(f.changePctMax) != null && chg > num(f.changePctMax)!) return false

    const m5 = (r.momentum_5d ?? 0) * 100
    if (num(f.momentum5dMin) != null && m5 < num(f.momentum5dMin)!) return false
    if (num(f.momentum5dMax) != null && m5 > num(f.momentum5dMax)!) return false

    const amount = (r.amount ?? 0) / 1e8
    if (num(f.amountMin) != null && amount < num(f.amountMin)!) return false

    const cap = (close * (r.total_shares ?? 0)) / 1e8
    if (num(f.marketCapMin) != null && cap < num(f.marketCapMin)!) return false
    if (num(f.marketCapMax) != null && cap > num(f.marketCapMax)!) return false

    const fcap = (close * (r.float_shares ?? 0)) / 1e8
    if (num(f.floatCapMin) != null && fcap < num(f.floatCapMin)!) return false
    if (num(f.floatCapMax) != null && fcap > num(f.floatCapMax)!) return false

    if (num(f.volRatioMin) != null && (r.vol_ratio_5d ?? 0) < num(f.volRatioMin)!) return false

    const rsi = r.rsi_14 ?? 0
    if (num(f.rsiMin) != null && rsi < num(f.rsiMin)!) return false
    if (num(f.rsiMax) != null && rsi > num(f.rsiMax)!) return false
    return true
  })
}

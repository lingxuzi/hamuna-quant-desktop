/**
 * 策略筛选条件表 + 策略池的本地持久化。
 *
 * 策略池是「我关心哪几个策略」的选择，存在浏览器里而不是后端：
 * 它纯属界面偏好，不该为一颗复选框去改服务端配置。
 */

// ── 筛选条件表 ────────────────────────────────────────
//
// 和 screenerFilter.ts 的字段一一对应。分开定义是因为这里只是「怎么显示」，
// 过滤逻辑在那边，改显示不用碰逻辑。

import type { ScreenerFilter } from './screenerFilter'

type NumKey = Exclude<keyof ScreenerFilter, 'boards' | 'excludeST'>

export interface FilterField {
  label: string
  min: NumKey
  max: NumKey | null
  unit: string
  step?: string
}

export const FILTER_FIELDS: FilterField[] = [
  { label: '现价', min: 'priceMin', max: 'priceMax', unit: '元', step: '0.1' },
  { label: '涨跌幅', min: 'changePctMin', max: 'changePctMax', unit: '%' },
  { label: '5日涨幅', min: 'momentum5dMin', max: 'momentum5dMax', unit: '%' },
  { label: '成交额', min: 'amountMin', max: null, unit: '亿', step: '0.5' },
  { label: '总市值', min: 'marketCapMin', max: 'marketCapMax', unit: '亿', step: '10' },
  { label: '流通市值', min: 'floatCapMin', max: 'floatCapMax', unit: '亿', step: '10' },
  { label: '量比', min: 'volRatioMin', max: null, unit: '', step: '0.1' },
  { label: 'RSI14', min: 'rsiMin', max: 'rsiMax', unit: '', step: '1' },
]

// ── 策略池 ────────────────────────────────────────────

const POOL_KEY = 'lite-screener-pool'

export function loadPool(): string[] | null {
  try {
    const raw = localStorage.getItem(POOL_KEY)
    if (!raw) return null
    const v = JSON.parse(raw)
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : null
  } catch {
    return null
  }
}

export function savePool(ids: string[]): void {
  try {
    localStorage.setItem(POOL_KEY, JSON.stringify(ids))
  } catch {
    /* 隐私模式下写不进去，退化为每次默认全选 */
  }
}

/**
 * 模拟盘多账户对比的计算口径。UI 只负责画，判断都在这里。
 *
 * 三件事：
 *   1. 排序 —— 可空列无值时恒垫底，不随升降序翻到顶部（回撤/盈亏比没数据时
 *      升序会把「没有」排成「最好」）。
 *   2. 归一化 —— 净值 / 首日净值，不同本金才能公平对比。
 *   3. 对齐 —— 各账户入场日不同、停牌日不同，日期轴必须取并集再前值填充，
 *      否则按索引对齐会把 A 账户的 3 月净值画在 B 账户的 5 月位置上。
 */

export interface CompareNavPoint {
  date: string
  nav: number
}

export interface CompareRow {
  account: string
  name: string
  status: 'active' | 'frozen'
  initial_cash: number
  /** 后端 /compare 一定返回，旧响应可能缺 */
  fees?: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number }
  total: number
  cash: number
  market_value: number
  total_pnl: number
  pnl_pct: number | null
  rounds: number
  win_rate: number
  profit_loss_ratio: number | null
  avg_holding_days: number
  realized_pnl: number
  max_drawdown: number | null
  nav: CompareNavPoint[]
  holdings_count?: number
  created_at?: string | null
  last_nav_date?: string | null
  day_change_pct?: number | null
  auto_enabled?: number
  live_total?: number | null
  live_pnl_pct?: number | null
  estimating?: boolean
}

export type CmpSortKey =
  | 'name'
  | 'total'
  | 'pnl_pct'
  | 'day_change_pct'
  | 'win_rate'
  | 'profit_loss_ratio'
  | 'rounds'
  | 'holdings_count'
  | 'last_nav_date'
  | 'realized_pnl'
  | 'max_drawdown'

export type CmpSort = { key: CmpSortKey; desc: boolean }

/** 收益前 8 名的色板：起点是主色，其余取亮色皮里对比度够的墨色 */
export const CMP_COLORS = [
  '#0b6e99',
  '#d8342f',
  '#0f8b4c',
  '#a96800',
  '#5b3a8e',
  '#0d7d8c',
  '#8a3a5c',
  '#3f5a6b',
] as const

export const CMP_NULLABLE: Partial<Record<CmpSortKey, (r: CompareRow) => boolean>> = {
  pnl_pct: (r) => r.pnl_pct == null,
  day_change_pct: (r) => r.day_change_pct == null,
  profit_loss_ratio: (r) => r.profit_loss_ratio == null,
  last_nav_date: (r) => r.last_nav_date == null,
  max_drawdown: (r) => r.max_drawdown == null,
}

export function cmpSortVal(key: CmpSortKey, r: CompareRow): string | number {
  switch (key) {
    case 'name':
      return r.name
    case 'total':
      return r.total ?? 0
    case 'pnl_pct':
      return r.pnl_pct ?? 0
    case 'day_change_pct':
      return r.day_change_pct ?? 0
    case 'win_rate':
      return r.win_rate ?? 0
    case 'profit_loss_ratio':
      return r.profit_loss_ratio ?? 0
    case 'rounds':
      return r.rounds ?? 0
    case 'holdings_count':
      return r.holdings_count ?? 0
    case 'last_nav_date':
      return r.last_nav_date ?? ''
    case 'realized_pnl':
      return r.realized_pnl ?? 0
    // 回撤取负：降序时回撤小的在前，与「越大越好」的其它列同向
    case 'max_drawdown':
      return -(r.max_drawdown ?? 0)
  }
}

export function sortCompareRows(rows: CompareRow[], sort: CmpSort): CompareRow[] {
  const dir = sort.desc ? -1 : 1
  const isNull = CMP_NULLABLE[sort.key]
  return [...rows].sort((a, b) => {
    if (isNull) {
      const na = isNull(a)
      const nb = isNull(b)
      if (na || nb) return na === nb ? 0 : na ? 1 : -1
    }
    const va = cmpSortVal(sort.key, a)
    const vb = cmpSortVal(sort.key, b)
    const c =
      typeof va === 'string' || typeof vb === 'string'
        ? String(va).localeCompare(String(vb), 'zh-Hans-CN')
        : va - vb
    return c * dir
  })
}

/** 净值归一化到起点 = 1；首值为 0 或缺失时退化为 1 避免除零 */
export function normalizeNav(nav: CompareNavPoint[]): CompareNavPoint[] {
  const base = nav[0]?.nav
  if (!base || !Number.isFinite(base) || base === 0) return []
  return nav.map((n) => ({ date: n.date, nav: n.nav / base }))
}

/** 按日期升序取并集，各序列前值填充（账户入场前为空，用首个已知值补齐） */
export function alignSeries(
  rows: CompareRow[],
): { dates: string[]; series: { row: CompareRow; values: number[] }[] } {
  const dates = Array.from(
    new Set(rows.flatMap((r) => r.nav.map((n) => n.date))),
  ).sort()
  if (!dates.length) return { dates: [], series: [] }

  const series = rows.map((row) => {
    const norm = new Map(normalizeNav(row.nav).map((n) => [n.date, n.nav]))
    const values: number[] = []
    let last = 1
    for (const d of dates) {
      const v = norm.get(d)
      if (v != null) last = v
      values.push(last)
    }
    return { row, values }
  })
  return { dates, series }
}

/** 榜单顶部的四个数字 */
export function summarize(rows: CompareRow[]): {
  count: number
  totalAssets: number
  avgPct: number | null
  best: CompareRow | null
} {
  const count = rows.length
  if (!count) return { count: 0, totalAssets: 0, avgPct: null, best: null }
  const totalAssets = rows.reduce((s, r) => s + (r.total ?? 0), 0)
  const avgPct = rows.reduce((s, r) => s + (r.pnl_pct ?? 0), 0) / count
  const best = [...rows].sort((a, b) => (b.pnl_pct ?? -1e9) - (a.pnl_pct ?? -1e9))[0]
  return { count, totalAssets, avgPct, best }
}

/** 表格/统计卡显示的收益口径：盘中估算优先，否则定版 */
export function shownTotal(r: CompareRow): number {
  return r.estimating ? (r.live_total ?? r.total) : r.total
}

export function shownPnlPct(r: CompareRow): number | null {
  return r.estimating ? (r.live_pnl_pct ?? r.pnl_pct) : r.pnl_pct
}

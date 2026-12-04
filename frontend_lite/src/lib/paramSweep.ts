import { useMemo, useState } from 'react'
import type { StrategyDetail, StrategyParamDef } from './api'

/**
 * 参数扫描（网格）配置逻辑。稳健优化与滚动检验共用一份，v2 的
 * `pages/backtest/components/paramSweep.tsx` 是同一套口径。
 *
 * 组合数上限与后端 `GRID_MAX_COMBINATIONS` 对齐：超了后端直接拒，前端先拦。
 * 校验规则也照后端 `_candidates_for` 抄：按 lo + i*step 生成候选，末值不得越界。
 */

export const GRID_MAX_COMBINATIONS = 2000

/** 可作为稳健排名主目标的白名单。胜率/持仓天数在交易少时会被运气推高，只作展示列。 */
export const PRIMARY_OBJECTIVES: { id: string; label: string }[] = [
  { id: 'sortino', label: '索提诺比率' },
  { id: 'sharpe', label: '夏普比率' },
  { id: 'calmar', label: 'Calmar 比率' },
  { id: 'total_return', label: '总收益' },
  { id: 'annual_return', label: '年化收益' },
  { id: 'profit_factor', label: '盈亏比' },
  { id: 'max_drawdown', label: '最大回撤（越小越好）' },
  { id: 'mc_maxdd_p95', label: '蒙卡回撤 P95（越小越好）' },
]

export interface Sweep {
  enabled: boolean
  min: string
  max: string
  step: string
}

export function defaultSweep(p: StrategyParamDef): Sweep {
  return {
    enabled: false,
    min: String(p.min ?? p.default ?? 0),
    max: String(p.max ?? p.default ?? 1),
    step: String(p.step ?? (p.type === 'int' ? 1 : 0.01)),
  }
}

export function sweepable(p: StrategyParamDef): boolean {
  return p.type === 'float' || p.type === 'int' || p.type === 'bool' || p.type === 'select'
}

export function candidateCount(p: StrategyParamDef, s: Sweep): number {
  if (p.type === 'bool') return 2
  if (p.type === 'select') return p.options?.length ?? 1
  const lo = Number(s.min)
  const hi = Number(s.max)
  const step = Number(s.step)
  if (!(step > 0) || hi < lo) return 0
  return Math.round((hi - lo) / step) + 1
}

/** 与后端同口径的越界检查：按 lo+i*step 生成，末值超出 max 即被拒 */
export function sweepError(p: StrategyParamDef, s: Sweep): string | null {
  if (p.type === 'bool' || p.type === 'select') return null
  const lo = Number(s.min)
  const hi = Number(s.max)
  const step = Number(s.step)
  if (Number.isNaN(lo) || Number.isNaN(hi) || Number.isNaN(step)) return `${p.label}：范围或步长非法`
  if (!(step > 0)) return `${p.label}：步长必须为正`
  if (hi < lo) return `${p.label}：最大值小于最小值`
  if (p.min != null && lo < p.min - 1e-9) return `${p.label}：下限 ${lo} 小于允许值 ${p.min}`
  if (p.max != null && hi > p.max + 1e-9) return `${p.label}：上限 ${hi} 超出允许值 ${p.max}`
  const last = lo + Math.round((hi - lo) / step) * step
  if (last > hi + 1e-9) return `${p.label}：步长 ${step} 不整除区间，末值 ${last.toFixed(4)} 超出上限`
  return null
}

/** 只包含被勾选且可扫描的参数 → 后端 param_grid 形状 */
export function buildGrid(params: StrategyParamDef[], sweeps: Record<string, Sweep>): Record<string, unknown> {
  const grid: Record<string, unknown> = {}
  for (const p of params) {
    const s = sweeps[p.id]
    if (!s?.enabled || !sweepable(p)) continue
    if (p.type === 'bool') grid[p.id] = [true, false]
    else if (p.type === 'select') grid[p.id] = p.options ?? []
    else grid[p.id] = { min: Number(s.min), max: Number(s.max), step: Number(s.step) }
  }
  return grid
}

export function combinationCount(params: StrategyParamDef[], sweeps: Record<string, Sweep>): number {
  const enabled = params.filter((p) => sweeps[p.id]?.enabled && sweepable(p))
  if (!enabled.length) return 0
  return enabled.reduce((acc, p) => acc * candidateCount(p, sweeps[p.id]), 1)
}

export function firstGridError(params: StrategyParamDef[], sweeps: Record<string, Sweep>): string | null {
  for (const p of params) {
    if (!sweeps[p.id]?.enabled || !sweepable(p)) continue
    const err = sweepError(p, sweeps[p.id])
    if (err) return err
  }
  return null
}

/** 策略选择 + 各参数扫描配置的受控状态 */
export function useParamSweep(strategies: StrategyDetail[], onStrategyChange?: () => void) {
  const [strategyId, setStrategyId] = useState('')
  const [sweeps, setSweeps] = useState<Record<string, Sweep>>({})

  const selected = strategies.find((s) => s.id === strategyId) ?? null
  const params = selected?.params ?? []

  const selectStrategy = (id: string) => {
    setStrategyId(id)
    onStrategyChange?.()
    const s = strategies.find((x) => x.id === id)
    const init: Record<string, Sweep> = {}
    for (const p of s?.params ?? []) init[p.id] = defaultSweep(p)
    setSweeps(init)
  }

  const updateSweep = (pid: string, patch: Partial<Sweep>) =>
    setSweeps((prev) => ({ ...prev, [pid]: { ...prev[pid], ...patch } }))

  const combos = useMemo(() => combinationCount(params, sweeps), [params, sweeps])
  const gridError = useMemo(() => firstGridError(params, sweeps), [params, sweeps])

  return {
    strategyId,
    selected,
    selectStrategy,
    params,
    sweeps,
    updateSweep,
    combos,
    gridError,
    buildGrid: () => buildGrid(params, sweeps),
  }
}

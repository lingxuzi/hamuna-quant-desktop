import type { StrategyBacktestResult, StrategyDetail } from './api'
import { buildQuery, createSseTask } from './sseTask'

/**
 * 三条策略计算流的实例化：单策略回测 / 稳健优化 / 滚动样本外检验。
 *
 * 都走 SSE 而不是同步 POST，原因一致：全市场 10 年回测要几十秒到几分钟，
 * 同步请求在网关超时前拿不到结果，用户也看不到进度。优化与前推更久（网格 × 折数）。
 */

// ── 类型（抄自 backend 的返回结构，字段名与 v2 一致） ──

export interface BacktestProgress {
  day: number
  total: number
  date: string
  equity: number
}

export interface RobustProgress {
  /** robust_optimizer_prepare | robust_optimizer_progress | robust_optimizer_stage2 */
  type: string
  done: number
  total: number
  best_score?: number | null
}

export interface RobustSegmentStat {
  start: string
  end: string
  objective_raw: number | null
  n_trades: number | null
  total_return?: number | null
}

export interface RobustResultRow {
  params: Record<string, unknown>
  rank: number
  score: number | null
  median: number | null
  worst: number | null
  spread: number | null
  segments: RobustSegmentStat[]
  trades_total: number | null
  disqualified?: boolean
  disqualify_reason?: string | null
  error?: string | null
  is_full?: { objective_raw?: number | null; n_trades?: number | null }
  degradation?: number
  degradation_pct?: number | null
}

export interface RobustResult {
  objective: string
  k_segments: number
  n_combinations: number
  n_completed: number
  best_params: Record<string, unknown> | null
  best_score: number | null
  convergence: {
    label: 'unanimous' | 'majority' | 'scattered' | 'no_data'
    champions: { segment: number; params: Record<string, unknown>; objective_raw: number }[]
  }
  plateau: {
    label: 'plateau' | 'slope' | 'peak' | 'isolated'
    tolerance: number | null
    neighbors: { params: Record<string, unknown>; decay?: number | null; error?: string | null }[]
  } | null
  stage2: { top_n: number; evaluated: number }
  cancelled: boolean
  elapsed_ms: number
  results: RobustResultRow[]
}

export interface WFProgress {
  type: string
  done: number
  total: number
  fold: number
}

export interface WFFold {
  index: number
  train_start: string
  train_end: string
  test_start: string
  test_end: string
  best_params: Record<string, unknown> | null
  is_score: number | null
  oos_objective: number | null
  oos_degraded: boolean | null
}

export interface WalkForwardResult {
  objective: string
  n_folds: number
  n_skipped: number
  n_planned_folds: number
  folds: WFFold[]
  skipped: { index: number; test_start: string; test_end: string; reason: string }[]
  summary: {
    n_folds: number
    compounded_oos_return: number
    avg_is_objective: number | null
    avg_oos_objective: number | null
    degradation: number | null
    consistency: number
    oos_equity_curve: { fold: number; date: string; value: number }[]
  }
  elapsed_ms: number
}

// ── 三个 store ──

const backtest = createSseTask<BacktestProgress, StrategyBacktestResult>({
  reconnectKey: 'lite_backtest_qs',
  jobKeyKey: 'lite_backtest_job_key',
  label: '回测',
  cancelPath: '/api/backtest/strategy/cancel',
  // 单策略流的 cancel 按 query string 重算 job_key，不回吐 job 事件
  cancelBody: (qs) => ({ qs }),
  needsJobKey: false,
})

const robust = createSseTask<RobustProgress, RobustResult>({
  reconnectKey: 'lite_robust_qs',
  jobKeyKey: 'lite_robust_job_key',
  label: '稳健优化',
  cancelPath: '/api/backtest/optimize-robust/cancel',
  cancelBody: (_qs, key) => ({ job_key: key }),
  needsJobKey: true,
})

const walkforward = createSseTask<WFProgress, WalkForwardResult>({
  reconnectKey: 'lite_wf_qs',
  jobKeyKey: 'lite_wf_job_key',
  label: '滚动检验',
  cancelPath: '/api/backtest/walkforward/cancel',
  cancelBody: (_qs, key) => ({ job_key: key }),
  needsJobKey: true,
})

// ── 启动参数 ──

export interface BacktestStartParams {
  strategy_id: string
  symbols?: string[] | null
  start?: string | null
  end?: string | null
  matching?: 'close_t' | 'open_t+1'
  entry_fill?: 'close_t' | 'open_t+1'
  exit_fill?: 'close_t' | 'open_t+1' | 'signal_next_minute'
  fees_pct?: number
  commission_pct?: number
  stamp_tax_pct?: number
  slippage_bps?: number
  max_positions?: number
  max_exposure_pct?: number
  initial_capital?: number
  position_sizing?: 'equal' | 'score_weight' | 'policy'
  position_policy?: string | null
  position_policy_params?: Record<string, number | boolean | string> | null
  params?: Record<string, unknown> | null
  overrides?: Record<string, unknown> | null
  mode?: 'position' | 'full'
  holding_days?: number
  asset_type?: 'stock' | 'etf'
  minute_fill?: boolean
  regime_filter?: { states?: string[]; min_score?: number } | null
  /** 忽略后端 5 分钟结果缓存，必然重算 */
  force?: boolean
}

export function startBacktest(p: BacktestStartParams): void {
  const qs = buildQuery({
    strategy_id: p.strategy_id,
    symbols: p.symbols?.join(','),
    start: p.start ?? undefined,
    end: p.end ?? undefined,
    matching: p.matching,
    entry_fill: p.entry_fill,
    exit_fill: p.exit_fill,
    fees_pct: p.fees_pct,
    commission_pct: p.commission_pct,
    stamp_tax_pct: p.stamp_tax_pct,
    slippage_bps: p.slippage_bps,
    max_positions: p.max_positions,
    max_exposure_pct: p.max_exposure_pct,
    initial_capital: p.initial_capital,
    position_sizing: p.position_sizing,
    position_policy: p.position_policy ?? undefined,
    position_policy_params: p.position_policy_params
      ? JSON.stringify(p.position_policy_params)
      : undefined,
    params: p.params ? JSON.stringify(p.params) : undefined,
    overrides: p.overrides ? JSON.stringify(p.overrides) : undefined,
    mode: p.mode,
    holding_days: p.holding_days,
    asset_type: p.asset_type,
    minute_fill: p.minute_fill,
    regime_filter: p.regime_filter ? JSON.stringify(p.regime_filter) : undefined,
    force: p.force ? 1 : undefined,
  })
  // 参数变了（不同 job_key）就先把旧任务取消，否则它占着重计算槽跑到自然结束
  const prev = localStorage.getItem('lite_backtest_qs')
  if (prev && prev !== qs) {
    void fetch('/api/backtest/strategy/cancel', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ qs: prev }),
    }).catch(() => {})
  }
  backtest.start(`/api/backtest/strategy/stream?${qs}`, qs)
}

export interface SweepStartParams {
  strategy_id: string
  param_grid: Record<string, unknown>
  objective: string
  params?: Record<string, unknown> | null
  overrides?: Record<string, unknown> | null
  start?: string | null
  end?: string | null
  mode?: 'position' | 'full'
}

export function startRobust(p: SweepStartParams & { k_segments: number; min_trades_total: number }): void {
  const qs = buildQuery({
    strategy_id: p.strategy_id,
    param_grid: JSON.stringify(p.param_grid),
    objective: p.objective,
    k_segments: p.k_segments,
    min_trades_total: p.min_trades_total,
    params: p.params ? JSON.stringify(p.params) : undefined,
    overrides: p.overrides ? JSON.stringify(p.overrides) : undefined,
    start: p.start ?? undefined,
    end: p.end ?? undefined,
    mode: p.mode,
  })
  robust.start(`/api/backtest/optimize-robust/stream?${qs}`, qs)
}

export function startWalkForward(
  p: SweepStartParams & { train_days: number; test_days: number; step_days: number },
): void {
  const qs = buildQuery({
    strategy_id: p.strategy_id,
    param_grid: JSON.stringify(p.param_grid),
    objective: p.objective,
    train_days: p.train_days,
    test_days: p.test_days,
    step_days: p.step_days,
    params: p.params ? JSON.stringify(p.params) : undefined,
    overrides: p.overrides ? JSON.stringify(p.overrides) : undefined,
    start: p.start ?? undefined,
    end: p.end ?? undefined,
    mode: p.mode,
  })
  walkforward.start(`/api/backtest/walkforward/stream?${qs}`, qs)
}

export const backtestTask = backtest
export const robustTask = robust
export const walkforwardTask = walkforward

// ── 优化/前推共用：把当前策略配置带进请求 ──

const toSignalId = (sig: string) =>
  sig.startsWith('signal_') || sig.startsWith('csg_') ? sig : `signal_${sig}`

/**
 * 不扫描的参数固定为策略当前值，并把 basic_filter / 信号 / 风控一并带上 ——
 * 后端 runner 只读请求里的 overrides，不回退落盘配置；不带的话优化的是被剥光
 * 配置的裸策略，结果对不上用户实际回测的那份。
 */
export function buildOverrides(s: StrategyDetail): Record<string, unknown> {
  const next: Record<string, unknown> = {
    basic_filter: { ...s.basic_filter },
    entry_signals: s.entry_signals.map(toSignalId),
    exit_signals: s.exit_signals.map(toSignalId),
    scoring: { ...s.scoring },
    scoring_directions: { ...(s.scoring_directions ?? {}) },
    scoring_replace: true,
    overlay_filter: s.overlay_filter ?? [],
    stop_loss: s.stop_loss,
    take_profit: s.take_profit,
    trailing_stop: s.trailing_stop,
    trailing_take_profit_activate: s.trailing_take_profit_activate,
    trailing_take_profit_drawdown: s.trailing_take_profit_drawdown,
    score_min: null,
    score_max: null,
    max_hold_days: s.max_hold_days,
  }
  // 与 frontend_v2 normalizeStrategyOverrides 同口径: matrix_native 的买卖
  // 公式由代码拥有，不能残留旧的 entry/exit 信号列 override
  if (s.execution_backend === 'matrix_native') {
    delete next.entry_signals
    delete next.exit_signals
  }
  return next
}

/** 合并已保存的回测 overrides 与策略当前配置, 口径对齐 frontend_v2 */
export function normalizeOverrides(
  s: StrategyDetail,
  values?: Record<string, unknown> | null,
): Record<string, unknown> {
  const next: Record<string, unknown> = { ...(values ?? {}) }
  const savedScoring =
    next.scoring && typeof next.scoring === 'object'
      ? (next.scoring as Record<string, unknown>)
      : {}
  next.scoring =
    next.scoring_replace === true ? { ...savedScoring } : { ...s.scoring, ...savedScoring }
  next.scoring_directions = {
    ...(s.scoring_directions ?? {}),
    ...((next.scoring_directions as Record<string, unknown>) ?? {}),
  }
  next.scoring_replace = true
  if (s.execution_backend === 'matrix_native') {
    delete next.entry_signals
    delete next.exit_signals
  }
  if (next.overlay_filter === undefined) next.overlay_filter = s.overlay_filter ?? []
  return next
}

/** 策略默认参数 (params_defaults 缺失的项按 params 定义补 default) */
export function defaultStrategyParams(s: StrategyDetail): Record<string, unknown> {
  const values: Record<string, unknown> = { ...(s.params_defaults ?? {}) }
  for (const p of s.params) {
    if (!(p.id in values)) values[p.id] = p.default
  }
  return values
}

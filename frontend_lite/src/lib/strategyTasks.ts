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
  start?: string | null
  end?: string | null
  params?: Record<string, unknown> | null
  overrides?: Record<string, unknown> | null
  max_positions?: number
  initial_capital?: number
  asset_type?: 'stock' | 'etf'
  /** 忽略后端 5 分钟结果缓存，必然重算 */
  force?: boolean
}

export function startBacktest(p: BacktestStartParams): void {
  const qs = buildQuery({
    strategy_id: p.strategy_id,
    start: p.start ?? undefined,
    end: p.end ?? undefined,
    max_positions: p.max_positions,
    initial_capital: p.initial_capital,
    asset_type: p.asset_type,
    params: p.params ? JSON.stringify(p.params) : undefined,
    overrides: p.overrides ? JSON.stringify(p.overrides) : undefined,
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
  return {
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
    max_hold_days: s.max_hold_days,
  }
}

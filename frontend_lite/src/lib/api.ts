// H-Quant Lite API 客户端 —— 只含四块能力用到的端点。
//
// 契约抄自 frontend_v2/src/lib/api.ts（类型是纯声明，不复制实现）。
// 后端加字段时这里不需要动；后端删改已用字段时 v2 先报错，照着改这里。
//
// 与 v2 的差异：
// - 没有 toast 依赖（lite 用页面内错误条），错误一律抛 ApiError 由调用方展示
// - 不带上限 30s 之外的超时表；回测/导出单独放宽
// - lite 不调任何同步接口，只管读

import { isListable } from './strategyList'

export class ApiError extends Error {
  readonly status: number
  readonly retryAfterMs?: number

  constructor(message: string, status: number, retryAfterMs?: number) {
    super(message)
    this.name = 'ApiError'
    this.status = status
    this.retryAfterMs = retryAfterMs
  }
}

const DEFAULT_TIMEOUT_MS = 30_000
const COMPUTE_TIMEOUT_MS = 300_000

interface RequestOptions extends RequestInit {
  responseType?: 'json' | 'blob'
  timeoutMs?: number | null
}

async function request<T>(path: string, init?: RequestOptions): Promise<T> {
  const { responseType = 'json', timeoutMs = DEFAULT_TIMEOUT_MS, ...fetchInit } = init ?? {}
  const headers: Record<string, string> = {}
  if (!(fetchInit.body instanceof FormData)) headers['Content-Type'] = 'application/json'
  Object.assign(headers, fetchInit.headers as Record<string, string> | undefined)

  const ctl = timeoutMs == null || fetchInit.signal ? undefined : new AbortController()
  let timer: number | undefined
  if (ctl && timeoutMs != null) timer = window.setTimeout(() => ctl.abort(), timeoutMs)

  let res: Response
  try {
    res = await fetch(path, { ...fetchInit, headers, ...(ctl ? { signal: ctl.signal } : {}) })
  } catch (err) {
    if (ctl && err instanceof DOMException && err.name === 'AbortError') {
      throw new ApiError(`请求超时（${Math.round((timeoutMs ?? DEFAULT_TIMEOUT_MS) / 1000)}s）`, 0)
    }
    throw err
  } finally {
    if (timer !== undefined) window.clearTimeout(timer)
  }

  if (!res.ok) {
    let detail = ''
    try {
      const j = JSON.parse(await res.text())
      const raw = j.detail ?? j.message ?? ''
      if (Array.isArray(raw)) {
        detail = raw.map((e: any) => e?.msg || String(e)).join('; ')
      } else if (typeof raw === 'string') {
        detail = raw
      } else if (raw && typeof raw === 'object') {
        detail = JSON.stringify(raw)
      }
    } catch { /* 非 JSON 错误体 */ }
    const retryAfter = Number(res.headers.get('Retry-After'))
    throw new ApiError(
      detail || `${res.status} ${res.statusText}`,
      res.status,
      retryAfter > 0 && Number.isFinite(retryAfter) ? retryAfter * 1000 : undefined,
    )
  }
  return (responseType === 'blob' ? res.blob() : res.json()) as Promise<T>
}

/**
 * NDJSON 流（`application/x-ndjson`）：逐行解析，坏行跳过。
 * 生成接口用流而不是 SSE —— 事件只有 meta/delta/result/error 四种，
 * 不值得为它再背一套 EventSource 的心跳与重连。
 */
async function* readNdjson<T>(res: Response): AsyncGenerator<T> {
  if (!res.body) throw new ApiError('响应无 body', res.status)
  const reader = res.body.getReader()
  const decoder = new TextDecoder()
  let buf = ''
  for (;;) {
    const { done, value } = await reader.read()
    if (done) break
    buf += decoder.decode(value, { stream: true })
    const lines = buf.split('\n')
    buf = lines.pop() ?? ''
    for (const line of lines) {
      const s = line.trim()
      if (!s) continue
      try {
        yield JSON.parse(s) as T
      } catch {
        /* 坏行忽略：心跳与半行都会被这里吃掉 */
      }
    }
  }
  if (buf.trim()) {
    try {
      yield JSON.parse(buf.trim()) as T
    } catch {
      /* 同上 */
    }
  }
}

/**
 * POST 一个 NDJSON 端点。不设超时 —— 生成动辄几分钟，掐断比等更糟。
 * 非 2xx 抛 ApiError（与 request 同一口径），由页面决定怎么显示。
 */
async function* postNdjsonStream<T>(path: string, body: unknown): AsyncGenerator<T> {
  const res = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    let detail = ''
    try {
      const j = JSON.parse(await res.text())
      const raw = j.detail ?? j.message ?? ''
      detail = typeof raw === 'string' ? raw : JSON.stringify(raw)
    } catch {
      /* 非 JSON 错误体 */
    }
    throw new ApiError(detail || `${res.status} ${res.statusText}`, res.status)
  }
  yield* readNdjson<T>(res)
}

/** base 可能已带 query（freeze?frozen=true 这类），不能一律拼 '?' */
function accUrl(base: string, account?: string): string {
  if (!account) return base
  return `${base}${base.includes('?') ? '&' : '?'}account=${encodeURIComponent(account)}`
}

// ===== 类型（摘自 v2） =====

export type ScoringDirection = 'high' | 'low'

export interface StrategyParamDef {
  id: string
  label: string
  type: 'float' | 'int' | 'select' | 'bool' | 'string'
  default: number | string | boolean
  min?: number
  max?: number
  step?: number
  options?: string[]
  group?: string
}

export interface CustomSignalCondition {
  left: string
  op: string
  right: string | number
  leftDays?: number
  rightDays?: number
}

export interface CustomSignal {
  id: string
  name: string
  kind: 'entry' | 'exit' | 'both'
  conditions: CustomSignalCondition[]
  enabled?: boolean
  timeframe?: 'daily' | 'intraday'
  min_bars?: number
  column?: string | null
}

export interface PositionPolicyInfo {
  id: string
  label: string
  description: string
  params: StrategyParamDef[]
  source_file: string
}

export interface CapabilitiesResponse {
  label: string
  capabilities: Record<string, unknown>
}

export interface StrategyDetail {
  id: string
  name: string
  description: string
  tags: string[]
  source: 'custom' | 'ai' | 'composite'
  research_only?: boolean
  execution_backend:
    | 'polars_expr'
    | 'matrix_native'
    | 'python_history_legacy'
    | 'composite'
    | 'minute_filter'
  asset_types: string[]
  timeframes: string[]
  version: string
  basic_filter: Record<string, unknown>
  params: StrategyParamDef[]
  params_defaults: Record<string, unknown>
  scoring: Record<string, number>
  scoring_directions: Record<string, ScoringDirection>
  entry_signals: string[]
  exit_signals: string[]
  overlay_filter?: CustomSignalCondition[]
  minute_exit_trigger_supported_signals: string[]
  stop_loss: number | null
  take_profit: number | null
  trailing_stop: number | null
  trailing_take_profit_activate: number | null
  trailing_take_profit_drawdown: number | null
  max_hold_days: number | null
  display_limit?: number
  order_by: string
  descending: boolean
  limit: number
  composite_children?: { id: string; name: string; source: string; weight: number }[] | null
}

export interface StrategyLoadError {
  strategy_id: string
  message: string
}

/**
 * 选股结果行。字段全部来自后端 enriched 表的当日行，这里只声明界面用到的。
 * 注意 change_pct / momentum_* 是小数（0.03 = 3%），显示时要乘 100。
 */
export interface ScreenerRow {
  symbol: string
  name?: string | null
  date?: string
  close?: number | null
  change_pct?: number | null
  amount?: number | null
  volume?: number | null
  turnover_rate?: number | null
  score?: number | null
  total_shares?: number | null
  float_shares?: number | null
  momentum_5d?: number | null
  vol_ratio_5d?: number | null
  rsi_14?: number | null
  consecutive_limit_ups?: number | null
  limit_up_price?: number | null
  limit_down_price?: number | null
  [key: string]: unknown
}

export interface ScreenerResult {
  as_of: string
  strategy: string | null
  strategy_id?: string
  rows: ScreenerRow[]
  total: number
  elapsed_ms: number
  warnings?: string[]
}

/** 策略卡片的轻量摘要：进入页面先拿这个点亮命中数，明细按需再取。 */
export interface ScreenerSummaryEntry {
  total: number
  as_of: string
  computed_at?: number | null
  available_at?: number | null
}

export interface ScreenerCachedSummary {
  as_of: string | null
  results: Record<string, ScreenerSummaryEntry>
  today_ever_counts: Record<string, number>
  updated_at: number | null
  minute_pending?: string[]
  task?: {
    id: string
    pending: string[]
    errors: Record<string, string>
    error: string | null
    complete: boolean
  } | null
}

/** run_all 的渐进式返回：快策略先出数，慢策略进 pending 后台继续。 */
export interface ScreenerRunAllSummary {
  as_of: string | null
  results: Record<string, { total: number; as_of: string }>
  pending?: string[]
  complete?: boolean
  error?: string | null
  errors?: Record<string, string>
  started_at?: number | null
  task_id?: string
  skipped_unknown?: string[]
}

export interface ScreenerCachedResult {
  result: ScreenerResult | null
  today_ever_rows: Record<string, ScreenerRow> | null
  strategy_ids_by_symbol: Record<string, string[]>
  updated_at: number | null
}

export interface ScreenerCachedAll {
  as_of: string | null
  results: Record<string, { total: number; as_of: string; rows: ScreenerRow[] }>
  today_ever_matched?: Record<string, string[]> | null
  today_ever_rows?: Record<string, Record<string, ScreenerRow>> | null
  updated_at: number | null
}

/** AI 生成结果。valid=false 时 error 说明哪一步没过（静态校验或实跑冒烟）。 */
export interface AiStrategyDecomposition {
  entry_signals: string[]
  exit_signals: string[]
  refined_prompt: string
  conflicts: string[]
}

export interface AiBuildResult {
  code: string
  meta: {
    id?: string
    name?: string
    description?: string
    execution_backend?: string
    [key: string]: unknown
  }
  valid: boolean
  error: string | null
  /** 实跑冒烟：verify_and_repair 跑一遍真实行情，跑不通会带报错回炉 */
  smoke?: {
    ok: boolean
    hits?: number
    as_of?: string
    skipped?: string | null
    issues?: { code?: string; message?: string }[]
    message?: string
    [key: string]: unknown
  }
  verify_rounds?: number
}

/** 执行后端。auto = 不锁定，由模型按规则自选；auto_qmt 只在 QMT 可导出的两档里选。 */
export type ExecutionBackend =
  | 'auto'
  | 'auto_qmt'
  | 'polars_expr'
  | 'python_history_legacy'
  | 'matrix_native'
  | 'minute_filter'

/** `/build/stream` 的 NDJSON 事件。`ping` 是心跳，忽略即可。 */
export type StrategyBuildStreamEvent =
  | { type: 'meta'; strategy_id?: string; step?: number }
  | { type: 'delta'; content: string }
  | ({ type: 'result' } & AiBuildResult)
  | { type: 'error'; message: string }
  | { type: 'ping' }

export interface StrategyBacktestTrade {
  symbol: string
  name?: string
  entry_date: string
  exit_date: string
  entry_price: number
  exit_price: number
  pnl_pct: number
  duration: number
  exit_reason: string
  shares?: number
  pnl_amount?: number
  mae?: number | null
  mfe?: number | null
}

export interface StrategyBacktestResult {
  run_id: string
  config: Record<string, unknown>
  stats: Record<string, number | null | undefined>
  equity_curve: { date: string; value: number; cash?: number; positions?: number; exposure?: number }[]
  drawdown_curve: { date: string; value: number }[]
  benchmark_curve?: { date: string; value: number; close?: number; name?: string; symbol?: string }[]
  trades: StrategyBacktestTrade[]
  orders?: {
    order_id: string
    side: 'BUY' | 'SELL'
    trade_date: string
    ts_code: string
    qty: number
    fill_price: number
    order_value: number
    commission: number
    stamp_tax: number
    slippage_cost: number
    total_cost: number
  }[]
  per_symbol_stats: {
    symbol: string
    n_trades: number
    total_return: number
    win_rate: number
    best: number
    worst: number
  }[]
  strategy_info: {
    id: string
    name: string
    description: string
    entry_signals: string[]
    exit_signals: string[]
    stop_loss: number | null
    take_profit: number | null
    trailing_stop: number | null
    score_min: number | null
    score_max: number | null
    max_hold_days: number | null
    source: string
    execution_backend?: string
  }
  elapsed_ms: number
  error: string | null
}

/** 回测核查报告（app/backtest/evidence.py 的 finish() 输出）。只声明界面读到的字段。 */
export interface BacktestEvidence {
  schema_version: number
  run_id: string
  created_at: string
  config_sha256: string
  strategy: { id: string; backend: string; sha256: string; changed_during_run: boolean }
  data: {
    sha256: string
    datasets: Record<string, { rows: number; start?: string; end?: string }>
  }
  lookahead: {
    status: 'passed' | 'failed' | 'partial' | 'error' | 'insufficient' | 'cancelled'
    checks: { kind: string; cutoff: string; status: string; error?: string }[]
    differences?: number
  }
  execution_timing?: { status: string; compared_values: number; differences: number }
  runtime: Record<string, string>
}

export interface BacktestRunPayload {
  strategy_id: string
  symbols?: string[] | null
  start?: string | null
  end?: string | null
  params?: Record<string, unknown> | null
  overrides?: Record<string, unknown> | null
  matching?: 'close_t' | 'open_t+1'
  entry_fill?: 'close_t' | 'open_t+1' | null
  exit_fill?: 'close_t' | 'open_t+1' | 'signal_next_minute' | null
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
  asset_type?: 'stock' | 'etf' | 'index'
  mode?: 'position' | 'full'
  holding_days?: number
  minute_fill?: boolean
  regime_filter?: { states?: string[]; min_score?: number } | null
  force?: boolean
}

export interface TableStats {
  rows: number
  earliest_date: string | null
  latest_date: string | null
  symbols_covered: number
  trading_days: number
  /** 上游已发布的最新日期（分钟K / ETF 日K 这类盘后定稿的数据集）；取不到时为 null */
  source_latest?: string | null
}

export interface DataStatus {
  daily: TableStats | null
  enriched: TableStats | null
  index_daily: TableStats | null
  etf_daily: TableStats | null
  minute: TableStats | null
  adj_factor: TableStats | null
  /** instruments 没有 date 列，用 as_of 做最新时间 */
  instruments: (Omit<TableStats, 'latest_date'> & { latest_as_of: string | null; named: number }) | null
  /** 财务只有行数（按表拆分），没有日期范围 —— 后端从三表+指标统计算起 */
  financials: { rows: number; tables: Record<string, { rows: number; symbols: number }> } | null
  /** 每个子目录一份 *_files / *_size_mb，total_size_mb 是全部之和 */
  storage: (Record<string, number> & { total_size_mb: number }) | null
  next_pipeline_run: string | null
  last_pipeline_run: string | null
  checked_at: string
  stats_pending?: boolean
  indicators_ready?: boolean
}

/** 盘后管道 / 自检 / 修补共用一个 job 表（pipeline_jobs.JobStore） */
export interface PipelineJob {
  id: string
  status: 'pending' | 'running' | 'succeeded' | 'failed'
  stage: string
  progress: number
  stage_pct: number
  started_at: string | null
  finished_at: string | null
  duration_s: number | null
  result: Record<string, unknown> | null
  error: string | null
}

export interface PipelineJobs {
  active_id: string | null
  jobs: PipelineJob[]
}

export interface IntegrityReport {
  id: string
  checked_at: string
  /** clean = 无问题，issues = 有确定问题，uncertain = 只有待确认项，empty = 所选区间没有数据 */
  status: 'clean' | 'issues' | 'uncertain' | 'empty'
  issues: {
    asset_type?: string
    asset_label?: string
    date?: string
    kind?: string
    kind_label?: string
    reason?: string
    repairable?: boolean
    symbol_count?: number
  }[]
  repairable_count: number
  uncertain_count?: number
}

export interface PaperAccountSummary {
  id: string
  name: string
  status: 'active' | 'frozen'
  initial_cash?: number
  cash?: number
  latest_nav?: number | null
  created_at?: string
}

export interface PaperHolding {
  symbol: string
  asset_type: string
  qty: number
  avg_cost: number
  last_price: number
  market_value: number
  pnl: number
  pnl_pct: number
  available_qty: number
}

export interface PaperOverview {
  initialized: boolean
  account_id?: string
  account_name?: string
  status?: 'active' | 'frozen'
  queue_limit_orders?: boolean
  cash?: number
  market_value?: number
  total?: number
  total_pnl?: number
  initial_cash?: number
  estimating?: boolean
  holdings?: PaperHolding[]
  fees?: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number }
}

export interface PaperOrder {
  id: string
  symbol: string
  asset_type: string
  side: 'buy' | 'sell'
  qty: number
  order_type: 'market' | 'next_open' | 'close'
  status: 'pending' | 'filled' | 'cancelled' | 'expired'
  ref_price?: number | null
  postponed: number
  source: string
  created_at: string
  filled_at?: string | null
  fill_price?: number | null
  fees?: number | null
  reason?: string | null
}

export interface PaperFill {
  seq: number
  ts: string
  date: string
  order_id: string | null
  symbol: string
  asset_type: string
  side: 'buy' | 'sell' | 'corp_action'
  qty?: number
  price?: number
  fee?: number
  kind?: 'fill' | 'corp_action'
}

export interface PaperRound {
  symbol: string
  open_date: string
  close_date: string
  qty: number
  pnl: number
  pnl_pct: number
  holding_days: number
}

export interface PaperStats {
  rounds: number
  win_rate: number
  profit_loss_ratio: number | null
  avg_holding_days: number
  realized_pnl: number
  max_drawdown: number | null
}

/** GET /api/paper/compare 的对比行。类型定义在 lib/paperCompare.ts，这里复用。 */
export type { CompareRow as PaperCompareRow } from './paperCompare'

/** 自动跟单规则 (GET /api/paper/auto_rules) */
export interface PaperAutoRule {
  id: string
  name: string
  match_kind: 'strategy' | 'rule'
  match_id: string
  /** auto = 跟随策略信号方向（仅 match_kind=strategy） */
  side: 'buy' | 'sell' | 'auto'
  size_mode: 'fixed_amount' | 'pct_equity'
  size_value: number
  order_type: 'market' | 'next_open' | 'close'
  cooldown_days: number
  /** 最大同时持仓数，0 = 不限 */
  max_positions?: number
  enabled: boolean
  created_at: string
}

/** 批量建仓的单个来源 (POST /api/paper/arena/batch_create) */
export interface PaperArenaSource {
  name?: string
  match_kind: 'strategy' | 'rule'
  match_id: string
  side?: 'buy' | 'sell' | 'auto'
  size_mode?: 'fixed_amount' | 'pct_equity'
  size_value?: number
  order_type?: 'market' | 'next_open' | 'close'
  cooldown_days?: number
  max_positions?: number
}

/** 「绑定策略自动跟单」扩展的状态（backend/app/custom/paper_execution） */
export interface ExecutionBinding {
  account: string
  enabled: boolean
  status: 'waiting' | 'paused' | 'blocked' | 'running'
  message: string
  snapshot?: {
    name?: string
    strategy_id?: string
    [key: string]: unknown
  }
  last_bar?: string | null
  events?: { at: string; symbol?: string; side?: string; reason?: string; message?: string; order_id?: string | null }[]
  /** 冻结快照的指纹 (64 hex)。绑定时要回传，保证冻结的是预览过的那份 */
  revision?: string
  /** 跟单与回测的口径差异 (后端给出, 直接展示, 不在此处编造) */
  differences?: string[]
  risk_message?: string
}

export interface FactorColumn {
  id: string
  label: string
  group: string
  desc: string
}

export interface CustomSignalOptions {
  fields: { key: string; label: string }[]
  groups?: { key: string; label: string; fields: { key: string; label: string }[] }[]
  operators: string[]
  kinds: { key: string; label: string }[]
  intraday?: {
    fields: { key: string; label: string }[]
    operators: string[]
  }
}

export interface SettingsState {
  onboarding_completed: boolean
  ai_provider: string
  ai_base_url: string
  ai_api_key_masked: string
  has_ai_key: boolean
  ai_configured?: boolean
  ai_model: string
  // tracker 下发的默认端点: 真实地址/模型/密钥不回传, ai_model 恒为 "Free",
  // 地址与密钥为空串。此时三个输入框只读。
  ai_managed_by_center?: boolean
  ai_user_agent: string
}

// ===== API =====

export const api = {
  health: () => request<{ status: string; version: string; mode: string }>('/health'),

  // 认证
  authStatus: () =>
    request<{ mode: 'center' | 'local'; configured: boolean; authenticated: boolean }>(
      '/api/auth/status',
    ),
  authLogin: (password: string, username = '') =>
    request<{ ok: boolean }>('/api/auth/login', {
      method: 'POST',
      body: JSON.stringify({ username, password }),
    }),
  authLogout: () => request<{ ok: boolean }>('/api/auth/logout', { method: 'POST' }),

  // 数据状态（只读）
  dataStatus: () => request<DataStatus>('/api/data/status'),

  // 运行组件按需下载（桌面版首次启动缺组件时弹窗引导下载，装完自动建网）
  meshStatus: () =>
    request<{
      connected: boolean
      ok: boolean | null
      detail: string
      core_present: boolean
      core_running: boolean
      component_required: boolean
      component_installed: boolean
      downloading: boolean
      progress: number
      download_error: string
    }>('/api/mesh/status'),
  meshComponentInstall: () =>
    request<{ ok: boolean; detail: string }>('/api/mesh/component/install', { method: 'POST' }),

  // 数据完整性：报告只读，扫描/修补复用盘后管道的 job 表（用 pipelineJob 轮询）
  dataIntegrity: () =>
    request<{
      report: IntegrityReport | null
      blocking_assets: string[]
      data_revisions: Record<string, number>
    }>('/api/data/integrity'),
  dataIntegrityScan: (body?: { lookback_days?: number }) =>
    request<{ job_id: string }>('/api/data/integrity/scan', {
      method: 'POST',
      body: JSON.stringify(body ?? {}),
    }),
  dataIntegrityRepair: (reportId: string) =>
    request<{ job_id: string }>('/api/data/integrity/repair', {
      method: 'POST',
      body: JSON.stringify({ report_id: reportId }),
    }),

  // 盘后管道：触发 → job_id，进度靠 pipelineJob 轮询
  pipelineRun: () =>
    request<{ job_id: string; is_new?: boolean }>('/api/pipeline/run', {
      method: 'POST',
      timeoutMs: 60_000,
    }),
  pipelineJobs: () => request<PipelineJobs>('/api/pipeline/jobs'),
  /** 按单个数据集补齐；job 表与整条管道共用，进度靠 pipelineJobs 轮询。
   *  财务例外：后端走自有线程，返回 {started} 且无 job_id，进度看 financialsStatus。 */
  pipelineDatasetRun: (dataset: string) =>
    request<{ job_id?: string; started?: boolean; reused?: boolean }>(
      `/api/pipeline/dataset/${encodeURIComponent(dataset)}/run`,
      { method: 'POST', timeoutMs: 60_000 },
    ),
  /** 财务数据（仅补齐入口用；lite 因子库的「财务」组因子依赖它） */
  financialsStatus: () =>
    request<{ available: boolean; tables: Record<string, { rows: number; symbols: number }>; syncing?: boolean }>(
      '/api/financials/status',
    ),
  pipelineJob: (jobId: string) =>
    request<PipelineJob>(`/api/pipeline/jobs/${encodeURIComponent(jobId)}`),
  pipelineCancel: (jobId: string) =>
    request<{ cancelled: string }>(`/api/pipeline/jobs/${encodeURIComponent(jobId)}/cancel`, {
      method: 'POST',
    }),

  // 策略列表 / 详情
  // include_research：后端把 AI 新建的策略强制存为草稿（research_only），
  // 默认列表会把它滤掉 —— 用户保存后回列表找不到自己的策略。
  // 但同一条参数也会把系统研究模板（app/strategy/research/，同样是
  // research_only 且 source='custom'）带出来，它们既不可删除也不该出现在
  // 用户策略池里。按 v2 口径区分：公开策略 + 用户自己的 AI 草稿。
  strategies: async (assetType: 'stock' | 'etf' = 'stock', timeframe: '1d' | '1m' = '1d') => {
    const data = await request<{
      strategies: StrategyDetail[]
      load_errors?: StrategyLoadError[]
    }>(`/api/strategies?asset_type=${assetType}&timeframe=${timeframe}&include_research=true`)
    return {
      strategies: data.strategies.filter(isListable),
      load_errors: data.load_errors ?? [],
    }
  },
  strategyGet: (id: string) => request<StrategyDetail>(`/api/strategies/${id}`),
  strategySaveConfig: (strategyId: string, overrides: Record<string, unknown>) =>
    request<{ ok: boolean }>('/api/strategies/config', {
      method: 'POST',
      body: JSON.stringify({ strategy_id: strategyId, overrides }),
    }),
  /** 清除该策略的全部 override，回到策略源文件默认值 */
  /** 只覆盖传入字段 (后端合并旧 override); 基础参数「一键应用」用 */
  strategyPatchConfig: (strategyId: string, overrides: Record<string, unknown>) =>
    request<{ ok: boolean }>('/api/strategies/config', {
      method: 'PATCH',
      body: JSON.stringify({ strategy_id: strategyId, overrides }),
    }),
  strategyResetConfig: (strategyId: string) =>
    request<{ ok: boolean }>(`/api/strategies/config/${strategyId}`, { method: 'DELETE' }),
  strategyDelete: (strategyId: string) =>
    request<{ ok: boolean }>(`/api/strategies/${strategyId}`, { method: 'DELETE' }),
  strategyReload: () =>
    request<{ ok: boolean; count: number }>('/api/strategies/reload', { method: 'POST' }),

  // 策略编辑器 / AI 生成
  strategyAiStatus: () =>
    request<{ configured: boolean; has_key: boolean; has_model: boolean; provider: string }>(
      '/api/strategies/ai/status',
    ),
  strategySource: (id: string) =>
    request<{ code: string; path?: string; source?: string }>(
      `/api/strategies/${encodeURIComponent(id)}/source`,
    ),
  /** 生成前的需求拆解：入场/离场信号、矛盾点与改写后的提示词 */
  strategyAiDecompose: (body: {
    name?: string
    description?: string
    direction?: string
    rules?: string
    execution_backend?: ExecutionBackend
    basic_filter?: object | null
  }) =>
    request<AiStrategyDecomposition>('/api/strategies/ai/decompose', {
      method: 'POST',
      timeoutMs: COMPUTE_TIMEOUT_MS,
      body: JSON.stringify(body),
    }),
  /** 修复拆解结果中的矛盾点，返回重新检测后的拆解结果 */
  strategyAiRepair: (body: {
    name?: string
    description?: string
    direction?: string
    rules?: string
    execution_backend?: ExecutionBackend
    basic_filter?: object | null
    refined_prompt: string
    conflicts: string[]
    entry_signals?: string[]
    exit_signals?: string[]
  }) =>
    request<AiStrategyDecomposition>('/api/strategies/ai/repair', {
      method: 'POST',
      timeoutMs: COMPUTE_TIMEOUT_MS,
      body: JSON.stringify(body),
    }),
  /** 两步构建 step1：自然语言 → 策略代码。返回同时带静态校验与实跑冒烟结果。 */
  strategyBuild: (body: {
    name: string
    description?: string
    direction?: 'long' | 'short'
    rules?: string
    strategy_id?: string
    execution_backend?: ExecutionBackend
    basic_filter?: Record<string, unknown>
  }) =>
    request<AiBuildResult>('/api/strategies/build', {
      method: 'POST',
      timeoutMs: COMPUTE_TIMEOUT_MS,
      body: JSON.stringify({ step: 1, ...body }),
    }),
  /**
   * 同上，但逐字吐 token（NDJSON）。step2 传 current_code + instruction 做增量修改；
   * 后端在 step2 会跟随现有代码的后端，不让 AI 悄悄换掉。
   */
  strategyBuildStream: (step: 1 | 2, body: Record<string, unknown>) =>
    postNdjsonStream<StrategyBuildStreamEvent>('/api/strategies/build/stream', { step, ...body }),
  /** 改现成代码：整段替换或按指令改。保存前的静态校验。 */
  strategyValidateCode: (body: { code: string; strategy_id?: string; name?: string; description?: string }) =>
    request<{ valid: boolean; error: string | null; code: string; meta: Record<string, unknown> }>(
      '/api/strategies/code/validate',
      { method: 'POST', body: JSON.stringify(body) },
    ),
  strategySaveCode: (body: {
    code: string
    strategy_id: string
    target_source: 'ai' | 'custom'
    mode: 'create' | 'update'
    name?: string
    description?: string
  }) =>
    request<{ ok?: boolean; strategy_id?: string; research_only?: boolean; [key: string]: unknown }>(
      '/api/strategies/code/save',
      { method: 'POST', timeoutMs: COMPUTE_TIMEOUT_MS, body: JSON.stringify(body) },
    ),
  /** 草稿转公开。lite 保存后直接调，否则策略既不进列表也不能回测。 */
  strategyPublish: (id: string) =>
    request<{ ok: boolean; strategy_id: string }>(
      `/api/strategies/${encodeURIComponent(id)}/publish`,
      { method: 'POST', timeoutMs: COMPUTE_TIMEOUT_MS },
    ),

  // QMT 导出：返回 GBK 编码的 .py 文本，下载为 blob
  strategyQmtExport: (
    strategyId: string,
    params: {
      amount: number
      maxPositions: number
      entryFill: 'open_t+1' | 'close_t'
      universe: string
      accountId: string
      liveTrade: boolean
    },
  ) => {
    const qs = new URLSearchParams({
      amount: String(params.amount),
      max_positions: String(params.maxPositions),
      entry_fill: params.entryFill,
      universe: params.universe,
      account_id: params.accountId,
      live_trade: String(params.liveTrade),
    })
    return request<Blob>(`/api/strategies/${encodeURIComponent(strategyId)}/qmt?${qs}`, {
      responseType: 'blob',
      timeoutMs: COMPUTE_TIMEOUT_MS,
    })
  },

  // 回测
  //
  // 同步 /run 只给「跑一下看看」用；工作台走 SSE（lib/strategyTasks.ts），
  // 全市场 10 年回测几十秒起，同步请求会撞网关超时且没有进度。
  strategyBacktestRun: (payload: BacktestRunPayload) =>
    request<StrategyBacktestResult>('/api/backtest/strategy/run', {
      method: 'POST',
      timeoutMs: COMPUTE_TIMEOUT_MS,
      body: JSON.stringify(payload),
    }),
  /** 回测核查报告（未来数据检查 + 版本指纹）。旧结果可能没有，404 属正常 */
  strategyEvidence: (runId: string) =>
    request<BacktestEvidence>(`/api/backtest/strategy/runs/${encodeURIComponent(runId)}/evidence`),
  /** 该策略最近一次回测结果（后端按策略存的）。没存过则 404 */
  strategyLastResult: (strategyId: string) =>
    request<{
      strategy_id: string
      saved_at: string
      config: Record<string, unknown>
      result: StrategyBacktestResult
    }>(`/api/backtest/strategy/last?strategy_id=${encodeURIComponent(strategyId)}`),

  // 优化 / 前推的折预览（不回测，只算窗口切分）
  robustPreview: (start: string, end: string, kSegments: number) =>
    request<{ k_segments: number; windows: { start: string; end: string; days: number }[]; warnings: string[] }>(
      `/api/backtest/optimize-robust/preview?start=${start}&end=${end}&k_segments=${kSegments}`,
    ),
  walkforwardPreview: (start: string, end: string, train: number, test: number, step: number) =>
    request<{
      n_folds: number
      folds: { index: number; train_start: string; train_end: string; test_start: string; test_end: string }[]
      warnings: string[]
    }>(
      `/api/backtest/walkforward/preview?start=${start}&end=${end}&train_days=${train}&test_days=${test}&step_days=${step}`,
    ),

  // 选股
  //
  // 四个端点各管一段，调用顺序是：run_all(摘要) → cached-summary 轮询点亮命中数
  // → cached-result(单策略明细) / cached(全部策略明细)。直接调 run_preset 会
  // 同步阻塞算完整池，run_all 则是渐进式：先返回 pending，算完的逐步写入缓存。
  screenerRunAll: (
    body: {
      as_of?: string | null
      strategy_ids?: string[]
      asset_type?: 'stock' | 'etf'
      timeframe?: '1d' | '1m'
      ensure?: boolean
    } = {},
  ) =>
    request<ScreenerRunAllSummary>('/api/screener/run_all', {
      method: 'POST',
      timeoutMs: COMPUTE_TIMEOUT_MS,
      body: JSON.stringify({ ...body, summary_only: true }),
    }),
  screenerCachedSummary: (taskId?: string) =>
    request<ScreenerCachedSummary>(
      '/api/screener/cached-summary' + (taskId ? `?task_id=${encodeURIComponent(taskId)}` : ''),
    ),
  screenerCachedResult: (strategyId: string) =>
    request<ScreenerCachedResult>(`/api/screener/cached-result/${encodeURIComponent(strategyId)}`),
  screenerCached: () => request<ScreenerCachedAll>('/api/screener/cached'),

  // 参考数据
  factorColumns: () => request<{ columns: FactorColumn[] }>('/api/backtest/factor/columns'),
  customSignalsOptions: () => request<CustomSignalOptions>('/api/custom-signals/options'),
  customSignalsList: () => request<{ signals: CustomSignal[] }>('/api/custom-signals'),
  customSignalSave: (body: CustomSignal) =>
    request<{ ok: boolean; signal: CustomSignal }>('/api/custom-signals', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  customSignalDelete: (id: string) =>
    request<{ ok: boolean }>(`/api/custom-signals/${encodeURIComponent(id)}`, {
      method: 'DELETE',
    }),
  instrumentSearch: (q: string, limit = 20, assetTypes = 'stock') =>
    request<{ results: { symbol: string; name: string; code: string; asset_type?: string }[] }>(
      `/api/kline/instruments/search?q=${encodeURIComponent(q)}&limit=${limit}&asset_types=${encodeURIComponent(assetTypes)}`,
    ),

  // 设置
  capabilities: () => request<CapabilitiesResponse>('/api/capabilities'),
  positionPolicyList: () =>
    request<{ policies: PositionPolicyInfo[]; errors: Record<string, string> }>(
      '/api/backtest/position-policies',
    ),
  settings: () => request<SettingsState>('/api/settings'),
  saveAiSettings: (ai: {
    provider?: string
    base_url?: string
    api_key?: string
    model?: string
    protocol?: string
  }) =>
    request<{ ok: boolean; ai_configured?: boolean; ai_model?: string }>('/api/settings/ai', {
      method: 'POST',
      body: JSON.stringify(ai),
    }),

  // 模拟盘
  paperAccounts: () => request<{ accounts: PaperAccountSummary[] }>('/api/paper/accounts'),
  /** 新建模拟账户。account_id 走 body（后端 AccountModel），不是 query。 */
  paperAccountCreate: (body: {
    initial_cash: number
    account_id: string
    name?: string
    commission_pct?: number
    stamp_tax_pct?: number
    slippage_bps?: number
    queue_limit_orders?: boolean
  }) =>
    request<{ account: PaperAccountSummary }>('/api/paper/account', {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  paperOverview: (account?: string) => request<PaperOverview>(accUrl('/api/paper/overview', account)),
  paperOrderCreate: (
    body: {
      symbol: string
      side: 'buy' | 'sell'
      qty?: number
      amount?: number
      order_type: 'market' | 'next_open' | 'close'
      ref_price?: number
    },
    account?: string,
  ) =>
    request<{ order: PaperOrder }>(accUrl('/api/paper/orders', account), {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  paperOrders: (status?: string, account?: string) => {
    const p = new URLSearchParams()
    if (status) p.set('status', status)
    if (account) p.set('account', account)
    const q = p.toString()
    return request<{ orders: PaperOrder[] }>(`/api/paper/orders${q ? `?${q}` : ''}`)
  },
  paperOrderCancel: (id: string, account?: string) =>
    request<{ order: PaperOrder }>(accUrl(`/api/paper/orders/${encodeURIComponent(id)}`, account), {
      method: 'DELETE',
    }),
  paperTrades: (account?: string) => request<{ fills: PaperFill[] }>(accUrl('/api/paper/trades', account)),
  paperNav: (account?: string) =>
    request<{ nav: Array<{ date: string; cash: number; mv: number; nav: number }> }>(
      accUrl('/api/paper/nav', account),
    ),
  paperStats: (account?: string) => request<PaperStats>(accUrl('/api/paper/stats', account)),
  paperRounds: (account?: string) => request<{ rounds: PaperRound[] }>(accUrl('/api/paper/rounds', account)),
  /** 多账户横向对比：概览 + 回合统计 + 定版净值 + 盘中估算 */
  paperCompare: () =>
    request<{ accounts: import('./paperCompare').CompareRow[] }>('/api/paper/compare'),
  /** 冻结/解冻。base 已带 query，accUrl 会接 & 而不是 ? */
  paperFreeze: (frozen: boolean, account?: string) =>
    request<{ account: PaperAccountSummary }>(
      accUrl(`/api/paper/freeze?frozen=${frozen}`, account),
      { method: 'POST' },
    ),
  /** 账户设置：费用三参数 + 涨跌停排队。只影响之后的新成交。 */
  paperSettings: (
    body: {
      queue_limit_orders?: boolean
      commission_pct?: number
      stamp_tax_pct?: number
      slippage_bps?: number
    },
    account?: string,
  ) =>
    request<{ account: PaperAccountSummary }>(accUrl('/api/paper/settings', account), {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  /** 删除账户。仍有持仓/待成交订单时后端拒绝，须 force=true 强删。 */
  paperDeleteAccount: (force: boolean, account?: string) =>
    request<{ ok: boolean; deleted: string; holdings?: number; pending_orders?: number }>(
      accUrl(`/api/paper/account?force=${force}`, account),
      { method: 'DELETE' },
    ),

  paperAutoRules: (account?: string) =>
    request<{ rules: PaperAutoRule[] }>(accUrl('/api/paper/auto_rules', account)),
  paperAutoRuleCreate: (body: Omit<PaperAutoRule, 'id' | 'created_at'>, account?: string) =>
    request<{ rule: PaperAutoRule }>(accUrl('/api/paper/auto_rules', account), {
      method: 'POST',
      body: JSON.stringify(body),
    }),
  paperAutoRuleSetEnabled: (id: string, enabled: boolean, account?: string) =>
    request<{ rule: PaperAutoRule }>(
      accUrl(`/api/paper/auto_rules/${encodeURIComponent(id)}/enabled?enabled=${enabled}`, account),
      { method: 'POST' },
    ),
  paperAutoRuleDelete: (id: string, account?: string) =>
    request<{ ok: boolean }>(
      accUrl(`/api/paper/auto_rules/${encodeURIComponent(id)}`, account),
      { method: 'DELETE' },
    ),

  /** 批量建仓：同本金同费率一次开 N 个账户，各绑一条自动跟单规则 */
  paperArenaCreate: (body: {
    initial_cash: number
    sources: PaperArenaSource[]
    name_prefix?: string
    commission_pct?: number
    stamp_tax_pct?: number
    slippage_bps?: number
    queue_limit_orders?: boolean
  }) =>
    request<{ created: Array<{ account: string; name: string; rule_id: string }> }>(
      '/api/paper/arena/batch_create',
      { method: 'POST', body: JSON.stringify(body) },
    ),

  /** 批量查标的名称 (股票 + ETF + 指数)，返回 {symbol: name} */
  instrumentNames: (symbols: string[]) =>
    request<{ names: Record<string, string> }>('/api/kline/instruments/names', {
      method: 'POST',
      body: JSON.stringify(symbols),
    }),

  // 策略跟单扩展（lite 唯一保留的扩展，属模拟盘四块功能之一）
  executionBindings: () => request<{ bindings: ExecutionBinding[] }>('/api/custom/paper-execution/bindings'),
  executionState: (account = 'default') =>
    request<{ binding: ExecutionBinding | null }>(
      `/api/custom/paper-execution/state?account=${encodeURIComponent(account)}`,
    ),
  executionPreview: (body: { strategy_id: string; config?: null }, account = 'default') =>
    request<{ snapshot: Record<string, unknown>; revision: string }>(
      `/api/custom/paper-execution/preview?account=${encodeURIComponent(account)}`,
      { method: 'POST', body: JSON.stringify(body) },
    ),
  executionSetEnabled: (enabled: boolean, account = 'default') =>
    request<{ binding: ExecutionBinding }>(
      `/api/custom/paper-execution/enabled?account=${encodeURIComponent(account)}`,
      { method: 'POST', body: JSON.stringify({ enabled }) },
    ),
  /** 绑定参数快照。revision 必须来自 preview —— 它保证冻结的是用户核对过的那份。 */
  executionBind: (
    body: { source: { strategy_id: string }; revision: string; disable_legacy?: boolean },
    account = 'default',
  ) =>
    request<{ binding: ExecutionBinding }>(
      `/api/custom/paper-execution/binding?account=${encodeURIComponent(account)}`,
      { method: 'PUT', body: JSON.stringify(body) },
    ),
}

/**
 * 等待后端就绪 —— dev 模式前端先起, 后端还在导入模块 / 建 DuckDB 视图 (十几秒)。
 * 这时首屏请求会直接失败 (连不上), 页面会显示一堆报错; 轮询到后端答话为止。
 * 只对「连不上」重试: 后端答了但状态不对 (401/403 等) 说明它已经起来了, 立即返回。
 */
export async function waitForBackend(timeoutMs = 90_000): Promise<boolean> {
  const deadline = Date.now() + timeoutMs
  for (;;) {
    try {
      await api.authStatus()
      return true
    } catch (err) {
      // ApiError = 后端答了 (状态不对) → 不等; 裸网络错误 = 还没起来 → 等
      if (err instanceof ApiError) return false
      if (Date.now() >= deadline) return false
      await new Promise((resolve) => setTimeout(resolve, 500))
    }
  }
}

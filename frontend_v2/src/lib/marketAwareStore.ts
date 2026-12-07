/** 市场感知生成的模块级 store — 弹窗只是它的一个视图。
 *
 * 为什么放模块级: 「挖掘 → AI 合并 → 落盘」是长任务 (分钟级), 弹窗关闭/最小化
 * 后必须继续跑完并保留日志, 否则关掉弹窗就等于丢掉整条链路 (个股分析同理)。
 *
 * 事件源:
 * - 挖掘进度来自挖掘任务 store (SSE/轮询), 这里订阅它的快照;
 * - AI 合并阶段来自后端 NDJSON 阶段流 (/strategies/market-aware/build)。
 */
import { useSyncExternalStore } from 'react'
import { api, type MarketAwareBuildResult, type MarketDimension, type MiningAvailability, type MiningBudgetProfile } from './api'
import { cnHms } from './cnDate'
import { getMiningTask, startAutoMining, subscribeMiningTask } from './miningTask'

export type MarketAwarePhase = 'idle' | 'mining' | 'building' | 'done' | 'error'

export interface MarketAwareLogEntry {
  at: string
  text: string
  level: 'info' | 'ok' | 'error'
}

export interface MarketAwareState {
  open: boolean
  minimized: boolean
  phase: MarketAwarePhase
  logs: MarketAwareLogEntry[]
  /** AI 原始输出 (JSON 文本片段), 供展开查看 */
  aiText: string
  result: MarketAwareBuildResult | null
  error: string | null
  assetType: 'stock' | 'etf'
  dimensions: MarketDimension[]
  /** 本轮开始时刻 (毫秒), 用于显示已用时 */
  startedAt: number | null
  /** 本轮挖掘档位 —— 由可用性预检决定, 不写死 */
  budgetProfile: MiningBudgetProfile
  /** 本轮挖掘的 run id —— 弹窗据此读漏斗/候选/逐折证据, 不认全局任务 */
  runId: string | null
}

export const MARKET_AWARE_WINDOW_DAYS = 120
/** 档位优先级: 越靠前越严。balanced 的 confidence=standard, 才够门槛发布;
 *  exploratory 的 confidence=low, 候选永远过不了发布门槛。 */
export const MINING_PROFILE_ORDER: MiningBudgetProfile[] = ['balanced', 'exploratory']

let state: MarketAwareState = {
  open: false,
  minimized: false,
  phase: 'idle',
  logs: [],
  aiText: '',
  result: null,
  error: null,
  assetType: 'stock',
  dimensions: ['market'],
  startedAt: null,
  budgetProfile: 'exploratory',
  runId: null,
}

const listeners = new Set<() => void>()

function emit() {
  listeners.forEach(listener => listener())
}

function set(patch: Partial<MarketAwareState>) {
  state = { ...state, ...patch }
  emit()
}

function log(text: string, level: MarketAwareLogEntry['level'] = 'info') {
  set({ logs: [...state.logs, { at: cnHms(new Date()), text, level }] })
}

/** 本轮跟踪的挖掘 run (只认本弹窗发起的那个)。 */
let pendingRunId: string | null = null
let buildStarted = false
let lastProgressLabel = ''
/** 本轮是否已真的发起挖掘 —— 用来屏蔽上一轮遗留的任务状态。 */
let ownRunStarted = false

async function runBuild(runId: string, assetType: 'stock' | 'etf', dimensions: MarketDimension[]) {
  set({ phase: 'building' })
  log('开始合并市场事实与 AI 决策')
  try {
    for await (const event of api.marketAwareBuildStream({
      run_id: runId,
      dimensions,
      asset_type: assetType,
      window_days: MARKET_AWARE_WINDOW_DAYS,
    })) {
      if (event.type === 'stage') {
        log(event.label)
      } else if (event.type === 'delta') {
        set({ aiText: state.aiText + event.content })
      } else if (event.type === 'error') {
        set({ phase: 'error', error: event.message })
        log(event.message, 'error')
        return
      } else if (event.type === 'done') {
        set({ phase: 'done', result: event.result })
        const label = event.result.decisions.name || event.result.strategy_id
        log(
          event.result.observation_only
            ? `策略已生成（观察级，未过门槛）：${label}`
            : `策略已生成：${label}`,
          'ok',
        )
      }
    }
  } catch (error) {
    const message = String((error as Error)?.message || error)
    set({ phase: 'error', error: message })
    log(message, 'error')
  }
}

// 挖掘任务的任何变化都从这里过一遍: 进度标签进日志, 终态触发 AI 合并。
subscribeMiningTask(() => {
  // 只认自己发起的这一轮: 打开弹窗前就已在跑的任务 (或上一轮的失败) 不算数
  if (state.phase !== 'mining' || !ownRunStarted) return
  const task = getMiningTask()
  const label = task.progress?.label
  if (label && label !== lastProgressLabel) {
    lastProgressLabel = label
    log(label)
  }
  if (task.runId && !pendingRunId) {
    pendingRunId = task.runId
    set({ runId: pendingRunId })
  }
  if (!pendingRunId) {
    // 还没创建 run: 筛选阶段直接失败 (无达标因子)
    if (!task.isPending && task.error) {
      set({ phase: 'error', error: task.error })
      log(task.error, 'error')
    }
    return
  }
  const status = task.run?.status
  if (status === 'succeeded' || status === 'succeeded_with_budget_exhausted') {
    if (!buildStarted) {
      buildStarted = true
      void runBuild(pendingRunId, state.assetType, state.dimensions)
    }
    return
  }
  if (status === 'failed' || status === 'cancelled' || status === 'interrupted' || status === 'skipped_prerequisite') {
    const message = task.run?.error || task.error || '挖掘未成功结束'
    set({ phase: 'error', error: message })
    log(message, 'error')
  }
})

export function useMarketAware(): MarketAwareState {
  return useSyncExternalStore(
    listener => {
      listeners.add(listener)
      return () => listeners.delete(listener)
    },
    () => state,
    () => state,
  )
}

/** 读取当前快照 (非 React 消费方/测试用)。 */
export function getMarketAwareState(): MarketAwareState {
  return state
}

export function openMarketAware() {
  set({ open: true, minimized: false })
}

export function closeMarketAware() {
  set({ open: false })
}

/** 缩小到后台: 弹窗收起, 任务继续跑, 由悬浮气泡显示进度。 */
export function minimizeMarketAware() {
  set({ minimized: true })
}

export function restoreMarketAware() {
  set({ open: true, minimized: false })
}

export function setMarketAwareAssetType(assetType: 'stock' | 'etf') {
  set({ assetType })
}

export function toggleMarketAwareDimension(id: MarketDimension) {
  const dimensions = state.dimensions.includes(id)
    ? state.dimensions.filter(item => item !== id)
    : [...state.dimensions, id]
  set({ dimensions })
}

/** 从可用性预检结果决定档位: 严档能跑就用严档, 跑不了再退。 */
export function pickMiningProfile(
  availability: Pick<MiningAvailability, 'eligible' | 'outer_folds' | 'required_outer_folds'> | undefined,
): MiningBudgetProfile {
  if (!availability?.eligible) return 'exploratory'
  for (const profile of MINING_PROFILE_ORDER) {
    // balanced/strict 要求至少 required_outer_folds 个外层折, 预检按同一公式算过
    if (profile === 'exploratory' || availability.outer_folds >= availability.required_outer_folds) {
      return profile
    }
  }
  return 'exploratory'
}


/** 发起一轮市场感知生成 (挖掘 → AI 合并 → 落盘)。 */
export function startMarketAwareGeneration(
  symbols?: string[] | null,
  availability?: Pick<MiningAvailability, 'eligible' | 'outer_folds' | 'required_outer_folds'>,
) {
  const assetType = state.assetType
  const dimensions = state.dimensions
  // 手动指定过档位就用它; 否则按预检结果选 (拿不到预检时退回最宽松档)
  const budgetProfile = availability ? pickMiningProfile(availability) : state.budgetProfile
  pendingRunId = null
  buildStarted = false
  lastProgressLabel = ''
  ownRunStarted = false
  set({
    phase: 'mining',
    logs: [],
    aiText: '',
    result: null,
    error: null,
    startedAt: Date.now(),
    budgetProfile,
    runId: null,
  })
  log(`开始挖掘因子组合（${budgetProfile} 档）`)
  ownRunStarted = true
  void startAutoMining({
    asset_type: assetType,
    budget_profile: budgetProfile,
    symbols: dimensions.includes('sector') ? symbols ?? null : null,
  })
}

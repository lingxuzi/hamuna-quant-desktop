import type { StrategyBacktestResult } from './api'

/**
 * 按策略记住最近一次回测结果。
 *
 * 回测结果原本只活在页面 state 里：换个策略就没了（WorkbenchPage 切策略时
 * `backtestTask.clear()`），刷新页面更没了。这里按 strategy_id 留一份，切回来
 * 直接拿回自己那份；后端也按策略存了一份（/api/backtest/strategy/last），
 * 刷新页面后从那里取。
 */
const byStrategy = new Map<string, StrategyBacktestResult>()

export function rememberStrategyResult(strategyId: string, result: StrategyBacktestResult): void {
  byStrategy.set(strategyId, result)
}

export function recallStrategyResult(strategyId: string): StrategyBacktestResult | null {
  return byStrategy.get(strategyId) ?? null
}

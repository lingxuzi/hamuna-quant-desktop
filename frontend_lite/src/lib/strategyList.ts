/**
 * 策略列表的可见性口径。
 *
 * 后端 `/api/strategies` 带 `include_research=true` 时同时返回两类 research_only：
 *   · 用户自己的 AI 草稿 — `source === 'ai'`，要显示（否则保存后回列表找不到）
 *   · 系统研究模板 — `app/strategy/research/` 下，`source === 'custom'`，
 *     不可删除、不该出现在策略池里
 * 两者只能靠 source 区分（`engine._load_file` 的 source 只看路径前缀）。
 * 与 v2 `StrategyPoolDialog` 的 publicStrategies / drafts 划分同口径。
 */
export interface ListableStrategy {
  source: string
  research_only?: boolean
}

export function isListable(s: ListableStrategy): boolean {
  return !s.research_only || s.source === 'ai'
}

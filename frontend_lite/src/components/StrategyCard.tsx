import type { StrategyDetail } from '../lib/api'

const SRC_TEXT: Record<string, string> = { custom: '自定义', ai: 'AI', composite: '叠加' }

/**
 * 选股页左侧的策略一条。
 *
 * 和工作台左栏的 `.strat-item` 是同一个东西，差别只在第二行读什么：
 * 工作台读标签，这里读「来源 · 命中数」。命中数没算出来时不能显示 0 ——
 * 0 是「算了但没命中」，未算是「还没跑」，两者必须能区分。
 *
 * 这里只有一个动作：点它就跑这一条。增减策略在右栏的池子里做，
 * 一颗卡片上再挂个齿轮，等于同一件事两个入口。
 */
export function StrategyCard({
  strategy,
  active,
  count,
  expiredCount,
  computing,
  disabled,
  inPool,
  onClick,
}: {
  strategy: StrategyDetail
  active: boolean
  count?: number
  expiredCount?: number
  computing?: boolean
  disabled?: boolean
  /** 不在池里：仍显示，但置灰 —— 用户得能看见自己排除了什么 */
  inPool: boolean
  onClick: () => void
}) {
  const src = SRC_TEXT[strategy.source] ?? '自定义'
  const isMinute = strategy.timeframes?.includes('1m') ?? false

  return (
    <button
      className={'strat-item' + (active ? ' on' : '') + (inPool ? '' : ' off')}
      onClick={onClick}
      disabled={disabled}
    >
      <span className="strat-name">
        {strategy.name}
        {strategy.research_only && <i className="tag draft">草稿</i>}
        {isMinute && <i className="tag">分钟</i>}
      </span>
      <span className="strat-meta num">
        <span className="dim">{src}</span>
        {/* 未算出：computing 显示脉冲省略号；否则留空，绝不写 0 */}
        {computing ? (
          <span className="dim pulse">···</span>
        ) : count != null ? (
          <span className="hit-n">{count}</span>
        ) : null}
        {expiredCount != null && expiredCount > 0 && (
          <span className="dim">失效 {expiredCount}</span>
        )}
      </span>
    </button>
  )
}

import { useEffect } from 'react'
import { useSearchParams } from 'react-router-dom'
import { TopBar } from '../components/TopBar'
import {
  TERMINAL_TABS,
  isTerminalTab,
  resolveTerminalTab,
  type TerminalTabKey,
} from '../lib/terminalTabs'
import { WorkbenchPage } from './WorkbenchPage'
import { StrategyStudioPage } from './StrategyStudioPage'
import { ScreenerPage } from './ScreenerPage'

/**
 * 统一工作台 —— 回测 / 策略库 / 编辑器 / 选股 合并到一页 (像完整版那样, 少切页面、
 * 少丢上下文)。四个面板各自是原来的整页组件, 这里只换顶栏与标签。
 *
 * 选哪个面板写进 URL (?tab=), 这样深链 (/?tab=editor&id=xxx) 还能用:
 * 旧路径 /editor、/screener、/strategies 会重定向到对应的 tab。
 */
const TABS = TERMINAL_TABS

type TabKey = TerminalTabKey

export function TerminalPage() {
  const [params, setParams] = useSearchParams()
  const raw = params.get('tab')
  const tab = resolveTerminalTab(raw)

  // URL 里的 tab 非法时把它纠正过来 (别让地址栏留一个没意义的参数)
  useEffect(() => {
    if (!isTerminalTab(raw)) {
      const next = new URLSearchParams(params)
      next.set('tab', 'backtest')
      setParams(next, { replace: true })
    }
  }, [raw, params, setParams])

  /** 换面板时可带跨面板参数 (如 select=<策略id>), 一起写进 URL 让目标面板读到 */
  const pick = (key: TabKey, extra?: Record<string, string>) => {
    const next = new URLSearchParams(params)
    next.set('tab', key)
    if (extra) for (const [k, v] of Object.entries(extra)) next.set(k, v)
    setParams(next, { replace: true })
  }

  return (
    <div className="terminal">
      <TopBar />
      <nav className="terminal-tabs" role="tablist">
        {TABS.map((t) => (
          <button
            key={t.key}
            role="tab"
            aria-selected={t.key === tab}
            className={'terminal-tab' + (t.key === tab ? ' on' : '')}
            onClick={() => pick(t.key)}
          >
            {t.label}
          </button>
        ))}
      </nav>
      <div className="terminal-body">
        {tab === 'backtest' && <WorkbenchPage embedded onSwitch={pick} />}
        {tab === 'strategies' && <StrategyStudioPage embedded onSwitch={pick} />}
        {tab === 'screener' && <ScreenerPage embedded onSwitch={pick} />}
      </div>
    </div>
  )
}

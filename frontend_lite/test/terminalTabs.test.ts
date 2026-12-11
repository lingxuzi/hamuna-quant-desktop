import assert from 'node:assert/strict'
import { isTerminalTab, resolveTerminalTab, TERMINAL_TABS } from '../src/lib/terminalTabs.ts'

/**
 * 统一工作台的标签解析。
 *
 * 回归点: 深链 ?tab=editor&id=xxx 必须落到「编辑器」面板; 拼错/过期的 tab 值
 * 一律回落到「回测」, 不能因为一个脏参数把整页渲空。
 */
assert.equal(resolveTerminalTab('editor'), 'strategies')  // 旧标签: 编辑器已并入「策略」
assert.equal(resolveTerminalTab('screener'), 'screener')
assert.equal(resolveTerminalTab('strategies'), 'strategies')
assert.equal(resolveTerminalTab('backtest'), 'backtest')

assert.equal(resolveTerminalTab(null), 'backtest')
assert.equal(resolveTerminalTab(undefined), 'backtest')
assert.equal(resolveTerminalTab(''), 'backtest')
assert.equal(resolveTerminalTab('nope'), 'backtest')

assert.equal(isTerminalTab('editor'), true, '旧别名算合法, 不该被「纠正」成回测')
assert.equal(isTerminalTab('nope'), false)
assert.equal(isTerminalTab(null), false)

assert.deepEqual(
  TERMINAL_TABS.map((t) => t.key),
  ['backtest', 'strategies', 'screener'],
  '三个面板: 回测 / 策略(库+编辑器合并) / 选股',
)

console.log('terminalTabs: 全部通过')

import assert from 'node:assert/strict'
import { isListable } from '../src/lib/strategyList.ts'

/**
 * 策略列表可见性。
 *
 * 回归点：`include_research=true` 会把系统研究模板（research_only 且
 * source='custom'）一起带出来。它既不可删除也不该进策略池 —— 之前一律
 * 放行，导致 lite 工作台的「删除策略」按钮对任何选中项都不出现。
 */
const cases: [string, { source: string; research_only?: boolean }, boolean][] = [
  ['公开自定义策略', { source: 'custom' }, true],
  ['公开 AI 策略', { source: 'ai' }, true],
  ['公开叠加策略', { source: 'composite' }, true],
  ['用户 AI 草稿', { source: 'ai', research_only: true }, true],
  ['系统研究模板', { source: 'custom', research_only: true }, false],
]

for (const [name, s, expected] of cases) {
  assert.equal(isListable(s), expected, `${name} 应${expected ? '' : '不'}出现在列表`)
}
console.log('strategyList: 全部通过')

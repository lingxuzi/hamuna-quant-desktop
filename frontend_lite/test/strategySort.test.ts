import assert from 'node:assert/strict'
import { sortStrategies } from '../src/lib/strategySort.ts'

/**
 * 策略列表排序。
 *
 * 回归点: 「最近编辑」完全依赖本地记录，没记录过的必须排在后面且保留原顺序
 * （不能因为比较器返回 0 就打乱接口给的顺序）；名称按中文拼音序，不是码点序。
 */
const list = [
  { id: 'b', name: 'MACD 金叉', source: 'ai' },
  { id: 'a', name: '布林突破', source: 'custom' },
  { id: 'c', name: '涨停', source: 'composite' },
]

const recent = { a: 300, c: 100 }

// 最近编辑: a(300) → c(100) → b(未记录, 排最后)
assert.deepEqual(
  sortStrategies(list, 'recent', recent).map((s) => s.id),
  ['a', 'c', 'b'],
)

// 都没记录: 保留原顺序
assert.deepEqual(
  sortStrategies(list, 'recent', {}).map((s) => s.id),
  ['b', 'a', 'c'],
)

// 来源: custom → ai → composite
assert.deepEqual(
  sortStrategies(list, 'source', {}).map((s) => s.id),
  ['a', 'b', 'c'],
)

// 名称: 中文按拼音序 (布 bu < 涨 zhang, 与码点序不同)
assert.deepEqual(
  sortStrategies(list, 'name', {}).map((s) => s.name),
  ['MACD 金叉', ...['布林突破', '涨停']].sort((x, y) => x.localeCompare(y, 'zh-Hans-CN')),
)

// 不改入参
const before = list.map((s) => s.id)
sortStrategies(list, 'name', {})
assert.deepEqual(list.map((s) => s.id), before)

console.log('strategySort: 全部通过')

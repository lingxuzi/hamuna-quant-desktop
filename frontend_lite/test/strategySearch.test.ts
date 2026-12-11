import assert from 'node:assert/strict'
import { matchesStrategyQuery } from '../src/lib/strategySearch.ts'

/**
 * 策略搜索语法。
 *
 * 回归点: 结构化前缀（tag:/src:）要和普通词一样参与「且」过滤；
 * 只写了前缀没写值时不能把列表清空（否则用户打到一半整个列表消失）。
 */
const s = {
  id: 'custom_ma5_20',
  name: '5日上穿20日线',
  description: '均线金叉',
  tags: ['均线', '趋势'],
  source: 'custom',
}

assert.equal(matchesStrategyQuery(s, ''), true)
assert.equal(matchesStrategyQuery(s, '   '), true)

// 普通词: 名称 / ID / 描述 / 标签都能命中
assert.equal(matchesStrategyQuery(s, '上穿'), true)
assert.equal(matchesStrategyQuery(s, 'custom_ma5'), true)
assert.equal(matchesStrategyQuery(s, '金叉'), true)
assert.equal(matchesStrategyQuery(s, '趋势'), true)
assert.equal(matchesStrategyQuery(s, '不存在的词'), false)

// tag: 前缀
assert.equal(matchesStrategyQuery(s, 'tag:均线'), true)
assert.equal(matchesStrategyQuery(s, 'tag:MACD'), false)

// src: 前缀与中文别名
assert.equal(matchesStrategyQuery(s, 'src:custom'), true)
assert.equal(matchesStrategyQuery(s, 'src:自定义'), true)
assert.equal(matchesStrategyQuery(s, 'src:ai'), false)

// 多个词是「且」
assert.equal(matchesStrategyQuery(s, 'src:custom tag:均线 上穿'), true)
assert.equal(matchesStrategyQuery(s, 'src:ai 上穿'), false)

// 只写前缀没写值: 不当作过滤条件
assert.equal(matchesStrategyQuery(s, 'tag:'), true)
assert.equal(matchesStrategyQuery(s, 'src:'), true)

// 大小写不敏感
assert.equal(matchesStrategyQuery({ ...s, name: 'MACD Golden' }, 'macd'), true)

console.log('strategySearch: 全部通过')

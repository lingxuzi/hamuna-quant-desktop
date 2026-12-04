import assert from 'node:assert/strict'
import {
  candidateCount, sweepError, buildGrid, combinationCount, firstGridError, GRID_MAX_COMBINATIONS,
} from './paramSweep.ts'
import type { StrategyParamDef } from './api.ts'

const num = (over: Partial<StrategyParamDef> = {}): StrategyParamDef =>
  ({ id: 'n', label: 'N', type: 'int', default: 10, min: 2, max: 60, step: 1, ...over })
const bool = (): StrategyParamDef => ({ id: 'b', label: 'B', type: 'bool', default: true })
const sel = (): StrategyParamDef => ({ id: 's', label: 'S', type: 'select', default: 'a', options: ['a', 'b', 'c'] })

// 候选数：lo + i*step 的整数个
assert.equal(candidateCount(num(), { enabled: true, min: '2', max: '10', step: '2' }), 5)
assert.equal(candidateCount(bool(), { enabled: true, min: '', max: '', step: '' }), 2)
assert.equal(candidateCount(sel(), { enabled: true, min: '', max: '', step: '' }), 3)

// 越界 / 步长不整除 / 下限越界，都与后端 _candidates_for 同口径
assert.equal(sweepError(num(), { enabled: true, min: '2', max: '10', step: '2' }), null)
assert.match(sweepError(num(), { enabled: true, min: '0', max: '10', step: '1' })!, /下限/)
assert.match(sweepError(num(), { enabled: true, min: '2', max: '99', step: '1' })!, /上限/)
assert.match(sweepError(num(), { enabled: true, min: '2', max: '9', step: '4' })!, /不整除/)
assert.match(sweepError(num(), { enabled: true, min: '2', max: '10', step: '0' })!, /步长/)
assert.match(sweepError(num(), { enabled: true, min: '10', max: '2', step: '1' })!, /最大值/)

// 只导出被勾选的参数，形状与后端 param_grid 一致
const params = [num(), bool(), sel()]
const sweeps = {
  n: { enabled: true, min: '2', max: '10', step: '2' },
  b: { enabled: false, min: '', max: '', step: '' },
  s: { enabled: true, min: '', max: '', step: '' },
}
assert.deepEqual(buildGrid(params, sweeps), {
  n: { min: 2, max: 10, step: 2 },
  s: ['a', 'b', 'c'],
})
assert.equal(combinationCount(params, sweeps), 5 * 3)
assert.ok(combinationCount(params, sweeps) <= GRID_MAX_COMBINATIONS)
assert.equal(firstGridError(params, sweeps), null)
assert.equal(combinationCount(params, {}), 0)

// 上限：200 值 × 11 值 = 2200 超限
const p1 = num({ id: 'x', min: 0, max: 199, step: 1 })
const p2 = num({ id: 'y', min: 0, max: 10, step: 1 })
assert.ok(combinationCount([p1, p2], {
  x: { enabled: true, min: '0', max: '199', step: '1' },
  y: { enabled: true, min: '0', max: '10', step: '1' },
}) > GRID_MAX_COMBINATIONS)

console.log('paramSweep ok')

import { describe, expect, it } from 'vitest'
import { pickMiningProfile } from './marketAwareStore'

const ok = { eligible: true, outer_folds: 6, required_outer_folds: 3 }

describe('pickMiningProfile', () => {
  it('严档跑得起来就用 balanced —— exploratory 的 low 置信度永远过不了发布门槛', () => {
    expect(pickMiningProfile(ok)).toBe('balanced')
  })

  it('历史撑不住 3 折时退回 exploratory, 而不是拒绝生成', () => {
    expect(pickMiningProfile({ ...ok, outer_folds: 2 })).toBe('exploratory')
  })

  it('预检未通过或还没回来时用最宽松档', () => {
    expect(pickMiningProfile({ ...ok, eligible: false })).toBe('exploratory')
    expect(pickMiningProfile(undefined)).toBe('exploratory')
  })
})

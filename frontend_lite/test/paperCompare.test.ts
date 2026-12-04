import assert from 'node:assert/strict'
import {
  alignSeries,
  normalizeNav,
  sortCompareRows,
  summarize,
  type CompareRow,
} from '../src/lib/paperCompare.ts'

const base = (over: Partial<CompareRow>): CompareRow => ({
  account: 'a',
  name: 'a',
  status: 'active',
  initial_cash: 1_000_000,
  total: 1_000_000,
  cash: 1_000_000,
  market_value: 0,
  total_pnl: 0,
  pnl_pct: 0,
  rounds: 0,
  win_rate: 0,
  profit_loss_ratio: null,
  avg_holding_days: 0,
  realized_pnl: 0,
  max_drawdown: null,
  nav: [],
  ...over,
})

// 1) 归一化：起点 = 1
assert.deepEqual(normalizeNav([{ date: 'd1', nav: 500 }, { date: 'd2', nav: 750 }]), [
  { date: 'd1', nav: 1 },
  { date: 'd2', nav: 1.5 },
])
// 首值缺失/为 0 时不出点，避免除零
assert.deepEqual(normalizeNav([{ date: 'd1', nav: 0 }]), [])

// 2) 对齐：日期并集 + 前值填充。B 从 d2 才开始，d1 用它的起点 1 补
{
  const a = base({ account: 'a', nav: [{ date: 'd1', nav: 100 }, { date: 'd2', nav: 110 }, { date: 'd3', nav: 121 }] })
  const b = base({ account: 'b', nav: [{ date: 'd2', nav: 200 }, { date: 'd3', nav: 190 }] })
  const { dates, series } = alignSeries([a, b])
  assert.deepEqual(dates, ['d1', 'd2', 'd3'])
  assert.deepEqual(series[0].values.map((v) => +v.toFixed(4)), [1, 1.1, 1.21])
  // d1 还没入场 → 1；d2 起点 1；d3 0.95
  assert.deepEqual(series[1].values.map((v) => +v.toFixed(4)), [1, 1, 0.95])
}

// 3) 可空列：无值行恒垫底，升降序都一样
{
  const rows = [
    base({ account: 'x', profit_loss_ratio: null }),
    base({ account: 'y', profit_loss_ratio: 2.5 }),
    base({ account: 'z', profit_loss_ratio: 1.2 }),
  ]
  for (const desc of [true, false]) {
    const sorted = sortCompareRows(rows, { key: 'profit_loss_ratio', desc })
    assert.equal(sorted[sorted.length - 1].account, 'x', `desc=${desc} 时无值行应在末尾`)
  }
}

// 4) 回撤取负：降序时回撤小的在前
{
  const rows = [base({ account: 'deep', max_drawdown: 30 }), base({ account: 'shallow', max_drawdown: 5 })]
  const sorted = sortCompareRows(rows, { key: 'max_drawdown', desc: true })
  assert.equal(sorted[0].account, 'shallow')
}

// 5) 汇总：平均收益与最优账户
{
  const rows = [
    base({ account: 'a', pnl_pct: 10, total: 1_100_000 }),
    base({ account: 'b', pnl_pct: -4, total: 960_000 }),
  ]
  const s = summarize(rows)
  assert.equal(s.count, 2)
  assert.equal(s.totalAssets, 2_060_000)
  assert.equal(s.avgPct, 3)
  assert.equal(s.best?.account, 'a')
}

console.log('paperCompare: 全部通过')

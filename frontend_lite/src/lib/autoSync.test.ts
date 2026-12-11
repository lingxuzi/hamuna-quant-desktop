import assert from 'node:assert/strict'
import { buildRows } from './dataRows.ts'
import { DATASET_API, datasetOf, planAutoSync, STAGE_TEXT, worthRetry } from './autoSync.ts'
import type { DataStatus } from './api.ts'

/** api.ts 带 window 依赖且用无扩展名相对导入，node 直接跑不起来；
 *  重试判定只看 status 字段，用同形状的对象就够了。 */
class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

/** 自检：`node --experimental-strip-types src/lib/autoSync.test.ts`。不引测试框架。 */

const st = {
  daily: { rows: 1, earliest_date: '2025-12-01', latest_date: '2026-12-01', symbols_covered: 10, trading_days: 5 },
  enriched: { rows: 1, earliest_date: '2025-12-01', latest_date: '2026-12-01', symbols_covered: 10, trading_days: 5 },
  index_daily: null,
  etf_daily: null,
  minute: null,
  adj_factor: null,
  instruments: { rows: 10, symbols_covered: 10, latest_as_of: '2026-12-01T09:00:00', named: 9 },
  financials: null,
  storage: {},
  next_pipeline_run: null,
  last_pipeline_run: null,
  checked_at: '2026-12-02T14:00:00Z',
} as unknown as DataStatus

const rows = buildRows(st)

// 全缺 → 补全部；顺序必须底料在前（日K 会连带补因子，enriched 依赖日K）
// instruments 在这份状态里有数据且不 warn，所以不进计划 —— 这正是「缺才补」。
{
  const plan = planAutoSync(rows)
  assert.deepEqual(
    plan.map((r) => r.key),
    ['daily', 'adj', 'enriched', 'index', 'etf', 'minute', 'financials'],
  )
}

// 维表缺失时要排在最前面：其余数据集全靠它解析标的池
{
  const noIns = buildRows({ ...st, instruments: null } as unknown as DataStatus)
  assert.equal(planAutoSync(noIns)[0].key, 'instruments')
}

// 完整的数据集不重补 —— 日K全量是 10 年 × 全市场，不该每次启动都跑
{
  const fullDaily = buildRows({
    ...st,
    daily: { rows: 1, earliest_date: '2016-12-01', latest_date: '2026-12-01', symbols_covered: 10, trading_days: 5 },
  } as unknown as DataStatus)
  assert.ok(!planAutoSync(fullDaily).some((r) => r.key === 'daily'), '满 10 年日K 不该进补齐计划')
}

// 显式 skip 的行不再进计划（保留给「能力不可用」这类永久性原因）
{
  const plan = planAutoSync(rows, new Set(['minute']))
  assert.ok(!plan.some((r) => r.key === 'minute'), '已跳过的行不能再进计划')
}

// 重试闸：只有网络中断/超时/后端 5xx（api.ts 归一成 0）值得重试。
// 4xx 是配置错 (没有财务源 / 未知数据集)，重试等于空转; 409 是「已在跑」，
// 当失败重试会把正常状态误报成错误。
{
  assert.equal(worthRetry(new ApiError('网络中断', 0)), true, 'status 0 必须可重试')
  assert.equal(worthRetry(new ApiError('财务数据源不可用', 409)), false, '409 不可重试')
  assert.equal(worthRetry(new ApiError('未知数据集', 400)), false, '400 不可重试')
  assert.equal(worthRetry(new ApiError('调度器未初始化', 503)), false, '有明确状态的 5xx 不重试')
  assert.equal(worthRetry(new Error('boom')), false, '非 ApiError 不重试')
  assert.equal(worthRetry(null), false)
}

// 每个计划里的行 key 都要有对应的后端端点
for (const r of rows) {
  assert.ok(DATASET_API[r.key], `数据集行 ${r.key} 没有后端端点映射`)
}

// 行 key → 后端数据集 id 只映射一次。回归点: 数据页曾把映射结果再当行 key
// 传一遍, 'adj' → 'adj_factor' 再查表得到 undefined, 后端报「未知数据集: undefined」。
{
  assert.equal(datasetOf('adj'), 'adj_factor')
  assert.equal(datasetOf('daily'), 'daily')
  assert.throws(() => datasetOf('adj_factor'), /未知数据集行/, '已映射的 id 不能再当行 key')
  assert.throws(() => datasetOf('nope'), /未知数据集行/)
}

// 阶段名必须能翻译成中文（认不出的话按钮上会直接暴露内部代号）
for (const s of Object.keys(STAGE_TEXT)) {
  assert.ok(STAGE_TEXT[s] && !/^[a-z_]+$/.test(STAGE_TEXT[s]), `阶段 ${s} 没有中文名`)
}

// stats_pending=true 时 /status 返回的是补齐**之前**的旧缓存 —— 按它排计划会把
// 已经补好的行情当成缺失。useAutoSync 因此必须等 pending 消失才判定（DataPage
// 传 statusReady = !stats_pending）。这里锁住这个前提：陈旧快照确实会排出计划。
{
  const stale = buildRows({
    ...st,
    daily: { rows: 0, earliest_date: null, latest_date: '2026-11-01', symbols_covered: 0, trading_days: 0 },
    minute: null,
    instruments: null,
    stats_pending: true,
  } as unknown as DataStatus)
  assert.ok(planAutoSync(stale).length > 0, '陈旧快照必须能排出计划 —— 这正是不能用它排计划的原因')
}

console.log('autoSync: 全部通过')

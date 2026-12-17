import assert from 'node:assert/strict'
import { buildRows, coverage, fmtTime, friendlyError, mb, rowsOfStage, STAGE_ROWS, targetStart } from './dataRows.ts'
import type { DataStatus } from './api.ts'

/** 自检：`node --experimental-strip-types src/lib/dataRows.test.ts`。不引测试框架。 */

// 覆盖条（只看新鲜度）：同日 100%，落后一日 78%，再落后也不掉到 12 以下
{
  assert.equal(coverage(null, '2026-12-01', '2026-12-01'), 100)
  assert.equal(coverage(null, '2026-11-30', '2026-12-01'), 78)
  assert.equal(coverage(null, '2026-01-01', '2026-12-01'), 12)
  assert.equal(coverage(null, null, '2026-12-01'), 0)
  assert.equal(coverage(null, '2026-12-01', null), 0)
}

// 覆盖条（含深度）：最新日期跟上但历史只有 1 年 → 不能算完整
{
  const ref = '2026-12-03'
  const target = targetStart(ref, 10)! // 2016-12-03
  assert.equal(target, '2016-12-03')

  // 1 年历史（2025-12-03 起）→ 深度 10%，条几乎空
  const oneYear = coverage('2025-12-03', ref, ref, target)
  assert.ok(oneYear < 20, `1 年历史不该显示完整，实际 ${oneYear}`)

  // 5 年历史 → 深度 50%
  assert.equal(coverage('2021-12-03', ref, ref, target), 50)

  // 满 10 年 → 100%
  assert.equal(coverage('2016-12-03', ref, ref, target), 100)

  // 更老是加分的，不能超过 100
  assert.equal(coverage('2010-01-01', ref, ref, target), 100)

  // 深度够但末端落后 → 取较小值（新鲜度）。11-30 离 12-03 是 3 天 → 34%
  assert.equal(coverage('2016-12-03', '2026-11-30', ref, target), 34)

  // 没有目标深度时退化为只看新鲜度（分钟这类）
  assert.equal(coverage('2026-01-01', ref, ref, null), 100)
}

// 存储单位：MB 取整，GB 一位小数
{
  assert.equal(mb(40), '40 MB')
  assert.equal(mb(2048), '2.0 GB')
  assert.equal(mb(null), '—')
}

// 行映射：缺数据的表必须出现在列表里并标 warn —— 静默少一行会让用户
// 以为这个数据集不存在，而不是「还没同步」。
{
  const st = {
    // 满 10 年（目标窗口 = ref 2026-12-01 往前 10 年 = 2016-12-01）
    daily: { rows: 1, earliest_date: '2016-12-01', latest_date: '2026-12-01', symbols_covered: 10, trading_days: 5 },
    enriched: null,
    index_daily: null,
    etf_daily: null,
    minute: null,
    adj_factor: null,
    instruments: { rows: 10, earliest_date: null, symbols_covered: 10, trading_days: 0, latest_as_of: '2026-12-01T09:00:00', named: 9 },
    financials: null,
    storage: { daily_files: 5, total_size_mb: 40 },
    next_pipeline_run: null,
    last_pipeline_run: null,
    checked_at: '2026-12-02T14:00:00Z',
  } as unknown as DataStatus

  const rows = buildRows(st)
  assert.equal(rows.length, 8, '数据集数量固定，不因缺数据而减少')
  const daily = rows.find((r) => r.key === 'daily')!
  assert.equal(daily.earliest, '2016-12-01', '起始日期直接取后端的 earliest_date')
  assert.equal(daily.latest, '2026-12-01')
  assert.equal(daily.fill, 100)
  assert.equal(daily.files, 5)
  assert.ok(!daily.warn)

  const minute = rows.find((r) => r.key === 'minute')!
  assert.equal(minute.earliest, null)
  assert.equal(minute.latest, null)
  assert.ok(minute.warn)

  // 只过了 1 年的除权因子不能算完整 —— 因子缺一段 = 那一段复权价错
  const adjShort = buildRows({
    ...st,
    adj_factor: { rows: 9, earliest_date: '2025-12-01', latest_date: '2026-12-01', symbols_covered: 10, trading_days: 5 },
  } as unknown as DataStatus).find((r) => r.key === 'adj')!
  assert.ok(adjShort.warn, '1 年除权因子必须标待补齐')
  assert.ok(adjShort.fill < 20, `1 年因子不该接近满条，实际 ${adjShort.fill}`)

  // 满 10 年就算了
  const adjFull = buildRows({
    ...st,
    adj_factor: { rows: 9, earliest_date: '2016-12-01', latest_date: '2026-12-01', symbols_covered: 10, trading_days: 5 },
  } as unknown as DataStatus).find((r) => r.key === 'adj')!
  assert.ok(!adjFull.warn, '满 10 年除权因子不该标待补齐')

  // 维表/财务没有日期范围 → 起始列显示「—」，不能编一个假起点
  assert.equal(rows.find((r) => r.key === 'instruments')!.earliest, null)
  assert.equal(rows.find((r) => r.key === 'financials')!.earliest, null)

  // instruments 没有 latest_date，只能用 as_of 截日期
  const ins = rows.find((r) => r.key === 'instruments')!
  assert.equal(ins.latest, '2026-12-01')
  assert.equal(ins.note, '已命名 9 只')
  assert.ok(!ins.warn)
}

// 时间：后端两种时区格式都要落到同一个本地时刻（UTC 的 14:44Z 与 +08:00 的 22:44 是同一刻）
{
  const local = new Date('2026-12-02T14:44:28Z').getHours()
  const fromZ = fmtTime('2026-12-02T14:44:28Z', false)
  const fromOffset = fmtTime('2026-12-02T22:44:28+08:00', false)
  assert.equal(fromZ, fromOffset, '两种写法必须显示同一个本地时间')
  assert.equal(Number(fromZ.split(':')[0]), local, '不能直接截字符串，要按本地时区换算')
  assert.equal(fmtTime(null), '—')
}

// 错误翻译：内部标识不能露给用户，但认不出的错必须原样透出（说谎比暴露术语更糟）
{
  assert.equal(
    friendlyError('中心拒绝了令牌, 检查 CENTER_TOKEN'),
    '同步令牌已失效，请在设置中重新登录后再同步',
  )
  assert.match(friendlyError('中心请求失败 /v1/daily: timed out')!, /超时/)
  assert.match(friendlyError('中心请求失败 /v1/minute: [Errno 111] Connection refused')!, /网络/)
  assert.equal(friendlyError(null), null)
  assert.equal(friendlyError(''), null)
  // 未知错误原样返回，不做猜测
  const odd = '磁盘已满: ENOSPC'
  assert.equal(friendlyError(odd), odd)
}

// 阶段 → 行映射：任务在跑时表格行要知道自己在同步，对不上就整行不动
{
  assert.deepEqual(rowsOfStage('sync_daily'), ['daily', 'enriched'])
  assert.deepEqual(rowsOfStage('sync_adj'), ['adj'])
  assert.deepEqual(rowsOfStage('sync_minute'), ['minute'])
  // 一次补齐日K会连因子一起补，两行都得亮
  assert.deepEqual(rowsOfStage('extend_history'), ['daily', 'enriched'])
  // 未知阶段不能崩，也不能瞎指到某一行
  assert.deepEqual(rowsOfStage('done'), [])
  assert.deepEqual(rowsOfStage(null), [])
  assert.deepEqual(rowsOfStage(''), [])

  // 反向：每个非空阶段映射到的行 key 都必须是真实存在的数据集行
  const st = {
    daily: null, enriched: null, index_daily: null, etf_daily: null,
    minute: null, adj_factor: null, instruments: null, financials: null,
    storage: {}, next_pipeline_run: null, last_pipeline_run: null,
    checked_at: '2026-12-02T14:00:00Z',
  } as unknown as DataStatus
  const keys = new Set(buildRows(st).map((r) => r.key))
  for (const [stage, rs] of Object.entries(STAGE_ROWS)) {
    for (const k of rs) assert.ok(keys.has(k), `阶段 ${stage} 指向了不存在的行 ${k}`)
  }
}

// ETF 日K 与分钟K 一样是盘后定稿才入库（ETF 实时默认关、中心 15:35 盘后产出）。
// 参照日必须用上游已发布日期，不能跟着股票日K 的盘中最新日走，否则盘中永远待补齐。
{
  const base = {
    daily: { rows: 1, earliest_date: '2016-12-01', latest_date: '2026-12-17', symbols_covered: 10, trading_days: 5 },
    enriched: null, index_daily: null, minute: null, adj_factor: null,
    instruments: null, financials: null, storage: null,
    next_pipeline_run: null, last_pipeline_run: null,
    checked_at: '2026-12-17T02:00:00Z',
  }
  const etf = (latest: string, source: string | null) => ({
    rows: 1743, earliest_date: '2015-01-05', latest_date: latest,
    symbols_covered: 1896, trading_days: 2600, source_latest: source,
  })

  // 本地追平上游（落后股票日K一天）→ 完整，不该亮补齐
  const done = buildRows({ ...base, etf_daily: etf('2026-12-16', '2026-12-16') } as unknown as DataStatus)
  const doneRow = done.find((r) => r.key === 'etf')!
  assert.equal(doneRow.fill, 100)
  assert.ok(!doneRow.warn, '已追平上游的 ETF 日K 不该标待补齐')

  // 上游已定稿到 12-16，本地停在 12-15 → 真落后，点补齐有意义
  const behind = buildRows({ ...base, etf_daily: etf('2026-12-15', '2026-12-16') } as unknown as DataStatus)
  assert.ok(behind.find((r) => r.key === 'etf')!.warn, '落后上游一档必须标待补齐')

  // 上游日期拿不到 → 退回日K参照的旧口径
  const unknown = buildRows({ ...base, etf_daily: etf('2026-12-16', null) } as unknown as DataStatus)
  assert.ok(unknown.find((r) => r.key === 'etf')!.warn, '无上游日期时按日K参照：落后一天仍然待补齐')
}

console.log('dataRows: 全部通过')

// 分钟行的参照日是上游定稿日期，不是日K最新日：分钟盘后入库，日K 当日盘中就有。
// 用日K当参照会在「上游还没定稿今天」时永远显示待补齐 —— 点了也补不出数据。
{
  const base = {
    daily: { rows: 1, earliest_date: '2016-12-01', latest_date: '2026-12-08', symbols_covered: 10, trading_days: 5 },
    enriched: null, index_daily: null, etf_daily: null, adj_factor: null,
    instruments: null, financials: null, storage: null,
    next_pipeline_run: null, last_pipeline_run: null,
    checked_at: '2026-12-08T12:00:00Z',
  }
  const mint = (latest: string, source: string | null) => ({
    rows: 0, earliest_date: '2026-08-01', latest_date: latest,
    symbols_covered: 7000, trading_days: 90, source_latest: source,
  })

  // 本地追平上游（即便落后日K一天）→ 完整，不该再亮补齐
  const done = buildRows({ ...base, minute: mint('2026-12-07', '2026-12-07') } as unknown as DataStatus)
  const doneRow = done.find((r) => r.key === 'minute')!
  assert.equal(doneRow.fill, 100)
  assert.ok(!doneRow.warn, '已追平上游的分钟K不该标待补齐')

  // 上游已定稿到 12-08，本地停在 12-07 → 真落后，点补齐有意义
  const behind = buildRows({ ...base, minute: mint('2026-12-07', '2026-12-08') } as unknown as DataStatus)
  const behindRow = behind.find((r) => r.key === 'minute')!
  assert.ok(behindRow.warn, '落后上游一档必须标待补齐')

  // 上游日期拿不到（自定义源/中心不可达）→ 退回日K参照的旧口径
  const unknown = buildRows({ ...base, minute: mint('2026-12-07', null) } as unknown as DataStatus)
  const unknownRow = unknown.find((r) => r.key === 'minute')!
  assert.ok(unknownRow.warn, '无上游日期时按日K参照：落后一天仍然待补齐')
}

// 首屏统计未生成（stats_pending）且缓存为空：这是「还不知道」，不是「缺数据」。
// 标成待补齐会让整表先刷一遍红灯，等统计回来再全变绿 —— 用户看到两次相反的结论，
// 自动补齐也会按空快照白跑一轮全量同步。
{
  const empty = {
    daily: null, enriched: null, index_daily: null, etf_daily: null,
    minute: null, adj_factor: null, instruments: null, financials: null,
    storage: {}, next_pipeline_run: null, last_pipeline_run: null,
    checked_at: '2026-12-09T01:00:00Z', stats_pending: true,
  } as unknown as DataStatus

  const pendingRows = buildRows(empty)
  assert.ok(pendingRows.every((r) => r.pending && !r.warn), '统计中: 全部 pending, 一个都不许标待补齐')

  const settled = buildRows({ ...empty, stats_pending: false } as unknown as DataStatus)
  assert.ok(settled.every((r) => r.warn && !r.pending), '统计完成且为空: 全部待补齐')

  // 缓存里已有旧值时照常展示（旧值可信），不因为 pending 把整表压成「检查中」
  const stale = buildRows({
    ...empty,
    stats_pending: true,
    daily: { rows: 1, earliest_date: '2016-12-01', latest_date: '2026-12-08', symbols_covered: 10, trading_days: 5 },
  } as unknown as DataStatus)
  const dailyRow = stale.find((r) => r.key === 'daily')!
  assert.ok(!dailyRow.pending && !dailyRow.warn, '有旧值时按旧值判定，不当成未知')
}

import type { DatasetRow } from './dataRows'

/** 界面行 key → 后端补齐端点认的数据集名。
 *
 *  两处都要用（数据页的「补齐」按钮、启动时的自动同步），所以放在 lib 而不是
 *  页面里 —— 抄一份到别处迟早会和后端字面量对不上。 */
export const DATASET_API: Record<string, string> = {
  daily: 'daily',
  enriched: 'enriched',
  minute: 'minute',
  etf: 'etf',
  index: 'index',
  adj: 'adj_factor',
  instruments: 'instruments',
  financials: 'financials',
}

/** 行 key → 后端数据集 id。
 *
 *  只在这里映射一次: DataPage 曾经把已映射过的 id 又当行 key 传进来,
 *  于是 'adj_factor' 再查一次表得到 undefined, 请求打到 /dataset/undefined/run。
 *  统一收口后调用方只传行 key。 */
export function datasetOf(rowKey: string): string {
  const id = DATASET_API[rowKey]
  if (!id) throw new Error(`未知数据集行: ${rowKey}`)
  return id
}

/** 后端 stage 是英文标识，界面给中文 —— 认的是任务类型，不是内部代号。 */
export const STAGE_TEXT: Record<string, string> = {
  init: '准备中',
  prepare: '准备中',
  instruments: '标的列表',
  sync_instruments: '标的列表',
  resolve_universe: '解析标的池',
  daily: '日K同步',
  sync_daily: '日K同步',
  extend_history: '向前扩展历史',
  adj_factor: '除权因子',
  sync_adj: '除权因子',
  minute: '分钟K同步',
  sync_minute: '分钟K同步',
  extend_minute: '向前扩展分钟',
  financials: '财务数据',
  indicators: '指标计算',
  compute_enriched: '计算增强指标',
  rebuild_enriched: '重算增强指标',
  sync_index: '指数/ETF',
  compute_regime: '市场环境',
  compute_mainline: '市场主线',
  paper_settle: '模拟盘结算',
  refresh_views: '刷新视图',
  integrity_scan: '完整性校验',
  integrity_repair: '数据修补',
  done: '收尾',
}

/** 值不值得重试。只重试「后端还活着但这一轮没成」的瞬时故障：
 *  - status 0 = 网络中断 / 超时 / 服务端 5xx 被 api.ts 归一成 0，重试有意义；
 *  - 4xx = 配置错 (没有财务源、未知数据集) 或 409 已在跑 —— 重试只会得到
 *    同一个答案，还会把「已在跑」误报成失败。
 *
 *  按鸭子类型判 status，不 import ApiError：这层是纯逻辑，被 node 直接跑自检，
 *  不能把带 window 的 api.ts 拉进依赖图。 */
export function worthRetry(e: unknown): boolean {
  return typeof (e as { status?: unknown } | null)?.status === 'number' && (e as { status: number }).status === 0
}

/** 自动补齐的执行顺序 —— 底料在前，派生物在后。
 *
 *  顺序不是展示顺序：enriched 依赖日K，日K 补齐又会连带补除权因子，所以
 *  先日K 再 enriched；财务最慢且只有因子库需要，放最后。
 *  每步跑完会重新读一次状态再决定下一步，所以这里只决定「同时缺多个时先补谁」。 */
const AUTO_ORDER = [
  'instruments',
  'daily',
  'adj',
  'enriched',
  'index',
  'etf',
  'minute',
  'financials',
]

/** 本次自动同步要补的行，按 AUTO_ORDER 排好。
 *
 *  只补 `warn` 的行：完整的数据集再补一遍是纯浪费 —— 日K全量是 10 年 × 全市场，
 *  分钟全量是日K的 240 倍。`skip` 是之前补失败/能力不可用的行，不再重试，
 *  否则一个源不支持的数据集会卡住整条自动同步。 */
export function planAutoSync(
  rows: DatasetRow[],
  skip: ReadonlySet<string> = new Set(),
): DatasetRow[] {
  const byKey = new Map(rows.map((r) => [r.key, r]))
  const out: DatasetRow[] = []
  for (const key of AUTO_ORDER) {
    const row = byKey.get(key)
    if (row && row.warn && !skip.has(key)) out.push(row)
  }
  return out
}

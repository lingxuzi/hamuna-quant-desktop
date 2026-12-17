import type { DataStatus } from './api.ts'

/** 数据页的数据集行：把扁平的后端状态整理成「一行一个数据集」的读数。 */
export type DatasetRow = {
  key: string
  name: string
  note: string
  /** 数据起点。后端每个数据集都带 earliest_date；标的/财务这类无日期的为 null */
  earliest: string | null
  latest: string | null
  partitions: number | null
  symbols: number | null
  files: number | null
  fill: number // 覆盖条宽度 0-100
  warn?: boolean
  /** 后端统计还没算出来（首屏 stats_pending 且缓存为空）。
   *  这不是「缺数据」，是「还不知道」—— 标成待补齐会让用户以为本机是空的，
   *  还会让自动补齐按空快照白跑一轮全量同步。 */
  pending?: boolean
}

/** 后端 job.stage → 受影响的数据集行 key。
 *
 *  一个阶段可能同时改多行（sync_daily 连除权因子一起补），所以是 1:N。
 *  阶段名以 `app/jobs/daily_pipeline.py` 和 `app/api/pipeline.py` 的 emit 为准，
 *  改了那边的字面量这里要跟着改 —— 对不上的话进度不会显示在任何一行上。 */
export const STAGE_ROWS: Record<string, string[]> = {
  sync_instruments: ['instruments'],
  sync_daily: ['daily', 'enriched'],
  extend_history: ['daily', 'enriched'],
  sync_adj: ['adj'],
  compute_enriched: ['enriched'],
  rebuild_enriched: ['enriched'],
  sync_index: ['index', 'etf'],
  sync_minute: ['minute'],
  extend_minute: ['minute'],
}

export function integrityTone(s: 'clean' | 'issues' | 'uncertain' | 'empty') {
  return s === 'clean' ? 'ok' : s === 'issues' ? 'warn' : 'info'
}

/** 自检结论 → 一句话。后端用 clean/issues/uncertain/empty 四档，别按两档猜。 */
export function integrityLabel(r: { status: string; issues: unknown[] }) {
  switch (r.status) {
    case 'clean':
      return '完整性正常'
    case 'issues':
      return `${r.issues.length} 处问题`
    case 'uncertain':
      return `${r.issues.length} 处待确认`
    case 'empty':
      return '所选区间无数据'
    default:
      return r.status
  }
}

/** 日线类数据集的目标深度。低于它就不是「完整」，只是「还没补够」。 */
export const DAILY_TARGET_YEARS = 10

/** 从参考日倒推出目标窗口的起点，如 ref=2026-12-03 / years=10 → 2016-12-03。 */
export function targetStart(ref: string | null, years: number): string | null {
  if (!ref) return null
  const [y, m, d] = ref.split('-')
  if (!y || !m || !d) return null
  return `${Number(y) - years}-${m}-${d}`
}

/** 一次同步进行到哪一行、该行自己的进度。 */
export type RowProgress = {
  /** 正在跑的行 key（STAGE_ROWS 展开） */
  active: Set<string>
  /** 已经跑完的行 key —— 任务还在跑，但这些行不会再变 */
  done: Set<string>
  /** 当前阶段的阶段内进度 0-100；只对 active 行有意义 */
  pct: number
}

/** 把 job.stage / stage_pct 摊平到行上。
 *
 *  后端只报**当前**阶段，不报「之前走过哪些阶段」。所以 done 只能靠前端
 *  记住走过的阶段推出来，调用方负责累积。 */
export function rowsOfStage(stage: string | null | undefined): string[] {
  return (stage && STAGE_ROWS[stage]) || []
}

/** 覆盖度 = min(新鲜度, 深度)，两个条件都得满足才算完整。
 *
 *  只算新鲜度是错的：一份只有 1 年、但最新日期就是今天的日K，会显示 100%
 *  「完整」—— 用户真正缺的是 9 年历史，界面却在说没事。反过来，10 年深度
 *  但一个月没同步同样不完整。取两者较小值，任一不达标就体现为不满条。
 *
 *  - 新鲜度：最新日期落后参考日一天降一档（同日 100%）。
 *  - 深度：目标窗口 [target, ref] 被 [earliest, latest] 覆盖的比例。
 *    `target` 为 null（分钟/维表这类没有目标深度的）时只看新鲜度。
 */
export function coverage(
  earliest: string | null,
  latest: string | null,
  ref: string | null,
  target: string | null = null,
): number {
  if (!latest || !ref) return 0
  const latestMs = Date.parse(latest)
  const refMs = Date.parse(ref)
  if (!Number.isFinite(latestMs) || !Number.isFinite(refMs)) return 0

  const behind = Math.round((refMs - latestMs) / 86_400_000)
  const stale = behind <= 0 ? 100 : Math.max(12, 100 - behind * 22)
  if (!target) return stale

  const targetMs = Date.parse(target)
  const earliestMs = earliest ? Date.parse(earliest) : NaN
  if (!Number.isFinite(targetMs) || refMs <= targetMs) return stale

  const start = Math.max(Number.isFinite(earliestMs) ? earliestMs : targetMs, targetMs)
  const end = Math.min(latestMs, refMs)
  if (end <= start) return 12
  const depth = Math.max(12, Math.round(((end - start) / (refMs - targetMs)) * 100))
  return Math.min(stale, depth)
}

export const mb = (v: number | undefined | null) =>
  v == null ? '—' : v >= 1024 ? (v / 1024).toFixed(1) + ' GB' : Math.round(v) + ' MB'

/** ISO 时间 → 本地「MM-DD HH:mm」。后端有的带 Z（UTC）有的带 +08:00，
 *  直接 slice 字符串会差 8 小时，必须交给 Date 解析。 */
export const fmtTime = (iso: string | null | undefined, withDate = true): string => {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const p = (n: number) => String(n).padStart(2, '0')
  const hm = `${p(d.getHours())}:${p(d.getMinutes())}`
  return withDate ? `${p(d.getMonth() + 1)}-${p(d.getDate())} ${hm}` : hm
}

export const fmtDuration = (s: number) =>
  s >= 60 ? `${Math.floor(s / 60)}分${Math.round(s % 60)}秒` : `${Math.round(s)}秒`

/** 后端错误串里的内部标识（CENTER_TOKEN、/v1/xxx、环境变量名）对用户无意义。
 *  这里只翻译已知的几类，认不出的原样透出 —— 说谎比暴露术语更糟。 */
export function friendlyError(msg: string | null | undefined): string | null {
  if (!msg) return null
  if (/CENTER_TOKEN|拒绝了令牌/.test(msg)) return '同步令牌已失效，请在设置中重新登录后再同步'
  if (/timed out|timeout/i.test(msg)) return '数据服务响应超时，稍后重试'
  if (/Connection refused|拒绝连接/i.test(msg)) return '连不上数据服务，检查网络后重试'
  if (/CENTER_URL|中心地址未配置/.test(msg)) return '尚未配置数据服务地址'
  if (/任务中断/.test(msg)) return '任务被服务重启打断'
  return msg
}


export function buildRows(st: DataStatus): DatasetRow[] {
  const ref = st.daily?.latest_date ?? null
  // 统计尚未生成（首屏缓存为空、后台线程正在算）。此时 null 只能解读为
  // 「还不知道」，不能解读为「没有」—— 后者会先把整表刷成待补齐，等统计
  // 回来再变完整，用户看到的是两次自相矛盾的结论。
  const unknown = st.stats_pending === true
  // 日线/ETF/指数的目标深度；分钟受上游硬上限（约 91 个交易日）约束，
  // 给不出「10 年」这种目标，只看新鲜度。
  const target = targetStart(ref, DAILY_TARGET_YEARS)
  const sfx = (k: string) => (st.storage?.[`${k}_files`] as number | undefined) ?? null
  const day = (
    r: { earliest_date: string | null; latest_date: string | null; trading_days: number; symbols_covered: number } | null,
    k: string,
    wantTarget = true,
    /** 参照日。默认按日K最新日；分钟这类上游节奏不同的数据集传自己的上游日期 */
    refDate: string | null = ref,
  ) => {
    if (!r) return {
      earliest: null, latest: null, partitions: null, symbols: null, files: sfx(k),
      fill: 0, warn: !unknown, pending: unknown,
    }
    const fill = coverage(r.earliest_date, r.latest_date, refDate, wantTarget ? target : null)
    return {
      earliest: r.earliest_date,
      latest: r.latest_date,
      partitions: r.trading_days,
      symbols: r.symbols_covered,
      files: sfx(k),
      fill,
      warn: fill < 100,
    }
  }

  return [
    { key: 'daily', name: '日K', note: '', ...day(st.daily, 'daily') },
    { key: 'enriched', name: '日K · 增强', note: '', ...day(st.enriched, 'enriched') },
    // 分钟上游硬上限只有约 91 个交易日，拿不到 10 年 —— 拿 10 年当标准会永远红灯。
    // 新鲜度也不能比日K: 分钟盘后定稿才入库, 日K 当日盘中就有。按日K最新日算,
    // 会在「上游还没定稿今天」时永远显示待补齐 —— 点了也补不出数据。
    // source_latest 拿不到时退回日K参照（旧口径）。
    {
      key: 'minute',
      name: '分钟K',
      note: '',
      ...day(st.minute, 'minute', false, st.minute?.source_latest ?? ref),
    },
    // ETF 日K 同样盘后定稿才入库（ETF 实时默认关、中心 15:35 盘后产出），
    // 参照日要用上游已发布日期，不能用股票日K的盘中最新日。拿不到退回日K参照。
    {
      key: 'etf',
      name: 'ETF 日K',
      note: '—',
      ...day(st.etf_daily, 'etf_daily', true, st.etf_daily?.source_latest ?? ref),
    },
    {
      key: 'index',
      name: '指数日K',
      note: '—',
      ...day(st.index_daily, 'index_daily'),
    },
    {
      key: 'adj',
      name: '除权因子',
      note: '',
      // 除权因子和日K一起同步、一起评估深度：不足 10 年同样是「待补齐」。
      // 因子缺一段 = 那一段的复权价错 = 回测结果错，不能当展示物放行。
      ...day(st.adj_factor, 'adj_factor'),
    },
    {
      key: 'instruments',
      name: '标的列表',
      note: `已命名 ${(st.instruments?.named ?? 0).toLocaleString('zh-CN')} 只`,
      earliest: null, // 维表是一次全量快照，没有起始日期
      latest: st.instruments?.latest_as_of?.slice(0, 10) ?? null,
      partitions: null,
      symbols: st.instruments?.symbols_covered ?? null,
      files: sfx('instruments'),
      fill: st.instruments ? 100 : 0,
      warn: !st.instruments && !unknown,
      pending: !st.instruments && unknown,
    },
    {
      key: 'financials',
      name: '财务明细',
      note: st.financials ? `${Object.keys(st.financials.tables).length} 张表` : '未同步',
      earliest: null, // 财务接口只返回行数，没有日期范围
      latest: null,
      partitions: null,
      symbols: null,
      files: sfx('financials'),
      fill: st.financials ? 100 : 0,
      warn: !st.financials && !unknown,
      pending: !st.financials && unknown,
    },
  ]
}

import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, ApiError, type PipelineJob } from './api'
import { DATASET_API, planAutoSync, STAGE_TEXT, worthRetry } from './autoSync'
import { buildRows, friendlyError } from './dataRows'

/** 每个浏览器会话只自动同步一次。
 *
 *  不用 localStorage：那是「永远只补过一次」—— 用户关掉标签页再回来是新的
 *  一轮，理应重新检查。sessionStorage 正好是这个语义（标签页关闭即清空），
 *  刷新页面仍在同一会话里，不会重复触发。
 *
 *  这是唯一阻止「每次刷新都跑全市场补齐」的闸。没有它，打开数据页就等于
 *  发起一次 20 分钟起的全量同步。 */
const ONCE_KEY = 'lite.autoSync.started'

function alreadyStarted(): boolean {
  try {
    return sessionStorage.getItem(ONCE_KEY) === '1'
  } catch {
    // 隐私模式 / 存储被禁：当作已启动，宁可不自动同步也不要每刷一次重跑
    return true
  }
}

function markStarted(): void {
  try {
    sessionStorage.setItem(ONCE_KEY, '1')
  } catch {
    /* 存不了就退化成「只在本页生命周期内挡一次」，由 ref 兜底 */
  }
}

/** 后端返回 reused：已有一轮同步在跑，本次没有启动新任务。
 *
 *  这是「跳过」，不是「失败」—— 单飞机制下其余数据集也都会被复用，
 *  逐个记成失败只会刷出 8 条一样的红字。整轮直接收尾。 */
class SyncBusyError extends Error {}

const RETRY_DELAY_MS = 3_000
const MAX_RETRIES = 2

export type AutoSyncState = {
  /** 弹窗是否打开。补完/失败后仍然打开，由用户点关闭 —— 自动任务不能自己消失，
   *  否则用户回来只看到一个已经变了的表，不知道刚才发生了什么。 */
  open: boolean
  /** 当前在补的数据集（行 key）；null = 还没开始或已结束 */
  current: string | null
  /** 整轮的总进度 0-100：已完成步数 + 当前步的内部进度 */
  progress: number
  /** 一句话状态：正在补什么 / 补完了 / 失败了 */
  message: string
  /** 已失败的步骤（不阻断后续），用于结束后一次性告知 */
  failures: string[]
  /** 用户关掉弹窗；也用于「首屏加载动画」判断是否结束 */
  dismiss: () => void
}

/** 启动时自动补齐缺失的数据集。
 *
 *  纪律：
 *  - 每会话一次（sessionStorage）。没有它，打开页面 = 发起全量同步。
 *  - 只补 `warn` 的行（见 planAutoSync）。完整的数据集不重跑。
 *  - 单步失败不阻断后续：一个源不支持某个数据集不该让整轮自动同步卡死。
 *  - 后端 /api/pipeline/dataset/{ds}/run 自身有单飞：若盘后管道正在跑会复用
 *    同一个 job_id，不会并发写 parquet。 */
export function useAutoSync(enabled: boolean, statusReady = true): AutoSyncState {
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)
  const [current, setCurrent] = useState<string | null>(null)
  const [total, setTotal] = useState(0)
  const [doneCount, setDoneCount] = useState(0)
  const [message, setMessage] = useState('')
  const [failures, setFailures] = useState<string[]>([])
  /** 当前步的内部进度 0-1。直接由 waitJob 每轮写，不绕列表接口。 */
  const [stepPct, setStepPct] = useState(0)
  const startedRef = useRef(false)

  const statusQ = useQuery({
    queryKey: ['dataStatus'],
    queryFn: api.dataStatus,
    enabled,
    staleTime: 5_000,
  })

  // ── 启动判定：拿到**可信**状态后跑一次 ──
  //
  // 可信 = stats_pending 为假。后端 /api/data/status 在缓存失效且后台重算未完成
  // 时返回旧值并置 stats_pending=true —— 那是补齐**之前**的读数。拿它排计划会
  // 把已经补好的行情当成缺失, 白跑一轮全量同步 (日K 10 年 × 全市场), 并在
  // markStarted 之后锁死整个会话, 真正的缺口反而轮不到。
  useEffect(() => {
    if (!enabled || !statusQ.data || !statusReady) return
    if (startedRef.current || alreadyStarted()) {
      startedRef.current = true
      return
    }
    startedRef.current = true
    markStarted()

    const plan = planAutoSync(buildRows(statusQ.data))
    if (!plan.length) return // 已经全齐，不弹窗、不打扰
    setTotal(plan.length)
    setOpen(true)
    setMessage(`检查到 ${plan.length} 个数据集待补齐`)

    let cancelled = false
    void (async () => {
      const failed: string[] = []
      // 瞬时故障 (网络中断 / 后端重启中) 值得再试；配置类错误试多少次都一样。
      // 只有一轮自动同步的机会，放弃得太早等于让用户自己去数据页逐个点补。
      let pending = plan
      for (let attempt = 0; attempt <= MAX_RETRIES && pending.length && !cancelled; attempt++) {
        if (attempt > 0) {
          setMessage(`正在重试 ${pending.length} 个未成功的数据集`)
          await sleep(RETRY_DELAY_MS)
          if (cancelled) return
        }
        const retry: typeof plan = []
        for (let i = 0; i < pending.length; i++) {
          if (cancelled) return
          const row = pending[i]
          setCurrent(row.key)
          setMessage(attempt === 0 ? `正在补齐 ${row.name}` : `正在重试 ${row.name}`)
          setDoneCount(plan.length - pending.length + i)
          try {
            await runOne(row.key)
          } catch (e) {
            // 已有一轮同步在跑：剩下的也会被单飞复用，整轮就此收尾
            if (e instanceof SyncBusyError) {
              setMessage('已有一轮同步在进行，稍后再打开本页补齐')
              setDoneCount(plan.length)
              setCurrent(null)
              return
            }
            const msg = e instanceof ApiError ? friendlyError(e.message) : '启动失败'
            if (worthRetry(e) && attempt < MAX_RETRIES) {
              setMessage(`${row.name} 未成功，稍后重试`)
              retry.push(row)
              continue
            }
            // 一个数据集失败不能拖垮其余：继续补后面的，结束时一并说明
            failed.push(`${row.name}：${msg}`)
            setFailures([...failed])
          }
          if (cancelled) return
        }
        pending = retry
      }
      setDoneCount(plan.length)
      setCurrent(null)
      setMessage(failed.length ? `补齐结束，${failed.length} 项未成功` : '数据已补齐')
      void qc.invalidateQueries({ queryKey: ['dataStatus'] })
    })()

    return () => {
      cancelled = true
    }
    // 只在拿到第一份**可信**状态时判定一次；后续状态刷新不该重跑计划
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [enabled, statusQ.data ? 1 : 0, statusReady])

  /** 轮询到 job 终态。失败抛错，成功返回。 */
  const waitJob = useCallback(async (jobId: string) => {
    try {
      for (let n = 0; n < 3600; n++) {
        await sleep(2000)
        let job: PipelineJob
        try {
          job = await api.pipelineJob(jobId)
        } catch (e) {
          // 轮询偶发失败不该判任务失败 —— 后端还在跑
          if (e instanceof ApiError && e.status === 404) throw e
          continue
        }
        // 进度直接打这个 job 自己，不依赖列表接口的 active_id —— 任务结束
        // 那一刻列表里已经没有活跃项，靠列表反而会把进度丢回 0。
        setStepPct(Math.min(0.99, (job.progress ?? 0) / 100))
        if (job.status === 'succeeded') return
        if (job.status === 'failed') throw new ApiError(job.error || '任务失败', 0)
      }
      throw new ApiError('同步超时', 0)
    } finally {
      setStepPct(0)
    }
  }, [])

  /** 发起一个数据集的补齐并等它结束（含轮询）。 */
  const runOne = useCallback(
    async (rowKey: string) => {
      const dataset = DATASET_API[rowKey]
      if (!dataset) throw new ApiError('未知数据集', 0)

      // 财务走自有线程，不写 K 线 job 表 —— 只能轮询 financialsStatus
      if (dataset === 'financials') {
        await api.pipelineDatasetRun(dataset)
        for (let n = 0; n < 1200; n++) {
          await sleep(3000)
          const s = await api.financialsStatus()
          if (!s.syncing) return
        }
        throw new ApiError('财务同步超时', 0)
      }

      const { job_id, reused } = await api.pipelineDatasetRun(dataset)
      // 单飞复用：后端把**正在跑的那个任务**（可能是整条管道或别的数据集）
      // 的 job_id 返回给我们。等它等于等一个不相干的任务 —— 等满 800 秒后
      // 还会谎报「这个数据集补好了」。已有的那一轮同步本来就会覆盖本数据集，
      // 所以这里直接跳过并如实上报，不假装成功。
      if (reused || !job_id) throw new SyncBusyError()
      await waitJob(job_id)
    },
    [waitJob],
  )

  const dismiss = useCallback(() => setOpen(false), [])

  const progress = total ? Math.round(((doneCount + stepPct) / total) * 100) : 0

  return { open, current, progress: Math.min(100, progress), message, failures, dismiss }
}

function sleep(ms: number) {
  return new Promise((r) => setTimeout(r, ms))
}

export { STAGE_TEXT }

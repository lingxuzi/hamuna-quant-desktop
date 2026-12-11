import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { TopBar } from '../components/TopBar'
import { Loading } from '../components/Loading'
import { SyncDialog } from '../components/SyncDialog'
import { api, ApiError, type PipelineJob } from '../lib/api'
import { int } from '../lib/format'
import {
  buildRows,
  mb,
  fmtDuration,
  fmtTime,
  friendlyError,
  integrityLabel,
  integrityTone,
  rowsOfStage,
} from '../lib/dataRows'
import { datasetOf, STAGE_TEXT } from '../lib/autoSync'
import { useAutoSync } from '../lib/useAutoSync'

/**
 * 数据页 —— 本机已有什么、正在拉什么、能立刻做什么。
 *
 * 数据全部来自真实端点：
 *   /api/data/status          覆盖率与存储
 *   /api/data/integrity       上次自检报告
 *   /api/pipeline/jobs*       盘后管道 / 自检 / 修补共用的任务表
 *
 * 没有「P2P 拉取」表单：后端目前只有做种端点（/api/node/files，别人从我拉），
 * 没有「发起拉取 → 轮询进度」的对外 API。这里只展示管道任务，不构造假进度。
 * 对等拉取属于 P2P 那条线，端点落地后再接。
 */

const STATUS_TEXT: Record<PipelineJob['status'], string> = {
  pending: '排队中',
  running: '进行中',
  succeeded: '已完成',
  failed: '失败',
}

export function DataPage() {
  const qc = useQueryClient()
  const [error, setError] = useState('')
  const statusQ = useQuery({
    queryKey: ['dataStatus'],
    queryFn: api.dataStatus,
    // stats_pending = 后端缓存已失效、后台线程正在重算。这一发拿到的是**旧值**,
    // 只重取一次看到的还是补之前的数据, 用户以为没补上。跟到 pending 消失为止
    // (v2 Data.tsx 同口径)。
    refetchInterval: (q) => (q.state.data?.stats_pending ? 2_000 : false),
    staleTime: 30_000,
  })

  // 启动时自动补齐缺失的数据集，进度走弹窗。每会话一次（见 useAutoSync）。
  // statusReady 传 stats_pending 的取反 —— 缓存在后台重算时拿到的是补齐前的
  // 旧读数，按它排计划会把已补好的行情当成缺失、白跑一轮全量同步。
  const auto = useAutoSync(true, !statusQ.data?.stats_pending)
  const integrityQ = useQuery({
    queryKey: ['dataIntegrity'],
    queryFn: api.dataIntegrity,
    staleTime: 60_000,
  })
  const jobsQ = useQuery({
    queryKey: ['pipelineJobs'],
    queryFn: api.pipelineJobs,
    // 有活跃任务时 3s 一次；空闲 30s 一次（顺带把别的客户端触发的任务捞回来）
    refetchInterval: (q) => (q.state.data?.active_id ? 3_000 : 30_000),
  })

  // 进度不单独轮询单个 job：列表接口已经带全字段，且只开一个 3s 轮询即可
  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ['pipelineJobs'] })
  }

  // 有任务从运行态结束 → 覆盖率和自检报告都变了。只盯 active_id 由有到无这一次翻转，
  // 任务结束的瞬间拉一次，不是每个轮询都重拉（那会让扫描刚结束时报告还是旧的）。
  const prevActive = useRef<string | null | undefined>(undefined)
  useEffect(() => {
    const cur = jobsQ.data?.active_id ?? null
    const prev = prevActive.current
    prevActive.current = cur
    if (prev && !cur) {
      void qc.invalidateQueries({ queryKey: ['dataStatus'] })
      void qc.invalidateQueries({ queryKey: ['dataIntegrity'] })
    }
  }, [jobsQ.data, qc])

  const onJobResult = () => {
    setError('')
    refresh()
  }
  const onJobError = (e: unknown) =>
    setError(e instanceof ApiError ? e.message : '任务启动失败')

  const runPipeline = useMutation({
    mutationFn: api.pipelineRun,
    onSuccess: onJobResult,
    onError: onJobError,
  })
  const scan = useMutation({
    mutationFn: api.dataIntegrityScan,
    onSuccess: onJobResult,
    onError: onJobError,
  })
  const repair = useMutation({
    mutationFn: api.dataIntegrityRepair,
    onSuccess: onJobResult,
    onError: onJobError,
  })
  // 按单个数据集补齐：进度进同一张 job 表（财务例外，见下）
  const [filling, setFilling] = useState<string | null>(null)
  const fill = useMutation({
    mutationFn: (dataset: string) => api.pipelineDatasetRun(dataset),
    onSuccess: (_r, dataset) => {
      if (dataset === 'financials') {
        // 财务同步不写 K 线 job 表，轮询 /status 的 syncing 直到结束再刷状态
        pollFinancialsDone()
      } else {
        refresh()
      }
      setError('')
    },
    onError: (e) => {
      setError(e instanceof ApiError ? e.message : '补齐启动失败')
      setFilling(null)
    },
  })
  const pollFinancialsDone = () => {
    const tick = async () => {
      try {
        const s = await api.financialsStatus()
        if (s.syncing) return void window.setTimeout(tick, 3000)
      } catch {
        /* 轮询失败就不再纠缠，用户可手动刷新 */
      }
      setFilling(null)
      void qc.invalidateQueries({ queryKey: ['dataStatus'] })
      void qc.invalidateQueries({ queryKey: ['pipelineJobs'] })
    }
    window.setTimeout(tick, 2000)
  }
  const startFill = (rowKey: string) => {
    // 行 key → 数据集 id 只在这里映射一次 (以前调用方也映射了一遍, 除权因子
    // 'adj' → 'adj_factor' 再查一次就成 undefined, 后端报「未知数据集: undefined」)
    let dataset: string
    try {
      dataset = datasetOf(rowKey)
    } catch {
      setError('这一行没有对应的补齐接口')
      return
    }
    setFilling(rowKey)
    fill.mutate(dataset)
  }
  const cancel = useMutation({
    mutationFn: api.pipelineCancel,
    onSuccess: refresh,
    onError: (e) => setError(e instanceof ApiError ? e.message : '取消失败'),
  })

  const st = statusQ.data
  const rows = useMemo(() => (st ? buildRows(st) : []), [st])
  const totalFiles = useMemo(
    () =>
      Object.entries(st?.storage ?? {}).reduce(
        (n, [k, v]) => (k.endsWith('_files') ? n + (v as number) : n),
        0,
      ),
    [st],
  )

  const jobs = jobsQ.data?.jobs ?? []
  const active = jobs.find((j) => j.status === 'running' || j.status === 'pending')

  // 任务在跑时, 行状态跟着 job.stage 走 —— 否则「补齐中」只出现在按钮上,
  // 表格里的行还写着「待补齐」, 两处互相打架, 用户不知道到底在不在跑。
  // done 要自己攒: 后端只报当前阶段, 走过的阶段不会留在 job 上。
  const activeRows = useMemo(
    () => new Set(active ? rowsOfStage(active.stage) : []),
    [active?.stage],
  )
  const [doneRows, setDoneRows] = useState<Set<string>>(new Set())
  const prevJobStage = useRef<string | null>(null)
  useEffect(() => {
    if (!active) {
      setDoneRows(new Set())
      prevJobStage.current = null
      return
    }
    const stage = active.stage
    if (stage === prevJobStage.current) return
    const left = rowsOfStage(prevJobStage.current)
    if (left.length) setDoneRows((s) => new Set([...s, ...left]))
    prevJobStage.current = stage
  }, [active?.stage, active?.id])

  // 任务跑完（active 由有到无）时清掉「补齐中…」。之前只有财务分支会清,
  // 走 job 表的那些数据集成功后按钮永远停在「补齐中…」, 直到用户手动刷新。
  useEffect(() => {
    if (!active) setFilling(null)
  }, [active?.id])

  const report = integrityQ.data?.report
  const busy = runPipeline.isPending || scan.isPending || repair.isPending
  // 最近一次同步的结局决定页脚说什么。之前页脚只看 active，同步失败后仍写
  // 「数据就绪」，而顶部胶囊和数据表都在说缺数据 —— 三处状态互相打架。
  const lastJob = jobs[0]
  const lastFailed = !active && lastJob?.status === 'failed'
  const missing = rows.filter((r) => r.warn)

  return (
    <div className="terminal">
      <TopBar />
      <SyncDialog state={auto} />
      <main className="data-grid">
        <section className="data-main">
          {/* 只把已有数据的指标做成卡；缺的收成一行，不拿 4 张卡里 2 张写「—」 */}
          <div className="cov-strip">
            {rows
              .filter((r) => !r.warn && !r.pending)
              .map((r) => (
                <div key={r.key} className="cov">
                  <span>{r.name}</span>
                  <b className="num">{r.latest ?? '—'}</b>
                  <i>
                    {/* 数据集有分区但标的计数为 0（分钟K 未记标的数）时，
                        写「0 只标的」等于告诉用户这份数据是空的 —— 改说覆盖广度 */}
                    {r.partitions
                      ? `覆盖 ${r.partitions} 个交易日`
                      : r.symbols
                        ? `${r.symbols.toLocaleString('zh-CN')} 只标的`
                        : r.note}
                  </i>
                  <div className="cover-bar" style={{ '--w': `${r.fill}%` } as React.CSSProperties}>
                    <i />
                  </div>
                </div>
              ))}
            {!rows.length && <Loading text="读取数据状态…" />}
            {/* 首屏统计还没算完：先说清楚在算，不要把「还不知道」写成「待补齐」 */}
            {st?.stats_pending && (
              <div className="cov cov-pending">
                <span className="pulse">正在统计本机数据…</span>
                <b className="num">首次启动需要扫描全部数据文件</b>
              </div>
            )}
            {missing.length > 0 && (
              <div className="cov cov-missing">
                <span>{missing.length} 个数据集待补齐</span>
                <b className="num">{missing.map((r) => r.name).join(' · ')}</b>
              </div>
            )}
          </div>

          <div className="sc-bar">
            <span>
              本机存储 <b className="num accent">{mb(st?.storage?.total_size_mb)}</b>{' '}
              <span className="dim">· {int(totalFiles)} 个数据文件</span>
            </span>
            <div className="spacer" />
            <button
              className="btn sm"
              disabled={busy}
              onClick={() => scan.mutate({ lookback_days: 30 })}
            >
              {scan.isPending ? '启动中…' : '校验完整性'}
            </button>
            {/* 同步是这一页主动作：主色填充，与「校验」区分主次 */}
            <button
              className="btn sm primary"
              disabled={runPipeline.isPending}
              onClick={() => runPipeline.mutate()}
            >
              {runPipeline.isPending ? '启动中…' : '同步盘后数据'}
            </button>
          </div>

          {/* 任务在跑: 阶段文字 + 进度条。之前只有行内一个百分比, 用户看不出
              「现在卡在哪一步」—— 日K 与除权因子都可能跑十几分钟。 */}
          {active && (
            <div className="job-strip">
              <span className="pulse">同步中</span>
              <b>{STAGE_TEXT[active.stage ?? ''] ?? active.stage ?? '处理中'}</b>
              <div className="job-strip-bar">
                <i style={{ width: `${Math.min(100, active.progress ?? 0)}%` }} />
              </div>
              <span className="num dim">{Math.round(active.progress ?? 0)}%</span>
              <div className="spacer" />
              <button className="link-btn" onClick={() => cancel.mutate(active.id)}>
                取消
              </button>
            </div>
          )}

          {error && <div className="banner">{error}</div>}
          {/* 同步失败要在首屏就看见 —— 之前它只在右侧任务栏，1024/720 被推出屏幕 */}
          {lastFailed && !error && (
            <div className="banner">
              {friendlyError(lastJob.error) ?? '上次同步失败'}
            </div>
          )}

          {report && (
            <div className="sc-bar">
              <span className={'pill ' + integrityTone(report.status)}>
                {integrityLabel(report)}
              </span>
              <span className="dim num">自检 {fmtTime(report.checked_at)}</span>
              {report.repairable_count > 0 && (
                <span className="dim">· {report.repairable_count} 处可自动修补</span>
              )}
              <div className="spacer" />
              {report.repairable_count > 0 && (
                <button
                  className="btn sm"
                  disabled={busy}
                  onClick={() => repair.mutate(report.id)}
                >
                  修补
                </button>
              )}
            </div>
          )}

          <div className="picks-area">
            <div className="picks-scroll">
              <table>
                <thead>
                  <tr>
                    <th style={{ width: 130 }}>数据集</th>
                    <th style={{ width: 96 }}>起始日期</th>
                    <th style={{ width: 96 }}>最新日期</th>
                    <th className="r" style={{ width: 70 }}>交易日</th>
                    <th className="r" style={{ width: 70 }}>标的</th>
                    <th className="r" style={{ width: 76 }}>文件</th>
                    <th style={{ width: 96 }}>状态</th>
                    <th>说明</th>
                    <th style={{ width: 64 }} />
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r) => (
                    <tr key={r.key}>
                      <td>{r.name}</td>
                      <td className="num">{r.earliest ?? '—'}</td>
                      <td className="num">{r.latest ?? '—'}</td>
                      <td className="r num">{r.partitions ?? '—'}</td>
                      <td className="r num">{r.symbols ?? '—'}</td>
                      <td className="r num">{r.files ?? '—'}</td>
                      <td>
                        {activeRows.has(r.key) ? (
                          <span className="row-state">
                            <span className="pill info pulse">同步中</span>
                            <span className="stage-text">
                              {STAGE_TEXT[active?.stage ?? ''] ?? active?.stage ?? ''}
                            </span>
                            <i className="row-progress">
                              <i style={{ width: `${Math.min(100, active?.progress ?? 0)}%` }} />
                            </i>
                          </span>
                        ) : doneRows.has(r.key) ? (
                          <span className="pill ok">已完成</span>
                        ) : r.pending ? (
                          <span className="pill info pulse">检查中</span>
                        ) : (
                          <span className={'pill ' + (r.warn ? 'warn' : 'ok')}>
                            {r.warn ? '待补齐' : '完整'}
                          </span>
                        )}
                      </td>
                      <td className="dim">{r.note}</td>
                      <td>
                        {/* 只给缺数据的行放补齐按钮 —— 完整行没有可做的事，
                            每行都挂一个按钮只是噪声。整条管道在页头，这里补单份。 */}
                        {r.warn && (
                          <button
                            className="link-btn"
                            // 按钮态由任务阶段推, 不只看本地 filling: 刷新页面或
                            // 别的客户端触发的同步也要让这里跟着变成「补齐中」。
                            disabled={busy || filling !== null || activeRows.has(r.key)}
                            onClick={() => startFill(r.key)}
                          >
                            {filling === r.key || activeRows.has(r.key) ? '补齐中…' : '补齐'}
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                  {/* 第一次读状态时表格还没有行：空表写「暂无数据」是错的 ——
                      那是「真的没有」的意思，而此刻只是还没读到。骨架行让它
                      和「加载完成但确实为空」一眼可分。 */}
                  {statusQ.isPending &&
                    Array.from({ length: 5 }, (_, i) => (
                      <tr key={`sk-${i}`} className="skeleton-row" aria-hidden="true">
                        <td><span className="skeleton-bar" style={{ width: `${52 + (i % 3) * 12}px` }} /></td>
                        <td><span className="skeleton-bar" style={{ width: '62px' }} /></td>
                        <td><span className="skeleton-bar" style={{ width: '62px' }} /></td>
                        <td className="r"><span className="skeleton-bar" style={{ width: '28px' }} /></td>
                        <td className="r"><span className="skeleton-bar" style={{ width: '34px' }} /></td>
                        <td className="r"><span className="skeleton-bar" style={{ width: '28px' }} /></td>
                        <td><span className="skeleton-bar" style={{ width: '44px' }} /></td>
                        <td><span className="skeleton-bar" style={{ width: `${80 + (i % 4) * 20}px` }} /></td>
                        <td />
                      </tr>
                    ))}
                  {!rows.length && !statusQ.isPending && (
                    <tr>
                      <td className="dim" colSpan={9}>
                        暂无数据
                      </td>
                    </tr>
                  )}
                </tbody>
              </table>
            </div>
            <div className="picks-foot num dim">
              {rows.length} 个数据集
              {st?.checked_at ? ` · 统计于 ${fmtTime(st.checked_at, false)}` : ''}
              {lastJob?.duration_s != null && !active ? ` · 上次同步 ${fmtDuration(lastJob.duration_s)}` : ''}
            </div>
          </div>
        </section>

        <aside className="data-side">
          <div className="pane-head">
            <span>同步任务</span>
            <div className="row">
              <span className="num dim">{jobs.length}</span>
              {/* 刷新挪进任务栏标题：底部独立一条「刷新」栏占 45px，只干这一件事，
                  窄屏还要从任务列表里再挤出一块高度 */}
              <button
                className="link-btn"
                onClick={refresh}
                disabled={jobsQ.isFetching}
              >
                {jobsQ.isFetching ? '刷新中…' : '刷新'}
              </button>
            </div>
          </div>

          <div className="task-list">
            {active && (
              <div className="task">
                <div className="task-top">
                  <b>{STAGE_TEXT[active.stage] ?? active.stage}</b>
                  <span className="dim num">#{active.id}</span>
                  <span className="pct">{active.progress}%</span>
                </div>
                <div
                  className="track running"
                  style={{ '--w': `${active.progress}%` } as React.CSSProperties}
                >
                  <i />
                </div>
                <div className="task-foot">
                  <span>{STATUS_TEXT[active.status]}</span>
                  <span className="spacer" />
                  <button className="link-btn" onClick={() => cancel.mutate(active.id)}>
                    取消
                  </button>
                </div>
              </div>
            )}

            {jobs
              .filter((j) => j.id !== active?.id)
              .slice(0, 6)
              .map((j) => (
                <div key={j.id} className={'task done' + (j.status === 'failed' ? ' failed' : '')}>
                  <div className="task-top">
                    <b>{STAGE_TEXT[j.stage] ?? j.stage}</b>
                    <span className="dim num">#{j.id}</span>
                    <span className={'pct ' + (j.status === 'failed' ? 'err' : '')}>
                      {j.status === 'succeeded' ? '100%' : j.status === 'failed' ? '失败' : `${j.progress}%`}
                    </span>
                  </div>
                  <div
                    className='track'
                    style={{ '--w': `${j.status === 'succeeded' ? 100 : j.progress}%` } as React.CSSProperties}
                  >
                    <i />
                  </div>
                  <div className="task-foot">
                    <span className="task-msg">
                      {j.status === 'failed' ? friendlyError(j.error) : STATUS_TEXT[j.status]}
                    </span>
                    <span className="spacer" />
                    <span>{j.duration_s != null ? fmtDuration(j.duration_s) : ''}</span>
                  </div>
                </div>
              ))}

            {jobsQ.isPending ? (
              <Loading text="读取任务记录…" />
            ) : (
              !jobs.length && <div className="pane-empty">还没有任务记录</div>
            )}
          </div>
        </aside>
      </main>

      <footer className="statusbar">
        <span className={active || st?.stats_pending ? 'busy' : lastFailed ? 'err' : 'ok'}>
          {active
            ? '● 同步中'
            : st?.stats_pending
              ? '● 正在检查数据'
              : lastFailed
                ? '● 上次同步失败'
                : '● 数据就绪'}
        </span>
        <span>
          {st?.last_pipeline_run
            ? `上次盘后同步 ${fmtTime(st.last_pipeline_run)}`
            : '尚无盘后同步记录'}
        </span>
        <div className="spacer" />
        {st?.next_pipeline_run && (
          <span>下次自动同步 {fmtTime(st.next_pipeline_run)}</span>
        )}
      </footer>
    </div>
  )
}

/** 后端 stage 是英文标识，页面给中文 —— 认的是任务类型，不是内部代号。
 *  表在 lib/autoSync.ts，自动补齐弹窗与任务列表共用同一份。 */



import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { Dna, Activity } from 'lucide-react'
import { api, type AutoScreening, type MiningResult, type MiningRun } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { tryReconnectMining, useMiningTask } from '@/lib/miningTask'
import { useChartTheme } from '@/lib/theme'
import { PageHeader } from '@/components/PageHeader'
import { Chip, Note } from '@/components/Toolbar'
import { EmptyState } from '@/components/EmptyState'
import { ErrorState } from '@/components/ErrorState'
import { selectCls } from '@/components/controls'
import { cn } from '@/lib/cn'
import {
  CandidateBoard,
  FoldLedger,
  Funnel,
  GenePool,
  LAB_ICONS,
  SectionTitle,
} from '@/components/mining/LabPanels'
import { MiningOosChart } from '@/pages/backtest/charts/MiningOosChart'

/**
 * 策略实验室 — 只读观察一次挖掘的全过程。
 *
 * 数据全部来自既有契约: 实时进度吃 useMiningTask() 的 SSE 快照, 结果吃
 * QK.miningResult 的工件投影。页面不启动任务、不改契约, 也不复用
 * marketAwareStore (那是单轮弹窗控制器, 会抢占全局 miningTask 单例)。
 */

const PHASES = [
  { key: 'screening', label: '因子筛选' },
  { key: 'panel', label: '面板加载' },
  { key: 'matrix', label: '撮合矩阵' },
  { key: 'search', label: '嵌套搜索' },
  { key: 'artifacts', label: '结果落盘' },
] as const

const TERMINAL_OK = new Set(['succeeded', 'succeeded_with_budget_exhausted'])

function bytes(value: number | null | undefined) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  if (value >= 1024 ** 3) return `${(value / 1024 ** 3).toFixed(2)} GB`
  if (value >= 1024 ** 2) return `${(value / 1024 ** 2).toFixed(1)} MB`
  if (value >= 1024) return `${(value / 1024).toFixed(1)} KB`
  return `${value} B`
}

function ms(value: number | null | undefined) {
  if (typeof value !== 'number' || !Number.isFinite(value)) return '—'
  return value >= 1000 ? `${(value / 1000).toFixed(1)}s` : `${value.toFixed(0)}ms`
}

function statusLabel(status: string | undefined) {
  switch (status) {
    case 'queued': return '排队中'
    case 'running': return '运行中'
    case 'cancelling': return '取消中'
    case 'succeeded': return '已完成'
    case 'succeeded_with_budget_exhausted': return '完成（预算耗尽）'
    case 'failed': return '失败'
    case 'cancelled': return '已取消'
    case 'interrupted': return '已中断'
    case 'skipped_prerequisite': return '前置未满足'
    default: return '—'
  }
}

export function StrategyLab() {
  const task = useMiningTask()
  const runs = useQuery({ queryKey: QK.miningRuns, queryFn: api.miningRuns, staleTime: 15_000 })

  // 直接打开本页时 store 还是空的: 接回在跑的那一轮 (幂等, 工作台也调同一函数)。
  useEffect(() => { tryReconnectMining() }, [])
  const [pickedId, setPickedId] = useState<string | null>(null)

  // 有任务在跑时固定看实时那一轮 —— 实时进度只在跑的时候有价值;
  // 跑完了再回到手选/最近一轮。
  const runId = task.isPending && task.runId
    ? task.runId
    : pickedId ?? task.runId ?? runs.data?.items[0]?.run_id ?? null
  const isLive = Boolean(task.runId && task.runId === runId)
  const liveResult = isLive ? task.result : null
  const livePending = isLive && task.isPending

  const detail = useQuery<MiningResult>({
    queryKey: QK.miningResult(runId ?? ''),
    // 运行中的结果还没落盘, 别拿 404 去换一个空结果。
    enabled: Boolean(runId) && !liveResult && !livePending,
    staleTime: 60_000,
    retry: false,
  })

  const result: MiningResult | null = liveResult ?? detail.data ?? null
  const run: MiningRun | null = (isLive ? task.run : null)
    ?? runs.data?.items.find(item => item.run_id === runId)
    ?? null
  const progress = (isLive ? task.progress ?? task.run?.progress : null) ?? run?.progress ?? null
  const error = isLive ? task.error : detail.error ? String((detail.error as Error).message) : null

  const auto: AutoScreening | null = run?.request?.auto_screening ?? null

  return (
    <div>
      <PageHeader
        seal="验"
        title="策略实验室"
        subtitle="挖掘全过程"
        titleExtra={
          <>
            {runId && <Chip>{statusLabel(run?.status)}</Chip>}
            {run && <Note>{run.request?.budget_profile ?? '—'} 档 · {run.data_as_of ?? '数据未标注'}</Note>}
            {isLive && <Chip tone="warn">进行中</Chip>}
          </>
        }
        right={
          <div className="flex items-center gap-1.5">
            <select
              className={cn(selectCls('md'), 'w-[17rem] max-w-full')}
              value={runId ?? ''}
              disabled={!runs.data?.items.length}
              onChange={event => setPickedId(event.target.value)}
              aria-label="选择挖掘记录"
            >
              {(runs.data?.items ?? []).map(item => (
                <option key={item.run_id} value={item.run_id}>
                  {item.run_id} · {statusLabel(item.status)}
                </option>
              ))}
              {!runs.data?.items.length && <option value="">暂无记录</option>}
            </select>
          </div>
        }
      />

      {!runId ? (
        <EmptyState
          eyebrow="NO RUN"
          title="还没有挖掘记录"
          hint="在回测工作台启动一次挖掘后，这里会展开筛选、搜索与逐折证据的完整过程。"
          action={<Link className="ctl ctl-md ctl-btn" to="/backtest">去回测工作台</Link>}
        />
      ) : error ? (
        <ErrorState title="结果读取失败" hint={error} />
      ) : (
        <div className="space-y-0">
          <section className="grid grid-cols-1 border-b border-border lg:grid-cols-[18rem_minmax(0,1fr)]">
            <div className="border-b border-border px-4 py-4 lg:border-b-0 lg:border-r">
              <ProgressRing
                percent={progress?.percent}
                done={progress?.done}
                total={progress?.total}
                finished={TERMINAL_OK.has(run?.status ?? '')}
              />
              <div className="mt-3 min-w-0 text-center text-[11px] text-secondary">
                {progress?.label ?? (TERMINAL_OK.has(run?.status ?? '') ? '搜索已结束' : '等待进度')}
              </div>
              <div className="mt-1 text-center font-mono text-[10px] text-muted">{ms(progress?.elapsed_ms)}</div>
            </div>
            <div className="px-4 py-4">
              <StageRail phase={progress?.phase} finished={TERMINAL_OK.has(run?.status ?? '')} auto={Boolean(auto || run?.request?.auto)} />
              <div className="mt-4 grid grid-cols-2 gap-px border border-border bg-border sm:grid-cols-3 lg:grid-cols-6">
                {[
                  ['因子数', result?.summary.factor_count ?? '—'],
                  ['入选因子', result?.summary.selected_factor_count ?? '—'],
                  ['候选结构', result?.summary.candidate_count ?? '—'],
                  ['有效折', result?.summary.valid_fold_count ?? '—'],
                  ['跳过折', result?.summary.skipped_fold_count ?? '—'],
                  ['峰值内存', bytes(result?.summary.peak_rss_bytes)],
                ].map(([label, value]) => (
                  <div key={String(label)} className="bg-surface px-3 py-2">
                    <div className="text-[9px] text-muted">{label}</div>
                    <div className="mt-1 font-mono text-[12px] font-semibold text-foreground">{String(value)}</div>
                  </div>
                ))}
              </div>
              {result?.summary.budget_exhausted && (
                <div className="mt-2 rounded-btn border border-warning/30 bg-warning/5 px-2 py-1.5 text-[10px] leading-4 text-warning">
                  预算耗尽：本轮在探索额度到顶时收尾，候选结构未必是全局最优。
                </div>
              )}
            </div>
          </section>

          <section className="grid grid-cols-1 border-b border-border xl:grid-cols-[minmax(0,1fr)_20rem]">
            <div className="min-w-0 border-b border-border xl:border-b-0 xl:border-r">
              <SectionTitle icon={Activity} title="逐折适应度" note="样本外收益与夏普，逐折独立评估" />
              {result?.folds?.length ? (
                <MiningOosChart
                  folds={result.folds.map(fold => ({
                    fold: fold.fold,
                    label: fold.label || `Fold ${fold.fold}`,
                    return: fold.total_return,
                    sharpe: fold.sharpe,
                    skipped: fold.skipped,
                    reason: fold.reason || undefined,
                  }))}
                />
              ) : (
                <div className="px-4 py-8 text-[11px] text-muted">暂无逐折结果。</div>
              )}
            </div>
            <div className="min-w-0">
              <SectionTitle icon={LAB_ICONS.funnel} title="选择漏斗" note="从因子全集到过门槛候选" />
              <Funnel auto={auto} result={result} />
            </div>
          </section>

          <section className="grid grid-cols-1 border-b border-border xl:grid-cols-[22rem_minmax(0,1fr)]">
            <div className="min-w-0 border-b border-border xl:border-b-0 xl:border-r">
              <SectionTitle icon={Dna} title="基因池" note="因子的 IC / IR 与入选状态" />
              <GenePool result={result} />
            </div>
            <div className="min-w-0">
              <SectionTitle icon={LAB_ICONS.candidates} title="候选结构" note="束搜索与遗传搜索同池竞争，按样本外证据排序" />
              <CandidateBoard candidates={result?.candidates ?? []} />
            </div>
          </section>

          <section className="border-b border-border">
            <SectionTitle icon={Activity} title="逐折证据" note="训练窗 / 测试窗 / 入选因子 / 跳过原因" />
            <FoldLedger result={result} />
          </section>
        </div>
      )}
    </div>
  )
}

/** 环形进度: 纯 SVG, 不引图表库 —— 它只表达一个百分比, 没有第二维数据。 */
function ProgressRing({ percent, done, total, finished }: {
  percent?: number
  done?: number
  total?: number
  finished: boolean
}) {
  const ct = useChartTheme()
  const ratio = finished
    ? 1
    : typeof percent === 'number' && Number.isFinite(percent)
      ? Math.min(1, Math.max(0, percent / 100))
      : typeof done === 'number' && typeof total === 'number' && total > 0
        ? Math.min(1, done / total)
        : 0
  const radius = 52
  const circumference = 2 * Math.PI * radius

  return (
    <div className="relative mx-auto h-[132px] w-[132px]">
      <svg viewBox="0 0 132 132" className="h-full w-full -rotate-90">
        <circle cx="66" cy="66" r={radius} fill="none" stroke={ct.grid} strokeWidth="6" />
        <circle
          cx="66"
          cy="66"
          r={radius}
          fill="none"
          stroke={ct.accent}
          strokeWidth="6"
          strokeLinecap="round"
          strokeDasharray={`${circumference * ratio} ${circumference}`}
          style={{ transition: 'stroke-dasharray 400ms ease' }}
        />
      </svg>
      <div className="absolute inset-0 flex flex-col items-center justify-center">
        <span className="font-mono text-[22px] font-semibold leading-none text-foreground">
          {(ratio * 100).toFixed(0)}
          <span className="ml-0.5 text-[11px] text-muted">%</span>
        </span>
        {typeof done === 'number' && typeof total === 'number' && total > 0 && (
          <span className="mt-1 font-mono text-[10px] text-muted">{done}/{total}</span>
        )}
      </div>
    </div>
  )
}

/** 阶段轨道: 当前 phase 之前的都算过, 之后的算未到。 */
function StageRail({ phase, finished, auto }: { phase?: string; finished: boolean; auto: boolean }) {
  const phases = PHASES.filter(item => item.key !== 'screening' || auto)
  const currentIndex = phases.findIndex(item => item.key === phase)

  return (
    <ol className="flex flex-wrap items-center gap-x-2 gap-y-2">
      {phases.map((item, index) => {
        const done = finished || (currentIndex >= 0 && index < currentIndex)
        const active = !finished && index === currentIndex
        return (
          <li key={item.key} className="flex items-center gap-2">
            <span
              className={cn(
                'inline-flex h-[22px] items-center rounded-btn border px-2 text-[11px] transition-colors',
                done && 'border-accent/40 bg-accent/10 text-accent',
                active && 'border-accent bg-accent text-on-solid',
                !done && !active && 'border-border text-muted',
              )}
            >
              {item.label}
            </span>
            {index < phases.length - 1 && <span className="h-px w-4 bg-border" />}
          </li>
        )
      })}
    </ol>
  )
}

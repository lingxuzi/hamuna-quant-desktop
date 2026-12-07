/**
 * 挖掘过程面板 — 漏斗 / 候选结构 / 逐折证据。
 *
 * 放核心组件目录而不是扩展目录: 策略实验室页 (扩展) 和市场感知弹窗 (核心) 都要用,
 * 核心组件反向 import 扩展目录会让「删目录即卸载」失效。
 *
 * 全部吃 `MiningResult` 与 `AutoScreening` 的真实字段, 缺哪级就不画哪级, 不补 0 造形。
 */
import { Filter, Layers, Activity, type LucideIcon } from 'lucide-react'
import type { AutoScreening, MiningCandidateRow, MiningResult } from '@/lib/api'
import { cn } from '@/lib/cn'
import { fmtCoeff, fmtPct } from '@/lib/format'

export function num(value: number | null | undefined, digits = 2) {
  return typeof value === 'number' && Number.isFinite(value) ? value.toFixed(digits) : '—'
}

export function SectionTitle({ icon: Icon, title, note }: { icon: LucideIcon; title: string; note: string }) {
  return (
    <div className="flex items-center gap-2 border-b border-border px-3 py-2">
      <Icon className="h-[13px] w-[13px] shrink-0 text-muted" strokeWidth={1.5} />
      <h2 className="shrink-0 text-[12px] font-semibold text-foreground">{title}</h2>
      <span className="min-w-0 truncate text-[10px] text-muted">{note}</span>
    </div>
  )
}

/** 漏斗: 手动挖掘没有 L1 筛选摘要, 只画候选之后的几级。 */
export function Funnel({ auto, result }: { auto: AutoScreening | null; result: MiningResult | null }) {
  const steps: { label: string; value: number | null; hint?: string }[] = []
  if (auto) {
    steps.push({ label: '因子全集', value: auto.n_total })
    steps.push({ label: '过统计门槛', value: auto.n_qualified })
    steps.push({ label: '进入搜索的池', value: auto.pool.length, hint: auto.pool_truncated ? '已截断' : undefined })
  }
  steps.push({ label: '入选因子', value: result?.summary.selected_factor_count ?? null })
  steps.push({ label: '候选结构', value: result?.summary.candidate_count ?? null })
  steps.push({
    label: '过晋级门槛',
    value: result ? result.candidates.filter(item => item.gate?.qualified).length : null,
  })

  const max = Math.max(1, ...steps.map(step => step.value ?? 0))

  return (
    <div className="space-y-2 px-3 py-3">
      {steps.map(step => (
        <div key={step.label}>
          <div className="flex items-baseline justify-between gap-2 text-[11px]">
            <span className="min-w-0 truncate text-secondary">{step.label}</span>
            <span className="shrink-0 font-mono text-[12px] font-semibold text-foreground">
              {step.value ?? '—'}
              {step.hint && <span className="ml-1 text-[9px] font-normal text-warning">{step.hint}</span>}
            </span>
          </div>
          <div className="mt-1 h-[6px] overflow-hidden rounded-full bg-elevated">
            <div
              className="h-full rounded-full bg-accent transition-[width] duration-500"
              style={{ width: `${Math.max(step.value ? 2 : 0, ((step.value ?? 0) / max) * 100)}%` }}
            />
          </div>
        </div>
      ))}
      {!auto && (
        <p className="pt-1 text-[10px] leading-4 text-muted">手动挖掘没有前置筛选阶段，漏斗从入选因子开始。</p>
      )}
    </div>
  )
}

export function GenePool({ result }: { result: MiningResult | null }) {
  const rows = result?.factors ?? []
  if (!rows.length) return <div className="px-3 py-6 text-[11px] text-muted">暂无因子评估。</div>
  return (
    <div className="max-h-[20rem] overflow-y-auto">
      <div className="sticky top-0 grid grid-cols-[minmax(0,1fr)_58px_58px_40px] gap-2 border-b border-border bg-surface px-3 py-1.5 text-[9px] text-muted">
        <span>因子</span>
        <span className="text-right">IC</span>
        <span className="text-right">IR</span>
        <span className="text-right">入选</span>
      </div>
      {rows.map(row => (
        <div
          key={row.factor_name}
          className="grid grid-cols-[minmax(0,1fr)_58px_58px_40px] items-center gap-2 border-b border-border/60 px-3 py-1.5 text-[11px]"
        >
          <span
            className="min-w-0 truncate text-foreground"
            title={`${row.label || row.factor_name} · 方向 ${row.direction > 0 ? '正向' : '反向'}`}
          >
            {row.label || row.factor_name}
          </span>
          <span className="text-right font-mono text-[10px] text-secondary">{fmtCoeff(row.ic_mean)}</span>
          <span className="text-right font-mono text-[10px] text-secondary">{fmtCoeff(row.ir, 2)}</span>
          <span className={cn('text-right font-mono text-[10px]', row.selected ? 'text-accent' : 'text-muted')}>
            {row.selected ? '●' : '○'}
          </span>
        </div>
      ))}
    </div>
  )
}

const SELECTOR_LABEL: Record<string, string> = { beam: '束搜索', ga: '遗传' }

export function CandidateBoard({ candidates }: { candidates: MiningCandidateRow[] }) {
  if (!candidates.length) {
    return (
      <div className="px-3 py-6 text-[11px] leading-5 text-muted">
        本轮没有产出候选结构。常见原因：因子池太小或组合搜索额度不足。
      </div>
    )
  }
  return (
    <div className="max-h-[20rem] overflow-y-auto">
      <div className="sticky top-0 grid grid-cols-[minmax(0,1fr)_56px_56px_52px_40px] gap-2 border-b border-border bg-surface px-3 py-1.5 text-[9px] text-muted">
        <span>结构</span>
        <span className="text-right">综合分</span>
        <span className="text-right">夏普</span>
        <span className="text-right">来源</span>
        <span className="text-right">门槛</span>
      </div>
      {candidates.map(candidate => (
        <div
          key={candidate.signature}
          className="grid grid-cols-[minmax(0,1fr)_56px_56px_52px_40px] items-center gap-2 border-b border-border/60 px-3 py-1.5 text-[11px]"
        >
          <span className="min-w-0 truncate text-foreground" title={candidate.name}>{candidate.name}</span>
          <span className="text-right font-mono text-[10px] text-secondary">{num(candidate.score)}</span>
          <span className="text-right font-mono text-[10px] text-secondary">{num(candidate.oos_sharpe)}</span>
          <span className="text-right text-[10px] text-muted">
            {candidate.selector ? SELECTOR_LABEL[candidate.selector] ?? candidate.selector : '—'}
          </span>
          <span className={cn('text-right text-[10px]', candidate.gate?.qualified ? 'text-accent' : 'text-warning')}>
            {candidate.gate ? (candidate.gate.qualified ? '达标' : '未达') : '—'}
          </span>
        </div>
      ))}
    </div>
  )
}

export function FoldLedger({ result }: { result: MiningResult | null }) {
  const folds = result?.folds ?? []
  if (!folds.length) return <div className="px-3 py-6 text-[11px] text-muted">暂无逐折记录。</div>
  return (
    <div className="overflow-x-auto">
      <div className="min-w-[640px]">
        <div className="grid grid-cols-[52px_1fr_1fr_minmax(0,1.2fr)_62px_54px_64px] gap-2 border-b border-border px-3 py-1.5 text-[9px] text-muted">
          <span>折</span>
          <span>训练窗</span>
          <span>测试窗</span>
          <span>入选因子</span>
          <span className="text-right">收益</span>
          <span className="text-right">夏普</span>
          <span className="text-right">状态</span>
        </div>
        {folds.map(fold => (
          <div
            key={`${fold.fold}-${fold.test_start ?? ''}`}
            className="grid grid-cols-[52px_1fr_1fr_minmax(0,1.2fr)_62px_54px_64px] items-center gap-2 border-b border-border/60 px-3 py-1.5 text-[10px] text-secondary"
          >
            <span className="font-mono">Fold {fold.fold}</span>
            <span className="truncate">{fold.train_start || '—'} → {fold.train_end || '—'}</span>
            <span className="truncate">{fold.test_start || '—'} → {fold.test_end || '—'}</span>
            <span className="truncate" title={(fold.selected_factors ?? []).join(' + ')}>
              {(fold.selected_factors ?? []).join(' + ') || '—'}
            </span>
            <span className="text-right font-mono">{fmtPct(fold.total_return)}</span>
            <span className="text-right font-mono">{num(fold.sharpe)}</span>
            <span
              className={cn('truncate text-right', fold.skipped ? 'text-warning' : 'text-muted')}
              title={fold.reason ?? undefined}
            >
              {fold.skipped ? fold.reason || '跳过' : `${fold.n_trades ?? '—'} 笔`}
            </span>
          </div>
        ))}
      </div>
    </div>
  )
}

/** 三个面板的图标, 与 SectionTitle 成对。 */
export const LAB_ICONS = { funnel: Filter, candidates: Layers, folds: Activity } as const

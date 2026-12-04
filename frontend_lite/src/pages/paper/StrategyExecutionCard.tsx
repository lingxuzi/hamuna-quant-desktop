import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Modal } from '../../components/Modal'
import { api, ApiError, type StrategyDetail } from '../../lib/api'
import { money } from '../../lib/format'

/**
 * 策略买卖点跟单（`backend/app/custom/paper_execution`）。
 *
 * 与「自动跟单规则」是两条通道：
 *   · 自动规则 —— 策略今天命中哪只就买哪只，参数在规则里（简化口径）
 *   · 参数快照 —— 冻结一整套回测参数，按策略逐股买卖点执行（与回测同口径）
 * lite 两个都保留，但默认引导用参数快照，因为它的口径能对得上回测。
 *
 * 绑定流程必须两步：preview 拿 revision → 用户核对 → bind 回传 revision。
 * revision 是「用户核对过的那份」的指纹，跳过预览直接绑等于绑了一份没看过的参数。
 */

export function StrategyExecutionCard({
  account,
  onChanged,
}: {
  account: string
  onChanged: () => void
}) {
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)
  const [error, setError] = useState('')

  const stateQ = useQuery({
    queryKey: ['executionState', account],
    queryFn: () => api.executionState(account),
    refetchInterval: 15_000,
    retry: 0,
  })
  const binding = stateQ.data?.binding ?? null

  const toggle = useMutation({
    mutationFn: () => api.executionSetEnabled(!binding?.enabled, account),
    onMutate: () => setError(''),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['executionState', account] })
      void qc.invalidateQueries({ queryKey: ['paperCompare'] })
      onChanged()
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : '操作失败'),
  })

  return (
    <div className="acct-exec">
      <div className="sect">
        策略买卖点跟单
        <div className="spacer" />
        <button className="link-btn" onClick={() => setOpen(true)} disabled={stateQ.isPending}>
          {binding ? '重新绑定' : '绑定参数快照'}
        </button>
      </div>

      {error && <div className="banner">{error}</div>}
      {stateQ.isPending && <div className="pane-empty sm">读取跟单状态…</div>}
      {stateQ.isError && (
        <div className="pane-empty sm">
          跟单扩展未就绪（后端可能未启用该扩展）
          <button className="link-btn" style={{ marginLeft: 8 }} onClick={() => stateQ.refetch()}>
            重试
          </button>
        </div>
      )}

      {!stateQ.isPending && !stateQ.isError && !binding && (
        <div className="pane-empty sm">
          未绑定。绑定后可让策略的买卖点直接驱动本账户，口径与回测一致。
        </div>
      )}

      {binding && (
        <div className="acct-exec-body">
          <div className="acct-rule">
            <div className="switch" data-on={String(binding.enabled)} role="switch"
              aria-checked={binding.enabled} tabIndex={toggle.isPending ? -1 : 0}
              onClick={() => !toggle.isPending && toggle.mutate()}
              onKeyDown={(e) => {
                if (!toggle.isPending && (e.key === ' ' || e.key === 'Enter')) {
                  e.preventDefault()
                  toggle.mutate()
                }
              }} />
            <div className="acct-rule-main">
              <b>{binding.snapshot?.name ?? '已绑定策略'}</b>
              <span className="num dim">
                {binding.enabled ? '运行中' : binding.status === 'blocked' ? '已阻断' : '已暂停'}
                {binding.last_bar ? ` · 最近处理 ${binding.last_bar}` : ''}
              </span>
            </div>
          </div>
          {binding.message && <div className="acct-exec-note">{binding.message}</div>}
          {binding.risk_message && <div className="acct-exec-note warn">{binding.risk_message}</div>}
          {binding.differences?.length ? (
            <details className="bind-diff">
              <summary>与回测的口径差异</summary>
              <ul>
                {binding.differences.map((d) => (
                  <li key={d}>{d}</li>
                ))}
              </ul>
            </details>
          ) : null}
        </div>
      )}

      {open && (
        <BindDialog
          account={account}
          hasBinding={Boolean(binding)}
          onClose={() => setOpen(false)}
          onBound={() => {
            setOpen(false)
            void qc.invalidateQueries({ queryKey: ['executionState', account] })
            void qc.invalidateQueries({ queryKey: ['paperCompare'] })
            onChanged()
          }}
        />
      )}
    </div>
  )
}

function BindDialog({
  account,
  hasBinding,
  onClose,
  onBound,
}: {
  account: string
  hasBinding: boolean
  onClose: () => void
  onBound: () => void
}) {
  const [strategyId, setStrategyId] = useState('')
  const [preview, setPreview] = useState<{
    snapshot: Record<string, unknown>
    revision: string
  } | null>(null)
  const [error, setError] = useState('')

  const strategiesQ = useQuery({
    queryKey: ['paperBatchStrategies'],
    queryFn: () => api.strategies('stock', '1d'),
    staleTime: 60_000,
  })
  const list: StrategyDetail[] = (strategiesQ.data?.strategies ?? []).filter(
    (s) => !s.research_only,
  )

  const previewM = useMutation({
    mutationFn: () => api.executionPreview({ strategy_id: strategyId }, account),
    onMutate: () => {
      setError('')
      setPreview(null)
    },
    onSuccess: setPreview,
    onError: (e) => setError(e instanceof ApiError ? e.message : '预览失败'),
  })

  const bindM = useMutation({
    mutationFn: () =>
      api.executionBind(
        { source: { strategy_id: strategyId }, revision: preview!.revision },
        account,
      ),
    onMutate: () => setError(''),
    onSuccess: onBound,
    onError: (e) => setError(e instanceof ApiError ? e.message : '绑定失败'),
  })

  const s = preview?.snapshot as
    | {
        name?: string
        source?: string
        max_positions?: number
        max_exposure_pct?: number
        initial_capital?: number
        fees?: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number }
        overrides?: { entry_signals?: string[]; exit_signals?: string[] }
      }
    | undefined

  const busy = previewM.isPending || bindM.isPending

  return (
    <Modal
      title={hasBinding ? '重新绑定策略快照' : '绑定策略参数快照'}
      width={620}
      busy={busy}
      onClose={onClose}
      footer={
        <>
          <span className="dim" style={{ fontSize: 11 }}>
            绑定后策略库调参不影响本账户
          </span>
          <div className="spacer" />
          <button className="btn" disabled={busy} onClick={onClose}>
            取消
          </button>
          {preview ? (
            <button className="btn primary" disabled={busy} onClick={() => bindM.mutate()}>
              {bindM.isPending ? '绑定中…' : '确认绑定并启用'}
            </button>
          ) : (
            <button
              className="btn primary"
              disabled={!strategyId || busy}
              onClick={() => previewM.mutate()}
            >
              {previewM.isPending ? '核对中…' : '预览并核对'}
            </button>
          )}
        </>
      }
    >
      {error && <div className="banner">{error}</div>}

      <div className="bind-form">
        <div className="fld">
          <label>策略</label>
          <select
            className="input"
            value={strategyId}
            disabled={busy}
            onChange={(e) => {
              setStrategyId(e.target.value)
              setPreview(null)
            }}
          >
            <option value="">{strategiesQ.isPending ? '加载中…' : '选择日线策略…'}</option>
            {list.map((st) => (
              <option key={st.id} value={st.id}>
                {st.name}
              </option>
            ))}
          </select>
        </div>

        {preview && s && (
          <div className="bind-preview">
            <div className="bind-preview-head">
              <b>{s.name ?? strategyId}</b>
              <span className="num dim">快照 {preview.revision.slice(0, 10)}</span>
            </div>
            <dl className="bind-kv-grid">
              <div>
                <dt>买卖时序</dt>
                <dd>收盘确认 → 次日开盘</dd>
              </div>
              <div>
                <dt>仓位</dt>
                <dd>
                  最多 {s.max_positions ?? '—'} 仓 · 敞口{' '}
                  {s.max_exposure_pct == null
                    ? '—'
                    : `${Math.round(s.max_exposure_pct * 100)}%`}
                </dd>
              </div>
              <div>
                <dt>初始资金</dt>
                <dd className="num">{money(s.initial_capital, 0)}</dd>
              </div>
              <div>
                <dt>费用</dt>
                <dd className="num">
                  {s.fees
                    ? `${(s.fees.commission_pct * 10000).toFixed(1)}‱ / ${(s.fees.stamp_tax_pct * 1000).toFixed(1)}‰ / ${s.fees.slippage_bps}bp`
                    : '—'}
                </dd>
              </div>
              <div className="wide">
                <dt>买点 / 卖点</dt>
                <dd>
                  {(s.overrides?.entry_signals ?? []).join('、') || '策略候选入场'} /{' '}
                  {(s.overrides?.exit_signals ?? []).join('、') || '无显式卖点，按风控退出'}
                </dd>
              </div>
            </dl>
            <details className="bind-diff">
              <summary>完整参数</summary>
              <pre>{JSON.stringify(preview.snapshot, null, 2)}</pre>
            </details>
            <p className="hint">
              日线收盘确认、买卖次日开盘；保护性风控用实时快照。绑定时会暂停本账户的旧事件跟单规则，避免两套来源重复下单。
            </p>
          </div>
        )}
      </div>
    </Modal>
  )
}


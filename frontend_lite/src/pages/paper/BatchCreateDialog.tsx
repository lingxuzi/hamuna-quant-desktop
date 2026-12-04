import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Modal } from '../../components/Modal'
import { Loading } from '../../components/Loading'
import { api, ApiError, type PaperArenaSource, type StrategyDetail } from '../../lib/api'

/**
 * 批量建仓：同本金、同费率、同跟单参数一次开 N 个账户，各绑一个策略。
 *
 * 公平对比由「构造」保证 —— 所以这里刻意只暴露「本金 + 费率 + 策略列表」，
 * 不给每个账户单独调参数的口子。要单独特化请用「单账户」。
 *
 * lite 只装 paper 扩展、没装 monitor 扩展，所以来源只有策略，没有监控规则。
 */

type Row = { name: string; matchId: string }

export function BatchCreateDialog({
  onClose,
  onCreated,
}: {
  onClose: () => void
  /** 参数是新建的账户 id，创建后直接展开第一个 */
  onCreated: (firstAccount: string | null) => void
}) {
  const qc = useQueryClient()
  const [cash, setCash] = useState('1000000')
  const [commissionWan, setCommissionWan] = useState('2.5')
  const [stampQian, setStampQian] = useState('1')
  const [slippageBps, setSlippageBps] = useState('5')
  const [prefix, setPrefix] = useState('')
  const [rows, setRows] = useState<Row[]>([])
  const [error, setError] = useState('')

  // 共享跟单参数：同规格是公平对比的前提
  const [sizeValue, setSizeValue] = useState('10')
  const [maxPositions, setMaxPositions] = useState('10')
  const [cooldown, setCooldown] = useState('5')

  const strategiesQ = useQuery({
    queryKey: ['paperBatchStrategies'],
    queryFn: () => api.strategies('stock', '1d'),
    staleTime: 60_000,
  })
  const strategies: StrategyDetail[] = useMemo(
    () => (strategiesQ.data?.strategies ?? []).filter((s) => !s.research_only),
    [strategiesQ.data],
  )

  const picked = new Set(rows.map((r) => r.matchId))
  const available = strategies.filter((s) => !picked.has(s.id))

  const add = (s: StrategyDetail) => setRows((p) => [...p, { name: s.name, matchId: s.id }])
  const move = (i: number, d: number) =>
    setRows((p) => {
      const j = i + d
      if (j < 0 || j >= p.length) return p
      const next = [...p]
      ;[next[i], next[j]] = [next[j], next[i]]
      return next
    })

  const create = useMutation({
    mutationFn: () => {
      const sources: PaperArenaSource[] = rows.map((r) => ({
        name: r.name.trim() || undefined,
        match_kind: 'strategy',
        match_id: r.matchId,
        side: 'auto',
        size_mode: 'pct_equity',
        size_value: Number(sizeValue),
        order_type: 'next_open',
        cooldown_days: Number(cooldown),
        max_positions: Math.max(0, Math.round(Number(maxPositions) || 0)),
      }))
      return api.paperArenaCreate({
        initial_cash: Number(cash),
        sources,
        name_prefix: prefix.trim() || undefined,
        commission_pct: Number(commissionWan) / 10000, // 万 X → 比率
        stamp_tax_pct: Number(stampQian) / 1000, // 千 X → 比率
        slippage_bps: Number(slippageBps),
      })
    },
    onMutate: () => setError(''),
    onSuccess: (r) => {
      void qc.invalidateQueries({ queryKey: ['paperCompare'] })
      void qc.invalidateQueries({ queryKey: ['paperAccounts'] })
      onCreated(r.created[0]?.account ?? null)
      onClose()
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : '批量创建失败'),
  })

  const cashOk = Number(cash) > 0
  const canSubmit = cashOk && rows.length > 0 && !create.isPending

  return (
    <Modal
      title="批量建仓 · 同口径对比"
      width={860}
      busy={create.isPending}
      fixedBody
      onClose={onClose}
      footer={
        <>
          <span className="num dim" style={{ fontSize: 11 }}>
            将创建 {rows.length} 个账户
          </span>
          <div className="spacer" />
          <button className="btn" disabled={create.isPending} onClick={onClose}>
            取消
          </button>
          <button className="btn primary" disabled={!canSubmit} onClick={() => create.mutate()}>
            {create.isPending ? '创建中…' : '创建账户'}
          </button>
        </>
      }
    >
      {error && <div className="banner">{error}</div>}

      <div className="batch-grid">
        {/* 左：公共参数 */}
        <div className="batch-params">
          <div className="sect">资金与费率</div>
          <div className="fld">
            <label>初始资金</label>
            <input
              className="input"
              type="number"
              min={1}
              value={cash}
              onChange={(e) => setCash(e.target.value)}
            />
          </div>
          <div className="fld">
            <label>佣金 ‱</label>
            <input
              className="input"
              type="number"
              step="0.1"
              min={0}
              value={commissionWan}
              onChange={(e) => setCommissionWan(e.target.value)}
            />
          </div>
          <div className="fld">
            <label>印花税 ‰</label>
            <input
              className="input"
              type="number"
              step="0.1"
              min={0}
              value={stampQian}
              onChange={(e) => setStampQian(e.target.value)}
            />
          </div>
          <div className="fld">
            <label>滑点 bp</label>
            <input
              className="input"
              type="number"
              step="1"
              min={0}
              value={slippageBps}
              onChange={(e) => setSlippageBps(e.target.value)}
            />
          </div>

          <div className="sect">跟单口径</div>
          <div className="fld">
            <label>单笔仓位 %</label>
            <input
              className="input"
              type="number"
              step="1"
              min={1}
              max={100}
              value={sizeValue}
              onChange={(e) => setSizeValue(e.target.value)}
            />
          </div>
          <div className="fld">
            <label>最大持仓</label>
            <input
              className="input"
              type="number"
              step="1"
              min={0}
              value={maxPositions}
              onChange={(e) => setMaxPositions(e.target.value)}
            />
          </div>
          <div className="fld">
            <label>冷却天数</label>
            <input
              className="input"
              type="number"
              step="1"
              min={0}
              value={cooldown}
              onChange={(e) => setCooldown(e.target.value)}
            />
          </div>
          <div className="fld">
            <label>账户前缀</label>
            <input
              className="input"
              value={prefix}
              placeholder="可空"
              maxLength={16}
              onChange={(e) => setPrefix(e.target.value)}
            />
          </div>
        </div>

        {/* 右：选策略 */}
        <div className="batch-pick">
          <div className="batch-col">
            <div className="pool-sel-head">
              <span>可选策略</span>
              <span className="num dim">{available.length}</span>
            </div>
            <div className="pool-scroll">
              {strategiesQ.isPending && <Loading text="读取策略…" />}
              {!strategiesQ.isPending && !available.length && (
                <div className="pane-empty sm">
                  {strategies.length ? '策略都已加入' : '暂无可用策略'}
                </div>
              )}
              {available.map((s) => (
                <button key={s.id} className="pool-row" onClick={() => add(s)}>
                  <span className="pool-main">
                    <span className="pool-title">{s.name}</span>
                    {s.description && <span className="pool-desc">{s.description}</span>}
                  </span>
                  <span className="link-btn">加入</span>
                </button>
              ))}
            </div>
          </div>

          <div className="batch-col">
            <div className="pool-sel-head">
              <span>参与对比</span>
              <span className="num dim">{rows.length}</span>
              <div className="spacer" />
              <button className="link-btn" disabled={!rows.length} onClick={() => setRows([])}>
                清空
              </button>
            </div>
            <div className="pool-scroll">
              {!rows.length && <div className="pane-empty sm">从左侧挑策略，每个策略开一个账户</div>}
              {rows.map((r, i) => (
                <div key={r.matchId} className="pool-row sel">
                  <span className="num dim idx">{i + 1}</span>
                  <span className="pool-main">
                    <span className="pool-title">{r.name}</span>
                  </span>
                  <span className="pool-ops">
                    <button className="link-btn" disabled={i === 0} onClick={() => move(i, -1)}>
                      上移
                    </button>
                    <button className="link-btn" disabled={i === rows.length - 1} onClick={() => move(i, 1)}>
                      下移
                    </button>
                    <button className="link-btn" onClick={() => setRows((p) => p.filter((_, j) => j !== i))}>
                      移出
                    </button>
                  </span>
                </div>
              ))}
            </div>
          </div>
        </div>
      </div>
    </Modal>
  )
}

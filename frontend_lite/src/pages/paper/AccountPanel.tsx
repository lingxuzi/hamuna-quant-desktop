import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Loading } from '../../components/Loading'
import { LineChart } from '../../components/LineChart'
import { api, ApiError, type PaperHolding } from '../../lib/api'
import { fixed, money, pct, rawPct, tone } from '../../lib/format'
import { StrategyExecutionCard } from './StrategyExecutionCard'

/**
 * 对比榜单行展开后的账户面板。
 *
 * 四个查询各自带 account，展开才发 —— 榜单 20 个账户时不该预拉 120 个请求。
 * 所有会改数据的动作都 invalidate `['paperCompare']`，榜单跟着重算。
 */

const ORDER_TYPE_LABEL: Record<string, string> = {
  market: '即时',
  next_open: '次日开盘',
  close: '收盘',
}
const STATUS_LABEL: Record<string, string> = {
  pending: '待成交',
  filled: '已成交',
  cancelled: '已撤销',
  expired: '已过期',
}

type DetailTab = 'orders' | 'trades' | 'rounds'

export function AccountPanel({
  account,
  name,
  onDeleted,
}: {
  account: string
  name: string
  onDeleted: () => void
}) {
  const qc = useQueryClient()
  const [tab, setTab] = useState<DetailTab>('orders')
  const [error, setError] = useState('')
  const [feeOpen, setFeeOpen] = useState(false)

  const overviewQ = useQuery({
    queryKey: ['paperOverview', account],
    queryFn: () => api.paperOverview(account),
  })
  const navQ = useQuery({
    queryKey: ['paperNav', account],
    queryFn: () => api.paperNav(account),
  })
  const ordersQ = useQuery({
    queryKey: ['paperOrders', account],
    queryFn: () => api.paperOrders(undefined, account),
  })
  const tradesQ = useQuery({
    queryKey: ['paperTrades', account],
    queryFn: () => api.paperTrades(account),
  })
  const roundsQ = useQuery({
    queryKey: ['paperRounds', account],
    queryFn: () => api.paperRounds(account),
  })
  const statsQ = useQuery({
    queryKey: ['paperStats', account],
    queryFn: () => api.paperStats(account),
  })
  const rulesQ = useQuery({
    queryKey: ['paperAutoRules', account],
    queryFn: () => api.paperAutoRules(account),
  })

  const ov = overviewQ.data
  const holdings: PaperHolding[] = ov?.holdings ?? []
  const nav = navQ.data?.nav ?? []
  const rounds = [...(roundsQ.data?.rounds ?? [])].reverse() // 最新在前
  const allOrders = ordersQ.data?.orders ?? []
  const allFills = tradesQ.data?.fills ?? []
  const stats = statsQ.data

  // 代码 → 名称：持仓 + 回合 + 订单 + 成交一起查（已清仓的标的也要名字）
  const symbols = useMemo(
    () =>
      Array.from(
        new Set([
          ...holdings.map((h) => h.symbol),
          ...rounds.map((r) => r.symbol),
          ...allOrders.map((o) => o.symbol),
          ...allFills.map((f) => f.symbol),
        ]),
      ),
    [holdings, rounds, allOrders, allFills],
  )
  const namesQ = useQuery({
    queryKey: ['instrumentNames', symbols],
    queryFn: () => api.instrumentNames(symbols),
    enabled: symbols.length > 0,
    staleTime: 300_000,
  })
  const names = namesQ.data?.names ?? {}

  const refresh = () => {
    void qc.invalidateQueries({ queryKey: ['paperCompare'] })
    void qc.invalidateQueries({ queryKey: ['paperAccounts'] })
    void qc.invalidateQueries({ queryKey: ['paperOverview', account] })
    void qc.invalidateQueries({ queryKey: ['paperNav', account] })
    void qc.invalidateQueries({ queryKey: ['paperOrders', account] })
    void qc.invalidateQueries({ queryKey: ['paperTrades', account] })
    void qc.invalidateQueries({ queryKey: ['paperRounds', account] })
    void qc.invalidateQueries({ queryKey: ['paperStats', account] })
  }
  const fail = (e: unknown, fallback: string) =>
    setError(e instanceof ApiError ? e.message : fallback)

  const freeze = useMutation({
    mutationFn: () => api.paperFreeze(ov?.status !== 'frozen', account),
    onMutate: () => setError(''),
    onSuccess: refresh,
    onError: (e) => fail(e, '冻结操作失败'),
  })
  const remove = useMutation({
    mutationFn: (force: boolean) => api.paperDeleteAccount(force, account),
    onMutate: () => setError(''),
    onSuccess: () => {
      refresh()
      onDeleted()
    },
    onError: (e) => fail(e, '删除失败'),
  })
  const cancel = useMutation({
    mutationFn: (id: string) => api.paperOrderCancel(id, account),
    onMutate: () => setError(''),
    onSuccess: refresh,
    onError: (e) => fail(e, '撤单失败'),
  })

  if (overviewQ.isPending) return <Loading text="读取账户…" className="pane-empty sm" />
  if (overviewQ.isError || !ov) {
    return (
      <div className="pane-empty sm">
        账户数据加载失败
        <button className="link-btn" style={{ marginLeft: 8 }} onClick={() => overviewQ.refetch()}>
          重试
        </button>
      </div>
    )
  }
  if (!ov.initialized) return <div className="pane-empty sm">账户尚未初始化</div>

  const pnlPct = ov.initial_cash ? (ov.total_pnl ?? 0) / ov.initial_cash : null
  const frozen = ov.status === 'frozen'

  return (
    <div className="acct-panel">
      {error && <div className="banner">{error}</div>}

      {/* 面板头：状态 + 费用 + 冻结/删除 */}
      <div className="acct-panel-head">
        <b>{ov.account_name ?? name}</b>
        <span className="num dim">{account}</span>
        {frozen && <span className="ost blocked">已冻结</span>}
        {ov.queue_limit_orders && <span className="ost filled">涨跌停排队</span>}
        <div className="spacer" />
        <button className="btn sm" onClick={() => setFeeOpen((v) => !v)}>
          费用与撮合
        </button>
        <button className="btn sm" disabled={freeze.isPending} onClick={() => freeze.mutate()}>
          {frozen ? '解冻' : '冻结'}
        </button>
        <button
          className="btn sm danger"
          disabled={remove.isPending}
          onClick={() => {
            const has = holdings.length > 0 || allOrders.some((o) => o.status === 'pending')
            const msg = has
              ? `「${name}」仍有持仓或待成交订单，强删会连同台账一起移除，不可恢复。继续？`
              : `删除账户「${name}」及其全部数据？不可恢复。`
            if (!confirm(msg)) return
            remove.mutate(has)
          }}
        >
          {remove.isPending ? '删除中…' : '删除'}
        </button>
      </div>

      {feeOpen && (
        <FeeSettings
          account={account}
          fees={ov.fees}
          queue={Boolean(ov.queue_limit_orders)}
          onDone={() => {
            setFeeOpen(false)
            refresh()
          }}
          onCancel={() => setFeeOpen(false)}
        />
      )}

      {/* 总览 + 净值 */}
      <div className="acct-panel-top">
        <div className="acct-panel-nums">
          <div>
            <span>总资产</span>
            <b className="num">{money(ov.total)}</b>
          </div>
          <div>
            <span>可用资金</span>
            <b className="num">{money(ov.cash)}</b>
          </div>
          <div>
            <span>持仓市值</span>
            <b className="num">{money(ov.market_value)}</b>
          </div>
          <div>
            <span>累计盈亏</span>
            <b className={'num ' + tone(ov.total_pnl)}>
              {money(ov.total_pnl)} · {pnlPct == null ? '—' : pct(pnlPct)}
            </b>
          </div>
        </div>
        <div className="acct-panel-chart">
          {nav.length > 1 ? (
            <LineChart
              series={[
                {
                  label: '净值',
                  color: 'var(--accent)',
                  points: nav.map((n) => ({ date: n.date, value: n.nav })),
                },
              ]}
              format={(v) => v.toFixed(2)}
              axisFormat={(v) => `${(v / 10_000).toFixed(1)} 万`}
            />
          ) : (
            <div className="chart-empty">账户运行后显示净值</div>
          )}
        </div>
      </div>

      {/* 持仓 */}
      <div className="acct-panel-sect">当前持仓</div>
      <div className="acct-panel-scroll">
        <table>
          <thead>
            <tr>
              <th>代码</th>
              <th className="r">数量</th>
              <th className="r">可卖</th>
              <th className="r">成本</th>
              <th className="r">现价</th>
              <th className="r">市值</th>
              <th className="r">盈亏</th>
            </tr>
          </thead>
          <tbody>
            {holdings.map((h) => (
              <tr key={h.symbol}>
                <td>
                  {h.symbol}
                  {names[h.symbol] && <span className="dim"> {names[h.symbol]}</span>}
                </td>
                <td className="r num">{h.qty}</td>
                <td className="r num dim">{h.available_qty}</td>
                <td className="r num">{fixed(h.avg_cost, 3)}</td>
                <td className="r num">{fixed(h.last_price, 3)}</td>
                <td className="r num">{money(h.market_value, 0)}</td>
                <td className={'r num ' + tone(h.pnl)}>
                  {money(h.pnl, 0)} ({pct(h.pnl_pct / 100)})
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {!holdings.length && <div className="pane-empty sm">暂无持仓</div>}
      </div>

      {/* 流水：订单 / 成交 / 回合 */}
      <div className="acct-panel-tabs">
        {(
          [
            ['orders', `订单 ${allOrders.length}`],
            ['trades', `成交 ${allFills.length}`],
            ['rounds', `回合 ${rounds.length}`],
          ] as const
        ).map(([id, label]) => (
          <button
            key={id}
            className={'chip' + (tab === id ? ' on' : '')}
            onClick={() => setTab(id)}
          >
            {label}
          </button>
        ))}
        <div className="spacer" />
        {stats && (
          <span className="num dim" style={{ fontSize: 11 }}>
            胜率 {rawPct(stats.win_rate / 100)} · 盈亏比 {fixed(stats.profit_loss_ratio, 2)} · 均持{' '}
            {fixed(stats.avg_holding_days, 1)} 天 · 回撤{' '}
            {stats.max_drawdown == null ? '—' : `-${fixed(stats.max_drawdown, 1)}%`}
          </span>
        )}
        {tab === 'trades' && allFills.length > 0 && (
          <button className="link-btn" onClick={() => exportTradesCsv(account, allFills)}>
            导出 CSV
          </button>
        )}
      </div>

      <div className="acct-panel-scroll">
        {tab === 'orders' && (
          <table>
            <thead>
              <tr>
                <th style={{ width: 96 }}>时间</th>
                <th>代码</th>
                <th style={{ width: 52 }}>方向</th>
                <th className="r">数量</th>
                <th style={{ width: 72 }}>类型</th>
                <th style={{ width: 64 }}>状态</th>
                <th className="r">成交价</th>
                <th style={{ width: 48 }} />
              </tr>
            </thead>
            <tbody>
              {allOrders.slice(0, 50).map((o) => (
                <tr key={o.id}>
                  <td className="num dim">{o.created_at.slice(5, 16)}</td>
                  <td className="num">
                    {o.symbol}
                    {names[o.symbol] && <span className="dim"> {names[o.symbol]}</span>}
                  </td>
                  <td className={o.side === 'buy' ? 'up' : 'dn'}>
                    {o.side === 'buy' ? '买入' : '卖出'}
                  </td>
                  <td className="r num">{o.qty}</td>
                  <td className="dim">{ORDER_TYPE_LABEL[o.order_type] ?? o.order_type}</td>
                  <td>
                    <span className={'ost ' + o.status}>{STATUS_LABEL[o.status] ?? o.status}</span>
                  </td>
                  <td className="r num">{o.fill_price == null ? '—' : fixed(o.fill_price, 3)}</td>
                  <td className="r">
                    {o.status === 'pending' && (
                      <button className="link-btn" onClick={() => cancel.mutate(o.id)}>
                        撤单
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        {tab === 'trades' && (
          <table>
            <thead>
              <tr>
                <th style={{ width: 88 }}>日期</th>
                <th>代码</th>
                <th style={{ width: 52 }}>方向</th>
                <th className="r">数量</th>
                <th className="r">成交价</th>
                <th className="r">费用</th>
              </tr>
            </thead>
            <tbody>
              {allFills.slice(0, 80).map((f) => (
                <tr key={`${f.seq}-${f.order_id ?? 'corp'}`}>
                  <td className="num dim">{f.date}</td>
                  <td className="num">{f.symbol}</td>
                  <td className={f.kind === 'corp_action' ? 'dim' : f.side === 'buy' ? 'up' : 'dn'}>
                    {f.kind === 'corp_action' ? '除权' : f.side === 'buy' ? '买入' : '卖出'}
                  </td>
                  <td className="r num">{f.qty ?? '—'}</td>
                  <td className="r num">{f.price == null ? '—' : fixed(f.price, 3)}</td>
                  <td className="r num dim">{f.fee == null ? '—' : fixed(f.fee, 2)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        {tab === 'rounds' && (
          <table>
            <thead>
              <tr>
                <th>代码</th>
                <th className="r">数量</th>
                <th style={{ width: 64 }}>开仓</th>
                <th style={{ width: 64 }}>平仓</th>
                <th className="r" style={{ width: 44 }}>
                  天
                </th>
                <th className="r">盈亏</th>
                <th className="r">收益率</th>
              </tr>
            </thead>
            <tbody>
              {rounds.map((r, i) => (
                <tr key={`${r.symbol}-${r.open_date}-${i}`}>
                  <td className="num">
                    {r.symbol}
                    {names[r.symbol] && <span className="dim"> {names[r.symbol]}</span>}
                  </td>
                  <td className="r num">{r.qty}</td>
                  <td className="num dim">{r.open_date.slice(5)}</td>
                  <td className="num dim">{r.close_date.slice(5)}</td>
                  <td className="r num dim">{r.holding_days}</td>
                  <td className={'r num ' + tone(r.pnl)}>{money(r.pnl, 0)}</td>
                  <td className={'r num ' + tone(r.pnl_pct)}>{pct(r.pnl_pct / 100)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {tab === 'orders' && !allOrders.length && <div className="pane-empty sm">暂无订单</div>}
        {tab === 'trades' && !allFills.length && <div className="pane-empty sm">暂无成交</div>}
        {tab === 'rounds' && !rounds.length && <div className="pane-empty sm">暂无已平仓回合</div>}
      </div>

      {/* 下单 + 两条跟单通道 */}
      <div className="acct-panel-bottom">
        <OrderForm account={account} holdings={holdings} onDone={refresh} onError={fail} />
        <div className="acct-panel-stack">
          <StrategyExecutionCard account={account} onChanged={refresh} />
          <AutoRules
            account={account}
            rules={rulesQ.data?.rules ?? []}
            onChanged={refresh}
            onError={fail}
          />
        </div>
      </div>
    </div>
  )
}

// ── 费用与撮合 ────────────────────────────────────────────

function FeeSettings({
  account,
  fees,
  queue,
  onDone,
  onCancel,
}: {
  account: string
  fees?: { commission_pct: number; stamp_tax_pct: number; slippage_bps: number }
  queue: boolean
  onDone: () => void
  onCancel: () => void
}) {
  const [commission, setCommission] = useState(String((fees?.commission_pct ?? 0) * 10000))
  const [stamp, setStamp] = useState(String((fees?.stamp_tax_pct ?? 0) * 1000))
  const [slippage, setSlippage] = useState(String(fees?.slippage_bps ?? 0))
  const [queueOn, setQueueOn] = useState(queue)

  const save = useMutation({
    mutationFn: () =>
      api.paperSettings(
        {
          commission_pct: Number(commission) / 10000,
          stamp_tax_pct: Number(stamp) / 1000,
          slippage_bps: Number(slippage),
          queue_limit_orders: queueOn,
        },
        account,
      ),
    onSuccess: onDone,
  })

  return (
    <div className="card acct-fee">
      <div className="card-head">
        <b>费用与撮合</b>
        <span className="dim" style={{ fontSize: 11 }}>
          只影响之后的新成交，已落账的台账不重算
        </span>
      </div>
      <div className="params">
        <div className="fld">
          <label>佣金 ‱</label>
          <input className="input" type="number" step="0.1" min={0} value={commission}
            onChange={(e) => setCommission(e.target.value)} />
        </div>
        <div className="fld">
          <label>印花税 ‰</label>
          <input className="input" type="number" step="0.1" min={0} value={stamp}
            onChange={(e) => setStamp(e.target.value)} />
        </div>
        <div className="fld">
          <label>滑点 bp</label>
          <input className="input" type="number" step="1" min={0} value={slippage}
            onChange={(e) => setSlippage(e.target.value)} />
        </div>
        <div className="fld">
          <label>涨跌停排队</label>
          <div className="acct-switch-wrap">
            <div className="switch" data-on={String(queueOn)} role="switch" aria-checked={queueOn}
              tabIndex={0}
              onClick={() => setQueueOn((v) => !v)}
              onKeyDown={(e) => {
                if (e.key === ' ' || e.key === 'Enter') {
                  e.preventDefault()
                  setQueueOn((v) => !v)
                }
              }} />
          </div>
        </div>
      </div>
      <div className="acts">
        <button className="btn primary" disabled={save.isPending} onClick={() => save.mutate()}>
          {save.isPending ? '保存中…' : '保存'}
        </button>
        <button className="btn" disabled={save.isPending} onClick={onCancel}>
          取消
        </button>
      </div>
    </div>
  )
}

// ── 下单 ─────────────────────────────────────────────────

function OrderForm({
  account,
  holdings,
  onDone,
  onError,
}: {
  account: string
  holdings: PaperHolding[]
  onDone: () => void
  onError: (e: unknown, fallback: string) => void
}) {
  const [symbol, setSymbol] = useState('')
  const [side, setSide] = useState<'buy' | 'sell'>('buy')
  const [qtyMode, setQtyMode] = useState<'qty' | 'amount'>('qty')
  const [qty, setQty] = useState('100')
  const [amount, setAmount] = useState('10000')
  const [orderType, setOrderType] = useState<'market' | 'next_open' | 'close'>('market')

  const pos = holdings.find((h) => h.symbol === symbol.trim().toUpperCase())

  const submit = useMutation({
    mutationFn: () =>
      api.paperOrderCreate(
        {
          symbol: symbol.trim().toUpperCase(),
          side,
          ...(qtyMode === 'qty' ? { qty: Number(qty) } : { amount: Number(amount) }),
          order_type: orderType,
        },
        account,
      ),
    onSuccess: () => {
      setSymbol('')
      onDone()
    },
    onError: (e) => onError(e, '下单失败'),
  })

  const canSubmit =
    symbol.trim().length >= 6 &&
    (qtyMode === 'qty' ? Number(qty) > 0 && Number(qty) % 100 === 0 : Number(amount) > 0)

  return (
    <div className="acct-order">
      <div className="sect">下单</div>
      <div className="fld">
        <label>代码</label>
        <input
          className="input"
          value={symbol}
          placeholder="600519.SH"
          onChange={(e) => setSymbol(e.target.value.toUpperCase())}
        />
      </div>
      <div className="acct-order-side">
        <button className={'btn' + (side === 'buy' ? ' up-on' : '')} onClick={() => setSide('buy')}>
          买入
        </button>
        <button className={'btn' + (side === 'sell' ? ' dn-on' : '')} onClick={() => setSide('sell')}>
          卖出
        </button>
      </div>
      <div className="fld">
        <label>数量</label>
        <div className="acct-order-qty">
          <input
            className="input"
            type="number"
            step={qtyMode === 'qty' ? 100 : 1000}
            min={qtyMode === 'qty' ? 100 : 1}
            value={qtyMode === 'qty' ? qty : amount}
            onChange={(e) =>
              qtyMode === 'qty' ? setQty(e.target.value) : setAmount(e.target.value)
            }
          />
          <button
            className="link-btn"
            onClick={() => setQtyMode((m) => (m === 'qty' ? 'amount' : 'qty'))}
          >
            {qtyMode === 'qty' ? '股' : '元'}
          </button>
        </div>
      </div>
      <div className="fld">
        <label>类型</label>
        <div className="acct-order-types">
          {(['market', 'next_open', 'close'] as const).map((t) => (
            <button
              key={t}
              className={'chip' + (orderType === t ? ' on' : '')}
              onClick={() => setOrderType(t)}
            >
              {ORDER_TYPE_LABEL[t]}
            </button>
          ))}
        </div>
      </div>
      {side === 'sell' && (
        <div className="dim" style={{ fontSize: 11, padding: '0 16px 6px' }}>
          {pos
            ? `持有 ${pos.qty} 股 · T+1 可卖 ${pos.available_qty} 股`
            : symbol.trim()
              ? '该账户无此标的持仓'
              : '卖出前先填代码'}
        </div>
      )}
      <div className="acts">
        <button
          className={'btn primary' + (side === 'sell' ? ' danger' : '')}
          disabled={!canSubmit || submit.isPending}
          onClick={() => submit.mutate()}
        >
          {submit.isPending ? '提交中…' : side === 'buy' ? '买入' : '卖出'}
        </button>
      </div>
    </div>
  )
}

// ── 自动跟单规则 ──────────────────────────────────────────

function AutoRules({
  account,
  rules,
  onChanged,
  onError,
}: {
  account: string
  rules: import('../../lib/api').PaperAutoRule[]
  onChanged: () => void
  onError: (e: unknown, fallback: string) => void
}) {
  const qc = useQueryClient()
  const strategiesQ = useQuery({
    queryKey: ['paperBatchStrategies'],
    queryFn: () => api.strategies('stock', '1d'),
    staleTime: 60_000,
  })
  const [adding, setAdding] = useState(false)
  const [strategyId, setStrategyId] = useState('')
  const [sizeValue, setSizeValue] = useState('10')
  const [maxPositions, setMaxPositions] = useState('10')
  const [cooldown, setCooldown] = useState('5')

  const invalidate = () => {
    void qc.invalidateQueries({ queryKey: ['paperAutoRules', account] })
    onChanged()
  }

  const create = useMutation({
    mutationFn: () =>
      api.paperAutoRuleCreate(
        {
          name: strategiesQ.data?.strategies.find((s) => s.id === strategyId)?.name ?? strategyId,
          match_kind: 'strategy',
          match_id: strategyId,
          side: 'auto',
          size_mode: 'pct_equity',
          size_value: Number(sizeValue),
          order_type: 'next_open',
          cooldown_days: Number(cooldown),
          max_positions: Math.max(0, Math.round(Number(maxPositions) || 0)),
          enabled: true,
        },
        account,
      ),
    onSuccess: () => {
      setAdding(false)
      setStrategyId('')
      invalidate()
    },
    onError: (e) => onError(e, '创建规则失败'),
  })
  const toggle = useMutation({
    mutationFn: (a: { id: string; enabled: boolean }) =>
      api.paperAutoRuleSetEnabled(a.id, a.enabled, account),
    onSuccess: invalidate,
    onError: (e) => onError(e, '切换失败'),
  })
  const del = useMutation({
    mutationFn: (id: string) => api.paperAutoRuleDelete(id, account),
    onSuccess: invalidate,
    onError: (e) => onError(e, '删除规则失败'),
  })

  return (
    <div className="acct-rules">
      <div className="sect">
        自动跟单
        <div className="spacer" />
        {!adding && (
          <button className="link-btn" onClick={() => setAdding(true)}>
            新建
          </button>
        )}
      </div>

      {adding && (
        <div className="acct-rule-form">
          <div className="fld">
            <label>策略</label>
            <select
              className="input"
              value={strategyId}
              onChange={(e) => setStrategyId(e.target.value)}
            >
              <option value="">选择策略…</option>
              {(strategiesQ.data?.strategies ?? [])
                .filter((s) => !s.research_only)
                .map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
            </select>
          </div>
          <div className="fld">
            <label>仓位 %</label>
            <input className="input" type="number" min={1} max={100} value={sizeValue}
              onChange={(e) => setSizeValue(e.target.value)} />
          </div>
          <div className="fld">
            <label>最大持仓</label>
            <input className="input" type="number" min={0} value={maxPositions}
              onChange={(e) => setMaxPositions(e.target.value)} />
          </div>
          <div className="fld">
            <label>冷却天</label>
            <input className="input" type="number" min={0} value={cooldown}
              onChange={(e) => setCooldown(e.target.value)} />
          </div>
          <div className="acts">
            <button className="btn primary" disabled={!strategyId || create.isPending}
              onClick={() => create.mutate()}>
              {create.isPending ? '创建中…' : '创建'}
            </button>
            <button className="btn" disabled={create.isPending} onClick={() => setAdding(false)}>
              取消
            </button>
          </div>
        </div>
      )}

      <div className="acct-rule-list scroll-col">
        {rules.map((r) => (
          <div key={r.id} className={'acct-rule' + (r.enabled ? '' : ' off')}>
            <div className="switch" data-on={String(r.enabled)} role="switch"
              aria-checked={r.enabled} tabIndex={0}
              onClick={() => toggle.mutate({ id: r.id, enabled: !r.enabled })}
              onKeyDown={(e) => {
                if (e.key === ' ' || e.key === 'Enter') {
                  e.preventDefault()
                  toggle.mutate({ id: r.id, enabled: !r.enabled })
                }
              }} />
            <div className="acct-rule-main">
              <b>{r.name}</b>
              <span className="num dim">
                仓位 {r.size_value}% · 冷却 {r.cooldown_days} 天
                {r.max_positions ? ` · 最多 ${r.max_positions} 只` : ''}
              </span>
            </div>
            <button className="link-btn" onClick={() => del.mutate(r.id)}>
              移除
            </button>
          </div>
        ))}
        {!rules.length && !adding && <div className="pane-empty sm">未配置自动跟单</div>}
      </div>
    </div>
  )
}

// ── 工具 ─────────────────────────────────────────────────

/** 成交台账 CSV。带 BOM，Excel 双击直接是中文。 */
function exportTradesCsv(account: string, fills: import('../../lib/api').PaperFill[]) {
  const esc = (v: string | number | null | undefined) => {
    const s = v == null ? '' : String(v)
    return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s
  }
  const lines = ['日期,代码,方向,数量,成交价,费用,类型,订单号']
  for (const f of fills) {
    lines.push(
      [
        f.date,
        f.symbol,
        f.kind === 'corp_action' ? '除权' : f.side === 'buy' ? '买入' : '卖出',
        f.qty ?? '',
        f.price ?? '',
        f.fee ?? '',
        f.kind ?? 'fill',
        f.order_id ?? '',
      ]
        .map(esc)
        .join(','),
    )
  }
  const blob = new Blob(['﻿' + lines.join('\n')], { type: 'text/csv;charset=utf-8' })
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = `成交台账_${account}.csv`
  a.click()
  URL.revokeObjectURL(url)
}

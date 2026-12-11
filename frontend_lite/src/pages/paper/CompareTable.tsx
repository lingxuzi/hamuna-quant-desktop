import { Fragment, useState } from 'react'
import { AccountPanel } from './AccountPanel'
import { LineChart } from '../../components/LineChart'
import { money, pct, rawPct, fixed, tone } from '../../lib/format'
import {
  CMP_COLORS,
  alignSeries,
  type CompareRow,
  type CmpSort,
  type CmpSortKey,
  shownPnlPct,
  shownTotal,
} from '../../lib/paperCompare'

/**
 * 对比榜单。主视图 —— 每行一个账户，点行展开账户面板。
 *
 * 列宽是硬约束：14 列在 1280px 里要放下，所以状态用徽章挂在账户名下面，
 * 不单占一列；回撤/盈亏比这类可空列显示「—」而不是 0，排序时恒垫底。
 */

const COLS: { key: CmpSortKey | null; label: string; right?: boolean; title?: string }[] = [
  { key: 'name', label: '账户' },
  { key: 'total', label: '总资产', right: true, title: '定版口径；盘中快照就绪时为实时估算' },
  { key: 'pnl_pct', label: '累计收益', right: true },
  { key: 'day_change_pct', label: '最新日', right: true, title: '最近两个定版净值的涨跌' },
  { key: 'realized_pnl', label: '已实现', right: true, title: 'FIFO 回合已落袋盈亏（含费用）' },
  { key: 'max_drawdown', label: '回撤', right: true, title: '定版净值最大回撤' },
  { key: 'win_rate', label: '胜率', right: true },
  { key: 'profit_loss_ratio', label: '盈亏比', right: true },
  { key: 'rounds', label: '回合', right: true },
  { key: 'holdings_count', label: '持仓', right: true },
  { key: null, label: '趋势' },
  { key: 'last_nav_date', label: '结算日', right: true },
]

export function CompareTable({
  rows,
  sort,
  onSort,
  expanded,
  onExpand,
  onFreeze,
  onDelete,
  freezing,
}: {
  rows: CompareRow[]
  sort: CmpSort
  onSort: (k: CmpSortKey) => void
  expanded: string | null
  onExpand: (acc: string | null) => void
  onFreeze: (row: CompareRow) => void
  onDelete: (row: CompareRow) => void
  freezing: boolean
}) {
  // 收益前 8 名的颜色按收益排名固定分配 —— 表头换排序时曲线颜色不能跟着变
  const colorByAccount = new Map(
    [...rows]
      .sort((a, b) => (b.pnl_pct ?? -1e9) - (a.pnl_pct ?? -1e9))
      .slice(0, 8)
      .map((r, i) => [r.account, CMP_COLORS[i % CMP_COLORS.length]]),
  )

  return (
    <div className="cmp-scroll">
      <table className="cmp">
        <thead>
          <tr>
            <th style={{ width: 34 }} className="r">
              #
            </th>
            {COLS.map((c) => (
              <th
                key={c.label}
                className={(c.right ? 'r' : '') + (c.key && sort.key === c.key ? ' sorted' : '')}
                title={c.title}
              >
                {c.key ? (
                  <button className="th-sort" onClick={() => onSort(c.key!)}>
                    {c.label}
                    {sort.key === c.key && <i className="dir">{sort.desc ? '↓' : '↑'}</i>}
                  </button>
                ) : (
                  c.label
                )}
              </th>
            ))}
            <th style={{ width: 88 }} />
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => {
            const open = expanded === r.account
            const pnl = shownPnlPct(r)
            const color = colorByAccount.get(r.account)
            return (
              <Fragment key={r.account}>
                <tr
                  className={'cmp-row' + (open ? ' on' : '') + (r.status === 'frozen' ? ' frozen' : '')}
                  onClick={() => onExpand(open ? null : r.account)}
                >
                  <td className="r num dim">{i + 1}</td>
                  <td>
                    <div className="cmp-name">
                      <b>{r.name}</b>
                      {r.estimating && <i className="tag est">估</i>}
                      {r.status === 'frozen' && <i className="tag warn">冻结</i>}
                      {r.auto_enabled ? <i className="tag">{r.auto_enabled} 规则</i> : null}
                    </div>
                    <div className="num dim cmp-sub">{r.account}</div>
                  </td>
                  <td className="r num">
                    {money(shownTotal(r), 0)}
                  </td>
                  <td className={'r num strong ' + tone(pnl)}>{pct(pnl == null ? null : pnl / 100)}</td>
                  <td className={'r num ' + tone(r.day_change_pct)}>
                    {r.day_change_pct == null ? <span className="dim">—</span> : pct(r.day_change_pct / 100)}
                  </td>
                  <td className={'r num ' + tone(r.realized_pnl)}>{money(r.realized_pnl, 0)}</td>
                  <td className="r num dim">
                    {r.max_drawdown == null
                      ? '—'
                      : r.max_drawdown > 0
                        ? `-${fixed(r.max_drawdown, 1)}%`
                        : '0.0%'}
                  </td>
                  <td className="r num">{rawPct(r.win_rate / 100)}</td>
                  <td className="r num dim">
                    {r.profit_loss_ratio == null ? '—' : fixed(r.profit_loss_ratio, 2)}
                  </td>
                  <td className="r num dim">{r.rounds}</td>
                  <td className="r num dim">{r.holdings_count ?? 0}</td>
                  <td>
                    <Spark nav={r.nav} color={color ?? 'var(--tx-3)'} />
                  </td>
                  <td className="r num dim">{r.last_nav_date ?? '—'}</td>
                  <td onClick={(e) => e.stopPropagation()}>
                    <div className="cmp-ops">
                      <button
                        className="link-btn"
                        disabled={freezing}
                        title={r.status === 'frozen' ? '解冻账户' : '冻结账户'}
                        onClick={() => onFreeze(r)}
                      >
                        {r.status === 'frozen' ? '解冻' : '冻结'}
                      </button>
                      <button className="link-btn danger" onClick={() => onDelete(r)}>
                        删除
                      </button>
                      <button
                        className="link-btn"
                        aria-expanded={open}
                        onClick={() => onExpand(open ? null : r.account)}
                      >
                        {open ? '收起' : '展开'}
                      </button>
                    </div>
                  </td>
                </tr>
                {open && (
                  <tr className="cmp-expand">
                    <td colSpan={COLS.length + 2}>
                      <AccountPanel
                        account={r.account}
                        name={r.name}
                        onDeleted={() => onExpand(null)}
                      />
                    </td>
                  </tr>
                )}
              </Fragment>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

/** 迷你走势：只用归一化后的形状，不画轴 —— 榜单里它是「形状」不是「读数」。 */
function Spark({ nav, color }: { nav: { date: string; nav: number }[]; color: string }) {
  if (nav.length < 2) return <span className="dim">—</span>
  const base = nav[0].nav || 1
  const vals = nav.map((n) => n.nav / base)
  const lo = Math.min(...vals)
  const hi = Math.max(...vals)
  const span = hi - lo || 1
  const W = 76
  const H = 20
  const d = vals
    .map((v, i) => {
      const x = (i / (vals.length - 1)) * W
      const y = H - ((v - lo) / span) * H
      return `${i === 0 ? 'M' : 'L'}${x.toFixed(1)},${y.toFixed(1)}`
    })
    .join(' ')
  return (
    <svg width={W} height={H} className="spark" aria-hidden="true">
      <path d={d} stroke={color} fill="none" strokeWidth={1.4} />
    </svg>
  )
}

/**
 * 净值叠加图：起点归一 = 1，收益前 8 名。
 *
 * 用 alignSeries 把各账户按日期并集前值填充 —— LineChart 假设所有序列
 * 长度一致，直接喂原始 nav 会按索引对齐，把 A 的 3 月画到 B 的 5 月。
 */
export function CompareChart({ rows }: { rows: CompareRow[] }) {
  const ranked = [...rows]
    .filter((r) => r.nav.length > 0)
    .sort((a, b) => (b.pnl_pct ?? -1e9) - (a.pnl_pct ?? -1e9))
    .slice(0, 8)

  const [hidden, setHidden] = useState<Set<string>>(new Set())
  const shown = ranked.filter((r) => !hidden.has(r.account))
  const { dates, series } = alignSeries(shown)

  if (ranked.length < 2) return null

  return (
    <div className="cmp-chart">
      <div className="cmp-legend scroll-col">
        {ranked.map((r, i) => {
          const last = r.nav[r.nav.length - 1]?.nav
          const first = r.nav[0]?.nav || 1
          const norm = last ? last / first : null
          const off = hidden.has(r.account)
          return (
            <button
              key={r.account}
              className={'cmp-legend-item' + (off ? ' off' : '')}
              title={off ? '点击显示' : '点击隐藏'}
              onClick={() =>
                setHidden((p) => {
                  const next = new Set(p)
                  if (next.has(r.account)) next.delete(r.account)
                  else next.add(r.account)
                  return next
                })
              }
            >
              <i style={{ background: CMP_COLORS[i % CMP_COLORS.length] }} />
              <span>{r.name}</span>
              <b className={'num ' + tone(norm == null ? null : norm - 1)}>
                {norm == null ? '—' : `${norm >= 1 ? '+' : ''}${((norm - 1) * 100).toFixed(2)}%`}
              </b>
            </button>
          )
        })}
      </div>
      <div className="cmp-chart-area">
        {series.length ? (
          <LineChart
            series={series.map((s) => ({
              label: s.row.name,
              // 颜色按收益排名取，图例点击隐藏后不重新分配
              color:
                CMP_COLORS[
                  ranked.findIndex((r) => r.account === s.row.account) % CMP_COLORS.length
                ],
              points: dates.map((d, j) => ({ date: d, value: s.values[j] })),
            }))}
            format={(v) => v.toFixed(4)}
            axisFormat={(v) => v.toFixed(2)}
          />
        ) : (
          <div className="chart-empty">点击上方图例显示曲线</div>
        )}
      </div>
    </div>
  )
}

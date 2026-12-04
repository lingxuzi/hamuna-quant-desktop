import { useMemo, useState } from 'react'
import type { ScreenerRow } from '../lib/api'
import { pct, tone } from '../lib/format'
/**
 * 候选股表。
 *
 * 列是固定的 6 列，不做列定制 —— 定制器是完整版的能力，lite 里
 * 选股结果只需要「哪只票、多少钱、涨多少、几分」。失效行（今日曾命中、
 * 现在不命中）整行降透明 + 左标，避免和新命中的票混读。
 */

type SortKey = 'score' | 'change_pct' | 'close' | 'amount' | 'turnover_rate'

interface Col {
  key: SortKey | null
  label: string
  right?: boolean
  width?: number
}

const COLS: Col[] = [
  { key: null, label: '代码', width: 92 },
  { key: null, label: '名称' },
  { key: 'close', label: '现价', right: true, width: 78 },
  { key: 'change_pct', label: '涨幅', right: true, width: 84 },
  { key: 'amount', label: '成交额', right: true, width: 90 },
  { key: 'turnover_rate', label: '换手', right: true, width: 78 },
  { key: 'score', label: '评分', right: true, width: 72 },
]

/** 成交额分档：亿以上给一位小数，亿以下给万，避免 0.0123 这种读不出量级的数 */
function fmtAmount(v: number | null | undefined): string {
  if (v == null || !Number.isFinite(v)) return '—'
  const yi = v / 1e8
  if (yi >= 1) return yi.toFixed(1) + '亿'
  return (v / 1e4).toFixed(0) + '万'
}

export function PicksTable({
  rows,
  strategyNames,
  showStrategies,
  emptyText,
}: {
  rows: ScreenerRow[]
  /** symbol → 命中它的策略 id 列表（「全部策略」视图才有内容） */
  strategyNames: Map<string, string[]>
  showStrategies: boolean
  /** 空态文案由调用方给：「还没选策略」和「筛完是空」不是同一件事 */
  emptyText: string
}) {
  const [sort, setSort] = useState<{ key: SortKey; desc: boolean } | null>(null)

  const sorted = useMemo(() => {
    if (!sort) return rows
    const { key, desc } = sort
    const sign = desc ? -1 : 1
    return [...rows].sort((a, b) => {
      const av = Number(a[key] ?? -Infinity)
      const bv = Number(b[key] ?? -Infinity)
      return (av - bv) * sign
    })
  }, [rows, sort])

  const toggle = (key: SortKey) => {
    setSort((prev) =>
      prev?.key === key ? { key, desc: !prev.desc } : { key, desc: true },
    )
  }

  if (!rows.length) {
    return <div className="pane-empty">{emptyText}</div>
  }

  // 底部计数条放在滚动区外面：塞进 .picks-scroll 会跟着 550 行滚到看不见
  return (
    <>
      <div className="picks-scroll">
        <table className="picks">
          <thead>
            <tr>
              {COLS.map((c) => (
                <th
                  key={c.label}
                  className={
                    (c.right ? 'r' : '') + (c.key && sort?.key === c.key ? ' sorted' : '')
                  }
                  style={c.width ? { width: c.width } : undefined}
                >
                  {c.key ? (
                    <button className="th-sort" onClick={() => toggle(c.key as SortKey)}>
                      {c.label}
                      <i className="th-arrow">
                        {sort?.key === c.key ? (sort.desc ? '▼' : '▲') : ''}
                      </i>
                    </button>
                  ) : (
                    c.label
                  )}
                </th>
              ))}
              {showStrategies && <th>命中策略</th>}
            </tr>
          </thead>
          <tbody>
            {sorted.map((r, i) => {
              const expired = Boolean((r as ScreenerRow & { _expired?: boolean })._expired)
              const names = strategyNames.get(r.symbol) ?? []
              return (
                <tr
                  key={r.symbol}
                  className={expired ? 'expired' : undefined}
                  // 前 12 行错开落位，再往后同时进场 —— 550 行逐个延迟会让底部等太久
                  style={{ animationDelay: `${Math.min(i, 12) * 18}ms` }}
                >
                  <td className="num">{r.symbol}</td>
                  <td className="nm">
                    {r.name || '—'}
                    {expired && <i className="tag">失效</i>}
                  </td>
                  <td className="r num">{r.close != null ? r.close.toFixed(2) : '—'}</td>
                  <td className={'r num ' + tone(r.change_pct)}>{pct(r.change_pct)}</td>
                  <td className="r num">{fmtAmount(r.amount)}</td>
                  <td className="r num">
                    {r.turnover_rate != null ? r.turnover_rate.toFixed(1) + '%' : '—'}
                  </td>
                  <td className="r num">{r.score != null ? r.score.toFixed(1) : '—'}</td>
                  {showStrategies && (
                    <td className="strat-cell">
                      {names.length ? (
                        <>
                          <span className="tag on">{names[0]}</span>
                          {names.length > 1 && <span className="dim">+{names.length - 1}</span>}
                        </>
                      ) : (
                        '—'
                      )}
                    </td>
                  )}
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      <div className="picks-foot num dim">
        共 {rows.length} 只{sort ? ' · 已排序' : ' · 按评分降序'}
      </div>
    </>
  )
}

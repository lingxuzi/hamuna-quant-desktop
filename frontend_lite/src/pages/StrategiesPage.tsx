import { useMemo, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { TopBar } from '../components/TopBar'
import { Loading } from '../components/Loading'
import { Seg } from '../components/Seg'
import { api, ApiError, type StrategyDetail } from '../lib/api'
import { isQmtExportable, qmtStrategies } from '../lib/qmt'
import { isListable } from '../lib/strategyList'

/**
 * 策略列表管理。
 *
 * 工作台左栏只放「能导出 QMT」的策略 —— 那是回测的对象。这个页面管全库：
 * 看得到被 QMT 支持面挡在外面的（组合 / 旧版 Python / 分钟），也看得到 AI 草稿，
 * 还能批量删、重新加载。两页分工清楚，不把「管理」塞进「使用」。
 *
 * 删除的后端口径（strategy.py:1485/1498）：
 *   · 研究模板（research_only 且 source=custom）不可删
 *   · 只允许 custom / ai / composite 三个源
 *   · 被组合策略引用的会 409
 * 这里按同一口径提前挡，点下去才吃 400/403 是设计缺陷。
 */

const DELETABLE_SOURCES = new Set(['custom', 'ai', 'composite'])

type Tab = 'all' | 'qmt' | 'draft' | 'custom' | 'ai' | 'composite'
const TABS: { value: Tab; label: string }[] = [
  { value: 'all', label: '全部' },
  { value: 'qmt', label: '可导 QMT' },
  { value: 'draft', label: '草稿' },
  { value: 'custom', label: '自定义' },
  { value: 'ai', label: 'AI' },
  { value: 'composite', label: '叠加' },
]

const SOURCE_TEXT: Record<string, string> = {
  custom: '自定义',
  ai: 'AI',
  composite: '叠加',
}

export function StrategiesPage() {
  const qc = useQueryClient()
  const [tab, setTab] = useState<Tab>('all')
  const [search, setSearch] = useState('')
  const [checked, setChecked] = useState<Set<string>>(new Set())
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)

  // 三个周期各取一遍再合并：管理页不能漏掉只在分钟周期出现的策略
  const dailyStock = useQuery({
    queryKey: ['allStrategies', 'stock', '1d'],
    queryFn: () => api.strategies('stock', '1d'),
    staleTime: 30_000,
  })
  const dailyEtf = useQuery({
    queryKey: ['allStrategies', 'etf', '1d'],
    queryFn: () => api.strategies('etf', '1d'),
    staleTime: 30_000,
  })
  const minuteStock = useQuery({
    queryKey: ['allStrategies', 'stock', '1m'],
    queryFn: () => api.strategies('stock', '1m'),
    staleTime: 30_000,
  })

  const all = useMemo(() => {
    const seen = new Set<string>()
    const out: StrategyDetail[] = []
    for (const s of [
      ...(dailyStock.data?.strategies ?? []),
      ...(dailyEtf.data?.strategies ?? []),
      ...(minuteStock.data?.strategies ?? []),
    ]) {
      if (seen.has(s.id)) continue
      seen.add(s.id)
      out.push(s)
    }
    return out
  }, [dailyStock.data, dailyEtf.data, minuteStock.data])

  const q = search.trim().toLowerCase()
  const visible = useMemo(
    () =>
      all.filter((s) => {
        if (tab === 'qmt' && !isQmtExportable(s)) return false
        if (tab === 'draft' && !s.research_only) return false
        if (tab !== 'all' && tab !== 'qmt' && tab !== 'draft' && s.source !== tab) return false
        return q ? `${s.name} ${s.id} ${s.description}`.toLowerCase().includes(q) : true
      }),
    [all, tab, q],
  )

  const deletable = (s: StrategyDetail) =>
    !s.research_only && DELETABLE_SOURCES.has(s.source) && isListable(s)

  // 勾选里混了不可删的就剔掉 —— 让「全选」不会勾上删不了的行
  const toggle = (s: StrategyDetail) => {
    if (!deletable(s)) return
    setChecked((prev) => {
      const next = new Set(prev)
      if (next.has(s.id)) next.delete(s.id)
      else next.add(s.id)
      return next
    })
  }
  const toggleAll = () => {
    const ids = visible.filter(deletable).map((s) => s.id)
    const allOn = ids.length > 0 && ids.every((id) => checked.has(id))
    setChecked(allOn ? new Set() : new Set(ids))
  }

  const del = async () => {
    const ids = [...checked]
    if (!ids.length) return
    if (!confirm(`删除 ${ids.length} 个策略？源文件会一并移除，不可恢复。`)) return
    setBusy(true)
    setError('')
    setNotice('')
    const failed: string[] = []
    for (const id of ids) {
      try {
        await api.strategyDelete(id)
      } catch (e) {
        failed.push(`${id}：${e instanceof ApiError ? e.message : '删除失败'}`)
      }
    }
    setBusy(false)
    setChecked(new Set())
    if (failed.length) setError(`有 ${failed.length} 个未能删除 —— ${failed.join('；')}`)
    else setNotice(`已删除 ${ids.length} 个策略`)
    void qc.invalidateQueries({ queryKey: ['allStrategies'] })
    void qc.invalidateQueries({ queryKey: ['strategies'] })
  }

  const reload = async () => {
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const r = await api.strategyReload()
      setNotice(`已重新加载 ${r.count} 个策略`)
      void qc.invalidateQueries({ queryKey: ['allStrategies'] })
      void qc.invalidateQueries({ queryKey: ['strategies'] })
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '重新加载失败')
    } finally {
      setBusy(false)
    }
  }

  const loading = dailyStock.isPending || dailyEtf.isPending || minuteStock.isPending
  const qmtCount = qmtStrategies(all).length
  const allVisibleChecked = visible.filter(deletable).every((s) => checked.has(s.id)) &&
    visible.some(deletable)

  return (
    <div className="terminal">
      <TopBar />
      <main className="strat-page">
        <div className="strat-bar">
          <Seg
            value={tab}
            size="sm"
            options={TABS}
            onChange={(t) => {
              setTab(t)
              setChecked(new Set())
            }}
          />
          <input
            className="search strat-search"
            placeholder="搜索策略"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
          />
          <div className="spacer" />
          <span className="num dim" style={{ fontSize: 11 }}>
            {qmtCount}/{all.length} 可导 QMT
          </span>
          <button className="btn" disabled={busy} onClick={reload}>
            重新加载
          </button>
          <button className="btn danger" disabled={busy || !checked.size} onClick={del}>
            {busy ? '处理中…' : `删除${checked.size ? `（${checked.size}）` : ''}`}
          </button>
        </div>

        {error && <div className="banner">{error}</div>}
        {notice && (
          <div className="banner ok">
            <span>{notice}</span>
            <button className="link-btn" onClick={() => setNotice('')}>
              知道了
            </button>
          </div>
        )}

        <div className="strat-table">
          <table>
            <thead>
              <tr>
                <th style={{ width: 34 }}>
                  <input
                    type="checkbox"
                    className="strat-check"
                    aria-label="全选"
                    checked={allVisibleChecked}
                    onChange={toggleAll}
                  />
                </th>
                <th>策略</th>
                <th>来源</th>
                <th>执行后端</th>
                <th>周期</th>
                <th className="r">参数</th>
                <th>标签</th>
              </tr>
            </thead>
            <tbody>
              {loading && (
                <tr>
                  <td colSpan={7}>
                    <Loading text="加载中…" />
                  </td>
                </tr>
              )}
              {!loading &&
                visible.map((s) => {
                  const can = deletable(s)
                  return (
                    <tr key={s.id} className={checked.has(s.id) ? 'on' : ''}>
                      <td>
                        <input
                          type="checkbox"
                          className="strat-check"
                          aria-label={`选择 ${s.name}`}
                          checked={checked.has(s.id)}
                          disabled={!can}
                          onChange={() => toggle(s)}
                        />
                      </td>
                      <td>
                        <div className="strat-name-cell">
                          <b>{s.name}</b>
                          <span className="dim num">{s.id}</span>
                        </div>
                      </td>
                      <td>
                        <i className="tag">{SOURCE_TEXT[s.source] ?? s.source}</i>
                        {s.research_only && <i className="tag draft">草稿</i>}
                      </td>
                      <td>
                        {isQmtExportable(s) ? (
                          <i className="tag qmt">QMT</i>
                        ) : (
                          <span className="dim">{s.execution_backend}</span>
                        )}
                      </td>
                      <td className="num dim">{(s.timeframes ?? []).join('/') || '—'}</td>
                      <td className="r num">{s.params?.length ?? 0}</td>
                      <td className="dim strat-tags">{(s.tags ?? []).join(' · ') || '—'}</td>
                    </tr>
                  )
                })}
            </tbody>
          </table>
          {!loading && !visible.length && (
            <div className="pane-empty">{q ? '没有匹配的策略' : '这一类下没有策略'}</div>
          )}
        </div>
      </main>

      <footer className="statusbar">
        <span className="ok">● 策略库</span>
        <span>删除只移除源文件；被叠加策略引用的会被后端拒绝</span>
      </footer>
    </div>
  )
}

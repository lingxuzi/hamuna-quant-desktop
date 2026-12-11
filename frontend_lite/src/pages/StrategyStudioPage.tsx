import { useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { TopBar } from '../components/TopBar'
import { Loading } from '../components/Loading'
import { Seg } from '../components/Seg'
import { api, ApiError, type StrategyDetail } from '../lib/api'
import { isQmtExportable, qmtStrategies } from '../lib/qmt'
import { isListable } from '../lib/strategyList'
import type { TerminalTabKey } from '../lib/terminalTabs'
import { STRATEGY_SORTS, sortStrategies, type StrategySortKey } from '../lib/strategySort'
import { matchesStrategyQuery } from '../lib/strategySearch'
import { AiBuildDialog } from './AiBuildDialog'
import { EditorPage } from './EditorPage'

/**
 * 策略工作台 —— 策略库与编辑器合并成一页: 左栏是全库策略, 右栏是选中策略的代码。
 *
 * 为什么合并: 「管理策略」和「改策略」是同一件事的两头, 分两页就得来回切,
 * 而且切过去常常丢上下文 (要重新找那条策略)。左栏点一下, 右栏立刻出代码。
 *
 * 左栏管全库 (含组合 / 分钟 / AI 草稿这些不在回测池里的), 右栏就是原来的编辑器:
 * 改代码、校验、保存、AI 继续优化 (有代码时按钮显示「AI 优化」, 直接在现有代码上改)。
 *
 * 选中哪条策略写进 URL (?id=), 新建就是不带 id —— 深链能复现, 编辑器自己读同一个
 * URL 参数, 两边不用互传状态。
 */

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

const DELETABLE_SOURCES = new Set(['custom', 'ai', 'composite'])

/** 左栏宽度的持久化键 (跟应用其它 localStorage 一样按前缀区分) */
const RAIL_KEY = 'lite-studio-rail'
const RAIL_COLLAPSED_KEY = 'lite-studio-rail-collapsed'
/** 上次编辑的策略 id (切标签/重启后自动回到它) */
const LAST_KEY = 'lite-studio-last-id'
/** 排序方式与「最近编辑」时间戳 */
const SORT_KEY = 'lite-studio-sort'
const RECENT_KEY = 'lite-studio-recent'

export function StrategyStudioPage({ embedded = false, onSwitch }: {
  embedded?: boolean
  onSwitch?: (tab: TerminalTabKey, extra?: Record<string, string>) => void
} = {}) {
  const qc = useQueryClient()
  const [params, setParams] = useSearchParams()
  const [tab, setTab] = useState<Tab>('all')
  const [search, setSearch] = useState('')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)

  const selectedId = params.get('id')
  const aiAuto = params.get('ai') === '1'

  // 上次编辑的策略: 不带 id 进来 (比如切到「策略」标签) 时自动回到它,
  // 刷新/重启后也一样 —— 用户通常是在同一条策略上连续改。
  // 显式带 id 时以 URL 为准 (深链优先于记忆)。
  const restoredRef = useRef(false)
  useEffect(() => {
    if (restoredRef.current || selectedId) return
    restoredRef.current = true
    const last = localStorage.getItem(LAST_KEY)
    if (last) pick(last)
    // pick 每次 render 都是新函数, 这里只在挂载时跑一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedId])

  // 选中即记住 (含新建后保存回来的那条)
  useEffect(() => {
    if (selectedId) localStorage.setItem(LAST_KEY, selectedId)
  }, [selectedId])

  // 左栏宽度: 定宽 300px 在窄屏会把代码区挤没 —— 可拖拽调宽, 也能整栏收起。
  // 拖过的宽度记进 localStorage, 下次进来还是这个比例。
  const RAIL_MIN = 220
  const RAIL_MAX = 560
  const [railW, setRailW] = useState(() => {
    const raw = Number(localStorage.getItem(RAIL_KEY))
    return Number.isFinite(raw) && raw >= RAIL_MIN && raw <= RAIL_MAX ? raw : 300
  })
  const [collapsed, setCollapsed] = useState(() => {
    const saved = localStorage.getItem(RAIL_COLLAPSED_KEY)
    if (saved !== null) return saved === '1'
    // 没手动设过: 窄屏先收起, 否则左栏 + 编辑器的元信息栏会把代码区挤到没法定宽
    return window.innerWidth < 1180
  })
  const dragRef = useRef<{ startX: number; startW: number } | null>(null)

  const setRail = (w: number, persist = false) => {
    const next = Math.min(RAIL_MAX, Math.max(RAIL_MIN, Math.round(w)))
    setRailW(next)
    if (persist) localStorage.setItem(RAIL_KEY, String(next))
  }
  const toggleCollapse = () => {
    setCollapsed((prev) => {
      const next = !prev
      localStorage.setItem(RAIL_COLLAPSED_KEY, next ? '1' : '0')
      return next
    })
  }

  const [sortKey, setSortKey] = useState<StrategySortKey>(() => {
    const saved = localStorage.getItem(SORT_KEY)
    return saved === 'name' || saved === 'source' || saved === 'recent' ? saved : 'recent'
  })
  const [recent, setRecent] = useState<Record<string, number>>(() => {
    try {
      return JSON.parse(localStorage.getItem(RECENT_KEY) ?? '{}') as Record<string, number>
    } catch {
      return {}
    }
  })

  // 三个周期各取一遍再合并: 左栏是全库, 不能漏掉只在分钟周期出现的策略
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

  const q = search.trim()
  const visible = useMemo(
    () =>
      all.filter((s) => {
        if (tab === 'qmt' && !isQmtExportable(s)) return false
        if (tab === 'draft' && !s.research_only) return false
        if (tab !== 'all' && tab !== 'qmt' && tab !== 'draft' && s.source !== tab) return false
        // 搜索语法: 普通词模糊匹配, tag:/src: 是结构化过滤 (见 lib/strategySearch)
        return matchesStrategyQuery(s, q)
      }),
    [all, tab, q],
  )
  const sorted = useMemo(
    () => sortStrategies(visible, sortKey, recent),
    [visible, sortKey, recent],
  )

  const selected = useMemo(
    () => all.find((s) => s.id === selectedId) ?? null,
    [all, selectedId],
  )

  /** 选中一条策略: 只改 id, 顺手清掉 ai 标记 (否则每次点都弹 AI 面板) */
  /** 记下这条策略的最近编辑时间 (排序用) */
  const touch = (id: string) => {
    setRecent((prev) => {
      const next = { ...prev, [id]: Date.now() }
      localStorage.setItem(RECENT_KEY, JSON.stringify(next))
      return next
    })
  }

  const pick = (id: string | null) => {
    if (id) touch(id)
    const next = new URLSearchParams(params)
    if (id) next.set('id', id)
    else next.delete('id')
    next.delete('ai')
    setParams(next, { replace: true })
  }

  /** 直接让 AI 在这条策略上继续改: 带上 ai=1, 编辑器载入源码后自动开面板 */
  const pickAi = (id: string) => {
    const next = new URLSearchParams(params)
    next.set('id', id)
    next.set('ai', '1')
    setParams(next, { replace: true })
  }

  // ── 批量删除 ──
  // 后端口径 (strategy.py): 研究模板不可删; 只允许 custom/ai/composite; 被叠加引用的 409。
  // 这里按同一口径提前挡, 点下去才吃 403 是设计缺陷。
  const deletable = (s: StrategyDetail) =>
    !s.research_only && DELETABLE_SOURCES.has(s.source) && isListable(s)

  // 「新建策略」= 和完整版一样先弹窗 (AI 生成 / 自己写), 确定后代码进右栏编辑器
  const [newOpen, setNewOpen] = useState(false)
  const [seed, setSeed] = useState<{ code: string; name: string; description: string } | null>(null)
  const [seedVersion, setSeedVersion] = useState(0)

  const [checked, setChecked] = useState<Set<string>>(new Set())
  const toggle = (s: StrategyDetail) => {
    if (!deletable(s)) return
    setChecked((prev) => {
      const next = new Set(prev)
      if (next.has(s.id)) next.delete(s.id)
      else next.add(s.id)
      return next
    })
  }
  const allVisibleChecked =
    visible.some(deletable) && visible.filter(deletable).every((s) => checked.has(s.id))
  const toggleAll = () => {
    const ids = visible.filter(deletable).map((s) => s.id)
    setChecked(allVisibleChecked ? new Set() : new Set(ids))
  }

  const delChecked = async () => {
    const ids = [...checked]
    if (!ids.length) return
    if (!confirm(`删除 ${ids.length} 个策略？源文件会一并移除，不可恢复。`)) return
    setBusy(true)
    setError('')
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
    if (ids.includes(selectedId ?? '')) pick(null)
    void qc.invalidateQueries({ queryKey: ['allStrategies'] })
    void qc.invalidateQueries({ queryKey: ['strategies'] })
  }

  const del = async () => {
    if (!selected) return
    if (!confirm(`删除策略「${selected.name}」？源文件会一并移除，不可恢复。`)) return
    setBusy(true)
    setError('')
    try {
      await api.strategyDelete(selected.id)
      pick(null)
      void qc.invalidateQueries({ queryKey: ['allStrategies'] })
      void qc.invalidateQueries({ queryKey: ['strategies'] })
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '删除失败')
    } finally {
      setBusy(false)
    }
  }

  const reload = async () => {
    setBusy(true)
    setError('')
    try {
      await api.strategyReload()
      void qc.invalidateQueries({ queryKey: ['allStrategies'] })
      void qc.invalidateQueries({ queryKey: ['strategies'] })
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '重新加载失败')
    } finally {
      setBusy(false)
    }
  }

  const loading = dailyStock.isPending || dailyEtf.isPending || minuteStock.isPending
  const selectedDeletable = !!selected && deletable(selected)

  return (
    <div className="terminal">
      {embedded ? null : <TopBar />}
      <main
        className={'studio' + (collapsed ? ' rail-collapsed' : '')}
        style={{ ['--rail' as string]: (collapsed ? 0 : railW) + 'px' }}
      >
        {/* ── 左：策略库 ── */}
        <section className="pane">
          <div className="pane-head">
            <input
              type="checkbox"
              className="strat-check"
              aria-label="全选可删策略"
              title="全选可删策略"
              checked={allVisibleChecked}
              onChange={toggleAll}
            />
            <span>策略</span>
            <span className="num dim">{visible.length}/{all.length}</span>
            <select
              className="input bf-sort"
              aria-label="排序方式"
              value={sortKey}
              onChange={(e) => {
                const next = e.target.value as StrategySortKey
                setSortKey(next)
                localStorage.setItem(SORT_KEY, next)
              }}
            >
              {STRATEGY_SORTS.map((o) => (
                <option key={o.value} value={o.value}>
                  {o.label}
                </option>
              ))}
            </select>
            <button
              className="link-btn rail-toggle"
              title="收起左栏"
              onClick={toggleCollapse}
            >
              收起
            </button>
          </div>
          <div className="studio-search">
            <button className="btn primary" onClick={() => setNewOpen(true)}>
              新建策略
            </button>
            <input
              className="search"
              placeholder="搜索策略（支持 tag: / src:）"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
          </div>
          <Seg
            value={tab}
            size="sm"
            options={TABS}
            onChange={(t) => setTab(t)}
          />
          <div className="pane-list">
            {loading && <Loading text="加载中…" />}
            {sorted.map((s) => (
              // 外层用 div 而不是 button: 里面还有一个「AI 优化」按钮,
              // button 不能嵌套 button (浏览器会把它拆开, 点击也乱)
              <div
                key={s.id}
                role="button"
                tabIndex={0}
                className={
                  'strat-item' +
                  (s.id === selectedId ? ' on' : '') +
                  (checked.has(s.id) ? ' checked' : '')
                }
                onClick={() => pick(s.id)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    pick(s.id)
                  }
                }}
              >
                {/* 勾选框只给可删的: 研究模板/只读源不给点, 免得勾了删不掉 */}
                {deletable(s) ? (
                  <input
                    type="checkbox"
                    className="strat-check"
                    aria-label={`选择 ${s.name}`}
                    checked={checked.has(s.id)}
                    onClick={(e) => e.stopPropagation()}
                    onChange={() => toggle(s)}
                  />
                ) : (
                  <span className="strat-check-placeholder" aria-hidden />
                )}
                <span className="strat-name">
                  {s.name}
                  {s.research_only && <i className="tag draft">草稿</i>}
                  {isQmtExportable(s) ? <i className="tag qmt">QMT</i> : null}
                </span>
                <span className="strat-meta num">
                  <span className="dim">{SOURCE_TEXT[s.source] ?? s.source}</span>
                  <span className="dim">{(s.timeframes ?? []).join('/')}</span>
                  {/* 让 AI 直接在这条策略上继续改: 省得先选再点 AI */}
                  <button
                    className="strat-ai"
                    onClick={(e) => {
                      e.stopPropagation()
                      pickAi(s.id)
                    }}
                  >
                    AI 优化
                  </button>
                </span>
              </div>
            ))}
            {!loading && !visible.length && (
              <div className="pane-empty">{q ? '没有匹配的策略' : '这一类下没有策略'}</div>
            )}
          </div>
          <div className="pane-foot">
            {error && <div className="banner">{error}</div>}
            <button className="btn block" disabled={busy} onClick={reload}>
              重新加载策略
            </button>
            <div className="studio-foot-row">
              <button
                className="btn"
                disabled={!selected}
                onClick={() => selected && onSwitch?.('backtest', { select: selected.id })}
              >
                去回测
              </button>
              {checked.size ? (
                <button className="btn danger" disabled={busy} onClick={delChecked}>
                  {busy ? '删除中…' : `删除选中（${checked.size}）`}
                </button>
              ) : (
                <button className="btn danger" disabled={busy || !selectedDeletable} onClick={del}>
                  删除
                </button>
              )}
            </div>
          </div>
        </section>

        {/* 拖拽分隔条: 调左右比例; 双击恢复 300px */}
        <div
          className="studio-split"
          role="separator"
          aria-orientation="vertical"
          aria-label="调整策略列表宽度"
          onPointerDown={(e) => {
            dragRef.current = { startX: e.clientX, startW: railW }
            e.currentTarget.setPointerCapture(e.pointerId)
          }}
          onPointerMove={(e) => {
            const d = dragRef.current
            if (!d) return
            setRail(d.startW + (e.clientX - d.startX))
          }}
          onPointerUp={(e) => {
            if (!dragRef.current) return
            dragRef.current = null
            e.currentTarget.releasePointerCapture(e.pointerId)
            setRail(railW, true)
          }}
          onDoubleClick={() => setRail(300, true)}
        />

        {/* ── 右：代码 ── */}
        <section className="studio-code">
          {/* key 跟着策略走: 换策略 = 重新挂载编辑器 (载入新源码/对应草稿),
              不然编辑器内部的"已载入"标记会挡住第二次载入 */}
          <EditorPage
            key={(selectedId ?? 'new') + ':' + seedVersion}
            embedded
            onSwitch={onSwitch}
            onSaved={(id) => pick(id)}
            seed={seed ?? undefined}
          />
        </section>
      </main>

      {newOpen && (
        <AiBuildDialog
          strategyId=""
          defaultName=""
          defaultDescription=""
          newMode
          onClose={() => setNewOpen(false)}
          onSaved={(id) => {
            // 弹窗里直接存下了: 刷新列表并切到这条 (不再经过编辑器)
            setSeed(null)
            void qc.invalidateQueries({ queryKey: ['allStrategies'] })
            void qc.invalidateQueries({ queryKey: ['strategies'] })
            pick(id)
          }}
          onAccept={(code, meta) => {
            // 弹窗只负责"拿到一份代码"; 落定到编辑器, 命名/校验/保存都还走同一条链
            setSeed({
              code,
              name: meta.name ?? '',
              description: meta.description ?? '',
            })
            setSeedVersion((v) => v + 1)
            pick(null)
          }}
        />
      )}

      {collapsed && (
        <button className="rail-expand" title="展开左栏" onClick={toggleCollapse}>
          ▸ 策略
        </button>
      )}

      <footer className="statusbar">
        <span className="ok">● 策略工作台</span>
        <span>
          {selected ? `${selected.name}（${selected.id}）` : '新建策略'}
          {aiAuto ? ' · AI 优化模式' : ''}
        </span>
        <span className="spacer" />
        <span>{qmtStrategies(all).length} 可导 QMT</span>
      </footer>
    </div>
  )
}

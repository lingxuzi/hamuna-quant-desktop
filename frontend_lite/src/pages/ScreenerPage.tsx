import { useEffect, useMemo, useRef, useState } from 'react'
import type { TerminalTabKey } from '../lib/terminalTabs'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { TopBar } from '../components/TopBar'
import { Loading } from '../components/Loading'
import { Seg } from '../components/Seg'
import { StrategyCard } from '../components/StrategyCard'
import { PicksTable } from '../components/PicksTable'
import { StrategySettingsDialog } from './StrategySettingsDialog'
import { StrategyPoolDialog } from './StrategyPoolDialog'
import {
  api,
  ApiError,
  type ScreenerRow,
  type StrategyDetail,
} from '../lib/api'
import {
  applyFilter,
  countActiveFilters,
  defaultFilter,
  filterActive,
  BOARDS,
  type ScreenerFilter,
} from '../lib/screenerFilter'
import { FILTER_FIELDS, loadPool, savePool } from '../lib/screenerPrefs'
import { int } from '../lib/format'

/**
 * 策略选股。
 *
 * 使用习惯对齐 frontend_v2 的选股页，视觉走 lite 自己的终端皮肤：
 *   左栏 策略卡片（命中数 / 来源 / 周期），点一下就跑这一条
 *   中间 候选股表 + 结果口径条（当前策略 · 资产 · 周期 · 候选数）
 *   右栏 复查条件：筛选面板 + 结果概览
 *
 * 关键数据流（后端渐进式，不是同步阻塞）：
 *   run_all(summary_only) 立刻返回 → 慢策略进 pending，快策略先写缓存
 *   → cached-summary 轮询点亮每张卡片的命中数
 *   → 选中策略后取 cached-result，全部策略取 cached
 * 所以页面进入时不会卡在「转圈等全部算完」。
 */
export function ScreenerPage({ embedded = false, onSwitch }: {
  embedded?: boolean
  onSwitch?: (tab: TerminalTabKey, extra?: Record<string, string>) => void
} = {}) {
  const qc = useQueryClient()

  const [assetType, setAssetType] = useState<'stock' | 'etf'>('stock')
  const [tfFilter, setTfFilter] = useState<'all' | '1d' | '1m'>('all')
  const [activeId, setActiveId] = useState<string | null>(null)
  const [showAll, setShowAll] = useState(false)
  const [filter, setFilter] = useState<ScreenerFilter>(defaultFilter)
  const [showFilter, setShowFilter] = useState(false)
  const [error, setError] = useState('')
  // 策略池 / 设置两个弹层。设置只对当前选中策略开，所以带 id。
  const [showPool, setShowPool] = useState(false)
  const [settingsFor, setSettingsFor] = useState<string | null>(null)
  // 每个策略各记一份筛选条件，切回来不用重填
  const filterMap = useRef<Map<string, ScreenerFilter>>(new Map())
  // run_all 渐进式返回的待算策略（等待期间轮询摘要）
  const [pending, setPending] = useState<{ ids: string[]; taskId?: string } | null>(null)

  const dataStatusQ = useQuery({
    queryKey: ['dataStatus'],
    queryFn: api.dataStatus,
    staleTime: 60_000,
  })
  const asOf = dataStatusQ.data?.enriched?.latest_date ?? ''

  // 策略清单：日线 + 分钟一起取，卡片上标出周期
  const strategiesQ = useQuery({
    queryKey: ['screenerStrategies', assetType],
    queryFn: () => api.strategies(assetType, '1d'),
    staleTime: 60_000,
  })
  // 分钟策略不在 1d 列表里，单独再取一遍合并
  const minuteQ = useQuery({
    queryKey: ['screenerStrategies', assetType, '1m'],
    queryFn: () => api.strategies(assetType, '1m'),
    staleTime: 60_000,
  })

  const allStrategies = useMemo(() => {
    const seen = new Set<string>()
    const out: StrategyDetail[] = []
    for (const s of [...(strategiesQ.data?.strategies ?? []), ...(minuteQ.data?.strategies ?? [])]) {
      if (seen.has(s.id)) continue
      seen.add(s.id)
      out.push(s)
    }
    return out
  }, [strategiesQ.data, minuteQ.data])

  // ── 策略池 ──
  // 未存过 → 默认全选；存过 → 只保留仍然存在的 id（策略被删掉不该让卡片永远消失）
  const [pool, setPool] = useState<string[]>(() => loadPool() ?? [])
  const poolInited = useRef(false)
  useEffect(() => {
    if (poolInited.current || !allStrategies.length) return
    poolInited.current = true
    const ids = new Set(allStrategies.map((s) => s.id))
    const saved = loadPool()
    setPool(saved ? saved.filter((id) => ids.has(id)) : allStrategies.map((s) => s.id))
  }, [allStrategies])

  const togglePool = (id: string) => {
    setPool((prev) => {
      const next = prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]
      savePool(next)
      return next
    })
  }

  const applyPool = (next: string[]) => {
    setPool(next)
    savePool(next)
    // 池子变了，摘要要重算；自动跑由 dailyPool 签名变化触发，不必手动重置
    setPending(null)
  }

  const visiblePool = useMemo(() => {
    const ids = new Set(allStrategies.map((s) => s.id))
    return pool.filter((id) => ids.has(id))
  }, [pool, allStrategies])

  const strategyMap = useMemo(() => {
    const m = new Map<string, StrategyDetail>()
    for (const s of allStrategies) m.set(s.id, s)
    return m
  }, [allStrategies])

  // 周期筛选只影响卡片显示，不影响池本身与执行
  const displayPool = useMemo(
    () =>
      visiblePool.filter((id) => {
        if (tfFilter === 'all') return true
        const isMinute = strategyMap.get(id)?.timeframes?.includes('1m') ?? false
        return tfFilter === '1m' ? isMinute : !isMinute
      }),
    [visiblePool, strategyMap, tfFilter],
  )

  // 左栏列出全部策略（含未入池的，置灰），用户才看得见自己排除了什么。
  // 右栏池子只管勾选，不负责发现。
  const sidebarStrategies = useMemo(() => {
    const poolSet = new Set(visiblePool)
    return allStrategies
      .filter((s) => {
        if (tfFilter === 'all') return true
        const isMinute = s.timeframes?.includes('1m') ?? false
        return tfFilter === '1m' ? isMinute : !isMinute
      })
      .map((s) => ({ strategy: s, inPool: poolSet.has(s.id) }))
  }, [allStrategies, visiblePool, tfFilter])

  const dailyPool = useMemo(
    () =>
      visiblePool.filter((id) => !(strategyMap.get(id)?.timeframes?.includes('1m') ?? false)),
    [visiblePool, strategyMap],
  )

  const activeStrategy = activeId ? strategyMap.get(activeId) ?? null : null
  const activeIsMinute = activeStrategy?.timeframes?.includes('1m') ?? false

  // ── 命中数摘要（进入页面自动点亮） ──
  const summaryQ = useQuery({
    queryKey: ['screenerSummary'],
    queryFn: () => api.screenerCachedSummary(pending?.taskId),
    enabled: assetType === 'stock',
    // pending 还在时每 3s 拉一次；算完就停，不空转
    refetchInterval: pending ? 3000 : false,
  })

  // 摘要算完的策略逐个点亮。pending 为空（task.complete）时停止轮询。
  useEffect(() => {
    const task = summaryQ.data?.task
    if (!pending || !task) return
    if (task.complete || (task.pending.length === 0 && !pending.ids.length)) {
      setPending(null)
    }
  }, [summaryQ.data, pending])

  const hitCounts = useMemo(() => {
    const out: Record<string, number> = {}
    const results = summaryQ.data?.results ?? {}
    for (const [sid, v] of Object.entries(results)) out[sid] = v.total
    // pending 中的策略显示计算中，不给 0
    for (const sid of pending?.ids ?? []) delete out[sid]
    return out
  }, [summaryQ.data, pending])

  const computingIds = useMemo(() => new Set(pending?.ids ?? []), [pending])

  // ── 进入页面自动跑一遍策略池（已有当日缓存时是秒回） ──
  const runAll = useMutation({
    mutationFn: () =>
      api.screenerRunAll({
        as_of: asOf || null,
        strategy_ids: dailyPool,
        asset_type: assetType,
        timeframe: '1d',
        ensure: false,
      }),
    onMutate: () => setError(''),
    onSuccess: (r) => {
      if (r.pending?.length) {
        const ids = new Set([...(r.pending ?? []), ...Object.keys(r.results)])
        setPending({ ids: [...ids], taskId: r.task_id })
      }
      void qc.invalidateQueries({ queryKey: ['screenerSummary'] })
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : '策略扫描失败'),
  })

  // 策略池就绪后自动跑一次；之后只在用户点「重跑」时再跑
  const autoRan = useRef('')
  useEffect(() => {
    if (!dailyPool.length || !asOf) return
    const sig = dailyPool.join(',') + assetType
    if (autoRan.current === sig) return
    autoRan.current = sig
    runAll.mutate()
    // runAll 是稳定的 mutation 对象，不参与依赖
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [dailyPool, asOf, assetType])

  // ── 单策略明细 ──
  const singleQ = useQuery({
    queryKey: ['screenerResult', activeId, asOf],
    queryFn: () => api.screenerCachedResult(activeId as string),
    enabled: assetType === 'stock' && !showAll && !!activeId && !activeIsMinute,
  })

  // ── 全部策略明细 ──
  const allQ = useQuery({
    queryKey: ['screenerCachedAll', asOf],
    queryFn: api.screenerCached,
    enabled: assetType === 'stock' && showAll,
  })

  // 选中策略的结果只在 as_of 与当前数据日一致时才算数
  const singleResult = useMemo(() => {
    const d = singleQ.data
    if (!d?.result || d.result.as_of !== asOf) return null
    return d.result
  }, [singleQ.data, asOf])

  // 失效行：今日曾命中、当前已不命中 → 追加在末尾并灰显
  const expiredRows = useMemo(() => {
    const ever = singleQ.data?.today_ever_rows
    if (!ever || !singleResult) return []
    const cur = new Set(singleResult.rows.map((r) => r.symbol))
    return Object.entries(ever)
      .filter(([sym]) => !cur.has(sym))
      .map(([, row]) => ({ ...row, _expired: true }))
  }, [singleQ.data, singleResult])

  // 单策略视图的行
  const singleRows = useMemo(() => {
    if (!singleResult) return []
    return [...singleResult.rows, ...expiredRows]
  }, [singleResult, expiredRows])

  // 全部策略视图：按 symbol 去重合并，同时记下每只票被谁命中
  const { allRows, symbolStrategies } = useMemo(() => {
    const d = allQ.data
    if (!d || d.as_of !== asOf) {
      return { allRows: [] as ScreenerRow[], symbolStrategies: new Map<string, string[]>() }
    }
    const map = new Map<string, string[]>()
    const seen = new Set<string>()
    const rows: ScreenerRow[] = []
    for (const [sid, r] of Object.entries(d.results)) {
      if (r.as_of !== asOf) continue
      for (const row of r.rows) {
        const arr = map.get(row.symbol)
        if (arr) arr.push(sid)
        else map.set(row.symbol, [sid])
        if (!seen.has(row.symbol)) {
          seen.add(row.symbol)
          rows.push(row)
        }
      }
    }
    return { allRows: rows, symbolStrategies: map }
  }, [allQ.data, asOf])

  // 单策略视图也要显示命中它的其它策略
  const singleSymbolStrategies = useMemo(() => {
    const m = new Map<string, string[]>()
    for (const [sym, ids] of Object.entries(singleQ.data?.strategy_ids_by_symbol ?? {})) {
      m.set(sym, ids)
    }
    return m
  }, [singleQ.data])

  // 应用筛选 + 默认按评分降序
  const displayRows = useMemo(() => {
    const base = showAll ? allRows : singleRows
    const filtered = applyFilter(base, filter)
    if (filterActive(filter)) return filtered
    // 未筛选时失效行排在最后，不搅乱评分序
    return [...filtered].sort((a, b) => {
      const ae = (a as ScreenerRow & { _expired?: boolean })._expired ? 1 : 0
      const be = (b as ScreenerRow & { _expired?: boolean })._expired ? 1 : 0
      if (ae !== be) return ae - be
      return (b.score ?? -Infinity) - (a.score ?? -Infinity)
    })
  }, [showAll, allRows, singleRows, filter])

  const pick = (id: string) => {
    // 切策略时把当前筛选存进该策略名下，切回来再恢复
    if (activeId) filterMap.current.set(activeId, filter)
    setShowAll(false)
    setActiveId(id)
    setFilter(filterMap.current.get(id) ?? defaultFilter)
  }

  const pickAll = () => {
    if (activeId) filterMap.current.set(activeId, filter)
    setShowAll(true)
    setActiveId(null)
    setFilter(defaultFilter)
  }

  const resetFilter = () => {
    setFilter(defaultFilter)
    if (activeId) filterMap.current.delete(activeId)
  }

  const activeCount = showAll ? allRows.length : singleResult?.rows.length ?? 0
  const totalPoolHits = displayPool.reduce((sum, id) => sum + (hitCounts[id] ?? 0), 0)
  const isRunning = runAll.isPending || (pending?.ids.length ?? 0) > 0
  const isLoadingRows =
    (showAll && allQ.isPending) || (!showAll && !!activeId && singleQ.isPending)

  const currentLabel = showAll
    ? '全部策略'
    : activeStrategy?.name ?? '未选择策略'
  const timeframeLabel = showAll
    ? tfFilter === '1m'
      ? '分钟'
      : tfFilter === '1d'
        ? '日线'
        : '全部'
    : activeIsMinute
      ? '分钟'
      : '日线'

  const poolSummary = `${visiblePool.length}/${allStrategies.length}`

  return (
    <div className="terminal">
      {embedded ? null : <TopBar />}
      <main className="wb screener">
        {/* ── 左：策略 ── */}
        <section className="pane">
          <div className="pane-head">
            <span>策略</span>
            <span className="num dim">{poolSummary}</span>
          </div>

          <div className="tool-row">
            <Seg
              value={assetType}
              size="sm"
              options={[
                { value: 'stock', label: '股票' },
                { value: 'etf', label: 'ETF' },
              ]}
              onChange={(t) => {
                setAssetType(t)
                setActiveId(null)
                setShowAll(false)
                autoRan.current = ''
              }}
            />
            <Seg
              value={tfFilter}
              size="sm"
              options={[
                { value: 'all', label: '全部' },
                { value: '1d', label: '日线' },
                { value: '1m', label: '分钟' },
              ]}
              onChange={setTfFilter}
            />
          </div>

          <div className="pane-list">
            <button
              className={'strat-item all' + (showAll ? ' on' : '')}
              onClick={pickAll}
            >
              <span className="strat-name">全部策略</span>
              <span className="strat-meta num">
                <span className="dim">ALL · {displayPool.length}</span>
                {allRows.length > 0 && <span className="hit-n">{allRows.length}</span>}
              </span>
            </button>

            {strategiesQ.isPending && <Loading text="加载中…" />}
            {strategiesQ.isError && (
              <div className="pane-empty">策略列表加载失败，请重试。</div>
            )}

            {!strategiesQ.isPending &&
              sidebarStrategies.map(({ strategy, inPool }) => (
                <StrategyCard
                  key={strategy.id}
                  strategy={strategy}
                  active={!showAll && activeId === strategy.id}
                  count={hitCounts[strategy.id]}
                  expiredCount={
                    // 只有当前选中策略才有失效数（其余策略没有明细）
                    !showAll && activeId === strategy.id ? expiredRows.length : undefined
                  }
                  computing={computingIds.has(strategy.id)}
                  disabled={runAll.isPending}
                  inPool={inPool}
                  onClick={() => pick(strategy.id)}
                />
              ))}

            {!strategiesQ.isPending && !sidebarStrategies.length && (
              <div className="pane-empty">当前周期筛选下没有策略</div>
            )}
          </div>

          <div className="pane-foot">
            <button
              className="btn primary block"
              onClick={() => runAll.mutate()}
              disabled={isRunning || !dailyPool.length}
            >
              {isRunning ? '扫描中…' : '重跑选中'}
            </button>
            <button className="btn block" onClick={() => setShowPool(true)}>
              策略池
            </button>
          </div>
        </section>

        {/* ── 中：候选股 ── */}
        <section className="center">
          <div className="center-head">
            <h2>{currentLabel}</h2>
            <span className="sc-meta num">
              {assetType === 'stock' ? '股票' : 'ETF'} · {timeframeLabel}
            </span>
            {isRunning && <span className="dim pulse sm">算命中…</span>}
            <div className="spacer" />
            {!showAll && activeId && (
              <>
                <button className="btn sm" onClick={() => setSettingsFor(activeId)}>
                  设置
                </button>
                <button
                  className="link-btn"
                  onClick={() => onSwitch?.('strategies', { id: activeId })}
                >
                  编辑代码
                </button>
              </>
            )}
            <button
              className={'btn sm' + (filterActive(filter) ? ' on-soft' : '')}
              onClick={() => setShowFilter((v) => !v)}
              disabled={!activeCount}
            >
              筛选
              {filterActive(filter) && <i className="badge">{countActiveFilters(filter)}</i>}
            </button>
          </div>

          {error && <div className="banner">{error}</div>}

          {/* 结果口径条：这一屏的数字是按什么口径算出来的 */}
          <div className="sc-bar">
            <span className="min-w-0">
              命中 <b className="num accent">{int(activeCount)}</b> 只
              {filterActive(filter) && displayRows.length !== activeCount && (
                <span className="dim"> / 筛后 {displayRows.length}</span>
              )}
              <span className="dim">
                {' '}
                · {displayPool.length} 个策略
                {!showAll && totalPoolHits > 0 && ` · 共 ${totalPoolHits} 只`}
              </span>
            </span>
            <div className="spacer" />
            {filterActive(filter) && (
              <button className="link-btn" onClick={resetFilter}>
                清除筛选
              </button>
            )}
          </div>

          {showFilter && (
            <FilterPanel value={filter} onChange={setFilter} onReset={resetFilter} />
          )}

          <div className="picks-area">
            {isLoadingRows ? (
              <Loading text="读取结果…" />
            ) : (
              <PicksTable
                rows={displayRows}
                // 表格里要中文名，不是策略 id。id 是文件名，用户认的是名字。
                strategyNames={
                  showAll
                    ? nameOfIds(symbolStrategies, strategyMap)
                    : nameOfIds(singleSymbolStrategies, strategyMap)
                }
                showStrategies={showAll}
                emptyText={
                  !showAll && !activeId
                    ? '点左侧任意策略查看它今天命中的股票'
                    : filterActive(filter)
                      ? '当前筛选条件下没有股票'
                      : '该策略今天没有命中'
                }
              />
            )}
          </div>
        </section>

        {/* ── 右：复查 ── */}
        <section className="pane right">
          <div className="pane-head">
            <span>复查</span>
          </div>
          <div className="side-body">
            <div className="sect">策略池</div>
            <div className="pool-list">
              {allStrategies.map((s) => (
                <label key={s.id} className="pool-item">
                  <input
                    type="checkbox"
                    checked={pool.includes(s.id)}
                    onChange={() => togglePool(s.id)}
                  />
                  <span className="pool-name">{s.name}</span>
                  {hitCounts[s.id] != null && (
                    <span className="num dim">{hitCounts[s.id]}</span>
                  )}
                </label>
              ))}
              {!allStrategies.length && <div className="pane-empty">暂无策略</div>}
            </div>

            <div className="sect">概览</div>
            <div className="probe-params">
              <div className="probe-param">
                <span>数据日</span>
                <b className="num">{asOf || '—'}</b>
              </div>
              <div className="probe-param">
                <span>候选</span>
                <b className="num">{int(activeCount)}</b>
              </div>
              <div className="probe-param">
                <span>失效</span>
                <b className="num">{singleResult ? expiredRows.length : '—'}</b>
              </div>
              <div className="probe-param">
                <span>口径</span>
                <b>{showAll ? '全部策略 · 去重' : activeStrategy ? '单策略' : '—'}</b>
              </div>
            </div>
          </div>
        </section>
      </main>

      <footer className="statusbar">
        <span className={isRunning ? '' : 'ok'}>
          {isRunning ? '● 后台计算中' : '● 结果就绪'}
        </span>
        <span>
          {showAll
            ? '全部策略按股票去重，同一只票只出现一次'
            : '点左侧策略即切换，失效行来自今日曾命中'}
        </span>
      </footer>

      {showPool && (
        <StrategyPoolDialog
          pool={pool}
          onConfirm={applyPool}
          onClose={() => setShowPool(false)}
        />
      )}
      {settingsFor && (
        <StrategySettingsDialog
          strategyId={settingsFor}
          onClose={() => setSettingsFor(null)}
          onSaved={() => {
            // 参数 / 过滤变了，命中集必然变 —— 清掉待算状态并触发一次重扫
            setPending(null)
            void qc.invalidateQueries({ queryKey: ['screenerSummary'] })
            void qc.invalidateQueries({ queryKey: ['screenerResult'] })
            void qc.invalidateQueries({ queryKey: ['screenerCachedAll'] })
            runAll.mutate()
          }}
        />
      )}
    </div>
  )
}

/**
 * symbol → 策略显示名。后端给的是 id，表格里必须换成 name ——
 * `broken_board_recovery` 这种串是文件名，不是给用户读的。
 */
function nameOfIds(
  raw: Map<string, string[]>,
  map: Map<string, StrategyDetail>,
): Map<string, string[]> {
  const out = new Map<string, string[]>()
  for (const [sym, ids] of raw) out.set(sym, ids.map((id) => map.get(id)?.name ?? id))
  return out
}

/** 复查面板：和 v2 的筛选面板同一套条件，只换外观 */
function FilterPanel({
  value,
  onChange,
  onReset,
}: {
  value: ScreenerFilter
  onChange: (f: ScreenerFilter) => void
  onReset: () => void
}) {
  const set = (key: keyof ScreenerFilter, v: string) => onChange({ ...value, [key]: v })
  const toggleBoard = (board: string) => {
    const next = value.boards.includes(board)
      ? value.boards.filter((b) => b !== board)
      : [...value.boards, board]
    onChange({ ...value, boards: next })
  }

  return (
    <div className="filter-panel">
      <div className="filter-head">
        <span className="sect">筛选条件</span>
        <span className="spacer" />
        {filterActive(value) && (
          <button className="link-btn" onClick={onReset}>
            清空
          </button>
        )}
      </div>

      <div className="filter-boards">
        {BOARDS.map((b) => (
          <button
            key={b}
            className={'chip' + (value.boards.includes(b) ? ' on' : '')}
            onClick={() => toggleBoard(b)}
          >
            {b}
          </button>
        ))}
        <button
          className={'chip' + (value.excludeST ? ' on' : '')}
          onClick={() => onChange({ ...value, excludeST: !value.excludeST })}
        >
          排除 ST
        </button>
      </div>

      <div className="filter-grid">
        {FILTER_FIELDS.map((f) => (
          <div key={f.label} className="filter-row">
            <span className="filter-lb">{f.label}</span>
            <input
              className="input num"
              type="number"
              placeholder="最小"
              step={f.step}
              value={value[f.min]}
              onChange={(e) => set(f.min, e.target.value)}
            />
            {f.max && (
              <>
                <span className="filter-tilde">~</span>
                <input
                  className="input num"
                  type="number"
                  placeholder="最大"
                  step={f.step}
                  value={value[f.max]}
                  onChange={(e) => set(f.max as keyof ScreenerFilter, e.target.value)}
                />
              </>
            )}
            {f.unit && <span className="filter-unit">{f.unit}</span>}
          </div>
        ))}
      </div>
      <div className="filter-note">输入即生效</div>
    </div>
  )
}


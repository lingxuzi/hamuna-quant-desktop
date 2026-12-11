import { useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import type { TerminalTabKey } from '../lib/terminalTabs'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { TopBar } from '../components/TopBar'
import { Loading } from '../components/Loading'
import { LineChart } from '../components/LineChart'
import { Modal } from '../components/Modal'
import {
  api,
  ApiError,
  type BacktestEvidence,
  type StrategyBacktestResult,
  type StrategyDetail,
} from '../lib/api'
import { pct, rawPct, fixed, int, tone } from '../lib/format'
import { isQmtExportable } from '../lib/qmt'
import { backtestTask, buildOverrides, startBacktest } from '../lib/strategyTasks'
import { recallStrategyResult, rememberStrategyResult } from '../lib/backtestResults'
import { SweepDialog } from './SweepDialog'

/** 后端 delete_strategy 允许删除的源 (strategy.py:1498)。内置种子不在其中。 */
const DELETABLE_SOURCES = new Set(['custom', 'ai', 'composite'])

// 用本地日期而非 toISOString：容器 UTC 会把东八区的「今天」算成昨天
function today(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

/** 回测默认取 10 年。写死年份会随时间推移越来越短，所以按当天倒推。
 *
 *  从 `today` 字符串反推而不是再调一次 `new Date()`：两次取「今天」跨过午夜
 *  会算出不同的日子，起止日期不再是整 10 年。 */
function tenYearsAgo(todayStr: string): string {
  const [y, m, d] = todayStr.split('-')
  return `${Number(y) - 10}-${m}-${d}`
}

const TODAY = today()
const DEFAULT_START = tenYearsAgo(TODAY)

export function WorkbenchPage({ embedded = false, onSwitch }: {
  embedded?: boolean
  onSwitch?: (tab: TerminalTabKey, extra?: Record<string, string>) => void
} = {}) {
  const qc = useQueryClient()
  // 编辑器保存后带 ?select=<id> 回来，直接把刚写的策略选中，省得在列表里找
  const [query, setQuery] = useSearchParams()
  const [selectedId, setSelectedId] = useState<string | null>(query.get('select'))
  // 从编辑器保存回来时给一次落地确认；saved 参数从地址栏摘掉，刷新不再重复弹。
  // select 要留着，否则关掉提示会把用户重新推回列表第一条。
  const [justSaved, setJustSaved] = useState(query.get('saved') === '1')
  const dismissSaved = () => {
    setJustSaved(false)
    const next = new URLSearchParams(query)
    next.delete('saved')
    setQuery(next, { replace: true })
  }
  useEffect(() => {
    if (!justSaved) return
    const t = window.setTimeout(dismissSaved, 6000)
    return () => window.clearTimeout(t)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [justSaved])

  const [filter, setFilter] = useState('')
  const [start, setStart] = useState(DEFAULT_START)
  const [end, setEnd] = useState(TODAY)
  const [maxPositions, setMaxPositions] = useState(10)
  const [capital, setCapital] = useState(1_000_000)
  const [params, setParams] = useState<Record<string, number | string | boolean>>({})
  const [error, setError] = useState('')
  const [sweepMode, setSweepMode] = useState<'robust' | 'walkforward' | null>(null)
  const [evidenceOpen, setEvidenceOpen] = useState(false)
  const [symbolsOpen, setSymbolsOpen] = useState(false)

  const task = backtestTask.useTask()
  // 当前任务跑的是哪个策略: 任务结果属于它, 不属于别人 —— 切策略后不能拿
  // 上一份结果配新策略的标题。
  const runStrategyRef = useRef<string | null>(null)
  // 选中策略自己那份结果 (内存里有就用, 没有去后端取上次存的那份)
  const [savedResult, setSavedResult] = useState<StrategyBacktestResult | null>(null)
  const taskResult = task?.result ?? null

  const strategiesQ = useQuery({
    queryKey: ['strategies'],
    queryFn: () => api.strategies('stock', '1d'),
    staleTime: 30_000,
  })

  // 只留能导 QMT 的 —— 跑完导不出去的策略在 lite 里没有意义
  const list = useMemo(
    () => (strategiesQ.data?.strategies ?? []).filter(isQmtExportable),
    [strategiesQ.data],
  )

  // 刷新/切页后接回未结束的回测
  useEffect(() => {
    backtestTask.tryReconnect((qs) => `/api/backtest/strategy/stream?${qs}`)
  }, [])

  // 回测跑完: 按策略存一份 (后端也落盘了, 刷新页面后还能取回)
  useEffect(() => {
    if (taskResult && runStrategyRef.current) {
      rememberStrategyResult(runStrategyRef.current, taskResult)
    }
  }, [taskResult])

  // 新保存的策略按字母序可能排在列表下方，选中了却在视口外 —— 用户以为没存上。
  // 只在带 select 进入时滚一次，免得每次点列表都跳。
  const listBox = useRef<HTMLDivElement>(null)
  useEffect(() => {
    const id = query.get('select')
    if (!id || !strategiesQ.data) return
    const el = listBox.current?.querySelector('.strat-item.on')
    el?.scrollIntoView({ block: 'nearest' })
    // 只在数据首次到达时对齐，之后用户自己滚动不打扰
  }, [strategiesQ.data])
  const visible = useMemo(
    () =>
      filter.trim()
        ? list.filter((s) => (s.name + s.id).toLowerCase().includes(filter.trim().toLowerCase()))
        : list,
    [list, filter],
  )

  const selected: StrategyDetail | null =
    list.find((s) => s.id === selectedId) ?? (visible[0] ?? null)

  // 当前显示的策略 (selectedId 为空时是列表第一条)。结果按策略各存各的:
  // 换策略时换回该策略自己那份 —— 内存里有就直接用, 没有去后端取上次存的那份
  // (后端按策略存了最近一次结果, 刷新页面后也在)。
  useEffect(() => {
    const id = selected?.id
    if (!id) {
      setSavedResult(null)
      return
    }
    const cached = recallStrategyResult(id)
    setSavedResult(cached)
    if (cached) return
    let alive = true
    void api
      .strategyLastResult(id)
      .then((payload) => {
        if (!alive) return
        rememberStrategyResult(id, payload.result)
        setSavedResult(payload.result)
      })
      .catch(() => {
        /* 没存过 (404): 正常, 静默 */
      })
    return () => {
      alive = false
    }
  }, [selected?.id])

  // 显示哪份结果: 任务结果属于「跑它的那个策略」, 选中的是别的策略就不能拿它冒充
  const result =
    taskResult && runStrategyRef.current === selected?.id ? taskResult : savedResult

  const running = Boolean(task?.isPending)

  const run = () => {
    if (!selected) return
    setError('')
    runStrategyRef.current = selected.id
    startBacktest({
      strategy_id: selected.id,
      start,
      end,
      max_positions: maxPositions,
      initial_capital: capital,
      // 未覆盖的参数固定为策略当前值，basic_filter / 信号 / 风控一并带入，
      // 否则跑的是被剥光配置的裸策略，和编辑器里那份对不上
      params: Object.keys(params).length ? params : (selected.params_defaults as Record<string, unknown>),
      overrides: buildOverrides(selected),
    })
  }

  const exportQmt = async () => {
    if (!selected) return
    setError('')
    try {
      const blob = await api.strategyQmtExport(selected.id, {
        amount: Math.round(capital / Math.max(maxPositions, 1)),
        maxPositions,
        entryFill: 'open_t+1',
        universe: '沪深A股',
        accountId: '',
        liveTrade: false,
      })
      downloadBlob(blob, `${selected.id}.py`)
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '导出失败')
    }
  }

  const del = async () => {
    if (!selected) return
    if (!confirm(`删除策略「${selected.name}」？源文件会一并移除，不可恢复。`)) return
    setError('')
    try {
      await api.strategyDelete(selected.id)
      // 删掉的正是当前选中项: 先清选中, 列表刷新后会自动落到第一项
      setSelectedId(null)
      setParams({})
      backtestTask.clear()
      void qc.invalidateQueries({ queryKey: ['strategies'] })
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '删除失败')
    }
  }

  // 换策略: 只清参数覆盖, 不清结果 —— 结果按策略各存各的 (见上面的 effect),
  // 切回来拿回自己那份, 不会拿 A 的结果配 B 的标题。
  const pick = (s: StrategyDetail) => {
    setSelectedId(s.id)
    setParams({})
    setError('')
    backtestTask.clear()
  }

  const canExport = selected ? isQmtExportable(selected) : false
  // 后端只允许删 custom/ai/composite 且非研究模板的源 (strategy.py:1485/1498),
  // 这里同口径挡一道, 免得用户点下去才吃 400/403。
  const canDelete = Boolean(
    selected && !selected.research_only && DELETABLE_SOURCES.has(selected.source),
  )
  const errText = error || task?.error || ''

  return (
    <div className="terminal">
      {embedded ? null : <TopBar />}
      <main className="wb">
        {/* ── 左：策略 ── */}
        <section className="pane">
          <div className="pane-head">
            <span>策略</span>
            <span className="num dim">{list.length}</span>
          </div>
          <input
            className="search"
            placeholder="搜索策略"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
          />
          <div className="pane-list" ref={listBox}>
            {strategiesQ.isPending && <Loading text="加载中…" />}
            {strategiesQ.isError && (
              <div className="pane-empty">策略列表加载失败：{msgOf(strategiesQ.error)}</div>
            )}
            {visible.map((s) => (
              <button
                key={s.id}
                className={'strat-item' + (s.id === selected?.id ? ' on' : '')}
                onClick={() => pick(s)}
              >
                <span className="strat-name">
                  {s.name}
                  {s.research_only && <i className="tag draft">草稿</i>}
                  <i className="tag qmt">QMT</i>
                </span>
                <span className="strat-meta num">
                  <span className="dim">{s.tags[0] ?? '选股'}</span>
                  <span className="dim">{s.timeframes.join('/')}</span>
                </span>
              </button>
            ))}
            {!strategiesQ.isPending && !visible.length && (
              <div className="pane-empty">
                {filter.trim() ? '没有匹配的策略' : '没有可导出 QMT 的策略'}
              </div>
            )}
          </div>
          {/* 策略池外的策略（组合/旧版/分钟）在这里一键重新加载 —— 后台改了文件不用重启 */}
          <div className="pane-foot">
            <button
              className="btn block"
              onClick={async () => {
                try {
                  await api.strategyReload()
                  void qc.invalidateQueries({ queryKey: ['strategies'] })
                } catch (e) {
                  setError(e instanceof ApiError ? e.message : '重新加载失败')
                }
              }}
            >
              重新加载策略
            </button>
          </div>
        </section>

        {/* ── 中：图表 + 指标 + 明细 ── */}
        <section className="center">
          <div className="center-head">
            <h2>{selected?.name ?? '未选择策略'}</h2>
            {result && <span className="num dim">{result.run_id.slice(0, 8)}</span>}
            <div className="spacer" />
            {result && <span className="num dim">耗时 {fixed(result.elapsed_ms / 1000, 1)}s</span>}
            {result && (
              <button className="link-btn" onClick={() => setEvidenceOpen(true)}>
                核查报告
              </button>
            )}
            {!!result?.per_symbol_stats?.length && (
              <button className="link-btn" onClick={() => setSymbolsOpen(true)}>
                分标的统计
              </button>
            )}
            {/* 看回测结果时最常接的动作就是「改一改再跑」，入口放这里而不是回顶部栏 */}
            {selected && (
              <button
                className="link-btn"
                onClick={() => onSwitch?.('strategies', { id: selected.id })}
              >
                编辑代码
              </button>
            )}
          </div>

          {justSaved && (
            <div className="banner ok">
              <span>策略已保存</span>
              <button className="link-btn" onClick={dismissSaved}>
                知道了
              </button>
            </div>
          )}
          {errText && <div className="banner">{errText}</div>}

          <div className="chart-area">
            <ChartBlock result={result} running={running} progress={task?.progress ?? null} />
          </div>

          <StatsBlock result={result} />

          <TradesBlock result={result} />
        </section>

        {/* ── 右：参数 + 导出 ── */}
        <section className="pane right">
          <div className="pane-head">
            <span>参数</span>
            <span className="num dim">{selected?.id ?? '—'}</span>
          </div>

          <div className="params">
            <div className="fld">
              <label>起始日期</label>
              <input className="input" type="date" value={start} onChange={(e) => setStart(e.target.value)} />
            </div>
            <div className="fld">
              <label>结束日期</label>
              <input className="input" type="date" value={end} onChange={(e) => setEnd(e.target.value)} />
            </div>
            <div className="fld">
              <label>初始资金</label>
              <input
                className="input"
                type="number"
                min={10_000}
                step={100_000}
                value={capital}
                onChange={(e) => setCapital(Number(e.target.value) || 0)}
              />
            </div>
            <div className="fld">
              <label>最大持仓</label>
              <input
                className="input"
                type="number"
                min={1}
                max={200}
                value={maxPositions}
                onChange={(e) => setMaxPositions(Math.max(1, Number(e.target.value) || 1))}
              />
            </div>

            {selected?.params?.length ? <div className="divider" /> : null}
            {selected?.params?.length ? <div className="sect">策略参数</div> : null}
            {selected?.params?.map((p) => (
              <ParamField
                key={p.id}
                def={p}
                value={params[p.id] ?? p.default}
                onChange={(v) => setParams((prev) => ({ ...prev, [p.id]: v }))}
              />
            ))}
          </div>

          <div className="acts">
            {running ? (
              <button className="btn lg block danger" onClick={() => backtestTask.stop()}>
                停止回测
              </button>
            ) : (
              <button className="btn primary lg block" disabled={!selected} onClick={run}>
                运行回测
              </button>
            )}
            <div className="act-pair">
              <button className="btn" disabled={!selected || running} onClick={() => setSweepMode('robust')}>
                稳健优化
              </button>
              <button
                className="btn"
                disabled={!selected || running}
                onClick={() => setSweepMode('walkforward')}
              >
                滚动检验
              </button>
            </div>
            <button className="btn lg block" disabled={!selected || !canExport} onClick={exportQmt}>
              导出 QMT 脚本
            </button>
            {/* 只对可删除的源开放 —— 研究模板和内置种子删不掉, 后端会 403/400,
                与其让用户点了才报错, 不如直接不出现。 */}
            {canDelete && (
              <button className="btn lg block danger" disabled={running} onClick={del}>
                删除策略
              </button>
            )}
          </div>
        </section>
      </main>

      <footer className="statusbar">
        <span className="ok">● 调度器运行中</span>
        <span>{running ? '回测进行中，可切页，回来后自动接上' : '回测与导出由后端计算，本页只读状态'}</span>
      </footer>

      {sweepMode && selected && (
        <SweepDialog
          mode={sweepMode}
          strategy={selected}
          start={start}
          end={end}
          onClose={() => setSweepMode(null)}
          onApplied={() => void qc.invalidateQueries({ queryKey: ['strategies'] })}
        />
      )}

      {evidenceOpen && result && (
        <EvidenceDialog runId={result.run_id} onClose={() => setEvidenceOpen(false)} />
      )}

      {symbolsOpen && result && (
        <SymbolsDialog result={result} onClose={() => setSymbolsOpen(false)} />
      )}
    </div>
  )
}

// ── 子块 ────────────────────────────────────────────────

function ChartBlock({
  result,
  running,
  progress,
}: {
  result: StrategyBacktestResult | null
  running: boolean
  progress: { day: number; total: number; date: string; equity: number } | null
}) {
  if (running) {
    const pctDone = progress?.total ? (progress.day / progress.total) * 100 : 0
    return (
      <div className="chart-empty">
        <div style={{ width: 240 }}>
          <div className="sweep-progress-head">
            <span>回测中…</span>
            <span className="num dim">{progress ? `${progress.date} · ${progress.day}/${progress.total}` : ''}</span>
          </div>
          <div className="sweep-bar">
            <i style={{ width: `${pctDone}%` }} />
          </div>
        </div>
      </div>
    )
  }
  if (!result) return <div className="chart-empty">选择策略并运行回测</div>

  // 净值曲线归一到 1 起步，和基准同尺可比
  const base = result.equity_curve[0]?.value || 1
  const equity = result.equity_curve.map((p) => ({ date: p.date, value: p.value / base }))
  const benchBase = result.benchmark_curve?.[0]?.value || 1
  const bench = (result.benchmark_curve ?? []).map((p) => ({ date: p.date, value: p.value / benchBase }))

  return (
    <>
      <div className="legend">
        <span>
          <i className="line-accent" />
          策略净值
        </span>
        {bench.length > 1 && (
          <span>
            <i className="line-bench" />
            基准
          </span>
        )}
        <span className="spacer" />
        <span className="dim">{totalTrades(result)} 笔交易</span>
      </div>
      <LineChart
        series={[
          { label: '策略', color: 'var(--accent)', points: equity },
          ...(bench.length > 1
            ? [{ label: '基准', color: 'var(--tx-3)', dashed: true, points: bench }]
            : []),
        ]}
        format={(v) => v.toFixed(2)}
      />
    </>
  )
}

/**
 * 评估面板 —— 字段与完整版 (pages/backtest/StrategyBacktest.tsx) 同口径:
 * 引擎产的 stats 一样, 这里只是把同一组字段都摆出来, 不做精简。
 */
function StatsBlock({ result }: { result: StrategyBacktestResult | null }) {
  const s = result?.stats ?? {}
  // 老结果 (后端补基准统计之前存的) 没有 benchmark_return/excess —— 用曲线现算,
  // 免得历史回测打开后这两格永远是「—」
  const benchCloses = (result?.benchmark_curve ?? [])
    .map((b) => b.close)
    .filter((c): c is number => typeof c === 'number' && c > 0)
  const benchFromCurve =
    benchCloses.length >= 2 ? benchCloses[benchCloses.length - 1] / benchCloses[0] - 1 : undefined
  const benchReturn = s.benchmark_return ?? benchFromCurve
  const excess =
    s.excess ??
    (typeof s.total_return === 'number' && typeof benchReturn === 'number'
      ? s.total_return - benchReturn
      : undefined)
  const items: { label: string; value: string; cls?: string }[] = [
    { label: '累计收益', value: pct(s.total_return), cls: tone(s.total_return) },
    { label: '年化', value: pct(s.annual_return), cls: tone(s.annual_return) },
    { label: '平均收益', value: pct(s.avg_return ?? s.avg_pnl), cls: tone(s.avg_return ?? s.avg_pnl) },
    { label: '中位数', value: pct(s.median_return ?? s.median_pnl), cls: tone(s.median_return ?? s.median_pnl) },
    { label: '胜率', value: rawPct(s.win_rate) },
    { label: '盈亏比', value: fixed(s.profit_factor, 2) },
    { label: '夏普', value: fixed(s.sharpe, 2) },
    { label: '索提诺', value: fixed(s.sortino, 2) },
    { label: '最大回撤', value: rawPct(s.max_drawdown), cls: 'dn' },
    { label: '超额(vs基准)', value: pct(excess), cls: tone(excess) },
    { label: '最终权益', value: int(s.final_equity) },
    { label: '平均持仓天数', value: fixed(s.avg_duration ?? s.avg_holding_days, 1) },
    { label: '交易笔数', value: int(s.n_trades) },
  ].map((it) => ({
    // 空态的值是「—」。最大回撤的 cls 恒为 dn，会把这条破折号染成绿色，
    // 看着像卡里多出一条绿线；没数值时就不着色。
    ...it,
    cls: it.value === '—' ? '' : it.cls,
  }))
  const extra: { label: string; value: string }[] = [
    { label: '候选样本', value: int(s.n_candidates) },
    { label: '信号天数', value: int(s.n_days) },
    { label: '日均候选', value: fixed(s.avg_daily_candidates, 1) },
    { label: '最佳', value: pct(s.best) },
    { label: '最差', value: pct(s.worst) },
    { label: '基准(上证)', value: pct(benchReturn) },
  ]
  return (
    <>
      <div className="kpis">
        {items.map((it) => (
          <div className="kpi" key={it.label}>
            <label>{it.label}</label>
            <b className={'num ' + (it.cls ?? '')}>{it.value}</b>
          </div>
        ))}
      </div>
      <div className="stats-extra">
        {extra.map((it) => (
          <span key={it.label}>
            {it.label} <b className="num">{it.value}</b>
          </span>
        ))}
      </div>
    </>
  )
}

/** 成交总笔数: 以引擎产出的计数为准 (与完整版同口径)。 */
function totalTrades(result: StrategyBacktestResult): number {
  return result.stats.n_trades ?? result.trades.length
}

/** 交易明细表 —— 内嵌面板与「查看全部」弹窗共用同一份列定义 */
function TradeRows({ rows }: { rows: StrategyBacktestResult['trades'] }) {
  return (
    <table>
      <thead>
        <tr>
          <th style={{ width: 96 }}>代码</th>
          <th>名称</th>
          <th className="r">开仓</th>
          <th className="r">平仓</th>
          <th className="r">持仓</th>
          <th className="r">收益率</th>
          <th>离场原因</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((t, i) => (
          <tr key={`${t.symbol}-${t.entry_date}-${i}`}>
            <td className="num">{t.symbol}</td>
            <td>{t.name ?? '—'}</td>
            <td className="r num">{t.entry_date}</td>
            <td className="r num">{t.exit_date}</td>
            <td className="r num">{t.duration} 天</td>
            <td className={'r num ' + tone(t.pnl_pct)}>{pct(t.pnl_pct)}</td>
            <td className="dim">{reasonText(t.exit_reason)}</td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}

/** 面板里只放最近这么多笔 —— 几千行铺在页面上既卡又没人往下翻 */
const TRADES_INLINE = 200

/** 弹窗里每次加载的条数 —— 滚动到底再续一页, 几千行一次渲染会卡 */
const TRADES_PAGE = 200

function TradesBlock({ result }: { result: StrategyBacktestResult | null }) {
  const [allOpen, setAllOpen] = useState(false)
  // 弹窗内已加载条数: 打开时重置为一页, 滚动到底部追加一页
  const [shown, setShown] = useState(TRADES_PAGE)
  const all = result ? [...result.trades].reverse() : []
  const rows = all.slice(0, TRADES_INLINE)
  const hidden = all.length - rows.length
  const allShown = all.slice(0, shown)
  const hasMore = shown < all.length
  return (
    <div className="trades">
      <div className="trades-head">
        <span>交易明细</span>
        <span className="num dim">
          {result ? `${totalTrades(result)} 笔` : '—'}
        </span>
        {hidden > 0 && result && (
          <button
            className="link-btn"
            onClick={() => {
              setShown(TRADES_PAGE) // 每次打开从第一页开始, 不带上一次的滚动深度
              setAllOpen(true)
            }}
          >
            查看全部（{totalTrades(result)}）
          </button>
        )}
      </div>
      <div className="trades-scroll">
        <TradeRows rows={rows} />
        {!rows.length && (
          <div className="pane-empty">{result ? '本次回测没有产生交易' : '运行回测后显示交易明细'}</div>
        )}
      </div>

      {allOpen && result && (
        <Modal
          title={`交易明细 · 全部 ${totalTrades(result)} 笔`}
          width={980}
          onClose={() => setAllOpen(false)}
          footer={
            <>
              <span className="dim" style={{ fontSize: 11 }}>
                按时间倒序（最近的在前）· 已显示 {allShown.length}/{all.length}
                {hasMore ? '，继续滚动加载' : ''}
              </span>
              <div className="spacer" />
              <button className="btn" onClick={() => setAllOpen(false)}>
                关闭
              </button>
            </>
          }
        >
          <div
            className="trades-all"
            // 滚动接近底部时追加一页; 用函数式更新避免闭包里拿到旧的 shown
            onScroll={(e) => {
              const el = e.currentTarget
              if (el.scrollHeight - el.scrollTop - el.clientHeight < 160) {
                setShown((n) => Math.min(all.length, n + TRADES_PAGE))
              }
            }}
          >
            <TradeRows rows={allShown} />
            {hasMore && (
              <div className="trades-more">
                已显示 {allShown.length}/{all.length}，继续滚动加载…
              </div>
            )}
          </div>
        </Modal>
      )}
    </div>
  )
}

/**
 * 分标的统计 —— 后端在每次回测里算好了 per_symbol_stats，这里只展示。
 *
 * 按收益率降序：一眼看出钱是哪些票赚的、又是哪些票亏的；同一标的笔数少时
 * 单笔大赚会把排名顶上去，所以笔数也一起列出来，避免误读。
 */
function SymbolsDialog({
  result,
  onClose,
}: {
  result: StrategyBacktestResult
  onClose: () => void
}) {
  const rows = [...(result.per_symbol_stats ?? [])].sort(
    (a, b) => b.total_return - a.total_return,
  )
  return (
    <Modal
      title={`分标的统计 · ${rows.length} 只`}
      width={820}
      onClose={onClose}
      footer={
        <>
          <span className="dim" style={{ fontSize: 11 }}>
            按累计收益率降序
          </span>
          <div className="spacer" />
          <button className="btn" onClick={onClose}>
            关闭
          </button>
        </>
      }
    >
      <div className="trades-all">
        <table>
          <thead>
            <tr>
              <th style={{ width: 110 }}>代码</th>
              <th className="r">笔数</th>
              <th className="r">累计收益</th>
              <th className="r">胜率</th>
              <th className="r">最佳</th>
              <th className="r">最差</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((p) => (
              <tr key={p.symbol}>
                <td className="num">{p.symbol}</td>
                <td className="r num">{p.n_trades}</td>
                <td className={'r num ' + tone(p.total_return)}>{pct(p.total_return)}</td>
                <td className="r num">{rawPct(p.win_rate)}</td>
                <td className={'r num ' + tone(p.best)}>{pct(p.best)}</td>
                <td className={'r num ' + tone(p.worst)}>{pct(p.worst)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {!rows.length && <div className="pane-empty">本次回测没有分标的统计</div>}
      </div>
    </Modal>
  )
}

const EVIDENCE_STATUS: Record<string, string> = {
  passed: '抽样未发现差异',
  failed: '检测到历史输出变化',
  partial: '部分检查未完成',
  error: '检查未完成',
  insufficient: '数据不足以检查',
  cancelled: '检查已取消',
}

/**
 * 核查报告：未来数据检查 + 版本指纹。
 *
 * 只声明界面要用的字段，完整报告可导出 JSON —— 长报告塞进弹层会把弹层变成
 * 第二个详情页，导出才是它该有的形态。
 */
function EvidenceDialog({ runId, onClose }: { runId: string; onClose: () => void }) {
  const q = useQuery({
    queryKey: ['evidence', runId],
    queryFn: () => api.strategyEvidence(runId),
    retry: 0,
    staleTime: 60_000,
  })

  const ev: BacktestEvidence | undefined = q.data
  const failed = ev?.lookahead?.status === 'failed'

  return (
    <Modal
      title="回测核查报告"
      width={720}
      onClose={onClose}
      footer={
        <>
          <span className="dim" style={{ fontSize: 11 }}>
            {ev ? `记录于 ${new Date(ev.created_at).toLocaleString('zh-CN')}` : ''}
          </span>
          <div className="spacer" />
          <button className="btn" onClick={onClose}>
            关闭
          </button>
          {ev && (
            <button className="btn" onClick={() => downloadJson(ev, `backtest-evidence-${runId}.json`)}>
              导出 JSON
            </button>
          )}
        </>
      }
    >
      {q.isPending && <Loading text="读取报告…" />}
      {q.isError && (
        <div className="pane-empty">
          该回测没有版本记录（旧结果不生成）。重新跑一次回测即可生成。
        </div>
      )}
      {ev && (
        <div className="evidence">
          <div className={'banner ' + (failed ? '' : 'ok')}>
            <span>未来数据检查：{EVIDENCE_STATUS[ev.lookahead?.status ?? ''] ?? ev.lookahead?.status ?? '—'}</span>
          </div>
          {failed && (
            <p className="evidence-note">
              改变未来数据后部分历史输出发生变化，请结合导出的差异记录排查策略或指标。
            </p>
          )}
          {ev.execution_timing?.status === 'failed' && (
            <p className="evidence-note">
              信号与成交时间关系异常，共 {ev.execution_timing?.differences ?? 0} 处。
            </p>
          )}
          {ev.strategy?.changed_during_run && (
            <p className="evidence-note">策略定义在回测期间发生变化，请重新回测确认。</p>
          )}

          <dl className="bind-kv-grid">
            <div>
              <dt>数据版本</dt>
              <dd className="num">{ev.data?.sha256?.slice(0, 20) ?? '—'}</dd>
            </div>
            <div>
              <dt>策略版本</dt>
              <dd className="num">{ev.strategy?.sha256?.slice(0, 20) ?? '—'}</dd>
            </div>
            <div>
              <dt>参数版本</dt>
              <dd className="num">{ev.config_sha256?.slice(0, 20) ?? '—'}</dd>
            </div>
            <div>
              <dt>执行后端</dt>
              <dd className="num">{ev.strategy?.backend ?? '—'}</dd>
            </div>
            <div className="wide">
              <dt>本次数据范围</dt>
              <dd>
                {Object.entries(ev.data?.datasets ?? {})
                  .slice(0, 8)
                  .map(([name, d]) => `${name} ${int(d.rows)} 行${d.start ? ` · ${d.start}~${d.end}` : ''}`)
                  .join('　')}
                {Object.keys(ev.data?.datasets ?? {}).length > 8 &&
                  `　共 ${Object.keys(ev.data?.datasets ?? {}).length} 批，完整范围见导出`}
              </dd>
            </div>
          </dl>

          <p className="evidence-note dim">
            抽样检查本次加载的输入、特征与信号，不是全时点无未来数据证明；供应商历史修订、
            历史股票池与静态维表的时点正确性需另行核实。
          </p>
        </div>
      )}
    </Modal>
  )
}

function ParamField({
  def,
  value,
  onChange,
}: {
  def: StrategyDetail['params'][number]
  value: number | string | boolean
  onChange: (v: number | string | boolean) => void
}) {
  if (def.type === 'bool') {
    return (
      <div className="fld">
        <label>{def.label}</label>
        <div
          className="switch"
          data-on={String(Boolean(value))}
          role="switch"
          aria-checked={Boolean(value)}
          tabIndex={0}
          onClick={() => onChange(!value)}
          onKeyDown={(e) => {
            if (e.key === ' ' || e.key === 'Enter') {
              e.preventDefault()
              onChange(!value)
            }
          }}
        />
      </div>
    )
  }
  if (def.type === 'select') {
    return (
      <div className="fld">
        <label>{def.label}</label>
        <select
          className="input"
          value={String(value)}
          onChange={(e) => onChange(e.target.value)}
          style={{ width: 130 }}
        >
          {(def.options ?? []).map((o) => (
            <option key={o} value={o}>
              {o}
            </option>
          ))}
        </select>
      </div>
    )
  }
  return (
    <div className="fld">
      <label>{def.label}</label>
      <input
        className="input"
        style={{ width: 130 }}
        type={def.type === 'string' ? 'text' : 'number'}
        min={def.min}
        max={def.max}
        step={def.step}
        value={String(value)}
        onChange={(e) =>
          onChange(def.type === 'string' ? e.target.value : Number(e.target.value))
        }
      />
    </div>
  )
}

// ── 工具 ────────────────────────────────────────────────

function msgOf(err: unknown): string {
  return err instanceof Error ? err.message : '未知错误'
}

function downloadBlob(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.click()
  URL.revokeObjectURL(url)
}

function downloadJson(value: unknown, filename: string) {
  downloadBlob(
    new Blob([JSON.stringify(value, null, 2)], { type: 'application/json;charset=utf-8' }),
    filename,
  )
}

/** 后端给的是引擎枚举（engine.py:207），界面说人话 */
const REASON_TEXT: Record<string, string> = {
  signal: '信号',
  stop_loss: '止损',
  take_profit: '止盈',
  trailing_stop: '移动止损',
  trailing_take_profit: '移动止盈',
  max_hold: '到期',
  end: '回测结束',
}

function reasonText(r: string): string {
  return REASON_TEXT[r] ?? (r || '—')
}

import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Modal } from '../components/Modal'
import { Loading } from '../components/Loading'
import { Seg } from '../components/Seg'
import { api, ApiError, type StrategyDetail } from '../lib/api'

/**
 * 策略池。lite 版对齐 v2 的能力边界：
 *   勾选 / 移出 · 上移下移 · 来源分页 · 搜索 · 周期筛选 · 发布 AI 草稿
 *
 * 不做拖拽：lite 不用 framer-motion，拖拽排序在这里只值一条依赖的代价，
 * 上下移按钮已经覆盖「调整扫描优先级」这个真实诉求。
 *
 * 池子只存浏览器（screenerPrefs），不进后端 —— 它是界面偏好。
 */

type SourceTab = 'all' | 'custom' | 'ai' | 'composite'
const TABS: { id: SourceTab; label: string }[] = [
  { id: 'all', label: '全部' },
  { id: 'custom', label: '自定义' },
  { id: 'ai', label: 'AI' },
  { id: 'composite', label: '叠加' },
]
const SOURCE_TEXT: Record<string, string> = { custom: '自定义', ai: 'AI', composite: '叠加' }

export function StrategyPoolDialog({
  pool,
  onConfirm,
  onClose,
}: {
  pool: string[]
  onConfirm: (next: string[]) => void
  onClose: () => void
}) {
  const qc = useQueryClient()
  const [original] = useState(() => [...new Set(pool)])
  const [draft, setDraft] = useState<string[]>(() => [...original])
  const [tab, setTab] = useState<SourceTab>('all')
  const [search, setSearch] = useState('')
  const [tf, setTf] = useState<'all' | '1d' | '1m'>('all')
  const [error, setError] = useState('')

  // 池子里可能有分钟策略 —— 两个周期各取一遍再合并（与选股页同一口径）
  const dailyQ = useQuery({
    queryKey: ['poolStrategies', '1d'],
    queryFn: () => api.strategies('stock', '1d'),
    staleTime: 30_000,
  })
  const minuteQ = useQuery({
    queryKey: ['poolStrategies', '1m'],
    queryFn: () => api.strategies('stock', '1m'),
    staleTime: 30_000,
  })

  const all = useMemo(() => {
    const seen = new Set<string>()
    const out: StrategyDetail[] = []
    for (const s of [...(dailyQ.data?.strategies ?? []), ...(minuteQ.data?.strategies ?? [])]) {
      if (seen.has(s.id)) continue
      seen.add(s.id)
      out.push(s)
    }
    return out
  }, [dailyQ.data, minuteQ.data])

  const map = useMemo(() => new Map(all.map((s) => [s.id, s])), [all])
  const selected = useMemo(() => new Set(draft), [draft])

  // api.strategies 已滤掉系统研究模板，这里再分公开 / AI 草稿两类
  const publicList = all.filter((s) => !s.research_only)
  const drafts = all.filter((s) => s.research_only && s.source === 'ai')

  const q = search.trim().toLowerCase()
  const matches = (s: StrategyDetail) =>
    (tab === 'all' || s.source === tab) &&
    (tf === 'all' || (s.timeframes?.length ? s.timeframes : ['1d']).includes(tf)) &&
    `${s.name} ${s.id} ${s.description}`.toLowerCase().includes(q)

  const visible = publicList.filter(matches)
  const visibleDrafts = drafts.filter(matches)
  const available = visible.filter((s) => !selected.has(s.id))

  // 已选里指向不存在策略的（被删了）标出来
  const invalid = all.length ? draft.filter((id) => !map.has(id)) : []

  const toggle = (id: string) =>
    setDraft((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]))
  const move = (from: number, offset: number) =>
    setDraft((prev) => {
      const to = from + offset
      if (to < 0 || to >= prev.length) return prev
      const next = [...prev]
      ;[next[from], next[to]] = [next[to], next[from]]
      return next
    })

  const publish = useMutation({
    mutationFn: (s: StrategyDetail) => api.strategyPublish(s.id),
    onMutate: () => setError(''),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['poolStrategies'] })
      void qc.invalidateQueries({ queryKey: ['strategies'] })
      void qc.invalidateQueries({ queryKey: ['screenerStrategies'] })
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : '发布失败'),
  })

  const changed = JSON.stringify(draft) !== JSON.stringify(original)
  const loading = dailyQ.isPending || minuteQ.isPending
  const loadError = dailyQ.isError || minuteQ.isError

  return (
    <Modal
      title="策略池"
      onClose={onClose}
      width={900}
      busy={publish.isPending}
      fixedBody
      footer={
        <>
          <span className="num dim" style={{ fontSize: 11 }}>
            已选 {draft.length} 项{changed ? ' · 有未保存的调整' : ''}
          </span>
          <div className="spacer" />
          <button className="btn" disabled={!changed || publish.isPending}
            onClick={() => setDraft([...original])}>
            还原
          </button>
          <button className="btn" disabled={publish.isPending} onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            disabled={!changed || invalid.length > 0 || publish.isPending}
            onClick={() => {
              onConfirm(draft)
              onClose()
            }}
          >
            保存策略池
          </button>
        </>
      }
    >
      {error && <div className="banner">{error}</div>}
      {loadError && (
        <div className="banner">策略列表加载失败，请检查连接后重试。</div>
      )}
      {invalid.length > 0 && (
        <div className="banner">
          有 {invalid.length} 项策略已不存在，移除后才能保存。
          <div className="spacer" />
          <button className="link-btn" onClick={() => setDraft((p) => p.filter((id) => !invalid.includes(id)))}>
            移除
          </button>
        </div>
      )}

      <div className="pool-grid">
        {/* 左：策略库 */}
        <div className="pool-lib">
          <div className="pool-tools">
            <input
              className="input"
              placeholder="搜索名称、ID 或描述"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
            />
            <Seg
              size="sm"
              value={tf}
              options={[
                { value: 'all', label: '全部周期' },
                { value: '1d', label: '日线' },
                { value: '1m', label: '分钟' },
              ]}
              onChange={setTf}
            />
          </div>

          <div className="pool-tabs">
            {TABS.map((t) => {
              const n = all.filter(
                (s) => (t.id === 'all' || s.source === t.id) && !s.research_only,
              ).length
              return (
                <button
                  key={t.id}
                  className={'chip' + (tab === t.id ? ' on' : '')}
                  onClick={() => setTab(t.id)}
                >
                  {t.label}
                  <span className="num dim"> {n}</span>
                </button>
              )
            })}
            <div className="spacer" />
            <button
              className="link-btn"
              disabled={!available.length}
              onClick={() => setDraft((prev) => [...new Set([...prev, ...available.map((s) => s.id)])])}
            >
              加入筛选结果 ({available.length})
            </button>
          </div>

          <div className="pool-scroll">
            {loading && <Loading text="读取策略…" />}
            {!loading &&
              visible.map((s) => {
                const on = selected.has(s.id)
                return (
                  <label key={s.id} className={'pool-row' + (on ? ' on' : '')}>
                    <input type="checkbox" checked={on} onChange={() => toggle(s.id)} />
                    <span className="pool-main">
                      <span className="pool-title">
                        {s.name}
                        <i className="tag">{SOURCE_TEXT[s.source] ?? s.source}</i>
                        {s.timeframes?.includes('1m') && <i className="tag">分钟</i>}
                      </span>
                      {s.description && <span className="pool-desc">{s.description}</span>}
                    </span>
                  </label>
                )
              })}
            {!loading && !visible.length && (
              <div className="pane-empty sm">
                {search || tab !== 'all' || tf !== 'all' ? '没有符合条件的策略' : '暂无策略'}
              </div>
            )}

            {visibleDrafts.length > 0 && (
              <>
                <div className="sect">AI 草稿 · 发布后可加入</div>
                {visibleDrafts.map((s) => (
                  <div key={s.id} className="pool-row draft">
                    <span className="pool-main">
                      <span className="pool-title">{s.name}</span>
                    </span>
                    <button
                      className="btn sm"
                      disabled={publish.isPending}
                      onClick={() => publish.mutate(s)}
                    >
                      {publish.isPending && publish.variables?.id === s.id ? '发布中…' : '发布'}
                    </button>
                  </div>
                ))}
              </>
            )}
          </div>
        </div>

        {/* 右：已选 + 排序 */}
        <div className="pool-sel">
          <div className="pool-sel-head">
            <span>已选</span>
            <span className="num dim">{draft.length}</span>
            <div className="spacer" />
            <button className="link-btn" disabled={!draft.length} onClick={() => setDraft([])}>
              清空
            </button>
          </div>
          <div className="pool-scroll">
            {!draft.length && <div className="pane-empty sm">尚未选择策略</div>}
            {draft.map((id, i) => {
              const s = map.get(id)
              return (
                <div key={id} className={'pool-row sel' + (s ? '' : ' bad')}>
                  <span className="num dim idx">{i + 1}</span>
                  <span className="pool-main">
                    <span className="pool-title">{s?.name ?? id}</span>
                    {!s && <span className="pool-desc">失效策略 · 已删除或尚未发布</span>}
                  </span>
                  <span className="pool-ops">
                    <button className="link-btn" disabled={i === 0} onClick={() => move(i, -1)}>
                      上移
                    </button>
                    <button className="link-btn" disabled={i === draft.length - 1} onClick={() => move(i, 1)}>
                      下移
                    </button>
                    <button className="link-btn" onClick={() => setDraft((p) => p.filter((x) => x !== id))}>
                      移出
                    </button>
                  </span>
                </div>
              )
            })}
          </div>
        </div>
      </div>
    </Modal>
  )
}

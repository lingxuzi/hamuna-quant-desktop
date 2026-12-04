import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { TopBar } from '../components/TopBar'
import { Loading } from '../components/Loading'
import { api, ApiError } from '../lib/api'
import { money, pct, tone } from '../lib/format'
import {
  type CompareRow,
  type CmpSort,
  type CmpSortKey,
  sortCompareRows,
  summarize,
} from '../lib/paperCompare'
import { CompareChart, CompareTable } from './paper/CompareTable'
import { BatchCreateDialog } from './paper/BatchCreateDialog'

/**
 * 模拟盘 · 多账户对比榜单。
 *
 * 主视图是榜单，不是某个账户 —— 模拟盘的用途是「拿几个策略同口径跑一段时间，
 * 看谁更能扛」，所以默认进来看到的是横向对比；账户明细点行展开，不跳页。
 *
 * 空态才出现「创建」的两个入口：批量建仓（推荐，同口径）与单账户。
 */
export function PaperPage() {
  const qc = useQueryClient()
  const [error, setError] = useState('')
  const [expanded, setExpanded] = useState<string | null>(null)
  const [sort, setSort] = useState<CmpSort>({ key: 'pnl_pct', desc: true })
  const [batchOpen, setBatchOpen] = useState(false)
  const [singleOpen, setSingleOpen] = useState(false)
  const [deleting, setDeleting] = useState<CompareRow | null>(null)

  // 60s 轻轮询：盘中自动跟单下单、盘后结算后榜单自然刷新。placeholderData
  // 保留旧数据，避免每次轮询把表打成加载态。
  const cmpQ = useQuery({
    queryKey: ['paperCompare'],
    queryFn: api.paperCompare,
    refetchInterval: 60_000,
    placeholderData: (prev) => prev,
  })

  const rows = useMemo(() => cmpQ.data?.accounts ?? [], [cmpQ.data])
  const sorted = useMemo(() => sortCompareRows(rows, sort), [rows, sort])
  const sum = summarize(rows)
  const feeRow = rows[0]?.fees

  const onSort = (k: CmpSortKey) =>
    setSort((s) => (s.key === k ? { key: k, desc: !s.desc } : { key: k, desc: k !== 'name' }))

  const freeze = useMutation({
    mutationFn: (r: CompareRow) => api.paperFreeze(r.status !== 'frozen', r.account),
    onMutate: () => setError(''),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: ['paperCompare'] })
      void qc.invalidateQueries({ queryKey: ['paperOverview'] })
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : '冻结操作失败'),
  })

  const remove = useMutation({
    mutationFn: (args: { row: CompareRow; force: boolean }) =>
      api.paperDeleteAccount(args.force, args.row.account),
    onMutate: () => setError(''),
    onSuccess: () => {
      setDeleting(null)
      setExpanded(null)
      void qc.invalidateQueries({ queryKey: ['paperCompare'] })
      void qc.invalidateQueries({ queryKey: ['paperAccounts'] })
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : '删除失败'),
  })

  return (
    <div className="broker">
      <TopBar />

      <main className="paper">
        {error && <div className="banner">{error}</div>}

        {/* 页面头：账户数 + 费用口径 + 三个动作 */}
        <div className="paper-head">
          <h1>模拟盘</h1>
          <span className="num dim">{rows.length} 个账户</span>
          <span className="num dim">
            费用{' '}
            {feeRow
              ? `${(feeRow.commission_pct * 10000).toFixed(1)}‱ / ${(feeRow.stamp_tax_pct * 1000).toFixed(1)}‰ / ${feeRow.slippage_bps}bp`
              : '—'}
          </span>
          <div className="spacer" />
          <button className="btn sm" onClick={() => cmpQ.refetch()} disabled={cmpQ.isFetching}>
            {cmpQ.isFetching ? '刷新中…' : '刷新'}
          </button>
          <button className="btn sm" onClick={() => setSingleOpen((v) => !v)}>
            单账户
          </button>
          <button className="btn sm primary" onClick={() => setBatchOpen(true)}>
            批量建仓
          </button>
        </div>

        {cmpQ.isPending && <Loading text="读取账户…" className="paper-empty" />}
        {cmpQ.isError && (
          <div className="paper-empty">
            对比数据加载失败
            <button className="link-btn" style={{ marginLeft: 8 }} onClick={() => cmpQ.refetch()}>
              重试
            </button>
          </div>
        )}

        {cmpQ.isSuccess && !rows.length && !singleOpen && (
          <div className="paper-empty">
            <div>还没有模拟账户。</div>
            <div className="dim" style={{ marginTop: 6, fontSize: 12 }}>
              批量建仓会用同一本金、同一费率给每个策略各开一个账户，跑一段时间后在这里比谁更能扛。
            </div>
            <div className="paper-empty-acts">
              <button className="btn primary lg" onClick={() => setBatchOpen(true)}>
                批量建仓
              </button>
              <button className="btn lg" onClick={() => setSingleOpen(true)}>
                单账户
              </button>
            </div>
          </div>
        )}

        {singleOpen && (
          <SingleAccountForm
            onDone={(id) => {
              setSingleOpen(false)
              setExpanded(id)
              void qc.invalidateQueries({ queryKey: ['paperCompare'] })
              void qc.invalidateQueries({ queryKey: ['paperAccounts'] })
            }}
            onCancel={() => setSingleOpen(false)}
            onError={(e) => setError(e instanceof ApiError ? e.message : '创建账户失败')}
          />
        )}

        {rows.length > 0 && (
          <>
            {/* 四个数字 */}
            <div className="paper-stats">
              <div className="pstat">
                <span>对比账户</span>
                <b className="num">{sum.count}</b>
              </div>
              <div className="pstat">
                <span>合计虚拟资产</span>
                <b className="num">{money(sum.totalAssets, 0)}</b>
              </div>
              <div className="pstat">
                <span>平均累计收益</span>
                <b className={'num ' + tone(sum.avgPct)}>
                  {sum.avgPct == null ? '—' : pct(sum.avgPct / 100)}
                </b>
              </div>
              <div className="pstat">
                <span>收益最高</span>
                <b className="accent">{sum.best?.name ?? '—'}</b>
                {sum.best && sum.best.pnl_pct != null && (
                  <i className={'tag ' + tone(sum.best.pnl_pct)}>{pct(sum.best.pnl_pct / 100)}</i>
                )}
              </div>
            </div>

            {rows.some((r) => r.estimating) && (
              <div className="dim" style={{ fontSize: 11 }}>
                总资产与收益为盘中实时估算，其余字段截至最近结算日。
              </div>
            )}

            <CompareChart rows={rows} />

            <div className="paper-sect">
              收益对比
              <span className="dim" style={{ fontSize: 11, marginLeft: 8 }}>
                点表头排序 · 点行展开账户操作
              </span>
            </div>
            <CompareTable
              rows={sorted}
              sort={sort}
              onSort={onSort}
              expanded={expanded}
              onExpand={setExpanded}
              onFreeze={(r) => freeze.mutate(r)}
              onDelete={setDeleting}
              freezing={freeze.isPending}
            />
          </>
        )}
      </main>

      {batchOpen && (
        <BatchCreateDialog
          onClose={() => setBatchOpen(false)}
          onCreated={(first) => {
            void qc.invalidateQueries({ queryKey: ['paperCompare'] })
            if (first) setExpanded(first)
          }}
        />
      )}

      {deleting && (
        <div className="sync-mask" role="dialog" aria-modal="true" onMouseDown={(e) => {
          if (e.target === e.currentTarget) setDeleting(null)
        }}>
          <div className="modal-card" style={{ maxWidth: 420 }}>
            <div className="modal-head">
              <b>删除账户</b>
              <button className="link-btn" onClick={() => setDeleting(null)}>
                关闭
              </button>
            </div>
            <div className="modal-body">
              <p style={{ margin: '0 0 8px' }}>
                删除「{deleting.name}」及其全部台账、持仓、净值与规则？不可恢复。
              </p>
              <p className="dim" style={{ margin: 0, fontSize: 12 }}>
                仍有持仓或待成交订单时会强制删除并一并丢弃。
              </p>
            </div>
            <div className="modal-foot">
              <div className="spacer" />
              <button className="btn" onClick={() => setDeleting(null)}>
                取消
              </button>
              <button
                className="btn danger"
                disabled={remove.isPending}
                onClick={() => remove.mutate({ row: deleting, force: true })}
              >
                {remove.isPending ? '删除中…' : '删除'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}

/** 单账户开户。批量建仓之外的口子：要自定义 id / 只开一个。 */
function SingleAccountForm({
  onDone,
  onCancel,
  onError,
}: {
  onDone: (accountId: string) => void
  onCancel: () => void
  onError: (e: unknown) => void
}) {
  const [id, setId] = useState('')
  const [name, setName] = useState('')
  const [cash, setCash] = useState('1000000')

  const create = useMutation({
    mutationFn: () =>
      api.paperAccountCreate({
        account_id: id.trim(),
        name: name.trim() || undefined,
        initial_cash: Number(cash),
      }),
    onSuccess: (r) => onDone(r.account.id),
    onError,
  })

  const idOk = /^[A-Za-z0-9_-]{1,32}$/.test(id.trim())
  const cashOk = Number(cash) > 0

  return (
    <div className="card acct-new">
      <div className="card-head">
        <b>新建模拟账户</b>
      </div>
      <div className="params">
        <div className="fld">
          <label>账户 ID</label>
          <input
            className="input"
            value={id}
            onChange={(e) => setId(e.target.value)}
            placeholder="字母、数字、下划线、短横线"
            maxLength={32}
          />
        </div>
        <div className="fld">
          <label>账户名称</label>
          <input
            className="input"
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="留空同 ID"
          />
        </div>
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
      </div>
      <div className="acts">
        <button
          className="btn primary lg"
          disabled={create.isPending || !idOk || !cashOk}
          onClick={() => create.mutate()}
        >
          {create.isPending ? '创建中…' : '创建'}
        </button>
        <button className="btn lg" disabled={create.isPending} onClick={onCancel}>
          取消
        </button>
      </div>
    </div>
  )
}

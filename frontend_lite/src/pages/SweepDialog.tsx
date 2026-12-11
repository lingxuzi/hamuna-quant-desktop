import { useEffect, useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Modal } from '../components/Modal'
import { api, ApiError, type StrategyDetail } from '../lib/api'
import {
  GRID_MAX_COMBINATIONS,
  PRIMARY_OBJECTIVES,
  candidateCount,
  sweepable,
  useParamSweep,
} from '../lib/paramSweep'
import {
  buildOverrides,
  robustTask,
  startRobust,
  startWalkForward,
  walkforwardTask,
  type RobustProgress,
  type WFProgress,
} from '../lib/strategyTasks'
import { fixed, pct, rawPct } from '../lib/format'

/**
 * 参数优化 / 滚动样本外检验。
 *
 * 两条流协议同构（SSE + job_key + cancel），差异只在「怎么切时间窗」和
 * 「结果怎么读」，所以共用一个弹层而不是两个几乎一样的页面：
 *   · 稳健优化 —— 把区间切成 K 段互不重叠的验证窗，每组参数在每段上独立评估，
 *     按 R = 0.6×中位 + 0.4×最差 排名。多段行情都好的参数才配当冠军。
 *   · 滚动检验 —— 每折训练区间网格优化选参，再在紧邻的测试区间做样本外验证。
 *     样本内漂亮、样本外崩，就是过拟合。
 *
 * 两者都必须把「未扫描参数 + 当前策略配置」一起带进请求，否则优化的是被剥光
 * 配置的裸策略，结果对不上用户实际回测的那一份。
 */

const CONVERGENCE: Record<string, string> = {
  unanimous: '各段冠军一致',
  majority: '冠军多数收敛',
  scattered: '冠军散落 · 参数不稳',
  no_data: '无有效段',
}
const PLATEAU: Record<string, string> = {
  plateau: '参数高原 · 选择不敏感',
  slope: '缓坡',
  peak: '孤峰 · 过拟合警报',
  isolated: '邻居无效',
}

export function SweepDialog({
  mode,
  strategy,
  start,
  end,
  onClose,
  onApplied,
}: {
  mode: 'robust' | 'walkforward'
  strategy: StrategyDetail
  start: string
  end: string
  onClose: () => void
  onApplied: () => void
}) {
  const isRobust = mode === 'robust'
  const task = isRobust ? robustTask.useTask() : walkforwardTask.useTask()
  const store = isRobust ? robustTask : walkforwardTask
  // 两条流的进度结构不同（稳健优化多 best_score），按模式取；共用的只有 done/total
  const prog = task?.progress as (RobustProgress & WFProgress) | null | undefined

  // 只放当前这一个策略进候选集：优化对象就是工作台选中的那个，不需要再选一次
  const list = useMemo(() => [strategy], [strategy])
  const sweep = useParamSweep(list, () => store.clear())
  useEffect(() => {
    sweep.selectStrategy(strategy.id)
    // 只在挂载时按当前策略初始化一次
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [strategy.id])

  const [objective, setObjective] = useState('sortino')
  const [mode2, setMode2] = useState<'position' | 'full'>('position')
  const [kSegments, setKSegments] = useState(4)
  const [trainDays, setTrainDays] = useState(252)
  const [testDays, setTestDays] = useState(63)
  const [stepDays, setStepDays] = useState(63)
  const [applying, setApplying] = useState(false)
  const [applyMsg, setApplyMsg] = useState('')

  // 刷新/重开弹层：接回未结束的任务
  useEffect(() => {
    store.tryReconnect((qs) =>
      isRobust ? `/api/backtest/optimize-robust/stream?${qs}` : `/api/backtest/walkforward/stream?${qs}`,
    )
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 两条预览返回结构不同（段 vs 折），各自一个 query —— 合成一个会让返回值是
  // 两个形状的 union，下游每处都得再收窄一次。
  const previewEnabled = !!start && !!end && start < end
  const robustPreviewQ = useQuery({
    queryKey: ['robustPreview', start, end, kSegments],
    queryFn: () => api.robustPreview(start, end, kSegments),
    enabled: isRobust && previewEnabled,
    retry: false,
    staleTime: 30_000,
  })
  const wfPreviewQ = useQuery({
    queryKey: ['wfPreview', start, end, trainDays, testDays, stepDays],
    queryFn: () => api.walkforwardPreview(start, end, trainDays, testDays, stepDays),
    enabled: !isRobust && previewEnabled && trainDays > 0 && testDays > 0 && stepDays > 0,
    retry: false,
    staleTime: 30_000,
  })

  const canRun =
    !!start && !!end && start < end && sweep.combos > 0 && sweep.combos <= GRID_MAX_COMBINATIONS &&
    !sweep.gridError && !task?.isPending

  const run = () => {
    const base = {
      strategy_id: strategy.id,
      param_grid: sweep.buildGrid(),
      objective,
      params: (strategy.params_defaults ?? {}) as Record<string, unknown>,
      overrides: buildOverrides(strategy),
      start,
      end,
      mode: mode2,
    }
    store.clear()
    setApplyMsg('')
    if (isRobust) startRobust({ ...base, k_segments: kSegments, min_trades_total: 30 })
    else startWalkForward({ ...base, train_days: trainDays, test_days: testDays, step_days: stepDays })
  }

  const apply = async (params: Record<string, unknown>) => {
    setApplying(true)
    setApplyMsg('')
    try {
      const merged: Record<string, unknown> = { ...(strategy.params_defaults ?? {}) }
      for (const p of strategy.params) if (!(p.id in merged)) merged[p.id] = p.default
      Object.assign(merged, params)
      await api.strategySaveConfig(strategy.id, { ...buildOverrides(strategy), params: merged })
      setApplyMsg('已写入策略配置，可在编辑器里还原')
      onApplied()
    } catch (e) {
      setApplyMsg(e instanceof ApiError ? e.message : '应用失败')
    } finally {
      setApplying(false)
    }
  }

  const busy = Boolean(task?.isPending)

  return (
    <Modal
      title={isRobust ? `稳健优化 · ${strategy.name}` : `滚动样本外检验 · ${strategy.name}`}
      width={1120}
      fixedBody
      busy={busy}
      onClose={onClose}
      footer={
        <>
          <span className="dim" style={{ fontSize: 11 }}>
            {start} ~ {end}
          </span>
          <div className="spacer" />
          {applyMsg && <span className="dim" style={{ fontSize: 11 }}>{applyMsg}</span>}
          {busy ? (
            <button className="btn danger" onClick={() => store.stop()}>
              停止
            </button>
          ) : (
            <button className="btn primary" disabled={!canRun} onClick={run}>
              开始
            </button>
          )}
        </>
      }
    >
      <div className="sweep-grid">
        {/* ── 配置 ── */}
        <div className="sweep-cfg scroll-col">
          <div className="fld">
            <label>优化目标</label>
            <select className="input" value={objective} onChange={(e) => setObjective(e.target.value)}>
              {PRIMARY_OBJECTIVES.map((o) => (
                <option key={o.id} value={o.id}>
                  {o.label}
                </option>
              ))}
            </select>
          </div>

          {isRobust ? (
            <div className="fld">
              <label>验证段数 K</label>
              <select className="input" value={kSegments} onChange={(e) => setKSegments(Number(e.target.value))}>
                {[2, 3, 4, 5, 6].map((k) => (
                  <option key={k} value={k}>
                    {k} 段
                  </option>
                ))}
              </select>
            </div>
          ) : (
            <div className="fld">
              <label>训练 / 测试 / 步进（天）</label>
              <div className="sweep-3">
                <input className="input" type="number" min={1} value={trainDays}
                  onChange={(e) => setTrainDays(Number(e.target.value) || 0)} />
                <input className="input" type="number" min={1} value={testDays}
                  onChange={(e) => setTestDays(Number(e.target.value) || 0)} />
                <input className="input" type="number" min={1} value={stepDays}
                  onChange={(e) => setStepDays(Number(e.target.value) || 0)} />
              </div>
            </div>
          )}

          <div className="fld">
            <label>模式</label>
            <select className="input" value={mode2} onChange={(e) => setMode2(e.target.value as 'position' | 'full')}>
              <option value="position">组合仓位</option>
              <option value="full">全量独立</option>
            </select>
          </div>

          {isRobust && robustPreviewQ.data && (
            <div className="sweep-preview">
              <div className="sect">{robustPreviewQ.data.windows.length} 段验证窗</div>
              <div className="sweep-wins">
                {robustPreviewQ.data.windows.map((w) => (
                  <div key={w.start} className="num">
                    <span>{w.start} ~ {w.end}</span>
                    <span className="dim">{w.days} 天</span>
                  </div>
                ))}
              </div>
              {robustPreviewQ.data.warnings.map((w) => (
                <div key={w} className="sweep-warn">{w}</div>
              ))}
            </div>
          )}
          {!isRobust && wfPreviewQ.data && (
            <div className="sweep-preview">
              <div className="sect">{wfPreviewQ.data.n_folds} 折</div>
              <div className="sweep-wins">
                {wfPreviewQ.data.folds.map((f) => (
                  <div key={f.index} className="num sweep-fold">
                    <span>#{f.index + 1} 训 {f.train_start} ~ {f.train_end}</span>
                    <span className="dim">测 {f.test_start} ~ {f.test_end}</span>
                  </div>
                ))}
              </div>
              {wfPreviewQ.data.warnings.map((w) => (
                <div key={w} className="sweep-warn">{w}</div>
              ))}
            </div>
          )}
          {(robustPreviewQ.isError || wfPreviewQ.isError) && (
            <div className="sweep-warn">
              窗口切分无效：{msgOf(isRobust ? robustPreviewQ.error : wfPreviewQ.error)}
            </div>
          )}

          <div className="sect">扫描参数</div>
          <div className="sweep-params">
            {sweep.params.map((p) => {
              const s = sweep.sweeps[p.id]
              if (!s) return null
              if (!sweepable(p)) {
                return (
                  <div key={p.id} className="sweep-param">
                    <span className="dim">{p.label}（文本参数，不可扫描）</span>
                  </div>
                )
              }
              const numeric = p.type === 'float' || p.type === 'int'
              return (
                <div key={p.id} className="sweep-param">
                  <label>
                    <input
                      type="checkbox"
                      checked={s.enabled}
                      onChange={(e) => sweep.updateSweep(p.id, { enabled: e.target.checked })}
                    />
                    <span>{p.label}</span>
                    {s.enabled && <i className="dim num">{candidateCount(p, s)} 值</i>}
                  </label>
                  {s.enabled && numeric && (
                    <div className="sweep-3">
                      <input className="input" type="number" value={s.min} placeholder="最小"
                        onChange={(e) => sweep.updateSweep(p.id, { min: e.target.value })} />
                      <input className="input" type="number" value={s.max} placeholder="最大"
                        onChange={(e) => sweep.updateSweep(p.id, { max: e.target.value })} />
                      <input className="input" type="number" value={s.step} placeholder="步长"
                        onChange={(e) => sweep.updateSweep(p.id, { step: e.target.value })} />
                    </div>
                  )}
                  {s.enabled && !numeric && (
                    <div className="sweep-hint">
                      {p.type === 'bool' ? '扫描 是 / 否' : `扫描全部 ${p.options?.length ?? 0} 个选项`}
                    </div>
                  )}
                </div>
              )
            })}
            {!sweep.params.length && <div className="dim">该策略没有可调参数</div>}
          </div>

          <div className={sweep.gridError || sweep.combos > GRID_MAX_COMBINATIONS ? 'sweep-warn' : 'sweep-hint'}>
            {sweep.gridError
              ? sweep.gridError
              : sweep.combos === 0
                ? '请至少勾选一个参数'
                : sweep.combos > GRID_MAX_COMBINATIONS
                  ? `${sweep.combos} 组超过上限 ${GRID_MAX_COMBINATIONS}，请加大步长或缩小范围`
                  : `共 ${sweep.combos} 组参数组合`}
          </div>
        </div>

        {/* ── 结果 ── */}
        <div className="sweep-out">
          {task?.error && <div className="banner">{task.error}</div>}

          {busy && (
            <div className="sweep-progress">
              <div className="sweep-progress-head">
                <span>
                  {isRobust
                    ? prog?.type === 'robust_optimizer_prepare'
                      ? '准备共享矩阵…'
                      : prog?.type === 'robust_optimizer_stage2'
                        ? `阶段二全量细化 ${prog.done}/${prog.total}`
                        : `阶段一 ${prog?.done ?? 0}/${prog?.total ?? 0}`
                    : `第 ${prog?.done ?? 0}/${prog?.total ?? 0} 折`}
                </span>
                <span className="num dim">
                  {isRobust && prog?.best_score != null
                    ? `当前最优 ${fixed(prog.best_score, 3)}`
                    : task?.reconnecting
                      ? '连接中断，重连中…'
                      : ''}
                </span>
              </div>
              <div className="sweep-bar">
                <i
                  style={{
                    width: `${prog?.total ? (prog.done / prog.total) * 100 : 0}%`,
                  }}
                />
              </div>
            </div>
          )}

          {!task && (
            <div className="pane-empty">
              {isRobust
                ? '每组参数在 K 个互不重叠的验证段上独立评估，按中位与最差段的加权分排名。只有在多段行情上都好的参数才算冠军。'
                : '每折在训练区间网格优化选参，再在紧邻的测试区间做样本外验证。样本内漂亮、样本外崩溃即过拟合。'}
            </div>
          )}

          {task?.result && isRobust && (
            <RobustResultView result={task.result as never} onApply={apply} applying={applying} />
          )}
          {task?.result && !isRobust && (
            <WalkForwardResultView result={task.result as never} onApply={apply} applying={applying} />
          )}
        </div>
      </div>
    </Modal>
  )
}

// ── 结果视图 ──

function num(v: number | null | undefined, d = 3): string {
  return v != null && Number.isFinite(v) ? v.toFixed(d) : '—'
}

function RobustResultView({
  result,
  onApply,
  applying,
}: {
  result: import('../lib/strategyTasks').RobustResult
  onApply: (p: Record<string, unknown>) => void
  applying: boolean
}) {
  const best = result.results.find((r) => r.rank === 1 && !r.error && !r.disqualified)
  const conv = result.convergence
  return (
    <div className="sweep-result">
      {best && result.best_params && (
        <div className="sweep-champ">
          <div className="sweep-champ-head">
            <b>稳健冠军 · 稳健分 {num(result.best_score)}</b>
            <i className={'chip on'}>{CONVERGENCE[conv.label] ?? conv.label}</i>
            {result.plateau && <i className="chip on">{PLATEAU[result.plateau.label] ?? result.plateau.label}</i>}
          </div>
          <div className="sweep-kv">
            {Object.entries(result.best_params).map(([k, v]) => (
              <span key={k} className="num">{k}: {String(v)}</span>
            ))}
          </div>
          <div className="sweep-champ-stats num">
            <span>中位 {num(best.median)}</span>
            <span>最差段 {num(best.worst)}</span>
            <span>段间离散 {num(best.spread)}</span>
            <span>交易 {best.trades_total ?? '—'}</span>
            {best.degradation_pct != null && <span>乐观偏差 {rawPct(best.degradation_pct)}</span>}
          </div>
          <button className="btn primary" disabled={applying} onClick={() => onApply(result.best_params!)}>
            {applying ? '应用中…' : '应用参数到策略'}
          </button>
        </div>
      )}

      <div className="sweep-sum">
        {result.n_completed}/{result.n_combinations} 组完成 · K={result.k_segments} 段 ·
        阶段二细化 {result.stage2.evaluated} 组 · 耗时 {fixed(result.elapsed_ms / 1000, 1)}s
        {result.cancelled && ' · 已取消（部分结果）'}
      </div>

      {conv.champions.length > 0 && (
        <div className="sweep-block">
          <div className="sect">各段冠军</div>
          {conv.champions.map((c) => (
            <div key={c.segment} className="sweep-line num">
              <span className="dim">V{c.segment + 1}</span>
              <span className="sweep-ellipsis">
                {Object.entries(c.params).map(([k, v]) => `${k}=${String(v)}`).join(' · ')}
              </span>
              <span>{num(c.objective_raw)}</span>
            </div>
          ))}
        </div>
      )}

      <div className="sweep-table">
        <table>
          <thead>
            <tr>
              <th>#</th>
              <th>参数</th>
              <th className="r">稳健分</th>
              <th className="r">中位</th>
              <th className="r">最差</th>
              <th className="r">离散</th>
              {Array.from({ length: result.k_segments }, (_, i) => (
                <th key={i} className="r">V{i + 1}</th>
              ))}
              <th className="r">交易</th>
            </tr>
          </thead>
          <tbody>
            {result.results.slice(0, 50).map((r) => (
              <tr key={r.rank} className={r.disqualified ? 'sweep-dq' : ''}>
                <td className="num dim">{r.rank}</td>
                <td className="sweep-ellipsis">
                  {r.error
                    ? `${Object.entries(r.params).map(([k, v]) => `${k}=${v}`).join(', ')} · 失败`
                    : Object.entries(r.params).map(([k, v]) => `${k}=${v}`).join(', ')}
                </td>
                <td className="r num">{num(r.score)}</td>
                <td className="r num">{num(r.median)}</td>
                <td className="r num">{num(r.worst)}</td>
                <td className="r num">{num(r.spread)}</td>
                {Array.from({ length: result.k_segments }, (_, i) => (
                  <td key={i} className="r num dim">{num(r.segments[i]?.objective_raw)}</td>
                ))}
                <td className="r num">{r.trades_total ?? '—'}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {result.results.length > 50 && (
          <div className="sweep-hint">仅显示前 50 组 · 共 {result.results.length} 组</div>
        )}
      </div>
    </div>
  )
}

function WalkForwardResultView({
  result,
  onApply,
  applying,
}: {
  result: import('../lib/strategyTasks').WalkForwardResult
  onApply: (p: Record<string, unknown>) => void
  applying: boolean
}) {
  const s = result.summary
  const latest = result.folds[result.folds.length - 1]
  const fin = (v: number | null | undefined) => (v != null && Number.isFinite(v) ? v : null)
  const compounded = fin(s.compounded_oos_return)
  const degradation = fin(s.degradation)

  if (result.n_folds === 0) {
    return (
      <div className="pane-empty">
        计划 {result.n_planned_folds} 折，全部因训练区间未优化出参数或样本外回测失败被跳过。请检查数据范围或放宽参数网格。
      </div>
    )
  }

  return (
    <div className="sweep-result">
      <div className="kpis">
        {[
          { label: 'OOS 复利收益', value: pct(compounded), cls: compounded != null && compounded >= 0 ? 'up' : 'dn' },
          { label: 'IS→OOS 退化', value: num(degradation), cls: degradation != null && degradation > 0 ? 'dn' : '' },
          { label: '一致性', value: rawPct(s.consistency), cls: '' },
          { label: '有效折', value: result.n_skipped ? `${result.n_folds}（跳过 ${result.n_skipped}）` : String(result.n_folds), cls: '' },
          { label: 'IS 均值', value: num(s.avg_is_objective), cls: '' },
          { label: 'OOS 均值', value: num(s.avg_oos_objective), cls: '' },
        ].map((it) => (
          <div className="kpi" key={it.label}>
            <label>{it.label}</label>
            <b className={'num ' + it.cls}>{it.value}</b>
          </div>
        ))}
      </div>

      {latest?.best_params && (
        <div className="sweep-champ">
          <div className="sweep-champ-head">
            <b>采用最新折参数</b>
            <span className="dim">第 {latest.index + 1} 折 · 测试期 {latest.test_start} ~ {latest.test_end}</span>
          </div>
          <div className="sweep-kv">
            {Object.entries(latest.best_params).map(([k, v]) => (
              <span key={k} className="num">{k}: {String(v)}</span>
            ))}
          </div>
          <button className="btn primary" disabled={applying} onClick={() => onApply(latest.best_params!)}>
            {applying ? '应用中…' : '应用参数到策略'}
          </button>
        </div>
      )}

      <div className="sweep-table">
        <table>
          <thead>
            <tr>
              <th>折</th>
              <th>训练区间</th>
              <th>测试区间</th>
              <th className="r">IS 分</th>
              <th className="r">OOS 分</th>
              <th>最优参数</th>
            </tr>
          </thead>
          <tbody>
            {result.folds.map((f) => (
              <tr key={f.index} className={f.oos_degraded ? 'sweep-dq' : ''}>
                <td className="num dim">#{f.index + 1}</td>
                <td className="num">{f.train_start} ~ {f.train_end}</td>
                <td className="num">{f.test_start} ~ {f.test_end}</td>
                <td className="r num">{num(f.is_score)}</td>
                <td className="r num">{num(f.oos_objective)}</td>
                <td className="sweep-ellipsis">
                  {f.best_params
                    ? Object.entries(f.best_params).map(([k, v]) => `${k}=${String(v)}`).join(', ')
                    : '—'}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {result.skipped.length > 0 && (
        <div className="sweep-block">
          <div className="sect">跳过的折（{result.skipped.length}）</div>
          {result.skipped.map((k, i) => (
            <div key={i} className="sweep-line num">
              <span className="dim">#{k.index + 1}</span>
              <span className="sweep-ellipsis">{k.reason}</span>
              <span className="dim">{k.test_start}~{k.test_end}</span>
            </div>
          ))}
        </div>
      )}

      <div className="sweep-sum">耗时 {fixed(result.elapsed_ms / 1000, 1)}s</div>
    </div>
  )
}

function msgOf(e: unknown): string {
  return e instanceof Error ? e.message : '未知错误'
}

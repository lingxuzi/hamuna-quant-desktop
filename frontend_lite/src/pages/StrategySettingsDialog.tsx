import { useEffect, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Modal } from '../components/Modal'
import { Loading } from '../components/Loading'
import { api, ApiError, type StrategyDetail } from '../lib/api'

/**
 * 策略设置。深度按「能导出到 QMT」划线：
 *
 *   基础过滤 → 策略参数 → 风控纪律 → 显示上限
 *
 * 刻意不含：入场/出场触发器、评分权重、叠加条件、叠加策略子表。
 * 那四项对 QMT 导出无贡献（导出脚本只消费 basic_filter / params /
 * 风控 / entry_signals / exit_signals，其中后两项 lite 没有信号选择器），
 * 而叠加策略本身不可导出 QMT。要做完整版请去 frontend_v2。
 *
 * 保存走 POST /api/strategies/config：后端 `_strip_defaults` 会剥掉与策略
 * 默认值相同的字段，所以这里可以放心全量提交。
 */

/** 后端 basic_filter 支持的键（app/strategy/engine.py:1830-1870 逐项生效） */
const BOARD_OPTIONS = ['沪主板', '深主板', '创业板', '科创板', '北交所'] as const

type ParamValue = number | string | boolean

type Form = {
  basic_filter: Record<string, unknown>
  params: Record<string, ParamValue>
  stop_loss: number | null
  take_profit: number | null
  trailing_stop: number | null
  trailing_take_profit_activate: number | null
  trailing_take_profit_drawdown: number | null
  max_hold_days: number | null
  display_limit: number | null
}

function toForm(d: StrategyDetail): Form {
  return {
    basic_filter: {
      ...d.basic_filter,
      boards: Array.isArray(d.basic_filter.boards) && d.basic_filter.boards.length
        ? d.basic_filter.boards
        : [...BOARD_OPTIONS],
      enabled: d.basic_filter.enabled !== false,
    },
    params: { ...(d.params_defaults ?? {}) } as Record<string, ParamValue>,
    stop_loss: d.stop_loss ?? null,
    take_profit: d.take_profit ?? null,
    trailing_stop: d.trailing_stop ?? null,
    trailing_take_profit_activate: d.trailing_take_profit_activate ?? null,
    trailing_take_profit_drawdown: d.trailing_take_profit_drawdown ?? null,
    max_hold_days: d.max_hold_days ?? null,
    display_limit: d.display_limit ?? null,
  }
}

export function StrategySettingsDialog({
  strategyId,
  onClose,
  onSaved,
}: {
  strategyId: string
  onClose: () => void
  onSaved?: () => void
}) {
  const qc = useQueryClient()
  const [form, setForm] = useState<Form | null>(null)
  const [baseline, setBaseline] = useState<string>('')
  const [error, setError] = useState('')

  const detailQ = useQuery({
    queryKey: ['strategyDetail', strategyId],
    queryFn: () => api.strategyGet(strategyId),
    staleTime: 0,
  })

  // 详情到达（或「重置」后重新拉取）时装载表单
  useEffect(() => {
    if (!detailQ.data) return
    const f = toForm(detailQ.data)
    setForm(f)
    setBaseline(JSON.stringify(f))
  }, [detailQ.data])

  const dirty = form != null && JSON.stringify(form) !== baseline

  const save = useMutation({
    mutationFn: () => api.strategySaveConfig(strategyId, { ...form }),
    onMutate: () => setError(''),
    onSuccess: () => {
      // 列表里的名字/参数/风控都会变，详情与列表一起失效
      void qc.invalidateQueries({ queryKey: ['strategies'] })
      void qc.invalidateQueries({ queryKey: ['screenerStrategies'] })
      void qc.invalidateQueries({ queryKey: ['strategyDetail', strategyId] })
      onSaved?.()
      onClose()
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : '保存失败'),
  })

  const reset = useMutation({
    mutationFn: async () => {
      await api.strategyResetConfig(strategyId)
      // 走同一装载路径，避免默认值口径分叉
      return api.strategyGet(strategyId)
    },
    onMutate: () => setError(''),
    onSuccess: (d) => {
      const f = toForm(d)
      setForm(f)
      setBaseline(JSON.stringify(f))
      void qc.invalidateQueries({ queryKey: ['strategies'] })
    },
    onError: (e) => setError(e instanceof ApiError ? e.message : '重置失败'),
  })

  const detail = detailQ.data
  const busy = save.isPending || reset.isPending

  return (
    <Modal
      title={detail ? `策略设置 · ${detail.name}` : '策略设置'}
      onClose={onClose}
      width={620}
      busy={busy}
      footer={
        <>
          <button className="btn" disabled={busy} onClick={() => reset.mutate()}>
            恢复默认
          </button>
          <div className="spacer" />
          <button className="btn" disabled={busy} onClick={onClose}>
            取消
          </button>
          <button
            className="btn primary"
            disabled={busy || !dirty || !form}
            onClick={() => save.mutate()}
          >
            {save.isPending ? '保存中…' : dirty ? '保存' : '已保存'}
          </button>
        </>
      }
    >
      {error && <div className="banner">{error}</div>}
      {detailQ.isPending && <Loading text="读取策略配置…" />}
      {detailQ.isError && (
        <div className="pane-empty">配置加载失败：{msgOf(detailQ.error)}</div>
      )}

      {detail && form && (
        <div className="settings-form">
          <BasicFilterSection
            value={form.basic_filter}
            onChange={(bf) => setForm({ ...form, basic_filter: bf })}
          />

          <div className="divider" />
          <ParamSection
            defs={detail.params}
            value={form.params}
            onChange={(params) => setForm({ ...form, params })}
          />

          <div className="divider" />
          <RiskSection form={form} onChange={setForm} />

          <div className="divider" />
          <div className="fld">
            <label>显示上限</label>
            <input
              className="input"
              type="number"
              min={10}
              max={200}
              placeholder="不限"
              value={form.display_limit ?? ''}
              onChange={(e) =>
                setForm({ ...form, display_limit: e.target.value === '' ? null : Number(e.target.value) })
              }
            />
          </div>
        </div>
      )}
    </Modal>
  )
}

// ── 基础过滤 ────────────────────────────────────────────
function BasicFilterSection({
  value,
  onChange,
}: {
  value: Record<string, unknown>
  onChange: (v: Record<string, unknown>) => void
}) {
  const num = (k: string) => (value[k] == null ? '' : String(value[k]))
  // 价格直接是元；市值 / 成交额存的是元，界面上按亿读写
  const yi = (k: string) => {
    const v = value[k]
    return v == null ? '' : String(Number(v) / 1e8)
  }
  const set = (k: string, raw: string, scale = 1) =>
    onChange({ ...value, [k]: raw === '' ? null : Number(raw) * scale })

  const boards = Array.isArray(value.boards) ? (value.boards as string[]) : [...BOARD_OPTIONS]
  const toggleBoard = (b: string) => {
    const next = boards.includes(b) ? boards.filter((x) => x !== b) : [...boards, b]
    // 全取消 = 不筛（与后端「空列表不生效」同义），显式回写全选更直观
    onChange({ ...value, boards: next.length ? next : [...BOARD_OPTIONS] })
  }

  const filterEnabled = value.enabled !== false
  return (
    <>
      <div className="sect">基础过滤</div>
      <div className="fld">
        <label>启用基础过滤</label>
        <div
          className="switch"
          data-on={String(filterEnabled)}
          role="switch"
          aria-checked={filterEnabled}
          tabIndex={0}
          onClick={() => onChange({ ...value, enabled: !filterEnabled })}
          onKeyDown={(e) => {
            if (e.key === ' ' || e.key === 'Enter') {
              e.preventDefault()
              onChange({ ...value, enabled: !filterEnabled })
            }
          }}
        />
      </div>
      <RangeRow label="价格" unit="元" min={num('price_min')} max={num('price_max')}
        onMin={(v) => set('price_min', v)} onMax={(v) => set('price_max', v)} step="1" />
      <RangeRow label="流通市值" unit="亿" min={yi('float_cap_min')} max={yi('float_cap_max')}
        onMin={(v) => set('float_cap_min', v, 1e8)} onMax={(v) => set('float_cap_max', v, 1e8)} step="5" />
      <RangeRow label="成交额" unit="亿" min={yi('amount_min')} max={yi('amount_max')}
        onMin={(v) => set('amount_min', v, 1e8)} onMax={(v) => set('amount_max', v, 1e8)} step="0.5" />
      <RangeRow label="换手率" unit="%" min={num('turnover_min')} max={num('turnover_max')}
        onMin={(v) => set('turnover_min', v)} onMax={(v) => set('turnover_max', v)} step="0.5" />

      <div className="fld">
        <label>板块</label>
        <div className="chip-row">
          {BOARD_OPTIONS.map((b) => (
            <button
              key={b}
              className={'chip' + (boards.includes(b) ? ' on' : '')}
              onClick={() => toggleBoard(b)}
            >
              {b}
            </button>
          ))}
        </div>
      </div>
      <div className="fld">
        <label>ST</label>
        <button
          type="button"
          className="btn"
          onClick={() => onChange({ ...value, exclude_st: !value.exclude_st })}
        >
          {value.exclude_st ? '排除 ST' : '包含 ST'}
        </button>
      </div>
    </>
  )
}

function RangeRow({
  label,
  unit,
  min,
  max,
  onMin,
  onMax,
  step,
}: {
  label: string
  unit: string
  min: string
  max: string
  onMin: (v: string) => void
  onMax: (v: string) => void
  step?: string
}) {
  return (
    <div className="fld range">
      <label>{label}</label>
      <div className="range-inputs">
        <input className="input num" type="number" step={step} placeholder="最小" value={min}
          onChange={(e) => onMin(e.target.value)} />
        <span className="tilde">~</span>
        <input className="input num" type="number" step={step} placeholder="最大" value={max}
          onChange={(e) => onMax(e.target.value)} />
        <span className="unit">{unit}</span>
      </div>
    </div>
  )
}

// ── 策略参数 ────────────────────────────────────────────
function ParamSection({
  defs,
  value,
  onChange,
}: {
  defs: StrategyDetail['params']
  value: Record<string, number | string | boolean>
  onChange: (v: Record<string, number | string | boolean>) => void
}) {
  if (!defs.length) {
    return (
      <>
        <div className="sect">策略参数</div>
        <div className="pane-empty sm">该策略没有可调参数</div>
      </>
    )
  }
  return (
    <>
      <div className="sect">策略参数</div>
      {defs.map((p) => {
        const cur = value[p.id] ?? p.default
        const set = (v: number | string | boolean) => onChange({ ...value, [p.id]: v })
        if (p.type === 'bool') {
          return (
            <div className="fld" key={p.id}>
              <label>{p.label}</label>
              <div className="switch" data-on={String(Boolean(cur))} role="switch"
                aria-checked={Boolean(cur)} tabIndex={0}
                onClick={() => set(!cur)}
                onKeyDown={(e) => {
                  if (e.key === ' ' || e.key === 'Enter') { e.preventDefault(); set(!cur) }
                }} />
            </div>
          )
        }
        if (p.type === 'select') {
          return (
            <div className="fld" key={p.id}>
              <label>{p.label}</label>
              <select className="input" value={String(cur)} onChange={(e) => set(e.target.value)}>
                {(p.options ?? []).map((o) => <option key={o} value={o}>{o}</option>)}
              </select>
            </div>
          )
        }
        return (
          <div className="fld" key={p.id}>
            <label>{p.label}</label>
            <input
              className="input"
              type={p.type === 'string' ? 'text' : 'number'}
              min={p.min}
              max={p.max}
              step={p.step}
              value={String(cur)}
              onChange={(e) => set(p.type === 'string' ? e.target.value : Number(e.target.value))}
            />
          </div>
        )
      })}
    </>
  )
}

// ── 风控纪律 ────────────────────────────────────────────
function RiskSection({ form, onChange }: { form: Form; onChange: (f: Form) => void }) {
  return (
    <>
      <div className="sect">风控纪律</div>
      <RiskPct label="止损" value={form.stop_loss} min={0} max={99}
        onChange={(v) => onChange({ ...form, stop_loss: v })} />
      <RiskPct label="止盈" value={form.take_profit} min={1} max={500}
        onChange={(v) => onChange({ ...form, take_profit: v })} />
      <RiskPct label="移动止损" value={form.trailing_stop} min={0.5} max={50}
        onChange={(v) => onChange({ ...form, trailing_stop: v })} />
      <RiskPct label="回撤止盈启动" value={form.trailing_take_profit_activate} min={1} max={200}
        onChange={(v) => onChange({
          ...form,
          trailing_take_profit_activate: v,
          // 与回测抽屉同规则: 回撤不能大于启动值
          trailing_take_profit_drawdown:
            v != null && form.trailing_take_profit_drawdown != null &&
            form.trailing_take_profit_drawdown > v
              ? v
              : form.trailing_take_profit_drawdown,
        })} />
      <RiskPct label="回撤止盈回撤" value={form.trailing_take_profit_drawdown} min={0.5} max={50}
        unit="点" onChange={(v) => onChange({ ...form, trailing_take_profit_drawdown: v })} />
      <div className="fld">
        <label>最长持仓</label>
        <div className="range-inputs">
          <input
            className="input num"
            type="number"
            min={1}
            placeholder="不限"
            value={form.max_hold_days ?? ''}
            onChange={(e) =>
              onChange({ ...form, max_hold_days: e.target.value === '' ? null : Number(e.target.value) })
            }
          />
          <span className="unit">天</span>
        </div>
      </div>
      <div className="hint" style={{ padding: '2px 16px 8px' }}>
        留空 = 不启用该项纪律。回测、选股与 QMT 导出按同一份配置执行。
      </div>
    </>
  )
}

/**
 * 风控百分比字段。存的是**正小数**（0.05 = 5%），显示为百分数。
 * 后端 `_normalize_pct` 取 abs，回测 `stop_loss_pct` 用 `-abs()` ——
 * 所以正负号在这里无关，统一按正数存，界面不做符号。
 */
function RiskPct({
  label,
  value,
  onChange,
  min,
  max,
  unit = '%',
}: {
  label: string
  value: number | null
  onChange: (v: number | null) => void
  min: number
  max: number
  unit?: string
}) {
  const display = value == null ? '' : String(Math.round(Math.abs(value) * 10000) / 100)
  return (
    <div className="fld">
      <label>{label}</label>
      <div className="range-inputs">
        <input
          className="input num"
          type="number"
          min={min}
          max={max}
          step={0.5}
          placeholder="未设置"
          value={display}
          onChange={(e) =>
            onChange(e.target.value === '' ? null : Math.abs(Number(e.target.value)) / 100)
          }
        />
        <span className="unit">{unit}</span>
      </div>
    </div>
  )
}

function msgOf(err: unknown): string {
  return err instanceof Error ? err.message : '未知错误'
}

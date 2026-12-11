import type { DefaultStrategyBasicFilter } from '../lib/basicFilterDefaults'

/**
 * 基础参数表单 —— 设置页的「默认基础参数」和新建策略弹窗共用同一份。
 *
 * 单位按用户习惯显示（成交额/市值用「亿」、换手率用 %），存储仍是原始数值：
 * 表单只负责换算，别把「亿」写进 localStorage，否则换算法要迁移数据。
 */
const FIELDS: {
  minKey: keyof DefaultStrategyBasicFilter
  maxKey: keyof DefaultStrategyBasicFilter
  label: string
  unit: string
  scale: number
  step: string
}[] = [
  { minKey: 'price_min', maxKey: 'price_max', label: '价格', unit: '元', scale: 1, step: '1' },
  { minKey: 'amount_min', maxKey: 'amount_max', label: '成交额', unit: '亿', scale: 1e8, step: '0.5' },
  { minKey: 'turnover_min', maxKey: 'turnover_max', label: '换手率', unit: '%', scale: 1, step: '0.5' },
  { minKey: 'float_cap_min', maxKey: 'float_cap_max', label: '流通市值', unit: '亿', scale: 1e8, step: '5' },
  { minKey: 'market_cap_min', maxKey: 'market_cap_max', label: '总市值', unit: '亿', scale: 1e8, step: '5' },
]

const toDisplay = (v: number | null, scale: number): string =>
  v === null || v === undefined ? '' : String(Math.round((v / scale) * 10000) / 10000)

const fromDisplay = (raw: string, scale: number): number | null => {
  const t = raw.trim()
  if (!t) return null
  const n = Number(t)
  return Number.isFinite(n) ? n * scale : null
}

export function BasicFilterForm({
  value,
  onChange,
}: {
  value: DefaultStrategyBasicFilter
  onChange: (next: DefaultStrategyBasicFilter) => void
}) {
  const setNum = (key: keyof DefaultStrategyBasicFilter, raw: string, scale: number) =>
    onChange({ ...value, [key]: fromDisplay(raw, scale) })

  return (
    <div className="bf-form">
      {FIELDS.map((f) => (
        <div className="bf-row" key={f.label}>
          <label>{f.label}</label>
          <input
            className="input num"
            inputMode="decimal"
            step={f.step}
            placeholder="不限"
            value={toDisplay(value[f.minKey] as number | null, f.scale)}
            onChange={(e) => setNum(f.minKey, e.target.value, f.scale)}
          />
          <span className="bf-dash">~</span>
          <input
            className="input num"
            inputMode="decimal"
            step={f.step}
            placeholder="不限"
            value={toDisplay(value[f.maxKey] as number | null, f.scale)}
            onChange={(e) => setNum(f.maxKey, e.target.value, f.scale)}
          />
          <span className="bf-unit">{f.unit}</span>
        </div>
      ))}
      <div className="bf-row">
        <label>其它</label>
        <label className="bf-check">
          <input
            type="checkbox"
            checked={value.exclude_st}
            onChange={(e) => onChange({ ...value, exclude_st: e.target.checked })}
          />
          排除 ST
        </label>
        <label className="bf-check">
          排除次新
          <input
            className="input num bf-days"
            inputMode="numeric"
            value={String(value.exclude_new_days)}
            onChange={(e) =>
              onChange({
                ...value,
                exclude_new_days: Math.max(0, Number(e.target.value) || 0),
              })
            }
          />
          天
        </label>
      </div>
    </div>
  )
}

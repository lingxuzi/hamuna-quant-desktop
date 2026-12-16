import {
  ALL_BOARDS,
  type DefaultStrategyBasicFilter,
} from '../lib/basicFilterDefaults'

/**
 * 基础参数表单 —— 设置页的「默认基础参数」、新建策略弹窗、策略设置共用同一份。
 * 字段与 frontend_v2 的 DefaultStrategyParamsDialog / StrategySettingsDialog 完全一致:
 * 价格 / 流通市值 / 成交额 / 换手率 / 板块 / ST。不改总市值与排除次新 (后端仍按
 * 策略原有值生效, 新建策略时由 basicFilterPython 固定输出 None / 30)。
 *
 * 单位按用户习惯显示（成交额/市值用「亿」、换手率用 %），存储仍是原始数值：
 * 表单只负责换算，别把「亿」写进 localStorage。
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
  { minKey: 'float_cap_min', maxKey: 'float_cap_max', label: '流通市值', unit: '亿', scale: 1e8, step: '5' },
  { minKey: 'amount_min', maxKey: 'amount_max', label: '成交额', unit: '亿', scale: 1e8, step: '0.5' },
  { minKey: 'turnover_min', maxKey: 'turnover_max', label: '换手率', unit: '%', scale: 1, step: '0.5' },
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
  const boards = value.boards?.length ? value.boards : [...ALL_BOARDS]
  const toggleBoard = (b: string) => {
    const next = boards.includes(b) ? boards.filter((x) => x !== b) : [...boards, b]
    // 全取消 = 不筛；与完整版一致显式回写全选，避免空数组语义不清
    onChange({ ...value, boards: next.length ? next : [...ALL_BOARDS] })
  }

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
        <label>板块</label>
        <div className="chip-row" style={{ flexBasis: '100%', justifyContent: 'flex-start' }}>
          {ALL_BOARDS.map((b) => (
            <button
              key={b}
              type="button"
              aria-pressed={boards.includes(b)}
              className={'chip' + (boards.includes(b) ? ' on' : '')}
              onClick={() => toggleBoard(b)}
            >
              {b}
            </button>
          ))}
        </div>
      </div>
      <div className="bf-row">
        <label>ST</label>
        <label className="bf-check">
          <input
            type="checkbox"
            checked={value.exclude_st}
            onChange={(e) => onChange({ ...value, exclude_st: e.target.checked })}
          />
          排除 ST
        </label>
      </div>
    </div>
  )
}

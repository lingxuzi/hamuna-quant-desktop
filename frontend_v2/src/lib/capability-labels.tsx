// capability 内部名 → 用户能理解的中文标签
import { useNavigate } from 'react-router-dom'
import type { CapabilityMatrix, CapabilityRoute } from './api'
import { BUILTIN_PROVIDER } from './provider-routing'

export const CAP_LABELS: Record<string, { name: string; hint: string }> = {
  // 能力矩阵里的数据集 id (后端能力注册表同口径)
  'daily':                  { name: '日 K',            hint: '历史K线与实时覆写' },
  'adj_factor':             { name: '复权因子',         hint: '让 MA/MACD 等指标在分红送转日不失真' },
  'realtime':               { name: '实时行情',         hint: '当前价、涨跌幅与分时' },
  'minute':                 { name: '分钟 K',           hint: '1 分钟 K 线' },
  'full_minute':            { name: '全量分钟',         hint: '盘中全市场当日分钟K (增量落盘)' },
  'depth5':                 { name: '五档盘口',         hint: '买卖五档报价' },
  'financial':              { name: '财务数据',         hint: '利润表 / 资负表 / 现金流 / 关键指标' },

  // 功能卡片用的能力键 (缺能力提示用)
  'quote.by_symbol':        { name: '自选实时监控',      hint: '按标的查询实时行情, 用于少量自选监控' },
  'quote.batch':            { name: '实时行情(批量)',    hint: '一次拿多只股票的价' },
  'kline.daily.by_symbol':  { name: '日 K(按标的)',     hint: '单只股票历史日 K' },
  'kline.daily.batch':      { name: '日 K(批量)',       hint: '一次拿多只股票的日 K — 策略 / 信号扫描 必需' },
  'kline.minute.by_symbol': { name: '分钟 K(按标的)',   hint: '单股 1m K 线' },
  'kline.minute.batch':     { name: '分钟 K(批量)',     hint: '多股分钟 K' },
  'intraday.universe':      { name: '全量分钟',         hint: '盘中一次拉全市场当日分钟K' },
  'depth5.batch':           { name: '五档盘口(批量)',    hint: '批量买卖五档快照' },
  'websocket':              { name: '实时推送(WS)',     hint: '免轮询的实时行情订阅' },
}

// ===== 数据源无关的能力提示 (所有数据源共用一套标准) =====
// 功能门槛一律以能力键表达, 不出现任何数据源专有的档位词。

/** 能力键 → 用户可读能力名 */
export function capName(capKey: string): string {
  return CAP_LABELS[capKey]?.name ?? capKey
}

/** 数据不可用标准徽章:「分钟 K(批量) · 不可用」, 通用状态陈述, 默认点击跳转 设置→数据源 (to=null 关闭跳转) */
export function MissingCapChip({ capKey, label, to = '/settings?tab=data-sources', className = '' }: {
  capKey?: string
  label?: string
  to?: string | null
  className?: string
}) {
  const navigate = useNavigate()
  const text = label ?? (capKey != null ? capName(capKey) : '')
  const content = (
    <>
      {text ? `${text} · 不可用` : '不可用'}
    </>
  )
  if (to == null) {
    return (
      <span className={`text-[10px] text-warning/90 bg-warning/8 rounded px-1.5 py-px font-medium ${className}`} title="该数据当前不可用">
        {content}
      </span>
    )
  }
  return (
    <button
      type="button"
      onClick={(e) => { e.stopPropagation(); navigate(to) }}
      className={`text-[10px] text-warning/90 bg-warning/8 rounded px-1.5 py-px font-medium hover:bg-warning/15 transition-colors ${className}`}
      title="前往 设置 → 数据源"
    >
      {content}
    </button>
  )
}

// ===== 能力路由门控 (各页统一判定) =====
// usable = 生效源当前能否提供该能力: 路由到可用插件/自定义源时同样可用,
// 路由到内置源但依赖未就绪时不可用。
// 矩阵未加载时返回 undefined, 调用方按「未知」处理, 避免首屏闪烁。
// 数据来自 useCapabilityMatrix (设置页与其他页面共享同一缓存)。

export type RouteCapId = 'realtime' | 'daily' | 'minute' | 'adj_factor' | 'financial'

export function routeCap(matrix: CapabilityMatrix | undefined, id: RouteCapId): CapabilityRoute | undefined {
  return matrix?.capabilities.find(c => c.id === id)
}

export function routeCapUsable(matrix: CapabilityMatrix | undefined, id: RouteCapId): boolean | undefined {
  return routeCap(matrix, id)?.usable
}

/** 生效源非内置源时返回其展示名 (卡片徽章显示实际数据源), 否则 null */
export function routeProviderDisplay(matrix: CapabilityMatrix | undefined, id: RouteCapId): string | null {
  const cap = routeCap(matrix, id)
  return cap && cap.usable && cap.effective !== BUILTIN_PROVIDER ? cap.effective_display : null
}

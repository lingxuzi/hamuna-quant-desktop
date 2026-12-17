import type { StrategyDetail } from './api'

/**
 * QMT 导出的支持面。后端 `services/qmt_export.py` 认这三种执行后端：
 * polars_expr / matrix_native / minute_filter（分钟策略只重算 csgi_ 盘中信号，
 * 声明了 daily_history_bars 或引用信号外列的会导出报错）。
 * python_history_legacy / composite 导出来的是跑不动的脚本。
 *
 * lite 的口径是「不能导出 QMT 的策略不进策略池」—— 回测、优化、前推、选股、
 * 模拟盘跟单全部按这一份过滤，所以判定只写在这里一处。
 */
export const QMT_BACKENDS: ReadonlySet<string> = new Set([
  'polars_expr',
  'matrix_native',
  'minute_filter',
])

export function isQmtExportable(s: Pick<StrategyDetail, 'execution_backend'>): boolean {
  return QMT_BACKENDS.has(s.execution_backend)
}

/** 策略列表的统一入口：可导出 QMT 的才算数 */
export function qmtStrategies(list: StrategyDetail[]): StrategyDetail[] {
  return list.filter(isQmtExportable)
}

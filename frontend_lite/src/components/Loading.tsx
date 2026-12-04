import type { CSSProperties } from 'react'

/** 纯等待态：统一呼吸动画，让「在跑」与「空 / 报错」一眼可分。
 *
 *  容器样式沿用调用方（pane-empty / boot / chart-empty / dim），本组件只补
 *  动画类 `.pulse`（已在本仓「算命中…」等处在用）。不新增视觉语言。
 */
export function Loading({
  text,
  className = 'pane-empty',
  style,
}: {
  text: string
  className?: string
  style?: CSSProperties
}) {
  return (
    <div className={`${className} pulse`} style={style}>
      {text}
    </div>
  )
}

import { useEffect, type ReactNode } from 'react'
import { createPortal } from 'react-dom'

/**
 * 弹层骨架。与自动补齐弹窗共用 `.sync-mask` 遮罩口径（半透明白 + 轻模糊），
 * 只是卡片换成可伸缩宽度的 `.modal-card`。
 *
 * 必须 portal 到 body：遮罩是 `position: fixed`，祖先只要带 transform /
 * filter / animation（`.acct-panel` 的入场动画就是）就会成为它的 containing
 * block —— 弹窗被塞进表格行里、被上方图表盖住，`z-index: 60` 也只在那个
 * stacking context 内有效。portal 出去才与 DOM 位置解耦。
 *
 * Esc 关闭 + 点遮罩关闭，但 `busy` 时都禁用 —— 发布 / 保存进行中关窗会让
 * 用户以为操作被取消，实际后台还在写。
 */
export function Modal({
  title,
  onClose,
  children,
  footer,
  width = 560,
  busy = false,
  fixedBody = false,
}: {
  title: string
  onClose: () => void
  children: ReactNode
  footer?: ReactNode
  /** 卡片最大宽度（px）。表格类弹窗传大一些 */
  width?: number
  busy?: boolean
  /** 内容自己管滚动（内部有固定高的滚动区）时传 true，避免嵌套双滚动条 */
  fixedBody?: boolean
}) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !busy) onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [busy, onClose])

  return createPortal(
    <div
      className="sync-mask"
      role="dialog"
      aria-modal="true"
      aria-label={title}
      onMouseDown={(e) => {
        // 只认遮罩本身：卡片内部的 mousedown 冒泡上来不能误关
        if (e.target === e.currentTarget && !busy) onClose()
      }}
    >
      <div className="modal-card" style={{ maxWidth: width }}>
        <div className="modal-head">
          <b>{title}</b>
          <button className="link-btn" onClick={onClose} disabled={busy}>
            关闭
          </button>
        </div>
        <div className={'modal-body' + (fixedBody ? ' fixed' : '')}>{children}</div>
        {footer && <div className="modal-foot">{footer}</div>}
      </div>
    </div>,
    document.body,
  )
}

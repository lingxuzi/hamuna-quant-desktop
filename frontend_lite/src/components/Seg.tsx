import { useLayoutEffect, useRef, useState } from 'react'

/**
 * 分段选择：一块会滑动的底板。
 *
 * 底板单独一层，按选中项的实测位置定位（不是按等分算）——
 * 「股票/ETF」两段和「全部/日线/分钟」三段宽度不同，用百分比算会错位。
 * 选中项文字用 --tx、底板用白 + 细边，对比度不靠色块。
 */
export interface SegOption<T extends string> {
  value: T
  label: string
}

export function Seg<T extends string>({
  value,
  options,
  onChange,
  size = 'md',
}: {
  value: T
  options: readonly SegOption<T>[]
  onChange: (v: T) => void
  size?: 'md' | 'sm'
}) {
  const box = useRef<HTMLDivElement>(null)
  const [thumb, setThumb] = useState<{ left: number; width: number } | null>(null)

  useLayoutEffect(() => {
    const el = box.current
    if (!el) return
    const measure = () => {
      const on = el.querySelector<HTMLElement>('.seg-item.on')
      setThumb(on ? { left: on.offsetLeft, width: on.offsetWidth } : null)
    }
    measure()
    // 窗口缩放 / 栏宽变化都会让等分宽度变，偏移要跟着重算
    const ro = new ResizeObserver(measure)
    ro.observe(el)
    return () => ro.disconnect()
  }, [value, options.length])

  return (
    <div ref={box} className={'seg' + (size === 'sm' ? ' sm' : '')} role="tablist">
      <span
        className="seg-thumb"
        style={thumb ? { left: thumb.left, width: thumb.width } : { opacity: 0 }}
      />
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          role="tab"
          aria-selected={o.value === value}
          className={'seg-item' + (o.value === value ? ' on' : '')}
          onClick={() => onChange(o.value)}
        >
          {o.label}
        </button>
      ))}
    </div>
  )
}

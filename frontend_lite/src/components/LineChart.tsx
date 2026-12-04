/**
 * 净值曲线。自己画 SVG，不引 echarts —— lite 只需要一条线 + 一条虚线基准，
 * echarts 主包 1MB 换不来任何这里能看见的东西。
 *
 * 支持的交互：悬停显示十字线和数值。键盘不可达，但曲线同时配有下方指标条和
 * 交易明细表，数据本身不是只有图上才有。
 */
import { useEffect, useMemo, useRef, useState } from 'react'

interface Series {
  label: string
  color: string
  dashed?: boolean
  points: { date: string; value: number }[]
}

interface Props {
  series: Series[]
  /** 省略则撑满容器高度 (工作台中间栏就是这么用的) */
  height?: number
  /** 数值格式化，和其它指标条保持一致 */
  format: (v: number) => string
  /** 仅 Y 轴刻度的格式化。绝对金额当刻度会出现 1031576.68 这种六位小数，
   *  缩成万元；悬停提示仍用 format，保持原值。 */
  axisFormat?: (v: number) => string
}

const PAD = { top: 12, bottom: 24, left: 0 }
/** 11px 等宽字体下单个字符约 6.6px；留 8px 间隙，两端各 2px 余量 */
const labelW = (s: string) => Math.ceil(s.length * 6.6) + 12

export function LineChart({ series, height: fixedHeight, format, axisFormat }: Props) {
  const box = useRef<HTMLDivElement>(null)
  const svg = useRef<SVGSVGElement>(null)
  const [hover, setHover] = useState<{ i: number; x: number } | null>(null)
  // 用实测像素尺寸画，而不是 viewBox + preserveAspectRatio="none"：
  // 后者会把线宽和文字一起横向拉伸，曲线拉伸比越大虚实越糊。
  const [box2, setBox2] = useState({ w: 0, h: 0 })

  useEffect(() => {
    const el = box.current
    if (!el) return
    const ro = new ResizeObserver(([entry]) =>
      setBox2({
        w: Math.round(entry.contentRect.width),
        h: Math.round(entry.contentRect.height),
      }),
    )
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  const height = fixedHeight ?? box2.h
  const width = box2.w
  // 轴刻度文案：默认同 format，调用方可单独缩写成「万元」
  const tickText = (t: number) => (axisFormat ?? format)(t)

  const geometry = useMemo(() => {
    const main = series[0]?.points ?? []
    if (main.length < 2 || width < 80) return null

    const all = series.flatMap((s) => s.points.map((p) => p.value)).filter(Number.isFinite)
    const lo = Math.min(...all)
    const hi = Math.max(...all)
    const span = hi - lo || Math.abs(hi) || 1
    const w = width
    // 5 条参考线的文字一起量：绝对金额（824640.88）比归一净值（0.64）宽得多，
    // 固定 56px 装不下就会被右边界切掉。
    const ticks = Array.from({ length: 5 }, (_, k) => lo + (span * k) / 4)
    const right = Math.max(...ticks.map((t) => labelW(tickText(t)))) + 8
    const plotW = w - PAD.left - right
    const plotH = height - PAD.top - PAD.bottom

    const x = (i: number) => PAD.left + (i / (main.length - 1)) * plotW
    const y = (v: number) => PAD.top + plotH - ((v - lo) / span) * plotH

    // 日期刻度：首、尾 + 中间 3 个
    const idxs = [0, Math.round(main.length * 0.25), Math.round(main.length * 0.5), Math.round(main.length * 0.75), main.length - 1]

    return { w, lo, hi, plotW, plotH, right, x, y, ticks, idxs, count: main.length }
  }, [series, height, width, format, axisFormat])

  // 注意: 外层 .chart-wrap 必须始终渲染 —— ResizeObserver 挂在它上面,
  // 提前返回会让它从未挂载, width 永远是 0, 图表永远画不出来。
  if (!geometry) {
    return (
      <div className="chart-wrap" style={fixedHeight ? { height: fixedHeight } : undefined} ref={box}>
        <div className="chart-empty">运行回测后显示净值曲线</div>
      </div>
    )
  }

  const { w, x, y, right, ticks, idxs, count } = geometry

  const onMove = (e: React.MouseEvent<SVGSVGElement>) => {
    const rect = svg.current?.getBoundingClientRect()
    if (!rect) return
    const px = e.clientX - rect.left
    const t = (px - PAD.left) / (w - PAD.left - right)
    if (t < 0 || t > 1) return setHover(null)
    setHover({ i: Math.round(t * (count - 1)), x: px })
  }

  const hoverIdx = hover?.i ?? -1
  const hoverDate = hoverIdx >= 0 ? series[0].points[hoverIdx]?.date : null

  return (
    <div className="chart-wrap" style={fixedHeight ? { height: fixedHeight } : undefined} ref={box}>
      {/* 曲线末点画在 plotW 右缘、线宽外溢 1px；SVG 默认 overflow:visible 会把
          基准线甩到隔壁参数栏上，所以裁在画布内。 */}
      <svg
        ref={svg}
        className="chart"
        width={w}
        height={height}
        style={{ overflow: 'hidden' }}
        onMouseMove={onMove}
        onMouseLeave={() => setHover(null)}
        role="img"
        aria-label={`净值曲线，${series.map((s) => s.label).join(' 与 ')}`}
      >
        {/* 网格 */}
        {ticks.map((t, k) => (
          <g key={k}>
            <line x1={PAD.left} x2={w - right} y1={y(t)} y2={y(t)} className="chart-grid" />
            <text x={w - right + 8} y={y(t) + 4} className="chart-axis">
              {tickText(t)}
            </text>
          </g>
        ))}

        {/* 系列 */}
        {series.map((s) => {
          const d = s.points
            .map((p, i) => `${i === 0 ? 'M' : 'L'}${x(i).toFixed(1)},${y(p.value).toFixed(1)}`)
            .join(' ')
          return (
            <path
              key={s.label}
              d={d}
              className={s.dashed ? 'chart-line dashed' : 'chart-line'}
              stroke={s.color}
              fill="none"
            />
          )
        })}

        {/* 悬停十字线 */}
        {hoverIdx >= 0 && (
          <g>
            <line
              x1={x(hoverIdx)}
              x2={x(hoverIdx)}
              y1={PAD.top}
              y2={height - PAD.bottom}
              className="chart-cross"
            />
            {series.map((s) => {
              const p = s.points[hoverIdx]
              return p ? (
                <circle key={s.label} cx={x(hoverIdx)} cy={y(p.value)} r={3} fill={s.color} />
              ) : null
            })}
          </g>
        )}

        {/* 日期轴 */}
        {idxs.map((i) => {
          const p = series[0].points[i]
          if (!p) return null
          return (
            <text
              key={i}
              x={x(i)}
              y={height - 6}
              className="chart-axis"
              textAnchor={i === 0 ? 'start' : i === count - 1 ? 'end' : 'middle'}
            >
              {p.date}
            </text>
          )
        })}
      </svg>

      {hover && hoverDate && (
        <div
          className="chart-tip num"
          style={{ left: Math.min(Math.max(hover.x + 12, 8), 9999) }}
        >
          <b>{hoverDate}</b>
          {series.map((s) => {
            const p = s.points[hover.i]
            return p ? (
              <span key={s.label}>
                <i style={{ background: s.color }} />
                {s.label} {format(p.value)}
              </span>
            ) : null
          })}
        </div>
      )}
    </div>
  )
}

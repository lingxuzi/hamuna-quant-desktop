// 品牌标志 — 赭石方印里挖出字母 H（白文印）
//
// 与 website/assets/logo.svg、frontend_v2/public/favicon.svg、brand/ 打包图标同源,
// 改图形只改这一份 path。路径用 evenodd: 外方框为墨, 两立柱 + 横梁挖空成 H。
// 颜色用 currentColor 继承父级 (侧栏传 BRAND 赭石, 加载态用 foreground)。
interface LogoProps {
  className?: string
  size?: number
  style?: React.CSSProperties
}

const H_SEAL_PATH =
  'M28 28 H228 V228 H28 Z M64 66 V192 H100 V66 Z M156 66 V192 H192 V66 Z M100 111 H156 V135 H100 Z'

export function Logo({ className, size = 32, style }: LogoProps) {
  return (
    <svg
      viewBox="0 0 256 256"
      width={size}
      height={size}
      fill="currentColor"
      className={className}
      style={style}
      role="img"
      aria-label="H-Quant"
    >
      <path d={H_SEAL_PATH} fillRule="evenodd" />
    </svg>
  )
}
/**
 * 更新检查的纯逻辑：渠道判定 + 语义版本比较。
 *
 * 单独成文件只为一件事 —— 这两条能被 node 直接跑测试，不拖 react-query /
 * fetch 进来。它们各自都有真实的坑：
 *   - 渠道判定错了 → 用户下载到别的平台的安装包。
 *   - 版本比较只看前三段 → 同号重发的包永远不会亮 NEW（发版必须 bump）。
 */

/** 平台串 → 清单渠道名（release.yml 的 channels 键）。 */
export function channelFor(platform: string): string {
  const p = platform.toLowerCase()
  if (p.includes('win')) return 'windows'
  if (p.includes('mac') || p.includes('darwin')) return 'macos-arm64'
  return 'linux-x64'
}

/** 语义版本比较: a<b → -1，相等 → 0，a>b → 1；无法解析按 0.0.0 处理。 */
export function compareVersion(a: string, b: string): number {
  const parse = (v: string) =>
    (v.trim().replace(/^v/i, '').match(/\d+/g) ?? []).slice(0, 3).map(Number)
  const pa = parse(a)
  const pb = parse(b)
  for (let i = 0; i < 3; i++) {
    const d = (pa[i] ?? 0) - (pb[i] ?? 0)
    if (d !== 0) return Math.sign(d)
  }
  return 0
}

/**
 * 策略列表排序。
 *
 * 「最近编辑」用本地记录的顺序 —— 后端列表没有编辑时间，而用户找策略时
 * 十有八九是找刚动过的那条。没记录过的排后面，保持接口给的原始顺序。
 */
export type StrategySortKey = 'recent' | 'name' | 'source' | 'params'

export const STRATEGY_SORTS: { value: StrategySortKey; label: string }[] = [
  { value: 'recent', label: '最近编辑' },
  { value: 'name', label: '名称' },
  { value: 'source', label: '来源' },
  { value: 'params', label: '参数个数' },
]

const SOURCE_ORDER: Record<string, number> = { custom: 0, ai: 1, composite: 2 }

export function sortStrategies<
  T extends { id: string; name: string; source: string; params?: unknown[] },
>(list: readonly T[], key: StrategySortKey, recent: Record<string, number>): T[] {
  const out = [...list]
  if (key === 'name') {
    out.sort((a, b) => a.name.localeCompare(b.name, 'zh-Hans-CN'))
  } else if (key === 'source') {
    out.sort(
      (a, b) =>
        (SOURCE_ORDER[a.source] ?? 9) - (SOURCE_ORDER[b.source] ?? 9) ||
        a.name.localeCompare(b.name, 'zh-Hans-CN'),
    )
  } else if (key === 'params') {
    // 参数多的在前 (可调空间大), 同数量按名称
    out.sort(
      (a, b) =>
        (b.params?.length ?? 0) - (a.params?.length ?? 0) ||
        a.name.localeCompare(b.name, 'zh-Hans-CN'),
    )
  } else {
    // 时间戳大的在前；都没记录过时差值为 0，稳定排序保留原顺序
    out.sort((a, b) => (recent[b.id] ?? 0) - (recent[a.id] ?? 0))
  }
  return out
}

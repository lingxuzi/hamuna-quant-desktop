/**
 * 策略搜索语法（左栏搜索框）。
 *
 * 单词默认按「名称 / ID / 描述 / 标签」模糊匹配；带前缀的单词是结构化过滤：
 *   tag:均线      标签包含「均线」
 *   src:ai        来源是 AI（也认 自定义 / 叠加 / custom / composite）
 * 多个单词是「且」关系（都要满足），例如 `src:custom tag:均线 突破`。
 */

const SRC_ALIAS: Record<string, string> = {
  custom: 'custom',
  ai: 'ai',
  composite: 'composite',
  自定义: 'custom',
  叠加: 'composite',
  组合: 'composite',
}

type Searchable = {
  id: string
  name: string
  description?: string
  tags?: string[]
  source: string
}

export function matchesStrategyQuery(s: Searchable, query: string): boolean {
  const tokens = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  if (!tokens.length) return true
  const tags = (s.tags ?? []).map((t) => t.toLowerCase())
  const haystack = `${s.name} ${s.id} ${s.description ?? ''} ${(s.tags ?? []).join(' ')}`
    .toLowerCase()
  return tokens.every((raw) => {
    const colon = raw.indexOf(':')
    if (colon > 0) {
      const key = raw.slice(0, colon)
      const value = raw.slice(colon + 1)
      if (!value) return true // 只写了前缀: 当作没有过滤条件, 不把列表清空
      if (key === 'tag') return tags.some((t) => t.includes(value))
      if (key === 'src') return SRC_ALIAS[value] === s.source
    }
    return haystack.includes(raw)
  })
}

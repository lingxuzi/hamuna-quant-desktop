import type { DefaultStrategyBasicFilter } from './basicFilterDefaults'
import { basicFilterPython } from './basicFilterDefaults'

/**
 * 把 META.basic_filter 整段换成新参数（代码里是 Python 字面量，不能 JSON 解析后回写）。
 *
 * 只在这个花括号块上做替换，不碰代码其它部分：
 *   · 找 `"basic_filter": {` 的开头，按括号配对找到收尾的 `}`
 *   · 内层用 basicFilterPython 生成，缩进跟着开括号所在行
 *
 * 找不到这个键（策略没写 basic_filter）就原样返回 —— 由调用方决定要不要补。
 */
export function patchBasicFilter(code: string, bf: DefaultStrategyBasicFilter): string {
  const openRe = /^([ \t]*)"basic_filter"\s*:\s*\{/m
  const m = openRe.exec(code)
  if (!m) return code

  const openBrace = code.indexOf('{', m.index)
  if (openBrace < 0) return code

  let depth = 0
  let end = -1
  for (let i = openBrace; i < code.length; i++) {
    const ch = code[i]
    if (ch === '"' || ch === "'") {
      // 跳过字符串字面量里的括号
      const quote = ch
      i++
      while (i < code.length && code[i] !== quote) {
        if (code[i] === '\\') i++
        i++
      }
      continue
    }
    if (ch === '{') depth++
    else if (ch === '}') {
      depth--
      if (depth === 0) {
        end = i
        break
      }
    }
  }
  if (end < 0) return code

  const body = '\n' + basicFilterPython(bf) + '\n' + m[1]
  return code.slice(0, openBrace + 1) + body + code.slice(end)
}

/** 代码里声明的 basic_filter（按后端解析出的 META 值优先, 这里只做兜底） */
export function readBasicFilter(meta: unknown): Partial<DefaultStrategyBasicFilter> | null {
  if (!meta || typeof meta !== 'object') return null
  const bf = (meta as { basic_filter?: unknown }).basic_filter
  return bf && typeof bf === 'object' ? (bf as Partial<DefaultStrategyBasicFilter>) : null
}

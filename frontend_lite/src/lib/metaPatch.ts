/**
 * 改写 META 里的一个字符串字段。只动 META 块内、且是第一层（4 空格缩进）的那一行：
 * params 里的同名 key 是更深缩进，必须留着。找不到就原样返回，不硬造。
 */
export function replaceMetaString(code: string, key: string, value: string): string {
  const start = code.search(/^META\s*=\s*\{/m)
  if (start < 0) return code
  const end = code.indexOf('\n}', start)
  if (end < 0) return code
  const block = code.slice(start, end)
  // key 带引号：Python 字典的键是 "name": 而不是 name:（后者是构造器的写法规避）
  const line = new RegExp(`^(    "?${key}"?\\s*:\\s*)("(?:\\\\.|[^"\\\\])*"|'(?:\\\\.|[^'\\\\])*')`, 'm')
  if (!line.test(block)) return code
  return code.slice(0, start) + block.replace(line, `$1${JSON.stringify(value)}`) + code.slice(end)
}

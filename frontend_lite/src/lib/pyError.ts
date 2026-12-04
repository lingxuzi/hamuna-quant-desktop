/**
 * 后端 `/code/validate` 在语法错误时透传 Python 的 str(SyntaxError)，
 * 形如 `'{' was never closed (<unknown>, line 1)`。
 * 对写策略的人，真正有用的是「哪一行」和「怎么改」，`<unknown>` 是纯噪音。
 *
 * 只翻最常见的几类；认不出就原样返回，不靠猜——猜错比英文更糟。
 */
export function humanizePyError(raw: string): string {
  const line = /line (\d+)/.exec(raw)?.[1]
  const where = line ? `第 ${line} 行` : ''

  const at = (msg: string) => (where ? `${where}：${msg}` : msg)

  if (/was never closed/.test(raw)) {
    const ch = /'(.)' was never closed/.exec(raw)?.[1]
    const name: Record<string, string> = {
      '{': '花括号',
      '[': '方括号',
      '(': '圆括号',
      '"': '双引号',
      "'": '引号',
    }
    return at(`${name[ch ?? ''] ?? '括号'}没有闭合`)
  }
  if (/unterminated triple-quoted string/.test(raw)) return at('三引号字符串没有闭合')
  if (/unterminated string literal/.test(raw)) return at('字符串引号没有闭合')
  if (/unexpected EOF/.test(raw)) return at('代码提前结束，可能有括号或缩进没写完')
  if (/invalid syntax/.test(raw)) return at('语法不完整')
  if (/unexpected indent/.test(raw)) return at('缩进多了')
  if (/expected an indented block/.test(raw)) return at('这一行下面缺少缩进的代码块')
  if (/IndentationError/.test(raw)) return at('缩进不一致')
  if (/invalid character/.test(raw)) return at('出现了非法字符（常见于中文标点）')
  return raw
}

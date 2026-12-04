/**
 * Python 语法高亮 tokenizer。只服务编辑器一页，因此只认 Python 的必要子集：
 * 注释、三种字符串（含三引号跨行）、数字、关键字、全大写常量、函数名。
 *
 * 不引 highlight.js / Prism：为一种语言背 30–100KB，对一个 240KB 的包是 1/6 的增量。
 */

export type TokenClass = 'cm' | 'str' | 'num' | 'kw' | 'const' | 'fn' | 'key' | 'txt'

export interface Token {
  t: string
  c: TokenClass
}

const KEYWORDS = new Set([
  'False', 'None', 'True', 'and', 'as', 'assert', 'async', 'await', 'break', 'class',
  'continue', 'def', 'del', 'elif', 'else', 'except', 'finally', 'for', 'from', 'global',
  'if', 'import', 'in', 'is', 'lambda', 'nonlocal', 'not', 'or', 'pass', 'raise',
  'return', 'try', 'while', 'with', 'yield',
])

// 顺序即优先级：注释 > 字符串 > 数字 > 标识符。
// 三引号必须排在单双引号前面，否则 "" 会先被当成空串吃掉。
const SCAN =
  /(#[^\n]*)|("""[\s\S]*?"""|'''[\s\S]*?'''|[rbfRBF]?"(?:\\.|[^"\\\n])*"|[rbfRBF]?'(?:\\.|[^'\\\n])*')|(\b\d[\d_]*\.?[\d_]*(?:[eE][+-]?\d+)?\b)|([A-Za-z_]\w*)/g

export function highlightPython(src: string): Token[] {
  const out: Token[] = []
  let last = 0
  SCAN.lastIndex = 0

  for (let m = SCAN.exec(src); m; m = SCAN.exec(src)) {
    if (m.index > last) out.push({ t: src.slice(last, m.index), c: 'txt' })

    if (m[1] !== undefined) {
      out.push({ t: m[1], c: 'cm' })
    } else if (m[2] !== undefined) {
      // 紧跟冒号的字符串是字典 key（META 主体）。整块 META 里 key 和 value
      // 同色会读成一片，所以 key 单独给色。
      const after = src.slice(m.index + m[0].length).match(/^\s*(:)(?!=)/)
      out.push({ t: m[2], c: after ? 'key' : 'str' })
    } else if (m[3] !== undefined) {
      out.push({ t: m[3], c: 'num' })
    } else {
      const word = m[4]
      // 全大写标识符（META / EXECUTION_BACKEND / STOP_LOSS）是策略里的声明位，
      // 单独给色让它们从函数体里浮出来 —— 这正是用户要改的那几行。
      const cls: TokenClass = KEYWORDS.has(word)
        ? 'kw'
        : /^[A-Z][A-Z0-9_]*$/.test(word) && word.length > 1
          ? 'const'
          : src[m.index + word.length] === '('
            ? 'fn'
            : 'txt'
      out.push({ t: word, c: cls })
    }
    last = m.index + m[0].length
  }

  if (last < src.length) out.push({ t: src.slice(last), c: 'txt' })
  return out
}

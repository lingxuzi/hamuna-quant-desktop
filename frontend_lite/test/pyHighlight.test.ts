import assert from 'node:assert/strict'
import { highlightPython } from '../src/lib/pyHighlight.ts'

/** 自检：`node --experimental-strip-types src/lib/pyHighlight.test.ts`。不引测试框架。 */
function cls(tokens: ReturnType<typeof highlightPython>, text: string): string {
  return tokens.find((t) => t.t === text)?.c ?? '(缺失)'
}

{
  const t = highlightPython('x = 1  # note')
  assert.equal(cls(t, '# note'), 'cm')
  assert.equal(cls(t, '1'), 'num')
  assert.equal(t.map((x) => x.t).join(''), 'x = 1  # note', '拼接必须还原原文')
}

{
  // 三引号必须优先于单双引号，否则紧跟的 `""` 会被当成空串吃掉
  const t = highlightPython('"""a\nb"""')
  assert.equal(t.length, 1)
  assert.equal(t[0].c, 'str')
  assert.equal(t[0].t, '"""a\nb"""')
}

{
  const t = highlightPython('META = {"k": True}')
  assert.equal(cls(t, 'META'), 'const')
  assert.equal(cls(t, 'True'), 'kw')
  // 冒号前是字典 key，和字符串值分色
  assert.equal(cls(t, '"k"'), 'key')
}

{
  // 列表里的字符串不是 key；切片写法也不是
  assert.equal(cls(highlightPython('tags = ["涨停"]'), '"涨停"'), 'str')
  assert.equal(cls(highlightPython('x = a["k"]'), '"k"'), 'str')
  assert.equal(cls(highlightPython('x = {"k":1, "j":2}'), '"j"'), 'key')
}

{
  const t = highlightPython('def filter(df): return pl.lit(True)')
  assert.equal(cls(t, 'def'), 'kw')
  assert.equal(cls(t, 'filter'), 'fn')
  assert.equal(cls(t, 'lit'), 'fn')
}

{
  // 单字符大写不算常量（循环变量 I、矩阵 N 这类误伤）
  assert.equal(cls(highlightPython('for I in x'), 'I'), 'txt')
}

{
  // 未闭合引号不能把后面整段吞掉
  const src = 'x = "未闭合\nY = 1'
  const t = highlightPython(src)
  assert.equal(t.map((x) => x.t).join(''), src)
}

console.log('pyHighlight: 全部通过')

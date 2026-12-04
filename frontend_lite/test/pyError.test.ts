import assert from 'node:assert/strict'
import { humanizePyError } from '../src/lib/pyError.ts'

/** 自检：node --experimental-strip-types test/pyError.test.ts */
assert.equal(
  humanizePyError("'{' was never closed (<unknown>, line 1)"),
  '第 1 行：花括号没有闭合',
)
// Python 对未闭合三引号的原文是 unterminated triple-quoted ...，不是 never closed
assert.equal(
  humanizePyError('unterminated triple-quoted string literal (detected at line 7)'),
  '第 7 行：三引号字符串没有闭合',
)
assert.equal(
  humanizePyError('unexpected indent (<unknown>, line 12)'),
  '第 12 行：缩进多了',
)
// 认不出的错误原样返回，不猜
const other = 'META 必须是纯字面量字典'
assert.equal(humanizePyError(other), other)
assert.equal(humanizePyError('invalid syntax'), '语法不完整')

console.log('pyError: 全部通过')

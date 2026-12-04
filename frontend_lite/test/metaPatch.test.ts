import assert from 'node:assert/strict'
import { replaceMetaString } from '../src/lib/metaPatch.ts'

/** 自检：node --experimental-strip-types test/metaPatch.test.ts */
const src = `META = {
    "id": "custom_x",
    "name": "旧名",
    "params": [
        {"id": "name", "default": "内层同名不动"},
    ],
}

def filter(df):
    return pl.lit(True)
`

const out = replaceMetaString(src, 'name', '新"名"')
assert.match(out, /"name": "新\\"名\\""/, '特殊字符要转义')
assert.match(out, /"default": "内层同名不动"/, 'params 内层同名 key 不能被改')
assert.match(out, /"id": "custom_x"/, '其他字段不变')
assert.equal(out.split('\n').length, src.split('\n').length, '行数不变')
// 没有 META / 没有该字段时原样返回
assert.equal(replaceMetaString('x = 1\n', 'name', 'a'), 'x = 1\n')
assert.equal(replaceMetaString(src, 'missing', 'a'), src)

console.log('metaPatch: 全部通过')

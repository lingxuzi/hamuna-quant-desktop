import assert from 'node:assert/strict'
import {
  BUILTIN_DEFAULT_BASIC_FILTER,
  basicFilterPython,
} from '../src/lib/basicFilterDefaults.ts'

/** 自检：node --experimental-strip-types test/basicFilterDefaults.test.ts */
const expected = [
  '        "price_min": 5, "price_max": 200,',
  '        "market_cap_min": None,',
  '        "float_cap_min": 3000000000, "float_cap_max": 150000000000,',
  '        "amount_min": None, "amount_max": None,',
  '        "turnover_min": 1, "turnover_max": None,',
  '        "exclude_st": True, "exclude_new_days": 30,',
  '        "boards": ["沪主板", "深主板", "创业板", "科创板"],',
].join('\n')
assert.equal(basicFilterPython(BUILTIN_DEFAULT_BASIC_FILTER), expected)
// boards 为空时回全选, 与完整版 renderBasicFilterPy 一致
const py = basicFilterPython({ ...BUILTIN_DEFAULT_BASIC_FILTER, boards: [] })
assert.match(py, /"boards": \["沪主板", "深主板", "创业板", "科创板", "北交所"\]/)

console.log('basicFilterDefaults: 全部通过')

import assert from 'node:assert/strict'

/**
 * 草稿存取的三条边界。实现直接内联在 EditorPage，这里用同样的逻辑做自检：
 * localStorage 在隐私模式下会抛错，编辑器不能因此打不开。
 * 同时验证「存空串 === 没草稿」，否则一次误触空格就会盖掉真实源码。
 */
const mem = new Map<string, string>()
const fake = {
  getItem: (k: string) => mem.get(k) ?? null,
  setItem: (k: string, v: string) => void mem.set(k, v),
  removeItem: (k: string) => void mem.delete(k),
}

function loadDraft(store: Pick<Storage, 'getItem'> | null, key: string): string | null {
  try {
    const v = store?.getItem(key)
    return v && v.trim() ? v : null
  } catch {
    return null
  }
}

mem.set('k', 'def filter(df):\n    return pl.lit(True)')
assert.equal(loadDraft(fake as Storage, 'k'), mem.get('k'))
assert.equal(loadDraft(fake as Storage, 'missing'), null)

mem.set('blank', '   \n  ')
assert.equal(loadDraft(fake as Storage, 'blank'), null, '空白草稿等于没有')

const broken = {
  getItem() {
    throw new Error('SecurityError: localStorage is disabled')
  },
}
assert.equal(loadDraft(broken as unknown as Storage, 'k'), null, '存储被禁时不能抛错')

console.log('draft: 全部通过')

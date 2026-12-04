// 更新检查的两条纯逻辑：渠道判定与版本比较。
// 版本比较决定「同一个号重发包会不会亮 NEW」——这是发版流程的硬约束，
// 写错会让用户永远收不到修复（compareVersion('0.3.37','0.3.37') === 0）。
import assert from 'node:assert/strict'
import { channelFor, compareVersion } from '../src/lib/updateVersion.ts'

// 渠道串来自 navigator.userAgentData.platform / navigator.platform / userAgent
assert.equal(channelFor('Windows'), 'windows')
assert.equal(channelFor('Win32'), 'windows')
assert.equal(channelFor('macOS'), 'macos-arm64')
assert.equal(channelFor('MacIntel'), 'macos-arm64')
assert.equal(channelFor('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'), 'macos-arm64')
assert.equal(channelFor('Linux x86_64'), 'linux-x64')
assert.equal(channelFor(''), 'linux-x64')

// 同号相等：重发同一个版本号，客户端不会提示更新（必须 bump 版本号的理由）
assert.equal(compareVersion('0.3.37', '0.3.37'), 0)
assert.equal(compareVersion('v0.3.37', '0.3.37'), 0)
assert.equal(compareVersion('0.3.37', '0.3.38'), -1)
assert.equal(compareVersion('0.3.38', '0.3.37'), 1)
assert.equal(compareVersion('0.4.0', '0.3.99'), 1)
// 比较只看前三段，后面的段位不参与
assert.equal(compareVersion('0.3.37-beta1', '0.3.37'), 0)
// 解析不出数字按 0.0.0 处理，不抛
assert.equal(compareVersion('', '0.1.0'), -1)

console.log('updateVersion: ok')

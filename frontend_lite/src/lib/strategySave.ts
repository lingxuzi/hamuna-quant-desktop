import { api } from './api'

/**
 * 保存策略代码 —— 编辑器与「新建策略」弹窗共用同一条链。
 *
 * 后端把 AI 新建的策略强制存成 research_only 草稿（不进列表、不可回测），
 * lite 没有草稿这道工序：保存即上线，所以这里顺手发布。
 * 发布前要过实跑冒烟 —— 没过就抛错，让调用方留在原地改。
 */

/**
 * 名称 → 合法 ID。后端只接受 [A-Za-z0-9_-]，且 create 时前缀必须是 custom_ 或 ai_。
 * 中文名派生不出 ASCII slug，fallback 由调用方给（同一次会话内只取一次）。
 */
export function deriveStrategyId(name: string, isAi: boolean, fallback: string): string {
  const slug = name
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, '_')
    .replace(/^_+|_+$/g, '')
  return `${isAi ? 'ai' : 'custom'}_${slug || fallback}`
}

export async function saveStrategyCode(opts: {
  code: string
  strategyId: string
  name: string
  description: string
  targetSource: 'ai' | 'custom'
  mode: 'create' | 'update'
}): Promise<string> {
  const r = await api.strategySaveCode({
    code: opts.code,
    strategy_id: opts.strategyId,
    target_source: opts.targetSource,
    mode: opts.mode,
    name: opts.name.trim(),
    description: opts.description.trim(),
  })
  if (r.research_only) {
    await api.strategyPublish(opts.strategyId)
  }
  return opts.strategyId
}

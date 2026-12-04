/**
 * 新建策略时的起始模板。实现已收拢到 `strategyTemplates.ts`（按执行后端分份），
 * 这里只保留编辑器原有的调用签名。
 */
import { templateFor, withMeta } from './strategyTemplates'

export function starterCode(id: string, name: string): string {
  return withMeta(templateFor('polars_expr'), id, name)
}

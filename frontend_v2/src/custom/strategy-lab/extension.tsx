import { lazy } from 'react'
import type { FrontendExtension } from '@/extensions/types'
import { IconBacktest } from '@/components/BrandIcons'

export const StrategyLab = lazy(() => import('./Page').then(m => ({ default: m.StrategyLab })))

/**
 * 策略实验室 — 只读观察挖掘全过程: 进化循环、适应度曲线、候选漏斗、逐折证据。
 *
 * 为什么是扩展页: 它不改核心契约, 只消费 /api/backtest/mining 的既有字段;
 * 删目录即卸载, 与其它官方扩展同一种卸载方式。
 */
const extension: FrontendExtension = {
  id: 'official.strategy-lab',
  apiVersion: 1,
  routes: [
    { id: 'strategy-lab', path: '/strategy-lab', component: StrategyLab },
  ],
  navigation: [
    { id: 'strategy-lab', routeId: 'strategy-lab', label: '策略实验室', icon: IconBacktest },
  ],
}

export default extension

import { useState } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { api } from '../lib/api'
import { useUpdateCheck } from '../lib/updateCheck'
import { UpdateDialog } from './UpdateDialog'
import { ComponentSetupDialog } from './ComponentSetupDialog'

/**
 * 顶栏。所有页面共用这一个组件。
 *
 * 导航一律用按钮组，不因皮肤换形态：模拟盘曾经用文字链 + 下划线，
 * 切过去时按钮变链接，整条导航宽度和基线都会跳。导航是「同一件事」，
 * 样式就得只有一套。
 */
export function TopBar() {
  const { pathname } = useLocation()
  const { data: status } = useQuery({
    queryKey: ['dataStatus'],
    queryFn: api.dataStatus,
    staleTime: 60_000,
    refetchInterval: 120_000,
  })

  const latest = status?.daily?.latest_date ?? null
  const pending = status?.stats_pending
  const update = useUpdateCheck()
  const [updateOpen, setUpdateOpen] = useState(false)
  const hasUpdate = update.status === 'found'

  // 启动检测到新版本 → 直接弹窗（纯派生，不用 effect 级联 setState）。
  // 「以后再说」按版本记 sessionStorage：同一版本本会话不再自动打扰，
  // 换新版本重新弹；徽标任何时候都可手动点开。
  const [dismissedVersion, setDismissedVersion] = useState(() => {
    try {
      return sessionStorage.getItem('update_dismissed_version') ?? ''
    } catch {
      return ''
    }
  })
  const showUpdate =
    !!update.info && (updateOpen || (hasUpdate && dismissedVersion !== update.info.latest))
  const dismissUpdate = () => {
    setUpdateOpen(false)
    if (update.info) {
      setDismissedVersion(update.info.latest)
      try {
        sessionStorage.setItem('update_dismissed_version', update.info.latest)
      } catch {
        // 存储不可用只影响「不再打扰」，不影响功能
      }
    }
  }

  return (
    <header className="topbar">
      {/* 品牌行只放产品名 —— 「模拟盘」已经在导航里，放这里会重复 */}
      <div className="topbar-brand">
        <b>H-QUANT</b>
        <span>LITE</span>
      </div>

      <div className="spacer" />

      <div className="topbar-stat">
        <i className={pending ? 'dot warn' : latest ? 'dot' : 'dot off'} />
        {pending ? '数据统计中' : latest ? `数据就绪 · ${latest}` : '暂无数据'}
      </div>

      {/* 有新版本才出现：平时不占位置，也不做常驻「已是最新」的噪音 */}
      {hasUpdate && update.info && (
        <button className="btn upd-badge" onClick={() => setUpdateOpen(true)}>
          {update.info.latest} 可用
        </button>
      )}

      <div className="sep" />
      {/* 按钮样式相同，位置是唯一线索 —— 当前页必须实心，否则用户不知道自己在哪 */}
      <NavBtn to="/" path={pathname}>回测</NavBtn>
      <NavBtn to="/strategies" path={pathname}>策略库</NavBtn>
      <NavBtn to="/editor" path={pathname}>编辑器</NavBtn>
      <NavBtn to="/screener" path={pathname}>选股</NavBtn>
      <NavBtn to="/data" path={pathname}>数据</NavBtn>
      <NavBtn to="/paper" path={pathname}>模拟盘</NavBtn>
      <NavBtn to="/settings" path={pathname}>设置</NavBtn>

      {showUpdate && update.info && (
        <UpdateDialog
          info={update.info}
          current={update.current}
          onClose={dismissUpdate}
        />
      )}

      {/* 首次启动: 运行组件缺失时下载必要文件 (桌面版专有, 装完自动消失) */}
      <ComponentSetupDialog />
    </header>
  )
}

function NavBtn({ to, path, children }: { to: string; path: string; children: React.ReactNode }) {
  return (
    <Link className={'btn' + (path === to ? ' on' : '')} to={to}>
      {children}
    </Link>
  )
}

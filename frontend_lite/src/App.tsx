import { useEffect } from 'react'
import { Navigate, Route, Routes, useLocation, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { api } from './lib/api'
import { Loading } from './components/Loading'
import { LoginPage } from './pages/LoginPage'
import { TerminalPage } from './pages/TerminalPage'
import { PaperPage } from './pages/PaperPage'
import { SettingsPage } from './pages/SettingsPage'
import { DataPage } from './pages/DataPage'

/** 每个路由声明自己用哪套皮肤；标题栏也一起换，避免滚动条/表单控件沿用旧色 */
function useSkin(skin: 'terminal' | 'broker') {
  useEffect(() => {
    document.documentElement.dataset.skin = skin
    document.body.dataset.skin = skin
  }, [skin])
}

function RequireAuth({ children }: { children: React.ReactNode }) {
  const location = useLocation()
  const { data, isPending, isError } = useQuery({
    queryKey: ['authStatus'],
    queryFn: api.authStatus,
    // 后端还在启动时继续重试 (dev 模式前端先起), 别把人直接弹到登录页
    retry: 180,
    retryDelay: 500,
    staleTime: 30_000,
  })

  if (isPending) return <Loading text="连接后端…" className="boot" />

  const authed = !isError && data?.authenticated
  // 未初始化（本地无密码）也走登录页，由登录页区分「设置密码」与「登录」
  if (!authed) {
    // 带上 path+search: 统一工作台的 tab 与选中的策略都在 query 里, 登录后要能回到原处
    const back = location.pathname + location.search
    return <Navigate to={'/login?redirect=' + encodeURIComponent(back)} replace />
  }
  return <>{children}</>
}

export function App() {
  return (
    <Routes>
      <Route path="/login" element={<LoginPage />} />
      <Route
        path="/paper"
        element={
          <RequireAuth>
            <BrokerRoute />
          </RequireAuth>
        }
      />
      <Route
        path="/editor"
        element={
          <RequireAuth>
            <LegacyTabRedirect tab="strategies" />
          </RequireAuth>
        }
      />
      <Route
        path="/screener"
        element={
          <RequireAuth>
            <LegacyTabRedirect tab="screener" />
          </RequireAuth>
        }
      />
      <Route
        path="/data"
        element={
          <RequireAuth>
            <DataRoute />
          </RequireAuth>
        }
      />
      <Route
        path="/strategies"
        element={
          <RequireAuth>
            <LegacyTabRedirect tab="strategies" />
          </RequireAuth>
        }
      />
      <Route
        path="/settings"
        element={
          <RequireAuth>
            <SettingsRoute />
          </RequireAuth>
        }
      />
      <Route
        path="/"
        element={
          <RequireAuth>
            <TerminalRoute />
          </RequireAuth>
        }
      />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  )
}

function TerminalRoute() {
  useSkin('terminal')
  return <TerminalPage />
}

function BrokerRoute() {
  useSkin('broker')
  return <PaperPage />
}

/** 旧路径 (编辑器/选股/策略库) → 统一工作台的对应 tab, 深链继续能用 */
function LegacyTabRedirect({ tab }: { tab: string }) {
  useSkin('terminal')
  const [params] = useSearchParams()
  const next = new URLSearchParams(params)
  next.set('tab', tab)
  return <Navigate to={'/?' + next.toString()} replace />
}

/** 数据页与工作台同为读数页：看覆盖率、看同步任务，都是「现在有什么」 */
function DataRoute() {
  useSkin('terminal')
  return <DataPage />
}

/** 设置页沿用终端皮肤 —— 它是应用配置，不属于模拟盘的券商语境 */
function SettingsRoute() {
  useSkin('terminal')
  return <SettingsPage />
}

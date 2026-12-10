import { useEffect } from 'react'
import { Navigate, Route, Routes, useLocation } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { api } from './lib/api'
import { Loading } from './components/Loading'
import { LoginPage } from './pages/LoginPage'
import { WorkbenchPage } from './pages/WorkbenchPage'
import { PaperPage } from './pages/PaperPage'
import { EditorPage } from './pages/EditorPage'
import { SettingsPage } from './pages/SettingsPage'
import { ScreenerPage } from './pages/ScreenerPage'
import { DataPage } from './pages/DataPage'
import { StrategiesPage } from './pages/StrategiesPage'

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
    return <Navigate to="/login" state={{ from: location.pathname }} replace />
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
            <EditorRoute />
          </RequireAuth>
        }
      />
      <Route
        path="/screener"
        element={
          <RequireAuth>
            <ScreenerRoute />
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
            <StrategiesRoute />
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
  return <WorkbenchPage />
}

function BrokerRoute() {
  useSkin('broker')
  return <PaperPage />
}

/** 编辑器与工作台同属终端皮肤 —— 写策略和跑回测是同一段连续操作 */
function EditorRoute() {
  useSkin('terminal')
  return <EditorPage />
}

/** 选股与工作台同为盘后读数页，共用终端皮肤 */
function ScreenerRoute() {
  useSkin('terminal')
  return <ScreenerPage />
}

/** 策略库与工作台同为策略语境 —— 一个是管库，一个是拿其中一个去回测 */
function StrategiesRoute() {
  useSkin('terminal')
  return <StrategiesPage />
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

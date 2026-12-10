import React from 'react'
import ReactDOM from 'react-dom/client'
import { RouterProvider } from 'react-router-dom'
import { MotionConfig } from 'framer-motion'
import { QueryClient, QueryCache, QueryClientProvider } from '@tanstack/react-query'
import { PersistQueryClientProvider } from '@tanstack/react-query-persist-client'
import { initializeFrontendExtensions } from './extensions/bootstrap'
import { installTspExtBridge, loadRuntimePageExtensions } from './extensions/runtime'
import { stockPreviewUi } from './lib/stockPreviewStore'
import { api, ApiError, waitForBackend } from './lib/api'
import { ComponentSetupGate, preflightComponentSetup } from './components/ComponentSetupDialog'
import { retryDelay } from './lib/refreshPolicy'
import { QK } from './lib/queryKeys'
import { cn } from './lib/cn'
import * as format from './lib/format'
import { createAppPersister, shouldPersistQuery, PERSIST_BUSTER } from './lib/queryPersist'
import { hydrateUiPrefs } from './lib/uiPrefs'
import { applyPageZoom, getPageZoom } from './lib/pageZoom'
import { applyTheme, getTheme } from './lib/theme'
// 字体自托管 (@fontsource): 替代 rsms.me / Google Fonts 渲染阻塞外链,
// 内网/离线部署不再白屏等字体。权重覆盖 tailwind 全部用量 (300-900)。
// 中文同样内置: Windows 自带的中文字体栈只有宋体/雅黑, 宋体在小字号下发虚,
// 而原字体栈里的 Noto/PingFang 在 Windows 上一个都没有, 会静默回退。
// 用变量字体 (一个文件覆盖 100-900) + unicode-range 分片, 浏览器只下载
// 页面实际用到的那几片, 不是 4MB 全量。
import '@fontsource-variable/noto-sans-sc'
import '@fontsource-variable/noto-serif-sc'
import '@fontsource/inter/300.css'
import '@fontsource/inter/400.css'
import '@fontsource/inter/500.css'
import '@fontsource/inter/600.css'
import '@fontsource/inter/700.css'
import '@fontsource/inter/900.css'
import '@fontsource/jetbrains-mono/400.css'
import '@fontsource/jetbrains-mono/500.css'
import '@fontsource/jetbrains-mono/600.css'
import '@fontsource/jetbrains-mono/700.css'
import './index.css'

// 全局认证拦截: 任何 query/mutation 收到 401 (未登录/会话过期) → 跳登录页。
// api.ts 的 request() 已对 401 静默 (不弹 toast), 这里统一负责跳转。
// 排除 /login 自身的请求, 避免登录页请求失败又跳登录形成死循环。
const _redirectToLogin = (() => {
  let redirecting = false
  return (err: unknown) => {
    if (redirecting) return
    if (!(err instanceof Error)) return
    const msg = err.message || ''
    // 401 (未登录/会话过期) → 跳登录页
    // 403 未初始化 (面板未设密码, 公网访问) → 也跳登录页(显示设密码提示)
    const is401 = msg.includes('未登录') || msg.includes('会话已过期') || msg.includes('401')
    const isNotInit = msg.includes('尚未初始化访问密码') || msg.includes('NOT_INITIALIZED')
    if (!is401 && !isNotInit) return
    // 已在登录页则不跳(避免死循环)
    if (window.location.pathname === '/login') return
    redirecting = true
    const redirect = encodeURIComponent(window.location.pathname + window.location.search)
    window.location.href = `/login?redirect=${redirect}`
  }
})()

const queryClient = new QueryClient({
  queryCache: new QueryCache({
    onError: (err) => _redirectToLogin(err),
  }),
  defaultOptions: {
    queries: {
      staleTime: 5_000,           // 5s 内复用,与 §4.2 Repository 不变量一致
      refetchOnWindowFocus: false,
      retryDelay: (attempt, error) => retryDelay(attempt, error instanceof ApiError ? error.retryAfterMs : undefined),
    },
    mutations: {
      onError: (err) => _redirectToLogin(err),
    },
  },
})

async function bootstrap() {
  // 界面偏好回填: 桌面版启动端口从 3018 起递增, 端口一变 origin 就变, 只存
  // localStorage 的设置 (通知/声效/语音/外链模板/缩放) 会读不到。后端保存权威
  // 副本，回填后重放主题与缩放，更新已挂载的界面和图表。首帧仍由内联脚本应用缓存。
  // 不 await: 网络慢时不能拖住首屏。
  void hydrateUiPrefs().then(() => {
    applyPageZoom(getPageZoom())
    applyTheme(getTheme())
  })
  await initializeFrontendExtensions()
  // 页面插件能力桥: 共享 api/QK/cn/format 和宿主 UI 操作，不复制弹窗状态。
  installTspExtBridge({ api, QK, cn, format, ui: stockPreviewUi })
  // 运行时页面插件: 必须在 router 模块求值(finalize + 建路由表)之前挂载
  await loadRuntimePageExtensions()

  const root = ReactDOM.createRoot(document.getElementById('root')!)
  // 运行组件预检必须早于登录硬守卫: 登录成功后立刻开始同步数据, 那时才发现
  // 缺运行组件已经太晚 (同步会一路超时)。需要下载就先渲染阻塞页, 装齐或用户
  // 选择稍后再进, 再走下面的登录判定。
  if (await preflightComponentSetup()) {
    // 门禁页也要发请求, 必须包一层 Provider —— 持久化那层不用 (下载进度不该落盘)
    root.render(
      <QueryClientProvider client={queryClient}>
        <ComponentSetupGate onReady={() => void continueBoot(root)} />
      </QueryClientProvider>,
    )
    return
  }
  await continueBoot(root)
}

async function continueBoot(root: ReactDOM.Root) {
  // 硬守卫: 首次必须登录。未认证 (且不在登录页) 直接跳 /login, 避免先渲染外壳
  // 再靠接口 401 跳转造成的首屏闪现。center 模式后端口禁下必然需要登录。
  // 状态查询失败 (中心不可达等) 也跳 /login, 由 Auth 页显示错误并兜底。
  if (window.location.pathname !== '/login') {
    // dev 模式前端先起, 后端还在启动 → 先等它答话, 否则首屏直接报「连不上」
    await waitForBackend()
    try {
      const status = await api.authStatus()
      if (!status.authenticated) {
        const redirect = encodeURIComponent(window.location.pathname + window.location.search)
        window.location.replace(`/login?redirect=${redirect}`)
        return
      }
    } catch {
      // 未初始化 / 中心不可达等情况: 交给 Auth 页与 401 拦截处理
      const redirect = encodeURIComponent(window.location.pathname + window.location.search)
      window.location.replace(`/login?redirect=${redirect}`)
      return
    }
  }

  const { router } = await import('./router')
  root.render(
    <React.StrictMode>
      <PersistQueryClientProvider
        client={queryClient}
        persistOptions={{
          persister: createAppPersister(),
          buster: PERSIST_BUSTER,
          // 恢复超过 1 天的缓存直接丢弃 (慢变族一天内必然后台刷新过)
          maxAge: 24 * 60 * 60 * 1000,
          dehydrateOptions: { shouldDehydrateQuery: shouldPersistQuery },
        }}
      >
        {/* 用户开了「降低动效」时, framer-motion 的位移/缩放动画整体退化为
            直接呈现 (只保留透明度过渡)。CSS 侧的 @media (prefers-reduced-motion)
            管不到 JS 驱动的动画, 全局 MotionConfig 是唯一一处开关。 */}
        <MotionConfig reducedMotion="user">
          <RouterProvider router={router} />
        </MotionConfig>
      </PersistQueryClientProvider>
    </React.StrictMode>,
  )
}

void bootstrap()

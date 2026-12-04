import React from 'react'
import ReactDOM from 'react-dom/client'
import { QueryClient, QueryClientProvider, QueryCache } from '@tanstack/react-query'
import { BrowserRouter } from 'react-router-dom'
import { App } from './App'
import { ApiError } from './lib/api'
import '@fontsource-variable/noto-sans-sc'
import '@fontsource/jetbrains-mono/400.css'
import '@fontsource/jetbrains-mono/500.css'
import '@fontsource/jetbrains-mono/600.css'
import './styles.css'
import './layout.css'

// 401 统一跳登录（同 v2 的口径）
const redirectToLogin = (() => {
  let redirecting = false
  return (err: unknown) => {
    if (redirecting || !(err instanceof Error)) return
    const status = err instanceof ApiError ? err.status : 0
    const msg = err.message || ''
    if (status !== 401 && !msg.includes('未被初始化') && !msg.includes('NOT_INITIALIZED')) return
    if (window.location.pathname === '/login') return
    redirecting = true
    window.location.replace(`/login?redirect=${encodeURIComponent(window.location.pathname)}`)
  }
})()

const queryClient = new QueryClient({
  queryCache: new QueryCache({ onError: redirectToLogin }),
  defaultOptions: {
    queries: { staleTime: 5_000, refetchOnWindowFocus: false, retry: 1 },
    mutations: { onError: redirectToLogin },
  },
})

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <QueryClientProvider client={queryClient}>
      <BrowserRouter>
        <App />
      </BrowserRouter>
    </QueryClientProvider>
  </React.StrictMode>,
)

import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'node:path'

// 与 frontend_v2 同一套代理口径: dev 时 /api 转发到 dev.sh 拉起的 FastAPI。
const backendHost = process.env.BACKEND_HOST || '127.0.0.1'
const proxyHost = ['0.0.0.0', '::'].includes(backendHost) ? '127.0.0.1' : backendHost
const backendPort = process.env.BACKEND_PORT || '3018'
const backendTarget = `http://${proxyHost}:${backendPort}`

// 仅演示/截图用: 设 DEMO_COOKIE=<tf_session 值> 时给 /api 代理请求注入会话 cookie。
// 后端是 center 模式且本机没有中心账号, 正式环境绝不设置这个变量。
const demoCookie = process.env.DEMO_COOKIE || ''

export default defineConfig({
  plugins: [react()],
  resolve: {
    alias: { '@': path.resolve(__dirname, './src') },
  },
  server: {
    host: '0.0.0.0',
    port: 3013,
    proxy: {
      '/api': {
        target: backendTarget,
        configure: (proxy) => {
          if (!demoCookie) return
          proxy.on('proxyReq', (req) => {
            req.setHeader('cookie', `tf_session=${demoCookie}`)
          })
        },
      },
      '/health': backendTarget,
    },
  },
  build: {
    // 产物路径与后端 STATIC_DIR 约定一致 (backend/app/main.py 的静态托管)
    outDir: 'dist-lite',
    sourcemap: false,
  },
})

import { useState } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery } from '@tanstack/react-query'
import { api, ApiError } from '../lib/api'
import { Loading } from '../components/Loading'

export function LoginPage() {
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const redirect = params.get('redirect') || '/'

  const { data: status, isPending } = useQuery({
    queryKey: ['authStatus'],
    queryFn: api.authStatus,
    // dev 模式前端先起, 后端还在启动 → 一直重试到它答话, 期间显示「连接后端…」
    retry: 180,
    retryDelay: 500,
    staleTime: 0,
  })

  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [error, setError] = useState('')

  const login = useMutation({
    mutationFn: () => api.authLogin(password, username),
    onSuccess: () => navigate(redirect, { replace: true }),
    onError: (err) => setError(err instanceof ApiError ? err.message : '登录失败'),
  })

  const isCenter = status?.mode === 'center'

  return (
    <div className="login-wrap" data-skin="terminal">
      <form
        className="login-card"
        onSubmit={(e) => {
          e.preventDefault()
          setError('')
          login.mutate()
        }}
      >
        <div className="login-brand">
          <b>H-QUANT</b>
          <span>LITE</span>
        </div>

        {isPending ? (
          <Loading text="连接后端…" className="dim" style={{ padding: '24px 0' }} />
        ) : (
          <>
            {isCenter && (
              <label className="field">
                <span>账号</span>
                <input
                  className="input"
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  autoComplete="username"
                  autoFocus
                />
              </label>
            )}
            <label className="field">
              <span>密码</span>
              <input
                className="input"
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="current-password"
                autoFocus={!isCenter}
              />
            </label>

            {error && <div className="banner">{error}</div>}

            <button className="btn primary lg block" disabled={!password || login.isPending}>
              {login.isPending ? '登录中…' : '登录'}
            </button>
          </>
        )}
      </form>
    </div>
  )
}

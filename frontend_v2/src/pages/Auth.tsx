/**
 * 访问认证页 — 两种形态, 由后端 /api/auth/status 的 mode 决定。
 *
 *   - center(账号由团队数据中心管理): 「登录 / 注册」两个 tab, 账号+密码。
 *   - local (未配中心, 本地密码):
 *       configured=false → 「设置访问密码」(首次)
 *       configured=true  → 「登录」
 *
 * 版式取自 design/v2/31-login.html: 卷首 + 工具条 + 左表单 / 右认证状态两栏。
 *
 * 安全:
 *   - 设置密码/注册接口后端限本机/内网; 公网会被 403, 页面据此提示。
 *   - 登录失败由后端限流(5次锁5分钟), 429 时前端显示提示。
 */
import { useEffect, useState, type FormEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import { useMutation } from '@tanstack/react-query'
import { Eye, EyeOff, Loader2 } from 'lucide-react'
import { api } from '@/lib/api'
import { Inscription } from '@/components/Inscription'
import { Toolbar } from '@/components/Toolbar'

/** 后端登录限流: 连续 5 次失败锁 5 分钟 (backend/app/api/auth.py 的 _MAX_FAILS/_LOCK_SECONDS) */
const FAIL_LIMIT = '5 次 / 5 分钟'

type AuthStatus = { mode: 'center' | 'local'; configured: boolean; authenticated: boolean }

/** YYYY-MM-DD (浏览器本地时区) — 仅登录页卷首展示用; 行情真日期需登录后由行情接口提供 */
function localDate(): string {
  const d = new Date()
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`
}

export function Auth() {
  const navigate = useNavigate()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [confirmPassword, setConfirmPassword] = useState('')
  const [inviteCode, setInviteCode] = useState('')
  const [showPwd, setShowPwd] = useState(false)
  const [localError, setLocalError] = useState('')
  // center 模式的面板: login | register
  const [centerTab, setCenterTab] = useState<'login' | 'register'>('login')

  const [status, setStatus] = useState<AuthStatus | null>(null)
  useEffect(() => {
    api.authStatus().then(s => {
      setStatus(s)
      if (s.authenticated) navigate('/', { replace: true })
    }).catch(() => setStatus({ mode: 'local', configured: false, authenticated: false }))
  }, [navigate])

  const isCenter = status?.mode === 'center'
  // local 模式才可能有「首次设密码」; center 模式 configured 恒 true, 只会登录/注册
  const isSetup = !isCenter && !status?.configured
  const isRegister = isCenter && centerTab === 'register'

  const submitMut = useMutation({
    mutationFn: async () => {
      if (isRegister) return api.authRegister(username, password, inviteCode)
      if (isCenter) return api.authLogin(password, username)
      if (isSetup) return api.authSetup(password)
      return api.authLogin(password)
    },
    onSuccess: () => {
      const redirect = new URLSearchParams(window.location.search).get('redirect') || '/'
      navigate(redirect, { replace: true })
    },
    onError: (err: any) => {
      const msg = err?.message || (isSetup ? '设置失败' : isRegister ? '注册失败' : '登录失败')
      setLocalError(msg)
    },
  })

  const handleSubmit = (e: FormEvent) => {
    e.preventDefault()
    setLocalError('')
    if (isCenter) {
      if (!username.trim()) { setLocalError('请输入账号名'); return }
      if (isRegister) {
        if (password.length < 6) { setLocalError('密码至少 6 位'); return }
        if (password !== confirmPassword) { setLocalError('两次密码不一致'); return }
      }
    } else if (isSetup) {
      if (password.length < 6) { setLocalError('密码至少 6 位'); return }
      if (password !== confirmPassword) { setLocalError('两次密码不一致'); return }
    }
    submitMut.mutate()
  }

  if (!status) {
    return (
      <div className="min-h-full bg-base grid place-items-center">
        <Loader2 className="h-[20px] w-[20px] animate-spin text-muted" />
      </div>
    )
  }

  const title = isRegister ? '注册账号' : isSetup ? '设置访问密码' : '登录访问'
  const subtitle = isRegister
    ? '注册后即可登录使用'
    : isSetup
      ? '首次使用，请为面板设置访问密码'
      : isCenter ? '请使用团队数据中心账号登录' : '请输入访问密码以继续'

  return (
    <div className="page scroll-shell h-full overflow-auto scrollbar-gutter-stable">
      <Inscription
        title="登录" subtitle="身份核验" seal="凭"
        date={localDate()} running={false}
      />

      <Toolbar
        left={
          <>
            <span className="tb-chip">{isCenter ? '数据中心账号' : status.configured ? '已设密码' : '未设密码'}</span>
            <span className="tb-chip">{status.authenticated ? '当前已登录' : '当前未登录'}</span>
          </>
        }
      />

      <div className="auth">
        <div className="auth-card">
          <div className="auth-brand">H-Quant</div>
          <div className="auth-seal">凭</div>
          <h1>{title}</h1>
          <p>{subtitle}</p>

          {isCenter && (
            <div className="auth-tabs" role="tablist">
              <button
                type="button" role="tab" aria-selected={centerTab === 'login'}
                className={`ctl-btn ctl-sm w-full${centerTab === 'login' ? ' pri' : ''}`}
                onClick={() => { setCenterTab('login'); setLocalError('') }}
              >登录</button>
              <button
                type="button" role="tab" aria-selected={centerTab === 'register'}
                className={`ctl-btn ctl-sm w-full${centerTab === 'register' ? ' pri' : ''}`}
                onClick={() => { setCenterTab('register'); setLocalError('') }}
              >注册</button>
            </div>
          )}

          <form className="auth-form" onSubmit={handleSubmit}>
            {isCenter && (
              <>
                <label htmlFor="un">账号</label>
                <input
                  id="un"
                  className="ctl ctl-md ctl-input w-full"
                  type="text"
                  value={username}
                  onChange={e => setUsername(e.target.value)}
                  autoFocus
                  autoComplete="username"
                  placeholder="数据中心账号名"
                />
              </>
            )}

            <label htmlFor="pw" className="mt-4">{isCenter ? '密码' : '访问密码'}</label>
            <div className="auth-pw">
              <input
                id="pw"
                className="ctl ctl-md ctl-input w-full tracking-[.18em]"
                type={showPwd ? 'text' : 'password'}
                value={password}
                onChange={e => setPassword(e.target.value)}
                autoFocus={!isCenter}
                autoComplete={isRegister || isSetup ? 'new-password' : 'current-password'}
              />
              <button
                type="button"
                onClick={() => setShowPwd(s => !s)}
                tabIndex={-1}
                aria-label={showPwd ? '隐藏密码' : '显示密码'}
              >
                {showPwd ? <EyeOff className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />}
              </button>
            </div>

            {(isSetup || isRegister) && (
              <>
                <label htmlFor="pw2" className="mt-4">确认密码</label>
                <input
                  id="pw2"
                  className="ctl ctl-md ctl-input w-full tracking-[.18em]"
                  type={showPwd ? 'text' : 'password'}
                  value={confirmPassword}
                  onChange={e => setConfirmPassword(e.target.value)}
                  placeholder="再次输入密码"
                  autoComplete="new-password"
                />
              </>
            )}

            {isRegister && (
              <>
                <label htmlFor="inv" className="mt-4">邀请码 (可选)</label>
                <input
                  id="inv"
                  className="ctl ctl-md ctl-input w-full"
                  type="text"
                  value={inviteCode}
                  onChange={e => setInviteCode(e.target.value)}
                  placeholder="团队邀请码, 无则留空"
                  autoComplete="off"
                />
              </>
            )}

            {(localError || submitMut.error) && (
              <p className="mt-3 text-[11px] leading-relaxed text-danger">
                {localError || submitMut.error?.message}
              </p>
            )}

            <button
              type="submit"
              disabled={submitMut.isPending}
              className="ctl-btn ctl-sm pri mt-1 w-full"
              style={{ padding: '8px 0', fontSize: '11.5px' }}
            >
              {submitMut.isPending ? '处理中…'
                : isRegister ? '注册并进入'
                  : isSetup ? '设置并进入' : '登录'}
            </button>
          </form>

          <p className="auth-foot">
            {isCenter ? (
              <>账号由团队数据中心统一管理。注册需在服务器本机或内网访问时操作，连续输错 5 次将锁定 5 分钟。</>
            ) : isSetup ? (
              <>出于安全考虑, 首次设置密码需在服务器本机或内网访问时操作。公网环境下仅可登录。部署说明见随程序分发的 deploy-password 文档。</>
            ) : (
              <>密码由首次访问时设置。连续输错 5 次将锁定 5 分钟。</>
            )}
          </p>
        </div>

        <div className="auth-side">
          <div className="fig-h">认 证 状 态</div>
          <table className="dt">
            <colgroup><col /><col style={{ width: 110 }} /></colgroup>
            <thead><tr><th>项</th><th>值</th></tr></thead>
            <tbody>
              <tr><td>认证方式</td><td className="ok">{isCenter ? '数据中心账号' : '本地密码'}</td></tr>
              {!isCenter && (
                <tr><td>访问密码</td><td className={status.configured ? 'ok' : 'z'}>{status.configured ? '已设置' : '未设置'}</td></tr>
              )}
              <tr><td>当前会话</td><td className={status.authenticated ? 'ok' : 'z'}>{status.authenticated ? '已登录' : '未登录'}</td></tr>
              <tr><td>失败限流</td><td>{FAIL_LIMIT}</td></tr>
            </tbody>
          </table>
          <p className="mt-3 max-w-[40ch] text-[10.5px] leading-[1.8] text-secondary">
            {isCenter
              ? '账号由团队数据中心统一分发，登录后本机自动取得数据访问凭证。本地数据与配置不受影响。'
              : '同一页面同时服务两种状态：未设密码时显示「设置访问密码」，已设密码时显示「登录访问」。设密码接口只接受本机或内网请求，公网访问会被拒绝并在此页提示。'}
          </p>
        </div>
      </div>
    </div>
  )
}
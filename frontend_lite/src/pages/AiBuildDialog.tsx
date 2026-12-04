import { useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Modal } from '../components/Modal'
import { api, ApiError, type AiBuildResult } from '../lib/api'
import { AI_BACKENDS, type AiBackend } from '../lib/strategyTemplates'

/**
 * AI 生成策略。形态对齐 frontend_v2 的 StrategyBuilderDialog，但只保留
 * 两条真正需要的路：① 描述规则 → ② 预览代码 / 继续用 AI 改。
 *
 * 不做「自定义编写」页签：lite 的编辑器整页就是写代码的地方，在弹窗里再放
 * 一个代码框会出现两个可编辑的代码真相。
 *
 * 执行后端在这里选，传给 /build/stream —— 之前 lite 把它写死成 polars_expr，
 * 想要矩阵原生策略就只能手改代码。
 */
export function AiBuildDialog({
  strategyId,
  defaultName,
  defaultDescription,
  onAccept,
  onClose,
}: {
  /** 生成时带上的 ID，后端会用它覆写代码 META 里的 id */
  strategyId: string
  defaultName: string
  defaultDescription: string
  onAccept: (code: string, meta: { name?: string; description?: string }) => void
  onClose: () => void
}) {
  const [step, setStep] = useState<1 | 2>(1)
  const [backend, setBackend] = useState<AiBackend>('auto_qmt')
  const [name, setName] = useState(defaultName)
  const [description, setDescription] = useState(defaultDescription)
  const [rules, setRules] = useState('')
  const [code, setCode] = useState('')
  const [instruction, setInstruction] = useState('')
  const [loading, setLoading] = useState(false)
  const [rounds, setRounds] = useState(0)
  // 实跑冒烟结果：hits = 最近交易日按这套规则筛出的票数
  const [smoke, setSmoke] = useState<{ ok?: boolean; hits?: number; as_of?: string } | null>(null)
  const [error, setError] = useState('')
  const codeBox = useRef<HTMLPreElement>(null)

  const aiQ = useQuery({ queryKey: ['aiStatus'], queryFn: api.strategyAiStatus, staleTime: 60_000 })
  const aiConfigured = aiQ.data?.configured ?? false

  // 流式输出时把预览钉在底部，否则用户只看到开头几行不动
  useEffect(() => {
    const el = codeBox.current
    if (el) el.scrollTop = el.scrollHeight
  }, [code])

  const run = async (step: 1 | 2) => {
    setLoading(true)
    setError('')
    if (step === 1) {
      setCode('')
      setRounds(0)
      setSmoke(null)
    }
    try {
      let result: AiBuildResult | null = null
      const stream =
        step === 1
          ? api.strategyBuildStream(1, {
              name: name.trim() || 'AI 策略',
              description: description.trim(),
              direction: 'long',
              rules: rules.trim(),
              strategy_id: strategyId,
              execution_backend: backend,
            })
          : // step2 不传后端：后端会跟随现有代码，改代码不该顺手换执行引擎
            api.strategyBuildStream(2, {
              current_code: code,
              instruction: instruction.trim(),
              strategy_id: strategyId,
            })
      let draft = step === 1 ? '' : code
      for await (const evt of stream) {
        if (evt.type === 'delta') {
          draft += evt.content
          setCode(draft)
        } else if (evt.type === 'error') {
          throw new Error(evt.message)
        } else if (evt.type === 'result') {
          result = evt
        }
      }
      if (!result) throw new Error('AI 没有返回结果，请重试。')
      if (!result.valid) {
        setError(result.error || result.smoke?.message || '生成结果未通过校验。')
        return
      }
      setCode(result.code)
      setRounds(result.verify_rounds ?? 0)
      setSmoke(result.smoke ?? null)
      setInstruction('')
      // 实跑没过但静态校验通过: 生成期已经回炉过几轮还是跑不通。这时必须当场
      // 说清楚 —— 否则用户以为生成成功, 点保存才被 smoke 拦下, 报错还看不懂。
      if (result.smoke && !result.smoke.ok) {
        setError('实跑失败：' + smokeIssueText(result.smoke))
      }
      if (step === 1) setStep(2)
    } catch (e) {
      setError(aiErrorText(e))
    } finally {
      setLoading(false)
    }
  }

  const accept = () => {
    onAccept(code, { name: name.trim(), description: description.trim() })
    onClose()
  }

  const canGenerate = !loading && aiConfigured && Boolean(rules.trim() || description.trim())

  return (
    <Modal
      title={step === 1 ? 'AI 生成策略 · 第 1 步 / 2' : 'AI 生成策略 · 第 2 步 / 2'}
      onClose={onClose}
      width={820}
      busy={loading}
      // 第 2 步代码区自己滚；第 1 步是表单，内容超高时交给 modal-body 整体滚，
      // 否则 flex 会把 label 压没（窄视口下标签先消失、只剩输入框）。
      fixedBody={step === 2}
      footer={
        <>
          {step === 2 && (
            <button className="btn" disabled={loading} onClick={() => setStep(1)}>
              上一步
            </button>
          )}
          <div className="spacer" />
          <button className="btn" disabled={loading} onClick={onClose}>
            取消
          </button>
          {step === 1 ? (
            <button className="btn primary" disabled={!canGenerate} onClick={() => run(1)}>
              {loading ? '生成中…' : '生成策略'}
            </button>
          ) : (
            <button
              className="btn primary"
              // 实跑没过就别让「使用此代码」把人带进保存环节再被拦一次:
              // 3 轮回炉后仍跑不通, 只能继续用 AI 改或手动修。
              disabled={loading || !code.trim() || smoke?.ok === false}
              title={smoke?.ok === false ? '实跑未通过，请继续用 AI 修改' : undefined}
              onClick={accept}
            >
              使用此代码
            </button>
          )}
        </>
      }
    >
      <div className={"ai-dlg" + (step === 1 ? " form" : "")}>
        {step === 1 ? (
          <>
            <div className="fld col">
              <label>名称</label>
              <input
                className="input"
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="例如：均线回踩反弹"
              />
            </div>
            <div className="fld col">
              <label>说明</label>
              <input
                className="input"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="一句话描述这张表在选什么票"
              />
            </div>

            <div className="fld col">
              <label>执行后端</label>
              <div className="ai-backends">
                {AI_BACKENDS.map((b) => (
                  <button
                    key={b.value}
                    type="button"
                    aria-pressed={backend === b.value}
                    className={'ai-backend' + (backend === b.value ? ' on' : '')}
                    onClick={() => setBackend(b.value)}
                  >
                    <b>{b.label}</b>
                    <span>{b.hint}</span>
                  </button>
                ))}
              </div>
            </div>

            <div className="fld col">
              <label>选股规则</label>
              <textarea
                className="input area"
                rows={7}
                value={rules}
                onChange={(e) => setRules(e.target.value)}
                placeholder={
                  backend === 'matrix_native'
                    ? '例：收盘价站上 20 日均线，且连续 3 日成交额放大（需要跨日状态时用矩阵后端）'
                    : backend === 'polars_expr'
                      ? '例：收盘价站上 20 日均线，且当日成交额大于 2 亿（只写当日条件）'
                      : '例：20 日均线上穿 60 日均线，且当日成交额大于 2 亿'
                }
              />
            </div>

            {aiQ.isSuccess && !aiConfigured && (
              <div className="hint warn">
                未配置 AI。请先到
                <Link className="link-btn" to="/settings" onClick={onClose}>
                  设置
                </Link>
                填写接口地址与模型。
              </div>
            )}

            {error && <div className="banner">{error}</div>}

            {loading && (
              <div className="ai-stream">
                <div className="ai-stream-head">
                  <span>生成中…</span>
                  <span className="num dim">{code.length} 字符</span>
                </div>
                <pre className="ai-code num" ref={codeBox}>
                  {code}
                </pre>
              </div>
            )}
          </>
        ) : (
          <>
            <div className="ai-preview-head">
              <span className="sect">策略代码</span>
              <span className="num dim">
                {code.split('\n').length} 行{rounds ? ` · 回炉 ${rounds} 次` : ''}
                {smoke?.ok
                  ? ` · 实跑命中 ${smoke.hits ?? 0} 只${smoke.as_of ? `（${smoke.as_of}）` : ''}`
                  : ''}
              </span>
            </div>
            <pre className="ai-code num fill" ref={codeBox}>
              {code}
            </pre>

            {error && <div className="banner">{error}</div>}

            <div className="fld ai-modify">
              <input
                className="input"
                value={instruction}
                onChange={(e) => setInstruction(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && instruction.trim() && !loading) void run(2)
                }}
                placeholder="继续修改：例如把均线改成 30 日、加一个换手率条件"
              />
              <button
                className="btn"
                disabled={loading || !instruction.trim()}
                onClick={() => run(2)}
              >
                {loading ? '修改中…' : 'AI 修改'}
              </button>
            </div>
          </>
        )}
      </div>
    </Modal>
  )
}

/**
 * 实跑失败的可读文案。numpy/polars 的原始异常是整句英文
 * (``operands could not be broadcast together with shapes (43,5583) (44,5583)``),
 * 用户看不出该怎么办 —— 按已知形态给一句能行动的说明, 原文留在后面。
 */
function smokeIssueText(smoke: { issues?: { message?: string }[]; message?: string }): string {
  const raw = smoke.issues?.[0]?.message || smoke.message || '未知错误'
  if (/could not be broadcast together/.test(raw)) {
    return '策略里手写的滚动窗口形状差一行（常见于 np.cumsum 差分算均线），请让 AI 改用 valid_rolling_mean'
  }
  if (/matrix shape .* does not match expected/.test(raw)) {
    return '信号矩阵形状与行情矩阵不一致，请让 AI 用 market.shape 建矩阵'
  }
  return raw
}

/**
 * 上游 AI 网关的报错是整段 JSON（含 request id、内部错误码），原样印到界面上
 * 既看不懂也没法行动。按已知错误码翻成人话。
 */
function aiErrorText(e: unknown): string {
  const raw = e instanceof ApiError ? e.message : String(e)
  if (/insufficient_user_quota|套餐已失效|余额/.test(raw)) {
    return 'AI 账号额度不足或套餐已过期，请到设置里换一个可用的接口与密钥。'
  }
  if (/401|invalid.*key|unauthorized/i.test(raw)) {
    return 'AI 接口密钥无效，请到设置里重新填写。'
  }
  if (/timed? ?out|超时/i.test(raw)) {
    return 'AI 生成超时，可减少规则描述后重试。'
  }
  if (/402|403/.test(raw)) {
    return 'AI 接口拒绝请求（额度或权限问题），请检查设置里的账号。'
  }
  const first = raw
    .replace(/\{[\s\S]*\}/g, '')
    .replace(/request id:[^,)）]*/gi, '')
    .replace(/\s+/g, ' ')
    .replace(/[（(]\s*[)）]/g, '')
    .trim()
  return first || 'AI 生成失败，请稍后重试。'
}

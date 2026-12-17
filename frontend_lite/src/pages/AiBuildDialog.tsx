import { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Modal } from '../components/Modal'
import { Seg } from '../components/Seg'
import { BasicFilterForm } from '../components/BasicFilterForm'
import { saveStrategyCode } from '../lib/strategySave'
import {
  loadDefaultBasicFilter,
  type DefaultStrategyBasicFilter,
} from '../lib/basicFilterDefaults'
import { api, ApiError, type AiBuildResult } from '../lib/api'
import {
  AI_BACKENDS,
  isPristineTemplate,
  LITE_BACKENDS,
  templateFor,
  type AiBackend,
  type LiteBackend,
} from '../lib/strategyTemplates'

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
  /** 传入 = 以这份代码起步 (AI 继续优化已有策略): 直开第 2 步, 不做全量生成 */
  initialCode,
  /** 从「新建策略」打开: 与 frontend_v2 一样给两个页签 (AI 生成 / 自己写) */
  newMode = false,
  /** 传了 = 弹窗里可以直接保存 (不用先去编辑器再点保存) */
  onSaved,
  onAccept,
  onClose,
}: {
  /** 生成时带上的 ID，后端会用它覆写代码 META 里的 id */
  strategyId: string
  defaultName: string
  defaultDescription: string
  initialCode?: string
  newMode?: boolean
  onSaved?: (id: string) => void
  onAccept: (code: string, meta: { name?: string; description?: string }) => void
  onClose: () => void
}) {
  // 有现有代码 → 从「继续优化」开始 (第 2 步); 全新生成仍走第 1 步
  const [step, setStep] = useState<1 | 2>(initialCode ? 2 : 1)
  // 两个页签只在「新建策略」时出现 (优化已有策略时没有"自己写"这回事)
  const showTabs = newMode && !initialCode
  const [tab, setTab] = useState<'ai' | 'custom'>('ai')
  // 「自己写」页签: 从后端骨架起步, 保证起点就能通过校验
  const [customBackend, setCustomBackend] = useState<LiteBackend>('polars_expr')
  // 基础参数: 生成时随请求带给后端 (写进 META.basic_filter); 默认取设置页的值
  const [bf, setBf] = useState<DefaultStrategyBasicFilter>(() => loadDefaultBasicFilter())
  const [bfOpen, setBfOpen] = useState(false)
  const [customCode, setCustomCode] = useState(() => templateFor('polars_expr'))
  const [backend, setBackend] = useState<AiBackend>('auto_qmt')
  // 做多/做空: 直接进生成提示词 (完整版同样有此选项)
  const [direction, setDirection] = useState<'long' | 'short'>('long')
  const [name, setName] = useState(defaultName)
  const [description, setDescription] = useState(defaultDescription)
  const [rules, setRules] = useState('')
  const [code, setCode] = useState(initialCode ?? '')
  const [instruction, setInstruction] = useState('')
  const [loading, setLoading] = useState(false)
  const [rounds, setRounds] = useState(0)
  // 实跑冒烟结果：hits = 最近交易日按这套规则筛出的票数
  const [smoke, setSmoke] = useState<{ ok?: boolean; hits?: number; as_of?: string } | null>(null)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const [decomposing, setDecomposing] = useState(false)
  const [repairing, setRepairing] = useState(false)
  // 生成前的需求拆解结果 (入场/离场信号、矛盾点、可编辑的新提示词)
  const [plan, setPlan] = useState<{
    key: string
    entrySignals: string[]
    exitSignals: string[]
    conflicts: string[]
    refinedPrompt: string
  } | null>(null)
  const decomposeKey = useMemo(() => JSON.stringify({
    name: name.trim(), description: description.trim(), direction, backend, rules: rules.trim(), bf,
  }), [name, description, direction, backend, rules, bf])
  // 表单改动后旧拆解立即失效, 必须重新拆解
  const activePlan = plan && plan.key === decomposeKey ? plan : null
  const codeBox = useRef<HTMLPreElement>(null)
  // 生成请求与保存必须用同一个 ID: 新建走 ai_<timestamp36>, 与 frontend_v2
  // resolveStrategyId / slugId 同口径; 修改已有代码时沿用原 ID。
  const genIdRef = useRef(strategyId)
  const slugId = (prefix: 'ai' | 'custom') => `${prefix}_${Date.now().toString(36)}`
  const resolveStrategyId = (target: 'ai' | 'custom') => {
    if (initialCode && strategyId) return strategyId
    if (strategyId && strategyId.startsWith(`${target}_`)) return strategyId
    return slugId(target)
  }

  useEffect(() => {
    if (!showTabs || tab !== 'custom') return
    setCustomCode((prev) => (isPristineTemplate(prev) ? templateFor(customBackend, bf) : prev))
  }, [bf, customBackend, tab, showTabs])

  const aiQ = useQuery({ queryKey: ['aiStatus'], queryFn: api.strategyAiStatus, staleTime: 60_000 })
  const aiConfigured = aiQ.data?.configured ?? false

  // 流式输出时把预览钉在底部，否则用户只看到开头几行不动
  useEffect(() => {
    const el = codeBox.current
    if (el) el.scrollTop = el.scrollHeight
  }, [code])

  // 生成前置: 拆解用户目标 → 入场/离场信号 + 矛盾点 + 确认用提示词
  const decompose = async () => {
    if (!aiConfigured) {
      setError('未配置 AI。请先到设置填写接口地址与模型。')
      return
    }
    setDecomposing(true)
    setError('')
    try {
      const res = await api.strategyAiDecompose({
        name: name.trim() || 'AI 策略',
        description: description.trim(),
        direction,
        execution_backend: backend,
        rules: rules.trim(),
        basic_filter: bf,
      })
      setPlan({
        key: decomposeKey,
        entrySignals: res.entry_signals ?? [],
        exitSignals: res.exit_signals ?? [],
        conflicts: res.conflicts ?? [],
        refinedPrompt: res.refined_prompt ?? '',
      })
    } catch (e) {
      setError(aiErrorText(e))
    } finally {
      setDecomposing(false)
    }
  }

  // 修复拆解结果的矛盾点，后端修复后重新检测并返回最新 conflicts
  const repair = async () => {
    if (!activePlan || repairing) return
    if (!aiConfigured) {
      setError('未配置 AI。请先到设置填写接口地址与模型。')
      return
    }
    setRepairing(true)
    setError('')
    try {
      const res = await api.strategyAiRepair({
        name: name.trim() || 'AI 策略',
        description: description.trim(),
        direction,
        execution_backend: backend,
        rules: rules.trim(),
        basic_filter: bf,
        entry_signals: activePlan.entrySignals,
        exit_signals: activePlan.exitSignals,
        refined_prompt: activePlan.refinedPrompt,
        conflicts: activePlan.conflicts,
      })
      setPlan({
        key: decomposeKey,
        entrySignals: res.entry_signals ?? [],
        exitSignals: res.exit_signals ?? [],
        conflicts: res.conflicts ?? [],
        refinedPrompt: res.refined_prompt ?? activePlan.refinedPrompt,
      })
    } catch (e) {
      setError(aiErrorText(e))
    } finally {
      setRepairing(false)
    }
  }

  const run = async (step: 1 | 2, refinedPrompt = '') => {
    setLoading(true)
    setError('')
    if (step === 1) {
      setCode('')
      setRounds(0)
      setSmoke(null)
    }
    try {
      let result: AiBuildResult | null = null
      let sid = genIdRef.current
      if (step === 1) {
        const id = resolveStrategyId('ai')
        genIdRef.current = id
        sid = id
      } else if (!sid) {
        sid = resolveStrategyId('ai')
        genIdRef.current = sid
      }
      const stream =
        step === 1
          ? api.strategyBuildStream(1, {
              name: name.trim(),
              description: description.trim(),
              direction,
              execution_backend: backend,
              rules: rules.trim(),
              refined_prompt: refinedPrompt,
              strategy_id: sid,
              basic_filter: bf,
            })
          : api.strategyBuildStream(2, {
              current_code: code,
              instruction: instruction.trim(),
              strategy_id: sid,
              execution_backend: backend,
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
        if (result.code) setCode(result.code)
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

  /** 直接保存策略, 成功就交给调用方 (工作台会切到刚存的这条) */
  const saveNow = async () => {
    if (!onSaved) return
    const isAi = !(showTabs && tab === 'custom')
    const body = isAi ? code : customCode
    if (!body.trim()) return
    const nm = name.trim() || '未命名策略'
    const id = isAi ? (genIdRef.current || resolveStrategyId('ai')) : resolveStrategyId('custom')
    setSaving(true)
    setError('')
    try {
      const savedId = await saveStrategyCode({
        code: body,
        strategyId: id,
        name: nm,
        description: description.trim(),
        targetSource: isAi ? 'ai' : 'custom',
        mode: 'create',
      })
      onSaved(savedId)
      onClose()
    } catch (e) {
      // 发布前要过实跑冒烟; 没过就留在这里改, 别把弹窗关掉让人以为存上了
      setError(e instanceof ApiError ? e.message : '保存失败')
    } finally {
      setSaving(false)
    }
  }

  const accept = () => {
    if (showTabs && tab === 'custom') {
      onAccept(customCode, {})
      onClose()
      return
    }
    onAccept(code, { name: name.trim(), description: description.trim() })
    onClose()
  }

  const canGenerate =
    !loading &&
    aiConfigured &&
    (step === 2 ? Boolean(instruction.trim()) : Boolean(name.trim() && rules.trim()))

  return (
    <Modal
      title={
        showTabs && tab === 'custom'
          ? '新建策略 · 自己写'
          : step === 1
            ? 'AI 生成策略 · 第 1 步 / 2'
            : 'AI 生成策略 · 第 2 步 / 2'
      }
      onClose={onClose}
      width={820}
      busy={loading}
      // 第 2 步代码区自己滚；第 1 步是表单，内容超高时交给 modal-body 整体滚，
      // 否则 flex 会把 label 压没（窄视口下标签先消失、只剩输入框）。
      fixedBody={step === 2}
      footer={
        <>
          {step === 2 && (
            <button className="btn" disabled={loading || saving} onClick={() => setStep(1)}>
              上一步
            </button>
          )}
          <div className="spacer" />
          <button className="btn" disabled={loading || saving} onClick={onClose}>
            取消
          </button>
          {showTabs && tab === 'custom' ? (
            <>
              {/* 有 onSaved = 弹窗里直接落盘; 「使用此代码」退成次要动作, 去编辑器改 */}
              {onSaved && (
                <button
                  className="btn primary"
                  disabled={!customCode.trim() || saving}
                  onClick={saveNow}
                >
                  {saving ? '保存中…' : '保存策略'}
                </button>
              )}
              <button
                className={'btn' + (onSaved ? '' : ' primary')}
                disabled={!customCode.trim() || saving}
                onClick={accept}
              >
                使用此代码
              </button>
            </>
          ) : step === 1 ? (
            <button
              className="btn primary"
              disabled={
                loading || decomposing || repairing || saving || !aiConfigured ||
                (activePlan ? !activePlan.refinedPrompt.trim() : !canGenerate)
              }
              onClick={() => {
                if (activePlan) void run(1, activePlan.refinedPrompt)
                else void decompose()
              }}
            >
              {decomposing ? '拆解中…' : loading ? '生成中…' : activePlan ? '确认并生成' : '拆解需求'}
            </button>
          ) : (
            <>
              {onSaved && (
                <button
                  className="btn primary"
                  // 实跑没过就不让保存: 3 轮回炉后仍跑不通, 只能继续用 AI 改或手动修
                  disabled={loading || !code.trim() || smoke?.ok === false || saving}
                  title={smoke?.ok === false ? '实跑未通过，请继续用 AI 修改' : undefined}
                  onClick={saveNow}
                >
                  {saving ? '保存中…' : '保存策略'}
                </button>
              )}
              <button
                className={'btn' + (onSaved ? '' : ' primary')}
                disabled={loading || !code.trim() || smoke?.ok === false || saving}
                title={smoke?.ok === false ? '实跑未通过，请继续用 AI 修改' : undefined}
                onClick={accept}
              >
                使用此代码
              </button>
            </>
          )}
        </>
      }
    >
      <div className={"ai-dlg" + (step === 1 || (showTabs && tab === 'custom') ? " form" : "")}>
        {showTabs && (
          <div className="ai-tabs">
            <Seg
              value={tab}
              size="sm"
              options={[
                { value: 'ai', label: 'AI 生成' },
                { value: 'custom', label: '自己写' },
              ]}
              onChange={setTab}
            />
          </div>
        )}
        {showTabs && (
          <div className="ai-bf">
            <button
              type="button"
              className="link-btn"
              aria-expanded={bfOpen}
              onClick={() => setBfOpen((v) => !v)}
            >
              基础参数 {bfOpen ? '▴' : '▾'}
            </button>
            <span className="dim">
              选股前的硬过滤（不满足的票直接不进入策略），默认取设置页的值
            </span>
            {bfOpen && <BasicFilterForm value={bf} onChange={setBf} />}
          </div>
        )}
        {showTabs && tab === 'custom' ? (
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
              <label>执行后端</label>
              <div className="ai-backends">
                {LITE_BACKENDS.map((b) => (
                  <button
                    key={b.value}
                    type="button"
                    aria-pressed={customBackend === b.value}
                    className={'ai-backend' + (customBackend === b.value ? ' on' : '')}
                    onClick={() => {
                      setCustomBackend(b.value)
                      // 还是原样骨架 (没动过) 才整份换, 否则不覆盖用户已写的代码
                      setCustomCode((prev) =>
                        !prev.trim() || isPristineTemplate(prev) ? templateFor(b.value) : prev,
                      )
                    }}
                  >
                    <b>{b.label}</b>
                    <span>{b.hint}</span>
                  </button>
                ))}
              </div>
            </div>
            <div className="fld col">
              <label>策略代码</label>
              <textarea
                className="input area code"
                rows={16}
                spellCheck={false}
                value={customCode}
                onChange={(e) => setCustomCode(e.target.value)}
              />
            </div>
            <div className="hint">
              从骨架改起：ID 在保存时生成；保存前会走同一条校验链。
            </div>
          </>
        ) : step === 1 ? (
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
              <label>方向</label>
              <div className="ai-direction" role="group" aria-label="策略方向">
                {([
                  { value: 'long', label: '做多' },
                  { value: 'short', label: '做空' },
                ] as const).map((d) => (
                  <button
                    key={d.value}
                    type="button"
                    aria-pressed={direction === d.value}
                    className={'btn' + (direction === d.value ? ' primary' : '')}
                    onClick={() => setDirection(d.value)}
                  >
                    {d.label}
                  </button>
                ))}
              </div>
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
                  backend === 'minute_filter'
                    ? '例：分时均价上穿现价且 1 分钟放量比大于 2（盘中信号触发，先在设置页创建盘中信号）'
                    : backend === 'matrix_native'
                      ? '例：收盘价站上 20 日均线，且连续 3 日成交额放大（需要跨日状态时用矩阵后端）'
                      : backend === 'polars_expr'
                        ? '例：收盘价站上 20 日均线，且当日成交额大于 2 亿（只写当日条件）'
                        : '例：20 日均线上穿 60 日均线，且当日成交额大于 2 亿'
                }
              />
            </div>

            {activePlan && (
              <div className="ai-plan">
                <div className="ai-plan-grid">
                  <div>
                    <div className="ai-plan-sect entry">入场信号</div>
                    {activePlan.entrySignals.length > 0 ? (
                      <ul className="ai-plan-list">
                        {activePlan.entrySignals.map((s, i) => <li key={i}>{s}</li>)}
                      </ul>
                    ) : <div className="dim">—</div>}
                  </div>
                  <div>
                    <div className="ai-plan-sect exit">离场信号</div>
                    {activePlan.exitSignals.length > 0 ? (
                      <ul className="ai-plan-list">
                        {activePlan.exitSignals.map((s, i) => <li key={i}>{s}</li>)}
                      </ul>
                    ) : <div className="dim">—</div>}
                  </div>
                </div>
                {activePlan.conflicts.length > 0 ? (
                  <div className="ai-plan-conflicts">
                    <div className="ai-plan-conflicts-head">
                      <span className="ai-plan-sect">矛盾点</span>
                      <button
                        type="button"
                        className="btn sm"
                        onClick={() => { void repair() }}
                        disabled={repairing || decomposing || loading}
                      >
                        {repairing ? '修复中…' : '修复矛盾点'}
                      </button>
                    </div>
                    <ul className="ai-plan-list">
                      {activePlan.conflicts.map((c, i) => <li key={i}>{c}</li>)}
                    </ul>
                  </div>
                ) : (
                  <div className="ai-plan-conflicts ok">未发现矛盾点</div>
                )}
                <div className="fld col">
                  <label>确认提示词</label>
                  <textarea
                    className="input area"
                    rows={5}
                    value={activePlan.refinedPrompt}
                    onChange={(e) => setPlan((p) => p ? { ...p, refinedPrompt: e.target.value } : p)}
                  />
                </div>
              </div>
            )}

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
                {code.split('\n').length} 行 · 校验通过{rounds ? ` · 回炉 ${rounds} 次` : ''}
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

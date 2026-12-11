import { useEffect, useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { TopBar } from '../components/TopBar'
import { Loading } from '../components/Loading'
import { api, ApiError } from '../lib/api'
import { highlightPython, type Token } from '../lib/pyHighlight'
import { LITE_BACKENDS, templateFor, withMeta, type LiteBackend } from '../lib/strategyTemplates'
import type { TerminalTabKey } from '../lib/terminalTabs'
import { humanizePyError } from '../lib/pyError'
import { replaceMetaString } from '../lib/metaPatch'
import { QMT_BACKENDS } from '../lib/qmt'
import { BasicFilterForm } from '../components/BasicFilterForm'
import {
  loadDefaultBasicFilter,
  type DefaultStrategyBasicFilter,
} from '../lib/basicFilterDefaults'
import { patchBasicFilter, readBasicFilter } from '../lib/basicFilterPatch'
import { deriveStrategyId } from '../lib/strategySave'
import { AiBuildDialog } from './AiBuildDialog'

/**
 * 策略编辑器 —— 版式按「编译器」做，不按「表单」做：
 *
 *   代码是唯一可编辑的东西，左栏是它的读数（解析出的 ID / 后端 / 参数 / 风控），
 *   而不是另一堆要填的输入框。这样两栏不会互相重复，也不会出现「左边填了但
 *   右边代码里没有」的第二种真相。
 *
 * 三条进入路径：
 *   /editor           新建（AI 生成 或 直接写代码）
 *   /editor?id=xxx    编辑现有策略
 *
 * 读数来自后端真实的 META 解析（防抖调 /code/validate），不是前端正则猜的。
 * 只有 EXECUTION_BACKEND / 风控常量在 META 之外，才用单行正则补。
 */
export function EditorPage({ embedded = false, onSwitch, onSaved, seed }: {
  embedded?: boolean
  onSwitch?: (tab: TerminalTabKey, extra?: Record<string, string>) => void
  /** 传了 = 保存后留在本页 (策略工作台): 把保存后的 id 交回给外层切换选中项 */
  onSaved?: (id: string) => void
  /** 新建弹窗确定的初稿: 编辑器以它起步 (只用于新建, 编辑已有策略时不传) */
  seed?: { code: string; name: string; description: string }
} = {}) {
  const [params] = useSearchParams()
  const editId = params.get('id')
  const nav = useNavigate()
  const qc = useQueryClient()

  // 未保存改动不拦路，改存本地草稿：useBlocker 要求 data router（本项目是
  // BrowserRouter，挂上就整页崩），而且拦路对「误点顶栏」只是多一次点击。
  // 落草稿后关闭/刷新/换页都能回来，比拦截更宽。
  const draftKey = `lite-editor:${editId ?? 'new'}`
  // 弹窗带来的初稿 (seed) 是尚未保存的代码, 直接算「未保存」
  const seeded = Boolean(seed)
  const [dirty, setDirty] = useState(seeded)
  const [restoredDraft, setRestoredDraft] = useState(false)
  const restoredRef = useRef(false)

  const [name, setName] = useState(seed?.name ?? '')
  const [description, setDescription] = useState(seed?.description ?? '')
  const [code, setCode] = useState(seed?.code ?? '')
  const [msg, setMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null)
  // 生成轮数由弹窗自己显示；编辑器这边只记一个总数给顶栏
  const [buildRounds] = useState(0)

  // 中文名派生不出 ASCII slug，兜底后缀必须只取一次，否则每次 render 都变
  const fallbackSuffix = useRef(`s${Date.now().toString(36).slice(-5)}`)
  const [sidTouched, setSidTouched] = useState(false)
  const [sid, setSid] = useState('')

  // 策略库的「AI 优化」带 ?ai=1 进来: 源码载入后自动打开 AI 优化弹窗
  const wantAi = params.get('ai') === '1'

  const sourceQ = useQuery({
    queryKey: ['strategySource', editId],
    queryFn: () => api.strategySource(editId as string),
    enabled: Boolean(editId),
    staleTime: 0,
  })
  const autoAiRef = useRef(false)
  useEffect(() => {
    if (!sourceQ.data || restoredRef.current) return
    restoredRef.current = true
    const d = loadDraft(draftKey)
    setCode(d ?? sourceQ.data.code)
    if (d) {
      setDirty(true)
      setRestoredDraft(true)
    }
    // ?ai=1: 源码到了再开弹窗 —— 先开的话 AiBuildDialog 拿不到 initialCode
    if (wantAi && !autoAiRef.current) {
      autoAiRef.current = true
      setAiSid(editId ?? '')
      setAiOpen(true)
    }
  }, [sourceQ.data, draftKey, wantAi, editId])

  // 编辑模式要名字描述：详情接口没有 source 字段，从列表里取
  const listQ = useQuery({
    queryKey: ['strategies'],
    queryFn: () => api.strategies('stock', '1d'),
    staleTime: 30_000,
    enabled: Boolean(editId),
  })
  useEffect(() => {
    if (!editId || !listQ.data) return
    const s = listQ.data.strategies.find((x) => x.id === editId)
    if (s) {
      setName(s.name)
      setDescription(s.description)
    }
  }, [editId, listQ.data])

  // 新建策略的 ID 前缀：用过 AI 生成的进 ai_，纯手写的进 custom_。
  // 之后用户手动改过 ID 就完全听用户的。
  const [aiOrigin, setAiOrigin] = useState(false)
  const derived =
    editId ?? (sidTouched ? sid : deriveStrategyId(name, aiOrigin, fallbackSuffix.current))

  // AI 弹窗里的策略 ID 必须与「点开弹窗那一刻」的 derived 一致：生成中用户
  // 改了左栏名称，derived 会变，但后端已按旧 ID 覆写过 META.id，两边会分叉。
  const [aiSid, setAiSid] = useState('')

  // AI 生成走弹窗：编辑器左栏只放元信息与体检，不再内嵌第二个表单。
  const [aiOpen, setAiOpen] = useState(false)

  /**
   * 名称/说明在左栏改，就必须同步进代码的 META —— 保存时后端会用这两项
   * 覆写文件里的值，代码区如果还显示旧名，用户会以为改失败了。
   * 骨架阶段整份重建（由下面的 effect 负责），所以这里只管用户已动过代码的情况。
   */
  const setMetaField = (key: 'name' | 'description', v: string) => {
    if (key === 'name') setName(v)
    else setDescription(v)
    // 新建态还没动过骨架时，代码由下面的 effect 整份重建，这里不手工改；
    // 但「改过名」本身就已经是未保存的改动，标记不能漏。
    if (pristine.current && !editId) {
      setDirty(true)
      setRestoredDraft(false)
      return
    }
    const next = replaceMetaString(code, key, v)
    if (next === code) return
    setRestoredDraft(false)
    setDirty(true)
    saveDraft(draftKey, next)
    setCode(next)
  }

  // 新建时预先放一份能通过校验的骨架：空白代码区既没信息也没着手点。
  // pristine 为真表示用户还没动过它，此时 ID/名称跟着左栏走，不出现两份真相。
  // 弹窗带来的初稿不参与骨架重建 (它不是骨架, 是用户确定的代码)。
  const pristine = useRef(!seeded)
  // 执行后端：换后端时整份换骨架，但只在用户没动过代码时敢换
  const [templateBackend, setTemplateBackend] = useState<LiteBackend>('polars_expr')
  useEffect(() => {
    if (editId || seeded || !pristine.current) return
    setCode(withMeta(templateFor(templateBackend), derived, name))
  }, [editId, seeded, derived, name, templateBackend])

  const switchBackend = (b: LiteBackend) => setTemplateBackend(b)

  // 新建页的草稿要在骨架之后落回：上面那个 effect 每次改名都会重设代码。
  useEffect(() => {
    // 弹窗刚给了初稿: 旧草稿不能盖掉它
    if (editId || seeded) return
    const d = loadDraft(draftKey)
    if (!d) return
    pristine.current = false
    setCode(d)
    setDirty(true)
    setRestoredDraft(true)
  }, [editId, seeded, draftKey])

  // ── 实时体检：防抖调后端权威解析 ──
  const [probe, setProbe] = useState<Probe | null>(null)
  const seq = useRef(0)
  useEffect(() => {
    if (!code.trim()) {
      setProbe(null)
      return
    }
    const my = ++seq.current
    const t = window.setTimeout(async () => {
      try {
        const r = await api.strategyValidateCode({ code })
        if (my !== seq.current) return // 已被更新的编辑覆盖
        setProbe({ ok: r.valid, error: r.error, meta: r.meta as Probe['meta'] })
      } catch {
        if (my === seq.current) setProbe({ ok: false, error: '解析服务不可用', meta: null })
      }
    }, 700)
    return () => window.clearTimeout(t)
  }, [code])

  // 这条策略自己的基础参数: 从后端解析出的 META 回填, 改动直接写回代码
  const [bfDraft, setBfDraft] = useState<DefaultStrategyBasicFilter>(() => loadDefaultBasicFilter())
  const [bfOpen, setBfOpen] = useState(false)
  useEffect(() => {
    const m = readBasicFilter(probe?.meta)
    if (m) setBfDraft({ ...loadDefaultBasicFilter(), ...m })
  }, [probe])
  const hasBasicFilter = code.includes('"basic_filter"')
  const applyBasicFilter = (next: DefaultStrategyBasicFilter) => {
    setBfDraft(next)
    const patched = patchBasicFilter(code, next)
    if (patched === code) return
    setRestoredDraft(false)
    setDirty(true)
    pristine.current = false
    saveDraft(draftKey, patched)
    setCode(patched)
  }

  const validate = useMutation({
    mutationFn: () => api.strategyValidateCode({ code, name, description }),
    onMutate: () => setMsg(null),
    onSuccess: (r) =>
      setMsg(
        r.valid
          ? { kind: 'ok', text: '语法与 META 校验通过' }
          : { kind: 'err', text: humanizePyError(r.error ?? '校验未通过') },
      ),
    onError: (e) => setMsg({ kind: 'err', text: e instanceof ApiError ? e.message : '校验失败' }),
  })

  const save = useMutation({
    mutationFn: () => {
      // 来源由 ID 前缀决定：用户可能把 AI 自动生成的 ID 改成 custom_xxx
      const src: 'ai' | 'custom' = editId
        ? sourceQ.data?.source === 'ai'
          ? 'ai'
          : 'custom'
        : derived.startsWith('ai_')
          ? 'ai'
          : 'custom'
      return api.strategySaveCode({
        code,
        strategy_id: derived,
        target_source: src,
        mode: editId ? 'update' : 'create',
        name: name.trim(),
        description: description.trim(),
      })
    },
    onMutate: () => setMsg(null),
    onSuccess: async (r) => {
      // 草稿只在「没保存」时才有意义，存成功必须清掉，否则下次打开会拿旧代码盖住新文件。
      dropDraft(draftKey)
      setDirty(false)
      setRestoredDraft(false)
      // 后端把 AI 新建的策略强制存成 research_only 草稿：不进列表、不可回测、
      // 连删除都被 403 拦。lite 没有草稿这道工序，保存即上线。
      if (r.research_only) {
        try {
          await api.strategyPublish(derived)
        } catch (e) {
          // 发布前要过实跑冒烟，没过就说明策略本身跑不起来，得留在本页让人改
          setMsg({ kind: 'err', text: '已保存但未能上线：' + errText(e) })
          void qc.invalidateQueries({ queryKey: ['strategies'] })
          return
        }
      }
      void qc.invalidateQueries({ queryKey: ['strategies'] })
      void qc.invalidateQueries({ queryKey: ['strategySource'] })
      // 策略工作台里: 留在本页, 只是把选中的 id 切成刚存的这条 (新建 → 转为编辑)
      if (onSaved) {
        setMsg({ kind: 'ok', text: '已保存' })
        onSaved(derived)
        return
      }
      // saved=1 让工作台弹一次「已保存」：回到列表后没有任何反馈，用户会怀疑没存上
      // 统一工作台: 回到回测面板并选中新策略 (嵌入态直接换 tab, 不整页跳转)
      onSwitch?.('backtest', { select: derived, saved: '1' })
      nav('/?tab=backtest&select=' + encodeURIComponent(derived) + '&saved=1', { replace: true })
    },
    onError: (e) => setMsg({ kind: 'err', text: errText(e) }),
  })

  // 后端只在登录后可见；导出能力只看这一处，和工作台同一份判断
  const backend = readBackend(code) ?? (probe?.meta?.execution_backend as string | undefined)
  // 判定只来自 lib/qmt.ts —— 工作台/优化/前推/选股都吃同一份支持面
  const exportable = !backend || QMT_BACKENDS.has(backend)
  const lineCount = code ? code.split('\n').length : 0

  // 报错只写「第 42 行」不够 —— 用户还得自己数。把行号落到代码区上。
  const errLine = useMemo(() => {
    if (probe?.ok !== false || !probe.error) return null
    const n = Number(/line (\d+)/.exec(probe.error)?.[1])
    return Number.isFinite(n) && n > 0 ? n : null
  }, [probe])

  return (
    <div className="terminal">
      {embedded ? null : <TopBar />}
      <main className="editor">
        {/* ── 顶部动作条：主动作在这里，不在屏底 ── */}
        <header className="editor-bar">
          <div className="editor-title">
            <b>{editId ? '编辑策略' : '新建策略'}</b>
            <span className="num dim">{derived}</span>
          </div>

          <div className="spacer" />

          <span className="num dim editor-count">
            {lineCount ? `${lineCount} 行` : '—'}
            {buildRounds ? ` · 回炉 ${buildRounds} 次` : ''}
          </span>
          {/* 顶栏导航与编辑器同屏，用户要能看出「现在离开会留下一份草稿」 */}
          {restoredDraft ? (
            <span className="dirty-mark" title="已从上次未保存的内容恢复">
              已恢复草稿
            </span>
          ) : dirty ? (
            <span className="dirty-mark">未保存</span>
          ) : null}
          <button
            className="btn"
            onClick={() => {
              setAiSid(derived)
              setAiOpen(true)
            }}
          >
            {/* 有代码 = 让 AI 在现有代码上继续改 (step2); 没代码 = 全新生成 */}
            {code ? 'AI 优化' : 'AI 生成'}
          </button>
          <button
            className="btn"
            disabled={validate.isPending || !code}
            onClick={() => validate.mutate()}
          >
            {validate.isPending ? '校验中…' : '校验'}
          </button>
          <button
            className="btn primary"
            disabled={save.isPending || !code || !derived || !exportable}
            onClick={() => save.mutate()}
          >
            {save.isPending ? '保存中…' : editId ? '保存修改' : '保存策略'}
          </button>
        </header>

        <div className="editor-body">
          {/* ── 左：元信息（输入）+ 代码体检（读数） ──
              两段分开是结构性的：输入段按内容收口，诊断段吃掉剩余高度。
              否则所有块顶对齐后，栏底会空出三分之一，看起来像没加载完。 */}
          <aside className="editor-side scroll-col">
            <div className="params">
              <div className="sect">元信息</div>
              <div className="fld col">
                <label>名称</label>
                <input
                  className="input"
                  value={name}
                  onChange={(e) => setMetaField('name', e.target.value)}
                  placeholder="例如：均线回踩反弹"
                />
              </div>
              <div className="fld col">
                <label>说明</label>
                {/* 说明是一整句话，单行输入框在窄栏里必然截断 —— 用可换行的文本框 */}
                <textarea
                  className="input desc"
                  rows={2}
                  value={description}
                  onChange={(e) => setMetaField('description', e.target.value)}
                  placeholder="一句话描述选股逻辑"
                />
              </div>
              <div className="fld col">
                <label>策略 ID</label>
                {/* 同一个字段只有一种形态：始终是输入框。编辑态禁用 ——
                    ID 是文件名，改了等于另存，不是「编辑」这个动作该干的事。 */}
                <input
                  className="input num"
                  value={derived}
                  readOnly={Boolean(editId)}
                  onChange={(e) => {
                    setSidTouched(true)
                    setSid(e.target.value.trim())
                  }}
                  placeholder="字母、数字、下划线"
                />
              </div>

              {!editId && (
                <>
                  <div className="divider" />
                  <div className="sect">执行后端</div>
                  <div className="fld col">
                    <div className="ai-backends">
                      {LITE_BACKENDS.map((b) => (
                        <button
                          key={b.value}
                          type="button"
                          aria-pressed={templateBackend === b.value}
                          className={'ai-backend' + (templateBackend === b.value ? ' on' : '')}
                          onClick={() => switchBackend(b.value)}
                        >
                          <b>{b.label}</b>
                          <span>{b.hint}</span>
                        </button>
                      ))}
                    </div>
                  </div>
                </>
              )}
            </div>

            {/* 诊断段：内容贴顶，剩余高度成为这一段的留白，而不是整栏的空白。
                底部状态条与顶栏徽标同源，改完代码不用抬头也知道存没存。 */}
            <div className="side-diag">
              <div className="side-diag-head">
                <span className="sect">代码体检</span>
                <span
                  className={
                    'side-state' + (restoredDraft ? ' restored' : dirty ? ' dirty' : '')
                  }
                >
                  {restoredDraft ? '已恢复草稿' : dirty ? '未保存' : '已同步'}
                </span>
              </div>
              <ProbeBlock probe={probe} code={code} backend={backend} exportable={exportable} />
              {hasBasicFilter && (
                <div className="probe-bf">
                  <button
                    className="probe-sub probe-bf-head"
                    aria-expanded={bfOpen}
                    onClick={() => setBfOpen((v) => !v)}
                  >
                    基础参数 {bfOpen ? '▴' : '▾'}
                  </button>
                  {bfOpen && <BasicFilterForm value={bfDraft} onChange={applyBasicFilter} />}
                </div>
              )}
            </div>
          </aside>

          {/* ── 右：代码 ── */}
          <section className="editor-main">
            {msg && (
              <div className={'banner ' + msg.kind}>
                <span>{msg.text}</span>
                <button className="link-btn" onClick={() => setMsg(null)}>
                  关闭
                </button>
              </div>
            )}
            {sourceQ.isPending && editId ? (
              <Loading text="读取源码…" />
            ) : sourceQ.isError ? (
              // 直接打开一个不存在的 ?id= 时，不能落回空白编辑器让人在里面改并保存
              <div className="pane-empty">
                <p>
                  找不到策略 <b className="num">{editId}</b>，它可能已被删除。
                  <Link className="link-btn" to="/editor">
                    新建策略
                  </Link>
                </p>
              </div>
            ) : (
              <CodeEditor
                value={code}
                errLine={errLine}
                onChange={(v) => {
                  pristine.current = false
                  setDirty(true)
                  setRestoredDraft(false)
                  saveDraft(draftKey, v)
                  setCode(v)
                }}
              />
            )}
          </section>
        </div>
      </main>

      {aiOpen && (
        <AiBuildDialog
          strategyId={aiSid || derived}
          defaultName={name}
          defaultDescription={description}
          initialCode={code || undefined}
          onClose={() => setAiOpen(false)}
          onAccept={(next, meta) => {
            // 名称/说明只更新左栏状态：后端生成时已把这两项写进返回代码的 META，
            // 再拿旧代码 patch 一遍会覆盖掉刚生成的版本。
            if (meta.name) setName(meta.name)
            if (meta.description) setDescription(meta.description)
            setAiOrigin(true)
            pristine.current = false
            setDirty(true)
            setRestoredDraft(false)
            saveDraft(draftKey, next)
            setCode(next)
            setMsg({ kind: 'ok', text: '已生成并通过实跑校验' })
          }}
        />
      )}
    </div>
  )
}

// ── 代码区 ──────────────────────────────────────────────

/**
 * 高亮靠「透明 textarea 叠在彩色 pre 上」实现：textarea 负责输入/选择/光标，
 * pre 负责着色。两者字体度量必须完全一致，否则光标会和字符错位。
 * 不引 CodeMirror —— 这一页只需要着色和行号，不需要补全或折叠。
 */
function CodeEditor({
  value,
  errLine,
  onChange,
}: {
  value: string
  errLine: number | null
  onChange: (v: string) => void
}) {
  const ta = useRef<HTMLTextAreaElement>(null)
  const pre = useRef<HTMLPreElement>(null)
  const gutter = useRef<HTMLDivElement>(null)
  const [caretLine, setCaretLine] = useState(0)

  const tokens = useMemo(() => highlightPython(value), [value])
  const lineCount = useMemo(() => value.split('\n').length, [value])

  const syncScroll = () => {
    const el = ta.current
    if (!el) return
    if (pre.current) {
      pre.current.scrollTop = el.scrollTop
      pre.current.scrollLeft = el.scrollLeft
    }
    if (gutter.current) gutter.current.scrollTop = el.scrollTop
  }

  const updateCaret = () => {
    const el = ta.current
    if (!el) return
    setCaretLine(value.slice(0, el.selectionStart).split('\n').length - 1)
  }

  // 出错行落在视野外时，光给个「第 42 行」用户还是得自己滚。
  // 三层（gutter / pre / textarea）共用同一滚动位置，必须一起滚，否则错位。
  useEffect(() => {
    const el = ta.current
    if (!errLine || !el) return
    const lineH = 21
    const want = (errLine - 1) * lineH - el.clientHeight / 2 + lineH / 2
    el.scrollTop = Math.max(0, want)
    syncScroll()
  }, [errLine])

  return (
    <div className="code-stage">
      <div className="code-gutter num" ref={gutter} aria-hidden>
        {Array.from({ length: lineCount }, (_, i) => {
          // 出错行优先于光标行：光标只是位置，错误是必须处理的东西
          const cls = i + 1 === errLine ? 'err' : i === caretLine ? 'on' : undefined
          return (
            <span key={i} className={cls}>
              {i + 1}
            </span>
          )
        })}
      </div>

      <div className="code-view">
        <pre className="code-pre num" ref={pre} aria-hidden>
          {renderLines(tokens, errLine)}
          {/* 末尾补一个换行，否则最后一行贴底时 pre 少一行高度，光标会滚不到 */}
          {'\n'}
        </pre>

        <textarea
          ref={ta}
          className="code-input num"
          value={value}
          spellCheck={false}
          autoCapitalize="off"
          autoCorrect="off"
          placeholder="策略代码。META 块必须包含 id / name / execution_backend。"
          onChange={(e) => onChange(e.target.value)}
          onScroll={syncScroll}
          onSelect={updateCaret}
          onKeyUp={updateCaret}
          onClick={updateCaret}
          onKeyDown={(e) => {
            // Tab 插入 4 空格，不跳焦点 —— 编辑器里 Tab 跳走是纯打断
            if (e.key !== 'Tab') return
            e.preventDefault()
            const el = e.currentTarget
            const { selectionStart: s, selectionEnd: en } = el
            onChange(value.slice(0, s) + '    ' + value.slice(en))
            requestAnimationFrame(() => {
              el.selectionStart = el.selectionEnd = s + 4
            })
          }}
        />
      </div>
    </div>
  )
}

/**
 * 把 token 流按行切开渲染，只为给出错行加整行底色。
 * 直接渲染 token 列表做不到「整行」——行背景要包住行内所有 token，
 * 空行也要照样占位。换行符在这里被拆成块边界，交给 CSS 的 display:block。
 */
function renderLines(tokens: Token[], errLine: number | null) {
  const lines: JSX.Element[] = []
  let cur: JSX.Element[] = []
  let line = 1
  const flush = () => {
    const bad = line === errLine
    lines.push(
      <span key={line} className={bad ? 'code-line err' : 'code-line'}>
        {cur}
      </span>,
    )
    cur = []
    line++
  }
  for (const t of tokens) {
    const parts = t.t.split('\n')
    for (let i = 0; i < parts.length; i++) {
      if (i > 0) flush()
      const p = parts[i]
      if (!p) continue
      cur.push(
        t.c && t.c !== 'txt' ? (
          <span key={cur.length} className={'tk ' + t.c}>
            {p}
          </span>
        ) : (
          <span key={cur.length}>{p}</span>
        ),
      )
    }
  }
  flush()
  return lines
}

// ── 体检 ────────────────────────────────────────────────

interface Probe {
  ok: boolean
  error?: string | null
  meta: {
    id?: string
    name?: string
    description?: string
    params?: { label?: string; type?: string; default?: unknown }[]
    tags?: string[]
    asset_types?: string[]
    timeframes?: string[]
    [k: string]: unknown
  } | null
}

function ProbeBlock({
  probe,
  code,
  backend,
  exportable,
}: {
  probe: Probe | null
  code: string
  backend?: string
  exportable: boolean
}) {
  if (!code.trim()) {
    return <div className="hint">写入或生成代码后，这里显示解析结果。</div>
  }
  if (!probe) return <div className="hint">解析中…</div>

  const risk = readRisk(code)
  const signals = readSignals(code)
  const outline = readOutline(code)

  return (
    <>
      <div className="probe-state">
        <i className={probe.ok ? 'dot' : 'dot warn'} />
        {probe.ok ? '代码可加载' : '代码有问题'}
      </div>
      {!probe.ok && probe.error && (
        <div className="hint warn">{humanizePyError(probe.error)}</div>
      )}

      <div className="probe-rows">
        <div className="kv">
          <span>执行后端</span>
          <b className="num">{backend ?? '—'}</b>
        </div>
        <div className="kv">
          <span>导出 QMT</span>
          <b>{exportable ? '支持' : '不支持'}</b>
        </div>
        {risk && (
          <div className="kv">
            <span>风控</span>
            <b className="num">{risk}</b>
          </div>
        )}
        {signals && (
          <div className="kv">
            <span>信号</span>
            <b className="num">{signals}</b>
          </div>
        )}
        {!!probe.meta?.asset_types?.length && (
          <div className="kv">
            <span>标的池</span>
            <b className="num">{probe.meta.asset_types.join(' / ')}</b>
          </div>
        )}
        {!!probe.meta?.timeframes?.length && (
          <div className="kv">
            <span>周期</span>
            <b className="num">{probe.meta.timeframes.join(' / ')}</b>
          </div>
        )}
      </div>

      {!!probe.meta?.params?.length && (
        <>
          {/* 参数表离「信号」只有一行间距，没有自己的标题会被读成同一块 */}
          <div className="probe-sub">可调参数</div>
          <div className="probe-params">
            {probe.meta.params.map((p, i) => (
              <div className="probe-param" key={i}>
                <span>{p.label ?? '—'}</span>
                <b className="num">{formatDefault(p.default)}</b>
              </div>
            ))}
          </div>
        </>
      )}

      {/* 顶层定义清单。校验失败时上面几行全是空的，左栏只剩一条报错，看着像没加载完；
          这份清单直接扫代码文本，不依赖后端解析，坏代码也列得出来。 */}
      {outline.length > 0 && (
        <>
          <div className="probe-sub">顶层定义</div>
          <div className="outline">
            {outline.map((o) => (
              <div className="outline-row" key={o.name}>
                <i className={'outline-kind ' + o.kind}>
                  {o.kind === 'def' ? 'def' : o.kind === 'meta' ? 'meta' : 'var'}
                </i>
                <span className="num">{o.name}</span>
              </div>
            ))}
          </div>
        </>
      )}
    </>
  )
}

// ── 文本解析（META 之外的单行常量，正则足够） ────────────

/** 执行后端只可能是模块级单行赋值 */
function readBackend(code: string): string | null {
  return /^EXECUTION_BACKEND\s*=\s*["'](\w+)["']/m.exec(code)?.[1] ?? null
}

/** 风控件是几个数字常量，读出非空的那几个拼成一行 */
function readRisk(code: string): string {
  const num = (k: string) => {
    const m = new RegExp(`^${k}\\s*=\\s*(-?[\\d.]+)`, 'm').exec(code)
    return m ? Number(m[1]) : null
  }
  const parts: string[] = []
  const sl = num('STOP_LOSS')
  const tp = num('TAKE_PROFIT')
  const hold = num('MAX_HOLD_DAYS')
  const trail = num('TRAILING_STOP')
  if (sl != null) parts.push(`止损 ${(sl * 100).toFixed(0)}%`)
  if (tp != null) parts.push(`止盈 ${(tp * 100).toFixed(0)}%`)
  if (trail != null) parts.push(`移动 ${(trail * 100).toFixed(0)}%`)
  if (hold != null) parts.push(`持仓 ${hold} 天`)
  return parts.join(' · ')
}

interface OutlineItem {
  kind: 'meta' | 'def' | 'var'
  name: string
}

/**
 * 顶层定义清单：模块级 `def`、模块级赋值、以及 META 块。
 * 只认行首无缩进的声明，所以函数体里的局部变量不会混进来。
 */
function readOutline(code: string): OutlineItem[] {
  const out: OutlineItem[] = []
  const seen = new Set<string>()
  const push = (kind: OutlineItem['kind'], name: string) => {
    if (seen.has(name)) return
    seen.add(name)
    out.push({ kind, name })
  }
  for (const line of code.split('\n')) {
    const def = /^def\s+(\w+)\s*\(/.exec(line)
    if (def) {
      push('def', def[1])
      continue
    }
    const assign = /^([A-Za-z_]\w*)\s*=(?!=)/.exec(line)
    if (!assign) continue
    push(assign[1] === 'META' ? 'meta' : 'var', assign[1])
  }
  return out
}

/** 入场/出场信号声明的条数 */
function readSignals(code: string): string {
  const count = (k: string) => {
    const m = new RegExp(`^${k}\\s*=\\s*\\[([\\s\\S]*?)\\]`, 'm').exec(code)
    if (!m) return null
    return (m[1].match(/["']/g)?.length ?? 0) / 2
  }
  const en = count('ENTRY_SIGNALS')
  const ex = count('EXIT_SIGNALS')
  if (en == null && ex == null) return ''
  return `${en ?? 0} 入 / ${ex ?? 0} 出`
}

/**
 * 后端保存/发布失败时会把引擎异常整段塞进 detail：`invalid predicate for filter
 * :shape: (3_601, 82) ┌──────┬──────…` —— 带出整张数据帧，铺满代码区。
 * 只留第一行、去掉帧 dump 和「修改模式」这类 lite 不存在的说法。
 */
function errText(e: unknown): string {
  if (e instanceof ApiError && e.status === 0) return '后端没有响应，请确认服务是否在运行。'
  const raw = e instanceof Error ? e.message : String(e)
  const head = raw
    .split(/\s*(?:┌|shape:|Traceback)/)[0]
    .replace(/策略保存失败:\s*/g, '')
    .replace(/策略实跑失败:\s*/g, '')
    .replace(/请改用修改模式或换一个策略 ID/g, '请换一个策略 ID')
    .replace(/\s+/g, ' ')
    .trim()
  return head || '保存失败，请稍后重试。'
}

function formatDefault(v: unknown): string {
  if (v === true) return '真'
  if (v === false) return '假'
  if (v == null) return '—'
  return String(v)
}

// ── 本地草稿 ────────────────────────────────────────────

/**
 * 草稿存 localStorage 而不是拦路：拦截在关闭标签页/刷新时同样失效，
 * 而这两条恰恰是最容易丢代码的路径。三个函数都吞异常 —— 隐私模式下
 * localStorage 会直接抛错，不能因为存不了草稿就让编辑器打不开。
 */
function saveDraft(key: string, code: string) {
  try {
    localStorage.setItem(key, code)
  } catch {
    /* 存不了就算了，编辑本身不能失败 */
  }
}

function loadDraft(key: string): string | null {
  try {
    const v = localStorage.getItem(key)
    return v && v.trim() ? v : null
  } catch {
    return null
  }
}

function dropDraft(key: string) {
  try {
    localStorage.removeItem(key)
  } catch {
    /* 同上 */
  }
}

// ── 工具 ────────────────────────────────────────────────



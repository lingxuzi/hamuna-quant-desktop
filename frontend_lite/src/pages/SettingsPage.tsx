import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { TopBar } from '../components/TopBar'
import { api, ApiError } from '../lib/api'
import { BasicFilterForm } from '../components/BasicFilterForm'
import {
  BUILTIN_DEFAULT_BASIC_FILTER,
  loadDefaultBasicFilter,
  saveDefaultBasicFilter,
} from '../lib/basicFilterDefaults'

/**
 * 设置页只做一件事：AI 配置（策略编辑器与 AI 生成必需）。
 * lite 不提供页面插件、数据源包、同步开关等入口 —— 那些不属于四块能力。
 */
export function SettingsPage() {
  const settingsQ = useQuery({ queryKey: ['settings'], queryFn: api.settings, staleTime: 60_000 })
  const [baseUrl, setBaseUrl] = useState('')
  const [model, setModel] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [msg, setMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null)

  useEffect(() => {
    if (!settingsQ.data) return
    setBaseUrl(settingsQ.data.ai_base_url ?? '')
    setModel(settingsQ.data.ai_model ?? '')
  }, [settingsQ.data])

  const save = useMutation({
    mutationFn: () =>
      api.saveAiSettings({
        base_url: baseUrl,
        model,
        // 留空表示沿用已保存的 Key，避免把掩码回写
        ...(apiKey ? { api_key: apiKey } : {}),
      }),
    onSuccess: () => {
      setMsg({ kind: 'ok', text: '已保存' })
      setApiKey('')
      void settingsQ.refetch()
    },
    onError: (e) => setMsg({ kind: 'err', text: e instanceof ApiError ? e.message : '保存失败' }),
  })

  // 默认基础参数: 新建策略骨架里的 META.basic_filter 用它 (存在本地, 不进后端)
  const qc = useQueryClient()
  const [bf, setBf] = useState(() => loadDefaultBasicFilter())
  const [bfMsg, setBfMsg] = useState('')
  const [applying, setApplying] = useState('')
  // 一键应用只动 basic_filter，不碰各策略已调的 params/风控；与完整版同一条 PATCH 通道
  const strategiesQ = useQuery({
    queryKey: ['strategies', 'stock', '1d'],
    queryFn: () => api.strategies('stock', '1d'),
    staleTime: 30_000,
  })
  const minuteStrategiesQ = useQuery({
    queryKey: ['strategies', 'stock', '1m'],
    queryFn: () => api.strategies('stock', '1m'),
    staleTime: 30_000,
  })
  const allStrategyIds = useMemo(() => {
    const ids = new Set<string>()
    for (const q of [strategiesQ.data, minuteStrategiesQ.data]) {
      for (const s of q?.strategies ?? []) ids.add(s.id)
    }
    return [...ids]
  }, [strategiesQ.data, minuteStrategiesQ.data])
  const strategyCount = allStrategyIds.length

  // ── 盘中信号（一分钟策略引用的 csgi_* 列）──
  const signalsQ = useQuery({
    queryKey: ['customSignals'],
    queryFn: api.customSignalsList,
    staleTime: 30_000,
  })
  const signalOptionsQ = useQuery({
    queryKey: ['customSignalsOptions'],
    queryFn: api.customSignalsOptions,
    staleTime: 60_000,
  })
  const intradayFields = signalOptionsQ.data?.intraday?.fields ?? []
  const intradayOps = signalOptionsQ.data?.intraday?.operators ?? [
    '>',
    '>=',
    '<',
    '<=',
    '==',
    '!=',
    'cross_up',
    'cross_down',
  ]
  const [sigId, setSigId] = useState('')
  const [sigName, setSigName] = useState('')
  const [sigLeft, setSigLeft] = useState('price')
  const [sigOp, setSigOp] = useState('cross_up')
  const [sigRightMode, setSigRightMode] = useState<'field' | 'number'>('field')
  const [sigRightField, setSigRightField] = useState('vwap')
  const [sigRightNum, setSigRightNum] = useState('')
  const [sigMinBars, setSigMinBars] = useState('0')
  const [sigMsg, setSigMsg] = useState<{ kind: 'ok' | 'err'; text: string } | null>(null)
  const intradaySignals = (signalsQ.data?.signals ?? []).filter(
    (x) => x.timeframe === 'intraday',
  )
  const createSignal = useMutation({
    mutationFn: () => {
      const id = sigId.trim()
      const right =
        sigRightMode === 'field' ? `field:${sigRightField}` : sigRightNum.trim()
      return api.customSignalSave({
        id,
        name: sigName.trim(),
        kind: 'both',
        conditions: [{ left: sigLeft, op: sigOp, right }],
        enabled: true,
        timeframe: 'intraday',
        min_bars: Math.max(0, Number(sigMinBars) || 0),
      })
    },
    onSuccess: (r) => {
      setSigMsg({ kind: 'ok', text: `已创建，策略里引用 csgi_${r.signal.id}` })
      setSigId('')
      setSigName('')
      void qc.invalidateQueries({ queryKey: ['customSignals'] })
    },
    onError: (e) => setSigMsg({ kind: 'err', text: e instanceof ApiError ? e.message : '创建失败' }),
  })
  const submitSignal = () => {
    const id = sigId.trim()
    if (!/^[a-z0-9_]{1,40}$/.test(id)) {
      setSigMsg({ kind: 'err', text: '信号 ID 仅支持小写字母、数字、下划线（1-40 位）' })
      return
    }
    if (!sigName.trim()) {
      setSigMsg({ kind: 'err', text: '请填写信号名称' })
      return
    }
    if (
      sigRightMode === 'number' &&
      (sigRightNum.trim() === '' || !Number.isFinite(Number(sigRightNum)))
    ) {
      setSigMsg({ kind: 'err', text: '右值不是有效数字' })
      return
    }
    setSigMsg(null)
    createSignal.mutate()
  }
  const deleteSignal = async (id: string) => {
    if (!window.confirm(`删除盘中信号「${id}」？引用它的分钟策略将无法运行。`)) return
    setSigMsg(null)
    try {
      await api.customSignalDelete(id)
      void qc.invalidateQueries({ queryKey: ['customSignals'] })
    } catch (e) {
      setSigMsg({ kind: 'err', text: e instanceof ApiError ? e.message : '删除失败' })
    }
  }

  const saveBf = () => {
    saveDefaultBasicFilter(bf)
    setBfMsg('已保存，之后新建的策略会带上这些参数')
  }
  const applyAll = async () => {
    const ids = allStrategyIds
    if (!ids.length) return
    if (!window.confirm(`覆盖全部 ${ids.length} 个股票策略的基础参数？（只动基础过滤，不影响其他配置）`)) return
    setBfMsg('')
    setApplying(`应用中 0/${ids.length}`)
    let failed = 0
    const CHUNK = 8
    for (let i = 0; i < ids.length; i += CHUNK) {
      const res = await Promise.allSettled(
        ids.slice(i, i + CHUNK).map((id) =>
          api.strategyPatchConfig(id, { basic_filter: { ...bf } }),
        ),
      )
      failed += res.filter((r) => r.status === 'rejected').length
      setApplying(`应用中 ${Math.min(i + CHUNK, ids.length)}/${ids.length}`)
    }
    saveDefaultBasicFilter(bf)
    void qc.invalidateQueries({ queryKey: ['strategies'] })
    void qc.invalidateQueries({ queryKey: ['screenerStrategies'] })
    setApplying('')
    setBfMsg(
      failed === 0
        ? `已应用到全部 ${ids.length} 个策略并保存为默认配置`
        : `已应用 ${ids.length - failed}/${ids.length} 个策略（${failed} 个失败），并保存为默认配置`,
    )
  }
  const resetBf = () => {
    const next = { ...BUILTIN_DEFAULT_BASIC_FILTER }
    setBf(next)
    saveDefaultBasicFilter(next)
    setBfMsg('已恢复内置默认值')
  }

  const configured = settingsQ.data?.ai_configured ?? settingsQ.data?.has_ai_key
  // tracker 下发的默认端点: 真实地址/模型/密钥不回传, 三项只读并显示 Free。
  const managed = !!settingsQ.data?.ai_managed_by_center

  return (
    <div className="terminal">
      <TopBar />
      <main className="settings">
        <div className="card-pane">
          <div className="pane-head">
            <span>AI 配置</span>
            <span className={'ost ' + (configured ? 'filled' : 'cancelled')}>
              {configured ? '已配置' : '未配置'}
            </span>
          </div>

          <div className="params">
            <div className="fld">
              <label>接口地址</label>
              <input
                className="input"
                value={managed ? '' : baseUrl}
                readOnly={managed}
                onChange={(e) => setBaseUrl(e.target.value)}
                placeholder={managed ? '默认服务' : 'https://api.example.com/v1'}
                style={{ width: 320 }}
              />
            </div>
            <div className="fld">
              <label>模型</label>
              <input
                className="input"
                value={managed ? 'Free' : model}
                readOnly={managed}
                onChange={(e) => setModel(e.target.value)}
                placeholder={managed ? 'Free' : 'claude-sonnet-5-5'}
                style={{ width: 320 }}
              />
            </div>
            <div className="fld">
              <label>API Key</label>
              <input
                className="input"
                type="password"
                value={managed ? '' : apiKey}
                readOnly={managed}
                onChange={(e) => setApiKey(e.target.value)}
                placeholder={
                  managed
                    ? '默认服务'
                    : settingsQ.data?.ai_api_key_masked || '留空则沿用已保存的 Key'
                }
                style={{ width: 320 }}
              />
            </div>
          </div>

          {msg && (
            <div className="banner" style={{ margin: '0 16px 12px' }}>
              {msg.text}
            </div>
          )}

          <div className="acts">
            <button
              className="btn primary lg"
              style={{ width: 160 }}
              disabled={save.isPending || managed || !baseUrl || !model}
              onClick={() => save.mutate()}
            >
              {save.isPending ? '保存中…' : '保存'}
            </button>
          </div>

          <div className="hint" style={{ padding: '0 16px 16px' }}>
            {managed
              ? '当前使用默认服务, 无需配置。'
              : 'AI 配置用于策略的 AI 生成与迭代。策略编辑与 QMT 导出不依赖 AI。'}
          </div>
        </div>

        <div className="card-pane">
          <div className="pane-head">
            <span>盘中信号</span>
            <span className="dim" style={{ fontSize: 11 }}>
              一分钟策略引用 csgi_* 列
            </span>
          </div>
          <div className="params">
            {intradaySignals.map((sig) => (
              <div className="fld" key={sig.id}>
                <label>{sig.name}</label>
                <span className="num dim">csgi_{sig.id}</span>
                <div className="spacer" />
                <button className="btn sm" onClick={() => void deleteSignal(sig.id)}>
                  删除
                </button>
              </div>
            ))}
            {!signalsQ.isPending && !intradaySignals.length && (
              <div className="hint">还没有盘中信号。用下面的「特征 + 运算符 + 右值」创建一条。</div>
            )}
            <div className="fld">
              <label>信号 ID</label>
              <input
                className="input"
                value={sigId}
                onChange={(e) => setSigId(e.target.value)}
                placeholder="例如 vwap_cross_price"
                style={{ width: 220 }}
              />
            </div>
            <div className="fld">
              <label>名称</label>
              <input
                className="input"
                value={sigName}
                onChange={(e) => setSigName(e.target.value)}
                placeholder="例如 分时均价上穿现价"
                style={{ width: 220 }}
              />
            </div>
            <div className="fld">
              <label>特征</label>
              <select
                className="input"
                value={sigLeft}
                onChange={(e) => setSigLeft(e.target.value)}
              >
                {intradayFields.map((f) => (
                  <option key={f.key} value={f.key}>
                    {f.label}
                  </option>
                ))}
              </select>
            </div>
            <div className="fld">
              <label>运算符</label>
              <select className="input" value={sigOp} onChange={(e) => setSigOp(e.target.value)}>
                {intradayOps.map((op) => (
                  <option key={op} value={op}>
                    {op === 'cross_up' ? '上穿' : op === 'cross_down' ? '下穿' : op}
                  </option>
                ))}
              </select>
            </div>
            <div className="fld">
              <label>右值</label>
              <select
                className="input"
                value={sigRightMode}
                onChange={(e) => setSigRightMode(e.target.value as 'field' | 'number')}
              >
                <option value="field">另一特征</option>
                <option value="number">数值</option>
              </select>
              {sigRightMode === 'field' ? (
                <select
                  className="input"
                  value={sigRightField}
                  onChange={(e) => setSigRightField(e.target.value)}
                >
                  {intradayFields.map((f) => (
                    <option key={f.key} value={f.key}>
                      {f.label}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  className="input"
                  type="number"
                  step="any"
                  value={sigRightNum}
                  onChange={(e) => setSigRightNum(e.target.value)}
                  placeholder="例如 2"
                  style={{ width: 100 }}
                />
              )}
            </div>
            <div className="fld">
              <label>最少分钟数</label>
              <input
                className="input"
                type="number"
                min={0}
                max={240}
                value={sigMinBars}
                onChange={(e) => setSigMinBars(e.target.value)}
                style={{ width: 90 }}
              />
            </div>
          </div>
          {sigMsg && (
            <div className={'banner' + (sigMsg.kind === 'ok' ? ' ok' : '')} style={{ margin: '0 16px 12px' }}>
              {sigMsg.text}
            </div>
          )}
          <div className="acts">
            <button
              className="btn primary lg"
              style={{ width: 160 }}
              disabled={createSignal.isPending || !intradayFields.length}
              onClick={submitSignal}
            >
              {createSignal.isPending ? '创建中…' : '创建信号'}
            </button>
          </div>
          <div className="hint" style={{ padding: '0 16px 16px' }}>
            基于当天已完成的一分钟K计算，条件由 false 变 true 的那一分钟触发。
          </div>
        </div>

        <div className="card-pane">
          <div className="pane-head">
            <span>默认基础参数</span>
            <span className="dim" style={{ fontSize: 11 }}>
              新建策略时写进 META.basic_filter
            </span>
          </div>
          <div style={{ padding: '4px 16px 0' }}>
            <BasicFilterForm value={bf} onChange={setBf} />
          </div>
          {bfMsg && (
            <div className="banner ok" style={{ margin: '0 16px 12px' }}>
              {bfMsg}
            </div>
          )}
          <div className="acts">
            <button className="btn primary" onClick={saveBf} disabled={!!applying}>
              保存
            </button>
            <button className="btn" onClick={resetBf} disabled={!!applying}>
              恢复默认
            </button>
            <button
              className="btn"
              onClick={applyAll}
              disabled={!strategyCount || !!applying}
            >
              {applying || `一键应用到全部策略（${strategyCount}）`}
            </button>
          </div>
          <div className="hint" style={{ padding: '0 16px 16px' }}>
            选股前的硬过滤（不满足的票直接不进入策略）。已保存的策略不受影响。
          </div>
        </div>

        <div className="card-pane">
          <div className="pane-head">
            <span>关于</span>
          </div>
          <div className="about">
            <div className="kv">
              <span>版本</span>
              <b className="num">lite</b>
            </div>
            <div className="kv">
              <span>能力</span>
              <b>策略 · 回测 · QMT 导出 · 模拟盘</b>
            </div>
            <div className="kv">
              <span>数据同步</span>
              <b>由后端调度器自动执行</b>
            </div>
          </div>

          {/* 退出登录是账户动作，不属于「关于」。单独一节，放在最下面远离配置区，
              避免误触 —— 之前它挂在「关于」面板里，语义和位置都对不上。 */}
          <div className="pane-head sect-gap">
            <span>账户</span>
          </div>
          <div className="acts">
            <button
              className="btn lg"
              onClick={() => api.authLogout().then(() => window.location.replace('/login'))}
            >
              退出登录
            </button>
          </div>
        </div>
      </main>
    </div>
  )
}

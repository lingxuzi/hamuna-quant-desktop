/**
 * 系统设置面板 — 全局行为开关。
 *
 * 独立于实时监控, 放置影响整体应用行为的开关项。
 */
import { useState, useCallback, useEffect, useRef } from 'react'
import { useQuery, useQueryClient, useMutation } from '@tanstack/react-query'
import { Settings2, Trash2, RefreshCw, Bell, Volume2, ExternalLink, ZoomIn, Minus, Plus, Layers, Upload, MemoryStick, Network } from 'lucide-react'
import { usePreferences } from '@/lib/useSharedQueries'
import { api } from '@/lib/api'
import { cn } from '@/lib/cn'
import { toast } from '@/components/Toast'
import { QK } from '@/lib/queryKeys'
import { PageHeader } from '@/components/PageHeader'
import { SectionHead } from '@/components/SectionHead'
import { ExtensionSlot } from '@/extensions/ExtensionSlot'
import { refreshAlertToastConfig } from '@/components/AlertToast'
import { mergeSoundOptions, previewSound, CUSTOM_SOUND_PREFIX } from '@/lib/notificationSound'
import { setUiPref } from '@/lib/uiPrefs'
import { Switch } from '@/components/Switch'
import { setKlineBatchLimits,
  DAILY_BATCH_SYMBOLS_MIN,
  DAILY_BATCH_SYMBOLS_MAX,
  MINUTE_BATCH_SYMBOLS_MIN,
  MINUTE_BATCH_SYMBOLS_MAX,
} from '@/lib/klineBatchLimits'
import {
  listZhVoices, previewVoice, activateVoice,
} from '@/lib/voiceBroadcast'
import { loadStockExternalTemplate, saveStockExternalTemplate } from '@/lib/stock-external-link'
import { ZOOM_MIN, ZOOM_MAX, ZOOM_STEP, getPageZoom, setPageZoom } from '@/lib/pageZoom'

// 回测 worker RSS 内存上限 (GiB) 界面范围; 与后端 BacktestWorkerRssLimitIn 校验一致
const BACKTEST_RSS_LIMIT_GIB_MIN = 0
const BACKTEST_RSS_LIMIT_GIB_MAX = 64

export function SettingsSystemPanel() {
  const qc = useQueryClient()
  const { data: prefs } = usePreferences()
  const [saving, setSaving] = useState(false)

  const screenerAutoRun = prefs?.screener_auto_run ?? true
  const [extTpl, setExtTpl] = useState(() => loadStockExternalTemplate())
  const [clearing, setClearing] = useState(false)

  // ===== 数据网段 =====
  // 建网失败原本只写 data/logs/desktop.log, 用户看到的是「应用能开但拉不到数」。
  // 这里把最近一次结果摆到界面上, 并给一个重试入口 (失败时最常见的原因是
  // UAC 被拒或授权超时, 重试一次就能过)。
  const { data: mesh } = useQuery({
    queryKey: QK.meshStatus,
    queryFn: api.meshStatus,
    staleTime: 10_000,
    refetchInterval: 15_000,
    retry: 0,
  })
  const meshRetry = useMutation({
    mutationFn: () => api.meshReconnect(),
    onSuccess: (r: { ok: boolean; detail: string }) => {
      qc.invalidateQueries({ queryKey: QK.meshStatus })
      toast(r.ok ? '已接入数据网段' : (r.detail || '接入失败'), r.ok ? 'success' : 'error')
    },
    onError: (e) => toast((e as Error).message || '接入失败', 'error'),
  })
  const meshDownload = useMutation({
    mutationFn: () => api.meshComponentInstall(),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.meshStatus }),
    onError: (e) => toast((e as Error).message || '下载失败', 'error'),
  })

  // ===== 界面缩放 (桌面客户端无浏览器缩放快捷键, CSS zoom 作用于 <html>) =====
  const [pageZoom, setPageZoomState] = useState(() => getPageZoom())
  const changeZoom = useCallback((delta: number) => {
    setPageZoomState(setPageZoom(getPageZoom() + delta))
  }, [])

  const [toastEnabled, setToastEnabled] = useState(() => {
    try { return localStorage.getItem('alert_toast_enabled') !== '0' } catch { return true }
  })
  const [toastMax, setToastMax] = useState(() => {
    try {
      const v = parseInt(localStorage.getItem('alert_toast_max') || '', 10)
      return v >= 1 && v <= 5 ? v : 3
    } catch { return 3 }
  })
  const [soundEnabled, setSoundEnabled] = useState(() => {
    try { return localStorage.getItem('alert_sound_enabled') !== '0' } catch { return true }
  })
  const [soundType, setSoundType] = useState(() => {
    try { return localStorage.getItem('alert_sound') || 'ding' } catch { return 'ding' }
  })
  const [voiceEnabled, setVoiceEnabled] = useState(() => {
    try { return localStorage.getItem('voice_broadcast_enabled') === '1' } catch { return false }
  })
  const [voices, setVoices] = useState(listZhVoices())
  // 下拉值: 用户手选的 voiceURI (空=默认偏好)。回显只用这一份, 不再动态解析默认
  // 语音当 value —— 否则手选 X 后「默认偏好」的 value 也变成 X, 选中项被吞掉。
  const [voiceConfigured, setVoiceConfigured] = useState(() => {
    try { return localStorage.getItem('voice_broadcast_voice') || '' } catch { return '' }
  })
  const [voiceRate, setVoiceRate] = useState(() => {
    try {
      const v = parseFloat(localStorage.getItem('voice_broadcast_rate') || '')
      return v >= 0.5 && v <= 2 ? v : 1
    } catch { return 1 }
  })

  // ===== 自定义语音包 (上传提示音, 存后端 data/sound_packs, 跨设备可用) =====
  const { data: packData } = useQuery({
    queryKey: QK.soundPacks,
    queryFn: api.listSoundPacks,
    staleTime: 60_000,
  })
  const soundPacks = packData?.packs ?? []
  const soundOptions = mergeSoundOptions(soundPacks.map(p => p.name))
  const soundFileRef = useRef<HTMLInputElement>(null)

  const uploadSoundPack = useMutation({
    mutationFn: (file: File) => api.uploadSoundPack(file),
    onSuccess: (r) => {
      toast(`已上传 ${r.pack.name}`, 'success')
      qc.invalidateQueries({ queryKey: QK.soundPacks })
    },
    onError: (e: Error) => toast(e.message || '上传失败', 'error'),
  })
  const deleteSoundPack = useMutation({
    mutationFn: (name: string) => api.deleteSoundPack(name),
    onSuccess: (_r, name) => {
      toast(`已删除 ${name}`, 'success')
      // 删掉的恰是当前选中音 → 回退默认, 避免悬空引用
      if (soundType === CUSTOM_SOUND_PREFIX + name) {
        setUiPref('alert_sound', 'ding')
        setSoundType('ding')
      }
      qc.invalidateQueries({ queryKey: QK.soundPacks })
    },
    onError: (e: Error) => toast(e.message || '删除失败', 'error'),
  })
  const onSoundFilePicked = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0]
    if (f) uploadSoundPack.mutate(f)
    e.target.value = ''  // 同名重选也能触发 onChange
  }, [uploadSoundPack])

  // 语音包异步加载 (Google 云语音为 Chrome 联网注入, 比本地晚到), 监听刷新
  useEffect(() => {
    const h = () => {
      setVoices(listZhVoices())
    }
    if ('speechSynthesis' in window) {
      window.speechSynthesis.addEventListener('voiceschanged', h)
      // 部分浏览器首次需主动触发一次
      h()
    }
    return () => {
      if ('speechSynthesis' in window) window.speechSynthesis.removeEventListener('voiceschanged', h)
    }
  }, [])

  const save = useCallback(async (cfg: Record<string, unknown>) => {
    setSaving(true)
    try {
      await api.updateRealtimeMonitorConfig(cfg)
      qc.invalidateQueries({ queryKey: QK.preferences })
    } finally {
      setSaving(false)
    }
  }, [qc])

  // 批量上限: 保存成功后把新值同步进分块助手, 并刷新偏好缓存。
  // 已挂载页面的 query 不会立刻重跑, 但下一轮轮询/切换页面即用新分块。
  const saveDailyBatch = useMutation({
    mutationFn: (size: number) => api.updateDailyBatchSymbols(size),
    onSuccess: ({ daily_batch_symbols }) => {
      setKlineBatchLimits({ daily: daily_batch_symbols })
      qc.invalidateQueries({ queryKey: QK.preferences })
    },
    onError: (e: Error) => toast(e.message || '保存失败', 'error'),
  })
  const saveMinuteBatch = useMutation({
    mutationFn: (size: number) => api.updateMinuteBatchSymbols(size),
    onSuccess: ({ minute_batch_symbols }) => {
      setKlineBatchLimits({ minute: minute_batch_symbols })
      qc.invalidateQueries({ queryKey: QK.preferences })
    },
    onError: (e: Error) => toast(e.message || '保存失败', 'error'),
  })

  // 回测内存上限: worker 每任务启动时从后端读取, 保存后下一个回测/优化任务即生效
  const saveBacktestRssLimit = useMutation({
    mutationFn: (gib: number) => api.updateBacktestWorkerRssLimit(gib),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: QK.preferences })
    },
    onError: (e: Error) => toast(e.message || '保存失败', 'error'),
  })

  // 刷新前端缓存: 清除 react-query 缓存 + 强制重载 (绕过浏览器缓存)
  // 不动 localStorage (用户列配置/策略池等偏好保留), 也不影响后端的本地股票数据
  const handleClearCache = useCallback(() => {
    setClearing(true)
    qc.clear()
    // 加时间戳参数强制浏览器重新下载所有静态资源
    setTimeout(() => {
      window.location.href = window.location.pathname + '?_t=' + Date.now()
    }, 300)
  }, [qc])

  return (
    <>
      <PageHeader seal="设"
        title="系统设置"
        subtitle="全局行为开关"
      />

      <section>
        <SectionHead icon={Settings2} title="策略页" className="mb-4" />

        <div className="rowset">
          <ToggleRow
            label="进入策略页自动运行策略"
            desc="开启后进入策略页自动跑所有策略获取命中数; 关闭则需手动点击"
            checked={screenerAutoRun}
            disabled={saving}
            onChange={(v) => save({ screener_auto_run: v })}
          />
        </div>
      </section>

      <section className="mt-10">
        <SectionHead icon={Network} title="数据网段" className="mb-4" />

        <div className="rowset">
          <SettingRow
            label="接入状态"
            desc={
              mesh?.connected
                ? '本机已在数据网段内'
                : mesh?.component_required && !mesh?.component_installed
                  ? (mesh.downloading ? `正在下载必要文件 ${mesh.progress}%` : '需要先下载必要文件')
                  : (mesh?.detail || '尚未接入')
            }
          >
            <span className={cn(
              'inline-flex items-center rounded-full border px-2 py-0.5 text-[10px] font-semibold tracking-wider',
              mesh?.connected
                ? 'border-emerald-400/30 bg-emerald-400/10 text-emerald-500'
                : 'border-amber-400/30 bg-amber-400/10 text-amber-500',
            )}>
              {mesh?.connected
                ? '已接入'
                : mesh?.component_required && !mesh?.component_installed
                  ? (mesh.downloading ? '下载中' : '缺组件')
                  // 进程在跑但没拿到地址: 正在连 / 卡在建 TUN, 不是没启动
                  : mesh?.core_running
                    ? '连接中'
                    : '未接入'}
            </span>
          </SettingRow>
          {mesh && !mesh.connected && mesh.component_required && !mesh.component_installed && (
            <SettingRow
              label="下载必要文件"
              desc={
                mesh.downloading
                  ? '下载在后台进行，完成后将自动接入'
                  : (mesh.download_error || '连接数据服务所需的运行组件，仅需下载一次')
              }
            >
              <button
                className="ctl-btn ctl-sm"
                disabled={meshDownload.isPending || mesh.downloading}
                onClick={() => meshDownload.mutate()}
              >
                {mesh.downloading ? '下载中…' : meshDownload.isPending ? '正在开始…' : '下载'}
              </button>
            </SettingRow>
          )}
          {mesh && !mesh.connected && (!mesh.component_required || mesh.component_installed) && (
            <SettingRow
              label="重试接入"
              desc={mesh.core_present === false
                ? '运行组件缺失，请重新安装或下载必要文件'
                : mesh.core_running
                  ? '连接进程已在运行，将等待地址出现'
                  : '将重新申请配置并请求一次系统授权'}
            >
              <button
                className="ctl-btn ctl-sm"
                disabled={meshRetry.isPending || mesh?.core_present === false}
                onClick={() => meshRetry.mutate()}
              >
                {meshRetry.isPending ? '接入中…' : '重试'}
              </button>
            </SettingRow>
          )}
        </div>
      </section>

      <section className="mt-10">
        <SectionHead icon={Bell} title="通知弹窗" className="mb-4" />

        <div className="rowset">
        <ToggleRow
          label="开启监控通知弹窗"
          desc="收到监控告警时在右下角弹出通知卡片"
          checked={toastEnabled}
          disabled={saving}
          onChange={(v) => {
            setUiPref('alert_toast_enabled', v ? '1' : '0')
            setToastEnabled(v)
            refreshAlertToastConfig()
          }}
        />

        <SettingRow label="最大弹窗个数" desc="同时显示的通知数量 (1-5), 超出丢弃最旧的">
          <select
            value={toastMax}
            disabled={!toastEnabled}
            onChange={(e) => {
              const v = Number(e.target.value)
              setUiPref('alert_toast_max', String(v))
              setToastMax(v)
              refreshAlertToastConfig()
            }}
            className="ctl ctl-sm ctl-select w-16 shrink-0"
          >
            {[1, 2, 3, 4, 5].map(n => <option key={n} value={n}>{n}</option>)}
          </select>
        </SettingRow>

        <ToggleRow
          label="通知声效"
          desc="收到监控告警时播放提示音"
          checked={soundEnabled}
          disabled={!toastEnabled}
          onChange={(v) => {
            setUiPref('alert_sound_enabled', v ? '1' : '0')
            setSoundEnabled(v)
            if (v) previewSound(soundType)
          }}
        />

        <SettingRow label="声效选择" desc="选择提示音风格">
          <select
            value={soundType}
            disabled={!toastEnabled || !soundEnabled}
            onChange={(e) => {
              const v = e.target.value
              setUiPref('alert_sound', v)
              setSoundType(v)
              if (v !== 'none') previewSound(v)
            }}
            className="ctl ctl-sm ctl-select w-44 shrink-0"
          >
            {soundOptions.map(s => <option key={s.key} value={s.key}>{s.label}</option>)}
          </select>
          <button
            onClick={() => previewSound(soundType)}
            disabled={!toastEnabled || !soundEnabled || soundType === 'none'}
            className="ctl-btn ctl-sm"
          >
            试听
          </button>
        </SettingRow>

        <SettingRow label="自定义语音包" desc="上传自己的提示音 (mp3/wav/ogg/m4a/flac/aac, ≤4MB), 同名重传替换">
          <input
            ref={soundFileRef}
            type="file"
            accept="audio/*,.mp3,.wav,.ogg,.m4a,.flac,.aac,.opus,.webm"
            className="hidden"
            onChange={onSoundFilePicked}
          />
          <button
            onClick={() => soundFileRef.current?.click()}
            disabled={uploadSoundPack.isPending}
            className="ctl-btn ctl-sm shrink-0"
          >
            <Upload className="h-[12px] w-[12px]" />
            {uploadSoundPack.isPending ? '上传中…' : '上传'}
          </button>
        </SettingRow>
        {soundPacks.length > 0 && (
          <div>
            {soundPacks.map(p => (
              <div key={p.name} className="flex items-center justify-between gap-2 py-1.5 pl-5 border-b border-border/60">
                <span className="min-w-0 truncate text-[11px] text-foreground">
                  {p.name}
                  <span className="text-muted ml-1.5 font-mono text-[10px]">{p.size >= 1024 * 1024 ? `${(p.size / 1024 / 1024).toFixed(1)}MB` : `${Math.max(1, Math.round(p.size / 1024))}KB`}</span>
                </span>
                <div className="flex shrink-0 items-center gap-1.5">
                  <button
                    onClick={() => previewSound(CUSTOM_SOUND_PREFIX + p.name)}
                    className="ctl-btn ctl-sm"
                  >
                    试听
                  </button>
                  <button
                    onClick={() => deleteSoundPack.mutate(p.name)}
                    disabled={deleteSoundPack.isPending && deleteSoundPack.variables === p.name}
                    className="ctl-btn ctl-sm"
                  >
                    {deleteSoundPack.isPending && deleteSoundPack.variables === p.name ? '删除中' : '删除'}
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
        </div>
      </section>

      <section className="mt-10">
        <SectionHead icon={Volume2} title="语音播报" className="mb-4" />

        <div className="rowset">
          <ToggleRow
            label="监控告警语音播报"
            desc="收到告警时用中文语音播报内容 (需浏览器支持, 默认关闭)"
            checked={voiceEnabled}
            disabled={!toastEnabled}
            onChange={(v) => {
              setUiPref('voice_broadcast_enabled', v ? '1' : '0')
              setVoiceEnabled(v)
              if (v) { activateVoice(); previewVoice() }   // 开启即激活 + 试听一句
            }}
          />

        <SettingRow label="语音音色" desc={voices.length === 0 ? '未检测到中文语音, 将用系统默认' : '默认优先 Google 中国大陆 (音质最佳)'}>
          <select
            value={voiceConfigured}
            disabled={!toastEnabled || !voiceEnabled}
            onChange={(e) => {
              const v = e.target.value
              if (v) {
                // 手选某一语音包
                setUiPref('voice_broadcast_voice', v)
                setVoiceConfigured(v)
              } else {
                // 选"默认偏好"(固定空值): 清空手选, 走 Google 中国大陆偏好
                setUiPref('voice_broadcast_voice', null)
                setVoiceConfigured('')
              }
            }}
            className="ctl ctl-sm ctl-select w-32 shrink-0"
          >
            <option value="">默认偏好</option>
            {voices.map(v => (
              <option key={v.voiceURI} value={v.voiceURI}>{v.name}</option>
            ))}
          </select>
          <button
            onClick={() => previewVoice()}
            disabled={!toastEnabled || !voiceEnabled}
            className="ctl-btn ctl-sm"
          >
            试听
          </button>
        </SettingRow>

        <SettingRow label="语速" desc="0.5 慢 — 2.0 快">
          <input
            type="range" min={0.5} max={2} step={0.1} value={voiceRate}
            disabled={!toastEnabled || !voiceEnabled}
            onChange={(e) => {
              const v = parseFloat(e.target.value)
              setUiPref('voice_broadcast_rate', String(v))
              setVoiceRate(v)
            }}
            className="w-32 disabled:opacity-50"
          />
          <span className="font-mono text-xs tabular-nums text-muted w-8 text-right">{voiceRate.toFixed(1)}</span>
        </SettingRow>
        </div>
      </section>

      <section className="mt-10">
        <SectionHead icon={ExternalLink} title="个股详情外链" className="mb-4" />

        <div className="rowset">
          <div className="r">
            <div className="lab">
              <b>详情页地址模板</b>
              <small className="truncate">{"支持 {code} {market} {symbol} · 留空关闭外链"}</small>
            </div>
            <div className="ctl">
              <input
                value={extTpl}
                onChange={(e) => {
                  setExtTpl(e.target.value)
                  saveStockExternalTemplate(e.target.value)
                }}
                placeholder="https://..."
                spellCheck={false}
                className="ctl ctl-sm ctl-input min-w-0 w-[24rem] max-w-full px-1.5 font-mono focus:border-accent bg-base"
              />
            </div>
          </div>
        </div>
      </section>

      <section className="mt-10">
        <SectionHead icon={Layers} title="批量请求" className="mb-4" />

        <p className="text-[11px] leading-relaxed text-muted mb-3">
          自选 / 选股列表的 K 线按这里的数量分批请求，单批越大请求越少、速度越快，
          但单次内存峰值也越高。改完立即生效，无需重启。
        </p>

        <div className="rowset">
          <BatchSymbolsRow
            label="日K批量上限"
            desc="每只约 12 根 K 线，成本较低"
            min={DAILY_BATCH_SYMBOLS_MIN}
            max={DAILY_BATCH_SYMBOLS_MAX}
            value={prefs?.daily_batch_symbols ?? 400}
            saving={saveDailyBatch.isPending}
            onSave={(size) => saveDailyBatch.mutate(size)}
            warnAt={2000}
            warnText="超过 2000 只时，多标签页或分时同时刷新会叠加内存峰值，可能触发浏览器卡顿或后端内存告警。"
          />
          <BatchSymbolsRow
            label="分时批量上限"
            desc="每只约 240 根 K 线，内存约为日K的 20 倍"
            min={MINUTE_BATCH_SYMBOLS_MIN}
            max={MINUTE_BATCH_SYMBOLS_MAX}
            value={prefs?.minute_batch_symbols ?? 400}
            saving={saveMinuteBatch.isPending}
            onSave={(size) => saveMinuteBatch.mutate(size)}
            warnAt={800}
            warnText="分时数据量是日K的 20 倍：超过 800 只时单次响应可达数十 MB，建议保持默认或更低。"
          />
        </div>
      </section>

      <section className="mt-10">
        <SectionHead icon={MemoryStick} title="性能与内存" className="mb-4" />

        <p className="text-[11px] leading-relaxed text-muted mb-3">
          回测 / 稳健优化 / 因子挖掘在独立进程运行，内存超过上限会被中止并提示
          （避免把整机拖入卡顿）。保存后对新发起的任务生效，无需重启。
        </p>

        <div className="rowset">
          <BatchSymbolsRow
            label="回测内存上限"
            desc="常驻+swap 计入 · 默认 6 · 0 = 不限制"
            min={BACKTEST_RSS_LIMIT_GIB_MIN}
            max={BACKTEST_RSS_LIMIT_GIB_MAX}
            value={prefs?.backtest_worker_rss_limit_gib ?? 6}
            saving={saveBacktestRssLimit.isPending}
            onSave={(gib) => saveBacktestRssLimit.mutate(gib)}
            warnAt={16}
            warnText="上限超过物理内存时会触发系统交换（swap），回测速度反而断崖式下降；内存不足时优先缩小回测时间范围/标的数量。"
            unit="GiB"
            rangeUnit="GiB"
          />
        </div>
      </section>

      <section className="mt-10">
        <SectionHead icon={Trash2} title="缓存" className="mb-4" />

        <div className="rowset">
          <div className="r">
            <div className="lab">
              <b>刷新前端缓存</b>
              <small>
                清除页面缓存并强制重新加载 (不影响个人配置和本地股票数据)
              </small>
            </div>
            <div className="ctl">
              <button
                onClick={handleClearCache}
                disabled={clearing}
                className="ctl-btn ctl-sm"
              >
                {clearing ? (
                  <RefreshCw className="h-[12px] w-[12px] animate-spin" />
                ) : (
                  <RefreshCw className="h-[12px] w-[12px]" />
                )}
                {clearing ? '清理中…' : '清理并刷新'}
              </button>
            </div>
          </div>
        </div>
      </section>

      <section className="mt-10">
        <SectionHead icon={ZoomIn} title="界面" className="mb-4" />

        <div className="rowset">
          <div className="r">
            <div className="lab">
              <b>界面缩放</b>
              <small>
                整个界面等比缩放, 立即生效并记忆 (80%–150%)
              </small>
            </div>
            <div className="ctl">
            <div className="flex shrink-0 items-center gap-2">
            {pageZoom !== 1 && (
              <button
                onClick={() => setPageZoomState(setPageZoom(1))}
                className="ctl-btn ctl-sm"
              >
                重置
              </button>
            )}
            <button
              onClick={() => changeZoom(-ZOOM_STEP)}
              disabled={pageZoom <= ZOOM_MIN}
              aria-label="缩小界面"
              className="ctl ctl-md ctl-ghost inline-flex w-[28px] items-center justify-center px-2.5 disabled:opacity-40 disabled:cursor-not-allowed bg-elevated"
            >
              <Minus className="h-3.5 w-3.5" />
            </button>
            <span className="font-mono text-xs text-secondary w-11 text-center select-none">
              {Math.round(pageZoom * 100)}%
            </span>
            <button
              onClick={() => changeZoom(ZOOM_STEP)}
              disabled={pageZoom >= ZOOM_MAX}
              aria-label="放大界面"
              className="ctl ctl-md ctl-ghost inline-flex w-[28px] items-center justify-center px-0 disabled:opacity-40 disabled:cursor-not-allowed"
            >
              <Plus className="h-3.5 w-3.5" />
            </button>
          </div>
            </div>
          </div>
        </div>
        <ExtensionSlot name="settings.system.section" context={{}} compact />
      </section>
    </>
  )
}

// ===== ToggleRow =====

function BatchSymbolsRow({
  label,
  desc,
  value,
  min,
  max,
  saving,
  onSave,
  warnAt,
  warnText,
  unit = '只/批',
  rangeUnit = '只',
}: {
  label: string
  desc: string
  value: number
  min: number
  max: number
  saving: boolean
  onSave: (size: number) => void
  warnAt: number
  warnText: string
  /** 值药丸的单位后缀; 默认「只/批」, 回测内存等场景传 'GiB' */
  unit?: string
  /** 范围提示「可设 min–max …」的单位后缀 */
  rangeUnit?: string
}) {
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(String(value))
  const [hint, setHint] = useState<string | null>(null)

  useEffect(() => {
    if (!editing) setDraft(String(value))
  }, [value, editing])

  function commit() {
    const raw = Number.parseInt(draft, 10)
    if (!Number.isFinite(raw)) {
      setHint(`请输入 ${min}–${max} 之间的整数`)
      return
    }
    if (raw < min) { setHint(`已按最小值 ${min} 保存`); onSave(min); setEditing(false); return }
    if (raw > max) { setHint(`已按上限 ${max} 保存`); onSave(max); setEditing(false); return }
    setHint(null)
    onSave(raw)
    setEditing(false)
  }

  const overWarn = (Number.parseInt(draft, 10) || 0) >= warnAt

  return (
    <div className="py-2">
      <div className="flex items-center justify-between gap-4">
        <div className="min-w-0">
          <div className="text-sm text-foreground">{label}</div>
          <div className="text-[11px] text-muted">{desc} · 可设 {min}–{max} {rangeUnit}</div>
        </div>
        {editing ? (
          <div className="flex shrink-0 items-center gap-1.5">
            <input
              type="number"
              value={draft}
              min={min}
              max={max}
              autoFocus
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') commit()
                if (e.key === 'Escape') { setEditing(false); setHint(null) }
              }}
              className="ctl ctl-md ctl-input w-24 px-2.5 bg-base text-right font-mono tabular-nums focus:border-accent/50"
            />
            <button
              onClick={commit}
              disabled={saving}
              className="ctl ctl-md ctl-btn soft px-2.5 bg-accent/15 hover:bg-accent/25 disabled:opacity-50"
            >
              {saving ? '…' : '保存'}
            </button>
            <button
              onClick={() => { setEditing(false); setHint(null) }}
              className="ctl ctl-md ctl-ghost px-2.5 hover:text-foreground bg-elevated"
            >
              取消
            </button>
          </div>
        ) : (
          <button
            onClick={() => setEditing(true)}
            className="ctl ctl-sm ctl-btn shrink-0 px-1.5 bg-surface font-mono tabular-nums hover:border-accent/50"
            title="点击修改"
          >
            {value} {unit}
          </button>
        )}
      </div>
      {hint && <div className="mt-1.5 text-[10px] text-warning">{hint}</div>}
      {overWarn && editing && (
        <div className="mt-2 rounded-btn border border-warning/20 bg-warning/10 px-3 py-1.5">
          <span className="text-[10px] leading-relaxed text-warning">{warnText}</span>
        </div>
      )}
    </div>
  )
}


function SettingRow({ label, desc, children }: { label: string; desc?: string; children: React.ReactNode }) {
  return (
    <div className="r">
      <div className="lab">
        <b>{label}</b>
        {desc && <small>{desc}</small>}
      </div>
      <div className="ctl">{children}</div>
    </div>
  )
}

function ToggleRow({
  label,
  desc,
  checked,
  disabled,
  onChange,
}: {
  label: string
  desc: string
  checked: boolean
  disabled?: boolean
  onChange: (v: boolean) => void
}) {
  return (
    <SettingRow label={label} desc={desc}>
      <Switch checked={checked} onChange={onChange} disabled={disabled} />
    </SettingRow>
  )
}

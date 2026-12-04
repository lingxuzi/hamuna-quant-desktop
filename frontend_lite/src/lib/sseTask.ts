import { useSyncExternalStore } from 'react'

/**
 * SSE 任务 store 工厂。回测 / 稳健优化 / 滚动检验三条流的事件协议完全同构
 * （progress → done / error，可选 job 回吐 job_key），只有 URL、取消体、
 * 重连键不同 —— 抄三份等于三个地方同时改。
 *
 * 三条不变量：
 *  1. 断开连接 ≠ 取消任务。关掉 EventSource 后端还在算，靠 POST cancel 真停。
 *  2. job_key 未到手时点「停止」不能静默丢弃：保持连接等 job 事件补发 cancel，
 *     5 秒仍没等到才放弃（否则刷新会重连到一个用户以为已取消的任务）。
 *  3. 4xx 必须显式展示。EventSource 对 4xx 只触发无 data 的 onerror，会被当成
 *     「连接中断」白白重试 5 次；先 fetch 探一次把后端 detail 直接抛给用户。
 */

export interface SseTask<P, R> {
  id: number
  isPending: boolean
  /** 连接断了正在有界重连中，UI 要显示「重连中」而不是假装还在跑 */
  reconnecting: boolean
  result: R | null
  progress: P | null
  error: string | null
}

export interface SseTaskOptions {
  /** localStorage 键：存本次请求的 query string，刷新后据此重连 */
  reconnectKey: string
  /** localStorage 键：存后端回吐的 job_key（单策略回测流不吐，留空键名即可） */
  jobKeyKey: string
  /** 出错时兜底文案里的任务名 */
  label: string
  cancelPath: string
  /** 构造 cancel 请求体。单策略流用 qs，优化/前推用 job_key */
  cancelBody: (qs: string, jobKey: string | null) => Record<string, unknown>
  /** true 时停止要等 job_key 到手（优化/前推）；false 时有 qs 就能取消 */
  needsJobKey: boolean
}

const MAX_RECONNECT = 5

export function createSseTask<P, R>(opts: SseTaskOptions) {
  let current: SseTask<P, R> | null = null
  const listeners = new Set<() => void>()
  let seq = 0
  let es: EventSource | null = null
  let jobKey: string | null = null
  let cancelRequested = false

  const emit = () => listeners.forEach((fn) => fn())
  const subscribe = (fn: () => void) => {
    listeners.add(fn)
    return () => {
      listeners.delete(fn)
    }
  }

  /** 终态：清重连键，否则刷新会重连到一个已结束/已取消的任务 */
  function finish() {
    localStorage.removeItem(opts.reconnectKey)
    localStorage.removeItem(opts.jobKeyKey)
  }

  function postCancel(qs: string) {
    const key = jobKey ?? localStorage.getItem(opts.jobKeyKey)
    void fetch(opts.cancelPath, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(opts.cancelBody(qs, key)),
    }).catch(() => {})
  }

  function close() {
    if (es) {
      es.close()
      es = null
    }
    jobKey = null
  }

  async function connect(url: string, id: number) {
    if (es) {
      es.close()
      es = null
    }

    // 预检：4xx 时 EventSource 只会无 data 地 onerror，后端 detail 就丢了
    try {
      const probe = await fetch(url, { headers: { Accept: 'text/event-stream' } })
      if (!probe.ok) {
        let message = `${opts.label}请求失败（${probe.status}）`
        try {
          message = (await probe.json())?.detail ?? message
        } catch {
          /* 非 JSON 错误体 */
        }
        await probe.body?.cancel().catch(() => {})
        if (current?.id === id) {
          current = { ...current, isPending: false, reconnecting: false, error: message }
          emit()
          finish()
        }
        return
      }
      await probe.body?.cancel().catch(() => {})
    } catch {
      /* 网络层异常交给下面 EventSource 的重连逻辑 */
    }

    if (current?.id !== id) return

    const src = new EventSource(url)
    es = src
    let attempts = 0

    src.addEventListener('job', (e: MessageEvent) => {
      attempts = 0
      try {
        const key = JSON.parse(e.data)?.key
        if (!key) return
        jobKey = key
        localStorage.setItem(opts.jobKeyKey, key)
        // 竞态：用户在 job 到达前就点了停止
        if (cancelRequested) {
          postCancel(localStorage.getItem(opts.reconnectKey) ?? '')
          src.close()
          if (es === src) es = null
          jobKey = null
          finish()
        }
      } catch {
        /* ignore */
      }
    })

    src.addEventListener('progress', (e: MessageEvent) => {
      if (current?.id !== id) return
      attempts = 0
      try {
        current = { ...current, progress: JSON.parse(e.data) as P, reconnecting: false }
        emit()
      } catch {
        /* ignore */
      }
    })

    src.addEventListener('done', (e: MessageEvent) => {
      if (current?.id !== id) return
      try {
        current = {
          ...current,
          isPending: false,
          reconnecting: false,
          result: JSON.parse(e.data) as R,
          error: null,
        }
      } catch {
        current = { ...current, isPending: false, reconnecting: false, error: '结果解析失败' }
      }
      emit()
      src.close()
      if (es === src) es = null
      jobKey = null
      finish()
    })

    src.addEventListener('error', (e: MessageEvent) => {
      if (current?.id !== id) return
      // 有 data = 后端主动推的错误/取消；无 data = 连接断开
      if (e.data) {
        try {
          const msg = JSON.parse(e.data)?.message ?? `${opts.label}出错`
          current = { ...current, isPending: false, reconnecting: false, error: msg }
        } catch {
          current = { ...current, isPending: false, reconnecting: false, error: `${opts.label}出错` }
        }
        emit()
        src.close()
        if (es === src) es = null
        jobKey = null
        finish()
        return
      }
      attempts += 1
      if (attempts > MAX_RECONNECT) {
        src.close()
        if (es === src) es = null
        finish()
        current = { ...current, isPending: false, reconnecting: false, error: '连接中断，请重试' }
        emit()
        return
      }
      current = { ...current, reconnecting: true }
      emit()
    })
  }

  function start(url: string, qs: string) {
    cancelRequested = false
    jobKey = null
    const id = ++seq
    current = { id, isPending: true, reconnecting: false, result: null, progress: null, error: null }
    emit()
    localStorage.setItem(opts.reconnectKey, qs)
    void connect(url, id)
  }

  function stop() {
    cancelRequested = true
    const qs = localStorage.getItem(opts.reconnectKey) ?? ''
    if (!opts.needsJobKey) {
      if (qs) postCancel(qs)
      close()
      finish()
    } else if (qs) {
      // job_key 可能还没到：先试着发（内部会读 localStorage 里的 key），
      // 没到就让 job 事件到达时补发，5 秒后彻底放弃
      postCancel(qs)
      const src = es
      if (src) {
        window.setTimeout(() => {
          if (src === es) {
            src.close()
            es = null
            jobKey = null
            finish()
          }
        }, 5000)
      }
    }
    if (current?.isPending) {
      current = { ...current, isPending: false, reconnecting: false, error: '已取消' }
      emit()
    }
  }

  function clear() {
    current = null
    emit()
  }

  function tryReconnect(buildUrl: (qs: string) => string): boolean {
    const qs = localStorage.getItem(opts.reconnectKey)
    if (!qs) return false
    const id = ++seq
    current = { id, isPending: true, reconnecting: false, result: null, progress: null, error: null }
    emit()
    void connect(buildUrl(qs), id)
    return true
  }

  const useTask = (): SseTask<P, R> | null =>
    useSyncExternalStore(
      subscribe,
      () => current,
      () => null,
    )

  return { start, stop, clear, tryReconnect, useTask, get current() { return current } }
}

/** 统一的 query 构建：null / undefined / 空串都不进 URL，否则后端会收到 start="" */
export function buildQuery(params: Record<string, string | number | boolean | undefined | null>): string {
  const sp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v != null && v !== '') sp.set(k, String(v))
  }
  return sp.toString()
}

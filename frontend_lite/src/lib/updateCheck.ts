/**
 * 应用更新检查 — 与完整版同一套行为，但代码只写 lite 用得到的部分。
 *
 * 为什么不直接 import 完整版的 updateCheck.ts：两个前端是独立 pnpm workspace
 * （各自的 pnpm-workspace.yaml 把 '.' 声明为根），lite 的 tsconfig 只映射
 * `@/*` 到自己的 src。跨包引用会把 v2 的 api.ts / useSharedQueries 整条依赖链
 * 拖进 lite 包 —— 那是 lite 明确要裁掉的东西。
 *
 * 与完整版唯一的契约差异：清单地址指向 lite 自己的 latest-lite.json。
 * 两套安装包文件名不同（HQuantLite-Setup-x64-*），共用一份清单会让 lite 用户
 * 下到完整版安装包，装上就变成另一个应用。
 */
import { useQuery } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { channelFor, compareVersion } from '@/lib/updateVersion'

export { compareVersion }

/**
 * 更新清单地址。构建时由 VITE_UPDATE_MANIFEST_URL 注入（R2 公开桶 / 自定义域）；
 * 未注入（空，或流水线变量缺失时拼出的相对路径）→ 整体停用，不发任何请求。
 */
const manifestRaw = (import.meta.env.VITE_UPDATE_MANIFEST_URL ?? '').trim()
const MANIFEST_URL = /^https?:\/\//i.test(manifestRaw) ? manifestRaw : ''
export const RELEASES_URL = (import.meta.env.VITE_DOWNLOAD_PAGE_URL ?? '').trim()
const CACHE_KEY = 'update_check_cache_lite'
const CACHE_TTL_MS = 24 * 60 * 60 * 1000
const HOURLY_MS = 60 * 60 * 1000

export interface UpdateInfo {
  latest: string
  /** 安装包直链（清单 channels 里本平台那条；取不到时为空） */
  downloadUrl: string
  size: number
  sha256: string
  /** 更新内容（清单 notes，每条一行） */
  notes: string[]
  /** Release 页 —— 仅兜底 */
  url: string
}

/** 本平台的渠道名，与 release.yml 的 lite 清单 channels 对应 */
function currentChannel(): string {
  return channelFor(
    (navigator as Navigator & { userAgentData?: { platform?: string } }).userAgentData?.platform ||
      navigator.platform ||
      navigator.userAgent ||
      '',
  )
}

/** 拉清单。失败抛错，由 react-query 的 retry 兜一次网络抖动。 */
async function fetchLatest(): Promise<UpdateInfo> {
  const r = await fetch(MANIFEST_URL, { cache: 'no-store' })
  if (!r.ok) throw new Error(`manifest http ${r.status}`)
  const manifest = await r.json()
  const latest = String(manifest.version ?? manifest.tag ?? '').trim()
  if (!latest) throw new Error('no release info')
  type Channel = { url?: string; size?: number; sha256?: string }
  const channels = (manifest.channels ?? {}) as Record<string, Channel>
  const ch = channels[currentChannel()] ?? Object.values(channels)[0]
  const notes = Array.isArray(manifest.notes)
    ? manifest.notes.map((n: unknown) => String(n).trim()).filter(Boolean)
    : []
  return {
    latest,
    downloadUrl: String(ch?.url ?? ''),
    size: Number(ch?.size ?? 0) || 0,
    sha256: String(ch?.sha256 ?? ''),
    notes,
    url: String(manifest.notes_url ?? '') || RELEASES_URL,
  }
}

interface CacheBlob extends UpdateInfo {
  current: string
  checkedAt: number
}

function readCache(): CacheBlob | null {
  try {
    const raw = localStorage.getItem(CACHE_KEY)
    if (!raw) return null
    const v = JSON.parse(raw) as Partial<CacheBlob>
    if (typeof v.current !== 'string' || typeof v.latest !== 'string') return null
    if (typeof v.checkedAt !== 'number') return null
    return { ...v, notes: Array.isArray(v.notes) ? v.notes : [] } as CacheBlob
  } catch {
    return null
  }
}

function writeCache(blob: CacheBlob): void {
  try {
    localStorage.setItem(CACHE_KEY, JSON.stringify(blob))
  } catch {
    // 隐私模式/存储满: 只影响下次启动多一次请求，可忽略
  }
}

/**
 * 更新状态。
 *
 * 版本号取 /health.version：它由后端 __version__ 决定，与安装包版本同源
 * （打包前 release.yml 把 frontend_v2/package.json 的版本写进 _FALLBACK_VERSION）。
 * 不用前端 import 常量 —— 换版本时那两处必然漂移；/health 是免鉴权端点，
 * 登录页、断网状态下也能拿到。
 */
export function useUpdateCheck(): {
  status: 'idle' | 'checking' | 'latest' | 'found' | 'error'
  info: UpdateInfo | null
  /** 当前版本（来自 /health），供弹窗显示「当前 x.x.x」 */
  current: string
} {
  const { data: health } = useQuery({
    queryKey: ['health'],
    queryFn: api.health,
    staleTime: Infinity,
  })
  const current = (health?.version ?? '').trim()

  const query = useQuery({
    queryKey: ['updateCheck', current],
    // 版本号就绪且装配了清单地址才开始请求
    enabled: Boolean(current) && Boolean(MANIFEST_URL),
    // 24h 内同一版本直接用缓存，不重复请求
    staleTime: CACHE_TTL_MS,
    // 使用期间每小时复检一次，新版本发布后最长 1 小时亮 NEW
    refetchInterval: HOURLY_MS,
    retry: 1,
    queryFn: async () => {
      const c = readCache()
      if (c && c.current === current && Date.now() - c.checkedAt < CACHE_TTL_MS) return c
      const info = await fetchLatest()
      writeCache({ current, ...info, checkedAt: Date.now() })
      return info
    },
  })

  const info = query.data ?? null
  const status: 'idle' | 'checking' | 'latest' | 'found' | 'error' =
    !current || !MANIFEST_URL
      ? 'idle'
      : query.isError
        ? 'error'
        : query.isPending
          ? 'checking'
          : info && compareVersion(current, info.latest) < 0
            ? 'found'
            : 'latest'
  return { status, info, current }
}

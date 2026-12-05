import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import type { CSSProperties } from 'react'
import { api } from '../lib/api'

const DISMISS_KEY = 'component_setup_dismissed'

/**
 * 首次启动的运行组件下载弹窗。
 *
 * 安装包不再内置组网二进制（约 25MB 的无签名 PE + 驱动，是杀软误报主因），
 * 桌面版首次启动组件缺失 → 弹「准备必要文件」，后台下载，装完弹窗自动消失，
 * 后端随即自动建网。浏览器/Docker 部署 component_required=false，永不出现。
 *
 * 用户要求界面文字不出现组件名，文案统一说「运行组件 / 必要文件」。
 * 视觉与 SyncDialog 同口径（.sync-mask / .track），不用 Tailwind。
 */
export function ComponentSetupDialog() {
  const qc = useQueryClient()
  const { data: mesh } = useQuery({
    queryKey: ['meshStatus'],
    queryFn: api.meshStatus,
    staleTime: 10_000,
    // 下载中 1s 刷新进度；空闲时 15s 检查一次
    refetchInterval: (q) => (q.state.data?.downloading ? 1_000 : 15_000),
    retry: 0,
  })

  const install = useMutation({
    mutationFn: () => api.meshComponentInstall(),
    onSuccess: () => qc.invalidateQueries({ queryKey: ['meshStatus'] }),
  })

  // 关掉后本次启动不再弹（轮询会立刻重开变成死循环；TopBar 每页重挂载，
  // useState 记不住 → 用 sessionStorage，关掉应用后自动清空，下次启动再提示）。
  const [dismissed, setDismissed] = useState(() => {
    try { return sessionStorage.getItem(DISMISS_KEY) === '1' } catch { return false }
  })
  const downloading = mesh?.downloading ?? false
  const needed = !!mesh?.component_required && !mesh?.component_installed
  const progress = mesh?.progress ?? 0
  if (!needed || dismissed) return null

  const dismiss = () => {
    setDismissed(true)
    try { sessionStorage.setItem(DISMISS_KEY, '1') } catch { /* 隐私模式 */ }
  }

  return (
    <div className="sync-mask" role="dialog" aria-modal="true" aria-labelledby="comp-title">
      <div className="sync-card enter">
        <div className="sync-head">
          <b id="comp-title">{downloading ? '正在准备必要文件' : '需要下载必要文件'}</b>
          {downloading && <span className="num pct">{progress}%</span>}
        </div>

        {downloading ? (
          <div
            className="track running"
            style={{ '--w': `${Math.max(3, progress)}%` } as CSSProperties}
          >
            <i />
          </div>
        ) : (
          <div className="sync-msg">
            连接数据服务前需先下载必要文件，仅首次使用需要。
          </div>
        )}

        {!downloading && mesh?.download_error && (
          <div className="sync-msg" style={{ color: 'var(--err)' }}>
            {mesh.download_error}
          </div>
        )}

        <div className="sync-foot">
          {!downloading && (
            <button className="btn sm" onClick={dismiss}>
              以后再说
            </button>
          )}
          <div className="spacer" />
          {!downloading && (
            <button
              className="btn primary sm"
              disabled={install.isPending}
              onClick={() => install.mutate()}
            >
              {install.isPending ? '正在开始…' : mesh?.download_error ? '重试下载' : '下载'}
            </button>
          )}
        </div>
      </div>
    </div>
  )
}

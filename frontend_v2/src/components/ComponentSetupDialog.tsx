import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { Modal } from '@/components/Modal'

const DISMISS_KEY = 'component_setup_dismissed'

/**
 * 首次启动的运行组件下载弹窗。
 *
 * 安装包不再内置组网二进制 (约 25MB 的无签名 PE + 驱动, 是杀软误报主因),
 * 桌面版首次启动时组件缺失 → 弹「准备必要文件」, 后台下载 + 校验 + 安装,
 * 装完弹窗自动消失 (needed 变 false), 后端随即自动建网。
 * 浏览器/Docker 部署 component_required=false, 永不出现。
 *
 * 用户要求界面文字不出现组件名, 文案统一说「运行组件 / 必要文件」。
 */
export function ComponentSetupDialog() {
  const qc = useQueryClient()
  const { data: mesh } = useQuery({
    queryKey: QK.meshStatus,
    queryFn: api.meshStatus,
    staleTime: 10_000,
    // 下载中 1s 刷新进度; 空闲时 15s 检查一次
    refetchInterval: (q) => (q.state.data?.downloading ? 1_000 : 15_000),
    retry: 0,
  })

  const install = useMutation({
    mutationFn: () => api.meshComponentInstall(),
    onSuccess: () => qc.invalidateQueries({ queryKey: QK.meshStatus }),
  })

  // 关掉后本次启动不再弹 (状态每 15s 轮询, 无记忆会立刻重开变成死循环;
  // 壳层若随路由重挂载 useState 也记不住 → sessionStorage, 关应用自动清空)。
  // 设置页仍可手动下载, 下次启动也会再提示。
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
    <Modal
      onClose={dismiss}
      closable={!downloading}
      closeOnBackdrop={!downloading}
      labelledBy="component-setup-title"
      panelClassName="w-[90vw] max-w-[420px] rounded-card border border-border bg-base p-6"
    >
      <h3 id="component-setup-title" className="text-sm font-medium text-foreground">
        {downloading ? '正在准备必要文件' : '需要下载必要文件'}
      </h3>
      <p className="mt-1 text-xs text-muted">
        连接数据服务前需先下载必要文件，仅首次使用需要。
      </p>

      {downloading ? (
        <div className="mt-5">
          <div className="h-1.5 overflow-hidden rounded-full bg-elevated">
            <div
              className="h-full rounded-full bg-accent transition-[width] duration-300"
              style={{ width: `${Math.max(3, progress)}%` }}
            />
          </div>
          <p className="mt-2 text-right text-xs tabular-nums text-muted">{progress}%</p>
        </div>
      ) : (
        <>
          {mesh?.download_error && (
            <p className="mt-4 break-words text-xs text-danger">{mesh.download_error}</p>
          )}
          <div className="mt-6 flex items-center justify-end gap-2">
            <button
              onClick={() => install.mutate()}
              disabled={install.isPending}
              className="ctl ctl-md ctl-btn pri px-2.5 disabled:opacity-50"
            >
              {install.isPending ? '正在开始…' : mesh?.download_error ? '重试下载' : '下载'}
            </button>
          </div>
        </>
      )}
    </Modal>
  )
}

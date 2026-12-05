import { useEffect, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api } from '@/lib/api'
import { QK } from '@/lib/queryKeys'
import { Modal } from '@/components/Modal'

type MeshStatus = Awaited<ReturnType<typeof api.meshStatus>>

/**
 * 本次启动内是否已被用户跳过。
 *
 * 刻意用进程内变量而不是 sessionStorage: 桌面版用 pywebview 的持久 profile
 * (data/webview), 固定端口下 sessionStorage 可能跨启动残留 —— 那会让「上次
 * 点过稍后再说」变成永久跳过, 覆盖安装后也不再检查组件。
 */
let dismissedThisLaunch = false

export function componentSetupNeeded(mesh: MeshStatus | undefined): boolean {
  if (!mesh?.component_required) return false
  return !mesh.component_installed || !mesh.core_present
}

/**
 * 启动前的组件预检 —— 必须早于登录。
 *
 * 登录成功后立刻开始同步数据, 那时才发现缺运行组件已经太晚 (同步会一路超时)。
 * 失败/接口不可达一律按「不需要」处理: 宁可漏拦一次, 也不能把用户锁在启动页。
 */
export async function preflightComponentSetup(): Promise<boolean> {
  if (dismissedThisLaunch) return false
  try {
    return componentSetupNeeded(await api.meshStatus())
  } catch {
    return false
  }
}

/** 组件状态 + 下载动作, 弹窗与启动页共用一份。 */
function useComponentSetup() {
  const qc = useQueryClient()
  const { data: mesh, isPending, isError } = useQuery({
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
  return {
    mesh,
    install,
    /** 状态查询还没出结果 —— 启动页据此等待, 不能当成「不需要」直接放行 */
    pending: isPending,
    /** 查询失败 (非桌面版/旧后端/网络异常) —— 一律放行 */
    failed: isError,
    needed: componentSetupNeeded(mesh),
    downloading: mesh?.downloading ?? false,
    progress: mesh?.progress ?? 0,
    error: mesh?.download_error || '',
  }
}

function dismiss() {
  dismissedThisLaunch = true
}

function Progress({ progress }: { progress: number }) {
  return (
    <div className="mt-5">
      <div className="h-1.5 overflow-hidden rounded-full bg-elevated">
        <div
          className="h-full rounded-full bg-accent transition-[width] duration-300"
          style={{ width: `${Math.max(3, progress)}%` }}
        />
      </div>
      <p className="mt-2 text-right text-xs tabular-nums text-muted">{progress}%</p>
    </div>
  )
}

function DownloadButton({ setup }: { setup: ReturnType<typeof useComponentSetup> }) {
  const { install, error } = setup
  return (
    <button
      onClick={() => install.mutate()}
      disabled={install.isPending}
      className="ctl ctl-md ctl-btn pri px-2.5 disabled:opacity-50"
    >
      {install.isPending ? '正在开始…' : error ? '重试下载' : '下载'}
    </button>
  )
}

/**
 * 启动前的阻塞页 —— 在渲染路由之前挡一次。
 *
 * 与弹窗同一套状态, 区别是不允许直接关掉 (只能「稍后再说」, 之后同步会被门禁拦下
 * 并给出原因), 因为登录后马上要同步数据。
 */
export function ComponentSetupGate({ onReady }: { onReady: () => void }) {
  const setup = useComponentSetup()
  const { pending, failed, needed, downloading, progress, error } = setup
  // 只在第一次变为就绪时通知, 避免轮询把父层反复重挂载
  const readyRef = useRef(false)

  useEffect(() => {
    if (pending || (needed && !failed) || readyRef.current) return
    readyRef.current = true
    onReady()
  }, [pending, needed, failed, onReady])

  const skip = () => {
    dismiss()
    onReady()
  }

  // 状态未知时什么都不显示: 放行由上面的 effect 负责, 这里只避免闪一下「需要下载」
  if (pending || failed || !needed) return null

  return (
    <div className="flex min-h-screen items-center justify-center bg-base px-6">
      <div className="w-full max-w-[420px] rounded-card border border-border bg-base p-6">
        <h3 className="text-sm font-medium text-foreground">
          {downloading ? '正在准备必要文件' : '需要下载必要文件'}
        </h3>
        <p className="mt-1 text-xs text-muted">
          连接数据服务前需先下载必要文件，仅首次使用需要。
        </p>

        {downloading ? (
          <Progress progress={progress} />
        ) : (
          <>
            {error && <p className="mt-4 break-words text-xs text-danger">{error}</p>}
            <div className="mt-6 flex items-center justify-between gap-2">
              <button onClick={skip} className="ctl ctl-md ctl-btn px-2.5 text-muted">
                稍后再说
              </button>
              <DownloadButton setup={setup} />
            </div>
          </>
        )}
      </div>
    </div>
  )
}

/**
 * 登录后的运行组件下载弹窗。
 *
 * 安装包不再内置组网二进制 (约 25MB 的无签名 PE + 驱动, 是杀软误报主因),
 * 桌面版首次启动时组件缺失 → 弹「准备必要文件」, 后台下载 + 校验 + 安装,
 * 装完弹窗自动消失 (needed 变 false), 后端随即自动建网。
 * 浏览器/Docker 部署 component_required=false, 永不出现。
 *
 * 用户要求界面文字不出现组件名, 文案统一说「运行组件 / 必要文件」。
 */
export function ComponentSetupDialog() {
  const setup = useComponentSetup()
  const { needed, downloading, progress, error } = setup

  // 关掉后本次启动不再弹 (状态每 15s 轮询, 无记忆会立刻重开变成死循环)。
  // 设置页仍可手动下载, 下次启动会重新检查。
  const [dismissed, setDismissed] = useState(dismissedThisLaunch)
  if (!needed || dismissed) return null

  const close = () => {
    setDismissed(true)
    dismiss()
  }

  return (
    <Modal
      onClose={close}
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
        <Progress progress={progress} />
      ) : (
        <>
          {error && <p className="mt-4 break-words text-xs text-danger">{error}</p>}
          <div className="mt-6 flex items-center justify-end gap-2">
            <DownloadButton setup={setup} />
          </div>
        </>
      )}
    </Modal>
  )
}

import { useEffect, useState } from 'react'
import { Modal } from '@/components/Modal'
import type { UpdateInfo } from '@/lib/updateCheck'
import { canAutoInstall, installUpdate, waitForBridge } from '@/lib/updateInstall'

/**
 * 发现新版本时在应用内展示更新内容并直接更新。
 *
 * 桌面版: 点「立即更新」→ 应用内下载校验 → 自动退出 → 静默安装 → 自动重启。
 * 浏览器版: 没有桌面桥，退回普通下载链接。
 *
 * 与完整版 UpdateDialog 同口径（同一份清单契约、同一个桌面桥），只是视觉按
 * lite 自己的样式变量走 —— lite 不用 Tailwind，用 .modal-card / .btn.primary。
 */
export function UpdateDialog({
  info,
  current,
  onClose,
}: {
  info: UpdateInfo
  current: string
  onClose: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [done, setDone] = useState(false)
  const [auto, setAuto] = useState(false)
  const url = info.downloadUrl

  // 桥是异步注入的（刚开窗时还没有），且平台能力要问桌面进程 ——
  // 两步都满足才显示「立即更新」，否则退回普通下载链接。
  useEffect(() => {
    let alive = true
    void waitForBridge()
      .then((ok) => (ok ? canAutoInstall() : false))
      .then((ok) => {
        if (alive) setAuto(ok)
      })
    return () => {
      alive = false
    }
  }, [])

  async function start() {
    setError('')
    setBusy(true)
    const r = await installUpdate(info)
    if (r.ok) {
      // 进程会在 1 秒内退出，这里只负责让用户知道接下来是自动重启
      setDone(true)
      return
    }
    setBusy(false)
    setError(r.error)
  }

  const title = done ? '正在安装更新' : `发现新版本 ${info.latest}`

  return (
    <Modal
      title={title}
      onClose={onClose}
      busy={busy}
      width={440}
      footer={
        done ? undefined : (
          <>
            {/* modal-foot 默认左对齐，把按钮推到右边 */}
            <span className="spacer" />
            <button className="btn" onClick={onClose} disabled={busy}>
              以后再说
            </button>
            {auto ? (
              <button className="btn primary" onClick={start} disabled={busy || !url}>
                {busy ? '正在更新…' : '立即更新'}
              </button>
            ) : url ? (
              <a href={url} onClick={onClose} className="btn primary">
                下载 {info.latest}
              </a>
            ) : (
              <button className="btn" disabled>
                暂无安装包
              </button>
            )}
          </>
        )
      }
    >
      <p className="upd-sub">{done ? `应用将自动重启到 ${info.latest}` : `当前 ${current || '—'}`}</p>
      {done ? (
        <p className="upd-note">请不要手动关闭本窗口，安装完成后会自动重新打开。</p>
      ) : (
        <>
          {info.notes.length > 0 && (
            <ul className="upd-notes">
              {info.notes.map((n, i) => (
                <li key={i}>{n}</li>
              ))}
            </ul>
          )}
          {busy && <p className="upd-note">正在下载安装包，请稍候…</p>}
          {error && <p className="upd-err">{error}</p>}
        </>
      )}
    </Modal>
  )
}

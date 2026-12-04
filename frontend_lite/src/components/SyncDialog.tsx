import type { CSSProperties } from 'react'
import type { AutoSyncState } from '../lib/useAutoSync'

/** 启动自动补齐的进度弹窗。
 *
 *  自动任务必须让用户看得见它在干什么：不弹窗的话，页面刚打开就在后台
 *  拉 20 分钟数据，用户以为界面卡死了。弹窗只在「真有东西要补」时出现，
 *  全齐时一个像素都不占。 */
export function SyncDialog({ state }: { state: AutoSyncState }) {
  if (!state.open) return null
  const running = state.progress < 100
  return (
    <div className="sync-mask" role="dialog" aria-modal="true" aria-labelledby="sync-title">
      <div className="sync-card enter">
        <div className="sync-head">
          <b id="sync-title">{running ? '正在补齐数据' : '补齐结束'}</b>
          <span className="num pct">{state.progress}%</span>
        </div>

        <div
          className={'track' + (running ? ' running' : ' done')}
          style={{ '--w': `${state.progress}%` } as CSSProperties}
        >
          <i />
        </div>

        <div className="sync-msg">{state.message}</div>

        {state.failures.length > 0 && (
          <ul className="sync-fails">
            {state.failures.map((f) => (
              <li key={f}>{f}</li>
            ))}
          </ul>
        )}

        <div className="sync-foot">
          <span className="dim">补齐在后台继续，可以关闭此窗口</span>
          <div className="spacer" />
          <button className="btn sm" onClick={state.dismiss}>
            {running ? '后台运行' : '关闭'}
          </button>
        </div>
      </div>
    </div>
  )
}

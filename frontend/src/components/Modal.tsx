import { createContext, useCallback, useContext, useLayoutEffect, useRef, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { useDialogA11y, useEscapeStack, useBodyScrollLock } from './useDialog'

// 通用模态框:scrim 居中卡片 + 标题 + 关闭 + body + 可选 footer。Esc/点遮罩关闭。
// 写操作(新增/买卖)表单的统一载体(M6.2 决策:Modal 弹窗)。
//
// v1.6.12 P1:Esc 走 useEscapeStack(只栈顶响应,嵌套时父子不一起关);
//             加 focus trap + 关闭后 restore 焦点(useDialogA11y)。
// 上层数据暂不可用时保留原表单实例。提示也要在 portal 内，确保焦点仍留在顶层对话框。
export const ModalPauseContext = createContext<ReactNode>(null)

interface ModalProps {
  title: string
  onClose: () => void
  children: ReactNode
  /** 仅用于需要更宽内容区的只读分析弹层；基础 modal 样式仍保持默认。 */
  className?: string
  footer?: ReactNode
  /** v1.6.17:传入则 <form> 包裹 body+footer,支持 Enter 提交(配合主按钮 type=submit);
   *  busy 时不触发(防 in-flight 时 Enter 重复提交)。 */
  onSubmit?: () => void
  /** v1.6.17:提交/上传在途时锁住关闭入口(scrim/×/Esc 不触发 onClose)。 */
  busy?: boolean
}

export default function Modal({ title, onClose, children, className, footer, onSubmit, busy = false }: ModalProps) {
  const pause = useContext(ModalPauseContext)
  const paused = !!pause
  const wasPaused = useRef(false)
  const ref = useRef<HTMLDivElement>(null)
  const lastField = useRef<HTMLElement | null>(null)
  const lastFocus = useRef<HTMLElement | null>(null)
  // v1.6.17:busy(提交/上传 in-flight)时锁关闭入口 —— scrim/×/Esc 都不触发 onClose,
  // 防写操作在途误关弹窗(看不到成功/失败反馈,易重复提交:重复买卖 / 重复建仓)。
  const requestClose = useCallback(() => { if (!busy) onClose() }, [busy, onClose])
  useEscapeStack(requestClose)
  useBodyScrollLock()
  const { onKeyDown } = useDialogA11y(ref)

  // Chrome 禁用正在编辑的字段或按钮时会把焦点丢到正文。先停在弹窗上，请求结束后回到原字段；
  // 没有表单字段的弹窗回到最后操作的按钮。
  useLayoutEffect(() => {
    const modal = ref.current
    if (!modal) return
    const resuming = wasPaused.current && !paused
    wasPaused.current = paused
    if (busy || paused) {
      if (document.activeElement === document.body || modal.contains(document.activeElement)) {
        modal.focus({ preventScroll: true })
      }
    } else if (document.activeElement === modal || (resuming && document.activeElement === document.body)) {
      if (resuming) modal.focus({ preventScroll: true })
      for (const target of [lastField.current, lastFocus.current]) {
        if (target && modal.contains(target)) target.focus()
        if (document.activeElement !== modal) return
      }
      modal.querySelector<HTMLElement>('button[type="submit"]:enabled')?.focus()
    }
  }, [busy, paused])

  // v1.6.22:createPortal 到 document.body —— Modal 可能从 .app-header(带 backdrop-filter)
  // 内的 UserMenu 渲染(SettingsModal),而 backdrop-filter 会给 position:fixed 后代建立新的
  // containing block,导致 .modal-scrim(fixed inset:0)以 56px 顶栏为参照被裁(top=-139px)。
  // 渲染到 body 脱离任何 filtered/transformed 祖先,fixed 重新以视口为参照,全弹窗一劳永逸。
  return createPortal(
    <div
      className="modal-scrim"
      // 点遮罩不移动焦点：提交中弹窗关不掉，焦点若落到正文，Tab 会走到背后的页面按钮。
      onMouseDown={(e) => { if (e.target === e.currentTarget) e.preventDefault() }}
      onClick={requestClose}
    >
      <div
        ref={ref}
        className={`modal${className ? ` ${className}` : ''}`}
        role="dialog"
        aria-modal="true"
        aria-busy={busy || undefined}
        aria-label={title}
        // 点到弹窗空白处时焦点停在弹窗上，Tab 仍在弹窗内循环。
        tabIndex={-1}
        onClick={(e) => e.stopPropagation()}
        onFocusCapture={(e) => { if (e.target !== e.currentTarget) lastFocus.current = e.target }}
        onKeyDown={onKeyDown}
      >
        <div className="modal-head">
          <h3 className="modal-title">{title}</h3>
          <button className="drawer-close" onClick={requestClose} disabled={busy} aria-label="关闭">×</button>
        </div>
        {paused ? <div className="modal-body">{pause}</div> : null}
        {onSubmit ? (
          // v1.6.17:Enter 提交 —— form 包裹让任意 input 回车触发 submit;busy 时不触发。
          // 主按钮 type=submit、取消 type=button(避免取消也触发 submit)。
          <form hidden={paused} inert={paused}
            onFocusCapture={(e) => {
              if (e.currentTarget.contains(e.target) && e.target.matches('input, select, textarea')) lastField.current = e.target
            }}
            onSubmit={(e) => { e.preventDefault(); if (!busy && !paused) onSubmit() }}
          >
            <div className="modal-body">
              <fieldset className="modal-fields" disabled={busy || paused}>{children}</fieldset>
            </div>
            {footer && !paused ? <div className="modal-foot">{footer}</div> : null}
          </form>
        ) : (
          <>
            <div className="modal-body" hidden={paused} inert={paused}>{children}</div>
            {footer && !paused ? <div className="modal-foot">{footer}</div> : null}
          </>
        )}
      </div>
    </div>,
    document.body,
  )
}

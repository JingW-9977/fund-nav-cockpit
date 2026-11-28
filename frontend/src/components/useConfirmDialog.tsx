import { useCallback, useEffect, useId, useRef, useState } from 'react'
import Modal from './Modal'
import { isCompositionKey } from '../keyboard'

/** v1.6.7:把 window.confirm / window.prompt 替换成项目内一致的 Modal。
 *
 *  问题:批量删除 / 批量移动 / 行内删除原来用浏览器原生弹窗,移动端体验割裂
 *  (iOS Safari 系统弹窗 zindex 异常 / 触发 visualViewport resize / 不可定制),
 *  并且与项目自有的 BuyModal / SellModal / SetPositionModal scrim+卡片样式打架。
 *
 *  API 设计 — Promise based:
 *    const { confirm, prompt, dialog } = useConfirmDialog()
 *    const ok = await confirm({ title: '删除', msg: '不可撤销,继续?', confirmLabel: '删除' })
 *    if (!ok) return
 *
 *  内部用 useState 持有当前 dialog 配置 + 一个 resolve 回调 — 用户点确认/取消时
 *  resolve(true/false),Promise 解开后 await 才返回。组件渲染 {dialog} 让 Modal
 *  实际挂载到 DOM。
 *
 *  调用方注意:
 *    1. dialog 必须挂在 React 树里(常见放最外层 page <div> 末尾)
 *    2. 同时只支持一个 dialog,新调用会顶替旧的(旧 Promise 永不 resolve — 调用方
 *       应避免重叠调用;批量操作场景天然串行,无并发问题)
 *
 *  v1.6.9 P1-3:
 *    - 删 v1.6.7 写但从未使用的 lastResolveRef 死代码(close 走 state.resolve,
 *      ref 类型也是 hack 的 `((v: never) => void) | null`,根本调不动)
 *    - 加 unmount cleanup:父组件卸载时 settle 当前 pending Promise 为
 *      false(confirm)/ null(prompt),避免 await 在组件树消失后挂死永不返回。
 *      用 stateRef 跟踪当前 state(useState 不能在 cleanup 里读),unmount 时
 *      直接 resolve 不 setState(避免 React unmount warning)。
 */

type ConfirmOpts = { title: string; msg: string; confirmLabel?: string; danger?: boolean }
// v1.8.12 #10:suggestions —— 输入框挂 datalist 建议(批量移动分组给既有分组名,可选可新建)。
type PromptOpts = { title: string; msg: string; defaultValue?: string; placeholder?: string; confirmLabel?: string; suggestions?: string[] }

type DialogState =
  | { kind: 'confirm'; opts: ConfirmOpts; resolve: (v: boolean) => void }
  | { kind: 'prompt'; opts: PromptOpts; resolve: (v: string | null) => void }
  | null

export function useConfirmDialog() {
  const [state, setState] = useState<DialogState>(null)
  // 跟踪当前 state 给 unmount cleanup 读取(useState 在 cleanup 里读不到最新值)
  const stateRef = useRef<DialogState>(null)
  useEffect(() => {
    stateRef.current = state
  }, [state])

  const confirm = useCallback((opts: ConfirmOpts): Promise<boolean> => {
    return new Promise<boolean>((resolve) => {
      setState({ kind: 'confirm', opts, resolve })
    })
  }, [])

  const prompt = useCallback((opts: PromptOpts): Promise<string | null> => {
    return new Promise<string | null>((resolve) => {
      setState({ kind: 'prompt', opts, resolve })
    })
  }, [])

  const close = useCallback((value: boolean | string | null) => {
    setState((s) => {
      if (s) (s.resolve as (v: typeof value) => void)(value)
      return null
    })
  }, [])

  // unmount 时 settle 当前 pending Promise(默认值),防 await 挂死
  useEffect(() => {
    return () => {
      const s = stateRef.current
      if (s) {
        if (s.kind === 'confirm') {
          s.resolve(false)
        } else {
          s.resolve(null)
        }
        stateRef.current = null
      }
    }
  }, [])

  let dialog: React.ReactNode = null
  if (state) {
    if (state.kind === 'confirm') {
      const { title, msg, confirmLabel = '确定', danger = false } = state.opts
      dialog = (
        <Modal
          title={title}
          onClose={() => close(false)}
          footer={
            <>
              <button type="button" className="btn btn-sm" onClick={() => close(false)}>取消</button>
              <button
                type="button"
                className={`btn btn-sm${danger ? ' btn-danger' : ' btn-primary'}`}
                onClick={() => close(true)}
                autoFocus
              >
                {confirmLabel}
              </button>
            </>
          }
        >
          <p className="confirm-msg">{msg}</p>
        </Modal>
      )
    } else {
      const { title, msg, defaultValue = '', placeholder = '', confirmLabel = '确定', suggestions } = state.opts
      dialog = <PromptDialog
        title={title}
        msg={msg}
        defaultValue={defaultValue}
        placeholder={placeholder}
        confirmLabel={confirmLabel}
        suggestions={suggestions}
        onConfirm={(v) => close(v)}
        onCancel={() => close(null)}
      />
    }
  }

  return { confirm, prompt, dialog }
}

interface PromptDialogProps {
  title: string
  msg: string
  defaultValue: string
  placeholder: string
  confirmLabel: string
  suggestions?: string[]
  onConfirm: (v: string) => void
  onCancel: () => void
}

function PromptDialog({ title, msg, defaultValue, placeholder, confirmLabel, suggestions, onConfirm, onCancel }: PromptDialogProps) {
  const [val, setVal] = useState(defaultValue)
  const listId = useId()
  const hasSuggestions = !!suggestions && suggestions.length > 0
  return (
    <Modal
      title={title}
      onClose={onCancel}
      footer={
        <>
          <button type="button" className="btn btn-sm" onClick={onCancel}>取消</button>
          <button type="button" className="btn btn-sm btn-primary" onClick={() => onConfirm(val)}>{confirmLabel}</button>
        </>
      }
    >
      <p className="confirm-msg">{msg}</p>
      <input
        type="text"
        className="ctl"
        value={val}
        onChange={(e) => setVal(e.target.value)}
        placeholder={placeholder}
        autoFocus
        list={hasSuggestions ? listId : undefined}
        onKeyDown={(e) => {
          if (isCompositionKey(e.nativeEvent)) return
          if (e.key === 'Enter') onConfirm(val)
          // Esc 由浮层栈统一处理，避免同一次按键又关闭外层。
        }}
      />
      {hasSuggestions ? (
        <datalist id={listId}>
          {suggestions!.map((s) => <option key={s} value={s} />)}
        </datalist>
      ) : null}
    </Modal>
  )
}

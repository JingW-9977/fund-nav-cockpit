import { useEffect, useRef, type RefObject } from 'react'

// 浮层关闭通用 hook:点击或聚焦 ref 元素外部、或按 Esc 时回调。
// 用于工具栏排序下拉 / 显示设置弹层等——点卡片、切视图、展开等都落在 ref 外,
// 自动触发关闭(省去逐个事件单独处理)。enabled=false(浮层已关)时不挂监听。
// onAway 存进 ref → effect 只依赖 [ref, enabled],调用方传内联箭头也不会反复重订阅。
export function useOnClickAway(ref: RefObject<HTMLElement | null>, enabled: boolean, onAway: () => void): void {
  const cb = useRef(onAway)
  cb.current = onAway
  useEffect(() => {
    if (!enabled) return
    const onDoc = (e: MouseEvent | FocusEvent) => { if (ref.current && !ref.current.contains(e.target as Node)) cb.current() }
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') cb.current() }
    document.addEventListener('mousedown', onDoc)
    document.addEventListener('focusin', onDoc)
    document.addEventListener('keydown', onKey)
    return () => { document.removeEventListener('mousedown', onDoc); document.removeEventListener('focusin', onDoc); document.removeEventListener('keydown', onKey) }
  }, [ref, enabled])
}

import { useEffect, useRef, useState } from 'react'
import { isCompositionKey } from '../keyboard'
import type { KeyboardEvent as ReactKeyboardEvent, RefObject } from 'react'

/** v1.6.12 P1:Dialog 通用 a11y 与 Esc 栈 hook。
 *
 *  #5 旧实现:Modal.tsx 直接 window.addEventListener('keydown', ...) 注册 Escape;
 *  多层 Modal 嵌套时(如 MobileSettingsSheet 打开后再开 SettingsModal),按 Esc
 *  会同时触发所有层 onClose → 父子一起关掉,违反"Esc 只关最顶层"约定。
 *
 *  #4 旧实现:RowActionSheet / 移动端 sortsheet 完全没监听 Esc;键盘用户(无障碍 / 桌面
 *  工具台)只能用鼠标关闭。无初始 focus,Tab 会跳出弹层,关闭后焦点回到 document.body。
 *
 *  方案 — 单一 escapeStack 数组管理:
 *   - 每个 Dialog 首次 render 分配稳定层级,mount 时注册 entry,unmount 移除。
 *   - onClose 更新只写 ref,不把 entry 出栈再入栈；否则父子同时因外部刷新重渲染时,
 *     React 的 child-first effect 顺序会把父层重新压到栈顶。
 *   - 全局 keydown listener 只 attach 一次(模块级 listenerAttached 守门),
 *     Escape 命中时只调栈顶 fn,e.stopPropagation 阻断其他可能的全局 listener。
 *   - HMR/StrictMode 重渲不重复 attach,因为 listenerAttached 是模块级单例。
 *
 *  Focus trap + restore:
 *   - useDialogA11y(ref):mount 时记录 document.activeElement,初始聚焦 ref 内第一个
 *     focusable;Tab/Shift+Tab 循环;unmount restore 焦点到记录值(常见为触发按钮)。
 *   - 用 ref 元素(.modal / .sortsheet 等)而不是 document,这样 trap 范围正确。
 */

interface EscapeEntry {
  order: number
  run: () => void
}

const escapeStack: EscapeEntry[] = []
let escapeOrder = 0
let listenerAttached = false

function ensureGlobalEscapeListener(): void {
  if (listenerAttached || typeof window === 'undefined') return
  listenerAttached = true
  window.addEventListener('keydown', (e: KeyboardEvent) => {
    if (e.key !== 'Escape' || isCompositionKey(e) || escapeStack.length === 0) return
    e.stopPropagation()
    // 层级最大者是最晚打开/最内层的 dialog；不受 effect 重跑顺序影响。
    const top = escapeStack.reduce((best, entry) => entry.order > best.order ? entry : best)
    top.run()
  })
}

/** mount 时注册稳定 entry,unmount 移除；回调变化只更新 ref,不改变浮层顺序。 */
export function useEscapeStack(onEscape: () => void): void {
  const handlerRef = useRef(onEscape)
  handlerRef.current = onEscape
  const orderRef = useRef<number | null>(null)
  if (orderRef.current === null) orderRef.current = ++escapeOrder

  useEffect(() => {
    ensureGlobalEscapeListener()
    const entry: EscapeEntry = { order: orderRef.current!, run: () => handlerRef.current() }
    escapeStack.push(entry)
    return () => {
      const i = escapeStack.indexOf(entry)
      if (i >= 0) escapeStack.splice(i, 1)
    }
  }, [])
}

const FOCUSABLE_SELECTOR = [
  'input:not([disabled]):not([type="hidden"])',
  'button:not([disabled])',
  'textarea:not([disabled])',
  'select:not([disabled])',
  'a[href]',
  'details > summary:first-of-type',
  '[tabindex]:not([tabindex="-1"])',
].join(',')

/** 原生折叠标题也可 Tab 聚焦；切换后隐藏的面板、折叠内容和不可交互区域不参与循环。 */
function tabStops(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE_SELECTOR)).filter((el) => {
    if (el.matches(':disabled, [tabindex^="-"]') || el.closest('[inert], [hidden]')) return false
    if (typeof el.checkVisibility === 'function') return el.checkVisibility({ visibilityProperty: true })
    // 较早的浏览器没有 checkVisibility，沿祖先检查被隐藏或折叠的内容。
    for (let node: HTMLElement | null = el; node && node !== container; node = node.parentElement) {
      if (getComputedStyle(node).display === 'none') return false
      if (node instanceof HTMLDetailsElement && !node.open && !node.querySelector(':scope > summary')?.contains(el)) return false
    }
    return getComputedStyle(el).visibility === 'visible'
  })
}

interface DialogA11y {
  onKeyDown: (e: ReactKeyboardEvent<HTMLElement>) => void
}

/** focus trap + restore focus:容器内第一个 focusable 初始聚焦;Tab/Shift+Tab 循环;
 *  unmount restore 焦点到打开 dialog 前的元素(触发按钮)。 */
export function useDialogA11y(containerRef: RefObject<HTMLElement | null>): DialogA11y {
  // 在 React 挂载 autoFocus 输入框前记下入口。菜单换成弹窗时，旧菜单会先把焦点交回行按钮。
  const [opener] = useState(() => typeof document !== 'undefined' && document.activeElement instanceof HTMLElement
    ? document.activeElement : null)
  useEffect(() => {
    const container = containerRef.current
    const active = document.activeElement
    const saved = active instanceof HTMLElement && active !== document.body && !container?.contains(active) ? active : opener
    const tid = window.setTimeout(() => {
      const el = containerRef.current
      if (!el) return
      // 已经有 :focus-within(autoFocus input)→ 不抢走焦点
      if (el.contains(document.activeElement)) return
      const first = tabStops(el)[0]
      first?.focus()
    }, 0)
    return () => {
      window.clearTimeout(tid)
      // StrictMode 的试运行清理仍挂着原弹窗；真正关闭后才归还焦点。
      if (!container?.isConnected && saved?.isConnected) saved.focus({ preventScroll: true })
    }
  }, [containerRef, opener])

  const onKeyDown = (e: ReactKeyboardEvent<HTMLElement>): void => {
    if (e.key !== 'Tab' || e.defaultPrevented || isCompositionKey(e.nativeEvent) || !containerRef.current) return
    if (!containerRef.current.contains(e.target as Node)) return
    const focusables = tabStops(containerRef.current)
    if (focusables.length === 0) {
      e.preventDefault()
      return
    }
    const first = focusables[0]
    const last = focusables[focusables.length - 1]
    const active = document.activeElement
    if (active === containerRef.current) {
      e.preventDefault()
      const target = e.shiftKey ? last : first
      target.focus()
    } else if (e.shiftKey && active === first) {
      e.preventDefault()
      last.focus()
    } else if (!e.shiftKey && active === last) {
      e.preventDefault()
      first.focus()
    }
  }

  return { onKeyDown }
}

// v1.6.17:body scroll lock 引用计数。本 app 浮层会嵌套/重叠(详情抽屉 ↔ 买卖 Modal 互为兄弟、
// SettingsModal ↔ useConfirmDialog 确认弹窗),裸 overflow=hidden/restore 在非 LIFO 关闭顺序下,
// 内层 cleanup 会把外层仍需要的锁提前解开(穿透复发),或出现"无浮层却 body 永久锁死"。
// 计数:任一浮层挂载即锁,**最后一个**卸载才恢复 —— 与挂载/卸载顺序无关。
let _scrollLockCount = 0
let _savedBodyOverflow = ''

/** 锁定 body 滚动(防 scroll bleed)。弹窗/抽屉挂载时锁,**最后一个**卸载时恢复(引用计数,
 *  正确处理嵌套/重叠浮层)。保存/恢复 inline style 而非 computed,避免把 'visible' 写成 inline。 */
export function useBodyScrollLock(enabled = true): void {
  useEffect(() => {
    if (!enabled) return
    if (typeof document === 'undefined') return
    if (_scrollLockCount === 0) {
      _savedBodyOverflow = document.body.style.overflow
      document.body.style.overflow = 'hidden'
    }
    _scrollLockCount++
    return () => {
      _scrollLockCount = Math.max(0, _scrollLockCount - 1)
      if (_scrollLockCount === 0) {
        document.body.style.overflow = _savedBodyOverflow
      }
    }
  }, [enabled])
}

// —— 测试导出(production code 不应导入)——
export const __testing = {
  getStackSize: (): number => escapeStack.length,
  resetStack: (): void => { escapeStack.length = 0; escapeOrder = 0 },
}

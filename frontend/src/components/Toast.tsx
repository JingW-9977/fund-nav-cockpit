import { useEffect, useRef } from 'react'

import { useMask } from './MaskContext'
import { Icon, TOAST_PREFIX_ICON, type IconName } from './icons'

export type ToastMessage = string | { text: string; masked: string }

/** v1.10.17(T58):消息开头的语义前缀(✓ ✗ ⏳ ⚠)拆出来渲染成 SVG;
 *  正文照旧。call site 继续传纯字符串,不引入 kind 参数。 */
export function splitToastPrefix(msg: string): { icon: { name: IconName; cls: string } | null; text: string } {
  for (const glyph of Object.keys(TOAST_PREFIX_ICON).sort((a, b) => b.length - a.length)) {
    if (msg.startsWith(glyph)) {
      return { icon: TOAST_PREFIX_ICON[glyph]!, text: msg.slice(glyph.length).trimStart() }
    }
  }
  return { icon: null, text: msg }
}

// 轻量自消失提示(导入成功等)。无依赖,固定居中顶部,ms 后自动调用 onDone。
export default function Toast({ msg, onDone, ms = 2400 }: { msg: ToastMessage; onDone: () => void; ms?: number }) {
  // 调用方多传内联箭头函数:计时只跟消息走,父组件重渲染(后台轮询每几秒一次)不重置计时,
  // 否则提示条会一直挂着不消失。
  const doneRef = useRef(onDone)
  useEffect(() => { doneRef.current = onDone }, [onDone])
  useEffect(() => {
    const id = window.setTimeout(() => doneRef.current(), ms)
    return () => window.clearTimeout(id)
  }, [msg, ms])
  const mask = useMask()
  const message = typeof msg === 'string' ? msg : mask ? msg.masked : msg.text
  const { icon, text } = splitToastPrefix(message)
  return (
    <div className={`toast${icon ? ` ${icon.cls}` : ''}`} role="status">
      {icon ? <span className="toast-icon"><Icon name={icon.name} /></span> : null}
      <span className="toast-text">{text}</span>
    </div>
  )
}

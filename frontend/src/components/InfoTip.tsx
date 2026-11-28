import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { Icon } from './icons'

interface Props {
  /** 说明对象(读屏名为「{label}说明」)。 */
  label: string
  text: string
  /** 浮层从按钮左缘向右展开(start，默认)或从右缘向左展开(end，用于靠右的标题，避免越出屏幕)。 */
  align?: 'start' | 'end'
}

/**
 * v1.13.3:标题旁的「ⓘ」口径说明。桌面悬停有原生提示，点击(含手机触屏)展开浮层；
 * 点浮层外或按 Esc 收起。只承载既有悬停说明，不新增常驻文字。
 */
export default function InfoTip({ label, text, align = 'start' }: Props) {
  const [open, setOpen] = useState(false)
  const [shift, setShift] = useState(0)
  const ref = useRef<HTMLSpanElement>(null)
  const popRef = useRef<HTMLSpanElement>(null)
  const popId = useId()
  // 打开后按实际位置把浮层水平挪回视口内(左右各留 8px)：标题在窄卡里换到左侧时，靠右对齐的浮层也不会越出屏幕。
  useLayoutEffect(() => {
    if (!open) { setShift(0); return }
    const rect = popRef.current?.getBoundingClientRect()
    if (!rect) return
    const viewport = document.documentElement.clientWidth
    if (rect.left < 8) setShift(8 - rect.left)
    else if (rect.right > viewport - 8) setShift(viewport - 8 - rect.right)
  }, [open])
  useEffect(() => {
    if (!open) return
    const onPointerDown = (event: PointerEvent) => {
      if (!ref.current?.contains(event.target as Node)) setOpen(false)
    }
    const onKeyDown = (event: KeyboardEvent) => { if (event.key === 'Escape') setOpen(false) }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])
  return (
    <span className={`info-tip is-${align}`} ref={ref}>
      <button
        type="button"
        className="info-tip-btn"
        aria-label={`${label}说明`}
        aria-expanded={open}
        aria-describedby={open ? popId : undefined}
        title={open ? undefined : text}
        onClick={(event) => { event.stopPropagation(); setOpen((value) => !value) }}
      >
        <Icon name="info" />
      </button>
      {open ? (
        <span id={popId} ref={popRef} role="tooltip" className="info-tip-pop" style={shift ? { transform: `translateX(${shift}px)` } : undefined}>{text}</span>
      ) : null}
    </span>
  )
}

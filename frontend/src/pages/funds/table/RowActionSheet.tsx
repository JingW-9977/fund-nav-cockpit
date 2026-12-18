import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { isMutualFund } from '../../../format'
import { createPortal } from 'react-dom'
import type { Position } from '../../../api/types'
import { useAuth } from '../../../components/AuthContext'
import { useBodyScrollLock, useDialogA11y, useEscapeStack } from '../../../components/useDialog'
import { useMediaQuery } from '../../../useMediaQuery'
import type { FundsRow } from '../types'

interface Props {
  actionFor: FundsRow
  pos: Position | undefined
  /** codex P0 #4:桌面用 ⋯ 按钮 rect 锚定其下方 popover;移动端为 null → 底部 sheet。 */
  anchor: DOMRect | null
  onBuy: (f: FundsRow) => void
  onSell: (f: FundsRow, p: Position) => void
  /** 未持仓的自选基金:录入已有持仓(持有金额 / 份额),替代灰掉的「卖出」。 */
  onSetPosition?: (f: FundsRow) => void
  onSelect: (f: FundsRow) => void
  onDelete: (code: string, name: string) => void
  onClose: () => void
}

/** 行级操作菜单。买入 / 卖出(未持仓时为「录入持仓」)/ 详情走势 / 删除。
 *  v1.6.2:移动端底部 sheet(复用 sortsheet 样式,mobile.css 覆盖成底部抽屉)。
 *  codex P0 #4:桌面改为锚定在 ⋯ 下方的小 popover —— 原桌面也走居中遮罩 sheet,在桌面像移动端。
 *  删除不在菜单内 confirm,父层 onDelete 走 useConfirmDialog Modal,避免双弹。
 *  Esc 关闭(栈顶语义)+ focus trap + 关闭后焦点回触发的 ⋯(useDialog)。 */
export default function RowActionSheet(p: Props) {
  const { actionFor: f, pos, anchor, onClose } = p
  // v1.9.4 #3:read_only 只留「详情 / 走势」,买入/卖出/删除是必 403 死路
  const { canWrite } = useAuth()
  const ref = useRef<HTMLDivElement>(null)
  useEscapeStack(onClose)
  const { onKeyDown } = useDialogA11y(ref)
  const isMobile = useMediaQuery('(max-width: 640px)')
  useBodyScrollLock(isMobile || !anchor)

  // v1.6.47 codex fold(高):短视口(如 200% 缩放 720×450)锚点在下半屏时,固定向下
  // 展开会把"卖出/详情/删除"推出视口底,滚动又触发 onClose → 菜单不可用。
  // 挂载后量实高(offsetHeight 与定位方向无关,重复测量结果稳定),下方放不下且
  // 上方空间更充裕时向上展开;useLayoutEffect 在 paint 前跑,方向切换无闪跳。
  const [flipUp, setFlipUp] = useState(false)
  useLayoutEffect(() => {
    if (isMobile || !anchor || !ref.current) return
    const h = ref.current.offsetHeight
    const spaceBelow = window.innerHeight - anchor.bottom - 4
    setFlipUp(h > spaceBelow && anchor.top - 4 > spaceBelow)
  }, [isMobile, anchor])

  // 桌面端滚动或缩放时关闭菜单,防止 fixed popover 脱离锚点。
  // Playwright 的 scrollIntoView（真实浏览器的滚动收尾也一样）可能在点击 ⋯ 后补发一个
  // scroll 事件，但此时 scrollX/Y 已经没有变化；若只凭事件名关闭，刚打开的菜单会瞬间消失。
  // 因此只在视口坐标或尺寸确实变化时关闭，重复/延迟事件不影响当前菜单。
  useEffect(() => {
    if (isMobile || !anchor) return
    const initialX = window.scrollX
    const initialY = window.scrollY
    const initialWidth = window.innerWidth
    const initialHeight = window.innerHeight
    const closeAfterScroll = () => {
      if (window.scrollX !== initialX || window.scrollY !== initialY) onClose()
    }
    const closeAfterResize = () => {
      if (window.innerWidth !== initialWidth || window.innerHeight !== initialHeight) onClose()
    }
    window.addEventListener('scroll', closeAfterScroll, { passive: true })
    window.addEventListener('resize', closeAfterResize, { passive: true })
    return () => {
      window.removeEventListener('scroll', closeAfterScroll)
      window.removeEventListener('resize', closeAfterResize)
    }
  }, [isMobile, anchor, onClose])

  // v1.6.57 codex round-2 P2:cleared_today 虚拟行 pos 存在但 shares=0(后端给清仓+今日有 sell
  // 的 fund 加),旧 `disabled={!pos}` 让卖出按钮可用,用户能开 SellModal 提交无效二次卖。
  // 视作"非持仓"对待:卖出禁用,文案"已清仓"。
  const isCleared = !!pos?.cleared_today
  const canSell = !!pos && !isCleared && !pos.refresh_pending
  const rows = (
    <>
      <div className="sortsheet-head">{f.name} · {f.code}</div>
      {canWrite && isMutualFund(f.code) ? (
        p.onSetPosition && <button className="sortsheet-row" disabled={isCleared || pos?.refresh_pending}
          onClick={() => { p.onSetPosition?.(f); onClose() }}>{pos ? '调整持仓' : '录入持仓'}</button>
      ) : canWrite ? (
        <>
          <button className="sortsheet-row" onClick={() => { p.onBuy(f); onClose() }}>买入</button>
          {!pos && p.onSetPosition ? (
            <button className="sortsheet-row" onClick={() => { p.onSetPosition?.(f); onClose() }}>录入持仓</button>
          ) : (
            <button
              className="sortsheet-row"
              disabled={!canSell}
              onClick={() => { if (canSell && pos) { p.onSell(f, pos); onClose() } }}
            >卖出{canSell ? '' : (pos?.refresh_pending ? ' · 数据更新中' : isCleared ? ' · 已清仓' : ' · 未持仓')}</button>
          )}
        </>
      ) : null}
      <button className="sortsheet-row" onClick={() => { p.onSelect(f); onClose() }}>详情 / 走势</button>
      {canWrite ? (
        <button
          className="sortsheet-row sortsheet-row-danger"
          onClick={() => { p.onDelete(f.code, f.name); onClose() }}
        >删除</button>
      ) : null}
    </>
  )

  // 移动端(或无 anchor 兜底):底部 sheet —— sortsheet 基线 + mobile.css 覆盖成底部抽屉。
  if (isMobile || !anchor) {
    return (
      <div className="sortsheet-scrim" onClick={onClose}>
        <div
          ref={ref}
          className="sortsheet"
          role="dialog"
          aria-modal="true"
          aria-label={`${f.name} 操作菜单`}
          onClick={(e) => e.stopPropagation()}
          onKeyDown={onKeyDown}
        >
          {rows}
        </div>
      </div>
    )
  }

  // 桌面:锚定 ⋯ 的小 popover(默认下方,短视口放不下时翻到上方)。透明全屏 scrim 仅承担
  // 点外关闭;右缘对齐按钮右缘。getBoundingClientRect 给视口坐标 + portal 到 body →
  // position:fixed 不被祖先包含块裁切。
  const style: CSSProperties = {
    right: Math.max(8, window.innerWidth - anchor.right),
    ...(flipUp ? { bottom: window.innerHeight - anchor.top + 4 } : { top: anchor.bottom + 4 }),
  }
  return createPortal(
    <div className="rowpop-scrim" onClick={onClose}>
      <div
        ref={ref}
        className="rowpop"
        role="dialog"
        aria-label={`${f.name} 操作菜单`}
        style={style}
        onClick={(e) => e.stopPropagation()}
        onKeyDown={onKeyDown}
      >
        {rows}
      </div>
    </div>,
    document.body,
  )
}

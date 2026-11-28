import { useRef, useState } from 'react'
import { dirClass, fmtPct, fmtQuote } from '../format'
import type { TickerIndex } from '../pages/funds/useMarketIndexPrefs'
import { useBodyScrollLock, useDialogA11y, useEscapeStack } from './useDialog'

// v1.6.13:指数设置抽屉(桌面右侧 / 移动底部 sheet,复用 .drawer + mobile.css 覆盖)。
// 取代旧的展开态 inline ⚙ 面板(高度跳动、挤占市场区)。
//   - 顶部「已选指数」预览:一眼看到当前进行情条的指数与顺序(P1-1;v1.12.22 起行情条按市场分组、不再轮播)。
//   - 每只指数:拖动手柄(HTML5 DnD,桌面)+「轮播显示」勾选 + 行情 + ▲▼ 排序
//     (触屏/键盘/可达性兜底,WCAG 2.5.7)。
//   - 禁止取消最后一个(避免全空后静默 fallback,P1-1);「恢复默认」一键回 region 默认。
// Esc / 焦点陷阱复用 useDialog。
interface Props {
  ordered: TickerIndex[]
  selected: Set<string>
  previewNames: string[]
  onToggle: (name: string) => void
  onMove: (from: number, to: number) => void
  onReset: () => void
  onClose: () => void
}

export default function MarketIndexSettingsDrawer({ ordered, selected, previewNames, onToggle, onMove, onReset, onClose }: Props) {
  const ref = useRef<HTMLDivElement>(null)
  useEscapeStack(onClose)
  useBodyScrollLock()
  const { onKeyDown } = useDialogA11y(ref)
  const [dragIdx, setDragIdx] = useState<number | null>(null)

  return (
    <div className="drawer-scrim" onClick={onClose}>
      <div
        ref={ref}
        className="drawer mkt-set-drawer"
        role="dialog"
        aria-modal="true"
        aria-label="指数设置"
        onClick={(e) => e.stopPropagation()}
        onKeyDown={onKeyDown}
      >
        <div className="drawer-head">
          <div>
            <div className="drawer-name">指数设置</div>
            <div className="drawer-code">拖动或用 ▲▼ 排序，行情条按市场分组，交易中的市场优先</div>
          </div>
          <div className="mkt-set-head-actions">
            <button className="mkt-set-reset" type="button" onClick={onReset}>恢复默认</button>
            <button className="drawer-close" onClick={onClose} aria-label="关闭">×</button>
          </div>
        </div>

        {/* P1-1:已选指数预览 —— 改设置实时反映,不刷新页面也能看到行情条内容 */}
        <div className="mkt-set-preview">
          <span className="mkt-set-preview-label">已选指数</span>
          <div className="mkt-set-preview-chips">
            {/* v1.6.14 P1 #8:已选 chip 用中性色(避免与"是否选中"混淆);涨跌色只留右侧行情数字 */}
            {previewNames.map((name) => (
              <span key={name} className="mkt-set-chip">{name}</span>
            ))}
          </div>
        </div>

        <div className="drawer-scroll">
          <ul className="mkt-set-list">
            {ordered.map((ix, i) => {
              const isOnly = selected.size === 1 && selected.has(ix.name)
              return (
                <li
                  key={ix.name}
                  className={`mkt-set-row${dragIdx === i ? ' dragging' : ''}`}
                  onDragOver={(e) => e.preventDefault()}
                  onDrop={(e) => { e.preventDefault(); if (dragIdx != null && dragIdx !== i) onMove(dragIdx, i); setDragIdx(null) }}
                >
                  {/* 只手柄可拖(不让整行 draggable —— 否则会拦截行内 checkbox 点击) */}
                  <span
                    className="mkt-set-handle"
                    draggable
                    onDragStart={() => setDragIdx(i)}
                    onDragEnd={() => setDragIdx(null)}
                    aria-hidden
                    title="拖动排序"
                  >⠿</span>
                  <label className="mkt-set-pick">
                    <input
                      type="checkbox"
                      checked={selected.has(ix.name)}
                      disabled={isOnly}
                      title={isOnly ? '至少保留一个指数' : undefined}
                      onChange={() => onToggle(ix.name)}
                    />
                    <span className="mkt-set-name">{ix.name}</span>
                    <span className="mkt-set-mkt">{ix.marketLabel}</span>
                  </label>
                  <span className="mkt-set-quote">
                    <span className="mkt-set-price">{fmtQuote(ix.price)}</span>
                    <span className={`mkt-set-chg ${dirClass(ix.change_pct)}`}>{fmtPct(ix.change_pct)}</span>
                  </span>
                  <span className="mkt-set-move">
                    <button type="button" onClick={() => onMove(i, i - 1)} disabled={i === 0} aria-label={`${ix.name} 上移`}>▲</button>
                    <button type="button" onClick={() => onMove(i, i + 1)} disabled={i === ordered.length - 1} aria-label={`${ix.name} 下移`}>▼</button>
                  </span>
                </li>
              )
            })}
          </ul>
        </div>
      </div>
    </div>
  )
}

import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { Position } from '../../../api/types'
import { isMutualFund } from '../../../format'
import SortTh from '../../../components/SortTh'
import { COL_META, type ColKey } from '../constants'
import type { FundsRow, WatchMeta } from '../types'
import { renderCell, renderFundIdentity, type DataColumn, type RiskKey } from './FundTableCells'
import { moneyColumnStyle } from './moneyColumnStyle'
import { pendingAddNote } from '../utils'
import type { SortAvailability } from '../useFundsFilters'

interface SortState { key: string | null; dir: 'asc' | 'desc' }
interface ToggleSort { (k: string): void }

interface Props {
  sorted: FundsRow[]
  posMap: Record<string, Position>
  watchMeta: Record<string, WatchMeta>
  visibleCols: ColKey[]
  sort: SortState
  toggle: ToggleSort
  sortAvailability?: SortAvailability
  // selection
  selCodes: Set<string>
  allSelected: boolean
  toggleSel: (code: string) => void
  toggleSelAll: () => void
  canSelect?: boolean
  // drag
  canReorder: boolean
  dragCode: string | null
  setDragCode: (c: string | null) => void
  onReorder: (from: string, to: string) => void
  // display
  mask: boolean
  profitAmt: boolean
  riskFilter: null | RiskKey
  toggleRisk: (k: RiskKey) => void
  // actions
  onSelect: (f: FundsRow) => void
  // codex P0 #4:带上 ⋯ 按钮 rect → 桌面锚定 popover 在其下方。
  onOpenAction: (f: FundsRow, anchor: DOMRect) => void
  onOpenDailyPnl?: (f: FundsRow) => void
}

export default function FundsDesktopTable(p: Props) {
  const wrapRef = useRef<HTMLDivElement>(null)
  const [overflowing, setOverflowing] = useState(false)
  // 常用列仍让表头跟随页面；只有实际超宽时建立横滚容器，避免勾全列后静默裁剪。
  useLayoutEffect(() => {
    const wrap = wrapRef.current
    const table = wrap?.querySelector('table')
    if (!wrap || !table) return
    const updateEdge = () => {
      wrap.toggleAttribute('data-more-right', wrap.scrollLeft + wrap.clientWidth + 1 < table.scrollWidth)
    }
    const measure = () => {
      setOverflowing(wrap.clientWidth > 0 && table.scrollWidth > wrap.clientWidth + 1)
      updateEdge()
    }
    measure()
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure)
    observer?.observe(wrap)
    observer?.observe(table)
    window.addEventListener('resize', measure)
    wrap.addEventListener('scroll', updateEdge)
    return () => {
      observer?.disconnect()
      window.removeEventListener('resize', measure)
      wrap.removeEventListener('scroll', updateEdge)
    }
  }, [])
  const numberStyle = useMemo(() => moneyColumnStyle(p.posMap, p.profitAmt, p.mask), [p.posMap, p.profitAmt, p.mask])
  const sortAvailability = p.sortAvailability ?? {}
  const showTags = p.visibleCols.includes('tags')
  const showStatus = p.visibleCols.includes('status')
  const compactSource = p.visibleCols.includes('total_cost') && p.visibleCols.includes('est_source')
  const showWeightWithAmount = p.visibleCols.includes('market_val') && p.visibleCols.includes('weight')
  const dataCols = p.visibleCols.filter((k): k is DataColumn => k !== 'tags' && k !== 'status' && !(k === 'weight' && showWeightWithAmount))
  const cellDeps = {
    showWeightWithAmount, compactSource,
    watchMeta: p.watchMeta, mask: p.mask, profitAmt: p.profitAmt,
    riskFilter: p.riskFilter, toggleRisk: p.toggleRisk,
    onOpenDailyPnl: p.onOpenDailyPnl,
  }
  return (
    <div ref={wrapRef} className={`table-wrap${overflowing ? ' is-overflowing' : ''}`}
      tabIndex={overflowing ? 0 : undefined} role={overflowing ? 'region' : undefined}
      aria-label={overflowing ? '基金表格，列较多，可左右滚动查看' : undefined}>
      {/* 按实际占用的列数给基金名称留空间。 */}
      <table className={`fund-table${dataCols.length <= 5 ? ' is-roomy' : ''}`} style={numberStyle}>
        <thead>
          <tr>
            {p.canSelect !== false ? <th className="col-sel"><input type="checkbox" checked={p.allSelected} onChange={p.toggleSelAll} aria-label="全选" /></th> : null}
            <SortTh label="基金" sortKey="name" sort={p.sort} onSort={p.toggle} className="col-name" disabled={sortAvailability.name?.available === false} disabledReason={sortAvailability.name?.reason} />
            {dataCols.map((k) => {
              const meta = COL_META[k]
              const cls = `${meta.cls ?? 'num'} col-${k}`
              return meta.sortKey
                ? <SortTh key={k} label={meta.label} sortKey={meta.sortKey} sort={p.sort} onSort={p.toggle} className={cls} disabled={sortAvailability[meta.sortKey]?.available === false} disabledReason={sortAvailability[meta.sortKey]?.reason} />
                : <th key={k} className={cls}>{meta.label}</th>
            })}
            <th className="col-act">操作</th>
          </tr>
        </thead>
        <tbody>
          {p.sorted.map((f) => {
            // 刚加入的占位行:页面数据还没带上,只展示名称和「计算中」,不可选、不可拖、无操作。
            if (f.pending_add) {
              return (
                <tr key={f.code} className="fund-row is-pending-add" aria-busy="true">
                  {p.canSelect !== false ? <td className="col-sel" /> : null}
                  <td className="col-name">
                    <div className="cell-name" title={f.name}>
                      <span className="cell-name-tx">{f.name}</span>
                      <span className="tag tag-pending-add">刚加入</span>
                    </div>
                    <div className="cell-code">{f.code}</div>
                  </td>
                  <td className="pending-add-note" colSpan={dataCols.length}>{pendingAddNote(f.pending_add)}</td>
                  <td className="col-act" />
                </tr>
              )
            }
            const pos = p.posMap[f.code]
            // 键盘只在焦点落在行本身时开抽屉(v1.9.4 #5):行内 checkbox/收益标签/⋯ 按钮的
            // Enter/Space 会冒泡到行容器,不判 target 会既触发子控件又开抽屉
            // (click 路径有 stopPropagation,键盘路径没有)。
            const onRowKeyDown = (e: React.KeyboardEvent) => {
              if ((e.key === 'Enter' || e.key === ' ') && e.target === e.currentTarget) { e.preventDefault(); p.onSelect(f) }
            }
            return (
              <tr key={f.code} className="fund-row" tabIndex={0} onClick={() => p.onSelect(f)}
                draggable={p.canReorder}
                onDragStart={p.canReorder ? () => p.setDragCode(f.code) : undefined}
                onDragEnd={p.canReorder ? () => p.setDragCode(null) : undefined}
                onDragOver={p.canReorder ? (e) => e.preventDefault() : undefined}
                onDrop={p.canReorder ? (e) => { e.preventDefault(); if (p.dragCode) p.onReorder(p.dragCode, f.code) } : undefined}
                onKeyDown={onRowKeyDown}>
                {p.canSelect !== false ? (
                  <td className="col-sel" onClick={(e) => e.stopPropagation()}>
                    <input type="checkbox" checked={p.selCodes.has(f.code)} onChange={() => p.toggleSel(f.code)} aria-label={`选择 ${f.name}`} />
                    {p.canReorder ? <span className="drag-h" title="拖拽排序">⠿</span> : null}
                  </td>
                ) : null}
                {renderFundIdentity(f, pos, cellDeps, showTags, showStatus)}
                {dataCols.map((k) => renderCell(k, f, pos, cellDeps))}
                <td className="col-act" onClick={(e) => e.stopPropagation()}>
                  {/* v1.6.10 P1:桌面行操作 3 按钮(买入/卖出/删除)收口为 ⋯ 菜单,
                      复用移动端已有的 setActionFor sheet(避免维护 2 套 actions UI)。
                      估值列变干净,row 1 一长不抢主信息。 */}
                  <button
                    type="button"
                    className="row-more"
                    aria-label={`${f.name} 操作`}
                    title={isMutualFund(f.code) ? '买入 / 卖出 / 持仓 / 详情 / 删除' : '买入 / 卖出 / 详情 / 删除'}
                    onClick={(e) => p.onOpenAction(f, e.currentTarget.getBoundingClientRect())}
                  >⋯</button>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

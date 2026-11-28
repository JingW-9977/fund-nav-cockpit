import { useCallback, useState } from 'react'
import type { Position } from '../../api/types'
import type { ColKey } from './constants'
import FundsDesktopTable from './table/FundsDesktopTable'
import FundsMobileList from './table/FundsMobileList'
import RowActionSheet from './table/RowActionSheet'
import type { RiskKey } from './table/FundTableCells'
import type { FundsRow, WatchMeta } from './types'
import type { SortAvailability } from './useFundsFilters'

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
  selCodes: Set<string>
  allSelected: boolean
  toggleSel: (code: string) => void
  toggleSelAll: () => void
  /** read_only 不显示无用途的批量选择列。 */
  canSelect?: boolean
  canReorder: boolean
  dragCode: string | null
  setDragCode: (c: string | null) => void
  onReorder: (from: string, to: string) => void
  mask: boolean
  profitAmt: boolean
  riskFilter: null | RiskKey
  toggleRisk: (k: RiskKey) => void
  onSelect: (f: FundsRow) => void
  onBuy: (f: FundsRow) => void
  onSell: (f: FundsRow, p: Position) => void
  /** 未持仓行菜单「录入持仓」。 */
  onSetPosition?: (f: FundsRow) => void
  onDelete: (code: string, name: string) => void
  /** v1.6.12 P2:点 今日收益小标签 → 进抽屉「我的收益」tab(移动端 tooltip 不可见的替代路径)。 */
  onOpenDailyPnl?: (f: FundsRow) => void
}

/** v1.6.11 P1:Funds 列表父编排层。
 *
 *  原 263 行单文件承担 4 件事:renderCell 11-case / 桌面 table / 移动 mrow /
 *  动作 sheet。拆到 table/ 子目录后此处只剩编排:
 *    - actionFor state(桌面 + 移动共用)
 *    - 3 子组件 props 串联
 *    - sheet 条件渲染
 *
 *  v1.6.7:删除二次确认从本地 Modal 收口到 useConfirmDialog —
 *  rowDelete(useFundsActions)负责弹 Modal,这里直接 onDelete 触发即可;
 *  之前 FundsTable 自起 Modal 会与 rowDelete 双弹。
 */
export default function FundsTable(p: Props) {
  // codex P0 #4:行操作携带触发 ⋯ 的 rect → 桌面锚定 popover;移动端 anchor=null → 底部 sheet。
  const [action, setAction] = useState<{ fund: FundsRow; anchor: DOMRect | null } | null>(null)
  const closeMenu = useCallback(() => setAction(null), [])

  return (
    <>
      <FundsDesktopTable
        sorted={p.sorted} posMap={p.posMap} watchMeta={p.watchMeta}
        visibleCols={p.visibleCols} sort={p.sort} toggle={p.toggle} sortAvailability={p.sortAvailability}
        selCodes={p.selCodes} allSelected={p.allSelected}
        toggleSel={p.toggleSel} toggleSelAll={p.toggleSelAll}
        canSelect={p.canSelect}
        canReorder={p.canReorder} dragCode={p.dragCode}
        setDragCode={p.setDragCode} onReorder={p.onReorder}
        mask={p.mask} profitAmt={p.profitAmt}
        riskFilter={p.riskFilter} toggleRisk={p.toggleRisk}
        onSelect={p.onSelect} onOpenAction={(f, anchor) => setAction({ fund: f, anchor: anchor ?? null })}
        onOpenDailyPnl={p.onOpenDailyPnl}
      />
      {/* v1.6.47 codex fold #1:mlist ⋯ 也带 anchor —— 切换断点拆到 768 后 641~768 区间
          mlist 出现在桌面窗口,走锚定 popover;≤640 RowActionSheet isMobile 分支忽略 anchor 仍底部 sheet。 */}
      <FundsMobileList
        sorted={p.sorted} posMap={p.posMap} mask={p.mask}
        onSelect={p.onSelect} onOpenAction={(f, anchor) => setAction({ fund: f, anchor })}
        onOpenDailyPnl={p.onOpenDailyPnl}
      />
      {action ? (
        <RowActionSheet
          actionFor={action.fund}
          anchor={action.anchor}
          pos={p.posMap[action.fund.code]}
          onBuy={p.onBuy} onSell={p.onSell} onSetPosition={p.onSetPosition}
          onSelect={p.onSelect} onDelete={p.onDelete}
          onClose={closeMenu}
        />
      ) : null}
    </>
  )
}

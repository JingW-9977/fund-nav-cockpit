import type { Position } from '../../api/types'
import FundCard from '../../components/FundCard'
import type { FundsRow, WatchMeta } from './types'
import { pendingAddNote } from './utils'

interface Props {
  sorted: FundsRow[]
  posMap: Record<string, Position>
  watchMeta: Record<string, WatchMeta>
  mask: boolean
  profitAmt: boolean
  onSelect: (f: FundsRow) => void
  // #12:与桌面表格 / 移动列表一致 —— 卡片上的 当日收益 / 误差标签点击进抽屉「我的收益」tab。
  //   可选:父级(Funds.tsx)按时序接入,未传时卡片标签降级为纯展示。
  onOpenDailyPnl?: (f: FundsRow) => void
}

// v1.6.40 #3:整卡点击打开详情(onSelect);走势/重仓由抽屉内 tab 切换,卡片不再持这两个入口。
export default function FundsGrid({ sorted, posMap, watchMeta, mask, profitAmt, onSelect, onOpenDailyPnl }: Props) {
  return (
    <div className="fund-grid">
      {sorted.map((f) => f.pending_add ? (
        <div key={f.code} className="fund-card is-pending-add" aria-busy="true">
          <div className="fc-head">
            <div className="fc-title">
              <span className="fc-name" title={f.name}>{f.name}</span>
              <span className="tag tag-pending-add">刚加入</span>
            </div>
          </div>
          <div className="fc-pending-note">{f.code} · {pendingAddNote(f.pending_add)}</div>
        </div>
      ) : (
        <FundCard
          key={f.code}
          fund={f}
          hasPosition={!!posMap[f.code]}
          tags={watchMeta[f.code]?.tags}
          hasDca={!!watchMeta[f.code]?.dca}
          position={posMap[f.code] ?? null}
          mask={mask}
          profitAmt={profitAmt}
          onOpenDetail={() => onSelect(f)}
          onOpenDailyPnl={onOpenDailyPnl ? () => onOpenDailyPnl(f) : undefined}
        />
      ))}
    </div>
  )
}

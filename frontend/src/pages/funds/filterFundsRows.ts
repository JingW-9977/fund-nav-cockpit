import { isDailyExcluded, isQdiiAlphaRisk } from '../../format'
import { isDataMissing } from './rowStatus'
import type { Position } from '../../api/types'
import { groupFromMarketTab, isMarketTab, marketGroupOf } from './market'
import { isModelLowConfidence } from './rowStatus'
import type { FundsRow, WatchMeta } from './types'
import type { PnlQualityFilterKey, RiskKey } from './useFundsFilters'

export interface FilterOptions {
  /** 'all' / 'holding' / 'watch' / 分组名 */
  tab: string
  activeTag: string | null
  /** 已 trim + toLowerCase 后的搜索词;空串忽略 */
  q: string
  riskFilter: null | RiskKey
  pnlQualityFilter: null | PnlQualityFilterKey
  watchMeta: Record<string, WatchMeta>
  posMap: Record<string, Position>
}

/** v1.6.11 P1:Funds 列表过滤纯函数。
 *
 *  从 useFundsFilters useMemo 抽出,签名 (rows, options) → rows。无 hook /
 *  无 closure / 无 useState 依赖,可独立单测(filterFundsRows.test.ts)。
 *
 *  stale 且仍有 estimated_daily_pnl 的基金在 pnlQualityFilter='stale' 下命中
 *  (off_status=stale),这是 v1.6.11 P1-3 review-fix 的核心边界。
 */
export function filterFundsRows(rows: FundsRow[], o: FilterOptions): FundsRow[] {
  return rows.filter((f) => {
    const m = o.watchMeta[f.code]
    // v1.9.16:「全部」tab 已在 v1.8.12 下线,cleared_today 若继续同时排除持仓/自选就会
    // 在清仓当天彻底隐身。持仓 tab 因此保留虚拟「今日已卖」行供用户核对当日卖出；
    // watch tab 仍排除它,市场/汇总与下方状态筛选仍只认当前真实持仓。
    const pos = o.posMap[f.code]
    const isClearedToday = !!pos?.cleared_today
    const isHeldReal = !!pos && !isClearedToday
    if (o.tab === 'holding') { if (!isHeldReal && !isClearedToday) return false }
    else if (o.tab === 'watch') { if (pos) return false }
    // v1.8.3 市场 tab(mkt: 前缀):按后端派生 market_group 过滤,估值缺失行回退 watchMeta 兜底
    // (marketGroupOf),不从市场视图消失。前缀隔离手动 group 名,两套互不干扰。
    // v1.8.12 拍板:市场视图只算持仓(未持仓全归自选 tab)—— 与汇总页市场卡同口径。
    else if (isMarketTab(o.tab)) {
      if (!isHeldReal) return false
      if (marketGroupOf(f, o.watchMeta) !== groupFromMarketTab(o.tab)) return false
    }
    else if (o.tab !== 'all') { if (m?.group !== o.tab) return false }
    if (o.activeTag && !(m?.tags ?? []).includes(o.activeTag)) return false
    // 风险属于基金本身，在当前 tab 内筛选；收益筛选仍只适用于真实持仓。
    // 今日已卖虚拟行不参与这三类筛选。
    if (o.riskFilter) {
      if (isClearedToday) return false
      // v1.8.12 #4 → v1.9.40:'low' 档与汇总「数据状态」/ 行级徽标同口径,统一走
      // rowStatus.isModelLowConfidence(model_confidence,冷启动 verifying 排除),
      // 保证点 chip 的计数与筛出条数一致,且「官净未披露」不会被筛进「低可信」。
      if (o.riskFilter === 'low' && !isModelLowConfidence(f)) return false
      if (o.riskFilter === 'anomaly' && !f.anomaly) return false
      if (o.riskFilter === 'qdii' && !isQdiiAlphaRisk(f)) return false
    }
    if (o.pnlQualityFilter) {
      if (!isHeldReal || isDailyExcluded(pos, f.code)) return false  // 非持仓基金 / 虚拟清仓行不属于任何档
      const est = pos!.estimated_daily_pnl_status
      const off = pos!.official_daily_pnl_status
      // v1.6.58:'locked' 严格指 locked_intraday(今日盘中冻结)。echo_official(昨日同源)
      // 语义不同(非"盘中预估"),不命中本档。
      if (o.pnlQualityFilter === 'locked' && est !== 'locked_intraday') return false
      if (o.pnlQualityFilter === 'live' && est !== 'live_row') return false
      if (o.pnlQualityFilter === 'stale' && off !== 'stale') return false
      if (o.pnlQualityFilter === 'both_missing' && !isDataMissing(f, pos)) return false
    }
    if (o.q && !`${f.name}${f.code}`.toLowerCase().includes(o.q)) return false
    return true
  })
}

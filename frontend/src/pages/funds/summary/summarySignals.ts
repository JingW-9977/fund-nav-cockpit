import { isDailyExcluded } from '../../../format'
import type { Position } from '../../../api/types'
import { isDataMissing, isModelLowConfidence } from '../rowStatus'
import type { FundsRow } from '../types'

export interface SummaryDataStatus {
  /** 近窗实测误差偏大，需要谨慎参考。 */
  lowConfidence: number
  /** 盘中估值与官方收益两条链都没有数据。 */
  missing: number
  /** 与等待官方更新筛选同口径，包含同时需留意的持仓。 */
  waitingUpdate: number
  /** 至少命中一项的持仓数，按代码去重。 */
  total: number
}

type AttentionKind = 'lowConfidence' | 'missing'

/**
 * 首页「数据状态」单一真源。
 *
 * 缺数和低可信只计更优先的一档；官方更新进度是独立维度。
 * 排除已清仓与自选，重复代码只计一次。总数是两组的并集。
 * - `missing`:盘中估值与官方收益两条链今天都没有数据(休市不算)。
 * - `lowConfidence`:**模型**近窗实测误差偏大;「官净未披露」永远不进这一档。
 * - `waitingUpdate`:官方净值滞后的正常等待态。
 */
export function deriveSummaryDataStatus(
  rows: FundsRow[],
  posMap: Record<string, Position>,
): SummaryDataStatus {
  const attention = new Map<string, AttentionKind>()
  const waiting = new Set<string>()
  for (const row of rows) {
    const pos = posMap[row.code]
    if (!pos || pos.cleared_today || isDailyExcluded(pos, row.code)) continue
    if (pos.official_daily_pnl_status === 'stale') waiting.add(row.code)
    if (isDataMissing(row, pos)) {
      attention.set(row.code, 'missing')
    } else if (isModelLowConfidence(row) && !attention.has(row.code)) {
      attention.set(row.code, 'lowConfidence')
    }
  }

  const result: SummaryDataStatus = {
    lowConfidence: 0,
    missing: 0,
    waitingUpdate: waiting.size,
    total: waiting.size,
  }
  for (const [code, kind] of attention) {
    result[kind]++
    if (!waiting.has(code)) result.total++
  }
  return result
}

import type { Position } from '../../../api/types'
import { isDataMissing, isModelLowConfidence } from '../rowStatus'
import type { FundsRow } from '../types'

export interface SummaryDataStatus {
  /** 近窗实测误差偏大，需要谨慎参考。 */
  lowConfidence: number
  /** 盘中估值与官方收益两条链都没有数据。 */
  missing: number
  /** 官方净值尚未更新；海外披露延后时通常只是等待状态。 */
  waitingUpdate: number
  /** 三档互斥后的受影响基金数。 */
  total: number
}

type StatusKind = 'lowConfidence' | 'missing' | 'waitingUpdate'

// v1.9.40 UI-SEMANTICS:缺数排到模型低可信之前 —— 两端都没有数是「现在读不到真实
// 情况」,比「读得到但模型不够准」更需要先处理;与行级徽标 rowStatus 的优先级一致。
const STATUS_PRIORITY: Record<StatusKind, number> = {
  missing: 1,
  lowConfidence: 2,
  waitingUpdate: 3,
}

/**
 * 首页「数据状态」单一真源。
 *
 * 每只当前持仓最多进入一档，优先级为两端缺 > 模型低可信 > 待更新，避免同一只基金在
 * 首页重复计数。cleared_today 与没有 position 的自选基金不参与。
 *
 * 三档口径(与行级徽标共用 rowStatus 判定,避免首页数字与行内徽标对不上):
 * - `missing`:盘中估值与官方收益两条链今天都没有数据(休市不算)。
 * - `lowConfidence`:**模型**近窗实测误差偏大;「官净未披露」永远不进这一档。
 * - `waitingUpdate`:官方净值滞后的正常等待态。
 */
export function deriveSummaryDataStatus(
  rows: FundsRow[],
  posMap: Record<string, Position>,
): SummaryDataStatus {
  const byCode = new Map<string, StatusKind>()
  for (const row of rows) {
    const pos = posMap[row.code]
    if (!pos || pos.cleared_today) continue
    let kind: StatusKind | null = null
    if (isDataMissing(row, pos)) {
      kind = 'missing'
    } else if (isModelLowConfidence(row)) {
      kind = 'lowConfidence'
    } else if (pos.official_daily_pnl_status === 'stale') {
      kind = 'waitingUpdate'
    }
    const previous = byCode.get(row.code)
    if (kind && (!previous || STATUS_PRIORITY[kind] < STATUS_PRIORITY[previous])) {
      byCode.set(row.code, kind)
    }
  }

  const result: SummaryDataStatus = {
    lowConfidence: 0,
    missing: 0,
    waitingUpdate: 0,
    total: byCode.size,
  }
  for (const kind of byCode.values()) result[kind]++
  return result
}

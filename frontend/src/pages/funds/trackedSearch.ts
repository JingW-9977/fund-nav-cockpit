import type { Position } from '../../api/types'
import type { FundsRow, WatchMeta } from './types'
import { fallbackRow } from './utils'

/** 首笔官净未到时只有持仓身份。估值缺失和资金重建分别标记，统计仍用原始持仓表。 */
export function positionsForDisplay(
  positions: Record<string, Position>, watchMeta: Record<string, WatchMeta>, rebuilding = false,
): Record<string, Position> {
  const display = { ...positions }
  for (const [code, meta] of Object.entries(watchMeta)) {
    if (!meta.has_position || display[code]) continue
    display[code] = {
      code, name: meta.name || code, unpriced: true, refresh_pending: rebuilding,
      shares: null, cost: null, nav: null, market_val: null, total_cost: null,
      pnl_rate: null, pnl_method: 'unavailable', est_rate: null, holding_days: null,
      is_today_real: null, tags: null, weight_pct: null,
      pending: !!(meta.pending_buy_count || meta.pending_sell_count),
      mutual_unchecked_count: meta.mutual_unchecked_count,
      pending_buy_count: meta.pending_buy_count, pending_buy_amount: rebuilding ? null : meta.pending_buy_amount,
      pending_sell_count: meta.pending_sell_count,
      failed_pending_count: meta.failed_pending_count,
    }
  }
  return display
}

/** 搜索已有基金覆盖持仓和全部自选；估值暂缺的零份额自选仅补到搜索索引。 */
export function buildTrackedSearchRows(
  rows: FundsRow[],
  watchMeta: Record<string, WatchMeta>,
): Map<string, FundsRow> {
  const tracked = new Map(rows.map((row) => [row.code, row]))
  for (const [code, meta] of Object.entries(watchMeta)) {
    if (tracked.has(code)) continue
    tracked.set(code, {
      ...fallbackRow({
        code, name: meta.name || code, market_val: null, pnl_rate: null,
        weight_pct: null,
      }),
      region: meta.region ?? null,
      market_group: meta.market_group ?? null,
      today_amt: null,
      pnl_amount: null,
      daily_pnl_error: null,
      pending_buy_count: meta.pending_buy_count ?? 0,
      mutual_unchecked_count: meta.mutual_unchecked_count,
    })
  }
  return tracked
}

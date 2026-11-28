import type { FundsRow, WatchMeta } from './types'
import { fallbackRow } from './utils'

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
    })
  }
  return tracked
}

import { HOLDING_ONLY_COL_KEYS, type ColKey } from './constants'
import { isMarketTab } from './market'

/** 当前列表是否需要持仓类列(当日收益 / 持有收益 / 持仓金额等)。
 *  自选页只含未持仓行；自定义分组按当前列表实际行判断 —— 一只持仓(含今日已卖虚拟行)都没有时，
 *  这些列只剩整列「—」占位，收起后把宽度还给名称与行情列。持仓页与市场页恒为持仓行。 */
export function holdingColumnsApplicable(tab: string, rows: ReadonlyArray<{ code: string }>, posMap: Record<string, unknown>): boolean {
  if (tab === 'watch') return false
  if (tab === 'holding' || isMarketTab(tab)) return true
  return rows.some((row) => !!posMap[row.code])
}

/** 按适用性过滤列偏好；不改写用户保存的勾选集合，回到有持仓的列表时原样恢复。 */
export function applicableColumns(cols: readonly ColKey[], holdingApplicable: boolean): ColKey[] {
  return holdingApplicable ? [...cols] : cols.filter((k) => !HOLDING_ONLY_COL_KEYS.has(k))
}

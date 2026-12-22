import type { PortfolioReturnsPayload } from '../../../api/types'

export interface DataNote { key: string; label: string; detail: string }

type Quality = PortfolioReturnsPayload['quality']

// 后端 `degraded_reasons`(core/portfolio_returns.py)每只基金只留一个主因；同时存在的原因靠另外三份名单补全:
// nav_unavailable_codes(历史官净取不到)、earnings_degraded_codes(流水或份额近似)、mutual_gap_codes(互认收益待核)。
const APPROXIMATE = new Set([
  'opening_shares_inferred', 'transactions_do_not_reconcile', 'cash_flow_date_adjusted',
  'dividend_reinvestment_inferred', 'inferred',
])
const UNREADABLE = new Set([
  'current_shares_unreadable', 'history_container_invalid', 'history_entry_invalid',
  'pending_sells_container_invalid', 'pending_sells_entry_invalid', 'failed_pending_container_invalid',
  'failed_pending_entry_invalid', 'pending_sell_entry_invalid', 'missing_timeline_anchor', 'unavailable',
])

export interface DegradedGroups {
  /** 历史官净取不到，也没有最近官净可作本金 */
  navMissing: number
  /** 历史官净取不到，本金用最近一份官净 */
  navFallback: number
  /** 交易日缺官净，之后累计留空 */
  cashFlowNav: number
  /** 期初份额倒推、流水不平等 */
  approximate: number
  /** 流水读不出，区间留空 */
  unreadable: number
  unknown: number
}

/** 按实际原因归类，每类内每只基金只计一次；一只基金确有两种原因时两类各计一次。互认待核另有专用提示，不在这里计。 */
export function groupDegraded(quality: Quality): DegradedGroups {
  const groups: DegradedGroups = { navMissing: 0, navFallback: 0, cashFlowNav: 0, approximate: 0, unreadable: 0, unknown: 0 }
  const nav = new Set(quality.nav_unavailable_codes)
  const approx = new Set(quality.earnings_degraded_codes)
  const mutual = new Set(quality.mutual_gap_codes ?? [])
  for (const code of new Set([...quality.degraded_codes, ...nav, ...approx])) {
    const reason = Object.prototype.hasOwnProperty.call(quality.degraded_reasons, code) ? quality.degraded_reasons[code] : ''
    let known = mutual.has(code) || reason === 'mutual_return_unverified'
    const add = (key: keyof DegradedGroups) => { groups[key] += 1; known = true }
    if (reason === 'nav_history_unavailable_fallback_exposure') add('navFallback')
    else if (reason === 'nav_history_unavailable' || nav.has(code)) add('navMissing')
    if (reason === 'cash_flow_nav_missing') add('cashFlowNav')
    if (approx.has(code) || APPROXIMATE.has(reason)) add('approximate')
    if (UNREADABLE.has(reason)) add('unreadable')
    if (!known) groups.unknown += 1
  }
  return groups
}

const GROUP_TEXT: [keyof DegradedGroups, string, string][] = [
  ['cashFlowNav', '交易日净值缺失', '买入或卖出当天缺少官方净值，无法区分交易前后的收益。从该日起累计收益留空，等官方净值补齐后重算。'],
  ['navMissing', '官方净值资料不足', '历史官方净值暂时没有取到，这些基金的收益没有计入，资料补齐后重算。'],
  ['navFallback', '官方历史不足', '历史官方净值暂时没有取到，本金使用已有官净，这些基金的收益没有计入。'],
  ['approximate', '流水或份额近似', '期初份额靠倒推，或买卖流水与当前份额对不上，按已有记录近似计算。'],
  ['unreadable', '流水不完整', '部分交易或份额资料读不出来，无法可靠计算的收益区间保持留空。'],
  ['unknown', '部分数据近似或缺失', '这些基金的资料不完整，结果仅供参考，资料补齐后重算。'],
]

/** 收益曲线的数据说明:只列实际出现的原因，不把所有降级都说成流水需要推断；未登记的原因给通用说法，不显示内部代号。 */
export function degradedNotes(quality: Quality | null | undefined): DataNote[] {
  if (!quality) return []
  const groups = groupDegraded(quality)
  return GROUP_TEXT.filter(([key]) => groups[key] > 0)
    .map(([key, label, detail]) => ({ key: `degraded-${key}`, label: `${label} ${groups[key]} 只`, detail }))
}

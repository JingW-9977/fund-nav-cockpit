import { formatDecimal } from '../../../decimal'
import type { Num, Position, ValuationFund } from '../../../api/types'
import { isDailyExcluded, isMutualFund, isNavOnly, toFixedHalfUp, toNum } from '../../../format'
import type { WatchMeta } from '../types'
import { displayPreviewPnl, formatDateSpan, holdingPnlRate, summableHoldingPnl } from '../utils'

// 一个分组(全部 / 手动分组 / 市场桶)的概览统计:涨跌家数 + 账户资产 + 持有收益 + 当日收益。
// v1.8.3:从 SummaryView 抽出共用,供汇总页分组卡 + 市场卡 + 桌面市场汇总条(MarketSummaryBar)同口径复用。
export interface GroupStat {
  key: string
  name: string
  count: number
  up: number
  down: number



  watchCount: number
  /** 账户资产:持仓行官方市值之和；本卡持仓都尚无官方净值(都没有持仓行)时为 null(显示「—」)。 */
  assets: number | null
  /** 份额 > 0 却没有持仓行(尚无官方净值)的本卡持仓只数：账户资产与持有收益都不含它们(见 heldCodes)。 */
  unpricedCount: number
  /** 持有收益:只含有可用官方持有收益的当前持仓(v1.12.16 #12);持仓全部缺失为 null(显示「—」),
   *  组内无持仓为 0。 */
  pnlAmt: Num
  /** 分母与金额同一批持仓(有可用持有收益者的成本);部分确认时只代表已确认部分，不冒充全组收益率。 */
  pnlPct: number | null
  /** 缺可用持有收益的当前持仓只数：持仓行算不出(缺值 / 后端标 unavailable)，或份额 > 0 却没有持仓行
   *  (从未取到官方净值时后端持仓与估值都跳过它，见 heldCodes)。>0 且 pnlAmt 非 null 即「部分确认」。 */
  navOnlyCount: number
  mutualPendingCount: number
  pnlMissingCount: number
  todayAmt: number | null
  todayPct: number | null
  /** v1.15.3:当前持仓里今日金额缺值的只数(preview 口径为估值缺失,booked 口径为今晚尚未入账；
   *  份额 > 0 却没有持仓行的也算)。>0 且 todayAmt 非 null 时卡片标「部分」，金额只含其余持仓。 */
  todayMissingCount: number
  /** v1.12.39:与 todayAmt 同一批持仓、同一口径(preview 或 booked)里为正 / 为负的部分之和与只数；
   *  0 与缺值两边都不计。首页「今日预估」的盈亏金额条用。 */
  todayGain: number
  todayLoss: number
  todayGainCount: number
  todayLossCount: number
  /** v1.9.15 行级 preview;v1.9.20 起当晚入账(booked_date == 北京今日)切 booked。 */
  todayKind: 'preview' | 'booked'
  todayLabel: string
  todayTitle?: string
  /** 持有收益/账户资产采用的最新官方净值日期范围。 */
  officialDate: string | null
  /** 今日预估各行对应净值日范围（海外可能与 A 股不同）。 */
  todayDate: string | null
}

/** v1.12.16 #12:watchlist 里份额 > 0 的本卡基金代码(持仓真源，含没有持仓行的)，供 computeStat 的 heldCodes。 */
export function heldCodesOf(watchMeta: Record<string, WatchMeta>, member: (meta: WatchMeta) => boolean): string[] {
  return Object.entries(watchMeta).filter(([, meta]) => meta.has_position && member(meta)).map(([code]) => code)
}

/** v1.12.16:「尚无官方净值」的悬停说明(首页头条总资产、汇总卡与市场上下文条的账户资产共用)。 */
export function unpricedTitle(count: number, metric: string, allMissing: boolean): string {
  return allMissing
    ? `${count} 只持仓尚无官方净值，暂无法计算${metric}与持有收益`
    : `${count} 只持仓尚无官方净值(份额已记账，等首个净值公布)，未计入${metric}与持有收益`
}

/** v1.12.16:首页头条与汇总卡同一判据的组合级持仓覆盖(后端汇总只合计持仓行)。
 *  unpriced:份额 > 0 却没有持仓行(尚无官方净值，后端持仓、估值与汇总都不含它)；
 *  priced:有持仓行的当前持仓只数；pnlMissing:unpriced 加上持仓行算不出持有收益的(缺值 / unavailable)。 */
export function holdingCoverage(posMap: Record<string, Position>, watchMeta: Record<string, WatchMeta>): {
  unpriced: number
  priced: number
  pnlMissing: number
} {
  const unpriced = heldCodesOf(watchMeta, () => true).filter((code) => !posMap[code]).length
  let priced = 0, rowMissing = 0
  for (const p of Object.values(posMap)) {
    if (p.cleared_today) continue
    priced++
    if (summableHoldingPnl(p) === null) rowMissing++
  }
  return { unpriced, priced, pnlMissing: unpriced + rowMissing }
}

/** v1.12.16 #12:持有收益缺失 / 部分确认的悬停说明(汇总页卡片与市场上下文条共用)。 */
export function pnlCoverageTitle(s: Pick<GroupStat, 'pnlAmt' | 'pnlMissingCount'> & { mutualPendingCount?: number }): string | undefined {
  if (s.mutualPendingCount && s.mutualPendingCount === s.pnlMissingCount) {
    return `${s.mutualPendingCount} 只互认基金实收分红待核对，市值已计入，持有收益暂未计入`
  }
  if (s.pnlAmt === null) return '持仓暂无可用持有收益(缺官方净值或持仓成本资料)'
  if (s.pnlMissingCount > 0) {
    return `${s.pnlMissingCount} 只持仓暂无可用持有收益(缺官方净值或持仓成本资料)，金额与收益率只含其余已确认持仓`
  }
  return undefined
}

/** v1.15.3:今日金额缺失 / 部分的悬停说明(汇总页卡片与市场上下文条共用)。全部有值时返回 undefined。 */
export function todayCoverageTitle(s: Pick<GroupStat, 'todayAmt' | 'todayMissingCount' | 'todayKind'>): string | undefined {
  if (s.todayMissingCount <= 0 || s.todayAmt === null) return undefined
  return s.todayKind === 'booked'
    ? `${s.todayMissingCount} 只持仓今晚尚未入账(等净值披露)，金额只含已入账部分`
    : `${s.todayMissingCount} 只持仓今日预估缺失，金额只含其余持仓`
}

function previewCopy(name: string, booking = false): { label: string; title: string } {
  if (booking) {
    return {
      label: '入账日预估',
      title: '今天已入账收益，加预计今天更新的同净值日预估；只用于预览，不计入持有收益',
    }
  }
  if (name === 'A股') {
    return {
      label: '今日预估',
      title: 'A股按当日官方净值（已披露时）或实时/锁定估值求和；不计入持有收益',
    }
  }
  if (name === '海外') {
    return {
      label: '今日预估',
      title: '海外按最近已收盘 session 对应净值日求和；未披露部分只是今日预估，不计入持有收益',
    }
  }
  return {
    label: '今日预估',
    title: '组内按各基金 preview_nav_date 求和；可能包含不同净值日，不计入持有收益',
  }
}

export function computeStat(
  key: string,
  name: string,
  funds: ValuationFund[],
  posMap: Record<string, Position>,
  // v1.9.20:今晚披露批次已开始入账(summary.booked_date == 北京今日,调用方用
  // isBookedToday 算一次传入)→ 卡片当日收益切行级 booked 求和,与头条主数同步换挡

  // 默认 false 维持 v1.9.15 preview(白天)。
  bookedIsToday: boolean = false,
  portfolioTotalCost?: number | null,
  // v1.12.16 #12 Review R1:本卡持仓代码(watchlist has_position，见 heldCodesOf)。份额 > 0 却没有持仓行的
  // 基金(从未取到官方净值时后端 positions 与估值结果都跳过它，常不在 funds 里)也是持仓：计缺失、不算自选。
  // 不传则只看持仓行(今日焦点只用当日预估，不显示持有收益)。
  heldCodes?: readonly string[],
): GroupStat {
  let up = 0, down = 0, assets = 0, watchCount = 0, pricedCount = 0
  let confirmedCents: bigint | null = null
  let ratesKnown = true
  let legacyPnl = 0, weightedRate = 0, pnlCost = 0, pnlCount = 0, pnlMissingCount = 0
  const heldWithoutRow = new Set((heldCodes ?? []).filter((code) => !posMap[code]))
  const officialDates: Array<string | null | undefined> = []
  const todayDates: Array<string | null | undefined> = []
  // v1.9.15:行级 preview(后端持仓行恒带)是白天单一真源。v1.9.20:booked_date==今日
  // (bookedIsToday 入参)且行上挂了 booked 字段时，booked 反超 preview 成为当晚主口径 ——
  // useBooked 在求和分支与 todayKind 保持同源。booked 字段只在账本有入账日时才挂(冷启动不挂)。
  const hasBookedField = funds.some((f) => {
    const p = posMap[f.code]
    return !isDailyExcluded(p, f.code) && !!p && !p.cleared_today && p.booked_daily_pnl !== undefined
  })
  const useBooked = bookedIsToday && hasBookedField
  const hasBookingPreview = funds.some((f) => {
    const p = posMap[f.code]
    return !isDailyExcluded(p, f.code) && !!p?.booking_preview && !p.cleared_today
  })
  // 百分比分母统一用参与今日收益的组合成本；卡片金额仍只含该卡已有值，因此该比率表达
  // “该市场/分组收益对参与组合成本的贡献”，可跨卡相加，不是卡内收益率。
  let navOnlyCount = [...heldWithoutRow].filter((code) => isDailyExcluded(posMap[code], code)).length
  let mutualPendingCount = 0
  let todayAmt = 0, todayBase = 0, hasToday = false, todayMissingCount = 0
  let todayGain = 0, todayLoss = 0, todayGainCount = 0, todayLossCount = 0
  const addToday = (value: number, positionCost: number) => {
    todayAmt += value
    todayBase += positionCost
    hasToday = true
    if (value > 0) { todayGain += value; todayGainCount++ } else if (value < 0) { todayLoss += value; todayLossCount++ }
  }
  for (const f of funds) {
    const er = isNavOnly(f) ? null : toNum(f.est_rate)
    if (er !== null && er > 0) up++
    else if (er !== null && er < 0) down++
    const p = posMap[f.code]
    if ((!p || p.cleared_today) && !heldWithoutRow.has(f.code)) watchCount++
    // cleared_today 是 shares=0 的今日清仓虚拟行:保留在分组涨跌家数/watchCount 中，
    // 但不是当前持仓，不能把 sell drift 混入账户资产/持有收益/当日收益。
    if (p && !p.cleared_today) {
      const mv = toNum(p.market_val) ?? 0
      const positionCost = toNum(p.total_cost) ?? 0
      assets += mv
      pricedCount++
      // 官方持有收益逐只按分求和。收益率仍用未舍入的官方收益率加权。
      // v1.12.16 #12:算不出的(缺值 / unavailable 兼容 0)不按 0 计入，其成本也不进收益率分母。
      const holdingPnl = summableHoldingPnl(p)
      if (holdingPnl === null) {
        pnlMissingCount++
        if (isMutualFund(f.code)) mutualPendingCount++
      } else {
        if (typeof holdingPnl === 'string') {
          confirmedCents = (confirmedCents ?? 0n) + BigInt(holdingPnl.replace('.', ''))
        } else {
          legacyPnl += holdingPnl
        }
        const rate = holdingPnlRate(p)
        if (rate === null) ratesKnown = false
        else weightedRate += rate * positionCost
        pnlCost += positionCost
        pnlCount++
      }
      if (holdingPnl !== null || !isMutualFund(f.code)) officialDates.push(p.official_nav_date)
      if (isDailyExcluded(p, f.code)) {
        navOnlyCount++
        continue
      }
      if (useBooked) {
        const b = p.booked_daily_pnl
        todayDates.push(...(p.booked_nav_dates ?? []))
        if (b !== null && b !== undefined) addToday(b, positionCost)
        else todayMissingCount++
      } else {
        const preview = displayPreviewPnl(p)
        if (p.booking_preview) todayDates.push(...p.booking_preview.nav_dates)
        else if (preview) todayDates.push(preview.navDate)
        if (preview && preview.value !== null) addToday(preview.value, positionCost)
        // 已入账的部分仍计入合计，有金额也可能还缺目标日。
        if (preview?.value == null || p.booking_preview?.complete === false) todayMissingCount++
      }
    }
  }
  pnlMissingCount += heldWithoutRow.size
  todayMissingCount += [...heldWithoutRow].filter((code) => !isDailyExcluded(posMap[code], code)).length
  // 旧快照沿用原合计。混合响应只对旧值小计做一次到分的转换。
  let pnlAmt: Num = pnlCount > 0 || pnlMissingCount === 0 ? legacyPnl : null
  if (confirmedCents !== null) {
    // 大额旧数值可能以科学计数法输出。整数直接转分，避免将指数文本传给 BigInt。
    const legacyCents = Number.isInteger(legacyPnl)
      ? BigInt(legacyPnl) * 100n : BigInt(toFixedHalfUp(legacyPnl, 2).replace('.', ''))
    pnlAmt = formatDecimal({ digits: confirmedCents + legacyCents, scale: 2 })
  }
  const todayKind = useBooked ? 'booked' : 'preview'
  const copy = useBooked
    ? { label: '当日收益(入账)', title: '按披露日入账口径(对齐招行)' }
    : previewCopy(name, hasBookingPreview)
  const todayValue = hasToday ? todayAmt : null
  const todayDenominator = portfolioTotalCost === undefined ? todayBase : portfolioTotalCost
  return {
    key, name, up, down, watchCount,
    // 只数 = 本卡基金与「份额 > 0 却没有持仓行」的持仓取并集去重(后者常不在 funds 里，见 heldCodes 说明)，
    // 与「另有 N 只持仓尚无官方净值」的提示和组合持仓数一致。
    count: new Set([...funds.map((f) => f.code), ...heldWithoutRow]).size,
    assets: heldWithoutRow.size > 0 && pricedCount === 0 ? null : assets,
    unpricedCount: heldWithoutRow.size,
    pnlAmt,
    pnlPct: ratesKnown && pnlAmt !== null && pnlCost > 0 ? weightedRate / pnlCost : null,
    pnlMissingCount, mutualPendingCount, navOnlyCount,
    todayAmt: todayValue,
    todayMissingCount,
    todayPct: hasToday && todayDenominator !== null && todayDenominator > 0
      ? (todayAmt / todayDenominator) * 100 : null,
    todayGain, todayLoss, todayGainCount, todayLossCount,
    todayKind,
    todayLabel: copy.label,
    todayTitle: navOnlyCount ? `${copy.title}，未纳入 ${navOnlyCount} 只互认基金` : copy.title,
    officialDate: formatDateSpan(officialDates),
    todayDate: formatDateSpan(todayDates),
  }
}

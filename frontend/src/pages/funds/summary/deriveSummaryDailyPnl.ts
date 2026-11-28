import type { PortfolioSummary } from '../../../api/types'
import { PREVIEW_FILTER_KEYS, previewCounts, previewStatusFor, type PreviewFilterKey } from '../../../previewStatus'

/** 头条数字 tooltip 的各档称呼(沿用「官方」等既有措辞);Record 强制新增预览档时同步补齐。 */
const VALUE_TITLE_LABELS: Record<PreviewFilterKey, string> = {
  official: '官方', live: '实时', locked: '锁定', estimate: '均值估算', pending: '待披露', closed: '休市', missing: '缺失',
}

/** 组合头条「当日收益」派生(首页焦点卡与列表页精简条共用，两处同源同值)。
 *
 *  后端 summary 恒带 preview 契约与 booked_* 字段(api_service.get_portfolio_payload 全键投影),
 *  头条只有两态:
 *    1. 北京时间 19:30 起且 booked_date == 北京今日(今晚披露批次已开始入账)→「今日收益(入账)」,
 *       主数 = booked_daily_pnl;
 *    2. 其余(含 19:30 前、账本冷启动 booked_date=null)→「今日预估」,主数 = preview_daily_pnl(可为 null)。
 *  v1.12.13 删除老后端回退:按 daily_pnl_*_count 的四态派生、mixed / dual-with-est-chip 版式、
 *  历史入账日主位以及行级今日合计兜底。
 */
export interface DailyPnlSummaryView {
  kind: 'preview' | 'booked'
  mainLabel: string
  mainValue: number | null           // null → 渲染端显示「—」/「--」
  mainTitle: string                  // 大字 title tooltip(口径说明)
  mainValueTitle: string             // 数字 title tooltip(时点 / 只数)
}

/** v1.12.44:北京墙钟此刻的日期(ISO)与当日分钟数。booked_date 是后端北京时间生成的,「今日」与
 *  「几点」都必须同钟 —— 浏览器在非 UTC+8 时区跨零点会把北京今日事件错标成历史日。now 供测试注入。 */
export function bjtNow(now: Date | number = Date.now()): { iso: string; minutes: number } {
  const ms = typeof now === 'number' ? now : now.getTime()
  const bjt = new Date(ms + 8 * 3600 * 1000)   // 平移到 UTC+8 后只读 UTC 字段，与宿主时区无关
  const iso = `${bjt.getUTCFullYear()}-${String(bjt.getUTCMonth() + 1).padStart(2, '0')}-${String(bjt.getUTCDate()).padStart(2, '0')}`
  return { iso, minutes: bjt.getUTCHours() * 60 + bjt.getUTCMinutes() }
}

/** v1.9.20:北京墙钟「今日」ISO 日期(见 bjtNow)。todayIso 供测试注入。 */
export function bjtTodayIso(todayIso?: string): string {
  if (todayIso) return todayIso
  return bjtNow().iso
}

 





export const BOOKED_HEADLINE_FROM_MINUTES = 19 * 60 + 30

 



export function isBookedToday(summary: PortfolioSummary, now?: Date | number): boolean {
  const bookedDate = summary.booked_date ?? null
  const bookedAmt = summary.booked_daily_pnl ?? null
  if (bookedDate === null || bookedAmt === null) return false
  const clock = bjtNow(now)
  return bookedDate === clock.iso && clock.minutes >= BOOKED_HEADLINE_FROM_MINUTES
}

export function deriveSummaryDailyPnl(summary: PortfolioSummary, now?: Date | number): DailyPnlSummaryView {
  // v1.9.20:当晚入账反超 preview —— 主数 = 当日新披露官方收益之和(对齐招行,逐笔落账逐步长齐)。
  if (isBookedToday(summary, now)) {
    const bookedN = summary.booked_count ?? 0
    const unbooked = summary.booked_missing_count ?? 0
    return {
      kind: 'booked',
      mainLabel: '今日收益(入账)',
      mainValue: summary.booked_daily_pnl ?? null,
      mainTitle: '按披露日入账口径(对齐招行/券商):当日新披露的官方净值收益之和;'
        + '海外基金净值披露滞后,计入披露当天。盘中模型估算不进主数。',
      mainValueTitle: `${summary.booked_date ?? ''} 入账 ${bookedN} 只${unbooked > 0 ? `,待披露 ${unbooked} 只` : ''}`,
    }
  }

  // v1.9.15 组合估值预览:「全部 missing」也是有效契约,显示「今日预估 —」,不回落到昨日入账主位。
  // 主数有意是跨净值日的组合预览：A 股今日 + 海外最近已收盘 session；日期归属由
  // positions[*].preview_nav_date 显式承载。缺失数留在 tooltip / 数据状态。
  // v1.12.36 Review P2:各档计数走共享 previewCounts / PREVIEW_FILTER_KEYS,新增预览档时 tooltip 不再漏档。
  const counts = previewCounts(summary)
  const asOf = summary.booking_preview?.as_of ?? summary.preview_as_of ?? '未知'
  // 海外分场累计:待披露里含在途美股场的只数(北京零点后在途场已计入)与缺汇率参考态只数，0 不显示。
  const inflight = summary.booking_preview ? 0 : summary.preview_inflight_count ?? 0
  const reference = summary.booking_preview ? 0 : summary.preview_reference_count ?? 0
  const pendingNotes = [
    ...(inflight > 0 ? [`含在途 ${inflight} 只`] : []),
    ...(reference > 0 ? [`含参考 ${reference} 只`] : []),
  ]
  const pendingText = pendingNotes.length > 0
    ? `待披露 ${counts.pending} 只（${pendingNotes.join('，')}）`
    : `待披露 ${counts.pending} 只`
  const valueTitleLabels = summary.booking_preview
    ? { ...VALUE_TITLE_LABELS, closed: previewStatusFor(summary).closed.label } : VALUE_TITLE_LABELS
  const countText = PREVIEW_FILTER_KEYS
    .map((key) => (key === 'pending' ? pendingText : `${valueTitleLabels[key]} ${counts[key]} 只`))
    .join(' · ')
  return {
    kind: 'preview',
    mainLabel: summary.booking_preview ? '今日预估（按入账日）' : '今日预估',
    mainValue: summary.booking_preview ? summary.booking_preview.amount : summary.preview_daily_pnl ?? null,
    mainTitle: summary.booking_preview ? '已入账的官方收益，加预计今天更新但尚未确认的同净值日预估；只用于预览，不计入持有收益。' : 'A股按当日实时/锁定估值；债基无实时行情时按近期官方涨幅均值估算；海外按对应净值日的分场累计估值（晚间只到已收盘场，北京零点后含在途场）。只用于今日预估，不计入持有收益；持有收益仅随官方净值记账更新。',
    mainValueTitle: `预览时点 ${asOf} · ${countText}`,
  }
}

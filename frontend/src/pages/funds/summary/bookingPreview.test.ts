import { describe, expect, it } from 'vitest'
import type { BookingPreview, PortfolioSummary, Position, ValuationFund } from '../../../api/types'
import { bulkPendingNote, clearedPreviewNote, pendingDeleteNote, summaryPnlAmount, displayDailyPnl, displayPreviewPnl, dailyPnlTooltip } from '../utils'
import { deriveSummaryDailyPnl } from './deriveSummaryDailyPnl'
import { computeStat } from './computeGroupStat'
import { previewCounts, previewStatusFor } from '../../../previewStatus'

const booking: BookingPreview = {
  amount: -18.45, date: '2025-04-24', nav_dates: ['2025-04-23'], target_nav_date: '2025-04-23',
  kind: 'official', complete: true, reason: null, policy: { lag: 1, status: 'identified', sample_count: 11 },
}
const position = { code: '998210', preview_daily_pnl: 26, preview_nav_date: '2025-04-24',
  preview_kind: 'locked', estimated_daily_pnl: 26, booking_preview: booking } as Position

describe('按入账日预览', () => {
  it('列表和分组使用同一日期金额，仍保留独立的行情估值', () => {
    expect(displayDailyPnl(position)).toMatchObject({ value: -18.45, date: '2025-04-23', label: '入账确认' })
    expect(displayPreviewPnl(position)).toEqual({ value: -18.45, kind: 'official', navDate: '2025-04-23' })
    expect(position.preview_daily_pnl).toBe(26)
    expect(dailyPnlTooltip(position)).toContain('通常 T+1 更新（近 11 次入账记录）')
  })
  it('说明档位依据：入账记录、官方最新净值日期、基金类型暂定', () => {
    const withPolicy = (policy: typeof booking.policy & {
      source?: 'ledger' | 'ledger_saved' | 'snapshot' | 'official_type' | null }) =>
      dailyPnlTooltip({ ...position, booking_preview: { ...booking, policy } })
    expect(withPolicy({ lag: 1, status: 'identified', sample_count: 12, source: 'ledger' })).toContain('（近 12 次入账记录）')
    expect(withPolicy({ lag: 0, status: 'identified', sample_count: 0, source: 'snapshot' }))
      .toContain('通常当天更新（按官方最新净值日期判定）')
    expect(withPolicy({ lag: 1, status: 'identified', sample_count: 2, source: 'official_type' }))
      .toContain('通常 T+1 更新（按基金类型暂定，当晚复核）')
    // 入账记录已过保留期、沿用此前存档的档位：不显示「近 0 次」
    expect(withPolicy({ lag: 2, status: 'identified', sample_count: 0, source: 'ledger_saved' }))
      .toContain('通常 T+2 更新（按此前的入账记录）')
    const learning = withPolicy({ lag: null, status: 'learning', sample_count: 0, source: null })
    expect(learning).toContain('更新节奏识别中')
    expect(learning).not.toContain('（）')
    expect(learning).not.toContain('有效样本')
  })
  it('目标净值日休市显示「休市」与已知 0，不写成无预计更新或缺失', () => {
    const p = { ...position, preview_kind: 'closed' as const, preview_daily_pnl: 0, booking_preview: { ...booking,
      amount: 0, kind: 'closed' as const, nav_dates: [], target_nav_date: '2025-04-18', reason: 'market_closed' } }
    expect(displayDailyPnl(p)).toMatchObject({ value: 0, kind: 'closed', label: '休市' })
    expect(displayPreviewPnl(p)?.value).toBe(0)
    expect(dailyPnlTooltip(p)).toContain('按入账日预览 · 休市')
    const idle = { ...p, booking_preview: { ...p.booking_preview, reason: null } }
    expect(displayDailyPnl(idle).label).toBe('无预计更新')
  })
  it('新基金缺样不回退到另一天的实时金额', () => {
    const p = { ...position, booking_preview: { ...booking, amount: null, kind: 'missing' as const,
      complete: false, policy: { lag: null, status: 'learning' as const, sample_count: 2 } } }
    expect(displayDailyPnl(p)).toMatchObject({ value: null, label: '识别中' })
    expect(displayPreviewPnl(p)?.value).toBeNull()
  })
  it('头条白天显示入账日预览，晚间仍以实际入账为主', () => {
    const summary = { total_market: 100, total_cost: 100, total_rate: 0, preview_daily_pnl: 34.75,
      booked_daily_pnl: 29.50, booked_date: '2025-04-24', booking_preview: {
        amount: 29.50, pct: 1, date: '2025-04-24', as_of: '2025-04-24T18:00:00+08:00',
        missing_count: 0, learning_count: 0, complete: true, counts: { official: 17 },
      } } as PortfolioSummary
    expect(deriveSummaryDailyPnl(summary, new Date('2025-04-24T18:00:00+08:00')))
      .toMatchObject({ mainValue: 29.50, mainLabel: '今日预估（按入账日）' })
    expect(deriveSummaryDailyPnl(summary, new Date('2025-04-24T21:00:00+08:00')))
      .toMatchObject({ kind: 'booked', mainValue: 29.50 })
    expect(previewCounts(summary).official).toBe(17)
  })
  it('部分确认的已知金额仍展示，并提示缺口', () => {
    const p = { ...position, booking_preview: { ...booking, complete: false } }
    expect(displayDailyPnl(p)).toMatchObject({ value: -18.45, label: '部分确认' })
    expect(dailyPnlTooltip(p)).toContain('金额仅含已有部分')
  })
})



it('历史已入账目标不冒充今日确认零收益，也不污染市场日期', () => {
  const p = { ...position, shares: 100, market_val: 100, total_cost: 100, pnl_rate: 0,
    booking_preview: { ...booking, amount: 0, kind: 'closed' as const, nav_dates: [], reason: 'already_booked' } }
  expect(displayDailyPnl(p)).toMatchObject({ value: 0, kind: 'closed', label: '无新入账', date: null })
  expect(displayPreviewPnl(p)?.navDate).toBeNull()
  expect(dailyPnlTooltip(p)).toContain('目标日已于此前入账')
  expect(dailyPnlTooltip(p)).not.toContain('2025-04-23')
  const row = { code: p.code, name: '测试基金' } as ValuationFund
  const stat = computeStat('asia', '亚太', [row], { [p.code]: p }, false)
  expect(stat.todayAmt).toBe(0)
  expect(stat.todayDate).toBeNull()
})

it('复用实时估值保留来源，不把旧日期的在途提示带到新预览', () => {
  const p = { ...position, booking_preview: { ...booking, kind: 'live' as const } }
  expect(displayDailyPnl(p).label).toBe('实时')
  const summary = { preview_inflight_count: 3, preview_reference_count: 2,
    booking_preview: { amount: 1, as_of: '2025-04-24T10:00:00+08:00', counts: { live: 1 } } } as PortfolioSummary
  const view = deriveSummaryDailyPnl(summary, new Date('2025-04-24T10:00:00+08:00'))
  expect(view.mainValueTitle).toContain('实时 1')
  expect(view.mainValueTitle).not.toContain('含在途')
  expect(view.mainValueTitle).not.toContain('含参考')
})


it('新口径状态说明与旧行情口径分开，旧市场休市含义保留', () => {
  expect(previewStatusFor({} as PortfolioSummary).closed.label).toBe('市场休市')
  const summary = { booking_preview: { counts: { closed: 1 } } } as PortfolioSummary
  expect(previewStatusFor(summary).closed.label).toBe('无待确认收益')
  expect(previewStatusFor(summary).official.description).toBe('今天已经实际入账的官方收益')
})


it.each(['A股', '海外', '自选分组'])('分组卡说明与实际入账日金额日期一致：%s', (name) => {
  const p = { ...position, shares: 100, market_val: 100, total_cost: 100, pnl_rate: 0 }
  const row = { code: p.code, name: '测试基金' } as ValuationFund
  const stat = computeStat('group', name, [row], { [p.code]: p }, false)
  expect(stat.todayAmt).toBe(-18.45)
  expect(stat.todayDate).toBe('04-23')
  expect(stat.todayLabel).toBe('入账日预估')
  expect(stat.todayTitle).toContain('预计今天更新的同净值日')
  expect(stat.todayTitle).not.toContain('最近已收盘')
  expect(stat.todayTitle).not.toContain('preview_nav_date')
})

describe('展示口径与金额隐藏', () => {
  it('卖出后缺少入账预览时不以独立行情声称已计入', () => {
    const p = { ...position, cleared_today: true, booking_preview: { ...booking, amount: null, complete: false } }
    expect(clearedPreviewNote(p)).toBeNull()
  })

  it('部分可算时只用同一批成本还原金额，兼容旧响应', () => {
    expect(summaryPnlAmount({ total_cost: 2000, holding_pnl_cost: 1000, total_rate: 10 })).toBe(100)
    expect(summaryPnlAmount({ total_cost: 2000, holding_pnl_cost: 0, total_rate: null })).toBeNull()
    expect(summaryPnlAmount({ total_cost: 2000, total_rate: 5 })).toBe(100)
  })

  it('单笔与批量删除提示保留在途笔数，隐藏金额', () => {
    const single = pendingDeleteNote({ pending_buy_count: 2, pending_buy_amount: 888 }, null, true)
    const bulk = bulkPendingNote([['990001', { buyCount: 2, buyAmount: 888, sellCount: 0, failedCount: 0 }]], true)
    for (const note of [single, bulk]) {
      expect(note).toContain('在途申购 2 笔')
      expect(note).not.toContain('888')
    }
  })
})

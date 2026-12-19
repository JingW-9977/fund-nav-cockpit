/** @vitest-environment jsdom */
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { PortfolioSummary, Position } from '../../../api/types'
import DailyPnlPanel from '../../../components/detail-drawer/DailyPnlPanel'
import TodayFocus from './TodayFocus'

afterEach(() => { cleanup(); vi.useRealTimers() })

describe('入账日预览汇总展示', () => {
  it('入账后展示同口径参考，并显式保留未知基金缺口', () => {
    vi.useFakeTimers()
    vi.setSystemTime(new Date('2025-04-24T21:00:00+08:00'))
    const summary = {
      total_market: 100, total_cost: 100, total_rate: 0, booked_date: '2025-04-24',
      booked_daily_pnl: 29.50, preview_daily_pnl: 34.75, booking_preview: {
        amount: 29.50, pct: 1, date: '2025-04-24', as_of: '2025-04-24T21:00:00+08:00',
        missing_count: 1, learning_count: 1, complete: false, counts: { official: 16, missing: 1 },
      },
    } as PortfolioSummary
    render(<TodayFocus summary={summary} rows={[]} posMap={{}} watchMeta={{}} mask={false} />)
    expect(screen.getByText(/入账日参考/).textContent).toContain('29.50')
    expect(screen.getByText(/更新节奏识别中/).textContent).toContain('待确认 1 只')
    expect(screen.queryByText(/34.75/)).toBeNull()
  })
})



it('互认基金说明更新节奏与实收分红是两个独立问题', () => {
  const position: Position = {
    code: '968998', name: '示例互认', shares: 100, cost: 1, nav: 1, market_val: 100, total_cost: 100,
    pnl_rate: 0, est_rate: 0, holding_days: 10, is_today_real: false, pending: false, tags: null, weight_pct: 100,
    daily_ready: true, pnl_method: 'unavailable', pnl_fallback_reason: 'dividend_records_missing',
    booking_preview: { amount: null, date: '2026-07-03', target_nav_date: null, reason: 'learning',
      nav_dates: [], complete: false, kind: 'missing', policy: { lag: null, status: 'learning', sample_count: 2 } },
  }
  const { container } = render(<DailyPnlPanel position={position} />)
  expect(container.querySelector('.myret-explain')?.textContent).toContain('等待新的官方净值或入账记录（近 2 次入账记录）')
  expect(container.textContent).toContain('按内地和香港共同交易日计算')
  expect(screen.getByTestId('holding-pnl-method').textContent).toContain('实收分红待核对，暂不计算持有收益')
})

it('互认预览的待核日可见，区分公告日期和实际到账', () => {
  const position: Position = {
    code: '968996', name: '示例分派', shares: 100, cost: 1, nav: 1, market_val: 100, total_cost: 100,
    pnl_rate: 0, est_rate: 0, holding_days: 10, is_today_real: false, pending: false, tags: null,
    weight_pct: 100, daily_ready: true, nav_only: false,
    mutual_cash: { checked_through: '2026-06-30', nav_date: '2026-07-02', gross: 1.2, difference: null,
      last_ex_date: '2026-06-30', status: 'receipt_pending',
      announcement: { registered: '2026-06-29', issued: '2026-07-02', per_unit: '0.012' } },
    booking_preview: { amount: null, date: '2026-07-03', target_nav_date: '2026-07-02', nav_dates: [],
      complete: false, kind: 'missing', reason: 'official_pending',
      policy: { lag: 1, status: 'identified', sample_count: 5 } },
  }
  render(<DailyPnlPanel position={position} />)
  expect(screen.getByText('07-02')).toBeTruthy()
  expect(screen.getByText('官方涨跌待核实')).toBeTruthy()
  expect(screen.getByText(/已核实除息/)).toBeTruthy()
  expect(screen.getByText(/以实际到账为准/)).toBeTruthy()
  expect(screen.queryByText('无新入账')).toBeNull()
})

it('详情对已在过去入账的目标明确显示无新入账，不挂旧日期', () => {
  const position: Position = { code: '998210', name: '测试基金', shares: 100, cost: 1, nav: 1,
    market_val: 100, total_cost: 100, pnl_rate: 0, est_rate: 0, holding_days: 10,
    is_today_real: false, pending: false, tags: null, weight_pct: 100,
    booking_preview: { amount: 0, date: '2025-04-24', target_nav_date: '2025-04-23', nav_dates: [],
      complete: true, kind: 'closed', reason: 'already_booked',
      policy: { lag: 1, status: 'identified', sample_count: 11 } } }
  const { container } = render(<DailyPnlPanel position={position} />)
  expect(screen.getAllByText('无新入账').length).toBeGreaterThan(0)
  expect(container.querySelector('.myret-explain')?.textContent).not.toContain('04-23')
})


it.each([
  ['no_target_shares', '目标日无持仓'],
  [null, '无预计更新'],
])('详情与列表采用相同的无贡献原因 %s', (reason, label) => {
  const position: Position = { code: '998210', name: '测试基金', shares: 100, cost: 1, nav: 1,
    market_val: 100, total_cost: 100, pnl_rate: 0, est_rate: 0, holding_days: 10,
    is_today_real: false, pending: false, tags: null, weight_pct: 100,
    booking_preview: { amount: 0, date: '2025-04-24', target_nav_date: '2025-04-23', nav_dates: [],
      complete: true, kind: 'closed', reason,
      policy: { lag: 1, status: 'identified', sample_count: 11 } } }
  const { container } = render(<DailyPnlPanel position={position} />)
  expect(screen.getAllByText(label).length).toBeGreaterThan(1)
  expect(container.querySelector('.myret-explain')?.textContent).not.toContain('04-23')
})


it('入账日汇总不把无待确认收益误标为市场休市', () => {
  const summary = { total_market: 100, total_cost: 100, total_rate: 0,
    booking_preview: { amount: 0, pct: 0, date: '2025-04-24', as_of: '2025-04-24T10:00:00+08:00',
      missing_count: 0, learning_count: 0, complete: true, counts: { closed: 1 } } } as PortfolioSummary
  render(<TodayFocus summary={summary} rows={[]} posMap={{}} watchMeta={{}} mask={false} />)
  expect(screen.getByText(/无待确认收益/)).toBeTruthy()
  expect(screen.queryByText(/市场休市/)).toBeNull()
  const value = screen.getByText('今日预估（按入账日）').closest('section')?.querySelector('.today-focus-value')
  expect(value?.getAttribute('title')).toContain('无待确认收益 1 只')
  expect(value?.getAttribute('title')).not.toContain('休市')
})

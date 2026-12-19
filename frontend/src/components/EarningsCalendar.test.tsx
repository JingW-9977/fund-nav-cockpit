/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import EarningsCalendar, { MONTHLY_EARNINGS_URL, isMonthlyEarningsPayload } from './EarningsCalendar'
import { MaskContext } from './MaskContext'
import type { MonthlyEarningsMonth, MonthlyEarningsPayload, MonthlyEarningsResult } from '../api/types'

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }))

vi.mock('../api/client', () => ({
  api: { get: getMock },
  ApiError: class ApiError extends Error {
    status: number
    constructor(status: number, message = 'error') { super(message); this.status = status }
  },
}))

function month(overrides: Partial<MonthlyEarningsMonth> & { month: string }): MonthlyEarningsMonth {
  return {
    pnl: 0,
    status: 'complete',
    approximate: false,
    approximate_codes: [],
    missing_dates: [],
    missing_codes: [],
    pending_dates: [],
    confirmed_through: `${overrides.month}-28`,
    ...overrides,
  }
}

function result(overrides: Partial<MonthlyEarningsResult> = {}): MonthlyEarningsResult {
  return {
    algorithm_version: 'monthly_official_earnings_v1',
    computed_at: '2026-10-11T12:30:00+00:00',
    business_day: '2026-10-11',
    start: '2025-12-31',
    confirmed_through: '2026-10-08',
    frozen_from: '2026-10-11',
    months: [
      month({ month: '2026-01', pnl: 1234.5 }),
      month({ month: '2026-02', pnl: -200 }),
      month({ month: '2026-10', pnl: -50, status: 'in_progress', confirmed_through: '2026-10-08', pending_dates: ['2026-10-09'] }),
    ],
    years: [{ year: '2026', pnl: 984.5, status: 'in_progress', approximate: false, partial_months: [] }],
    approximate_funds: [],
    unavailable_codes: [],
    stale_codes: [],
    ...overrides,
  }
}

function payload(state: MonthlyEarningsPayload['state'], value: MonthlyEarningsResult | null, retry: number | null = null): MonthlyEarningsPayload {
  return { schema: 'portfolio_monthly_earnings_v1', state, retry_after_ms: retry, result: value }
}

describe('EarningsCalendar 月度收益', () => {
  beforeEach(() => {
    getMock.mockReset()
    vi.spyOn(Date, 'now').mockReturnValue(Date.UTC(2026, 9, 11, 4))
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('无可计算月份仍提示互认基金未纳入', async () => {
    getMock.mockResolvedValue(payload('ready', result({ nav_only_excluded_count: 1, months: [], years: [] })))
    render(<EarningsCalendar onClose={() => {}} />)
    expect(await screen.findByText('收益日历未纳入 1 只互认基金')).toBeTruthy()
  })

  it('UTC 仍是上一年但北京时间已跨年时，默认展示北京时间年份', async () => {
    vi.spyOn(Date, 'now').mockReturnValue(Date.UTC(2025, 11, 31, 16, 30))
    getMock.mockResolvedValue(payload('ready', result()))
    render(<EarningsCalendar onClose={() => {}} />)
    expect(await screen.findByText('2026 年')).toBeTruthy()
  })

  it('已校准结果按月展示，进行中的年份合计注明截至日期，不再请求资产快照', async () => {
    getMock.mockResolvedValue(payload('ready', result()))
    render(<EarningsCalendar onClose={() => {}} />)

    await waitFor(() => expect(screen.getByTestId('earnings-month-1').textContent).toContain('+1,234.50'))
    expect(screen.getByTestId('earnings-month-2').textContent).toContain('-200.00')
    expect(screen.getByTestId('earnings-month-10').textContent).toContain('截至 10-08')
    expect(screen.getByTestId('earnings-month-11').textContent).toContain('—')
    expect(screen.getByTestId('earnings-year-total').textContent).toContain('合计（截至 10-08）')
    expect(screen.getByTestId('earnings-year-total').textContent).toContain('+984.50')
    expect(screen.queryByRole('alert')).toBeNull()
    expect(getMock).toHaveBeenCalledTimes(1)
    expect(getMock.mock.calls[0][0]).toBe(MONTHLY_EARNINGS_URL)
    expect(getMock.mock.calls.some(([path]) => String(path).includes('/api/portfolio/history'))).toBe(false)
  })

  it('年份导航仅在今年与有记录的历史年份之间切换', async () => {
    getMock.mockResolvedValue(payload('ready', result({
      months: [month({ month: '2023-04', pnl: 22 })],
      years: [{ year: '2023', pnl: 22, status: 'complete', approximate: false, partial_months: [] }],
    })))
    render(<EarningsCalendar onClose={() => {}} />)
    const prev = screen.getByRole('button', { name: '上一年' }) as HTMLButtonElement
    const next = screen.getByRole('button', { name: '下一年' }) as HTMLButtonElement
    await waitFor(() => expect(prev.disabled).toBe(false))
    expect(next.disabled).toBe(true)
    fireEvent.click(prev)
    expect(screen.getByText('2023 年')).toBeTruthy()
    expect(prev.disabled).toBe(true)
    fireEvent.click(next)
    expect(screen.getByText('2026 年')).toBeTruthy()
  })

  it('历史月份缺净值时标「部分确认」，年度只称已确认部分合计并列出缺失日期', async () => {
    getMock.mockResolvedValue(payload('ready', result({
      months: [
        month({ month: '2025-04', pnl: 300, status: 'partial', missing_dates: ['2025-04-18', '2025-04-21'], missing_codes: ['539001'], confirmed_through: '2025-04-17' }),
        month({ month: '2025-05', pnl: 100 }),
      ],
      years: [{ year: '2025', pnl: 400, status: 'partial', approximate: false, partial_months: ['2025-04'] }],
    })))
    render(<EarningsCalendar onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: '上一年' }))

    await waitFor(() => expect(screen.getByTestId('earnings-month-4').textContent).toContain('部分确认'))
    expect(screen.getByTestId('earnings-month-4').className).toContain('is-partial')
    expect(screen.getByTestId('earnings-month-4').getAttribute('title')).toContain('04-18、04-21（539001）')
    expect(screen.getByTestId('earnings-year-total').textContent).toContain('已确认部分合计')
    expect(screen.getByTestId('earnings-partial-note').textContent).toContain('4月（04-18、04-21）')
  })

  it('流水对不平的基金所在月份标「近似」，并列出两位小数的差额份数', async () => {
    getMock.mockResolvedValue(payload('ready', result({
      months: [month({ month: '2025-12', pnl: 20 }), month({ month: '2026-01', pnl: 10, approximate: true, approximate_codes: ['991804'] })],
      years: [{ year: '2025', pnl: 20, status: 'complete', approximate: false, partial_months: [] },
        { year: '2026', pnl: 10, status: 'in_progress', approximate: true, partial_months: [] }],
      approximate_funds: [{
        code: '991804', name: '示例海外指数', reasons: ['transactions_do_not_reconcile'],
        residual_shares: -27.5, opening_shares: null,
      }],
    })))
    render(<EarningsCalendar onClose={() => {}} />)

    await waitFor(() => expect(within(screen.getByTestId('earnings-month-1')).getByText('近似')).toBeTruthy())
    expect(within(screen.getByTestId('earnings-year-total')).getByText('含近似')).toBeTruthy()
    const detail = screen.getByTestId('earnings-approx-detail')
    expect(detail.textContent).toContain('近似收益涉及 1 只基金')
    const group = screen.getByTestId('earnings-approx-transactions_do_not_reconcile')
    expect(group.textContent).toContain('流水与当前份额对不上，按已记流水计算、差额未计入')
    expect(group.textContent).toContain('示例海外指数（991804）-27.50 份')
    // 有历史记录、但当年没有近似月份时不列说明。
    fireEvent.click(screen.getByRole('button', { name: '上一年' }))
    await waitFor(() => expect(screen.getByText('2025 年')).toBeTruthy())
    expect(screen.queryByTestId('earnings-approx-detail')).toBeNull()
  })

  it('期初份额靠倒推、流水日期顺延分别说明；隐私模式下份数同样遮罩', async () => {
    const value = result({
      months: [month({ month: '2026-01', pnl: 10, approximate: true, approximate_codes: ['991805', '539001'] })],
      years: [{ year: '2026', pnl: 10, status: 'in_progress', approximate: true, partial_months: [] }],
      approximate_funds: [
        { code: '991805', name: '示例全球组合', reasons: ['opening_shares_inferred'], residual_shares: null, opening_shares: 62.5 },
        { code: '539001', name: null, reasons: ['cash_flow_date_adjusted'], residual_shares: null, opening_shares: null },
      ],
    })
    getMock.mockResolvedValue(payload('ready', value))
    render(<EarningsCalendar onClose={() => {}} />)
    const detail = await screen.findByTestId('earnings-approx-detail')
    expect(detail.textContent).toContain('近似收益涉及 2 只基金')
    const opening = screen.getByTestId('earnings-approx-opening_shares_inferred')
    expect(opening.textContent).toContain('建仓日期初份额由当前份额减已记流水倒推')
    expect(opening.textContent).toContain('示例全球组合（991805）62.50 份')
    expect(opening.textContent).not.toContain('539001')
    const adjusted = screen.getByTestId('earnings-approx-cash_flow_date_adjusted')
    expect(adjusted.textContent).toContain('已顺延到下一净值日：539001。')
    expect(screen.queryByTestId('earnings-approx-transactions_do_not_reconcile')).toBeNull()

    cleanup()
    render(<MaskContext.Provider value={true}><EarningsCalendar onClose={() => {}} /></MaskContext.Provider>)
    const masked = await screen.findByTestId('earnings-approx-opening_shares_inferred')
    expect(masked.textContent).toContain('示例全球组合（991805）•••• 份')
    expect(masked.textContent).not.toContain('62.50')
  })

  it('缺失日期很多时只列前几天，其余折成「等 N 天」；没有已确认金额的月份留空', async () => {
    const missing = ['2026-03-02', '2026-03-03', '2026-03-04', '2026-03-05', '2026-03-06']
    getMock.mockResolvedValue(payload('ready', result({
      months: [
        month({ month: '2026-03', pnl: 12, status: 'partial', missing_dates: missing, missing_codes: ['000001'] }),
        month({ month: '2026-10', pnl: null, status: 'in_progress', confirmed_through: null, pending_dates: ['2026-10-09'] }),
      ],
      years: [{ year: '2026', pnl: 12, status: 'partial', approximate: false, partial_months: ['2026-03'] }],
    })))
    render(<EarningsCalendar onClose={() => {}} />)
    const note = await screen.findByTestId('earnings-partial-note')
    expect(note.textContent).toContain('3月（03-02、03-03、03-04 等 5 天）')
    expect(screen.getByTestId('earnings-month-10').textContent).toContain('—')
    expect(screen.getByTestId('earnings-month-10').textContent).toContain('待公布')
    expect(screen.getByTestId('earnings-month-10').textContent).not.toContain('0.00')
    const march = screen.getByRole('button', { name: /3月.*部分确认/ })
    const october = screen.getByRole('button', { name: /10月.*待公布/ })
    fireEvent.click(march)
    const panel = screen.getByRole('region', { name: '3月收益说明' })
    expect(march.getAttribute('aria-controls')).toBe(panel.id)
    expect(panel.textContent).toContain('03-06（000001）')
    fireEvent.click(october)
    expect(screen.queryByRole('region', { name: '3月收益说明' })).toBeNull()
    expect(screen.getByRole('region', { name: '10月收益说明' }).textContent).toContain('尚未公布：10-09')
    fireEvent.click(october)
    expect(october.getAttribute('aria-expanded')).toBe('false')
    expect(screen.queryByRole('region', { name: '10月收益说明' })).toBeNull()
  })

  it('互认缺证时说明净值或分红待核，不把除息日算作亏损', async () => {
    getMock.mockResolvedValue(payload('ready', result({
      months: [month({ month: '2026-03', pnl: null, status: 'partial', missing_dates: ['2026-03-02'], missing_codes: ['968998'] })],
      years: [{ year: '2026', pnl: null, status: 'partial', approximate: false, partial_months: ['2026-03'] }],
    })))
    render(<EarningsCalendar onClose={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /3月.*部分确认/ }))
    expect(screen.getByRole('region', { name: '3月收益说明' }).textContent).toContain('968998）的净值或分红依据不足')
    expect(screen.getByTestId('earnings-month-3').textContent).toContain('—')
  })

  it('尚无结果时显示待校准、金额留空，并按服务端间隔轮询到结果', async () => {
    vi.useFakeTimers()
    getMock
      .mockResolvedValueOnce(payload('calibrating', null, 2000))
      .mockResolvedValueOnce(payload('calibrating', null, 2000))
      .mockResolvedValueOnce(payload('ready', result()))
    render(<EarningsCalendar onClose={() => {}} />)
    await act(async () => { await Promise.resolve() })

    expect(screen.getByTestId('earnings-calibrating').textContent).toContain('正在按真实历史份额校准')
    expect(screen.getByTestId('earnings-year-total').textContent).toContain('待校准')
    expect(screen.getByTestId('earnings-month-1').textContent).toContain('—')
    expect(screen.getByTestId('earnings-month-1').textContent).not.toContain('+')

    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(getMock).toHaveBeenCalledTimes(2)
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(getMock).toHaveBeenCalledTimes(3)
    expect(screen.getByTestId('earnings-month-1').textContent).toContain('+1,234.50')
    expect(screen.queryByTestId('earnings-calibrating')).toBeNull()
  })

  it('超过 20 秒只转入较慢提示，不放弃，后台算完仍自动显示', async () => {
    vi.useFakeTimers()
    let ready = false
    getMock.mockImplementation(async () => (ready ? payload('ready', result()) : payload('calibrating', null, 2000)))
    render(<EarningsCalendar onClose={() => {}} />)
    await act(async () => { await Promise.resolve() })

    await act(async () => { await vi.advanceTimersByTimeAsync(20_000) })
    expect(screen.getByTestId('earnings-slow').textContent).toContain('真实份额校准较慢')
    expect(screen.queryByRole('alert')).toBeNull()

    await act(async () => { await vi.advanceTimersByTimeAsync(40_000) })
    expect(screen.getByTestId('earnings-slow')).toBeTruthy()
    ready = true
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(screen.getByTestId('earnings-month-1').textContent).toContain('+1,234.50')
    expect(screen.queryByTestId('earnings-slow')).toBeNull()
  })

  it('校准失败且无结果时给出重试，重试请求立即重算', async () => {
    getMock
      .mockResolvedValueOnce(payload('failed', null))
      .mockResolvedValueOnce(payload('ready', result()))
    render(<EarningsCalendar onClose={() => {}} />)

    const alert = await screen.findByTestId('earnings-failed')
    expect(alert.textContent).toContain('真实份额校准未完成')
    expect(screen.getByTestId('earnings-year-total').textContent).toContain('待校准')
    fireEvent.click(within(alert).getByRole('button', { name: '重试校准' }))

    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2))
    expect(getMock.mock.calls[1][0]).toBe(`${MONTHLY_EARNINGS_URL}?refresh=1`)
    await waitFor(() => expect(screen.getByTestId('earnings-month-1').textContent).toContain('+1,234.50'))
    expect(screen.queryByTestId('earnings-failed')).toBeNull()
  })

  it('后台更新期间继续展示上次结果，并注明计算时间与已确认截止日', async () => {
    vi.useFakeTimers()
    getMock
      .mockResolvedValueOnce(payload('refreshing', result(), 2000))
      .mockResolvedValueOnce(payload('ready', result({ months: [month({ month: '2026-01', pnl: 99 })] })))
    render(<EarningsCalendar onClose={() => {}} />)
    await act(async () => { await Promise.resolve() })

    const status = screen.getByTestId('earnings-refreshing')
    expect(status.textContent).toContain('正在更新')
    expect(status.textContent).toContain('10/11 20:30')
    expect(status.textContent).toContain('确认至 10-08')
    expect(screen.getByTestId('earnings-month-1').textContent).toContain('+1,234.50')

    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(screen.getByTestId('earnings-month-1').textContent).toContain('+99.00')
    expect(screen.queryByTestId('earnings-refreshing')).toBeNull()
  })

  it('更新失败时保留上次校准结果并可重试', async () => {
    getMock.mockResolvedValue(payload('failed', result()))
    render(<EarningsCalendar onClose={() => {}} />)

    const alert = await screen.findByTestId('earnings-stale')
    expect(alert.textContent).toContain('本次更新失败')
    expect(alert.textContent).toContain('确认至 10-08')
    expect(screen.getByTestId('earnings-month-1').textContent).toContain('+1,234.50')
  })

  it('网络错误或返回格式不符时进入失败态，不展示任何金额', async () => {
    getMock.mockResolvedValueOnce({ history: [{ date: '2026-01-02', actual_daily_pnl: 5 }] })
    render(<EarningsCalendar onClose={() => {}} />)
    expect(await screen.findByTestId('earnings-failed')).toBeTruthy()
    expect(screen.getByTestId('earnings-month-1').textContent).toContain('—')

    cleanup()
    getMock.mockReset()
    getMock.mockRejectedValueOnce(new Error('offline'))
    render(<EarningsCalendar onClose={() => {}} />)
    expect(await screen.findByTestId('earnings-failed')).toBeTruthy()
  })

  it('关闭后停止轮询', async () => {
    vi.useFakeTimers()
    getMock.mockResolvedValue(payload('calibrating', null, 2000))
    const view = render(<EarningsCalendar onClose={() => {}} />)
    await act(async () => { await Promise.resolve() })
    expect(getMock).toHaveBeenCalledTimes(1)
    view.unmount()
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('刷新失败的基金单独说明最新一笔之后暂未计入', async () => {
    getMock.mockResolvedValue(payload('ready', result({ stale_codes: ['004253'] })))
    render(<EarningsCalendar onClose={() => {}} />)
    expect((await screen.findByTestId('earnings-stale-note')).textContent).toContain('004253 官方净值未刷新')
  })
})

describe('isMonthlyEarningsPayload', () => {
  it('只接受新契约，旧资产快照或缺字段的结果一律拒绝', () => {
    expect(isMonthlyEarningsPayload(payload('ready', result()))).toBe(true)
    expect(isMonthlyEarningsPayload(payload('calibrating', null))).toBe(true)
    expect(isMonthlyEarningsPayload({ history: [], days: 0 })).toBe(false)
    expect(isMonthlyEarningsPayload({ ...payload('ready', result()), state: 'done' })).toBe(false)
    const broken = { ...result(), months: [{ month: '2026-01' }] }
    expect(isMonthlyEarningsPayload(payload('ready', broken as unknown as MonthlyEarningsResult))).toBe(false)
    const oldApprox = { ...result(), approximate_funds: [{ code: '160213', name: null, residual_shares: -1 }] }
    expect(isMonthlyEarningsPayload(payload('ready', oldApprox as unknown as MonthlyEarningsResult))).toBe(false)
  })
})

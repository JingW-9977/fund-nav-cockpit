/** @vitest-environment jsdom */
import { act, renderHook } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { describe, expect, it } from 'vitest'
import type { ReactNode } from 'react'
import type { Position, ValuationPayload } from './api/types'
import { SORT_FIELDS } from './pages/funds/constants'
import { useFundsFilters } from './pages/funds/useFundsFilters'

const wrapper = ({ children }: { children: ReactNode }) => <MemoryRouter>{children}</MemoryRouter>

const fund = (code: string, rate = 0) => ({
  code, name: code, market_group: 'A股', actual: { rate },
} as unknown as ValuationPayload['funds'][number])

const pos = (code: string, overrides: Partial<Position> = {}) => ({
  code, name: code, shares: 100, cost: 1, nav: 1.1,
  market_val: 110, total_cost: 100, pnl_rate: 0.1, weight_pct: 10, holding_days: 30,
  ...overrides,
} as Position)

const valuation = (funds: ValuationPayload['funds']) => ({
  funds, cached: false, server_elapsed_ms: 0, market_times: {},
} as unknown as ValuationPayload)

function renderFilters(posMap: Record<string, Position>, profitAmt = false) {
  return renderHook(
    () => useFundsFilters({
      valuation: valuation(Object.keys(posMap).map((code) => fund(code))),
      watchMeta: {}, posMap, initialTab: 'holding', loading: false,
      storageUser: 'sort-test', authReady: true, profitAmt,
    }),
    { wrapper },
  )
}

describe('估值台排序契约', () => {
  it('排序菜单保留涨跌幅和当日收益，且不暴露原始键', () => {
    expect(SORT_FIELDS).toEqual(expect.arrayContaining([
      { key: 'est_rate', label: '涨跌幅' },
      { key: 'today_amt', label: '当日收益' },
    ]))
    expect(SORT_FIELDS.map((x) => x.label)).not.toContain('today_amt')
  })

  it('按显示金额排序，最近确认和待披露参与升降序，只有空值沉底', () => {
    const { result } = renderFilters({
      A: pos('A', { estimated_daily_pnl: 2, estimated_daily_pnl_status: 'live_row' }),
      B: pos('B', { estimated_daily_pnl: -3, estimated_daily_pnl_status: 'live_row' }),
      C: pos('C', { estimated_daily_pnl: 0, estimated_daily_pnl_status: 'live_row' }),
      D: pos('D', { estimated_daily_pnl: 99, estimated_daily_pnl_status: 'echo_official' }),
      E: pos('E', { estimated_daily_pnl: -5, estimated_daily_pnl_status: 'echo_estimate' }),
      F: pos('F', { estimated_daily_pnl: null }),
      G: pos('G', { official_daily_pnl: 4, estimated_daily_pnl: 100 }),
    })
    expect(result.current.sortAvailability.today_amt.available).toBe(true)
    act(() => result.current.sortBy('today_amt'))
    expect(result.current.sorted.map((r) => r.code)).toEqual(['D', 'G', 'A', 'C', 'B', 'E', 'F'])
    act(() => result.current.sortBy('today_amt'))
    expect(result.current.sorted.map((r) => r.code)).toEqual(['E', 'B', 'C', 'A', 'G', 'D', 'F'])
  })

  it('全是最近确认和待披露时仍可排序', () => {
    const { result } = renderFilters({
      A: pos('A', { estimated_daily_pnl: 2, estimated_daily_pnl_status: 'echo_official' }),
      B: pos('B', { estimated_daily_pnl: 3, estimated_daily_pnl_status: 'echo_estimate' }),
    })
    expect(result.current.sortAvailability.today_amt.available).toBe(true)
    act(() => result.current.sortBy('today_amt'))
    expect(result.current.sorted.map((r) => r.code)).toEqual(['B', 'A'])
  })

  it('只有一条可显示金额时禁用排序', () => {
    const { result } = renderFilters({
      A: pos('A', { estimated_daily_pnl: 2, estimated_daily_pnl_status: 'echo_official' }),
      B: pos('B', { estimated_daily_pnl: null }),
    })
    expect(result.current.sortAvailability.today_amt.available).toBe(false)
    act(() => result.current.sortBy('today_amt'))
    expect(result.current.sort.key).toBeNull()
  })

  it('v1.12.59 数值排序项:有值少于 2 只 / 各只相同时置灰并给原因，有值时可用', () => {
    const { result } = renderFilters({
      A: pos('A', { pnl_rate: null as never, weight_pct: 10, market_val: 110 }),
      B: pos('B', { pnl_rate: 5, weight_pct: 10, market_val: 220 }),
      C: pos('C', { pnl_rate: null as never, weight_pct: 10, market_val: null as never }),
    })
    const a = result.current.sortAvailability
    expect(a.pnl_rate).toEqual({ available: false, reason: '有持有收益数据的基金少于 2 只，暂无可比较数据' })
    expect(a.weight_pct).toEqual({ available: false, reason: '各只持仓占比相同，排序不会改变顺序' })
    expect(a.market_val).toEqual({ available: true })
    expect(a.name).toEqual({ available: true })
    act(() => result.current.sortBy('weight_pct'))
    expect(result.current.sort.key).toBeNull()
    act(() => result.current.sortBy('market_val'))
    expect(result.current.sorted.map((r) => r.code)).toEqual(['B', 'A', 'C'])
    act(() => result.current.sortBy('market_val'))
    expect(result.current.sorted.map((r) => r.code)).toEqual(['A', 'B', 'C'])
  })

  it('v1.12.59 已选排序项暂时不可比较(如切到零份额自选、刷新中金额暂隐)时不丢掉选择', () => {
    let posMap: Record<string, Position> = { A: pos('A', { pnl_rate: 1 }), B: pos('B', { pnl_rate: 2 }) }
    const { result, rerender } = renderHook(
      () => useFundsFilters({
        valuation: valuation(['A', 'B'].map((code) => fund(code))),
        watchMeta: {}, posMap, initialTab: 'holding', loading: false,
        storageUser: 'sort-test', authReady: true, profitAmt: false,
      }),
      { wrapper },
    )
    act(() => result.current.sortBy('pnl_rate'))
    expect(result.current.sorted.map((r) => r.code)).toEqual(['B', 'A'])
    posMap = { A: pos('A', { pnl_rate: null as never }), B: pos('B', { pnl_rate: null as never }) }
    rerender()
    expect(result.current.sortAvailability.pnl_rate.available).toBe(false)
    expect(result.current.sort.key).toBe('pnl_rate')
    posMap = { A: pos('A', { pnl_rate: 3 }), B: pos('B', { pnl_rate: 2 }) }
    rerender()
    expect(result.current.sorted.map((r) => r.code)).toEqual(['A', 'B'])
  })

  it.each(['', '-'])('持有收益 %s 大额相差一分仍可双向排序，不可算始终排末尾', (sign) => {
    const { result } = renderFilters({
      A: pos('A', { holding_pnl_amount: sign + '1000000000000000.01' }),
      B: pos('B', { holding_pnl_amount: null }),
      C: pos('C', { holding_pnl_amount: sign + '1000000000000000.02' }),
    }, true)
    expect(result.current.sortAvailability.pnl_rate.available).toBe(true)
    act(() => result.current.sortBy('pnl_rate'))
    expect(result.current.sorted.map(r => r.code)).toEqual(sign ? ['A', 'C', 'B'] : ['C', 'A', 'B'])
    act(() => result.current.sortBy('pnl_rate'))
    expect(result.current.sorted.map(r => r.code)).toEqual(sign ? ['C', 'A', 'B'] : ['A', 'C', 'B'])
  })

  it('混合新旧响应按显示金额比较，零与缺失分开', () => {
    const { result } = renderFilters({
      A: pos('A', { holding_pnl_amount: '0.00' }),
      B: pos('B', { pnl_rate: 1, total_cost: 100 }),
      C: pos('C', { holding_pnl_amount: '0.99' }),
      D: pos('D', { holding_pnl_amount: null }),
    }, true)
    act(() => result.current.sortBy('pnl_rate'))
    expect(result.current.sorted.map(r => r.code)).toEqual(['B', 'C', 'A', 'D'])
  })

  it('收益金额模式按 pnl_rate × total_cost 排序，百分比模式仍按 pnl_rate', () => {
    const positions = {
      A: pos('A', { pnl_rate: 10, total_cost: 100 }), // 10 元
      B: pos('B', { pnl_rate: 5, total_cost: 1000 }), // 50 元
    }
    const pct = renderFilters(positions, false)
    act(() => pct.result.current.sortBy('pnl_rate'))
    expect(pct.result.current.sorted.map((r) => r.code)).toEqual(['A', 'B'])

    const amount = renderFilters(positions, true)
    act(() => amount.result.current.sortBy('pnl_rate'))
    expect(amount.result.current.sorted.map((r) => r.code)).toEqual(['B', 'A'])
  })
})

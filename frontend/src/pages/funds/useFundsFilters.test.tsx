/** @vitest-environment jsdom */
// v1.8.12 codex P2 fold:marketGroups(市场桶存在性)只由真持仓撑起 ——
// 市场分布改仅持仓口径后,仅自选/cleared_today 撑起的桶不得再渲染空卡入口。
import { act, renderHook, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { beforeEach, describe, expect, it } from 'vitest'
import type { ReactNode } from 'react'
import type { Position, ValuationPayload } from '../../api/types'
import { useFundsFilters } from './useFundsFilters'
import type { WatchMeta } from './types'

const wrapper = ({ children }: { children: ReactNode }) => <MemoryRouter>{children}</MemoryRouter>
const marketWrapper = ({ children }: { children: ReactNode }) => <MemoryRouter initialEntries={['/?market=overseas']}>{children}</MemoryRouter>

beforeEach(() => localStorage.clear())

const hookArgs = {
  loading: false,
  storageUser: 'alice',
  authReady: true,
} as const

const fund = (code: string, market_group: string) => ({
  code, name: code, market_group,
} as ValuationPayload['funds'][number])

const pos = (code: string, overrides: Partial<Position> = {}) => ({
  code, name: code, shares: 100, cost: 1, nav: 1.1,
  market_val: 110, total_cost: 100, pnl_rate: 0.1, weight_pct: 10, holding_days: 30,
  ...overrides,
} as Position)

const wm = (market_group: string): WatchMeta => ({
  has_position: false, desc: '', tags: [], group: '', dca: null, market_group,
} as WatchMeta)

const valuation = (funds: ReturnType<typeof fund>[]): ValuationPayload =>
  ({ funds, cached: false, server_elapsed_ms: 0, market_times: {} } as unknown as ValuationPayload)

describe('useFundsFilters.marketGroups(v1.8.12 仅持仓撑桶)', () => {
  it('仅自选撑起的桶不出现(防 0 资产空卡入口)', () => {
    const { result } = renderHook(
      () => useFundsFilters({
        valuation: valuation([fund('A1', 'A股'), fund('W1', '海外')]),
        watchMeta: { A1: wm('A股'), W1: wm('海外') },
        posMap: { A1: pos('A1') },          // 海外只有自选 W1,无持仓
        initialTab: 'holding',
        ...hookArgs,
      }),
      { wrapper },
    )
    expect(result.current.marketGroups).toEqual(['A股'])
  })

  it('cleared_today 虚拟行不撑桶;真持仓正常撑起', () => {
    const { result } = renderHook(
      () => useFundsFilters({
        valuation: valuation([fund('A1', 'A股'), fund('O1', '海外'), fund('O2', '海外')]),
        watchMeta: { A1: wm('A股'), O1: wm('海外'), O2: wm('海外') },
        posMap: {
          A1: pos('A1'),
          O1: pos('O1', { shares: 0, cleared_today: true }),  // 今日清仓 → 不撑桶
          O2: pos('O2'),                                       // 真持仓 → 撑起海外
        },
        initialTab: 'holding',
        ...hookArgs,
      }),
      { wrapper },
    )
    expect(result.current.marketGroups).toEqual(['A股', '海外'])
  })
})

describe('useFundsFilters tab/筛选防死视图', () => {
  it('首载完成后，已删除的手动分组 tab 自动回到持仓', async () => {
    localStorage.setItem('fc-tab:alice', '已删除分组')
    const { result } = renderHook(
      () => useFundsFilters({
        valuation: valuation([fund('A1', 'A股')]),
        watchMeta: { A1: wm('A股') },
        posMap: { A1: pos('A1') },
        initialTab: 'all',
        ...hookArgs,
      }),
      { wrapper },
    )
    await waitFor(() => expect(result.current.tab).toBe('holding'))
    expect(localStorage.getItem('fc-tab:alice')).toBe('holding')
  })

  it('主动 QDII 风险只筛自选中的主动型，并保留当前 tab', () => {
    const { result } = renderHook(
      () => useFundsFilters({
        valuation: valuation([
          fund('A1', 'A股'),
          { ...fund('W1', '海外'), region: 'QDII', active_qdii: true, fit_mae: 0.9 },
          { ...fund('W2', '海外'), region: 'QDII', fit_mae: 0.2 },
        ]),
        watchMeta: { A1: wm('A股'), W1: wm('海外'), W2: wm('海外') },
        posMap: { A1: pos('A1') },
        initialTab: 'holding',
        ...hookArgs,
      }),
      { wrapper },
    )
    act(() => result.current.setTab('watch'))
    expect(result.current.sorted.map((r) => r.code)).toEqual(['W1', 'W2'])
    act(() => result.current.toggleRisk('qdii'))
    expect(result.current.tab).toBe('watch')
    expect(result.current.riskFilter).toBe('qdii')
    expect(result.current.sorted.map((r) => r.code)).toEqual(['W1'])
    act(() => result.current.toggleRisk('qdii'))
    expect(result.current.tab).toBe('watch')
    expect(result.current.sorted.map((r) => r.code)).toEqual(['W1', 'W2'])
  })

  it('不同用户读取各自 tab 偏好', async () => {
    localStorage.setItem('fc-tab:alice', 'watch')
    localStorage.setItem('fc-tab:bob', 'summary')
    const { result, rerender } = renderHook(
      ({ user }) => useFundsFilters({
        valuation: valuation([]), watchMeta: {}, posMap: {}, initialTab: 'all',
        loading: false, storageUser: user, authReady: true,
      }),
      { wrapper, initialProps: { user: 'alice' } },
    )
    await waitFor(() => expect(result.current.tab).toBe('watch'))
    rerender({ user: 'bob' })
    await waitFor(() => expect(result.current.tab).toBe('summary'))
  })

  it('legacy tab 只迁移给首个账户，后续账户不串用', async () => {
    localStorage.setItem('fc-tab', 'watch')
    const { result, rerender } = renderHook(
      ({ user }) => useFundsFilters({
        valuation: valuation([]), watchMeta: {}, posMap: {}, initialTab: 'all',
        loading: false, storageUser: user, authReady: true,
      }),
      { wrapper, initialProps: { user: 'alice' } },
    )
    await waitFor(() => expect(result.current.tab).toBe('watch'))
    expect(localStorage.getItem('fc-tab:alice')).toBe('watch')
    expect(localStorage.getItem('fc-tab')).toBeNull()

    rerender({ user: 'bob' })
    await waitFor(() => expect(result.current.tab).toBe('holding'))
    expect(localStorage.getItem('fc-tab:bob')).toBe('holding')
  })

  it('URL market 深链优先于用户 localStorage tab', async () => {
    localStorage.setItem('fc-tab:alice', 'summary')
    const { result } = renderHook(
      () => useFundsFilters({
        valuation: valuation([fund('O1', '海外')]), watchMeta: { O1: wm('海外') }, posMap: { O1: pos('O1') },
        initialTab: 'all', ...hookArgs,
      }),
      { wrapper: marketWrapper },
    )
    await waitFor(() => expect(result.current.tab).toBe('mkt:海外'))
  })

  it('估值行缺失时从 watchlist 保留 region，诊断与 QDII 筛选不误落 other', () => {
    const { result } = renderHook(
      () => useFundsFilters({
        valuation: valuation([]),
        watchMeta: { Q1: { ...wm('海外'), region: 'QDII' } },
        posMap: { Q1: pos('Q1') },
        initialTab: 'holding',
        ...hookArgs,
      }),
      { wrapper },
    )
    expect(result.current.rows[0].region).toBe('QDII')
  })
})

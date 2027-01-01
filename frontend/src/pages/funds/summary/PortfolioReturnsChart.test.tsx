/** @vitest-environment jsdom */

import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApiError, api } from '../../../api/client'
import type { PortfolioReturnScope, PortfolioReturnsPayload } from '../../../api/types'
import PortfolioReturnsChart from './PortfolioReturnsChart'

const cacheMocks = vi.hoisted(() => ({
  has: vi.fn().mockReturnValue(true),
  read: vi.fn().mockResolvedValue(null),
  readMany: vi.fn().mockResolvedValue(null),
  write: vi.fn().mockResolvedValue(undefined),
  writeMany: vi.fn().mockResolvedValue(undefined),
  fetchAndCache: vi.fn((_key: string, fetcher: () => Promise<unknown>) => fetcher()),
  identity: vi.fn(),
}))
vi.mock('../../../api/returnsBrowserCache', () => ({
  hasReturnsBrowserCache: cacheMocks.has,
  readReturnsBrowserCache: cacheMocks.read,
  readReturnsBrowserCaches: cacheMocks.readMany,
  writeReturnsBrowserCaches: cacheMocks.writeMany,
  fetchAndCacheReturnsValue: cacheMocks.fetchAndCache,
  getReturnsBrowserCacheIdentity: cacheMocks.identity,
  sameReturnsCacheIdentity: (left: { version: string, token: { schema: string, account: string, data_token: string } }, right: { version: string, token: { schema: string, account: string, data_token: string } }) => (
    left.version === right.version
    && left.token.schema === right.token.schema
    && left.token.account === right.token.account
    && left.token.data_token === right.token.data_token
  ),
}))

const CACHE_TOKEN = {
  schema: 'portfolio_returns_cache_token_v1' as const,
  account: 'account-a',
  data_token: 'facts-1',
  exact_revalidate_after_seconds: 21600,
}
const CACHE_IDENTITY = { token: CACHE_TOKEN, version: 'v1' }
const MONTHLY_URL = '/api/portfolio/earnings/monthly'

function monthlyPayload(pnl: number | null = null, state: 'ready' | 'calibrating' = 'ready') {
  const months = pnl === null ? [] : [{
    month: '2026-08', pnl, status: 'in_progress', approximate: false, approximate_codes: [],
    missing_dates: [], missing_codes: [], pending_dates: [], confirmed_through: '2026-08-02',
  }]
  return {
    schema: 'portfolio_monthly_earnings_v1',
    state,
    retry_after_ms: state === 'calibrating' ? 2000 : null,
    result: state === 'calibrating' ? null : {
      algorithm_version: 'monthly_official_earnings_v1', computed_at: '2026-08-02T12:00:00+00:00',
      business_day: '2026-08-02', start: '2026-08-01', confirmed_through: '2026-08-02', frozen_from: null,
      months,
      years: pnl === null ? [] : [{ year: '2026', pnl, status: 'in_progress', approximate: false, partial_months: [] }],
      approximate_funds: [], unavailable_codes: [], stale_codes: [],
    },
  }
}

function payload(scope: PortfolioReturnScope = 'all'): PortfolioReturnsPayload {
  return {
    formula_version: 'portfolio_twr_official_v1',
    as_of: '2026-08-28',
    scope,
    range: {
      period: 'days', days: 30, requested_start: '2026-07-29', period_start: '2026-08-25',
      period_complete: true, end: '2026-08-30',
    },
    coverage_thresholds: { official_min_pct: 95, partial_min_pct: 80 },
    summary: { period_return: 2.31, period_pnl: 6284.53, holding_return: 6.75, precision: 'exact' },
    points: [
      {
        date: '2026-08-25', interval_start: null, daily_return: 0, cumulative_return: 0,
        daily_pnl: 0, cumulative_pnl: 0, actual_exposure: 0, covered_exposure: 0,
        closing_exposure: 100_000, coverage_pct: 100, quality: 'baseline', precision: 'exact', events: ['buy'],
      },
      {
        date: '2026-08-27', interval_start: '2026-08-25', daily_return: 1.2, cumulative_return: 1.2,
        daily_pnl: 1_200, cumulative_pnl: 1_200, actual_exposure: 100_000, covered_exposure: 90_000,
        closing_exposure: 101_200, coverage_pct: 90, quality: 'partial', precision: 'exact', events: [],
      },
      {
        date: '2026-08-28', interval_start: '2026-08-27', daily_return: 1.096838, cumulative_return: 2.31,
        daily_pnl: 5_084.53, cumulative_pnl: 6_284.53, actual_exposure: 101_200, covered_exposure: 101_200,
        closing_exposure: 106_284.53, coverage_pct: 98.7, quality: 'official', precision: 'exact', events: ['cash_dividend'],
      },
      {
        date: '2026-08-29', interval_start: '2026-08-28', daily_return: 0.2, cumulative_return: 2.51462,
        daily_pnl: 215.47, cumulative_pnl: 6_500, actual_exposure: 106_284.53, covered_exposure: 100_959.68,
        closing_exposure: 106_500, coverage_pct: 94.99, quality: 'partial', precision: 'exact', events: [],
      },
    ],
    preview: {
      date: '2026-08-30', base_date: '2026-08-29', base_quality: 'partial',
      base_exposure: 106_500, base_age_days: 1, as_of: '2026-08-30T14:30:00+08:00',
      daily_return: -0.187362, cumulative_return: 2.322546, daily_pnl: -199.54, cumulative_pnl: 6_300.46,
      quality: 'estimated', contribution_count: 2, missing_count: 0, deduplicated_count: 1, mixed_nav_dates: false,
    },
    comparison_domain: {
      cumulative_return: { min: -0.5, max: 3.2 },
      cumulative_pnl: { min: -500, max: 7_000 },
    },
    quality: {
      precision: 'exact', degraded_codes: [], degraded_reasons: {},
      nav_unavailable_codes: [], earnings_degraded_codes: [],
    },
    fingerprints: { transactions: 'sha256:tx', nav_data: 'sha256:nav' },
  }
}

function scopeFromPath(path: unknown): PortfolioReturnScope {
  const match = String(path).match(/scope=(all|a_share|overseas)/)
  return (match?.[1] as PortfolioReturnScope | undefined) ?? 'all'
}

function mockPayloads(factory: (scope: PortfolioReturnScope) => PortfolioReturnsPayload = payload) {
  return vi.spyOn(api, 'get').mockImplementation(async (path) => {
    if (String(path).startsWith(MONTHLY_URL)) return monthlyPayload() as never
    if (path === '/api/portfolio/returns/bootstrap') {
      const ranges = Object.fromEntries(([
        ['days=7&period=days', 'days', 7],
        ['days=30&period=days', 'days', 30],
        ['days=90&period=days', 'days', 90],
        ['days=30&period=ytd', 'ytd', 30],
        ['days=30&period=holding', 'holding', 30],
      ] as const).map(([key, period, days]) => [key, Object.fromEntries(
        (['all', 'a_share', 'overseas'] as const).map((scope) => {
          const value = factory(scope)
          return [scope, { ...value, range: { ...value.range, period, days: period === 'days' ? days : null } }]
        }),
      )]))
      return { schema: 'portfolio_returns_bootstrap_v1', ranges, cache_identity: CACHE_TOKEN } as never
    }
    return factory(scopeFromPath(path))
  })
}

function stubMatchMedia(matches = false) {
  window.matchMedia = vi.fn().mockImplementation((query: string) => ({
    matches, media: query, onchange: null,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  }))
}

function openDetails() {
  fireEvent.click(screen.getByRole('button', { name: '收益明细' }))
  return screen.getByTestId('portfolio-returns-detail')
}

beforeEach(() => {
  cacheMocks.has.mockReturnValue(true)
  cacheMocks.read.mockResolvedValue(null)
  cacheMocks.readMany.mockResolvedValue(null)
  cacheMocks.write.mockReset().mockResolvedValue(undefined)
  cacheMocks.writeMany.mockReset().mockResolvedValue(undefined)
  cacheMocks.fetchAndCache.mockImplementation((_key: string, fetcher: () => Promise<unknown>) => fetcher())
  cacheMocks.identity.mockResolvedValue(CACHE_IDENTITY)
  localStorage.clear()
  stubMatchMedia()
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('PortfolioReturnsChart', () => {
  it('概览和范围明细均披露未参与的互认基金只数', async () => {
    mockPayloads((scope) => ({ ...payload(scope), nav_only_excluded_count: scope === 'a_share' ? 0 : 1 }))
    render(<PortfolioReturnsChart />)
    expect(await screen.findByText('收益曲线未纳入 1 只互认基金')).toBeTruthy()
    const detail = openDetails()
    expect(await within(detail).findByText('当前范围的收益曲线未纳入 1 只互认基金')).toBeTruthy()
  })

  it('首次进入明细单次取全全部期间，范围和分组切换不再请求', async () => {
    cacheMocks.has.mockReturnValue(false)
    cacheMocks.writeMany.mockImplementation(async () => { cacheMocks.has.mockReturnValue(true) })
    const ranges: Record<string, Record<PortfolioReturnScope, PortfolioReturnsPayload>> = {}
    for (const [key, period, days] of [
      ['days=7&period=days', 'days', 7],
      ['days=30&period=days', 'days', 30],
      ['days=90&period=days', 'days', 90],
      ['days=30&period=ytd', 'ytd', 30],
      ['days=30&period=holding', 'holding', 30],
    ] as const) {
      ranges[key] = Object.fromEntries((['all', 'a_share', 'overseas'] as const).map((scope) => {
        const value = payload(scope)
        value.range = { ...value.range, period, days: period === 'days' ? days : null }
        return [scope, value]
      })) as Record<PortfolioReturnScope, PortfolioReturnsPayload>
    }
    cacheMocks.read.mockImplementation(async (storageKey: string) => {
      const match = /^trend:(.+):(all|a_share|overseas)$/.exec(storageKey)
      if (!match) return null
      return { value: ranges[match[1]]?.[match[2] as PortfolioReturnScope], exactFresh: true }
    })
    const get = vi.spyOn(api, 'get').mockImplementation(async (path) => {
      if (path === '/api/portfolio/returns/bootstrap') return { schema: 'portfolio_returns_bootstrap_v1', ranges, cache_identity: CACHE_TOKEN } as never
      if (String(path).startsWith(MONTHLY_URL)) return monthlyPayload() as never
      return payload(scopeFromPath(path)) as never
    })
    render(<PortfolioReturnsChart />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    await waitFor(() => expect(get).toHaveBeenCalledTimes(3))
    // 打开明细即预热一次月度收益(后端据此决定是否后台校准)，不再请求资产快照反推。
    expect(get).toHaveBeenCalledWith(MONTHLY_URL)
    await waitFor(() => expect(cacheMocks.writeMany).toHaveBeenCalledTimes(1))
    expect(cacheMocks.writeMany.mock.calls[0]?.[0]).toHaveLength(15)
    fireEvent.click(within(chart).getByRole('button', { name: '7日' }))
    fireEvent.click(within(chart).getByRole('button', { name: 'A股' }))
    await waitFor(() => expect(within(chart).getByRole('button', { name: 'A股' }).getAttribute('aria-pressed')).toBe('true'))
    fireEvent.click(within(screen.getByLabelText('收益明细视图')).getByRole('button', { name: '月度收益' }))
    await screen.findByTestId('earnings-year-total')
    await waitFor(() => expect(get).toHaveBeenCalledTimes(4))
    expect(get.mock.calls.map(([path]) => path).sort()).toEqual([
      '/api/portfolio/returns?days=30&scope=all&period=days',
      '/api/portfolio/returns/bootstrap',
      MONTHLY_URL,
      MONTHLY_URL,
    ].sort())
  })

  it('每次打开明细预热一次月度收益，切到月度时日历再读取后端状态', async () => {
    const get = mockPayloads()
    const monthlyCalls = () => get.mock.calls.filter(([path]) => String(path).startsWith(MONTHLY_URL)).length

    render(<PortfolioReturnsChart />)
    await screen.findByText('+2.31%')
    openDetails()
    await waitFor(() => expect(monthlyCalls()).toBe(1))
    await act(async () => {})
    fireEvent.click(within(screen.getByRole('dialog', { name: '收益明细' })).getByRole('button', { name: '关闭' }))

    openDetails()
    await waitFor(() => expect(monthlyCalls()).toBe(2))
    fireEvent.click(within(screen.getByLabelText('收益明细视图')).getByRole('button', { name: '月度收益' }))
    await waitFor(() => expect(monthlyCalls()).toBe(3))
    expect(get.mock.calls.some(([path]) => String(path).includes('/api/portfolio/history'))).toBe(false)
  })

  it('首次打开命中持久官方全集，盘中刷新只校验身份而不重建全集', async () => {
    const values: Record<string, PortfolioReturnsPayload> = {}
    for (const [rangeId, period, days] of [
      ['days=7&period=days', 'days', 7],
      ['days=30&period=days', 'days', 30],
      ['days=90&period=days', 'days', 90],
      ['days=30&period=ytd', 'ytd', null],
      ['days=30&period=holding', 'holding', null],
    ] as const) {
      for (const currentScope of ['all', 'a_share', 'overseas'] as const) {
        const value = payload(currentScope)
        values[`trend:${rangeId}:${currentScope}`] = {
          ...value,
          range: { ...value.range, period, days },
          preview: null,
        }
      }
    }
    cacheMocks.readMany.mockResolvedValue({
      values,
      exactFresh: true,
      identity: CACHE_IDENTITY,
      expiresAt: Date.now() + 21600_000,
    })
    const get = mockPayloads()
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    await waitFor(() => expect(within(chart).getByText('官方累计收益')).toBeTruthy())
    expect(get.mock.calls.some(([path]) => path === '/api/portfolio/returns/bootstrap')).toBe(false)

    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    await waitFor(() => expect(cacheMocks.identity).toHaveBeenCalled())
    rerender(<PortfolioReturnsChart refreshVersion={2} />)
    await act(async () => {})
    expect(cacheMocks.identity.mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(get.mock.calls.some(([path]) => path === '/api/portfolio/returns/bootstrap')).toBe(false)
  })

  it('全集冷202期间切换筛选，完成后对齐当前期间且首页刷新不被明细阻塞', async () => {
    vi.useFakeTimers()
    const get = mockPayloads()
    const implementation = get.getMockImplementation()
    let bootstrapPending = true
    get.mockImplementation(async (path, options) => {
      if (path === '/api/portfolio/returns/bootstrap' && bootstrapPending) {
        throw new ApiError(202, '后台更新中', 2000)
      }
      return implementation?.(path, options) as never
    })
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)
    await act(async () => {})
    const chart = openDetails()
    await act(async () => {})
    fireEvent.click(within(chart).getByRole('button', { name: '7日' }))
    fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    await act(async () => {})
    expect(get.mock.calls.filter(([path]) => path === '/api/portfolio/returns?days=30&scope=all&period=days').length).toBeGreaterThanOrEqual(2)

    bootstrapPending = false
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(within(chart).getByRole('button', { name: '7日' }).getAttribute('aria-pressed')).toBe('true')
    expect(within(chart).getByRole('button', { name: '海外' }).getAttribute('aria-pressed')).toBe('true')
    expect(within(chart).getByText('官方累计收益')).toBeTruthy()
    expect(within(chart).queryByText('收益概览加载中…')).toBeNull()
  })

  it('整包在手时首页概览202不清空当前明细', async () => {
    const get = mockPayloads()
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    await waitFor(() => expect(cacheMocks.writeMany).toHaveBeenCalled())
    fireEvent.click(within(chart).getByRole('button', { name: '7日' }))
    fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
    await waitFor(() => expect(within(chart).getByRole('button', { name: '海外' }).getAttribute('aria-pressed')).toBe('true'))

    get.mockRejectedValue(new ApiError(202, '后台更新中', 2000))
    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    await act(async () => {})
    expect(within(chart).getByText('官方累计收益')).toBeTruthy()
    expect(within(chart).queryByText('收益曲线加载失败')).toBeNull()
  })

  it('盘中增量超过先前的共同刻度时三个市场一起扩轴，收益率和金额都能画全', async () => {
    let refreshed = false
    mockPayloads((scope) => {
      const next = payload(scope)
      if (refreshed && scope === 'all' && next.preview) {
        Object.assign(next.preview, { cumulative_return: -18.5, cumulative_pnl: -41250 })
        next.comparison_domain = { cumulative_return: { min: -18.5, max: 3.2 }, cumulative_pnl: { min: -41250, max: 7000 } }
      }
      return next
    })
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    await waitFor(() => expect(cacheMocks.writeMany).toHaveBeenCalled())
    refreshed = true
    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    await within(chart).findByText('-18.50%')
    const ticks = () => Array.from(chart.querySelectorAll('.returns-axis-label'), (el) => el.textContent)
    for (const mode of ['收益率', '收益金额']) {
      fireEvent.click(within(chart).getByRole('button', { name: '组合' }))
      fireEvent.click(within(chart).getByRole('button', { name: mode }))
      const labels = ticks()
      const line = chart.querySelector('.returns-line.is-preview')!
      expect(Number(line.getAttribute('y2'))).toBeLessThanOrEqual(132)
      fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
      expect(ticks()).toEqual(labels)
    }
  })

  it.each([
    { min: 0, max: 0, labels: ['0%', '0.01%'] },
    { min: -0.006, max: 0.006, labels: ['-0.01%', '0%', '0.01%'] },
  ])('全平或极小波动仍有可区分的刻度：$min 到 $max', async ({ min, max, labels }) => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.comparison_domain.cumulative_return = { min, max }
      next.points = next.points.map((point, i) => ({ ...point, cumulative_return: i === 1 ? min : max }))
      next.preview = null
      return next
    })
    render(<PortfolioReturnsChart />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    await waitFor(() => expect(Array.from(chart.querySelectorAll('.returns-axis-label'), (el) => el.textContent)).toEqual(labels))
  })

  it('起点和没有有效持仓本金的区间分别标明，不把约定的 100% 显示为实测覆盖', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.points = [next.points[0], { ...next.points[1], quality: 'no_exposure', actual_exposure: 0,
        covered_exposure: 0, coverage_pct: 100, daily_return: 0, daily_pnl: 0, cumulative_return: 0, cumulative_pnl: 0 }]
      next.preview = null
      return next
    })
    render(<PortfolioReturnsChart />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    const plot = await within(chart).findByRole('img')
    fireEvent.focus(plot)
    expect(within(chart).getByText('区间无持仓本金')).toBeTruthy()
    expect(within(chart).queryByText('净值覆盖')).toBeNull()
    fireEvent.keyDown(plot, { key: 'ArrowLeft' })
    expect(within(chart).getByText('曲线起点')).toBeTruthy()
  })

  it('缺少可计算收益的日期会单列，净值覆盖说明带实际日期', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.points[3] = { ...next.points[3], quality: 'unavailable', coverage_pct: 71,
        daily_pnl: null, daily_return: null, cumulative_pnl: null, cumulative_return: null }
      if (next.preview) next.preview.missing_count = 1
      return next
    })
    render(<PortfolioReturnsChart />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    expect(await within(chart).findByText(/08-29 的累计收益留空/)).toBeTruthy()
    expect(within(chart).getByText(/08-29 的净值覆盖为 71.00%/)).toBeTruthy()
  })

  it('首页官净截止日错位时不覆盖整包官方曲线并隐藏旧preview', async () => {
    let changed = false
    mockPayloads((scope) => {
      const next = payload(scope)
      if (changed && scope === 'all') {
        next.as_of = '2026-08-29'
        next.summary.period_return = 9.99
      }
      return next
    })
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    await waitFor(() => expect(cacheMocks.writeMany).toHaveBeenCalled())
    // writeMany 是 bootstrap then 内的 fire-and-forget 调用点；必须等旧 preview 真正提交到
    // 明细后再制造官净错位，否则旧 bootstrap 的后续 setState 会与本轮 overview 响应竞争。
    await waitFor(() => expect(within(chart).getByText('+2.32%')).toBeTruthy())
    changed = true
    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    const overview = screen.getByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+9.99%')).toBeTruthy())

    expect(within(chart).getByText('+2.31%')).toBeTruthy()
    expect(within(chart).queryByText('+9.99%')).toBeNull()
    await waitFor(() => expect(within(chart).getAllByText('盘中预估待更新').length).toBeGreaterThan(0))
  })

  it('首页资金指纹错位时不把新份额preview拼到旧官方曲线', async () => {
    let changed = false
    mockPayloads((scope) => {
      const next = payload(scope)
      if (changed && scope === 'all') {
        next.summary.period_return = 9.99
        next.fingerprints.transactions = 'sha256:new-transactions'
      }
      return next
    })
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)
    await screen.findByText('+2.31%')
    const chart = openDetails()
    await waitFor(() => expect(cacheMocks.writeMany).toHaveBeenCalled())
    await waitFor(() => expect(within(chart).getByText('+2.32%')).toBeTruthy())

    changed = true
    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    await waitFor(() => expect(within(screen.getByTestId('portfolio-returns-chart')).getByText('+9.99%')).toBeTruthy())
    expect(within(chart).getByText('+2.31%')).toBeTruthy()
    await waitFor(() => expect(within(chart).getAllByText('盘中预估待更新').length).toBeGreaterThan(0))
  })

  it('后台失败的非法重试字段按 5 秒兜底，不连续打请求', async () => {
    vi.useFakeTimers()
    const get = mockPayloads((scope) => ({ ...payload(scope), refresh: {
      state: 'error', computed_at: '2026-09-09T09:00:00Z', age_ms: 10000,
      retry_after_ms: 'abc' as unknown as number,
    } }))
    render(<PortfolioReturnsChart />)
    await act(async () => {})
    expect(get).toHaveBeenCalledTimes(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(4999) })
    expect(get).toHaveBeenCalledTimes(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(get).toHaveBeenCalledTimes(2)
  })

  it('首页概览冷启动 202 自动重试，成功后停止短轮询且卸载不泄漏', async () => {
    vi.useFakeTimers()
    let pending = true
    const get = vi.spyOn(api, 'get').mockImplementation(async (path) => {
      if (pending) throw new ApiError(202, '后台更新中')
      return payload(scopeFromPath(path)) as never
    })
    const { unmount } = render(<PortfolioReturnsChart />)
    await act(async () => {})
    expect(get).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(/收益曲线加载失败/)).toBeNull()
    expect(screen.getAllByText('收益概览加载中…').length).toBeGreaterThan(0)
    pending = false
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(get).toHaveBeenCalledTimes(2)
    expect(screen.getByText('+2.31%')).toBeTruthy()
    await act(async () => { await vi.advanceTimersByTimeAsync(4000) })
    expect(get).toHaveBeenCalledTimes(2)
    unmount()
    await act(async () => { await vi.advanceTimersByTimeAsync(4000) })
    expect(get).toHaveBeenCalledTimes(2)
  })

  it('资金事实失效后的 202 清除旧曲线，随后可恢复新结果', async () => {
    vi.useFakeTimers()
    const get = mockPayloads()
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={1} />)
    await act(async () => {})
    expect(screen.getByText('+2.31%')).toBeTruthy()
    get.mockRejectedValue(new ApiError(202, '后台更新中'))
    rerender(<PortfolioReturnsChart refreshVersion={2} />)
    await act(async () => {})
    expect(screen.queryByText('+2.31%')).toBeNull()
    expect(screen.getAllByText('收益概览加载中…').length).toBeGreaterThan(0)
    get.mockImplementation(async (path) => payload(scopeFromPath(path)) as never)
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(screen.getByText('+2.31%')).toBeTruthy()
  })

  it('资金事实失效时月度收益也立即隐藏旧金额', async () => {
    // 月历默认打开北京当年，固定在 monthlyPayload 的样例日，保留真实轮询计时器。
    vi.spyOn(Date, 'now').mockReturnValue(Date.parse('2026-08-02T12:00:00+08:00'))
    cacheMocks.has.mockReturnValue(false)
    const get = mockPayloads()
    let monthlyPnl = 5
    get.mockImplementation(async (path) => {
      if (String(path).startsWith(MONTHLY_URL)) return monthlyPayload(monthlyPnl) as never
      return payload(scopeFromPath(path)) as never
    })
    const { rerender } = render(<PortfolioReturnsChart invalidated={false} refreshVersion={1} />)
    await waitFor(() => expect(screen.getByText('+2.31%')).toBeTruthy())
    openDetails()
    fireEvent.click(within(screen.getByLabelText('收益明细视图')).getByRole('button', { name: '月度收益' }))
    await waitFor(() => expect(document.querySelector('.cal-total')?.textContent).toContain('+5.00'))

    const monthlyCalls = () => get.mock.calls.filter(([path]) => String(path).startsWith(MONTHLY_URL)).length
    const monthlyCallsBeforeRefresh = monthlyCalls()
    rerender(<PortfolioReturnsChart invalidated={false} refreshVersion={2} />)
    await act(async () => {})
    expect(monthlyCalls()).toBe(monthlyCallsBeforeRefresh)
    expect(document.querySelector('.cal-total')?.textContent).toContain('+5.00')

    monthlyPnl = 6
    cacheMocks.identity.mockResolvedValue({
      token: { ...CACHE_TOKEN, data_token: 'facts-2' },
      version: 'v1',
    })
    rerender(<PortfolioReturnsChart invalidated={false} refreshVersion={2.5} />)
    await waitFor(() => expect(document.querySelector('.cal-total')?.textContent).toContain('+6.00'))

    rerender(<PortfolioReturnsChart invalidated refreshVersion={3} />)
    expect(document.querySelector('.cal-total')).toBeNull()
    expect(screen.queryByText('+6.00')).toBeNull()
    expect(screen.getByTestId('earnings-invalidated')).toBeTruthy()

    monthlyPnl = 7
    rerender(<PortfolioReturnsChart invalidated={false} refreshVersion={4} />)
    await waitFor(() => expect(document.querySelector('.cal-total')?.textContent).toContain('+7.00'))
  })

  it('月度发现新官方令牌后切回走势会丢弃旧曲线', async () => {
    mockPayloads()
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={1} />)
    await waitFor(() => expect(screen.getByText('+2.31%')).toBeTruthy())
    openDetails()
    await waitFor(() => expect(screen.getAllByText('+2.31%').length).toBeGreaterThan(1))
    fireEvent.click(within(screen.getByLabelText('收益明细视图')).getByRole('button', { name: '月度收益' }))
    cacheMocks.identity.mockResolvedValue({ token: { ...CACHE_TOKEN, data_token: 'facts-2' }, version: 'v1' })
    rerender(<PortfolioReturnsChart refreshVersion={2} />)
    await act(async () => {})
    fireEvent.click(within(screen.getByLabelText('收益明细视图')).getByRole('button', { name: '收益走势' }))
    await waitFor(() => expect(within(screen.getByTestId('portfolio-returns-detail')).queryByText('+2.31%')).toBeNull())
  })

  it('月度重验周期到期后只重挂载一次，普通刷新不再重挂载', async () => {
    cacheMocks.has.mockReturnValue(false)
    let now = 1_000_000
    vi.spyOn(Date, 'now').mockImplementation(() => now)
    const get = mockPayloads()
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={1} />)
    await waitFor(() => expect(screen.getByText('+2.31%')).toBeTruthy())
    openDetails()
    fireEvent.click(within(screen.getByLabelText('收益明细视图')).getByRole('button', { name: '月度收益' }))
    await screen.findByTestId('earnings-year-total')
    const monthlyCalls = () => get.mock.calls.filter(([path]) => String(path).startsWith(MONTHLY_URL)).length
    await act(async () => {})
    const beforeExpiry = monthlyCalls()

    now += CACHE_TOKEN.exact_revalidate_after_seconds * 1000 + 1
    rerender(<PortfolioReturnsChart refreshVersion={2} />)
    await waitFor(() => expect(monthlyCalls()).toBe(beforeExpiry + 1))
    rerender(<PortfolioReturnsChart refreshVersion={3} />)
    await act(async () => {})
    expect(monthlyCalls()).toBe(beforeExpiry + 1)
  })

  it('普通刷新不打断正在校准的月度日历', async () => {
    cacheMocks.has.mockReturnValue(false)
    const get = mockPayloads()
    get.mockImplementation(async (path) => (String(path).startsWith(MONTHLY_URL)
      ? monthlyPayload(null, 'calibrating') as never
      : payload(scopeFromPath(path)) as never))
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={1} />)
    await screen.findByText('+2.31%')
    openDetails()
    fireEvent.click(within(screen.getByLabelText('收益明细视图')).getByRole('button', { name: '月度收益' }))
    await screen.findByTestId('earnings-calibrating')
    const monthlyCalls = () => get.mock.calls.filter(([path]) => String(path).startsWith(MONTHLY_URL)).length
    const before = monthlyCalls()

    rerender(<PortfolioReturnsChart refreshVersion={2} />)
    await act(async () => {})
    expect(monthlyCalls()).toBe(before)
    expect(screen.getByTestId('earnings-calibrating')).toBeTruthy()
  })

  it('收益明细弹层独立展示当前筛选结果的旧数据时间', async () => {
    mockPayloads((scope) => ({ ...payload(scope), refresh: {
      state: 'refreshing', computed_at: '2026-09-09T09:00:00Z', age_ms: 10000, retry_after_ms: 2000,
    } }))
    render(<PortfolioReturnsChart />)
    await waitFor(() => expect(screen.getByText('+2.31%')).toBeTruthy())
    const details = openDetails()
    expect(within(details).getByText(/后台更新中 · 数据时间/)).toBeTruthy()
  })

  it('首页只展示固定30日TWR概览，完整筛选/质量/日历进入收益明细', async () => {
    const get = mockPayloads()
    render(<PortfolioReturnsChart totalMarket="333,605.78" />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    expect(get).toHaveBeenCalledWith(
      '/api/portfolio/returns?days=30&scope=all&period=days',
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    )
    expect(within(overview).getByText('333,605.78')).toBeTruthy()
    expect(within(overview).getByText('+2.32%')).toBeTruthy()
    expect(overview.querySelector('.returns-overview-line.is-official')).toBeTruthy()
    expect(overview.querySelector('.returns-overview-line.is-partial')).toBeTruthy()
    expect(overview.querySelector('.returns-overview-line.is-preview')).toBeTruthy()
    expect(within(overview).getByText('部分披露')).toBeTruthy()
    expect(within(overview).getByRole('img', { name: /浅色短虚线为部分披露，末端带圆点的虚线为含预估走势/ })).toBeTruthy()
    expect(within(overview).queryByRole('button', { name: '收益率' })).toBeNull()
    expect(within(overview).queryByRole('button', { name: '月度收益' })).toBeNull()
    expect(within(overview).queryByRole('button', { name: /数据说明/ })).toBeNull()

    const chart = openDetails()
    expect(within(chart).getByRole('button', { name: '收益率' }).getAttribute('aria-pressed')).toBe('true')
    expect(within(chart).queryByRole('button', { name: '资产' })).toBeNull()
    expect(chart.querySelector('.returns-zero')).toBeTruthy()
    expect(chart.querySelector('.returns-line.is-official')).toBeTruthy()
    expect(chart.querySelector('.returns-line.is-partial')).toBeTruthy()
    expect(chart.querySelector('.returns-line.is-preview')).toBeTruthy()
    expect(chart.querySelectorAll('.returns-event')).toHaveLength(2)
    expect(within(chart).getByText('+6,284.53')).toBeTruthy()
    expect(chart.textContent).not.toContain('6,300.46')
    const partialSegments = chart.querySelectorAll('.returns-line.is-partial')
    const previewSegment = chart.querySelector('.returns-line.is-preview')
    expect(previewSegment?.getAttribute('x1')).toBe(
      partialSegments[partialSegments.length - 1]?.getAttribute('x2'),
    )
    const infoButton = within(chart).getByRole('button', { name: /数据说明/ })
    expect(chart.querySelector('.returns-quality')).toBeTruthy()
    expect(chart.querySelector('.returns-plot-wrap > .returns-legend')).toBeTruthy()
    expect(within(screen.getByLabelText('收益明细视图')).getByRole('button', { name: '月度收益' })).toBeTruthy()
    expect(infoButton.getAttribute('aria-controls')).toBeNull()
    fireEvent.click(infoButton)
    expect(infoButton.getAttribute('aria-controls')).toBe('returns-data-notes')
    expect(within(chart).getAllByText('部分净值未披露').length).toBeGreaterThanOrEqual(2)
    expect(within(chart).getByText(/2 天的官方净值只覆盖部分持仓；最低覆盖 90\.00%，未覆盖仓位 10\.00%/)).toBeTruthy()
    expect(infoButton.textContent).toContain(`${chart.querySelectorAll('.returns-notes li').length}项`)
  })

  it('曲线增量和缺样提示均随所选范围切换，已进入曲线的基金不重复计数', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      if (scope === 'overseas' && next.preview) {
        Object.assign(next.preview, { daily_pnl: -50, contribution_count: 1, missing_count: 3, mixed_nav_dates: true })
      }
      return next
    })
    render(<PortfolioReturnsChart />)
    await screen.findByRole('button', { name: '收益明细' })
    const chart = openDetails()
    const increment = within(chart).getByText('曲线预估增量', { exact: false, selector: '.returns-kpi > span' }).parentElement!
    await waitFor(() => expect(increment.querySelector('span')?.textContent?.trim()).toBe('曲线预估增量 计入 2 只'))
    fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
    await waitFor(() => expect(increment.textContent).toContain('计入 1 只 · 缺 3 只'))
    expect(increment.querySelector('strong')?.textContent).toBe('-50.00')
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    expect(within(chart).getByText('所选基金的预估对应不同净值日。')).toBeTruthy()
  })

  it('所选范围当天全部休市：增量是 0 并写明休市，不说成预估待更新', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      if (scope === 'overseas' && next.preview) {
        Object.assign(next.preview, { daily_pnl: 0, daily_return: 0, contribution_count: 0, missing_count: 0 })
      }
      return next
    })
    render(<PortfolioReturnsChart />)
    await screen.findByRole('button', { name: '收益明细' })
    const chart = openDetails()
    const increment = within(chart).getByText('曲线预估增量', { exact: false, selector: '.returns-kpi > span' }).parentElement!
    fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
    await waitFor(() => expect(increment.querySelector('span')?.textContent?.trim()).toBe('曲线预估增量 休市'))
    expect(increment.querySelector('strong')?.textContent).toBe('0.00')
    expect(within(chart).queryByText('盘中预估待更新')).toBeNull()
  })

  it('收益明细切换收益率/金额时，Tooltip始终保留完整指标', async () => {
    mockPayloads()
    render(<PortfolioReturnsChart />)
    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()

    fireEvent.click(within(chart).getByRole('button', { name: '收益金额' }))
    expect(within(chart).getByRole('button', { name: '收益金额' }).getAttribute('aria-pressed')).toBe('true')
    const svg = within(chart).getByRole('img')
    expect(svg.getAttribute('aria-label')).toContain('左右方向键')
    fireEvent.focus(svg)
    expect(within(chart).getByText('预估增量收益率')).toBeTruthy()
    expect(within(chart).getByText('曲线预估增量', { selector: 'dt' })).toBeTruthy()
    expect(within(chart).getByText('累计收益金额', { selector: 'dt' })).toBeTruthy()
    expect(within(chart).getByText('累计收益率', { selector: 'dt' })).toBeTruthy()
    expect(within(chart).queryByText('净值覆盖')).toBeNull()
    expect(within(chart).getAllByText('预估').length).toBeGreaterThan(0)
    fireEvent.keyDown(svg, { key: 'ArrowLeft' })
    expect(within(chart).getByText('净值覆盖')).toBeTruthy()

    fireEvent.click(within(chart).getByRole('button', { name: '收益率' }))
    fireEvent.focus(svg)
    expect(within(chart).getByText('累计收益率', { selector: 'dt' })).toBeTruthy()
    expect(within(chart).getByText('累计收益金额', { selector: 'dt' })).toBeTruthy()
  })

  it('v1.13.3:首页近30日按收益率画线，标题收益率与金额成对，纵轴含 0 的整齐刻度、横轴首尾日期', async () => {
    mockPayloads()
    render(<PortfolioReturnsChart totalMarket="333,605.78" />)
    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const official = overview.querySelector('.returns-overview-metrics > .is-official')!
    expect(official.textContent).toBe('近30日收益（官方）截至 08-28+2.31%+6,284.53')
    expect(within(official as HTMLElement).getByRole('button', { name: '近30日收益说明' })).toBeTruthy()
    const preview = overview.querySelector('.returns-overview-metrics > .is-preview')!
    expect(preview.textContent).toBe('含预估估算于 08-30 14:30+2.32%+6,300.46')
    // 收益率 0 ~ 2.51%(含预估 2.32%)→ 步长 1%，最多 5 个刻度且必含 0。
    expect(Array.from(overview.querySelectorAll('.returns-overview-yaxis span')).map((tick) => tick.textContent))
      .toEqual(['0%', '1%', '2%', '3%'])
    const dates = Array.from(overview.querySelectorAll('.returns-overview-dates span'))
    expect(dates[0].textContent).toBe('08-25')
    expect(dates[0].className).toBe('is-start')
    expect(dates[dates.length - 1].textContent).toBe('08-30')
    expect(dates[dates.length - 1].className).toBe('is-end')
    // 面积只铺在连成一片的官方 / 部分披露线段下，预估虚线不铺；渐变 id 不含冒号。
    const areas = overview.querySelectorAll('.returns-overview-area')
    expect(areas).toHaveLength(1)
    const gradientId = overview.querySelector('linearGradient')!.id
    expect(gradientId).toMatch(/^returns-overview-area-[A-Za-z0-9_-]+$/)
    expect(areas[0].getAttribute('fill')).toBe(`url(#${gradientId})`)
    expect(within(overview).getByRole('button', { name: /收益明细/ })).toBeTruthy()
  })

  it('首页简线图对低覆盖空点留白，不跨缺失日期伪造连续收益', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.points.splice(1, 0, {
        date: '2026-08-26', interval_start: '2026-08-25', daily_return: null, cumulative_return: null,
        daily_pnl: null, cumulative_pnl: null, actual_exposure: 100_000, covered_exposure: 70_000,
        closing_exposure: 100_000, coverage_pct: 70, quality: 'unavailable', precision: 'exact', events: [],
      })
      return next
    })
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    expect(overview.querySelectorAll('.returns-overview-line.is-official')).toHaveLength(1)
    expect(overview.querySelectorAll('.returns-overview-line.is-partial')).toHaveLength(1)
  })

  it('首次全集对齐三市场，盘中刷新不重建全集且短期切换复用分组预估，金额遮罩不泄露精确数', async () => {
    const get = mockPayloads()
    const { rerender } = render(<PortfolioReturnsChart mask totalMarket="••••" refreshVersion={0} />)
    const overview = await screen.findByTestId('portfolio-returns-chart')
    // v1.13.3:总资产、近30日与含预估金额都遮罩；收益率(含纵轴刻度)不是金额，照常显示。
    await waitFor(() => expect(within(overview).getAllByText('••••').length).toBeGreaterThanOrEqual(3))
    expect(within(overview).getByText('+2.31%')).toBeTruthy()
    expect(overview.textContent).not.toMatch(/6,284\.53|6,300\.46|6,500/)
    expect(Array.from(overview.querySelectorAll('.returns-overview-yaxis span')).every((tick) => tick.textContent?.endsWith('%'))).toBe(true)

    const chart = openDetails()
    await waitFor(() => expect(get).toHaveBeenCalledWith('/api/portfolio/returns/bootstrap'))
    await waitFor(() => expect(cacheMocks.writeMany).toHaveBeenCalled())
    expect(within(chart).getAllByText('••••').length).toBeGreaterThan(0)
    rerender(<PortfolioReturnsChart mask totalMarket="••••" refreshVersion={1} />)
    await waitFor(() => expect(cacheMocks.identity).toHaveBeenCalled())
    expect(get.mock.calls.filter(([path]) => path === '/api/portfolio/returns/bootstrap')).toHaveLength(1)
    const beforeScopeSwitch = get.mock.calls.length
    fireEvent.click(within(chart).getByRole('button', { name: 'A股' }))
    await waitFor(() => expect(within(chart).getByRole('button', { name: 'A股' }).getAttribute('aria-pressed')).toBe('true'))
    expect(get.mock.calls.slice(beforeScopeSwitch).map(([path]) => path)).toEqual([])
    expect(get.mock.calls.filter(([path]) => path === '/api/portfolio/returns/bootstrap')).toHaveLength(1)
    expect(chart.textContent).not.toContain('6,284.53')
  })

  it('刷新失败保留上一份可用数据，三市场局部失败也不丢失旧 scope，并在移动布局保留通用重试入口', async () => {
    let failedScopes = new Set<PortfolioReturnScope>()
    let holdRequests = false
    const pending: Array<{
      scope: PortfolioReturnScope
      resolve: (value: PortfolioReturnsPayload) => void
      reject: (reason: Error) => void
    }> = []
    const get = vi.spyOn(api, 'get').mockImplementation(async (path) => {
      const requestedScope = scopeFromPath(path)
      if (holdRequests) {
        return await new Promise<PortfolioReturnsPayload>((resolve, reject) => {
          pending.push({ scope: requestedScope, resolve, reject })
        })
      }
      if (failedScopes.has(requestedScope)) throw new Error('test refresh failure')
      return payload(requestedScope)
    })
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)
    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(get).toHaveBeenCalledTimes(1))
    const chart = openDetails()
    await waitFor(() => expect(get.mock.calls.length).toBeGreaterThanOrEqual(4))

    failedScopes = new Set(['all'])
    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    await within(chart).findByRole('button', { name: /收益曲线更新失败，重试收益/ })
    expect(within(overview).getByText('+2.31%')).toBeTruthy()
    const overviewRetry = within(overview).queryByRole('button', { name: '收益概览更新失败 · 重试' })
    fireEvent.click(within(screen.getByRole('dialog', { name: '收益明细' })).getByRole('button', { name: '关闭' }))

    failedScopes = new Set(['a_share'])
    holdRequests = true
    if (overviewRetry) fireEvent.click(overviewRetry)
    else fireEvent.click(within(overview).getByRole('button', { name: '收益明细' }))
    await waitFor(() => expect(pending.length).toBeGreaterThan(0))
    if (overviewRetry) expect(overviewRetry.getAttribute('aria-busy')).toBe('true')
    await act(async () => {
      pending.splice(0).forEach((request) => {
        if (failedScopes.has(request.scope)) request.reject(new Error('test refresh failure'))
        else request.resolve(payload(request.scope))
      })
      await Promise.resolve()
    })
    expect(within(overview).queryByRole('button', { name: '收益概览更新失败 · 重试' })).toBeNull()
    expect(within(overview).getByRole('status').textContent).not.toContain('更新失败')
    const recoveredChart = screen.queryByTestId('portfolio-returns-detail') ?? openDetails()
    expect(within(recoveredChart).getByRole('button', { name: /收益曲线更新失败，重试收益/ })).toBeTruthy()
    holdRequests = false
    failedScopes = new Set()
    const beforeScopeRetry = get.mock.calls.length
    fireEvent.click(within(recoveredChart).getByRole('button', { name: 'A股' }))
    await waitFor(() => expect(get.mock.calls.length).toBeGreaterThan(beforeScopeRetry))
    expect(get.mock.calls.slice(beforeScopeRetry).some(([path]) => String(path).includes('scope=a_share'))).toBe(true)
  })

  it('7日、90日、今年和持仓以来使用服务端全集逐项结果且页内零重拉', async () => {
    const get = mockPayloads((scope) => payload(scope))
    render(<PortfolioReturnsChart />)
    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()

    await waitFor(() => expect(get).toHaveBeenCalledWith('/api/portfolio/returns/bootstrap'))
    await waitFor(() => expect(cacheMocks.writeMany).toHaveBeenCalled())
    await act(async () => { await Promise.resolve() })
    const calls = get.mock.calls.length
    fireEvent.click(within(chart).getByRole('button', { name: '7日' }))
    fireEvent.click(within(chart).getByRole('button', { name: '90日' }))
    fireEvent.click(within(chart).getByRole('button', { name: '今年' }))
    fireEvent.click(within(chart).getByRole('button', { name: '持仓以来' }))
    await waitFor(() => expect(within(chart).getByRole('button', { name: '持仓以来' }).getAttribute('aria-pressed')).toBe('true'))
    expect(get.mock.calls.slice(calls).map(([path]) => path)).toEqual([])
  })

  it('旧后端或错误 mock 返回空结构时局部失败，不抛出渲染异常', async () => {
    const get = vi.spyOn(api, 'get').mockResolvedValue({} as PortfolioReturnsPayload)
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByRole('alert').textContent).toContain('收益概览加载失败'))
    fireEvent.click(within(overview).getByRole('button', { name: '重试' }))
    await waitFor(() => expect(get).toHaveBeenCalledTimes(2))
    const chart = openDetails()
    await waitFor(() => expect(within(chart).getByRole('alert').textContent).toContain('收益曲线加载失败'))
    expect(within(chart).getByRole('button', { name: '重新加载' })).toBeTruthy()
    expect(within(chart).getByRole('button', { name: '数据说明 · 未能加载' })).toBeTruthy()
  })

  it('收益明细在首批数据返回前显示加载说明', async () => {
    vi.spyOn(api, 'get').mockImplementation(() => new Promise<never>(() => {}))
    render(<PortfolioReturnsChart />)
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: '数据说明 · 加载中' }))
    expect(within(chart).getByText('正在读取收益数据…')).toBeTruthy()
  })

  it('首次请求未返回前只显示未知占位，不把加载中误写成暂无预估', async () => {
    const pending: Array<{ scope: PortfolioReturnScope; resolve: (value: PortfolioReturnsPayload) => void }> = []
    vi.spyOn(api, 'get').mockImplementation((path) => new Promise<PortfolioReturnsPayload>((resolve) => {
      pending.push({ scope: scopeFromPath(path), resolve })
    }))
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    expect(within(overview).queryByText('暂无新增预估')).toBeNull()
    expect(overview.textContent).not.toContain('截至 —')
    expect(overview.querySelectorAll('.returns-overview-empty')).toHaveLength(2)

    await act(async () => {
      pending.splice(0).forEach((request) => request.resolve(payload(request.scope)))
      await Promise.resolve()
    })
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
  })

  it('收益说明数量只统计收益注释，数据状态有风险时仍保留警示，状态块只读', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.points = next.points.slice(0, 3).map((point) => (
        point.quality === 'partial' ? { ...point, quality: 'official' as const } : point
      ))
      next.preview = null
      return next
    })
    const dataStatus = {
      label: '持仓数据状态 · 留意1', detail: '统计范围:当前持仓', tone: 'risk' as const,
      freshness: '实时 14:30:00', freshnessKind: 'live' as const,
    }
    const { rerender } = render(<PortfolioReturnsChart dataStatus={dataStatus} />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()
    const info = within(chart).getByRole('button', { name: /数据说明/ })
    await waitFor(() => expect(info.textContent).toContain('状态待看'))
    expect(info.getAttribute('aria-label')).toBeNull()
    expect(info.getAttribute('title')).toBe('统计范围:当前持仓')
    expect(info.classList.contains('has-notes')).toBe(true)

    rerender(<PortfolioReturnsChart dataStatus={{ ...dataStatus, tone: 'waiting' }} />)
    expect(info.textContent).toContain('等待更新')
    expect(info.classList.contains('has-notes')).toBe(false)

    rerender(<PortfolioReturnsChart dataStatus={{ ...dataStatus, label: '持仓数据状态 · 正常', tone: 'ok' }} />)
    expect(info.textContent).toContain('正常')
    expect(info.classList.contains('has-notes')).toBe(false)
    expect(info.getAttribute('title')).toBeNull()
    fireEvent.click(info)
    const status = chart.querySelector('.returns-data-status')
    expect(status?.textContent).toBe('持仓数据状态 · 正常实时 14:30:00')
    expect(status?.tagName).toBe('DIV')
    expect(within(chart).queryByRole('button', { name: /数据状态/ })).toBeNull()
    expect(within(chart).queryByText(/诊断/)).toBeNull()
  })

  it('预估全缺失时显示质量缺口，不伪造虚线或图例', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.preview = {
        date: '2026-08-30', base_date: '2026-08-29', base_quality: 'partial',
        base_exposure: 106_500, base_age_days: 1, as_of: '2026-08-30T14:30:00+08:00',
        daily_return: null, cumulative_return: null, daily_pnl: null, cumulative_pnl: null,
        quality: 'estimated', contribution_count: 0, missing_count: 1,
        deduplicated_count: 0, mixed_nav_dates: false,
      }
      return next
    })
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    expect(within(overview).queryByText('暂无新增预估')).toBeNull()
    expect(overview.querySelector('.returns-overview-line.is-preview')).toBeNull()
    expect(overview.querySelector('.returns-overview-dates span:last-child')?.textContent).toBe('08-29')
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    expect(within(chart).getAllByText('预估缺 1 只').length).toBeGreaterThanOrEqual(2)
    expect(within(chart).getAllByText('盘中预估待更新')).toHaveLength(2)
    expect(overview.querySelector('.is-preview .metric-asof')).toBeNull()
    expect(chart.textContent).not.toContain('估算于')
    expect(chart.textContent).not.toContain('截至 —')
    expect(chart.querySelector('.returns-line.is-preview')).toBeNull()
    expect(chart.querySelector('.returns-legend .is-preview')).toBeNull()
    expect(chart.querySelector('.returns-x-label:last-of-type')?.textContent).toBe('08-29')
  })

  it.each([
    ['周末', '2026-08-30T09:15:00+08:00', '估算于 08-30 09:15', false],
    ['缓存时间比周日横轴早', '2026-08-28T17:35:00+08:00', '估算于 08-28 17:35', false],
    ['跨时区的周一开盘前', '2026-08-30T23:50:00Z', '估算于 08-31 07:50', false],
    ['混合净值日', '2026-08-30T00:05:00+08:00', '估算于 08-30 00:05', true],
    ['无时间', null, '', false],
    ['只有日期', '2026-08-30', '', false],
    ['无时区', '2026-08-30T15:00:00', '', false],
    ['无效时间', '2026-08-30T42:00:00+08:00', '', false],
    ['无效日期', '2026-02-30T14:30:00+08:00', '', false],
  ] as const)('%s：预估展示北京时间，不能把画图坐标当净值截止日', async (_, asOf, expected, mixed) => {
    mockPayloads((scope) => {
      const next = payload(scope)
      if (next.preview) {
        next.preview.as_of = asOf
        next.preview.mixed_nav_dates = mixed
        if (asOf?.endsWith('Z')) next.preview.date = '2026-08-31'
      }
      return next
    })
    render(<PortfolioReturnsChart />)
    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.32%')).toBeTruthy())
    expect(overview.querySelector('.is-official .metric-asof')?.textContent).toBe('截至 08-28')
    expect(overview.querySelector('.is-preview .metric-asof')?.textContent ?? '').toBe(expected)
    const chart = openDetails()
    await waitFor(() => expect(within(chart).getByText('+2.32%')).toBeTruthy())
    const estimate = within(chart).getByText('含最新预估', { selector: '.returns-kpi > span' })
    expect(estimate.querySelector('em')?.textContent ?? '').toBe(expected)
    if (mixed) expect(within(chart).getByText('预估日期不一')).toBeTruthy()
    fireEvent.focus(within(chart).getByRole('img'))
    expect(chart.querySelector('.returns-tooltip strong')?.textContent).toBe(expected)
    expect(chart.querySelector('.returns-tooltip')?.textContent).toContain('预估增量')
  })

  it('预估基点不在收益点中时不推进横轴，也不进入可选 Tooltip', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      if (next.preview) next.preview.base_date = '2026-08-26'
      return next
    })
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    expect(within(overview).getByText('+2.32%')).toBeTruthy()
    expect(overview.querySelector('.returns-overview-line.is-preview')).toBeNull()
    expect(overview.querySelector('.returns-overview-dates span:last-child')?.textContent).toBe('08-29')

    const chart = openDetails()
    expect(chart.querySelector('.returns-line.is-preview')).toBeNull()
    expect(chart.querySelector('.returns-legend .is-preview')).toBeNull()
    expect(chart.querySelector('.returns-x-label:last-of-type')?.textContent).toBe('08-29')
    fireEvent.focus(within(chart).getByRole('img'))
    expect(chart.querySelector('.returns-tooltip strong')?.textContent).toBe('2026-08-29')
  })

  it('互认份额的含息依据中断时单独解释，不误称为交易流水需要推断', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.quality.degraded_codes = ['968998']
      next.quality.degraded_reasons = { '968998': 'mutual_return_unverified' }
      next.quality.mutual_gap_dates = ['2026-08-27']
      next.range.period_complete = false
      return next
    })
    render(<PortfolioReturnsChart />)
    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    expect(within(overview).getByText(/累计只计已核实部分/)).toBeTruthy()
    expect(within(chart).getByText(/2026-08-27 覆盖 90.00%/)).toBeTruthy()
    expect(within(chart).getByText(/恢复计算后，累计包含此前已核实的贡献/)).toBeTruthy()
    expect(within(chart).getByText(/所选起点早于当前可用官方历史/)).toBeTruthy()
    expect(within(chart).queryByText(/交易流水或公司行动需要推断/)).toBeNull()
  })

  it('互认缺口覆盖低于门槛时概览和详情均说明留空，同时保留交易日缺净值的独立原因', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.quality.degraded_codes = ['968998']
      next.quality.degraded_reasons = { '968998': 'cash_flow_nav_missing' }
      next.quality.mutual_gap_codes = ['968998']
      next.quality.mutual_gap_dates = ['2026-08-27']
      next.coverage_thresholds.partial_min_pct = 85
      Object.assign(next.points[1], { quality: 'unavailable', coverage_pct: 81, daily_pnl: null,
        cumulative_pnl: null, daily_return: null, cumulative_return: null })
      return next
    })
    render(<PortfolioReturnsChart />)
    const overview = await screen.findByTestId('portfolio-returns-chart')
    await within(overview).findByText(/1 天覆盖低于 85%，当天累计收益留空/)
    expect(within(overview).queryByText(/累计只计已核实部分/)).toBeNull()
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    expect(within(chart).getByText(/2026-08-27 覆盖 81.00%，累计留空/)).toBeTruthy()
    expect(within(chart).getByText(/从该日起累计收益留空/)).toBeTruthy()
    expect(within(chart).getAllByText('交易日净值缺失 1 只').length).toBeGreaterThanOrEqual(1)
    expect(within(chart).queryByText(/流水不完整/)).toBeNull()
    expect(within(chart).getByText(/覆盖率低于 85% 的日期留空/)).toBeTruthy()
    expect(within(chart).queryByText(/交易流水或公司行动需要推断/)).toBeNull()
  })

  it('官净抓取失败与跨日预估都显式提示，不静默伪装精确', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      next.quality.precision = 'inferred'
      next.quality.degraded_codes = ['B']
      next.quality.degraded_reasons = { B: 'nav_history_unavailable_fallback_exposure' }
      next.quality.nav_unavailable_codes = ['B']
      if (next.preview) next.preview.base_age_days = 3
      return next
    })
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    // 同一只基金同时在 nav_unavailable_codes 里，只说明一次，也不说成流水近似
    expect(within(chart).getAllByText('官方历史不足 1 只').length).toBeGreaterThanOrEqual(2)
    expect(within(chart).getByText(/本金使用已有官净/)).toBeTruthy()
    expect(within(chart).queryByText(/流水或份额近似|官方净值资料不足|流水不完整/)).toBeNull()
    expect(within(chart).getAllByText('预估点间隔 3 日').length).toBeGreaterThanOrEqual(2)
  })

  it('三个市场摘要统一到共同官方截止日，较晚官方点单独标识', async () => {
    const get = mockPayloads((scope) => {
      const next = payload(scope)
      if (scope === 'all') {
        next.as_of = '2026-08-27'
        next.summary.period_return = 1.2
        next.summary.period_pnl = 1_200
        next.refresh = { state: 'fresh', computed_at: '2026-08-30T02:00:00Z', age_ms: 0, retry_after_ms: 0 }
      } else if (scope === 'overseas') {
        next.as_of = '2026-08-29'
        next.summary.period_return = 2.51462
        next.summary.period_pnl = 6_500
        next.points[1].quality = 'official'
        next.points[3].quality = 'official'
      }
      return next
    })
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+1.20%')).toBeTruthy())
    const chart = openDetails()
    await waitFor(() => expect(cacheMocks.writeMany).toHaveBeenCalled())
    const overviewCalls = () => get.mock.calls.filter(([path]) => path === '/api/portfolio/returns?days=30&scope=all&period=days').length
    const beforeRefresh = overviewCalls()
    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    await waitFor(() => expect(overviewCalls()).toBeGreaterThan(beforeRefresh))
    fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
    await waitFor(() => expect(within(chart).getByRole('button', { name: '海外' }).getAttribute('aria-pressed')).toBe('true'))
    await waitFor(() => expect(within(chart).getAllByText(/截至 08-27/)).toHaveLength(2))
    expect(within(chart).getByText('+1.20%')).toBeTruthy()
    expect(within(chart).getByText('+1,200.00')).toBeTruthy()
    expect(chart.querySelectorAll('.returns-line.is-after-cutoff').length).toBeGreaterThanOrEqual(2)
    expect(chart.querySelector('.returns-legend .is-after-cutoff')).toBeTruthy()
    const svg = within(chart).getByRole('img')
    fireEvent.focus(svg)
    fireEvent.keyDown(svg, { key: 'ArrowLeft' })
    expect(within(chart).getByText('官方 · 晚于共同截止')).toBeTruthy()
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    expect(within(chart).getAllByText('市场截止日不一').length).toBeGreaterThanOrEqual(2)
    expect(within(chart).getAllByText('晚于共同截止').length).toBeGreaterThanOrEqual(2)
  })

  it('明细停在非 30 日时首页概览单独刷新成功，不误报收益曲线失败', async () => {
    const get = mockPayloads()
    const { rerender } = render(<PortfolioReturnsChart refreshVersion={0} />)

    await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(screen.getByRole('button', { name: '收益明细' })).toBeTruthy())
    const chart = openDetails()
    await waitFor(() => expect(get.mock.calls.some(([path]) => path === '/api/portfolio/returns/bootstrap')).toBe(true))
    fireEvent.click(await within(chart).findByRole('button', { name: '7日' }))
    await waitFor(() => expect(within(chart).getByRole('button', { name: '7日' }).getAttribute('aria-pressed')).toBe('true'))
    await waitFor(() => expect(within(chart).queryByText('收益曲线更新中')).toBeNull())
    const overviewCalls = () => get.mock.calls.filter(([path]) => path === '/api/portfolio/returns?days=30&scope=all&period=days').length
    const detailCalls = () => get.mock.calls.filter(([path]) => String(path).startsWith('/api/portfolio/returns?days=7')).length
    const beforeOverview = overviewCalls()
    const beforeDetail = detailCalls()

    rerender(<PortfolioReturnsChart refreshVersion={1} />)
    await waitFor(() => expect(overviewCalls()).toBeGreaterThan(beforeOverview))
    await waitFor(() => expect(within(chart).queryByText('收益曲线更新中')).toBeNull())
    await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)) })
    expect(detailCalls()).toBe(beforeDetail)
    expect(within(chart).queryByRole('button', { name: /收益曲线更新失败，重试收益/ })).toBeNull()
    expect(within(chart).queryByText('收益曲线更新失败，可重试')).toBeNull()
  })

  it('三个市场未对齐到同一次计算时，说明不误称加载失败', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      if (scope === 'overseas') next.fingerprints.transactions = 'sha256:other-transactions'
      return next
    })
    render(<PortfolioReturnsChart refreshVersion={0} />)

    await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(screen.getByRole('button', { name: '收益明细' })).toBeTruthy())
    const chart = openDetails()
    fireEvent.click(await within(chart).findByRole('button', { name: /数据说明/ }))
    const item = await waitFor(() => {
      const found = [...chart.querySelectorAll('.returns-notes li')].find((li) => li.textContent?.includes('市场对齐暂不可用'))
      expect(found).toBeTruthy()
      return found as HTMLElement
    })
    expect(item.textContent).toContain('尚未对齐到同一次计算')
    expect(item.textContent).not.toContain('响应加载失败')
  })

  it('共同截止日只有部分披露点时官方KPI留空，不把partial冒充official', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      if (scope === 'all') next.as_of = '2026-08-27'
      if (scope === 'overseas') next.as_of = '2026-08-29'
      return next
    })
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
    await waitFor(() => expect(within(chart).getByRole('button', { name: '海外' }).getAttribute('aria-pressed')).toBe('true'))
    const officialRate = within(chart).getByText(/官方累计收益/).closest('.returns-kpi')
    const officialPnl = within(chart).getByText(/累计收益金额/).closest('.returns-kpi')
    expect(officialRate?.querySelector('strong')?.textContent).toBe('—')
    expect(officialPnl?.querySelector('strong')?.textContent).toBe('—')
    expect(officialRate?.textContent).not.toContain('+1.20%')
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    await waitFor(() => expect(within(chart).getAllByText('共同日期部分披露').length).toBeGreaterThanOrEqual(2))
    expect(within(chart).getByText(/含最新预估.*不能与本项作加减比较/)).toBeTruthy()
  })

  it('无敞口市场不参与共同截止日差异说明', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      if (scope === 'overseas') {
        next.as_of = '2026-08-30'
        next.points = next.points.map((point) => ({
          ...point,
          actual_exposure: 0,
          closing_exposure: 0,
          quality: 'no_exposure' as const,
        }))
      }
      return next
    })
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    expect(within(chart).queryByText('市场截止日不一')).toBeNull()
  })

  it('共同官方日累计字段缺失时显式留空并说明，不用其他日期冒充', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      if (scope === 'all') next.as_of = '2026-08-27'
      if (scope === 'overseas') {
        next.as_of = '2026-08-29'
        next.points[1].quality = 'official'
        next.points[1].cumulative_return = null
      }
      return next
    })
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
    await waitFor(() => expect(within(chart).getAllByText('—').length).toBeGreaterThan(0))
    fireEvent.click(within(chart).getByRole('button', { name: /数据说明/ }))
    await waitFor(() => expect(within(chart).getAllByText('共同日期收益不完整').length).toBeGreaterThanOrEqual(2))
  })

  it('明细筛选不改写首页固定的组合近30日概览，关闭后首页仍无高级控件', async () => {
    mockPayloads((scope) => {
      const next = payload(scope)
      return next
    })
    render(<PortfolioReturnsChart refreshVersion={0} />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()
    fireEvent.click(within(chart).getByRole('button', { name: '7日' }))
    fireEvent.click(within(chart).getByRole('button', { name: '海外' }))
    await waitFor(() => expect(within(chart).getByRole('button', { name: '海外' }).getAttribute('aria-pressed')).toBe('true'))
    fireEvent.click(screen.getByRole('button', { name: '关闭' }))

    expect(screen.queryByTestId('portfolio-returns-detail')).toBeNull()
    expect(overview.querySelector('.returns-overview-metric-label')?.textContent).toBe('近30日收益（官方）')
    expect(within(overview).getByText('+2.31%')).toBeTruthy()
    expect(within(overview).queryByRole('button', { name: '7日' })).toBeNull()
    expect(within(overview).queryByRole('button', { name: '海外' })).toBeNull()
  })

  it('移动端入口 DOM 顺序跟随视觉布局放在图表之后', async () => {
    stubMatchMedia(true)
    mockPayloads()
    render(<PortfolioReturnsChart />)

    const overview = await screen.findByTestId('portfolio-returns-chart')
    await waitFor(() => expect(within(overview).getByText('+2.31%')).toBeTruthy())
    const chart = openDetails()
    const plot = chart.querySelector('.returns-plot-wrap')
    const footer = chart.querySelector('.returns-footer')
    expect(chart.querySelectorAll('.returns-footer')).toHaveLength(1)
    expect(Boolean(plot && footer && (plot.compareDocumentPosition(footer) & Node.DOCUMENT_POSITION_FOLLOWING))).toBe(true)
  })
})

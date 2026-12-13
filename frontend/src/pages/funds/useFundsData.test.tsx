/** @vitest-environment jsdom */
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { DashboardPayload } from '../../api/types'
import {
  LOAD_TIMEOUT_MS,
  REFRESH_BOUNDARY_GRACE_MS, REFRESH_BOUNDARY_RECHECK_MS, REFRESH_IDLE_SEC,
  REFRESH_RETRY_SEC, REFRESH_TRADING_SEC, REFRESH_WAKE_STALE_SEC,
} from './constants'
import { useFundsData } from './useFundsData'
import { ApiError } from '../../api/client'

const { getMock } = vi.hoisted(() => ({ getMock: vi.fn() }))

vi.mock('../../api/client', () => ({
  ApiError: class ApiError extends Error {
    status: number
    retryAfterMs?: number
    constructor(status: number, message: string, retryAfterMs?: number) {
      super(message)
      this.status = status
      this.retryAfterMs = retryAfterMs
    }
  },
  api: { get: getMock },
}))

function dashboard(status: string, nextTradingTs?: number): DashboardPayload {
  return {
    valuation: {
      funds: [],
      market_times: { cn: { status, text: status }, next_trading_ts: nextTradingTs },
      cached: false,
      server_elapsed_ms: 1,
    },
    watchlist: { funds: [] },
    portfolio: {
      positions: [],
      summary: { total_market: 0, total_cost: 0, total_rate: 0 },
    },
    low_confidence_count: 0,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((done) => { resolve = done })
  return { promise, resolve }
}

describe('useFundsData 后台加载', () => {
  afterEach(() => { cleanup(); getMock.mockReset(); vi.useRealTimers() })

  it('冷启动 202 持续显示加载，2 秒自动重试并停止短轮询', async () => {
    vi.useFakeTimers()
    getMock.mockRejectedValueOnce(new ApiError(202, '后台更新中'))
      .mockResolvedValue(dashboard('已休市'))
    const { result, unmount } = renderHook(() => useFundsData())
    await act(async () => {})
    expect(result.current.loading).toBe(true)
    expect(result.current.fetching).toBe(false)
    expect(result.current.error).toBeNull()
    expect(result.current.refreshSec).toBe(2)
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(getMock).toHaveBeenCalledTimes(2)
    expect(result.current.loading).toBe(false)
    expect(result.current.refreshSec).toBe(REFRESH_IDLE_SEC)
    unmount()
    await act(async () => { await vi.advanceTimersByTimeAsync(10000) })
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('已有数据遇到 202 时保留持仓结构并明确等待重建', async () => {
    vi.useFakeTimers()
    const value = dashboard('已休市')
    value.portfolio.positions = [{
      code: '000001', name: '测试持仓', shares: '100', cost: '1', nav: '1.2',
      market_val: '120', total_cost: '100', pnl_rate: 20, est_rate: 1,
      booked_daily_pnl: 5, estimated_daily_pnl_pct: 1, official_daily_pnl_pct: 2,
      booking_preview: {
        amount: 30, nav_dates: ['2026-09-08'], date: '2026-09-09', target_nav_date: '2026-09-09',
        kind: 'official', complete: false, reason: null, policy: { status: 'identified', lag: 0, sample_count: 10 },
      },
      daily_pnl_error_pct: 3, pending_buy_amount: '88', pnl_history_shares: '99',
      holding_days: 10, is_today_real: true, pending: false, tags: null, weight_pct: 100,
    }]
    value.refresh = { state: 'refreshing', computed_at: '2026-09-09T09:00:00Z', age_ms: 10000, retry_after_ms: 2000 }
    getMock.mockResolvedValueOnce(value).mockRejectedValue(new ApiError(202, '后台更新中'))
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})
    expect(result.current.lastFetched?.toISOString()).toBe('2026-09-09T09:00:00.000Z')
    expect(result.current.valuation).not.toBeNull()
    expect(result.current.refreshSec).toBe(2)
    await act(async () => { await vi.advanceTimersByTimeAsync(1999) })
    expect(getMock).toHaveBeenCalledTimes(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(getMock).toHaveBeenCalledTimes(2)
    expect(result.current.valuation).not.toBeNull()
    expect(result.current.summary).toBeNull()
    expect(result.current.posMap['000001']).toMatchObject({
      name: '测试持仓', refresh_pending: true, shares: null, market_val: null,
      booking_preview: null, booked_daily_pnl: null, estimated_daily_pnl_pct: null, official_daily_pnl_pct: null,
      daily_pnl_error_pct: null, pending_buy_amount: null, pnl_history_shares: null,
    })
    expect(result.current.lastFetched?.toISOString()).toBe('2026-09-09T09:00:00.000Z')
    expect(result.current.refreshState).toBe('refreshing')
    expect(result.current.loading).toBe(false)
  })

  it('写后 reload 拿到 200 + funds_event：持仓与汇总直接换成写后数字，不进入 202 清空态', async () => {
    vi.useFakeTimers()
    const holding = (shares: string, marketVal: string, totalCost: string, estPnl: number) => ({
      code: '000001', name: '测试持仓', shares, cost: '1', nav: '1.2',
      market_val: marketVal, total_cost: totalCost, pnl_rate: 20, est_rate: 1,
      estimated_daily_pnl: estPnl, preview_daily_pnl: estPnl,
      holding_days: 10, is_today_real: true, pending: false, tags: null, weight_pct: 100,
    })
    const before = dashboard('已休市')
    before.refresh = { state: 'fresh', computed_at: '2026-09-09T09:00:00Z', age_ms: 0, retry_after_ms: 0, layer: 'cycle' }
    before.portfolio.positions = [holding('100', '120', '100', 1.2)]
    before.portfolio.summary = { total_market: 120, total_cost: 100, total_rate: 20, preview_daily_pnl: 1.2 }
    getMock.mockResolvedValueOnce(before)
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})
    expect(result.current.refreshLayer).toBe('cycle')

    // 买入 100 份后写路由等到资金事件发布：前端写后立即 reload 拿到的就是写后整页。
    const after = dashboard('已休市')
    after.refresh = { state: 'fresh', computed_at: '2026-09-09T09:00:03Z', age_ms: 0, retry_after_ms: 0, layer: 'funds_event' }
    after.portfolio.positions = [holding('200', '240', '220', 2.4)]
    after.portfolio.summary = { total_market: 240, total_cost: 220, total_rate: 9.09, preview_daily_pnl: 2.4 }
    getMock.mockResolvedValueOnce(after)
    await act(async () => { await result.current.reload() })

    expect(getMock).toHaveBeenCalledTimes(2)
    const pos = result.current.posMap['000001']
    expect(pos).toMatchObject({ shares: '200', market_val: '240', total_cost: '220', estimated_daily_pnl: 2.4 })
    expect(pos.refresh_pending).not.toBe(true)
    expect(result.current.summary).not.toBeNull()
    expect(result.current.summary).toMatchObject({ total_market: 240, preview_daily_pnl: 2.4 })
    expect(result.current.refreshState).toBe('fresh')
    expect(result.current.refreshLayer).toBe('funds_event')
    expect(result.current.lastFetched?.toISOString()).toBe('2026-09-09T09:00:03.000Z')
    expect(result.current.error).toBeNull()
    // 不进入 202 的 2 秒短轮询：回到盘后档，2 秒内不再追打。
    expect(result.current.refreshSec).toBe(REFRESH_IDLE_SEC)
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('发布层只记最近一次 200：202 兜底不改写，旧后端不带 layer 时为 null', async () => {
    vi.useFakeTimers()
    const first = dashboard('已休市')
    first.refresh = { state: 'fresh', computed_at: '2026-09-09T09:00:00Z', age_ms: 0, retry_after_ms: 0, layer: 'overlay' }
    getMock.mockResolvedValueOnce(first)
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})
    expect(result.current.refreshLayer).toBe('overlay')

    getMock.mockRejectedValueOnce(new ApiError(202, '后台更新中', 2000))
    await act(async () => { await result.current.reload() })
    expect(result.current.refreshState).toBe('refreshing')
    expect(result.current.refreshLayer).toBe('overlay')

    getMock.mockResolvedValueOnce(dashboard('已休市'))
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(result.current.refreshLayer).toBeNull()
  })

  it.each([undefined, NaN, Infinity])('失败响应的非法重试间隔 %s 使用 5 秒兜底，不连续打请求', async (retryAfter) => {
    vi.useFakeTimers()
    const value = dashboard('已休市')
    value.refresh = { state: 'error', computed_at: '2026-09-09T09:00:00Z', age_ms: 10000, retry_after_ms: retryAfter as number }
    getMock.mockResolvedValue(value)
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})
    expect(result.current.refreshSec).toBe(5)
    await act(async () => { await vi.advanceTimersByTimeAsync(4999) })
    expect(getMock).toHaveBeenCalledTimes(1)
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it.each([undefined, NaN, Infinity, -1000])('已有数据刷新中的非法重试间隔 %s 使用安全兜底', async (retryAfter) => {
    vi.useFakeTimers()
    const value = dashboard('已休市')
    value.refresh = { state: 'refreshing', computed_at: '2026-09-09T09:00:00Z', age_ms: 10000, retry_after_ms: retryAfter as number }
    getMock.mockResolvedValue(value)
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})
    expect(result.current.refreshSec).toBe(retryAfter === -1000 ? 2 : 5)
  })

  it('连续后台失败按 5、15、30 秒退避', async () => {
    vi.useFakeTimers()
    getMock.mockRejectedValue(new ApiError(503, '失败'))
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})
    expect(result.current.refreshSec).toBe(5)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(result.current.refreshSec).toBe(15)
    await act(async () => { await vi.advanceTimersByTimeAsync(15000) })
    expect(result.current.refreshSec).toBe(30)
  })

  it('错误退避到 30 秒后遇到资金重建 202，恢复按 2 秒回填且旧金额保持清空', async () => {
    vi.useFakeTimers()
    const initial = dashboard('已休市')
    initial.refresh = { state: 'fresh', computed_at: '2026-09-09T09:00:00Z', age_ms: 0, retry_after_ms: 0 }
    initial.portfolio.positions = [{
      code: '000001', name: '测试持仓', shares: '100', cost: '1', nav: '1.2',
      market_val: '120', total_cost: '100', pnl_rate: 20, est_rate: 1,
      holding_days: 10, is_today_real: true, pending: false, tags: null, weight_pct: 100,
    }]
    getMock.mockResolvedValueOnce(initial)
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})

    for (const expected of [5, 15, 30]) {
      getMock.mockRejectedValueOnce(new Error('网络失败'))
      await act(async () => { await result.current.reload() })
      expect(result.current.refreshSec).toBe(expected)
    }

    getMock.mockRejectedValueOnce(new ApiError(202, '后台更新中', 2000))
    await act(async () => { await result.current.reload() })
    expect(result.current.refreshSec).toBe(2)
    expect(result.current.posMap['000001']).toMatchObject({ refresh_pending: true, shares: null, market_val: null })

    getMock.mockResolvedValueOnce(dashboard('已休市'))
    await act(async () => { await vi.advanceTimersByTimeAsync(1999) })
    expect(getMock).toHaveBeenCalledTimes(5)
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(getMock).toHaveBeenCalledTimes(6)
    expect(result.current.summary).not.toBeNull()
  })

  it('202 之后网络中断退出加载态，显示错误并按失败档重试', async () => {
    vi.useFakeTimers()
    getMock.mockRejectedValueOnce(new ApiError(202, '后台更新中'))
      .mockRejectedValueOnce(new Error('网络中断')).mockResolvedValue(dashboard('已休市'))
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})
    await act(async () => { await vi.advanceTimersByTimeAsync(2000) })
    expect(result.current.error).toBe('网络中断')
    expect(result.current.loading).toBe(false)
    expect(result.current.refreshSec).toBe(5)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(result.current.error).toBeNull()
    expect(result.current.valuation).not.toBeNull()
  })

  it('冷启动失败显示错误并在 5 秒后恢复，不等待盘后 5 分钟', async () => {
    vi.useFakeTimers()
    getMock.mockRejectedValueOnce(new ApiError(503, '更新失败')).mockResolvedValue(dashboard('已休市'))
    const { result } = renderHook(() => useFundsData())
    await act(async () => {})
    expect(result.current.error).toBe('更新失败')
    expect(result.current.refreshSec).toBe(5)
    await act(async () => { await vi.advanceTimersByTimeAsync(5000) })
    expect(result.current.error).toBeNull()
    expect(result.current.loading).toBe(false)
  })
})

describe('useFundsData 自动刷新', () => {
  afterEach(() => {
    cleanup()
    getMock.mockReset()
    localStorage.clear()
  })

  it('按真实中文市场状态推导盘中 5s / 盘后 5m', async () => {
    getMock.mockResolvedValueOnce(dashboard('交易中'))
    const trading = renderHook(() => useFundsData())
    await waitFor(() => expect(trading.result.current.loading).toBe(false))
    expect(trading.result.current.refreshSec).toBe(REFRESH_TRADING_SEC)
    expect(getMock.mock.calls[0]?.[1]).toEqual(expect.objectContaining({ timeoutMs: 0 }))
    trading.unmount()

    getMock.mockResolvedValueOnce(dashboard('已休市'))
    const closed = renderHook(() => useFundsData())
    await waitFor(() => expect(closed.result.current.loading).toBe(false))
    expect(closed.result.current.refreshSec).toBe(REFRESH_IDLE_SEC)
  })

  it('失败在自动/手动重试期间保持可见,直到下一次成功才清除', async () => {
    getMock.mockRejectedValueOnce(new Error('网络错误'))
    const { result } = renderHook(() => useFundsData())
    await waitFor(() => expect(result.current.error).toBe('网络错误'))

    const retry = deferred<DashboardPayload>()
    getMock.mockReturnValueOnce(retry.promise)
    let reloadPromise!: Promise<void>
    act(() => { reloadPromise = result.current.reload() })

    await waitFor(() => expect(result.current.loading).toBe(true))
    expect(result.current.error).toBe('网络错误')

    await act(async () => {
      retry.resolve(dashboard('已休市'))
      await reloadPromise
    })
    expect(result.current.error).toBeNull()
  })

  it('首屏失败(valuation 从未拿到)走 30s 重试档,而非 300s 盘后档', async () => {
    getMock.mockRejectedValueOnce(new Error('网络错误'))
    const { result } = renderHook(() => useFundsData())
    await waitFor(() => expect(result.current.error).toBe('网络错误'))
    expect(result.current.refreshSec).toBe(REFRESH_RETRY_SEC)
  })
})

describe('useFundsData 回前台补刷(v1.8.13)', () => {
  const realNow = Date.now.bind(Date)

  afterEach(() => {
    cleanup()
    getMock.mockReset()
    vi.restoreAllMocks()
    // 还原被单测覆盖过的 document.hidden(instance 属性删掉即回落 prototype getter)
    Reflect.deleteProperty(document, 'hidden')
    localStorage.clear()
  })

  function setHidden(hidden: boolean) {
    Object.defineProperty(document, 'hidden', { value: hidden, configurable: true })
  }

  /** 把 Date.now 整体前拨 offsetMs;保持时钟继续流动,waitFor 超时机制不受影响 */
  function shiftClock(offsetMs: number) {
    vi.spyOn(Date, 'now').mockImplementation(() => realNow() + offsetMs)
  }

  function firePageShow(persisted: boolean) {
    const e = new Event('pageshow')
    Object.defineProperty(e, 'persisted', { value: persisted })
    window.dispatchEvent(e)
  }

  async function mountIdle() {
    getMock.mockResolvedValue(dashboard('已休市'))
    const rendered = renderHook(() => useFundsData())
    await waitFor(() => expect(rendered.result.current.loading).toBe(false))
    expect(getMock).toHaveBeenCalledTimes(1)
    return rendered
  }

  it('回前台且数据陈旧(>WAKE_STALE 阈值)→ 立即补刷', async () => {
    await mountIdle()
    shiftClock((REFRESH_WAKE_STALE_SEC + 1) * 1000)
    setHidden(false)
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2))
  })

  it('回前台但数据还新鲜(<阈值)→ 不打后端', async () => {
    await mountIdle()
    setHidden(false)
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    await new Promise((r) => setTimeout(r, 20))
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('仍在后台(hidden)→ visibilitychange 不触发补刷', async () => {
    await mountIdle()
    shiftClock((REFRESH_WAKE_STALE_SEC + 1) * 1000)
    setHidden(true)
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    await new Promise((r) => setTimeout(r, 20))
    expect(getMock).toHaveBeenCalledTimes(1)
  })

  it('hidden 跨过 next_trading_ts 边界后回前台 → 数据仍新鲜也强制补刷(codex P2)', async () => {
    // 合成「边界已成过去」的 payload(ts 早于 mount 30s):现实中边界总在 payload 之后,
    // 这里只为隔离 wake 闸门 —— 且超出 STALE 容忍窗,边界定时器不参战,唯一能触发
    // 第二次加载的只有 wake 的 missedBoundary 分支。
    getMock.mockResolvedValue(dashboard('已休市', Math.floor(Date.now() / 1000) - 30))
    const { result } = renderHook(() => useFundsData())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(getMock).toHaveBeenCalledTimes(1)
    setHidden(false)
    act(() => { document.dispatchEvent(new Event('visibilitychange')) })
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2))
  })

  it('bfcache 恢复:pageshow persisted 且陈旧才补刷,普通 pageshow 不触发', async () => {
    await mountIdle()
    shiftClock((REFRESH_WAKE_STALE_SEC + 1) * 1000)
    setHidden(false)
    act(() => { firePageShow(false) })
    await new Promise((r) => setTimeout(r, 20))
    expect(getMock).toHaveBeenCalledTimes(1)
    act(() => { firePageShow(true) })
    await waitFor(() => expect(getMock).toHaveBeenCalledTimes(2))
  })
})

describe('useFundsData 盘后档 next_trading_ts 对齐唤醒(v1.8.13)', () => {
  afterEach(() => {
    cleanup()
    getMock.mockReset()
    localStorage.clear()
  })

  it('idle 档到达下一交易时段边界 → grace 后一发补刷', async () => {
    // 边界 = 现在 → delay = REFRESH_BOUNDARY_GRACE_MS(2s 真实等待)
    getMock.mockResolvedValue(dashboard('已休市', Math.floor(Date.now() / 1000)))
    const { result } = renderHook(() => useFundsData())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(getMock).toHaveBeenCalledTimes(1)
    await waitFor(
      () => expect(getMock.mock.calls.length).toBeGreaterThanOrEqual(2),
      { timeout: REFRESH_BOUNDARY_GRACE_MS + 2000 },
    )
  })

  it('边界刚过 ≤STALE 容忍窗(后端 TTL 旧 payload)→ 3s 短重查', async () => {
    getMock.mockResolvedValue(dashboard('已休市', Math.floor(Date.now() / 1000) - 5))
    const { result } = renderHook(() => useFundsData())
    await waitFor(() => expect(result.current.loading).toBe(false))
    expect(getMock).toHaveBeenCalledTimes(1)
    await waitFor(
      () => expect(getMock.mock.calls.length).toBeGreaterThanOrEqual(2),
      { timeout: REFRESH_BOUNDARY_RECHECK_MS + 1500 },
    )
  })

  it('边界已过超出容忍窗(陈旧 ts)→ 不挂定时器不补刷', async () => {
    getMock.mockResolvedValue(dashboard('已休市', Math.floor(Date.now() / 1000) - 30))
    const { result } = renderHook(() => useFundsData())
    await waitFor(() => expect(result.current.loading).toBe(false))
    await new Promise((r) => setTimeout(r, 50))
    expect(getMock).toHaveBeenCalledTimes(1)
  })
})

describe('useFundsData 轮询抗卡死(v1.9.2)', () => {
  afterEach(() => {
    cleanup()
    getMock.mockReset()
    vi.useRealTimers()
    localStorage.clear()
  })

  /** signal-感知的挂死请求:永不 resolve,只有被 abort(超时 / 手动顶替)才 reject。
   *  与真实 fetch 的 AbortController 语义对齐 —— skip-tick 的恢复全靠这条终结路径。 */
  function hangingImpl() {
    return (_path: string, opts?: { signal?: AbortSignal }) =>
      new Promise((_resolve, reject) => {
        opts?.signal?.addEventListener('abort', () =>
          reject(new DOMException('The operation was aborted.', 'AbortError')))
      })
  }

  it('盘中 tick 遇 in-flight 跳过(不掐旧);超时后报「刷新超时」且轮询恢复不停摆', async () => {
    vi.useFakeTimers()
    getMock.mockResolvedValueOnce(dashboard('交易中'))
    const { result } = renderHook(() => useFundsData())
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(result.current.loading).toBe(false)
    expect(result.current.refreshSec).toBe(REFRESH_TRADING_SEC)
    expect(getMock).toHaveBeenCalledTimes(1)

    getMock.mockImplementation(hangingImpl() as never)
    // t=5s:tick 发起第 2 发(挂死,in-flight)
    await act(async () => { await vi.advanceTimersByTimeAsync(REFRESH_TRADING_SEC * 1000) })
    expect(getMock).toHaveBeenCalledTimes(2)
    // t=10/15/20s:三个 tick 全因 in-flight 跳过 —— 旧行为是每 tick 掐旧发新(会到 5 次)
    await act(async () => { await vi.advanceTimersByTimeAsync(3 * REFRESH_TRADING_SEC * 1000) })
    expect(getMock).toHaveBeenCalledTimes(2)
    expect(result.current.error).toBeNull()
    // 越过超时点(第 2 发挂满 LOAD_TIMEOUT_MS)→ 显式超时错误(不是静默吞掉);
    // finally 清 inFlightRef 后,后续 tick 恢复发起第 3 发(又挂死,其后 tick 继续跳过)
    await act(async () => { await vi.advanceTimersByTimeAsync(LOAD_TIMEOUT_MS) })
    expect(result.current.error).toMatch(/刷新超时/)
    expect(getMock).toHaveBeenCalledTimes(3)
  })

  it('边界补刷遇 in-flight 跳过,不打断在途请求', async () => {
    vi.useFakeTimers()
    // 盘后 + 边界在 5s 后 → 边界定时器 delay ≈ 5s + GRACE(2s)
    getMock.mockResolvedValueOnce(dashboard('已休市', Math.floor(Date.now() / 1000) + 5))
    const { result } = renderHook(() => useFundsData())
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(getMock).toHaveBeenCalledTimes(1)

    getMock.mockImplementation(hangingImpl() as never)
    // t=5.5s(边界定时器最早 6.0s 才会响):手动刷新发起第 2 发(挂死,in-flight)
    await act(async () => { await vi.advanceTimersByTimeAsync(5500) })
    act(() => { void result.current.reload() })
    expect(getMock).toHaveBeenCalledTimes(2)
    // 边界定时器到点 → in-flight 闸跳过(旧行为会掐掉在途请求再发一发 → 3 次)
    await act(async () => { await vi.advanceTimersByTimeAsync(REFRESH_BOUNDARY_GRACE_MS + 2500) })
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('边界因 in-flight 跳过 → 在途请求以 STALE 窗外旧 payload 返回后立即补打一发(codex P2)', async () => {
    vi.useFakeTimers()
    // 盘后,边界在 5s 后 → 边界定时器 delay ∈ [6.0s, 7.0s](5s±取整 + GRACE 2s)
    const staleTs = Math.floor(Date.now() / 1000) + 5
    getMock.mockResolvedValueOnce(dashboard('已休市', staleTs))
    const { result } = renderHook(() => useFundsData())
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(getMock).toHaveBeenCalledTimes(1)

    // t=5.5s(边界定时器还没响):手动刷新发起第 2 发,deferred 挂住 → in-flight 跨边界
    const slow = deferred<DashboardPayload>()
    getMock.mockReturnValueOnce(slow.promise)
    await act(async () => { await vi.advanceTimersByTimeAsync(5500) })
    act(() => { void result.current.reload() })
    expect(getMock).toHaveBeenCalledTimes(2)
    // 补打那发(以及之后)返回的仍是边界前旧 payload(上游 TTL 场景)
    getMock.mockResolvedValue(dashboard('已休市', staleTs))

    // t=16s:边界定时器(≤7s)已因 in-flight 跳过;边界后已 11s > STALE 容忍窗 10s
    await act(async () => { await vi.advanceTimersByTimeAsync(10500) })
    expect(getMock).toHaveBeenCalledTimes(2) // 跳过 = 没有第 3 发

    // 第 2 发此刻才带着「边界前旧 payload」返回(STALE 窗外,boundary effect 会放弃
    // 短重查)→ 修复点:finally 清 in-flight 后立即补打,不再最坏等 300s idle tick
    await act(async () => {
      slow.resolve(dashboard('已休市', staleTs))
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(getMock).toHaveBeenCalledTimes(3)

    // 补打那发同样是窗外旧 payload:欠账已清,不无限连打
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(getMock).toHaveBeenCalledTimes(3)
  })

  it('边界欠账在位时卸载:abort 收尾不再补打,无卸载后请求泄漏(codex P3)', async () => {
    vi.useFakeTimers()
    const staleTs = Math.floor(Date.now() / 1000) + 5
    getMock.mockResolvedValueOnce(dashboard('已休市', staleTs))
    const { result, unmount } = renderHook(() => useFundsData())
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(getMock).toHaveBeenCalledTimes(1)

    // t=5.5s:手动刷新发起第 2 发(signal-感知挂死)→ in-flight 跨边界
    getMock.mockImplementation(hangingImpl() as never)
    await act(async () => { await vi.advanceTimersByTimeAsync(5500) })
    act(() => { void result.current.reload() })
    expect(getMock).toHaveBeenCalledTimes(2)

    // 越过边界定时器 → 因 in-flight 跳过,欠账在位(t=16s,STALE 窗外条件也凑齐)
    await act(async () => { await vi.advanceTimersByTimeAsync(10500) })
    expect(getMock).toHaveBeenCalledTimes(2)

    // 卸载:cleanup 置卸载标记 + 清欠账,再 abort 在途请求 → 其 finally 收尾时
    // 不得再消费欠账补打(旧行为会在组件卸载后多发一笔 /api/dashboard)
    await act(async () => {
      unmount()
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(getMock).toHaveBeenCalledTimes(2)
    // 再推进时间:也没有任何延迟补打
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('手动刷新在途时卸载:load 收尾后不再 schedule,无卸载后僵尸轮询(P3 同类自审)', async () => {
    vi.useFakeTimers()
    getMock.mockResolvedValueOnce(dashboard('已休市'))
    const { result, unmount } = renderHook(() => useFundsData())
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    expect(getMock).toHaveBeenCalledTimes(1)

    // 手动刷新发起第 2 发(signal-感知挂死)后立刻卸载:abort → load 收尾 →
    // reload 续体若照旧 schedule(),会重建无 cleanup 的 interval(僵尸轮询)
    getMock.mockImplementation(hangingImpl() as never)
    act(() => { void result.current.reload() })
    expect(getMock).toHaveBeenCalledTimes(2)
    await act(async () => {
      unmount()
      await vi.advanceTimersByTimeAsync(0)
    })
    // 推进超过一个 IDLE 周期(300s):不得再有任何请求
    await act(async () => { await vi.advanceTimersByTimeAsync((REFRESH_IDLE_SEC + 10) * 1000) })
    expect(getMock).toHaveBeenCalledTimes(2)
  })

  it('手动刷新保留最高优先级:立刻顶替在途请求,被顶替一发静默不报错', async () => {
    vi.useFakeTimers()
    getMock.mockResolvedValueOnce(dashboard('交易中'))
    const { result } = renderHook(() => useFundsData())
    await act(async () => { await vi.advanceTimersByTimeAsync(0) })
    getMock.mockImplementation(hangingImpl() as never)
    // tick 发起第 2 发(挂死)
    await act(async () => { await vi.advanceTimersByTimeAsync(REFRESH_TRADING_SEC * 1000) })
    expect(getMock).toHaveBeenCalledTimes(2)
    // 手动刷新立即发第 3 发(不等、不跳过);被顶替的第 2 发是静默 AbortError,不显示错误
    await act(async () => {
      void result.current.reload()
      await vi.advanceTimersByTimeAsync(0)
    })
    expect(getMock).toHaveBeenCalledTimes(3)
    expect(result.current.error).toBeNull()
  })
})

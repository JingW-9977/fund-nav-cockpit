/** @vitest-environment jsdom */
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useFundsActions } from './useFundsActions'

const { getMock, postMock } = vi.hoisted(() => ({ getMock: vi.fn(), postMock: vi.fn() }))

vi.mock('../../api/client', () => ({
  api: { get: getMock, post: postMock },
  ApiError: class ApiError extends Error { status = 500 },
}))

describe('useFundsActions 演示建仓日期', () => {
  beforeEach(() => {
    getMock.mockReset()
    postMock.mockReset()
    postMock.mockResolvedValue({})
    getMock.mockImplementation((path: string) => path.startsWith('/api/fund-search')
      ? Promise.resolve({ results: [{ code: '000001', name: '示例基金' }] })
      : Promise.resolve({ funds: [] }))
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('按北京时间回拨 120 天，不受浏览器本地日期影响', async () => {
    // UTC 2025-12-31 仍是 12 月 31 日，北京时间已是 2026-01-01；正确结果是 2025-09-03。
    vi.spyOn(Date, 'now').mockReturnValue(Date.UTC(2025, 11, 31, 16, 30))
    const reload = vi.fn().mockResolvedValue(undefined)
    const onToast = vi.fn()
    const { result } = renderHook(() => useFundsActions({
      sorted: [],
      reload,
      onToast,
      confirm: vi.fn().mockResolvedValue(false),
      prompt: vi.fn().mockResolvedValue(null),
    }))

    await act(async () => { await result.current.loadDemo() })

    expect(postMock).toHaveBeenCalledWith('/api/funds', expect.objectContaining({ created: '2025-09-03' }))
    expect(onToast).toHaveBeenCalledWith('⚠ 已添加 1 只演示基金，0 只模拟买入成功，1 只未确认建仓')
    expect(reload).toHaveBeenCalledTimes(1)
  })
})

describe('useFundsActions 拖拽排序', () => {
  const rows = ['A', 'B', 'C'].map((code) => ({ code, name: code })) as never[]

  beforeEach(() => {
    postMock.mockReset()
  })

  afterEach(() => cleanup())

  function setup() {
    const reload = vi.fn().mockResolvedValue(undefined)
    const onToast = vi.fn()
    const onReorder = vi.fn()
    const { result } = renderHook(() => useFundsActions({
      sorted: rows, reload, onToast, onReorder,
      confirm: vi.fn().mockResolvedValue(false),
      prompt: vi.fn().mockResolvedValue(null),
    }))
    return { result, reload, onToast, onReorder }
  }

  it('先按新顺序展示再提交;保存成功后刷新数据', async () => {
    postMock.mockResolvedValue({})
    const { result, reload, onReorder } = setup()
    await act(async () => { result.current.reorderTo('A', 'C'); await Promise.resolve() })
    expect(onReorder).toHaveBeenCalledWith(['B', 'C', 'A'])
    expect(postMock).toHaveBeenCalledWith('/api/funds/reorder', { codes: ['B', 'C', 'A'] })
    expect(reload).toHaveBeenCalledTimes(1)
    expect(onReorder).toHaveBeenCalledTimes(1)
  })

  it('保存失败撤销展示顺序并提示', async () => {
    postMock.mockRejectedValue(new Error('reorder failed'))
    const { result, reload, onToast, onReorder } = setup()
    await act(async () => { result.current.reorderTo('A', 'C'); await Promise.resolve(); await Promise.resolve() })
    expect(onReorder.mock.calls).toEqual([[['B', 'C', 'A']], [null]])
    expect(onToast).toHaveBeenCalledWith('排序保存失败,刷新后会回到原顺序')
    expect(reload).not.toHaveBeenCalled()
  })
})

describe('v1.15.3 删除确认写明在途', () => {
  afterEach(() => cleanup())

  it('行内删除:有在途时确认框带上笔数与金额;没有在途时文案不变', async () => {
    const confirm = vi.fn().mockResolvedValue(false)
    const { result } = renderHook(() => useFundsActions({
      sorted: [], reload: vi.fn().mockResolvedValue(undefined), onToast: vi.fn(), confirm,
      prompt: vi.fn().mockResolvedValue(null),
      pendingInfoOf: (code) => (code === 'A' ? { buyCount: 2, buyAmount: 600, sellCount: 0, failedCount: 1 } : null),
    }))
    await act(async () => { await result.current.rowDelete('A', '甲') })
    expect(confirm.mock.calls[0][0].msg).toContain('在途申购 2 笔(约 600.00 元)、结算失败待处理 1 笔')
    await act(async () => { await result.current.rowDelete('B', '乙') })
    expect(confirm.mock.calls[1][0].msg).toBe('确认删除「乙」?该基金及持仓 / 流水将从关注列表移除,不可撤销。')
  })
})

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

describe('批量操作按当前筛选全集确认', () => {
  afterEach(cleanup)
  const rows = Array.from({ length: 25 }, (_, i) => ({ code: String(990001 + i), name: '样例' + i })) as Parameters<typeof useFundsActions>[0]['sorted']

  it.each(['bulkDelete', 'bulkMove'] as const)('%s 在确认期间过滤掉目标后不提交，恢复列表也不恢复旧选中', async method => {
    postMock.mockReset()
    let finish!: () => void
    const wait = new Promise<void>(resolve => { finish = resolve })
    const confirm = vi.fn(async () => { await wait; return true })
    const prompt = vi.fn(async () => { await wait; return '样例组' })
    const onToast = vi.fn()
    const { result, rerender } = renderHook(({ sorted }) => useFundsActions({
      sorted, confirm, prompt, reload: vi.fn(), onToast, fundsRevision: 'v1',
    }), { initialProps: { sorted: rows } })
    act(() => result.current.toggleSelAll())
    expect(result.current.selCodes.size).toBe(25)
    let done!: Promise<void>
    act(() => { done = result.current[method]() })
    expect(method === 'bulkDelete' ? confirm : prompt).toHaveBeenCalledWith(
      expect.objectContaining({ msg: expect.stringContaining('样例24（990025）') }))
    rerender({ sorted: rows.slice(1) })
    rerender({ sorted: rows })
    await act(async () => { finish(); await done })
    expect(postMock).not.toHaveBeenCalled()
    expect(onToast).toHaveBeenCalledWith(expect.stringContaining('990001'))
    expect(result.current.selCodes.size).toBe(24)
    expect(result.current.selCodes.has('990001')).toBe(false)
  })

  it.each(['bulkDelete', 'bulkMove'] as const)('%s 刷新期间不提交，保留仍可见的选中项', async method => {
    postMock.mockReset()
    const confirm = vi.fn(async () => true)
    const prompt = vi.fn(async () => '分组')
    const { result, rerender } = renderHook(batchUpdating => useFundsActions({
      sorted: rows, confirm, prompt, reload: vi.fn(), onToast: vi.fn(), fundsRevision: 'r1', batchUpdating,
    }), { initialProps: true })
    act(() => result.current.toggleSel('990001'))
    await act(async () => { await result.current[method]() })
    expect(confirm).not.toHaveBeenCalled()
    expect(prompt).not.toHaveBeenCalled()
    rerender(false)
    const pending = result.current[method]()
    rerender(true)
    await act(async () => { await pending })
    expect(postMock).not.toHaveBeenCalled()
    expect(result.current.selCodes.has('990001')).toBe(true)
  })

  function setupRefresh(fetching: boolean) {
    const onToast = vi.fn()
    const confirm = vi.fn(async () => true)
    const prompt = vi.fn(async () => '样例组')
    postMock.mockReset().mockResolvedValue({ failed_count: 0, succeeded_count: 1 })
    const hook = renderHook((state: { fetching: boolean; fundsRevision?: string; batchUpdating?: boolean; refreshFailed?: boolean }) =>
      useFundsActions({ sorted: rows, confirm, prompt, reload: vi.fn(), onToast, fundsRevision: 'r1', ...state }),
    { initialProps: { fetching } })
    act(() => hook.result.current.toggleSel('990001'))
    return { ...hook, confirm, prompt, onToast }
  }

  it.each(['bulkDelete', 'bulkMove'] as const)('%s 碰上普通轮询时等待，重复点击也只确认并提交一次', async method => {
    const { result, rerender, confirm, prompt } = setupRefresh(true)
    const ask = method === 'bulkDelete' ? confirm : prompt
    let done!: Promise<void>
    act(() => { done = result.current[method](); void result.current[method]() })
    expect(result.current.batchWaiting).toBe(true)
    expect(ask).not.toHaveBeenCalled()
    expect(postMock).not.toHaveBeenCalled()
    rerender({ fetching: false })
    await act(async () => { await done })
    expect(ask).toHaveBeenCalledTimes(1)
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(postMock).toHaveBeenCalledWith(method === 'bulkDelete' ? '/api/funds/batch-delete' : '/api/funds/batch-update',
      { codes: ['990001'], expected_revision: 'r1', ...(method === 'bulkMove' ? { group: '样例组' } : {}) })
    expect(result.current.batchWaiting).toBe(false)
  })

  it.each(['bulkDelete', 'bulkMove'] as const)('%s 确认后撞上轮询，只复核一次，不要求重新确认', async method => {
    const { result, rerender, confirm, prompt } = setupRefresh(false)
    const done = result.current[method]()
    rerender({ fetching: true })
    await act(async () => {})
    expect(result.current.batchWaiting).toBe(true)
    expect(postMock).not.toHaveBeenCalled()
    rerender({ fetching: false })
    await act(async () => { await done })
    expect(method === 'bulkDelete' ? confirm : prompt).toHaveBeenCalledTimes(1)
    expect(postMock).toHaveBeenCalledTimes(1)
  })

  it.each([
    { fundsRevision: 'r2' }, { refreshFailed: true }, { batchUpdating: true },
  ])('确认后刷新结果不可沿用时不发请求，后续刷新也不补发 %o', async state => {
    const { result, rerender, onToast } = setupRefresh(false)
    const done = result.current.bulkDelete()
    rerender({ fetching: true })
    await act(async () => {})
    rerender({ fetching: false, ...state })
    await act(async () => { await done })
    rerender({ fetching: false })
    expect(postMock).not.toHaveBeenCalled()
    expect(onToast).toHaveBeenCalledTimes(1)
    expect(result.current.batchWaiting).toBe(false)
    expect(result.current.selCodes.has('990001')).toBe(true)
  })

  it('等待期间取消勾选再选回，旧确认不会恢复', async () => {
    const { result, rerender, confirm } = setupRefresh(true)
    let done!: Promise<void>
    act(() => { done = result.current.bulkDelete() })
    act(() => result.current.clearSel())
    act(() => result.current.toggleSel('990001'))
    rerender({ fetching: false })
    await act(async () => { await done })
    expect(confirm).not.toHaveBeenCalled()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('离开页面即放弃已经确认但还在等待的操作', async () => {
    const { result, rerender, unmount } = setupRefresh(false)
    const done = result.current.bulkDelete()
    rerender({ fetching: true })
    await act(async () => {})
    expect(result.current.batchWaiting).toBe(true)
    unmount()
    await done
    expect(postMock).not.toHaveBeenCalled()
  })

  it('行内删除的确认框不会被等待中的批量操作替换', async () => {
    const { result, rerender, prompt, confirm } = setupRefresh(true)
    confirm.mockResolvedValueOnce(false)
    let done!: Promise<void>
    act(() => { done = result.current.bulkMove() })
    await act(async () => { await result.current.rowDelete('990002', '样例1') })
    rerender({ fetching: false })
    await done
    expect(confirm).toHaveBeenCalledTimes(1)
    expect(prompt).not.toHaveBeenCalled()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('无法读取记录版本时不弹出危险操作也不提交', async () => {
    postMock.mockReset()
    const confirm = vi.fn()
    const { result } = renderHook(() => useFundsActions({
      sorted: rows, fundsRevision: null, reload: vi.fn(), onToast: vi.fn(), confirm, prompt: vi.fn(),
    }))
    act(() => result.current.toggleSelAll())
    await act(async () => { await result.current.bulkDelete() })
    expect(confirm).not.toHaveBeenCalled()
    expect(postMock).not.toHaveBeenCalled()
  })

  it('同一只基金的记录已更新也要重审，重新确认后携带最新版本', async () => {
    postMock.mockReset().mockResolvedValue({ failed_count: 0, succeeded_count: 1 })
    const { result, rerender } = renderHook(fundsRevision => useFundsActions({
      sorted: rows, confirm: async () => true, prompt: vi.fn(), reload: vi.fn(), onToast: vi.fn(), fundsRevision,
    }), { initialProps: 'v1' })
    act(() => result.current.toggleSel('990001'))
    const done = result.current.bulkDelete()
    rerender('v2')
    await act(async () => { await done })
    expect(postMock).not.toHaveBeenCalled()
    await act(async () => { await result.current.bulkDelete() })
    expect(postMock).toHaveBeenCalledWith('/api/funds/batch-delete', { codes: ['990001'], expected_revision: 'v2' })
  })
})

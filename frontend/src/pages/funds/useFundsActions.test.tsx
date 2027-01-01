/** @vitest-environment jsdom */
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../../api/client'
import { DELETE_UNKNOWN, DELETE_UNVERIFIED, deleteKeptText } from '../../components/deleteCheck'
import { useFundsActions } from './useFundsActions'

const { getMock, postMock, delMock } = vi.hoisted(() => ({ getMock: vi.fn(), postMock: vi.fn(), delMock: vi.fn() }))

vi.mock('../../api/client', () => ({
  api: { get: getMock, post: postMock, del: delMock },
  ApiError: class ApiError extends Error {
    status: number
    constructor(status = 500, message = '') { super(message); this.status = status }
  },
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

  it('净值日期落后时只添加演示基金，不拿参考价模拟买入', async () => {
    getMock.mockImplementation((path: string) => path.startsWith('/api/fund-search')
      ? Promise.resolve({ results: [{ code: '990812', name: '示例基金' }] })
      : Promise.resolve({ funds: [{
          code: '990812', actual: { date: '2026-08-03', nav: 2 }, nav_lag_ledger_date: '2026-08-05',
        }] }))
    const { result } = renderHook(() => useFundsActions({
      sorted: [], reload: vi.fn().mockResolvedValue(undefined), onToast: vi.fn(),
      confirm: vi.fn().mockResolvedValue(false), prompt: vi.fn().mockResolvedValue(null),
    }))
    await act(async () => { await result.current.loadDemo() })
    expect(postMock).toHaveBeenCalledWith('/api/funds', expect.objectContaining({ code: '990812' }))
    expect(postMock).toHaveBeenCalledTimes(1)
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
    postMock.mockReset().mockResolvedValue({
      ok: true, total: 1, succeeded: ['990001'], failed: [], succeeded_count: 1, failed_count: 0, message: '',
    })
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
    postMock.mockReset().mockResolvedValue({
      ok: true, total: 1, succeeded: ['990001'], failed: [], succeeded_count: 1, failed_count: 0, message: '',
    })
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

describe('删除结果分成功、拒绝与未知', () => {
  const rows = ['990001', '990002', '990003'].map((code) => ({ code, name: '样例' + code.slice(-1) })) as never[]
  const listOf = (...codes: string[]) => ({ funds: codes.map((code) => ({ code })) })

  beforeEach(() => { getMock.mockReset(); postMock.mockReset(); delMock.mockReset() })
  afterEach(cleanup)

  function setup(reload = vi.fn().mockResolvedValue(undefined), group: string | null = null, sorted = rows) {
    const onToast = vi.fn()
    const onRemoved = vi.fn()
    const { result } = renderHook(() => useFundsActions({
      sorted, reload, onToast, onRemoved, fundsRevision: 'r1',
      confirm: vi.fn().mockResolvedValue(true), prompt: vi.fn().mockResolvedValue(group),
    }))
    const toasts = () => onToast.mock.calls.map(([text]) => text as string)
    return { result, reload, toasts, onRemoved }
  }
  const remove = async (hook: ReturnType<typeof setup>) => {
    await act(async () => { await hook.result.current.rowDelete('990001', '样例1') })
  }

  // 超时、网关错误、断网、回应读不出:都可能已经删掉。
  it.each([
    ['超时', new ApiError(408, '请求超时')], ['服务端异常', new ApiError(502, '')],
    ['断网', new TypeError('Failed to fetch')], ['回应读不出', new SyntaxError('bad json')],
  ])('%s：核对列表后按实际结果提示，不重发删除请求', async (_label, error) => {
    for (const [body, last, removed] of [
      [listOf('990002'), '✓ 已删除「样例1」', [['990001']]],
      [listOf('990001', '990002'), deleteKeptText('样例1'), []],
    ] as const) {
      delMock.mockReset().mockRejectedValue(error)
      getMock.mockReset().mockResolvedValue(body)
      const hook = setup()
      await remove(hook)
      expect(hook.toasts()).toEqual([DELETE_UNKNOWN, last])
      expect(hook.toasts().join()).not.toContain('删除失败')
      expect(hook.onRemoved.mock.calls.map(([codes]) => codes)).toEqual(removed)
      expect(hook.reload).toHaveBeenCalledTimes(1)
      expect(delMock).toHaveBeenCalledTimes(1)
      expect(getMock.mock.calls).toEqual([['/api/funds']])
      cleanup()
    }
  })

  it('列表也取不到，或列表为空而单只查询不是「查无此基金」时，结果仍算未知', async () => {
    delMock.mockRejectedValue(new ApiError(408, ''))
    getMock.mockRejectedValue(new ApiError(503, ''))
    let hook = setup()
    await remove(hook)
    expect(hook.toasts()).toEqual([DELETE_UNKNOWN, DELETE_UNVERIFIED])
    expect(hook.onRemoved).not.toHaveBeenCalled()
    cleanup()
    // 持仓文件损坏时列表是空的，单只查询回 409。
    getMock.mockReset().mockResolvedValueOnce(listOf()).mockRejectedValueOnce(new ApiError(409, '持仓表处于损坏态'))
    hook = setup()
    await remove(hook)
    expect(hook.toasts().at(-1)).toBe(DELETE_UNVERIFIED)
    cleanup()
    // 删的是最后一只:空列表 + 404 = 确实删掉了。
    getMock.mockReset().mockResolvedValueOnce(listOf()).mockRejectedValueOnce(new ApiError(404, '未找到基金'))
    hook = setup()
    await remove(hook)
    expect(hook.toasts().at(-1)).toBe('✓ 已删除「样例1」')
  })

  it('明确拒绝照实说明原因，不去核对；查无此基金按已不在列表处理', async () => {
    delMock.mockRejectedValue(new ApiError(409, '持仓表处于损坏态'))
    let hook = setup()
    await remove(hook)
    expect(hook.toasts()).toEqual(['删除失败：持仓表处于损坏态'])
    expect(getMock).not.toHaveBeenCalled()
    expect(hook.onRemoved).not.toHaveBeenCalled()
    cleanup()
    delMock.mockReset().mockRejectedValue(new ApiError(404, '未找到基金 990001'))
    hook = setup()
    await remove(hook)
    expect(hook.toasts()).toEqual(['「样例1」已不在基金列表中'])
    expect(hook.onRemoved).toHaveBeenCalledWith(['990001'])
    cleanup()
    delMock.mockReset().mockRejectedValue(new ApiError(401, '未登录'))
    hook = setup()
    await remove(hook)
    expect(hook.toasts()).toEqual([])
  })

  it('删除成功后刷新失败，仍报告已删除', async () => {
    delMock.mockResolvedValue({ ok: true })
    const hook = setup(vi.fn().mockRejectedValue(new Error('reload failed')))
    await act(async () => { await hook.result.current.rowDelete('990001', '样例1').catch(() => {}) })
    expect(hook.toasts()).toEqual(['✓ 已删除「样例1」'])
  })

  const bulk = async (hook: ReturnType<typeof setup>) => {
    act(() => hook.result.current.toggleSelAll())
    await act(async () => { await hook.result.current.bulkDelete().catch(() => {}) })
  }

  it('批量删除结果未知：逐只核对，仍在的保留选中，不重发请求', async () => {
    postMock.mockRejectedValue(new ApiError(504, ''))
    getMock.mockResolvedValue(listOf('990002'))
    const hook = setup()
    await bulk(hook)
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(hook.onRemoved).toHaveBeenCalledWith(['990001', '990003'])
    expect([...hook.result.current.selCodes]).toEqual(['990002'])
    expect(hook.toasts()).toEqual([DELETE_UNKNOWN, '⚠ 已核对：删除 2 只，仍在列表 1 只，仍在的已保留选中，请稍后刷新再看'])
    cleanup()
    getMock.mockReset().mockRejectedValue(new TypeError('Failed to fetch'))
    const unknown = setup()
    await bulk(unknown)
    expect(unknown.toasts()).toEqual([DELETE_UNKNOWN, DELETE_UNVERIFIED])
    expect(unknown.result.current.selCodes.size).toBe(3)
  })

  it('整页刷新一直没返回时，核对出的结论已经给出', async () => {
    const never = () => new Promise<undefined>(() => {})
    delMock.mockRejectedValue(new ApiError(408, ''))
    postMock.mockRejectedValue(new ApiError(504, ''))
    getMock.mockResolvedValue(listOf('990002'))
    const single = setup(vi.fn(never))
    await act(async () => { void single.result.current.rowDelete('990001', '样例1'); await new Promise((r) => setTimeout(r, 0)) })
    expect(single.toasts()).toEqual([DELETE_UNKNOWN, '✓ 已删除「样例1」'])
    cleanup()
    const many = setup(vi.fn(never))
    act(() => many.result.current.toggleSelAll())
    await act(async () => { void many.result.current.bulkDelete(); await new Promise((r) => setTimeout(r, 0)) })
    expect(many.toasts()).toEqual([DELETE_UNKNOWN, '⚠ 已核对：删除 2 只，仍在列表 1 只，仍在的已保留选中，请稍后刷新再看'])
  })

  it('批量部分成功保留逐项结果；刷新失败也不改口', async () => {
    postMock.mockResolvedValue({
      ok: false, succeeded: ['990001'], failed: [{ code: '990002', error: 'x' }, { code: '990003', error: 'y' }],
      total: 3, succeeded_count: 1, failed_count: 2, message: '',
    })
    const hook = setup(vi.fn().mockRejectedValue(new Error('reload failed')))
    await bulk(hook)
    expect(hook.onRemoved).toHaveBeenCalledWith(['990001'])
    expect([...hook.result.current.selCodes]).toEqual(['990002', '990003'])
    expect(hook.toasts()).toEqual(['⚠ 成功 1 只,失败 2 只 — 失败项已保留选中'])
  })

  // 回应 200 却认不出逐项结果:空对象、漏报、多报、重复、数量对不上、结构不对、总数或总体结果自相矛盾。
  // 默认按服务端约定给出 total 与 ok，要造矛盾时用 over 覆盖。
  const report = (succeeded: unknown, failed: unknown, sc: unknown, fc: unknown, over: object = {}) =>
    ({ ok: fc === 0, succeeded, failed, total: 3, succeeded_count: sc, failed_count: fc, message: '', ...over })
  const all = ['990001', '990002', '990003']
  it.each([
    ['空对象', {}], ['空回应', undefined], ['文本', 'ok'],
    ['漏报一只', report(['990001', '990002'], [], 2, 0)],
    ['混入别的代码', report(['990001', '990002', '990009'], [], 3, 0)],
    ['多报一只', report(['990001', '990002', '990003', '990009'], [], 4, 0)],
    ['重复', report(['990001', '990001', '990002'], [], 3, 0)],
    ['同一只既成功又失败', report(['990001', '990002'], [{ code: '990002' }], 2, 1)],
    ['数量对不上', report(['990001', '990002', '990003'], [], 2, 0)],
    ['缺数量', report(['990001', '990002', '990003'], [], undefined, undefined)],
    ['失败项没有代码', report(['990001', '990002'], [{}], 2, 1)],
    ['失败项不是列表', report(['990001', '990002', '990003'], null, 3, 0)],
    ['总数多一只', report(all, [], 3, 0, { total: 4 })], ['总数少一只', report(all, [], 3, 0, { total: 2 })],
    ['总数是文字', report(all, [], 3, 0, { total: '3' })], ['缺总数', report(all, [], 3, 0, { total: undefined })],
    ['逐项全成功、总体却说没成功', report(all, [], 3, 0, { ok: false })], ['缺总体结果', report(all, [], 3, 0, { ok: undefined })],
    ['总数与总体结果都对不上', report(all, [], 3, 0, { ok: false, total: 4 })],
    ['逐项有失败、总体却说成功', report(['990001', '990003'], [{ code: '990002', error: 'x' }], 2, 1, { ok: true })],
  ])('批量删除回应 200 但%s：按结果未知核对，不按回应隐藏', async (_label, body) => {
    postMock.mockResolvedValue(body)
    getMock.mockResolvedValue(listOf('990002'))
    const hook = setup()
    await bulk(hook)
    expect(postMock).toHaveBeenCalledTimes(1)
    expect(hook.onRemoved.mock.calls).toEqual([[['990001', '990003']]])       // 只认核对到的
    expect([...hook.result.current.selCodes]).toEqual(['990002'])
    expect(hook.toasts()).toEqual([DELETE_UNKNOWN, '⚠ 已核对：删除 2 只，仍在列表 1 只，仍在的已保留选中，请稍后刷新再看'])
    cleanup()
    getMock.mockReset().mockResolvedValue({})
    const unknown = setup()
    await bulk(unknown)
    expect(unknown.onRemoved).not.toHaveBeenCalled()
    expect(unknown.result.current.selCodes.size).toBe(3)
    expect(unknown.toasts()).toEqual([DELETE_UNKNOWN, DELETE_UNVERIFIED])
  })

  it.each([
    ['一行没有代码', [{}]], ['代码为空', [{ code: '' }]], ['代码是数字', [{ code: 990002 }]],
    ['空行', [null]], ['代码不是六位数字', [{ code: '99000' }]], ['只有一行坏', [{ code: '990002' }, { name: '样例' }]],
  ])('核对列表%s：说不清删没删，不隐藏、不报成功', async (_label, funds) => {
    delMock.mockRejectedValue(new ApiError(408, ''))
    getMock.mockResolvedValue({ funds })
    const hook = setup()
    await remove(hook)
    expect(hook.toasts()).toEqual([DELETE_UNKNOWN, DELETE_UNVERIFIED])
    expect(hook.onRemoved).not.toHaveBeenCalled()
    expect(delMock).toHaveBeenCalledTimes(1)
    cleanup()
    postMock.mockRejectedValue(new ApiError(504, ''))
    const many = setup()
    await bulk(many)
    expect(many.onRemoved).not.toHaveBeenCalled()
    expect(many.result.current.selCodes.size).toBe(3)
    expect(many.toasts()).toEqual([DELETE_UNKNOWN, DELETE_UNVERIFIED])
  })

  it('单只删除回应 200 但没写明已删除：同样先核对', async () => {
    for (const body of [{}, undefined, { ok: false }, 'ok']) {
      delMock.mockReset().mockResolvedValue(body)
      getMock.mockReset().mockResolvedValue(listOf('990001'))
      const hook = setup()
      await remove(hook)
      expect(hook.toasts()).toEqual([DELETE_UNKNOWN, deleteKeptText('样例1')])
      expect(hook.onRemoved).not.toHaveBeenCalled()
      cleanup()
    }
  })

  it.each([
    ['回应是空对象', () => postMock.mockResolvedValue({})],
    ['总数对不上', () => postMock.mockResolvedValue(report(all, [], 3, 0, { total: 4 }))],
    ['总体结果自相矛盾', () => postMock.mockResolvedValue(report(all, [], 3, 0, { ok: false }))], ['超时', () => postMock.mockRejectedValue(new ApiError(408, ''))],
    ['网关错误', () => postMock.mockRejectedValue(new ApiError(502, ''))], ['断网', () => postMock.mockRejectedValue(new TypeError('Failed to fetch'))],
  ])('批量移动%s：可能已经移动，不断言失败，保留选中并刷新', async (_label, answer) => {
    answer()
    const hook = setup(undefined, '样例组')
    act(() => hook.result.current.toggleSelAll())
    await act(async () => { await hook.result.current.bulkMove() })
    expect(hook.toasts()).toEqual(['移动结果无法确认，请核对分组后再操作'])
    expect(hook.result.current.selCodes.size).toBe(3)
    expect(hook.reload).toHaveBeenCalledTimes(1)
    expect(postMock).toHaveBeenCalledTimes(1)
  })

  it('批量移动成功后刷新失败，仍报告已移动；明确拒绝照旧报失败', async () => {
    postMock.mockResolvedValue(report(['990001', '990002', '990003'], [], 3, 0))
    const moved = setup(vi.fn().mockRejectedValue(new Error('reload failed')), '样例组')
    act(() => moved.result.current.toggleSelAll())
    await act(async () => { await moved.result.current.bulkMove().catch(() => {}) })
    expect(moved.toasts()).toEqual(['✓ 已移动到「样例组」(3 只)'])
    cleanup()
    postMock.mockReset().mockRejectedValue(new ApiError(400, '分组名不合法'))
    const refused = setup(undefined, '样例组')
    act(() => refused.result.current.toggleSelAll())
    await act(async () => { await refused.result.current.bulkMove() })
    expect(refused.toasts()).toEqual(['批量移动失败'])
  })

  // 手工编辑或恢复的持仓文件里，代码可能带首尾空格:服务端当合法行，按去掉空格后的代码处理与回报。
  it('代码带首尾空格：核对与逐项对账都按去空格后比较，隐藏与选中仍用页面原值', async () => {
    const spaced = [{ code: ' 990001 ', name: '样例1' }, { code: '990002', name: '样例2' }] as never[]
    delMock.mockRejectedValue(new ApiError(408, ''))
    getMock.mockResolvedValue(listOf(' 990001 ', '990002'))
    const kept = setup(undefined, null, spaced)
    await act(async () => { await kept.result.current.rowDelete(' 990001 ', '样例1') })
    expect(kept.toasts()).toEqual([DELETE_UNKNOWN, deleteKeptText('样例1')])
    expect(kept.onRemoved).not.toHaveBeenCalled()
    cleanup()
    postMock.mockRejectedValueOnce(new ApiError(504, ''))
    const many = setup(undefined, '样例组', spaced)
    await bulk(many)
    expect(many.onRemoved).toHaveBeenCalledWith([])
    expect([...many.result.current.selCodes]).toEqual([' 990001 ', '990002'])
    postMock.mockResolvedValue(report(['990001'], [{ code: '990002', error: 'x' }], 1, 1, { total: 2 }))
    await act(async () => { await many.result.current.bulkMove() })
    expect(many.toasts().at(-1)).toBe('⚠ 成功 1 只,失败 1 只 — 失败项已保留选中')
    expect([...many.result.current.selCodes]).toEqual(['990002'])
    postMock.mockResolvedValue(report(['990001', '990002'], [], 2, 0, { total: 2 }))
    act(() => many.result.current.toggleSelAll())
    await act(async () => { await many.result.current.bulkDelete() })
    expect(many.onRemoved).toHaveBeenLastCalledWith([' 990001 ', '990002'])
    expect(many.toasts().at(-1)).toBe('✓ 已删除 2 只基金')
  })

  it('版本冲突仍按原保护处理，不当作结果未知', async () => {
    postMock.mockRejectedValue(new ApiError(409, '基金记录已变化'))
    const hook = setup()
    await bulk(hook)
    expect(getMock).not.toHaveBeenCalled()
    expect(hook.toasts()).toEqual(['基金记录已变化，本次未执行，请刷新后重新选择'])
    expect(hook.result.current.selCodes.size).toBe(0)
  })
})

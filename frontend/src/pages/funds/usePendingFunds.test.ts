/** @vitest-environment jsdom */
import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Position, ValuationPayload } from '../../api/types'
import type { WatchMeta } from './types'
import { PENDING_TTL_MS, orderRows, pendingRowsFor, usePendingFunds, type PendingAdd } from './usePendingFunds'
import type { FundsRow } from './types'

const at = 0
const rev = null
const added: PendingAdd[] = [
  { code: '000001', name: '华夏成长', kind: 'watch', group: '', at, rev },
  { code: '000002', name: '招商白酒', kind: 'hold', group: '', at, rev },
  { code: '000003', name: '长期组基金', kind: 'watch', group: '长期', at, rev },
]
const none = new Set<string>()

describe('pendingRowsFor 占位行归属', () => {
  it('持仓页只放加持仓的,自选页只放加自选的', () => {
    expect(pendingRowsFor(added, 'holding', '', none).map((r) => r.code)).toEqual(['000002'])
    expect(pendingRowsFor(added, 'watch', '', none).map((r) => r.code)).toEqual(['000001', '000003'])
  })

  it('自定义分组页按加入时的分组;市场页与汇总页不放', () => {
    expect(pendingRowsFor(added, '长期', '', none).map((r) => r.code)).toEqual(['000003'])
    expect(pendingRowsFor(added, 'mkt:A股', '', none)).toEqual([])
    expect(pendingRowsFor(added, 'summary', '', none)).toEqual([])
  })

  it('跟随列表搜索词;已出现在列表的不重复', () => {
    expect(pendingRowsFor(added, 'watch', '华夏', none).map((r) => r.code)).toEqual(['000001'])
    expect(pendingRowsFor(added, 'watch', '', new Set(['000001'])).map((r) => r.code)).toEqual(['000003'])
  })

  it('占位行只带名称与代码,标明加入方式,无任何估值 / 持仓数', () => {
    const [row] = pendingRowsFor(added, 'holding', '', none)
    expect(row).toMatchObject({ code: '000002', name: '招商白酒', pending_add: 'hold', est_rate: null, market_val: null, today_amt: null })
  })
})

describe('orderRows 默认排序展示顺序', () => {
  const rows = ['A', 'B', 'C', 'D'].map((code) => ({ code }) as FundsRow)
  const codes = (list: FundsRow[]) => list.map((r) => r.code)
  it('新加入的按 recent 顺序(最近的在前)提到最前,其余保持原顺序', () => {
    expect(codes(orderRows(rows, ['D', 'B'], null))).toEqual(['D', 'B', 'A', 'C'])
  })
  it('刚提交的拖拽顺序优先;未列出的保持原相对顺序接后', () => {
    expect(codes(orderRows(rows, [], ['C', 'A']))).toEqual(['C', 'A', 'B', 'D'])
    expect(codes(orderRows(rows, ['D'], ['C', 'A', 'B', 'D']))).toEqual(['D', 'C', 'A', 'B'])
  })
  it('都为空或不在当前列表时原样返回', () => {
    expect(orderRows(rows, [], null)).toBe(rows)
    expect(orderRows(rows, ['X'], ['Y'])).toBe(rows)
  })
})

interface Data {
  valuation: ValuationPayload | null
  watchMeta: Record<string, WatchMeta>
  posMap: Record<string, Position>
  fundsRevision: string | null
}
const meta = (name: string): WatchMeta => ({ name, has_position: false, desc: '', tags: [], group: '', dca: null })

describe('usePendingFunds 乐观状态', () => {
  afterEach(() => { vi.useRealTimers() })

  it('页面数据带上新基金后撤掉占位;删除的基金在页面数据去掉后撤掉隐藏', () => {
    const initial: Data = { valuation: null, watchMeta: { '000009': meta('旧基金') }, posMap: {}, fundsRevision: 'r0' }
    const { result, rerender } = renderHook((data: Data) => usePendingFunds(data), { initialProps: initial })

    act(() => {
      result.current.markAdded({ code: '000001', name: '华夏成长', kind: 'watch', group: '' })
      result.current.markRemoved(['000009'])
    })
    expect(result.current.pendingCodes.has('000001')).toBe(true)
    expect(result.current.kindOf.get('000001')).toBe('watch')
    expect(result.current.removedCodes.has('000009')).toBe(true)

    // 后台重建期间返回的仍是旧页面数据:状态保持
    rerender({ ...initial, watchMeta: { ...initial.watchMeta } })
    expect(result.current.pendingCodes.has('000001')).toBe(true)
    expect(result.current.removedCodes.has('000009')).toBe(true)

    // 新页面数据:加入的出现、删除的消失;出现的记入 recent(默认排序置顶)
    rerender({ valuation: null, watchMeta: { '000001': meta('华夏成长') }, posMap: {}, fundsRevision: 'r1' })
    expect(result.current.pendingCodes.size).toBe(0)
    expect(result.current.removedCodes.size).toBe(0)
    expect(result.current.recentCodes).toEqual(['000001'])

    // 再删除它:recent 同步去掉
    act(() => { result.current.markRemoved(['000001']) })
    expect(result.current.recentCodes).toEqual([])
  })

  it('删掉又马上加回:旧页面数据里本来就有这只基金,不据此撤掉刚加入状态', () => {
    const stale: Data = { valuation: null, watchMeta: { '000009': meta('旧基金') }, posMap: {}, fundsRevision: 'r0' }
    const { result, rerender } = renderHook((data: Data) => usePendingFunds(data), { initialProps: stale })
    act(() => { result.current.markRemoved(['000009']) })
    act(() => { result.current.markAdded({ code: '000009', name: '旧基金', kind: 'hold', group: '' }) })
    expect(result.current.removedCodes.has('000009')).toBe(false)
    expect(result.current.kindOf.get('000009')).toBe('hold')
    // 重建前的同版本旧数据(含这只基金)不撤销
    rerender({ ...stale, watchMeta: { ...stale.watchMeta } })
    expect(result.current.kindOf.get('000009')).toBe('hold')
    // 只反映删除的中间版本:仍未加入,继续占位
    rerender({ valuation: null, watchMeta: {}, posMap: {}, fundsRevision: 'r1' })
    expect(result.current.kindOf.get('000009')).toBe('hold')
    // 反映重新加入的新版本:撤销
    rerender({ valuation: null, watchMeta: { '000009': meta('旧基金') }, posMap: {}, fundsRevision: 'r2' })
    expect(result.current.pendingCodes.size).toBe(0)
  })

  it('版本未知(老后端)时退回只看页面数据是否已体现变化', () => {
    const { result, rerender } = renderHook((data: Data) => usePendingFunds(data), {
      initialProps: { valuation: null, watchMeta: {}, posMap: {}, fundsRevision: null } as Data,
    })
    act(() => { result.current.markAdded({ code: '000001', name: '华夏成长', kind: 'watch', group: '' }) })
    rerender({ valuation: null, watchMeta: { '000001': meta('华夏成长') }, posMap: {}, fundsRevision: null })
    expect(result.current.pendingCodes.size).toBe(0)
  })

  it('拖拽排序取消新加入置顶,页面数据换成新版本前按提交顺序展示;保存失败撤销', () => {
    const data: Data = { valuation: null, watchMeta: {}, posMap: {}, fundsRevision: 'r0' }
    const { result, rerender } = renderHook((d: Data) => usePendingFunds(d), { initialProps: data })
    act(() => { result.current.markAdded({ code: '000001', name: '华夏成长', kind: 'hold', group: '' }) })
    rerender({ ...data, watchMeta: { '000001': meta('华夏成长') }, fundsRevision: 'r1' })
    expect(result.current.recentCodes).toEqual(['000001'])

    act(() => { result.current.markReordered(['000009', '000001']) })
    expect(result.current.recentCodes).toEqual([])            // 手动排序后不再临时置顶
    expect(result.current.savedOrder).toEqual(['000009', '000001'])
    // 保存后 reload 拿到的仍是同版本旧数据(后台重建中):继续按提交顺序展示
    rerender({ ...data, watchMeta: { '000001': meta('华夏成长') }, fundsRevision: 'r1' })
    expect(result.current.savedOrder).toEqual(['000009', '000001'])
    // 重建带上新顺序(资金文件版本变了):以页面数据为准
    rerender({ ...data, watchMeta: { '000001': meta('华夏成长') }, fundsRevision: 'r2' })
    expect(result.current.savedOrder).toBeNull()

    act(() => { result.current.markReordered(['000001', '000009']) })
    act(() => { result.current.markReordered(null) })        // 保存失败
    expect(result.current.savedOrder).toBeNull()
  })

  it('页面数据迟迟没追上时超时撤销,不留永久占位', () => {
    vi.useFakeTimers()
    const data: Data = { valuation: null, watchMeta: {}, posMap: {}, fundsRevision: 'r0' }
    const { result } = renderHook(() => usePendingFunds(data))
    act(() => { result.current.markAdded({ code: '000001', name: '华夏成长', kind: 'watch', group: '' }) })
    act(() => { vi.advanceTimersByTime(PENDING_TTL_MS - 1000) })
    expect(result.current.pendingCodes.has('000001')).toBe(true)
    act(() => { vi.advanceTimersByTime(2000) })
    expect(result.current.pendingCodes.has('000001')).toBe(false)
    // 超时撤销不等于已出现,不置顶
    expect(result.current.recentCodes).toEqual([])
  })
})

/** @vitest-environment jsdom */
// v1.6.14 P0 #4:视图偏好桌面/移动分端记忆;移动默认 list。
// v1.6.40 #1:桌面默认改为按基金数 —— >DESKTOP_LIST_THRESHOLD(12)默认 list,否则 card;
//   用户手动切过(localStorage 有存值)永远尊重,不被数量默认覆盖。
import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import { useFundsPreferences } from './useFundsPreferences'
import { DESKTOP_LIST_THRESHOLD } from './constants'

describe('useFundsPreferences 视图分端', () => {
  afterEach(() => localStorage.clear())

  it('自选使用行情默认列，定制与重置不覆盖持仓旧设置', () => {
    localStorage.setItem('fc-listcols3', JSON.stringify(['est_rate', 'total_cost']))
    const { result, unmount } = renderHook(() => useFundsPreferences(false, 20))
    expect(result.current.visibleCols).toEqual(['est_rate', 'total_cost'])
    expect(result.current.watchColumns.visibleCols).toEqual(['est_rate', 'status', 'est_source', 'nav'])
    act(() => result.current.watchColumns.toggleCol('nav'))
    expect(result.current.watchColumns.visibleCols).not.toContain('nav')
    unmount()
    const again = renderHook(() => useFundsPreferences(false, 20))
    expect(again.result.current.watchColumns.visibleCols).not.toContain('nav')
    act(() => again.result.current.watchColumns.resetCols())
    expect(again.result.current.watchColumns.visibleCols).toContain('nav')
    expect(JSON.parse(localStorage.getItem('fc-listcols3')!)).toEqual(['est_rate', 'total_cost'])
  })

  it('移动恒默认 list(无视基金数)', () => {
    expect(renderHook(() => useFundsPreferences(true, 3)).result.current.view).toBe('list')
    expect(renderHook(() => useFundsPreferences(true, 99)).result.current.view).toBe('list')
  })

  it('桌面 ≤ 阈值默认 card', () => {
    expect(renderHook(() => useFundsPreferences(false, 5)).result.current.view).toBe('card')
    // 恰等于阈值(12)仍 card —— 严格大于才切 list
    expect(renderHook(() => useFundsPreferences(false, DESKTOP_LIST_THRESHOLD)).result.current.view).toBe('card')
  })

  it('#1 桌面 > 阈值默认 list', () => {
    expect(renderHook(() => useFundsPreferences(false, DESKTOP_LIST_THRESHOLD + 1)).result.current.view).toBe('list')
    expect(renderHook(() => useFundsPreferences(false, 40)).result.current.view).toBe('list')
  })

  it('#1 坑1:fundCount 冷启动 0→13 时 effect 纠正为 list(无存值)', () => {
    const { result, rerender } = renderHook(({ c }) => useFundsPreferences(false, c), { initialProps: { c: 0 } })
    expect(result.current.view).toBe('card') // 首帧 count=0 → card
    rerender({ c: 13 })
    expect(result.current.view).toBe('list') // 数据到位 → effect 按数量翻成 list
  })

  it('#1 用户手动切过则永远尊重,不被数量默认覆盖', () => {
    const { result, rerender } = renderHook(({ c }) => useFundsPreferences(false, c), { initialProps: { c: 5 } })
    act(() => result.current.changeView('card')) // 用户显式选 card,写 localStorage
    rerender({ c: 50 }) // 基金数暴涨过阈值
    expect(result.current.view).toBe('card') // 仍 card(localStorage 有存值,数量默认不接管)
  })

  it('存值优先于数量默认(>12 但存了 card)', () => {
    localStorage.setItem('fc-view-d', 'card')
    expect(renderHook(() => useFundsPreferences(false, 50)).result.current.view).toBe('card')
  })

  it('changeView 按端分键持久化,互不影响', () => {
    const { result } = renderHook(() => useFundsPreferences(false, 5))
    act(() => result.current.changeView('list'))
    expect(localStorage.getItem('fc-view-d')).toBe('list')
    expect(localStorage.getItem('fc-view-m')).toBeNull()
  })

  it('旧移动 card 偏好迁移为 list，桌面记忆不受影响', () => {
    localStorage.setItem('fc-view-d', 'list')
    localStorage.setItem('fc-view-m', 'card')
    expect(renderHook(() => useFundsPreferences(false, 5)).result.current.view).toBe('list')
    expect(renderHook(() => useFundsPreferences(true, 5)).result.current.view).toBe('list')
    expect(localStorage.getItem('fc-view-m')).toBe('list')
    expect(localStorage.getItem('fc-view-d')).toBe('list')
  })

  it('手机任何 card 请求都收敛并持久化为 list', () => {
    const { result } = renderHook(() => useFundsPreferences(true, 5))
    act(() => result.current.changeView('card'))
    expect(result.current.view).toBe('list')
    expect(localStorage.getItem('fc-view-m')).toBe('list')
  })
})

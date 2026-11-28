/** @vitest-environment jsdom */
// v1.6.9 P1-5:useConfirmDialog 边界单测。
//   重点验证 P1-3 修的 unmount cleanup —— 父组件卸载时 pending Promise 要
//   settle(false/null),不能挂死永不返回。

import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { useConfirmDialog } from './useConfirmDialog'

describe('useConfirmDialog', () => {
  afterEach(() => cleanup())

  it('unmount 时 settle 当前 pending confirm 为 false(防 await 挂死)', async () => {
    const { result, unmount } = renderHook(() => useConfirmDialog())
    let pending!: Promise<boolean>
    act(() => {
      pending = result.current.confirm({ title: 't', msg: 'm' })
    })
    unmount()
    await expect(pending).resolves.toBe(false)
  })

  it('unmount 时 settle 当前 pending prompt 为 null', async () => {
    const { result, unmount } = renderHook(() => useConfirmDialog())
    let pending!: Promise<string | null>
    act(() => {
      pending = result.current.prompt({ title: 't', msg: 'm' })
    })
    unmount()
    await expect(pending).resolves.toBeNull()
  })

  it('无 pending 时 unmount 不抛错(空 cleanup)', () => {
    const { unmount } = renderHook(() => useConfirmDialog())
    expect(() => unmount()).not.toThrow()
  })

  it('confirm 返回 Promise<boolean>(API 类型契约)', () => {
    const { result } = renderHook(() => useConfirmDialog())
    const p = result.current.confirm({ title: 't', msg: 'm' })
    // 不展开等待 — 只验证返回是 thenable
    expect(typeof p.then).toBe('function')
  })
})

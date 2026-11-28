/** @vitest-environment jsdom */
import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ErrorHistoryPayload } from '../../api/types'
import { __testing, useErrorHistory } from './useErrorHistory'

const getMock = vi.fn()
vi.mock('../../api/client', () => ({
  api: { get: (...args: unknown[]) => getMock(...args) },
  ApiError: class extends Error { status = 500 },
}))

const payload = (code: string) => ({ history: { [code]: [] } } as unknown as ErrorHistoryPayload)

beforeEach(() => { getMock.mockReset(); __testing.reset() })
afterEach(() => __testing.reset())

describe('useErrorHistory 并发版本缓存', () => {
  it('旧版本晚返回不覆盖新版本模块缓存', async () => {
    let resolveOld!: (v: ErrorHistoryPayload) => void
    let resolveNew!: (v: ErrorHistoryPayload) => void
    getMock
      .mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve }))
      .mockReturnValueOnce(new Promise((resolve) => { resolveNew = resolve }))
    const { result, rerender } = renderHook(({ version }) => useErrorHistory(true, version), { initialProps: { version: 1 } })
    rerender({ version: 2 })
    await act(async () => { resolveNew(payload('new')); await Promise.resolve() })
    await waitFor(() => expect(result.current.data).toEqual(payload('new')))
    await act(async () => { resolveOld(payload('old')); await Promise.resolve() })

    const second = renderHook(() => useErrorHistory(true, 2))
    expect(second.result.current.data).toEqual(payload('new'))
    expect(getMock).toHaveBeenCalledTimes(2)
    second.unmount()
  })

  it('retry 只强制当前一次，后续同版本消费者继续命中缓存', async () => {
    getMock.mockResolvedValueOnce(payload('first')).mockResolvedValueOnce(payload('retry'))
    const { result } = renderHook(() => useErrorHistory(true, 1))
    await waitFor(() => expect(result.current.data).toEqual(payload('first')))
    act(() => result.current.retry())
    await waitFor(() => expect(result.current.data).toEqual(payload('retry')))
    const second = renderHook(() => useErrorHistory(true, 1))
    expect(second.result.current.data).toEqual(payload('retry'))
    expect(getMock).toHaveBeenCalledTimes(2)
    second.unmount()
  })
})

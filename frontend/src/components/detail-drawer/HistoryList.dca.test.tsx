/** @vitest-environment jsdom */
// v1.15.3(11-10 审查 P2):交易记录里定投行的核对状态与「核对无误 / 撤销这笔」。

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import HistoryList from './HistoryList'

const apiGet = vi.fn()
const apiPost = vi.fn()
vi.mock('../../api/client', () => ({
  api: {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
  },
  ApiError: class extends Error {
    status: number
    constructor(status: number, message: string) {
      super(message)
      this.status = status
    }
  },
}))
vi.mock('../AuthContext', () => ({ useAuth: () => ({ canWrite: true, ready: true, isAdmin: false }) }))

const payload = {
  code: '000001', name: '测试',
  history: [
    { type: 'buy', date: '2026-11-12', shares: 100, nav: 1.1, src: 'dca', dca_status: 'unchecked' },
    { type: 'buy', date: '2026-11-10', shares: 90, nav: 1.0, src: 'dca', dca_status: 'checked' },
    { type: 'buy', date: '2026-11-01', shares: 10, nav: 1.0 },
  ],
}

async function flush(times = 4) {
  for (let i = 0; i < times; i++) await act(async () => { await Promise.resolve() })
}

beforeEach(() => {
  apiGet.mockReset()
  apiPost.mockReset()
  apiGet.mockResolvedValue(payload)
})
afterEach(() => cleanup())

describe('HistoryList 定投核对', () => {
  it('待核对的定投行带两个按钮；已核对与普通买入不带', async () => {
    render(<HistoryList code="000001" />)
    await flush()
    expect(screen.getByText('定投·待核对')).toBeTruthy()
    expect(screen.getByText('定投·已核对')).toBeTruthy()
    expect(screen.getAllByText('核对无误')).toHaveLength(1)
    expect(screen.getAllByText('撤销这笔')).toHaveLength(1)
  })

  it('核对无误直接提交；撤销先弹确认，确认后提交并通知父组件刷新', async () => {
    apiPost.mockResolvedValue({ message: '已标记' })
    const onChanged = vi.fn()
    render(<HistoryList code="000001" onChanged={onChanged} />)
    await flush()
    fireEvent.click(screen.getByText('核对无误'))
    await flush()
    expect(apiPost).toHaveBeenCalledWith('/api/funds/000001/dca-records/check', { date: '2026-11-12' })
    expect(onChanged).not.toHaveBeenCalled()

    apiPost.mockResolvedValue({ message: '已撤销' })
    fireEvent.click(screen.getByText('撤销这笔'))
    await flush()
    expect(screen.getByText(/会从当前持仓减去它当初加上的份额和成本/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '撤销' }))
    await flush()
    expect(apiPost).toHaveBeenLastCalledWith('/api/funds/000001/dca-records/void', { date: '2026-11-12' })
    expect(onChanged).toHaveBeenCalledTimes(1)
  })
})

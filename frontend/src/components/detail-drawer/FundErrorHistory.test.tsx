/** @vitest-environment jsdom */
// FundErrorHistory 需独立于模型原始样本数拉取展示误差账本，并区分加载、失败与成功空态。

import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import FundErrorHistory from './FundErrorHistory'

const useErrorHistoryMock = vi.fn()
vi.mock('../../pages/funds/useErrorHistory', () => ({
  useErrorHistory: (...args: unknown[]) => useErrorHistoryMock(...args),
}))

describe('FundErrorHistory', () => {
  beforeEach(() => {
    useErrorHistoryMock.mockReset()
    useErrorHistoryMock.mockReturnValue({
      data: null,
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })
  })
  afterEach(cleanup)

  it('enabled 未传时继续按模型原始样本数禁用请求', () => {
    const { container } = render(<FundErrorHistory code="000001" sampleCount={0} refreshVersion={0} />)

    expect(useErrorHistoryMock).toHaveBeenCalledWith(false, 0)
    expect(container.innerHTML).toBe('')
  })

  it('enabled=true 时 raw 样本为零也展示 ledger 的展示误差', () => {
    useErrorHistoryMock.mockReturnValue({
      data: {
        items: [{
          code: '000001',
          display: {
            history_preview: [{
              date: '2026-05-27',
              est_raw: 1.1,
              official: 0.9,
              diff: 0.2,
              source: '展示',
            }],
          },
        }],
      },
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })

    render(<FundErrorHistory code="000001" sampleCount={0} refreshVersion={3} enabled />)

    expect(useErrorHistoryMock).toHaveBeenCalledWith(true, 3)
    expect(screen.getByText('最近 1 次展示误差')).toBeTruthy()
    expect(screen.getByText('+0.20 pp')).toBeTruthy()
  })

  it('enabled=true 加载中时显示加载状态，不抢先显示空记录', () => {
    useErrorHistoryMock.mockReturnValue({
      data: null,
      loading: true,
      error: null,
      isStale: false,
      retry: () => {},
    })

    render(<FundErrorHistory code="000001" sampleCount={0} refreshVersion={0} enabled />)

    expect(screen.getByText('加载最近误差记录…')).toBeTruthy()
    expect(screen.queryByText(/暂无.*误差记录/)).toBeNull()
  })

  it('enabled=true 冷启动失败时显示暂不可用和重试', () => {
    useErrorHistoryMock.mockReturnValue({
      data: null,
      loading: false,
      error: '500',
      isStale: false,
      retry: () => {},
    })

    render(<FundErrorHistory code="000001" sampleCount={0} refreshVersion={0} enabled />)

    expect(screen.getByText(/误差记录暂不可用/)).toBeTruthy()
    expect(screen.getByText('重试')).toBeTruthy()
    expect(screen.queryByText(/暂无.*误差记录/)).toBeNull()
  })

  it('成功返回且本基金确无记录时才显示空态', () => {
    useErrorHistoryMock.mockReturnValue({
      data: { items: [] },
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })

    render(<FundErrorHistory code="000001" sampleCount={0} refreshVersion={0} enabled />)

    expect(screen.getByText('暂无误差记录')).toBeTruthy()
  })

  it('刷新失败但有历史数据时显示旧记录与更新失败提示', () => {
    useErrorHistoryMock.mockReturnValue({
      data: {
        items: [{
          code: '000001',
          history_preview: [
            { date: '2026-05-25', est_raw: 1.5, official: 1.2, diff: 0.3, source: '拟合' },
            { date: '2026-05-26', est_raw: -0.8, official: -0.5, diff: -0.3, source: '拟合' },
          ],
        }],
      },
      loading: false,
      error: 'fetch failed',
      isStale: true,
      retry: () => {},
    })

    render(<FundErrorHistory code="000001" sampleCount={5} refreshVersion={1} />)

    expect(screen.getByText(/更新失败,显示上次记录/)).toBeTruthy()
    expect(screen.getByText(/最近 2 次模型原始误差/)).toBeTruthy()
  })

  it('没有展示记录时回退模型原始记录，并按日期倒序', () => {
    useErrorHistoryMock.mockReturnValue({
      data: {
        items: [{
          code: '000001',
          display: { history_preview: [] },
          history_preview: [
            { date: '2026-05-25', est_raw: 1.5, official: 1.2, diff: 0.3, source: 'A' },
            { date: '2026-05-26', est_raw: 0.5, official: 0.4, diff: 0.1, source: 'B' },
          ],
        }],
      },
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })

    render(<FundErrorHistory code="000001" sampleCount={5} refreshVersion={0} />)

    expect(screen.getByText(/最近 2 次模型原始误差/)).toBeTruthy()
    const dateCells = screen.getAllByText(/2026-05-2[56]/)
    expect(dateCells[0].textContent).toContain('2026-05-26')
    expect(dateCells[1].textContent).toContain('2026-05-25')
  })

  it('逐日不可比保留官净缺失状态与人话原因，不称全部已公布', () => {
    useErrorHistoryMock.mockReturnValue({
      data: { items: [{
        code: '000001', display: { history_preview: [] },
        display_unpaired: [
          { date: '2026-10-08', estimate: 1.2, official: 0.8, estimate_kind: 'diagnostic_slot',
            reason: 'multi_session_incomparable', block: 'fx_close_recovery' },
          { date: '2026-10-09', estimate: null, official: null, estimate_kind: 'display',
            reason: 'pending_capacity_evicted', block: '' },
          { date: '2026-10-12', estimate: 0, official: 0.4, estimate_kind: 'display',
            reason: 'market_closed_zero_capture', block: '' },
          { date: '2026-10-13', estimate: 0.1, official: 0.4, estimate_kind: 'display', reason: 'brand_new_reason', block: 'raw_block' },
        ],
      }] },
      loading: false, error: null, isStale: false, retry: () => {},
    })
    render(<FundErrorHistory code="000001" sampleCount={0} refreshVersion={0} enabled />)
    expect(screen.getByText(/未纳入展示评估的逐日记录/)).toBeTruthy()
    expect(screen.getAllByText('未取得/未保留')).toHaveLength(2)
    expect(screen.getByText(/汇率收盘回补/)).toBeTruthy()
    expect(screen.getByText('未纳入评估 · 休市当天的占位 0，不是有效估值')).toBeTruthy()
    expect(screen.getByText('未纳入评估 · 其他原因，暂不可比 · 其他原因，暂不可比')).toBeTruthy()
    expect(screen.queryByText(/不计入展示误差统计/)).toBeNull()
  })

  it('展示历史优先于同基金的模型原始历史', () => {
    useErrorHistoryMock.mockReturnValue({
      data: {
        items: [{
          code: '000001',
          history_preview: [{ date: '2026-05-25', est_raw: 9, official: 1, diff: 8, source: 'raw' }],
          display: {
            history_preview: [{ date: '2026-05-25', est_raw: 1.2, official: 1, diff: 0.2, source: '展示' }],
          },
        }],
      },
      loading: false,
      error: null,
      isStale: false,
      retry: () => {},
    })

    render(<FundErrorHistory code="000001" sampleCount={5} refreshVersion={0} />)

    expect(screen.getByText(/最近 1 次展示误差/)).toBeTruthy()
    expect(screen.getAllByText('+0.20 pp')).toHaveLength(1)
    expect(screen.queryByText('+8.00 pp')).toBeNull()
  })
})

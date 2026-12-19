/** @vitest-environment jsdom */
// v1.6.37-C8(codex P2 fold):HoldingsPanel 加显式重试按钮,修 lazy mount 后
// 失败无法恢复的回归(切走再切回不会重 mount → useEffect 不触发 → 用户必须关
// 抽屉重开)。本套测覆盖:loading skeleton / 数据到 / fetch 失败显错+按钮 /
// 重试触发新请求 / 重试成功清错显表。

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import HoldingsPanel from './HoldingsPanel'

const apiGet = vi.fn()
vi.mock('../api/client', () => ({
  api: { get: (...args: unknown[]) => apiGet(...args) },
  ApiError: class extends Error {
    status: number
    constructor(status: number, message: string) {
      super(message)
      this.status = status
    }
  },
}))

const samplePayload = {
  code: '000001',
  report_date: '2026-06-30',
  stocks: [
    { code: '600519', name: '贵州茅台', position_pct: 8.5, change_today: 0.5, change_type: '增持', industry: '白酒' },
    { code: '000858', name: '五粮液', position_pct: 6.2, change_today: -0.3, change_type: null, industry: '白酒' },
  ],
}

beforeEach(() => { apiGet.mockReset() })
afterEach(() => { cleanup(); vi.useRealTimers(); delete (document as { hidden?: boolean }).hidden })

describe('HoldingsPanel', () => {
  it('互认月报无证券代码时仍展示名称与权重，不猜测行情', async () => {
    apiGet.mockResolvedValue({ code: '968998', report_date: '2026-09-30', fetch_status: 'ok', source_count: 2, parsed_count: 2,
      stocks: [{ name: '示例一', code: '', position_pct: 4.22 }, { name: '示例二', code: '', position_pct: 3.75 }] })
    render(<HoldingsPanel code="968998" active />)
    expect(await screen.findByText(/月度重仓报告期 2026-09-30/)).toBeTruthy()
    expect(screen.getAllByText(/代码未披露/)).toHaveLength(2)
    expect(screen.getByText('4.22%')).toBeTruthy()
    expect(screen.getByText(/无法核对行情/)).toBeTruthy()
  })

  it('仅可见时请求，持续可见定时刷新，隐藏时停止，回来按过期补刷', async () => {
    vi.useFakeTimers()
    apiGet.mockResolvedValue({ ...samplePayload, stocks: [{ ...samplePayload.stocks[0], quote_date: '20261009' }] })
    const { rerender } = render(<HoldingsPanel code="000001" active={false} />)
    expect(apiGet).toHaveBeenCalledTimes(0)
    rerender(<HoldingsPanel code="000001" active />)
    await act(async () => { await Promise.resolve() })
    expect(apiGet).toHaveBeenCalledTimes(1)
    expect(screen.getByText(/行情 10-09/)).toBeTruthy()
    await act(async () => { await vi.advanceTimersByTimeAsync(60_000) })
    expect(apiGet).toHaveBeenCalledTimes(2)
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    fireEvent(document, new Event('visibilitychange'))
    await act(async () => { await vi.advanceTimersByTimeAsync(120_000) })
    expect(apiGet).toHaveBeenCalledTimes(2)
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    fireEvent(document, new Event('visibilitychange'))
    await act(async () => { await Promise.resolve() })
    expect(apiGet).toHaveBeenCalledTimes(3)
  })

  it('加载中:显 SkeletonRows(no err, holdings=null)', () => {
    apiGet.mockReturnValue(new Promise(() => {})) // 永不 resolve
    const { container } = render(<HoldingsPanel code="000001" />)
    // SkeletonRows 渲染 .skel-rows-class 之类,只用查 holdings 表不出现作为 loading 状态守门
    expect(container.querySelector('table.holdings-table')).toBeNull()
    expect(screen.queryByText(/持仓数据加载失败/)).toBeNull()
  })

  it('数据到:渲染 holdings 表 + 重仓股名/百分比', async () => {
    apiGet.mockResolvedValueOnce(samplePayload)
    const { container } = render(<HoldingsPanel code="000001" />)
    await waitFor(() => expect(container.querySelector('table.holdings-table')).toBeTruthy())
    expect(screen.getByText('贵州茅台')).toBeTruthy()
    expect(screen.getByText('五粮液')).toBeTruthy()
    expect(screen.getByText('8.50%')).toBeTruthy()
    expect(screen.getByText('重仓报告期 2026-06-30')).toBeTruthy()
    expect(screen.getByText('较上期增持')).toBeTruthy()
  })

  it('空 holdings:显示「暂无持仓披露」(季报口径)', async () => {
    apiGet.mockResolvedValueOnce({ code: '000001', stocks: [] })
    render(<HoldingsPanel code="000001" />)
    await screen.findByText(/暂无持仓披露/)
  })

  // v1.6.37-C8 codex P2 核心:fetch 失败显示错误 + 重试按钮(原方案没有按钮 →
  // 切走切回也不 remount → 用户必须关 drawer 重开,UX 退化)
  it('fetch 失败:显错误 + 重试按钮(C8 核心断言)', async () => {
    apiGet.mockRejectedValueOnce(new Error('500'))
    render(<HoldingsPanel code="000001" />)
    expect(await screen.findByText(/持仓数据加载失败/)).toBeTruthy()
    expect(screen.getByRole('button', { name: /重试/ })).toBeTruthy()
  })

  it('点重试按钮:触发新请求(reloadKey deps 命中 useEffect)', async () => {
    apiGet.mockRejectedValueOnce(new Error('first fail'))
    render(<HoldingsPanel code="000001" />)
    await screen.findByRole('button', { name: /重试/ })
    expect(apiGet).toHaveBeenCalledTimes(1)
    apiGet.mockResolvedValueOnce(samplePayload)
    fireEvent.click(screen.getByRole('button', { name: /重试/ }))
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2))
  })

  it('重试成功:err 清掉,渲染新表(setErr(false) 在 useEffect 入口生效)', async () => {
    apiGet.mockRejectedValueOnce(new Error('first fail'))
    const { container } = render(<HoldingsPanel code="000001" />)
    await screen.findByText(/持仓数据加载失败/)
    apiGet.mockResolvedValueOnce(samplePayload)
    fireEvent.click(screen.getByRole('button', { name: /重试/ }))
    await waitFor(() => expect(container.querySelector('table.holdings-table')).toBeTruthy())
    expect(screen.queryByText(/持仓数据加载失败/)).toBeNull()
    expect(screen.getByText('贵州茅台')).toBeTruthy()
  })

  it('同基金的偶发失败保留旧表，成功返回空披露后撤下旧表', async () => {
    apiGet.mockResolvedValueOnce(samplePayload)
      .mockRejectedValueOnce(new Error('网络失败'))
      .mockResolvedValueOnce({ stocks: [], fetch_status: 'throttled' })
      .mockResolvedValueOnce({ stocks: [], fetch_status: 'ok', source_count: 0, parsed_count: 0 })
    const { rerender } = render(<HoldingsPanel code="000001" />)
    await screen.findByText('贵州茅台')
    rerender(<HoldingsPanel code="000001" active={false} />)
    rerender(<HoldingsPanel code="000001" />)
    await screen.findByText(/下表为上次获取的重仓与行情/)
    expect(screen.getByText('贵州茅台')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '重试' }))
    await screen.findByText(/上游限流/)
    expect(screen.getByText('贵州茅台')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '重试' }))
    await screen.findByText('上游本期未披露到个股')
    expect(screen.queryByText('贵州茅台')).toBeNull()
  })

  it('另一只基金请求失败时不显示上一只的重仓', async () => {
    apiGet.mockResolvedValueOnce(samplePayload).mockRejectedValueOnce(new Error('网络失败'))
    const { rerender } = render(<HoldingsPanel code="000001" />)
    await screen.findByText('贵州茅台')
    rerender(<HoldingsPanel code="000002" />)
    await screen.findByText(/持仓数据加载失败/)
    expect(screen.queryByText('贵州茅台')).toBeNull()
  })

  // ── v1.9.40 UI-COPY:披露口径三字段的消费侧 ────────────────────────────
  it('FOF 只披露少量:表上方给「仅披露 N 只」说明,不是空态', async () => {
    apiGet.mockResolvedValueOnce({
      code: '023004', report_date: '2026-06-30',
      stocks: samplePayload.stocks,
      fetch_status: 'ok', source_count: 2, parsed_count: 2,
    })
    const { container } = render(<HoldingsPanel code="023004" />)
    await waitFor(() => expect(container.querySelector('table.holdings-table')).toBeTruthy())
    expect(screen.getByText('上游本期仅披露 2 只')).toBeTruthy()
  })

  it('解析丢行:说明里同时报上游条数与解析条数', async () => {
    apiGet.mockResolvedValueOnce({
      code: '023004', report_date: '2026-06-30',
      stocks: samplePayload.stocks,
      fetch_status: 'ok', source_count: 10, parsed_count: 2,
    })
    const { container } = render(<HoldingsPanel code="023004" />)
    await waitFor(() => expect(container.querySelector('table.holdings-table')).toBeTruthy())
    expect(screen.getByText(/上游披露 10 只.*仅解析到 2 只/)).toBeTruthy()
  })

  it('上游限流:空态文案说明可重试,并给重试按钮', async () => {
    apiGet.mockResolvedValueOnce({ code: '023004', stocks: [], fetch_status: 'throttled', source_count: 0, parsed_count: 0 })
    render(<HoldingsPanel code="023004" />)
    expect(await screen.findByText(/上游限流或暂无数据/)).toBeTruthy()
    expect(screen.getByRole('button', { name: /重试/ })).toBeTruthy()
  })

  it('上游正常但本期 0 行:说「未披露」,不给重试按钮(重试也没用)', async () => {
    apiGet.mockResolvedValueOnce({ code: '023004', stocks: [], fetch_status: 'ok', source_count: 0, parsed_count: 0 })
    render(<HoldingsPanel code="023004" />)
    expect(await screen.findByText(/上游本期未披露到个股/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: /重试/ })).toBeNull()
  })

  it('满十只:不加任何多余说明行', async () => {
    const ten = Array.from({ length: 10 }, (_, i) => ({
      code: `60000${i}`, name: `股票${i}`, position_pct: 1, change_today: 0, change_type: null, industry: '',
    }))
    apiGet.mockResolvedValueOnce({
      code: '161725', report_date: '2026-06-30', stocks: ten,
      fetch_status: 'ok', source_count: 10, parsed_count: 10,
    })
    const { container } = render(<HoldingsPanel code="161725" />)
    await waitFor(() => expect(container.querySelector('table.holdings-table')).toBeTruthy())
    expect(container.querySelector('.holdings-note')).toBeNull()
  })

  it('code 变化:仍然触发新请求(原行为不破坏)', async () => {
    apiGet.mockResolvedValueOnce(samplePayload)
    const { rerender } = render(<HoldingsPanel code="000001" />)
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(1))
    apiGet.mockResolvedValueOnce({ code: '000002', stocks: [] })
    rerender(<HoldingsPanel code="000002" />)
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2))
    expect(apiGet.mock.calls[1][0] as string).toContain('/api/funds/000002/holdings')
  })
})

/** @vitest-environment jsdom */
// v1.6.37-C6:NavChart 切 days 不闪。
//   修法:useEffect 切 days(deps 命中)时不清空 payload,旧图保留直到新数据替换;
//   失败时显错误覆盖。原方案 setPayload(null) 让每次切 days 都「图清掉 → fetch → 再画」体感闪。

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import NavChart from './NavChart'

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
  name: 'X',
  nav_list: [
    { date: '2026-05-01', nav: 1.0, daily_return_pct: null, return_pct: 0 },
    { date: '2026-05-15', nav: 1.05, daily_return_pct: 5, return_pct: 5 },
    { date: '2026-06-01', nav: 1.1, daily_return_pct: 4.761905, return_pct: 10 },
  ],
  benchmark: null,
  date_range: '2026-05-01 ~ 2026-06-01',
  count: 3,
  period_complete: true,
  summary: {
    start_date: '2026-05-01', end_date: '2026-06-01', fund_return_pct: 10,
    benchmark_return_pct: null, excess_return_pp: null, total_return: true, period_complete: true,
  },
}

const comparedPayload = {
  ...samplePayload,
  benchmark: {
    code: 'H00852', name: '中证1000全收益指数', total_return: true,
    points: [
      { date: '2026-05-01', close: 100, return_pct: 0 },
      { date: '2026-06-01', close: 107, return_pct: 7 },
    ],
  },
  summary: {
    ...samplePayload.summary,
    benchmark_return_pct: 7,
    excess_return_pp: 3,
  },
}

beforeEach(() => { apiGet.mockReset() })
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('NavChart 切 days 不闪(v1.6.37-C6)', () => {
  it('首次 mount:payload=null 显 skeleton + 发首次 nav-history 请求(默认 days=90)', () => {
    apiGet.mockReturnValue(new Promise(() => {})) // 永不 resolve
    const { container } = render(<NavChart code="000001" />)
    expect(container.querySelector('.chart-skel')).toBeTruthy()
    expect(container.querySelector('.chart-skel')?.getAttribute('role')).toBe('status')
    expect(container.querySelector('.chart-skel-label')?.textContent).toBe('正在加载历史净值…')
    expect(apiGet).toHaveBeenCalledTimes(1)
    expect(apiGet.mock.calls[0][0] as string).toContain('/api/funds/000001/nav-history?days=90')
  })

  it('同窗口/同官净切回复用，官净同日更正重拉一次，隐藏变更延至可见', async () => {
    apiGet.mockResolvedValue(samplePayload)
    const { rerender } = render(<NavChart code="000001" active={false} officialNavRevision="2026-10-09:1.1" />)
    expect(apiGet).toHaveBeenCalledTimes(0)
    rerender(<NavChart code="000001" active officialNavRevision="2026-10-09:1.1" />)
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(1))
    await screen.findByRole('img', { name: '复权收益走势' })
    rerender(<NavChart code="000001" active={false} officialNavRevision="2026-10-09:1.1" />)
    rerender(<NavChart code="000001" active officialNavRevision="2026-10-09:1.1" />)
    expect(apiGet).toHaveBeenCalledTimes(1)
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    fireEvent(document, new Event('visibilitychange'))
    rerender(<NavChart code="000001" active officialNavRevision="2026-10-09:1.2" />)
    expect(apiGet).toHaveBeenCalledTimes(1)
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    fireEvent(document, new Event('visibilitychange'))
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2))
    expect(apiGet.mock.calls[1][0]).toContain('days=90')
    delete (document as { hidden?: boolean }).hidden
  })

  it('失败后重试保留所选窗口和旧图', async () => {
    apiGet.mockResolvedValueOnce(samplePayload)
    const { container } = render(<NavChart code="000001" />)
    await waitFor(() => expect(container.querySelector('.navchart-plot')).toBeTruthy())
    apiGet.mockRejectedValueOnce(new Error('blip'))
    fireEvent.click(screen.getByRole('button', { name: '近1月' }))
    expect(await screen.findByText(/净值数据加载失败/)).toBeTruthy()
    expect(container.querySelector('.navchart-plot')).toBeTruthy()
    apiGet.mockResolvedValueOnce(samplePayload)
    fireEvent.click(screen.getByRole('button', { name: '重试当前窗口' }))
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(3))
    expect(apiGet.mock.calls[2][0]).toContain('days=30')
    await waitFor(() => expect(screen.queryByText(/净值数据加载失败/)).toBeNull())
  })

  it('请求失败后切回仍有效的窗口，清除错误并复用原图', async () => {
    apiGet.mockResolvedValueOnce(samplePayload).mockRejectedValueOnce(new Error('blip'))
    render(<NavChart code="000001" />)
    await screen.findByRole('img')
    fireEvent.click(screen.getByRole('button', { name: '近1年' }))
    await screen.findByText(/净值数据加载失败/)
    expect(screen.getByText('图中为近3月数据')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '近3月' }))
    await waitFor(() => expect(screen.queryByText(/净值数据加载失败/)).toBeNull())
    expect(screen.queryByText(/图中为/)).toBeNull()
    expect(apiGet).toHaveBeenCalledTimes(2)
  })

  it.each([{ official_revision_matched: false }, { history_refresh_failed: true }])(
    '待同步或缓存数据覆盖原图后，切回时重新读取对应窗口 %o', async (status) => {
      apiGet.mockResolvedValueOnce(samplePayload)
        .mockResolvedValueOnce({ ...samplePayload, date_range: '一年窗口', ...status })
        .mockResolvedValueOnce(samplePayload)
      render(<NavChart code="000001" />)
      await screen.findByRole('img')
      fireEvent.click(screen.getByRole('button', { name: '近1年' }))
      await screen.findAllByText('一年窗口')
      fireEvent.click(screen.getByRole('button', { name: '近3月' }))
      await waitFor(() => expect(screen.queryAllByText('一年窗口')).toHaveLength(0))
      expect(apiGet.mock.calls.map(([url]) => new URL(url, 'http://localhost').searchParams.get('days')))
        .toEqual(['90', '365', '90'])
    },
  )

  it('payload 到了:.navchart-plot 出现,.chart-skel 消失', async () => {
    apiGet.mockResolvedValueOnce(samplePayload)
    const { container } = render(<NavChart code="000001" />)
    await waitFor(() => expect(container.querySelector('.navchart-plot')).toBeTruthy())
    expect(container.querySelector('.chart-skel')).toBeNull()
  })


  // 让每次切 days 都「图清掉 → skeleton → fetch → 再画」。修法:保留旧 payload,
  // 新数据来了再 setPayload 替换 —— skeleton 不出现,旧图无缝切到新图。
  it('切 days:新请求发出,旧 payload 保留 → 不显 skeleton(C6 核心)', async () => {
    apiGet.mockResolvedValueOnce(samplePayload)
    const { container } = render(<NavChart code="000001" />)
    await waitFor(() => expect(container.querySelector('.navchart-plot')).toBeTruthy())
    // 模拟用户点「近1月」按钮(setDays(30))
    apiGet.mockReturnValueOnce(new Promise(() => {})) // 新请求 pending
    fireEvent.click(screen.getByText('近1月'))
    // 新请求 days=30 发出
    expect(apiGet).toHaveBeenCalledTimes(2)
    expect(apiGet.mock.calls[1][0] as string).toContain('days=30')
    // 关键:旧 chart 仍渲染,skeleton 不闪现
    expect(container.querySelector('.chart-skel')).toBeNull()
    expect(container.querySelector('.navchart-plot')).toBeTruthy()
    expect(screen.getByRole('status').textContent).toContain('加载中')
    expect((screen.getByRole('button', { name: '近3月' }) as HTMLButtonElement).disabled).toBe(true)
    // 请求在途时其余区间也禁用，连续点击不会叠加请求。
    fireEvent.click(screen.getByRole('button', { name: '近1年' }))
    expect(apiGet).toHaveBeenCalledTimes(2)
  })

  it('切 days fetch 失败:提示重试并保留旧图', async () => {
    apiGet.mockResolvedValueOnce(samplePayload)
    const { container } = render(<NavChart code="000001" />)
    await waitFor(() => expect(container.querySelector('.navchart-plot')).toBeTruthy())
    apiGet.mockRejectedValueOnce(new Error('500'))
    fireEvent.click(screen.getByText('近1月'))
    expect(await screen.findByText(/净值数据加载失败/)).toBeTruthy()
    expect(container.querySelector('.navchart-plot')).toBeTruthy()
  })

  it('切 days 期间已有 err 状态:新 fetch 成功 → 清错 + 显新图(setErr(false) 不漏)', async () => {
    // 首次失败 → err
    apiGet.mockRejectedValueOnce(new Error('first fail'))
    const { container } = render(<NavChart code="000001" />)
    expect(await screen.findByText(/净值数据加载失败/)).toBeTruthy()
    // 切 days 触发新 fetch 成功
    apiGet.mockResolvedValueOnce(samplePayload)
    fireEvent.click(screen.getByText('近1月'))
    await waitFor(() => expect(container.querySelector('.navchart-plot')).toBeTruthy())
    expect(screen.queryByText(/净值数据加载失败/)).toBeNull()
  })

  it('显示后端复权收益、动态全收益基准与超额收益，不硬编码沪深300', async () => {
    apiGet.mockResolvedValueOnce(comparedPayload)
    render(<NavChart code="006165" />)
    expect((await screen.findAllByText('中证1000全收益指数')).length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('+3.00个百分点')).toBeTruthy()
    expect(screen.queryByText('沪深300')).toBeNull()
    expect(screen.queryByText(/含分红复权/)).toBeNull()
  })

  it('历史表使用后端复权日收益，分红日不再按单位净值伪造亏损', async () => {
    apiGet.mockResolvedValueOnce({
      ...samplePayload,
      nav_list: [
        { date: '2025-10-17', nav: 2.0234, daily_return_pct: null, return_pct: 0 },
        { date: '2025-10-20', nav: 1.9532, daily_return_pct: 0.830286, return_pct: 0.830286 },
      ],
    })
    render(<NavChart code="006165" showTable />)
    expect(await screen.findByText('日收益')).toBeTruthy()
    expect((await screen.findAllByText('+0.83%')).length).toBeGreaterThanOrEqual(1)
    expect(screen.queryByText('-3.47%')).toBeNull()
  })

  it('基金自身历史不完整且无基准时，不误称共同区间', async () => {
    apiGet.mockResolvedValueOnce({
      ...samplePayload,
      period_complete: false,
      summary: { ...samplePayload.summary, period_complete: false },
    })
    render(<NavChart code="006165" />)
    expect(await screen.findByText('历史不足，按可用区间展示')).toBeTruthy()
    expect(screen.queryByText('历史不足，按可用共同区间展示')).toBeNull()
  })

  it('基金与基准共同历史不完整时明确提示共同区间', async () => {
    apiGet.mockResolvedValueOnce({
      ...comparedPayload,
      period_complete: false,
      summary: { ...comparedPayload.summary, period_complete: false },
    })
    render(<NavChart code="006165" />)
    expect(await screen.findByText('历史不足，按可用共同区间展示')).toBeTruthy()
  })

  it('首次挂载与重挂载都接收未同步的旧图，并保留原窗口重试', async () => {
    apiGet.mockResolvedValue({ ...samplePayload, official_revision_matched: false })
    const first = render(<NavChart code="000001" officialNavRevision="2026-06-02:1.2" />)
    expect(await screen.findByText(/历史走势图待同步/)).toBeTruthy()
    expect(first.container.querySelector('.navchart-plot')).toBeTruthy()
    expect(apiGet).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('button', { name: '近1月' }))
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2))
    expect(apiGet.mock.calls[1][0]).toContain('days=30')
    expect(first.container.querySelector('.navchart-plot')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '重试当前窗口' }))
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(3))
    expect(apiGet.mock.calls[2][0]).toContain('days=30')
    first.unmount()

    const second = render(<NavChart code="000001" officialNavRevision="2026-06-02:1.2" />)
    expect(await screen.findByText(/历史走势图待同步/)).toBeTruthy()
    expect(second.container.querySelector('.navchart-plot')).toBeTruthy()
    expect(apiGet).toHaveBeenCalledTimes(4)
    fireEvent.click(screen.getByRole('button', { name: '重试当前窗口' }))
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(5))
    expect(apiGet.mock.calls[4][0]).toContain('days=90')
  })

  it('空历史保留所选窗口并提供重试，官净未同步的空序列保留旧图与自动重试', async () => {
    const timers = vi.spyOn(window, 'setTimeout')
    apiGet.mockResolvedValueOnce(samplePayload)
    const { container, rerender } = render(<NavChart code="000001" officialNavRevision="2026-06-01:1.1:4.76:1.2" />)
    await waitFor(() => expect(container.querySelector('.navchart-plot')).toBeTruthy())
    expect(apiGet.mock.calls[0][0]).toContain('official_ljjz=1.2')

    apiGet.mockResolvedValueOnce({ ...samplePayload, official_revision_matched: false })
    rerender(<NavChart code="000001" officialNavRevision="2026-06-01:1.2:5:1.3" />)
    expect(await screen.findByText(/历史走势图待同步/)).toBeTruthy()
    expect(container.querySelector('.navchart-plot')).toBeTruthy()
    expect(apiGet.mock.calls[1][0]).toContain('official_nav=1.2')

    apiGet.mockResolvedValueOnce({ ...samplePayload, nav_list: [], official_revision_matched: false })
    fireEvent.click(screen.getByRole('button', { name: '重试当前窗口' }))
    expect(await screen.findByText(/历史走势图待同步/)).toBeTruthy()
    expect(apiGet.mock.calls[2][0]).toContain('days=90')
    expect(container.querySelector('.navchart-plot')).toBeTruthy()
    // 自动重试计时器在 passive effect 里排，可能晚于文案出现；等第二次「待同步」重新排上再取。
    await waitFor(() => expect(timers.mock.calls.filter((call) => call[1] === 60_000).length).toBeGreaterThanOrEqual(2))
    const retryTimer = timers.mock.calls.filter((call) => call[1] === 60_000).at(-1)?.[0]
    expect(retryTimer).toBeTypeOf('function')

    apiGet.mockResolvedValueOnce({ ...samplePayload, official_revision_matched: true })
    act(() => { (retryTimer as () => void)() })
    await waitFor(() => expect(screen.queryByText(/历史走势图待同步/)).toBeNull())
    expect(apiGet).toHaveBeenCalledTimes(4)
  })

  it('首次挂载收到未同步的空序列时按不可用提示并保留自动重试', async () => {
    const timers = vi.spyOn(window, 'setTimeout')
    apiGet.mockResolvedValueOnce({ ...samplePayload, nav_list: [], official_revision_matched: false })
    const { container } = render(<NavChart code="000001" officialNavRevision="2026-06-02:1.2" />)
    expect(await screen.findByText(/历史净值暂不可用；稍后自动重试/)).toBeTruthy()
    expect(screen.queryByText(/官净已更新/)).toBeNull()
    expect(container.querySelector('.navchart-plot')).toBeNull()
    // 同上:计时器由 passive effect 排，React 让出时会晚于文案出现(Gate 负载下曾偶发失败)。
    await waitFor(() => expect(timers.mock.calls.some((call) => call[1] === 60_000)).toBe(true))
  })

  it('普通刷新失败回落缓存历史时显示提示，可见时再次重拉', async () => {
    apiGet.mockResolvedValueOnce({ ...samplePayload, history_refresh_failed: true })
    const { container } = render(<NavChart code="000001" />)
    expect(await screen.findByText('本次刷新失败，显示缓存历史')).toBeTruthy()
    expect(container.querySelector('.navchart-plot')).toBeTruthy()
    apiGet.mockResolvedValueOnce(samplePayload)
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    fireEvent(document, new Event('visibilitychange'))
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    fireEvent(document, new Event('visibilitychange'))
    await waitFor(() => expect(apiGet).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(screen.queryByText('本次刷新失败，显示缓存历史')).toBeNull())
  })

  it('触屏按下/移动查点，抬起后滑动不继续改十字线', async () => {
    let frame: FrameRequestCallback | null = null
    vi.stubGlobal('requestAnimationFrame', vi.fn((callback: FrameRequestCallback) => {
      frame = callback
      return 1
    }))
    vi.stubGlobal('cancelAnimationFrame', vi.fn())
    apiGet.mockResolvedValueOnce(samplePayload)
    const { container } = render(<NavChart code="000001" />)
    await waitFor(() => expect(container.querySelector('.navchart-plot')).toBeTruthy())
    const svg = container.querySelector('svg') as SVGSVGElement
    vi.spyOn(svg, 'getBoundingClientRect').mockReturnValue({
      left: 0, top: 0, right: 600, bottom: 150, width: 600, height: 150,
      x: 0, y: 0, toJSON: () => ({}),
    })
    fireEvent.pointerDown(svg, { pointerType: 'touch', clientX: 300 })
    act(() => { const callback = frame; frame = null; callback?.(0) })
    expect(screen.getByText('2026-05-15')).toBeTruthy()
    fireEvent.pointerMove(svg, { pointerType: 'touch', clientX: 590 })
    act(() => { const callback = frame; frame = null; callback?.(0) })
    expect(screen.getByText('2026-06-01')).toBeTruthy()
    fireEvent.pointerUp(svg, { pointerType: 'touch', clientX: 590 })
    fireEvent.pointerMove(svg, { pointerType: 'touch', clientX: 8 })
    expect(frame).toBeNull()
    expect(screen.getByText('2026-06-01')).toBeTruthy()
  })

  it('hover 使用预计算时间戳定位最近点，不在动画帧重复解析全量日期', async () => {
    let frame: FrameRequestCallback | null = null
    vi.stubGlobal('requestAnimationFrame', vi.fn((callback: FrameRequestCallback) => {
      frame = callback
      return 1
    }))
    vi.stubGlobal('cancelAnimationFrame', vi.fn())
    const utcSpy = vi.spyOn(Date, 'UTC')
    apiGet.mockResolvedValueOnce(comparedPayload)
    const { container } = render(<NavChart code="006165" />)
    await waitFor(() => expect(container.querySelector('.navchart-plot')).toBeTruthy())
    const svg = container.querySelector('svg') as SVGSVGElement
    vi.spyOn(svg, 'getBoundingClientRect').mockReturnValue({
      left: 0, top: 0, right: 600, bottom: 150, width: 600, height: 150,
      x: 0, y: 0, toJSON: () => ({}),
    })
    utcSpy.mockClear()

    fireEvent.pointerMove(svg, { pointerType: 'mouse', clientX: 300 })
    expect(frame).not.toBeNull()
    act(() => { frame?.(0) })

    expect(utcSpy).not.toHaveBeenCalled()
    expect(screen.getByText('2026-05-15')).toBeTruthy()
    expect(container.querySelector('.navchart-legend time')?.getAttribute('datetime')).toBe('2026-05-01')
    expect(container.querySelector('.lg-bench')?.parentElement?.textContent).toContain('0.00%')
  })
})

it('切换区间后重置旧图索引，键盘可逐日对照基金和基准', async () => {
  let finish!: (p: typeof comparedPayload) => void
  apiGet.mockResolvedValueOnce(comparedPayload).mockReturnValueOnce(new Promise(resolve => { finish = resolve }))
  render(<NavChart code="990001" />)
  const plot = await screen.findByRole('slider')
  fireEvent.keyDown(plot, { key: 'ArrowLeft' })
  expect(plot.getAttribute('aria-valuetext')).toContain('2026-05-15')
  expect(plot.getAttribute('aria-valuetext')).toContain('截至 2026-05-01')
  fireEvent.click(screen.getByText('近1月'))
  fireEvent.keyDown(plot, { key: 'End' })
  expect(plot.getAttribute('aria-valuenow')).toBe('2')
  await act(async () => { finish({ ...comparedPayload, nav_list: comparedPayload.nav_list.slice(1) }) })
  expect(plot.getAttribute('aria-valuenow')).toBe('1')
  expect(plot.getAttribute('aria-valuetext')).toContain('+10.00%')
  fireEvent.keyDown(plot, { key: 'Home' })
  expect(plot.getAttribute('aria-valuetext')).toContain('2026-05-15')
})

it('单独核实的正式业绩基准显示生效日及超额收益', async () => {
  apiGet.mockResolvedValue({
    ...comparedPayload, raw_nav_list: samplePayload.nav_list,
    benchmark: { ...comparedPayload.benchmark, effective_from: '2026-04-29' },
  })
  render(<NavChart code="968998" showTable />)
  expect(await screen.findByText(/人民币全收益业绩基准，自 2026-04-29 生效/)).toBeTruthy()
  expect(screen.getByText(/超额/)).toBeTruthy()
  expect(screen.queryByText(/原币价格走势/)).toBeNull()
})

it('互认整段有断点时独立绘制和填充，完整单价与分段收益共用日期，不比较短区间', async () => {
  const points = [
    ...samplePayload.nav_list,
    { date: '2026-06-02', nav: 1.04, daily_return_pct: null, return_pct: 0, segment_start: '2026-06-02' },
    { date: '2026-06-03', nav: 1.05, daily_return_pct: 0.96, return_pct: 0.96, segment_start: '2026-06-02' },
    { date: '2026-06-04', nav: 1.07, daily_return_pct: null, return_pct: null, segment_start: '2026-06-04' },
  ]
  apiGet.mockResolvedValue({
    ...comparedPayload, code: '968998', nav_list: points, raw_nav_list: points,
    date_range: '2026-05-01 ~ 2026-06-04', unverified_count: 2, period_complete: false,
  })
  const { container } = render(<NavChart code="968998" showTable />)
  expect(await screen.findByText(/2 个净值日的收益待核/)).toBeTruthy()
  expect(container.querySelectorAll('polyline')).toHaveLength(2)
  expect(container.querySelectorAll('polygon')).toHaveLength(2)
  expect(container.querySelector('.navchart-summary')).toBeNull()
  expect(screen.queryByText(/中证1000/)).toBeNull()
  const plot = screen.getByRole('slider')
  expect(plot.getAttribute('aria-valuetext')).toContain('该日收益待核')
  fireEvent.keyDown(plot, { key: 'ArrowLeft' })
  expect(plot.getAttribute('aria-valuetext')).toContain('本段自 2026-06-02')
  fireEvent.click(screen.getByRole('button', { name: '单位净值' }))
  expect(container.querySelectorAll('polyline')).toHaveLength(1)
  expect(screen.getByText('2026-06-02').closest('tr')?.lastChild?.textContent).toBe('—')
  expect(plot.getAttribute('aria-valuetext')).toContain('1.0700 元')
  fireEvent.click(screen.getByRole('button', { name: '含分红收益' }))
  expect(apiGet).toHaveBeenCalledTimes(1)
})

it.each([
  [0.004, '0.00个百分点', 'flat'], [-0.004, '0.00个百分点', 'flat'], [0.005, '+0.01个百分点', 'up'], [-0.005, '-0.01个百分点', 'down'],
])('区间摘要的差额 %s 按显示结果着色', async (gap, text, dir) => {
  for (const [label, summary] of [['超额', { excess_return_pp: gap }], ['与参照相差', { excess_return_pp: null, reference_difference_pp: gap }]] as const) {
    apiGet.mockResolvedValue({
      ...comparedPayload, raw_nav_list: samplePayload.nav_list, benchmark: { ...comparedPayload.benchmark, kind: label === '超额' ? undefined : 'price_reference' },
      summary: { ...comparedPayload.summary, ...summary },
    })
    render(<NavChart code="000001" showTable />)
    const box = await screen.findByLabelText('区间收益摘要')
    const value = Array.from(box.querySelectorAll('span')).find((el) => el.textContent?.startsWith(label))!.querySelector('b')!
    expect([value.textContent, value.className]).toEqual([text, dir])
    cleanup()
  }
})

it('互认价格参照只对照同日，悬停缺日时不拿前一日冒充', async () => {
  apiGet.mockResolvedValue({
    ...comparedPayload, raw_nav_list: samplePayload.nav_list,
    benchmark: { ...comparedPayload.benchmark, total_return: false, kind: 'price_reference', name: '示例指数' },
    summary: { ...comparedPayload.summary, excess_return_pp: null, reference_difference_pp: 3 },
  })
  render(<NavChart code="968998" showTable />)
  const plot = await screen.findByRole('slider')
  expect(screen.getByText(/与参照相差/)).toBeTruthy()
  expect(screen.queryByText(/超额/)).toBeNull()
  expect(screen.getByText(/原币价格走势/)).toBeTruthy()
  expect(plot.getAttribute('aria-label')).toContain('价格参照')
  fireEvent.keyDown(plot, { key: 'ArrowLeft' })
  expect(plot.getAttribute('aria-valuetext')).toContain('示例指数 —')
  expect(screen.queryByText(/截至 2026-05-01/)).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: '单位净值' }))
  expect(screen.queryByText(/示例指数/)).toBeNull()
  expect(screen.queryByText(/与参照相差/)).toBeNull()
})

it.each([1, 3])('月份补齐后新发现 %i 份年报，剩余总数未减少也继续核对', async reports => {
  const timers = vi.spyOn(window, 'setTimeout')
  try {
    const data = { ...samplePayload, raw_nav_list: samplePayload.nav_list }
    apiGet.mockResolvedValueOnce({ ...data, pending_batches: 1, pending_months: 1 })
      .mockResolvedValueOnce({ ...data, pending_batches: reports, pending_months: 0 })
      .mockResolvedValueOnce(data)
    render(<NavChart code="968998" />)
    await screen.findByText(/正在分批核对/)
    for (let i = 0; i < 2; i++) {
      const next = timers.mock.calls.filter(call => call[1] === 1500)[i]?.[0]
      expect(next).toBeTypeOf('function')
      await act(async () => { (next as () => void)() })
      expect(screen.queryByText(/暂未取得新数据/)).toBeNull()
    }
    expect(apiGet).toHaveBeenCalledTimes(3)
    expect(screen.queryByText(/正在分批核对/)).toBeNull()
  } finally {
    timers.mockRestore()
  }
})

it('补证没有进展时停止自动请求，允许手动重试', async () => {
  const timers = vi.spyOn(window, 'setTimeout')
  try {
    const data = { ...samplePayload, raw_nav_list: samplePayload.nav_list, pending_batches: 3, period_complete: false }
    apiGet.mockResolvedValue(data)
    render(<NavChart code="968998" />)
    await screen.findByText(/正在分批核对/)
    const next = timers.mock.calls.filter(call => call[1] === 1500).at(-1)?.[0]
    await act(async () => { (next as () => void)() })
    expect(screen.getByText(/暂未取得新数据/)).toBeTruthy()
    expect(timers.mock.calls.filter(call => call[1] === 1500)).toHaveLength(1)
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '重新核对历史' })) })
    expect(apiGet).toHaveBeenCalledTimes(3)
  } finally {
    timers.mockRestore()
  }
})

it('互认分批补证只在当前可见区间续取，完成后保留用户的单位净值选择', async () => {
  const timers = vi.spyOn(window, 'setTimeout')
  const data = { ...samplePayload, raw_nav_list: samplePayload.nav_list }
  apiGet.mockResolvedValueOnce({ ...data, pending_batches: 2 }).mockResolvedValueOnce(data)
  const { rerender } = render(<NavChart code="968998" />)
  await screen.findByText(/正在分批核对/)
  fireEvent.click(screen.getByRole('button', { name: '单位净值' }))
  const next = timers.mock.calls.filter(call => call[1] === 1500).at(-1)?.[0]
  await act(async () => { (next as () => void)() })
  expect(apiGet).toHaveBeenCalledTimes(2)
  expect(screen.queryByText(/正在分批核对/)).toBeNull()
  expect(screen.getByRole('button', { name: '单位净值' }).getAttribute('aria-pressed')).toBe('true')
  rerender(<NavChart code="968998" active={false} />)
  rerender(<NavChart code="968998" />)
  expect(apiGet).toHaveBeenCalledTimes(2)
  timers.mockRestore()
})

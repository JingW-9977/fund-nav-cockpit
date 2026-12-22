/** @vitest-environment jsdom */
// v1.6.13:刷新按钮倒计时环 + 可见状态。
// v1.6.45:自动刷新常开(盘中 5s / 盘后 5m),瞬态反馈(刷新中/已更新)只对手动点击展示,
// 后台 tick 静默;「缓存」不再单列文字(收进状态点 + tooltip)。
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import RefreshButton from './RefreshButton'

const base = { cached: false, elapsed: 18, lastFetched: new Date(), error: null as string | null, onReload: () => {} }

describe('RefreshButton 倒计时环', () => {
  beforeEach(() => vi.useFakeTimers())
  afterEach(() => { vi.useRealTimers(); cleanup() })

  it('自动刷新常开 → 渲染进度环(后台 loading 也不收环)', () => {
    const { container, rerender } = render(<RefreshButton {...base} loading={false} refreshSec={5} nextRefreshAt={Date.now() + 5000} />)
    expect(container.querySelector('.fc-refresh-ring')).not.toBeNull()
    // 后台自动刷新(未点击)进行中:环保留,无瞬态文字
    rerender(<RefreshButton {...base} loading={true} refreshSec={5} nextRefreshAt={Date.now() + 5000} />)
    expect(container.querySelector('.fc-refresh-ring')).not.toBeNull()
  })

  it('nextRefreshAt 缺失(冷启动)→ 无环', () => {
    const { container } = render(<RefreshButton {...base} loading={false} refreshSec={300} nextRefreshAt={null} />)
    expect(container.querySelector('.fc-refresh-ring')).toBeNull()
  })

  it('剩余时间减少 → 环 dashoffset 增大(逆向消减)', () => {
    const { container } = render(<RefreshButton {...base} loading={false} refreshSec={30} nextRefreshAt={Date.now() + 30000} />)
    const arc = () => container.querySelector('.fc-refresh-ring-arc') as SVGCircleElement
    const off0 = parseFloat(arc().style.strokeDashoffset)
    act(() => { vi.advanceTimersByTime(10000) })
    expect(parseFloat(arc().style.strokeDashoffset)).toBeGreaterThan(off0)
  })

  it('tooltip 透出自动间隔:5s → 「自动 5秒」,300s → 「自动 5分钟」', () => {
    const { rerender } = render(<RefreshButton {...base} loading={false} refreshSec={5} nextRefreshAt={Date.now() + 5000} />)
    expect(screen.getByRole('button').getAttribute('title')).toMatch(/自动 5秒/)
    rerender(<RefreshButton {...base} loading={false} refreshSec={300} nextRefreshAt={Date.now() + 300000} />)
    expect(screen.getByRole('button').getAttribute('title')).toMatch(/自动 5分钟/)
  })
})

describe('RefreshButton 手动 vs 后台自动(v1.6.45)', () => {
  beforeEach(() => vi.useFakeTimers())
  afterEach(() => { vi.useRealTimers(); cleanup() })

  it('后台更新中的缓存响应不报已更新；失败保留上次数据提示', () => {
    const props = { ...base, refreshSec: 2, nextRefreshAt: null }
    const { rerender } = render(<RefreshButton {...props} loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} loading={true} />)
    rerender(<RefreshButton {...props} loading={false} refreshState="refreshing" />)
    expect(screen.getByText('后台更新中')).toBeTruthy()
    expect(screen.queryByText(/已更新/)).toBeNull()
    rerender(<RefreshButton {...props} loading={false} refreshState="error" />)
    expect(screen.getByText('失败')).toBeTruthy()
    expect(screen.getByRole('button').getAttribute('title')).toContain('展示上次数据')
  })

  it('D11:手动请求落在后台重算中 → 先「后台更新中」,本轮发布后补「已更新」,3s 后消失', () => {
    const props = { ...base, refreshSec: 2, nextRefreshAt: null }
    const { rerender } = render(<RefreshButton {...props} dataVersion="before" loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} dataVersion="before" loading={true} />)
    rerender(<RefreshButton {...props} dataVersion="before" loading={false} refreshState="refreshing" />)
    expect(screen.getByText('后台更新中')).toBeTruthy()
    // 后台轮询仍在重算:继续挂起
    rerender(<RefreshButton {...props} dataVersion="before" loading={true} refreshState="refreshing" />)
    rerender(<RefreshButton {...props} dataVersion="before" loading={false} refreshState="refreshing" />)
    expect(screen.queryByText(/已更新|数据未变/)).toBeNull()
    // 本轮重算发布:轮询请求在途时不抢先下结论,落地拿到 fresh 才补
    rerender(<RefreshButton {...props} dataVersion="before" loading={true} refreshState="refreshing" />)
    rerender(<RefreshButton {...props} dataVersion="after" loading={false} refreshState="fresh" lastFetched={new Date('2026-10-13T12:43:18+08:00')} />)
    expect(screen.getByText('已更新 · 截至 12:43:18')).toBeTruthy()
    act(() => { vi.advanceTimersByTime(3100) })
    expect(screen.queryByText(/已更新/)).toBeNull()
  })

  it('D11:重算发布但数据版本未变 → 补「数据未变」(compact 不带时间)', () => {
    const props = { ...base, compact: true, dataVersion: 'same', refreshSec: 2, nextRefreshAt: null }
    const { rerender } = render(<RefreshButton {...props} loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} loading={true} />)
    rerender(<RefreshButton {...props} loading={false} refreshState="refreshing" />)
    rerender(<RefreshButton {...props} loading={false} refreshState="fresh" />)
    expect(screen.getByText('数据未变')).toBeTruthy()
  })

  it('D11:挂起期间失败 → 只留「失败」,之后恢复 fresh 也不补结论', () => {
    const props = { ...base, dataVersion: 'before', refreshSec: 2, nextRefreshAt: null }
    const { rerender } = render(<RefreshButton {...props} loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} loading={true} />)
    rerender(<RefreshButton {...props} loading={false} refreshState="refreshing" />)
    rerender(<RefreshButton {...props} loading={false} refreshState="error" />)
    expect(screen.getByText('失败')).toBeTruthy()
    rerender(<RefreshButton {...props} dataVersion="after" loading={false} refreshState="fresh" />)
    expect(screen.queryByText(/已更新|数据未变/)).toBeNull()
  })

  it('D11:挂起超过 60s 仍未发布 → 放弃,之后 fresh 不补结论', () => {
    const props = { ...base, dataVersion: 'before', refreshSec: 2, nextRefreshAt: null }
    const { rerender } = render(<RefreshButton {...props} loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} loading={true} />)
    rerender(<RefreshButton {...props} loading={false} refreshState="refreshing" />)
    act(() => { vi.advanceTimersByTime(60_001) })
    rerender(<RefreshButton {...props} dataVersion="after" loading={false} refreshState="fresh" />)
    expect(screen.queryByText(/已更新|数据未变/)).toBeNull()
  })

  it('D11:没点过按钮,后台从重算到发布不出结论', () => {
    const props = { ...base, dataVersion: 'before', refreshSec: 2, nextRefreshAt: null }
    const { rerender } = render(<RefreshButton {...props} loading={false} refreshState="refreshing" />)
    rerender(<RefreshButton {...props} loading={true} refreshState="refreshing" />)
    rerender(<RefreshButton {...props} dataVersion="after" loading={false} refreshState="fresh" />)
    expect(screen.queryByText(/已更新|数据未变/)).toBeNull()
  })

  it('D11:挂起期间再次点击 → 以新点击为准,新请求直接拿到 fresh 即给结论', () => {
    const props = { ...base, refreshSec: 2, nextRefreshAt: null }
    const { rerender } = render(<RefreshButton {...props} dataVersion="v1" loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} dataVersion="v1" loading={true} />)
    rerender(<RefreshButton {...props} dataVersion="v1" loading={false} refreshState="refreshing" />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} dataVersion="v1" loading={true} refreshState="refreshing" />)
    rerender(<RefreshButton {...props} dataVersion="v1" loading={false} refreshState="fresh" />)
    expect(screen.getByText(/数据未变 · 截至/)).toBeTruthy()
  })

  it('后台自动刷新(未点击)loading → 不显「刷新中」、不 disabled、不 aria-busy', () => {
    render(<RefreshButton {...base} loading={true} refreshSec={5} nextRefreshAt={Date.now() + 5000} />)
    const btn = screen.getByRole('button') as HTMLButtonElement
    expect(screen.queryByText('刷新中')).toBeNull()
    expect(btn.disabled).toBe(false)
    expect(btn.getAttribute('aria-busy')).toBe('false')
  })

  it('手动点击 → 刷新中 + aria-busy + disabled;完成 → 「已更新」3s 后消失', () => {
    const props = { ...base, dataVersion: 'before', refreshSec: 5, nextRefreshAt: Date.now() + 5000 }
    const { rerender } = render(<RefreshButton {...props} loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} loading={true} />)
    const btn = screen.getByRole('button') as HTMLButtonElement
    expect(screen.getByText('刷新中')).toBeTruthy()
    expect(btn.getAttribute('aria-busy')).toBe('true')
    expect(btn.disabled).toBe(true)
    rerender(<RefreshButton {...props} dataVersion="after" loading={false} lastFetched={new Date('2026-06-10T14:28:31+08:00')} />)
    expect(screen.getByText('已更新 · 截至 14:28:31')).toBeTruthy()
    act(() => { vi.advanceTimersByTime(3100) })
    expect(screen.queryByText(/已更新/)).toBeNull()
  })

  it('请求成功但数据版本未变，如实标数据未变', () => {
    const props = { ...base, dataVersion: 'same', refreshSec: 5, nextRefreshAt: null }
    const { rerender } = render(<RefreshButton {...props} loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} loading={true} />)
    rerender(<RefreshButton {...props} loading={false} />)
    expect(screen.getByText(/数据未变 · 截至/)).toBeTruthy()
  })

  it('compact(手机顶栏):结果只给结论「已更新 / 数据未变」,不带时间戳', () => {
    const props = { ...base, compact: true, dataVersion: 'before', refreshSec: 5, nextRefreshAt: Date.now() + 5000 }
    const { rerender } = render(<RefreshButton {...props} loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} loading={true} />)
    rerender(<RefreshButton {...props} dataVersion="after" loading={false} lastFetched={new Date('2026-06-10T14:28:31+08:00')} />)
    expect(screen.getByText('已更新')).toBeTruthy()
    expect(screen.queryByText(/截至/)).toBeNull()
    fireEvent.click(screen.getByRole('button'))
    rerender(<RefreshButton {...props} dataVersion="after" loading={true} />)
    rerender(<RefreshButton {...props} dataVersion="after" loading={false} />)
    expect(screen.getByText('数据未变')).toBeTruthy()
  })

  it('页面隐藏暂停进度环计时，回来按当前时间恢复', () => {
    const previous = Object.getOwnPropertyDescriptor(document, 'hidden')
    const { container } = render(<RefreshButton {...base} loading={false} refreshSec={30} nextRefreshAt={Date.now() + 30_000} />)
    expect(container.querySelector('.fc-refresh-ring')).toBeTruthy()
    Object.defineProperty(document, 'hidden', { configurable: true, value: true })
    fireEvent(document, new Event('visibilitychange'))
    expect(container.querySelector('.fc-refresh-ring')).toBeNull()
    act(() => { vi.advanceTimersByTime(10_000) })
    Object.defineProperty(document, 'hidden', { configurable: true, value: false })
    fireEvent(document, new Event('visibilitychange'))
    expect(container.querySelector('.fc-refresh-ring')).toBeTruthy()
    if (previous) Object.defineProperty(document, 'hidden', previous)
    else delete (document as { hidden?: boolean }).hidden
  })

  it('点击当拍(loading 还没抬起)不误报「已更新」', () => {
    const props = { ...base, refreshSec: 5, nextRefreshAt: Date.now() + 5000 }
    const { rerender } = render(<RefreshButton {...props} loading={false} />)
    fireEvent.click(screen.getByRole('button'))
    // loading 尚未翻 true 的间隙拍:不该出现任何完成态
    rerender(<RefreshButton {...props} loading={false} />)
    expect(screen.queryByText(/已更新/)).toBeNull()
  })

  it('error → 「失败」+ 按钮 is-error + 无环 + 重试 aria-label(自动/手动都显示)', () => {
    const { container } = render(<RefreshButton {...base} loading={false} error="网络错误" refreshSec={5} nextRefreshAt={Date.now() + 5000} />)
    expect(screen.getByText('失败')).toBeTruthy()
    expect(container.querySelector('.fc-refresh.is-error')).not.toBeNull()
    expect(container.querySelector('.fc-refresh-ring')).toBeNull()
    expect(screen.getByRole('button').getAttribute('aria-label')).toMatch(/重试/)
  })

  it('cached → 不再单列「缓存」文字,状态点带 is-cache(tooltip 仍有缓存字样)', () => {
    const { container } = render(<RefreshButton {...base} cached={true} loading={false} refreshSec={5} nextRefreshAt={Date.now() + 5000} />)
    expect(screen.queryByText('缓存')).toBeNull()
    expect(container.querySelector('.live-dot.is-cache')).not.toBeNull()
    expect(screen.getByRole('button').getAttribute('title')).toMatch(/缓存/)
  })

  it('实时稳态 → 不加状态文字', () => {
    const { container } = render(<RefreshButton {...base} cached={false} loading={false} refreshSec={5} nextRefreshAt={Date.now() + 5000} />)
    expect(container.querySelector('.fc-refresh-status')?.textContent).toBe('')
  })

  it('发布层只挂根元素 data-refresh-layer,无值不加属性,也不新增可见文字', () => {
    const props = { ...base, loading: false, refreshSec: 5, nextRefreshAt: Date.now() + 5000 }
    const { container, rerender } = render(<RefreshButton {...props} />)
    const wrap = () => container.querySelector('.fc-refresh-wrap') as HTMLElement
    expect(wrap().hasAttribute('data-refresh-layer')).toBe(false)
    rerender(<RefreshButton {...props} refreshLayer="funds_event" />)
    expect(wrap().getAttribute('data-refresh-layer')).toBe('funds_event')
    expect(container.querySelector('.fc-refresh-status')?.textContent).toBe('')
    rerender(<RefreshButton {...props} refreshLayer={null} />)
    expect(wrap().hasAttribute('data-refresh-layer')).toBe(false)
  })
})

describe('v1.15.3 完整重建失败与行情时间分开写', () => {
  afterEach(() => cleanup())
  it('error 状态的提示带上上次完整重建时间', () => {
    const rebuiltAt = new Date('2026-11-13T09:30:05+08:00')
    render(<RefreshButton {...base} loading={false} refreshSec={5} nextRefreshAt={null} refreshState="error" rebuiltAt={rebuiltAt} />)
    expect(screen.getByRole('button').getAttribute('title')).toContain('完整重建失败，展示上次数据(上次完整重建 09:30:05，行情另行更新)')
  })
})

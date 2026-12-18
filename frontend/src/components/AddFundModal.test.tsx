/** @vitest-environment jsdom */
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import AddFundModal from './AddFundModal'

const apiGet = vi.fn()
vi.mock('../api/client', () => ({
  api: { get: (...args: unknown[]) => apiGet(...args) },
  ApiError: class extends Error { status = 500 },
}))

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
  apiGet.mockReset()
})
afterEach(() => { cleanup(); vi.useRealTimers() })

const noStatus = () => null

function renderModal(props: Partial<React.ComponentProps<typeof AddFundModal>> = {}) {
  const onAddWatch = vi.fn()
  const onAddHold = vi.fn()
  const onShowTracked = vi.fn()
  render(
    <AddFundModal onClose={() => {}} status={noStatus} defaultAddKind="watch"
      onAddWatch={onAddWatch} onAddHold={onAddHold} onShowTracked={onShowTracked} {...props} />,
  )
  return { onAddWatch, onAddHold, onShowTracked }
}

async function search(keyword: string) {
  fireEvent.change(screen.getByLabelText('搜索基金'), { target: { value: keyword } })
  await act(async () => { vi.advanceTimersByTime(300); await Promise.resolve() })
}

describe('AddFundModal 搜索结果直接加入', () => {
  it('结果行「加自选 / 加持仓」把基金交给父级,不再经过确认导入', async () => {
    apiGet.mockResolvedValue({ results: [{ code: '000001', name: '华夏成长', category: '混合型-偏股' }] })
    const { onAddWatch, onAddHold } = renderModal()
    await search('华夏')
    expect(screen.getByText('000001 · 混合型-偏股')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '加自选 华夏成长' }))
    expect(onAddWatch).toHaveBeenCalledWith({ code: '000001', name: '华夏成长', category: '混合型-偏股' })
    fireEvent.click(screen.getByRole('button', { name: '加持仓 华夏成长' }))
    expect(onAddHold).toHaveBeenCalledWith({ code: '000001', name: '华夏成长', category: '混合型-偏股' })
  })

  it('默认加入方式按钮高亮;正在加入时两个按钮都禁用', async () => {
    apiGet.mockResolvedValue({ results: [{ code: '000001', name: '华夏成长' }] })
    renderModal({ defaultAddKind: 'hold', busyCodes: new Set(['000001']) })
    await search('华夏')
    const hold = screen.getByRole('button', { name: '加持仓 华夏成长' }) as HTMLButtonElement
    const watch = screen.getByRole('button', { name: '加自选 华夏成长' }) as HTMLButtonElement
    expect(hold.className).toContain('btn-primary')
    expect(watch.className).not.toContain('btn-primary')
    expect(hold.disabled && watch.disabled).toBe(true)
  })

  it('已在列表的结果只标状态并可查看,刚加入的不给查看', async () => {
    apiGet.mockResolvedValue({ results: [{ code: '000001', name: '华夏成长' }, { code: '000002', name: '招商白酒' }] })
    const status = (code: string) => (code === '000001' ? 'held' as const : code === '000002' ? 'watch' as const : null)
    const { onShowTracked } = renderModal({ status, pendingCodes: new Set(['000002']) })
    await search('基金')
    expect(screen.queryByRole('button', { name: '加自选 华夏成长' })).toBeNull()
    expect(screen.queryByRole('button', { name: '加持仓 招商白酒' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '查看 华夏成长' }))
    expect(onShowTracked).toHaveBeenCalledWith('held', '000001')
    expect(screen.getByText('已自选 · 刚加入')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '查看 招商白酒' })).toBeNull()
  })

  it('旧搜索响应晚到时不会覆盖新关键字结果', async () => {
    let resolveOld!: (v: unknown) => void
    let resolveNew!: (v: unknown) => void
    apiGet
      .mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve }))
      .mockReturnValueOnce(new Promise((resolve) => { resolveNew = resolve }))
    renderModal()
    const input = screen.getByLabelText('搜索基金')

    fireEvent.change(input, { target: { value: '旧关键字' } })
    await act(async () => { vi.advanceTimersByTime(300) })
    fireEvent.change(input, { target: { value: '新关键字' } })
    await act(async () => { vi.advanceTimersByTime(300) })
    await act(async () => { resolveNew({ results: [{ code: '000002', name: '新结果' }] }); await Promise.resolve() })
    expect(screen.getByText('新结果')).toBeTruthy()

    await act(async () => { resolveOld({ results: [{ code: '000001', name: '旧结果' }] }); await Promise.resolve() })
    expect(screen.queryByText('旧结果')).toBeNull()
    expect(screen.getByText('新结果')).toBeTruthy()
  })
})

describe('AddFundModal 按代码添加兜底', () => {
  it('带入 6 位代码时展开兜底区并预填代码 / 名称', () => {
    apiGet.mockResolvedValue({ results: [] })
    const { onAddHold } = renderModal({ initialKeyword: '000001 华夏成长' })
    expect((screen.getByLabelText('代码') as HTMLInputElement).value).toBe('000001')
    expect((screen.getByLabelText('名称(可选)') as HTMLInputElement).value).toBe('华夏成长')
    fireEvent.click(screen.getByRole('button', { name: '加持仓' }))
    expect(onAddHold).toHaveBeenCalledWith({ code: '000001', name: '华夏成长', category: '' })
  })

  it('代码须为 6 位数字,已在列表的代码不重复添加', () => {
    const status = (code: string) => (code === '000001' ? 'watch' as const : null)
    const { onAddWatch } = renderModal({ status })
    fireEvent.click(screen.getByText('搜不到？按代码添加'))
    fireEvent.change(screen.getByLabelText('代码'), { target: { value: '123' } })
    fireEvent.click(screen.getByRole('button', { name: '加自选' }))
    expect(screen.getByText('基金代码为 6 位数字')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('代码'), { target: { value: '000001' } })
    fireEvent.click(screen.getByRole('button', { name: '加自选' }))
    expect(screen.getByText('000001 已在列表中')).toBeTruthy()
    expect(onAddWatch).not.toHaveBeenCalled()
  })
})

it('互认目录加载下一页，切换搜索词丢弃迟到的分页响应', async () => {
  apiGet.mockResolvedValueOnce({ results: [{ code: '968998', name: '示例一' }], total: 3 })
  apiGet.mockResolvedValueOnce({ results: [{ code: '968997', name: '示例二' }], total: 3 })
  const { onAddHold } = renderModal()
  await search('香港互认')
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /加载更多互认基金/ })) })
  expect(apiGet).toHaveBeenLastCalledWith(expect.stringContaining('offset=1'))
  fireEvent.click(screen.getByRole('button', { name: '加持仓 示例二' }))
  expect(onAddHold).toHaveBeenCalledWith(expect.objectContaining({ code: '968997' }))
  let resolvePage!: (value: unknown) => void
  apiGet.mockReturnValueOnce(new Promise((resolve) => { resolvePage = resolve }))
  fireEvent.click(screen.getByRole('button', { name: /加载更多互认基金/ }))
  apiGet.mockResolvedValueOnce({ results: [{ code: '000001', name: '示例普通' }] })
  await search('普通')
  await act(async () => resolvePage({ results: [{ code: '968996', name: '示例三' }], total: 3 }))
  expect(screen.queryByText('示例三')).toBeNull()
  expect(screen.getByText('示例普通')).toBeTruthy()
})

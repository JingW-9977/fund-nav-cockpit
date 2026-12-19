/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import FundMetaModal from './FundMetaModal'

const apiGet = vi.fn()
const apiPut = vi.fn()
vi.mock('../api/client', () => ({
  api: {
    get: (...args: unknown[]) => apiGet(...args),
    put: (...args: unknown[]) => apiPut(...args),
  },
  ApiError: class extends Error { status = 500 },
}))

beforeEach(() => {
  apiGet.mockReset()
  apiPut.mockReset()
  apiPut.mockResolvedValue({})
})
afterEach(cleanup)

it('未核过渠道的旧互认计划仅保留或关闭', async () => {
  const dca = { amount: '12', freq: 'daily' }
  apiGet.mockResolvedValueOnce({ fund: { dca } })
  render(<FundMetaModal code="968998" name="示例分派" onClose={() => {}} onSaved={() => {}} />)
  const checkbox = await screen.findByRole('checkbox', { name: /保留原定投计划/ })
  expect(screen.queryByLabelText(/频率/)).toBeNull()
  expect(screen.queryByLabelText(/金额/)).toBeNull()
  fireEvent.click(checkbox)
  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  expect(apiPut).toHaveBeenCalledWith('/api/funds/968998', { dca: {}, expected_dca: dca })
})

it('互认定投保留小数费率，未填写时提示核对', async () => {
  apiGet.mockResolvedValueOnce({ fund: {} })
  render(<FundMetaModal code="968998" name="示例分派" onClose={() => {}} onSaved={() => {}} />)
  fireEvent.click(await screen.findByRole('checkbox', { name: '定投计划' }))
  fireEvent.change(screen.getByLabelText('金额(元)'), { target: { value: '100' } })
  fireEvent.change(screen.getByLabelText('频率'), { target: { value: 'daily' } })
  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  expect(screen.getByText(/互认定投按渠道填写/)).toBeTruthy()
  expect(apiPut).not.toHaveBeenCalled()
  fireEvent.change(screen.getByLabelText('定投申购费率'), { target: { value: '0.003' } })
  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  expect(apiPut).toHaveBeenCalledWith('/api/funds/968998', {
    dca: { amount: '100', freq: 'daily', fee_rate: '0.003' }, expected_dca: {},
  })
})

describe('FundMetaModal 读取失败保护', () => {
  it('GET 失败时不渲染空表单、禁用保存并可重试', async () => {
    apiGet.mockRejectedValueOnce(new Error('network down'))
    apiGet.mockResolvedValueOnce({
      fund: {
        user_tags: ['核心'], group: '长期', market_group: '海外', market_group_auto: 'A股',
        dca: { amount: '500.00', freq: 'monthly', day: 8 }, dca_last: '2026-07-01',
      },
    })
    render(<FundMetaModal code="000001" name="华夏成长" groups={['长期']} onClose={() => {}} onSaved={() => {}} />)

    expect(await screen.findByText(/已禁止保存/)).toBeTruthy()
    const save = screen.getByRole('button', { name: '保存' }) as HTMLButtonElement
    expect(save.disabled).toBe(true)
    expect(screen.queryByLabelText(/标签/)).toBeNull()
    fireEvent.click(save)
    expect(apiPut).not.toHaveBeenCalled()

    fireEvent.click(screen.getByRole('button', { name: '重试' }))
    expect(await screen.findByDisplayValue('核心')).toBeTruthy()
    expect((screen.getByRole('button', { name: '保存' }) as HTMLButtonElement).disabled).toBe(false)
    expect(apiGet).toHaveBeenCalledTimes(2)
  })
})

it('只改分组不回写其他字段，特别是空定投', async () => {
  apiGet.mockResolvedValue({ fund: { group: '旧分组', user_tags: ['模拟'] } })
  render(<FundMetaModal code="990001" name="模拟基金" onClose={vi.fn()} onSaved={vi.fn()} />)
  fireEvent.change(await screen.findByDisplayValue('旧分组'), { target: { value: '长期' } })
  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  expect(apiPut).toHaveBeenCalledWith('/api/funds/990001', { group: '长期' })
})

it('明确关闭定投时携带原计划，供服务端核对', async () => {
  const dca = { freq: 'monthly', amount: '123.00', day: 12 }
  apiGet.mockResolvedValue({ fund: { dca } })
  render(<FundMetaModal code="990001" name="模拟基金" onClose={vi.fn()} onSaved={vi.fn()} />)
  fireEvent.click(await screen.findByRole('checkbox'))
  fireEvent.click(screen.getByRole('button', { name: '保存' }))
  expect(apiPut).toHaveBeenCalledWith('/api/funds/990001', { dca: {}, expected_dca: dca })
})

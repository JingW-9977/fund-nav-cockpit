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

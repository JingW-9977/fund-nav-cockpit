/** @vitest-environment jsdom */
// 互认登记支持外盘、境内指数和含息均值。
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { AuthProvider } from '../AuthContext'
import { api } from '../../api/client'
import AnchorEditControl from './AnchorEditControl'

vi.mock('../../api/client', () => ({
  api: { put: vi.fn(), get: vi.fn() },
  ApiError: class extends Error { status = 500 },
}))
vi.mock('../../api/authRole', () => ({
  fetchAuthStatus: () => Promise.resolve({ logged_in: true, user: 'admin', role: 'admin' }),
}))

afterEach(() => cleanup())

describe('AnchorEditControl 互认份额示例', () => {
  it('互认份额选择人民币参照或均值时不再叠加汇率', async () => {
    render(<AuthProvider><AnchorEditControl code="968998" currentAnchor="" /></AuthProvider>)
    fireEvent.click(await screen.findByText('改锚'))
    const input = screen.getByLabelText('手动锚代码') as HTMLInputElement
    expect(input.placeholder).toContain('sh000300')
    expect(screen.getByLabelText('份额对冲方式')).toBeTruthy()
    fireEvent.change(input, { target: { value: 'sh000300' } })
    expect(screen.queryByLabelText('份额对冲方式')).toBeNull()
    fireEvent.change(screen.getByLabelText('估值方法'), { target: { value: 'mean' } })
    expect(screen.queryByLabelText('手动锚代码')).toBeNull()
    fireEvent.click(screen.getByText('确定'))
    expect(screen.getByText(/未设置 → 近五期均值/)).toBeTruthy()
  })

  it('业绩基准独立确认并带上原版本，不改估值锚', async () => {
    vi.mocked(api.get).mockResolvedValue({ fund: { mutual_benchmark: {
      price_anchor: '', total_code: '', effective_from: '', revision: '',
    } } })
    vi.mocked(api.put).mockClear()
    render(<AuthProvider><AnchorEditControl code="968998" currentAnchor="usNDX" /></AuthProvider>)
    fireEvent.click(await screen.findByText('核对业绩基准'))
    fireEvent.change(await screen.findByLabelText(/对应价格指数/), { target: { value: 'sh000300' } })
    fireEvent.change(screen.getByLabelText('中证人民币全收益代码'), { target: { value: 'H00300' } })
    fireEvent.change(screen.getByLabelText('文件载明的生效日'), { target: { value: '2025-01-06' } })
    fireEvent.click(screen.getByText('核对变更'))
    expect(api.put).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText(/已按份额文件核实/))
    expect(api.put).toHaveBeenCalledWith('/api/funds/968998', { mutual_benchmark: {
      price_anchor: 'sh000300', total_code: 'H00300', effective_from: '2025-01-06', expected: '', confirmed: true,
    } })
    expect(await screen.findByText('改锚')).toBeTruthy()
  })

  it('普通基金示例不变', async () => {
    render(<AuthProvider><AnchorEditControl code="990001" currentAnchor="sh000300" /></AuthProvider>)
    fireEvent.click(await screen.findByText('改锚'))
    expect((screen.getByLabelText('手动锚代码') as HTMLInputElement).placeholder).toBe('如 sh000300')
  })
})

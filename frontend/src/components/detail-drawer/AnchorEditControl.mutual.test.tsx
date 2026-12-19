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
    const price = await screen.findByLabelText(/对应价格指数/)
    const total = screen.getByLabelText('中证人民币全收益代码')
    const since = screen.getByLabelText('文件载明的生效日')
    const next = screen.getByText('核对变更') as HTMLButtonElement
    fireEvent.change(price, { target: { value: 'HK000300' } })
    fireEvent.change(total, { target: { value: 'h00300' } })
    fireEvent.change(since, { target: { value: '2025-01-06' } })
    expect(next.disabled).toBe(true)
    expect(screen.getByRole('alert').textContent).toContain('六位数字')
    fireEvent.change(price, { target: { value: ' SH000300 ' } })
    fireEvent.change(total, { target: { value: 'h0030!' } })
    expect(next.disabled).toBe(true)
    expect(screen.getByRole('alert').textContent).toContain('英文字母或数字')
    fireEvent.change(total, { target: { value: 'h00300 ' } })
    for (const value of ['1999-12-31', '2099-12-31']) {
      fireEvent.change(since, { target: { value } })
      expect(next.disabled).toBe(true)
      expect(screen.getByRole('alert').textContent).toContain('北京时间今天')
    }
    fireEvent.change(since, { target: { value: '2025-01-06' } })
    fireEvent.click(next)
    expect(screen.getByText(/sh000300 · H00300 · 2025-01-06/)).toBeTruthy()
    expect(api.put).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText(/已按份额文件核实/))
    expect(api.put).toHaveBeenCalledWith('/api/funds/968998', { mutual_benchmark: {
      price_anchor: 'sh000300', total_code: 'H00300', effective_from: '2025-01-06', expected: '', confirmed: true,
    } })
    expect(await screen.findByText('改锚')).toBeTruthy()
  })

  it.each([false, true])('重新登记带回对冲与候选类别，只有主动选待核才清空 %s', async (clear) => {
    vi.mocked(api.put).mockClear()
    render(<AuthProvider><AnchorEditControl code="968998" currentAnchor="usNDX"
      mutualProfile={{ anchor: 'usNDX', fx_hedged: false, family: 'tracking' }} /></AuthProvider>)
    fireEvent.click(await screen.findByText('改锚'))
    const field = screen.getByLabelText('核实的候选类别') as HTMLSelectElement
    expect(field.value).toBe('tracking')
    expect((screen.getByLabelText('份额对冲方式') as HTMLSelectElement).value).toBe('unhedged')
    if (clear) fireEvent.change(field, { target: { value: '' } })
    fireEvent.click(screen.getByText('确定'))
    fireEvent.click(screen.getByText('确认应用到所有账户'))
    expect(api.put).toHaveBeenCalledWith('/api/funds/968998', {
      anchor: 'usNDX', anchor_fx_hedge: 'unhedged', ...(clear ? { anchor_family: null } : {}),
    })
    expect(await screen.findByText('改锚')).toBeTruthy()
  })

  it.each([false, true])('策略未就绪时明确区分沿用原类别和主动清空 %s', async (clear) => {
    vi.mocked(api.put).mockClear()
    render(<AuthProvider><AnchorEditControl code="968998" currentAnchor="" mutualProfile={{ currency: 'CNY' }} /></AuthProvider>)
    fireEvent.click(await screen.findByText('改锚'))
    const field = screen.getByLabelText('核实的候选类别') as HTMLSelectElement
    expect(field.selectedOptions[0].textContent).toContain('沿用兼容')
    fireEvent.change(screen.getByLabelText('手动锚代码'), { target: { value: 'sh000300' } })
    if (clear) fireEvent.change(field, { target: { value: '' } })
    fireEvent.click(screen.getByText('确定'))
    expect(screen.getByText(clear ? /将清空已登记/ : /沿用已登记且/)).toBeTruthy()
    fireEvent.click(screen.getByText('确认应用到所有账户'))
    expect(api.put).toHaveBeenCalledWith('/api/funds/968998', {
      anchor: 'sh000300', ...(clear ? { anchor_family: null } : {}),
    })
    expect(await screen.findByText('改锚')).toBeTruthy()
  })

  it('撤销已有基准只提交旧版本与清空字段，无效草稿不影响撤销', async () => {
    const revision = 'a'.repeat(32)
    vi.mocked(api.get).mockResolvedValue({ fund: { mutual_benchmark: {
      price_anchor: 'sh000300', total_code: 'H00300', effective_from: '2025-01-06', revision,
    } } })
    vi.mocked(api.put).mockClear()
    render(<AuthProvider><AnchorEditControl code="968998" currentAnchor="usNDX" /></AuthProvider>)
    fireEvent.click(await screen.findByText('核对业绩基准'))
    fireEvent.change(await screen.findByLabelText(/对应价格指数/), { target: { value: 'bad' } })
    fireEvent.click(screen.getByText('撤销业绩基准'))
    expect(api.put).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText('确认从所有账户撤销'))
    expect(api.put).toHaveBeenCalledWith('/api/funds/968998', { mutual_benchmark: {
      price_anchor: '', total_code: '', effective_from: '', expected: revision, confirmed: true,
    } })
    expect(await screen.findByText('改锚')).toBeTruthy()
  })

  it('普通基金示例不变', async () => {
    render(<AuthProvider><AnchorEditControl code="990001" currentAnchor="sh000300" /></AuthProvider>)
    fireEvent.click(await screen.findByText('改锚'))
    expect((screen.getByLabelText('手动锚代码') as HTMLInputElement).placeholder).toBe('如 sh000300')
  })
})

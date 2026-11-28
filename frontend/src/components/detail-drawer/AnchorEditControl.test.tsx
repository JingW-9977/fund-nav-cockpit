/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuthProvider } from '../AuthContext'
import AnchorEditControl from './AnchorEditControl'

const apiPut = vi.fn()
vi.mock('../../api/client', () => ({
  api: { put: (...args: unknown[]) => apiPut(...args) },
  ApiError: class extends Error { status = 500 },
}))
// v1.9.0:手动锚 admin-only —— 默认 mock 成 admin,专门用例验证非 admin 不渲染
const authStatus = vi.fn()
vi.mock('../../api/authRole', () => ({
  fetchAuthStatus: () => authStatus(),
}))

beforeEach(() => {
  apiPut.mockReset()
  apiPut.mockResolvedValue({})
  authStatus.mockReset()
  authStatus.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
})
afterEach(() => cleanup())

describe('AnchorEditControl', () => {
  it('非 admin 不渲染改锚入口(手动锚=全局系统级设置)', async () => {
    authStatus.mockResolvedValue({ logged_in: true, user: 'alice', role: 'user' })
    render(<AuthProvider><AnchorEditControl code="009860" currentAnchor="sh000300" /></AuthProvider>)
    await waitFor(() => expect(authStatus).toHaveBeenCalled())
    expect(screen.queryByText('改锚')).toBeNull()
  })

  it('改锚:展开输入(初值=当前锚)+ 确定 → PUT anchor + onChanged', async () => {
    const onChanged = vi.fn()
    render(<AuthProvider><AnchorEditControl code="009860" currentAnchor="sh000300" onChanged={onChanged} /></AuthProvider>)
    await screen.findByText('改锚')
    fireEvent.click(screen.getByText('改锚'))
    const input = screen.getByLabelText('手动锚代码') as HTMLInputElement
    expect(input.value).toBe('sh000300')
    fireEvent.change(input, { target: { value: 'sz399986' } })
    fireEvent.click(screen.getByText('确定'))
    expect(apiPut).not.toHaveBeenCalled()
    expect(screen.getByText('系统级锚，操作会影响所有账户并重建该基金误差样本。')).toBeTruthy()
    expect(screen.getByText('sh000300 → sz399986')).toBeTruthy()
    expect(input.disabled).toBe(true)
    fireEvent.click(screen.getByText('确认应用到所有账户'))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/009860', { anchor: 'sz399986' }))
    await waitFor(() => expect(onChanged).toHaveBeenCalled())
  })

  it('恢复自动 → PUT anchor 空串', async () => {
    render(<AuthProvider><AnchorEditControl code="009860" currentAnchor="sz399986" /></AuthProvider>)
    await screen.findByText('改锚')
    fireEvent.click(screen.getByText('改锚'))
    fireEvent.click(screen.getByText('恢复自动'))
    expect(apiPut).not.toHaveBeenCalled()
    expect(screen.getByText('sz399986 → 恢复自动')).toBeTruthy()
    fireEvent.click(screen.getByText('确认应用到所有账户'))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/009860', { anchor: '' }))
  })

  it('取消 → 不发请求,回收起态', async () => {
    render(<AuthProvider><AnchorEditControl code="009860" currentAnchor="sh000300" /></AuthProvider>)
    await screen.findByText('改锚')
    fireEvent.click(screen.getByText('改锚'))
    fireEvent.click(screen.getByText('确定'))
    fireEvent.click(screen.getByText('取消'))
    expect(apiPut).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText('改锚'))
    expect(screen.queryByText('确认应用到所有账户')).toBeNull()
    expect(screen.getByText('确定')).toBeTruthy()
  })
})

describe('系统锚权限失败关闭', () => {
  it.each([
    { logged_in: true, user: 'alice' },
    { logged_in: false, role: 'admin' },
    { logged_in: true, role: null },
    { logged_in: true, role: 'read_only' },
  ])('身份不完整或非管理员时不显示改锚与恢复自动：%j', async (status) => {
    authStatus.mockResolvedValue(status)
    render(<AuthProvider><AnchorEditControl code="009860" currentAnchor="sh000300" /></AuthProvider>)
    await waitFor(() => expect(authStatus).toHaveBeenCalled())
    await Promise.resolve()
    expect(screen.queryByText('改锚')).toBeNull()
    expect(screen.queryByText('恢复自动')).toBeNull()
    expect(apiPut).not.toHaveBeenCalled()
  })
  it('身份请求失败不开放锚操作', async () => {
    authStatus.mockRejectedValue(new Error('network'))
    render(<AuthProvider><AnchorEditControl code="009860" currentAnchor="sh000300" /></AuthProvider>)
    await waitFor(() => expect(authStatus).toHaveBeenCalled())
    await Promise.resolve()
    expect(screen.queryByText('改锚')).toBeNull()
    expect(apiPut).not.toHaveBeenCalled()
  })
})

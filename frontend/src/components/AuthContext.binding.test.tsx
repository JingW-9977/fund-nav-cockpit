/** @vitest-environment jsdom */
// v1.12.41:AuthProvider 把 /api/auth/status 的账户交给本页账户绑定(sessionLifecycle.observeAccount);
// 绑定判定与整页重载的细节由 sessionLifecycle.test.ts 覆盖，这里只守接线与两种收起提示。

import { act, cleanup, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuthProvider, useAuth } from './AuthContext'

const { fetchAuthStatus, observeAccount, resetAccountBinding, lifecycle } = vi.hoisted(() => ({
  fetchAuthStatus: vi.fn(),
  observeAccount: vi.fn(),
  resetAccountBinding: vi.fn(),
  lifecycle: {
    ending: false,
    reason: 'logout' as 'logout' | 'account_switch',
    listeners: new Set<() => void>(),
  },
}))
vi.mock('../api/authRole', () => ({ fetchAuthStatus: () => fetchAuthStatus() }))
vi.mock('../api/sessionLifecycle', () => ({
  observeAccount: (account: string | null | undefined) => observeAccount(account),
  resetAccountBinding: () => resetAccountBinding(),
  isSessionEnding: () => lifecycle.ending,
  sessionEndReason: () => lifecycle.reason,
  subscribeSessionEnd: (listener: () => void) => {
    lifecycle.listeners.add(listener)
    return () => { lifecycle.listeners.delete(listener) }
  },
}))

function endSession(reason: 'logout' | 'account_switch') {
  lifecycle.ending = true
  lifecycle.reason = reason
  for (const listener of lifecycle.listeners) listener()
}

function Who() {
  const { user } = useAuth()
  return <span>当前账户：{user ?? '未知'}</span>
}

beforeEach(() => {
  fetchAuthStatus.mockReset()
  observeAccount.mockReset()
  resetAccountBinding.mockReset()
  lifecycle.ending = false
  lifecycle.reason = 'logout'
  lifecycle.listeners.clear()
})
afterEach(() => cleanup())

describe('AuthProvider 账户绑定(v1.12.41)', () => {
  it('登录身份交给本页绑定，账户一致时照常提供', async () => {
    fetchAuthStatus.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    observeAccount.mockReturnValue(true)
    render(<AuthProvider><Who /></AuthProvider>)
    expect(await screen.findByText('当前账户：admin')).toBeTruthy()
    expect(observeAccount).toHaveBeenCalledExactlyOnceWith('admin')
  })

  it('与本页先前见到的账户不同：不采用新身份，收起页面显示切换提示', async () => {
    fetchAuthStatus.mockResolvedValue({ logged_in: true, user: 'demo_user', role: 'user' })
    observeAccount.mockImplementation(() => {
      endSession('account_switch')
      return false
    })
    render(<AuthProvider><Who /></AuthProvider>)
    const notice = await screen.findByRole('status')
    expect(notice.textContent).toContain('账户已在其他页面切换，正在重新载入')
    expect(screen.getByRole('button', { name: '重新载入' })).toBeTruthy()
    expect(screen.queryByText(/当前账户/)).toBeNull()
  })

  it('身份树卸载即结束本页账户绑定(生产中与文档同生命周期，测试中各用例互不串号)', async () => {
    fetchAuthStatus.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    observeAccount.mockReturnValue(true)
    const { unmount } = render(<AuthProvider><Who /></AuthProvider>)
    await screen.findByText('当前账户：admin')
    expect(resetAccountBinding).not.toHaveBeenCalled()
    unmount()
    expect(resetAccountBinding).toHaveBeenCalledTimes(1)
  })

  it('未登录不参与账户绑定', async () => {
    fetchAuthStatus.mockResolvedValue({ logged_in: false })
    render(<AuthProvider><Who /></AuthProvider>)
    expect(await screen.findByText('当前账户：未知')).toBeTruthy()
    expect(observeAccount).not.toHaveBeenCalled()
  })

  it('登出 / 会话失效仍显示离开提示与登录页链接', async () => {
    fetchAuthStatus.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    observeAccount.mockReturnValue(true)
    render(<AuthProvider><Who /></AuthProvider>)
    await screen.findByText('当前账户：admin')
    act(() => endSession('logout'))
    expect(screen.getByRole('status').textContent).toContain('正在离开账户，返回登录页')
    expect(screen.getByRole('link', { name: '前往登录页' }).getAttribute('href')).toBe('/login')
  })
})

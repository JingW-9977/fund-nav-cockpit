/** @vitest-environment jsdom */
// v1.6.42:UserMenu 会话临期预警分支。/api/auth/status 注入 expires_at:
// <1h → 头像角标 + 菜单内预警行;远期 → 两者都不出现。
// (登出/改密入口的交互由 e2e 守护,这里只保护新加的临期分支。)

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { AuthProvider } from './AuthContext'
import UserMenu from './UserMenu'

const apiGet = vi.fn()
const apiPost = vi.fn()
const { clearReturnsCache, beginSessionEnd, redirectToLogin } = vi.hoisted(() => ({
  clearReturnsCache: vi.fn(), beginSessionEnd: vi.fn(), redirectToLogin: vi.fn(),
}))
vi.mock('../api/client', () => ({
  api: {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
  },
  ApiError: class extends Error {
    status = 500
  },
}))
// v1.9.4 #3:UserMenu 身份改走 AuthContext(AuthProvider → fetchAuthStatus),状态注入点同步
vi.mock('../api/authRole', () => ({
  fetchAuthStatus: () => apiGet(),
}))
vi.mock('../api/returnsBrowserCache', () => ({ clearReturnsBrowserCache: clearReturnsCache }))
vi.mock('../api/sessionLifecycle', () => ({
  beginSessionEnd, redirectToLogin, rememberLoginReason: vi.fn(),
  isSessionEnding: () => false, subscribeSessionEnd: () => () => {},
  observeAccount: () => true, resetAccountBinding: () => {}, sessionEndReason: () => 'logout',
}))

beforeEach(() => {
  apiGet.mockReset()
  apiPost.mockReset()
  clearReturnsCache.mockReset()
  beginSessionEnd.mockReset()
  redirectToLogin.mockReset()
  window.matchMedia = vi.fn().mockImplementation(() => ({
    matches: false, media: '(max-width: 640px)', onchange: null,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  }))
})
afterEach(() => cleanup())

describe('UserMenu 会话临期预警', () => {
  it('先停会话和清缓存，再发登出请求，等响应后才跳登录', async () => {
    apiGet.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    let finish!: (value: unknown) => void
    apiPost.mockReturnValue(new Promise((resolve) => { finish = resolve }))
    render(<AuthProvider><UserMenu /></AuthProvider>)
    fireEvent.click(await screen.findByRole('button', { name: /admin 账户菜单/ }))
    fireEvent.click(screen.getByRole('menuitem', { name: '登出' }))
    await waitFor(() => expect(clearReturnsCache).toHaveBeenCalledTimes(1))
    expect(apiPost).toHaveBeenCalledWith('/api/logout')
    expect(redirectToLogin).not.toHaveBeenCalled()
    expect(beginSessionEnd.mock.invocationCallOrder[0]).toBeLessThan(apiPost.mock.invocationCallOrder[0])
    expect(clearReturnsCache.mock.invocationCallOrder[0]).toBeLessThan(apiPost.mock.invocationCallOrder[0])
    finish({ ok: true })
    await waitFor(() => expect(redirectToLogin).toHaveBeenCalledTimes(1))
    expect(apiPost.mock.invocationCallOrder[0]).toBeLessThan(redirectToLogin.mock.invocationCallOrder[0])
  })

  it('剩余 ~30 分钟 → 头像角标 + 菜单内预警行', async () => {
    apiGet.mockResolvedValue({
      logged_in: true,
      user: 'admin',
      expires_at: Math.floor(Date.now() / 1000) + 1800,
    })
    const { container } = render(<AuthProvider><UserMenu /></AuthProvider>)
    await waitFor(() => expect(screen.getByText('admin')).toBeTruthy())
    expect(container.querySelector('.user-dot')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /admin/ }))
    expect(screen.getByText(/会话将于约 30 分钟后过期/)).toBeTruthy()
  })

  it('剩余 7 天 → 无角标、无预警行', async () => {
    apiGet.mockResolvedValue({
      logged_in: true,
      user: 'admin',
      expires_at: Math.floor(Date.now() / 1000) + 7 * 86400,
    })
    const { container } = render(<AuthProvider><UserMenu /></AuthProvider>)
    await waitFor(() => expect(screen.getByText('admin')).toBeTruthy())
    expect(container.querySelector('.user-dot')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /admin/ }))
    expect(screen.queryByText(/会话将于/)).toBeNull()
  })

  it('未登录(logged_in=false)→ 无预警,显示「账户」兜底', async () => {
    apiGet.mockResolvedValue({ logged_in: false })
    const { container } = render(<AuthProvider><UserMenu /></AuthProvider>)
    await waitFor(() => expect(screen.getByText('账户')).toBeTruthy())
    expect(container.querySelector('.user-dot')).toBeNull()
  })

  it('ArrowDown 打开菜单并支持方向键在 menuitem 间移动', async () => {
    apiGet.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    render(<AuthProvider><UserMenu /></AuthProvider>)
    const trigger = await screen.findByRole('button', { name: /admin 账户菜单/ })
    fireEvent.keyDown(trigger, { key: 'ArrowDown' })
    const first = await screen.findByRole('menuitem', { name: '数据与设置' })
    await waitFor(() => expect(document.activeElement).toBe(first))
    fireEvent.keyDown(first, { key: 'ArrowDown' })
    expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: '修改密码' }))
  })
})

// v1.9.40 UI-COPY:常驻页脚移除,「反馈 / GitHub」迁进账户菜单 —— 入口不能就此消失,
// 且必须仍是 menuitem(键盘漫游算得上它)+ 外链安全属性齐全。
describe('UserMenu 关于/反馈外链', () => {
  it('菜单内有反馈与 GitHub 两条外链,带 noopener noreferrer', async () => {
    apiGet.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    render(<AuthProvider><UserMenu /></AuthProvider>)
    fireEvent.click(await screen.findByRole('button', { name: /admin 账户菜单/ }))
    const feedback = screen.getByRole('menuitem', { name: '反馈 / 提问题' })
    const repo = screen.getByRole('menuitem', { name: 'GitHub 项目主页' })
    expect(feedback.getAttribute('href')).toBe('https://github.com/JingW-9977/fund-nav-cockpit/issues')
    expect(repo.getAttribute('href')).toBe('https://github.com/JingW-9977/fund-nav-cockpit')
    for (const link of [feedback, repo]) {
      expect(link.getAttribute('target')).toBe('_blank')
      expect(link.getAttribute('rel')).toBe('noopener noreferrer')
    }
  })

  it('read_only 也能看到外链(与写权限无关)', async () => {
    apiGet.mockResolvedValue({ logged_in: true, user: 'ro', role: 'read_only' })
    render(<AuthProvider><UserMenu /></AuthProvider>)
    fireEvent.click(await screen.findByRole('button', { name: /ro 账户菜单/ }))
    expect(screen.getByRole('menuitem', { name: '反馈 / 提问题' })).toBeTruthy()
    expect(screen.queryByRole('menuitem', { name: '修改密码' })).toBeNull()
  })

  it('键盘漫游把外链算进 menuitem(End 落到最后一项「登出」,外链在其之前)', async () => {
    apiGet.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    render(<AuthProvider><UserMenu /></AuthProvider>)
    fireEvent.click(await screen.findByRole('button', { name: /admin 账户菜单/ }))
    const menu = screen.getByRole('menu')
    const names = screen.getAllByRole('menuitem').map((el) => el.textContent?.trim())
    expect(names).toEqual(['数据与设置', '修改密码', '安全与日志', '反馈 / 提问题', 'GitHub 项目主页', '登出'])
    fireEvent.keyDown(menu, { key: 'End' })
    expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: '登出' }))
    fireEvent.keyDown(menu, { key: 'ArrowUp' })
    expect(document.activeElement).toBe(screen.getByRole('menuitem', { name: 'GitHub 项目主页' }))
  })
})

describe('UserMenu 移动端入口分工', () => {
  it('手机头像菜单只保留账户身份与登出，设置类入口交给底栏更多', async () => {
    window.matchMedia = vi.fn().mockImplementation(() => ({
      matches: true, media: '(max-width: 640px)', onchange: null,
      addEventListener: vi.fn(), removeEventListener: vi.fn(),
      addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
    }))
    apiGet.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    render(<AuthProvider><UserMenu /></AuthProvider>)
    fireEvent.click(await screen.findByRole('button', { name: /admin 账户菜单/ }))

    expect(screen.getByText('管理员账户')).toBeTruthy()
    expect(screen.getAllByRole('menuitem').map((item) => item.textContent?.trim())).toEqual(['登出'])
    for (const name of ['数据与设置', '修改密码', '安全与日志', '反馈 / 提问题', 'GitHub 项目主页']) {
      expect(screen.queryByRole('menuitem', { name })).toBeNull()
    }
  })
})

/** @vitest-environment jsdom */
// v1.9.40 UI-SEC:整库备份/恢复整块只对可写角色可见 —— 后端 require_write_role
// 对 GET 下载与 POST 恢复都 403,只留一个必然失败的按钮反而误导。
// 逐表 CSV 导出是既有只读能力,任何角色都必须保留。
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { AuthStatus } from '../api/types'
import { AuthProvider } from './AuthContext'
import SettingsModal from './SettingsModal'

const statusMock = vi.fn<() => Promise<AuthStatus>>()
vi.mock('../api/authRole', () => ({
  fetchAuthStatus: () => statusMock(),
}))

beforeEach(() => {
  window.matchMedia = vi.fn().mockImplementation((q: string) => ({
    matches: false, media: q, onchange: null,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  }))
})
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals() })

const EXPORT_LABELS = ['持仓 CSV', '基金 CSV', '流水 CSV', '组合历史 CSV']

function renderWith(status: AuthStatus) {
  statusMock.mockResolvedValue(status)
  render(
    <AuthProvider>
      <SettingsModal onClose={() => {}} />
    </AuthProvider>,
  )
}

describe('SettingsModal 备份区可见性', () => {
  it('read_only:整块「账户备份」隐藏,下载链接也不在 DOM 里', async () => {
    renderWith({ logged_in: true, user: 'ro', role: 'read_only' })
    await waitFor(() => expect(screen.getByText('导出 CSV')).toBeTruthy())
    expect(screen.queryByText('账户备份')).toBeNull()
    expect(screen.queryByText(/下载备份/)).toBeNull()
    expect(screen.queryByText(/从备份恢复/)).toBeNull()
    expect(screen.queryByText(/恢复会覆盖当前数据/)).toBeNull()
    expect(document.querySelector('a[href="/api/backup/download"]')).toBeNull()
  })

  it('read_only:逐表 CSV 导出全部保留', async () => {
    renderWith({ logged_in: true, user: 'ro', role: 'read_only' })
    await waitFor(() => expect(screen.getByText('导出 CSV')).toBeTruthy())
    for (const label of EXPORT_LABELS) expect(screen.getByText(label)).toBeTruthy()
  })

  it('普通用户:备份下载 + 恢复入口都在', async () => {
    renderWith({ logged_in: true, user: 'alice', role: 'user' })
    await waitFor(() => expect(screen.getByText('账户备份')).toBeTruthy())
    expect(screen.getByText(/下载备份/)).toBeTruthy()
    expect(screen.getByText('从备份恢复持仓…')).toBeTruthy()
    expect(screen.getByText(/网页恢复仅导入基金与持仓数据/)).toBeTruthy()
    expect(screen.getByRole('button', { name: /下载备份/ })).toBeTruthy()
  })

  it('admin:备份区可见', async () => {
    renderWith({ logged_in: true, user: 'admin', role: 'admin' })
    await waitFor(() => expect(screen.getByText('账户备份')).toBeTruthy())
  })

  it('status 在途:备份区 fail-closed 隐藏,落定后出现', async () => {
    let resolve!: (v: AuthStatus) => void
    statusMock.mockReturnValue(new Promise<AuthStatus>((res) => { resolve = res }))
    render(
      <AuthProvider>
        <SettingsModal onClose={() => {}} />
      </AuthProvider>,
    )
    expect(screen.queryByText('账户备份')).toBeNull()
    // 导出区与身份无关,始终在
    expect(screen.getByText('导出 CSV')).toBeTruthy()
    resolve({ logged_in: true, user: 'admin', role: 'admin' })
    await waitFor(() => expect(screen.getByText('账户备份')).toBeTruthy())
  })
})

async function pickAndConfirm() {
  const input = document.querySelector('input[type="file"]') as HTMLInputElement
  fireEvent.change(input, { target: { files: [new File(['{}'], 'backup.json', { type: 'application/json' })] } })
  fireEvent.click(screen.getByRole('button', { name: '恢复' }))
}

describe('SettingsModal 恢复响应确认', () => {
  it('成功响应才广播重载', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ status: 200, ok: true, json: async () => ({ fund_count: 2 }) })
    vi.stubGlobal('fetch', fetchMock)
    const reloaded = vi.fn()
    window.addEventListener('fc:data-restored', reloaded)
    renderWith({ logged_in: true, user: 'alice', role: 'user' })
    await screen.findByText('账户备份')
    await pickAndConfirm()
    expect(await screen.findByText(/恢复成功:导入 2 只基金/)).toBeTruthy()
    expect(new Headers(fetchMock.mock.calls[0][1].headers).get('X-FC-Account')).toBe('alice')
    expect(reloaded).toHaveBeenCalledTimes(1)
    window.removeEventListener('fc:data-restored', reloaded)
  })

  it('请求在途超时只报状态待核，不广播成功', async () => {
    const fetchMock = vi.fn((_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
      init.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
    }))
    vi.stubGlobal('fetch', fetchMock)
    const reloaded = vi.fn()
    window.addEventListener('fc:data-restored', reloaded)
    renderWith({ logged_in: true, user: 'alice', role: 'user' })
    await screen.findByText('账户备份')
    vi.useFakeTimers()
    await pickAndConfirm()
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(screen.getByText(/恢复请求超时；请核对当前数据后再操作/)).toBeTruthy()
    expect(reloaded).not.toHaveBeenCalled()
    window.removeEventListener('fc:data-restored', reloaded)
  })

  it('HTTP 200 头已收到但响应体读取超时，不冒充恢复成功', async () => {
    const fetchMock = vi.fn((_url: string, init: RequestInit) => Promise.resolve({
      status: 200, ok: true,
      json: () => new Promise((_resolve, reject) => {
        init.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
      }),
    }))
    vi.stubGlobal('fetch', fetchMock)
    const reloaded = vi.fn()
    window.addEventListener('fc:data-restored', reloaded)
    renderWith({ logged_in: true, user: 'alice', role: 'user' })
    await screen.findByText('账户备份')
    vi.useFakeTimers()
    await pickAndConfirm()
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000) })
    expect(screen.getByText(/恢复请求超时；请核对当前数据后再操作/)).toBeTruthy()
    expect(reloaded).not.toHaveBeenCalled()
    window.removeEventListener('fc:data-restored', reloaded)
  })

  it('空或非 JSON 的 200 响应不广播成功', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ status: 200, ok: true, json: async () => ({}) })
    vi.stubGlobal('fetch', fetchMock)
    const reloaded = vi.fn()
    window.addEventListener('fc:data-restored', reloaded)
    renderWith({ logged_in: true, user: 'alice', role: 'user' })
    await screen.findByText('账户备份')
    await pickAndConfirm()
    expect(await screen.findByText(/恢复响应无法确认/)).toBeTruthy()
    expect(reloaded).not.toHaveBeenCalled()
    window.removeEventListener('fc:data-restored', reloaded)
  })
})

/** @vitest-environment jsdom */
// v1.9.4 #3:read_only 前端能力模型 —— AuthProvider 下发 canWrite,写入口消费后隐藏
// (后端 web/auth.py 对 read_only 除 /api/logout 外一律 403,入口留着是死路)。
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { AuthStatus, Position } from '../api/types'
import { AuthProvider } from './AuthContext'
import DrawerActions from './detail-drawer/DrawerActions'
import RowActionSheet from '../pages/funds/table/RowActionSheet'
import type { FundsRow } from '../pages/funds/types'

const initialScrollY = window.scrollY
const statusMock = vi.fn<() => Promise<AuthStatus>>()
vi.mock('../api/authRole', () => ({
  fetchAuthStatus: () => statusMock(),
}))

// RowActionSheet 内部走 useMediaQuery,jsdom 无 matchMedia(与 MarketIndexBar.test 同款 stub)
beforeEach(() => {
  window.matchMedia = vi.fn().mockImplementation((q: string) => ({
    matches: false, media: q, onchange: null,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  }))
})
afterEach(() => {
  cleanup()
  Object.defineProperty(window, 'scrollY', { configurable: true, value: initialScrollY })
})

const fund = { code: '007280', name: '测试基金' } as unknown as FundsRow

describe('read_only 能力门控', () => {
  it('read_only:详情抽屉操作区收起为只读提示,无 买入/删除', async () => {
    statusMock.mockResolvedValue({ logged_in: true, user: 'ro', role: 'read_only' })
    render(
      <AuthProvider>
        <DrawerActions code="007280" name="测试基金" position={null} />
      </AuthProvider>,
    )
    await waitFor(() => expect(screen.getByText(/只读账号/)).toBeTruthy())
    expect(screen.queryByText('买入')).toBeNull()
    expect(screen.queryByText('删除')).toBeNull()
  })

  it('普通用户:持仓平铺买入 / 卖出 / 调整，未持仓换成录入持仓且不放灰掉的卖出', async () => {
    statusMock.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    const { unmount } = render(
      <AuthProvider>
        <DrawerActions code="007280" name="测试基金" position={{ code: '007280', shares: '100' } as never} />
      </AuthProvider>,
    )
    await waitFor(() => expect(screen.getByText('买入')).toBeTruthy())
    expect(screen.getByText('卖出')).toBeTruthy()
    expect(screen.getByText('调整')).toBeTruthy()
    unmount()
    render(
      <AuthProvider>
        <DrawerActions code="007280" name="测试基金" position={null} />
      </AuthProvider>,
    )
    await waitFor(() => expect(screen.getByText('买入')).toBeTruthy())
    expect(screen.getByText('录入持仓')).toBeTruthy()
    expect(screen.queryByText('卖出')).toBeNull()
    expect(screen.queryByText('编辑基金')).toBeNull()
    expect(screen.queryByText('删除基金')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '更多' }))
    expect(screen.getByRole('menuitem', { name: '编辑基金' })).toBeTruthy()
    expect(screen.getByRole('menuitem', { name: '删除基金' })).toBeTruthy()
  })

  it('read_only:行操作菜单只留「详情 / 走势」', async () => {
    statusMock.mockResolvedValue({ logged_in: true, user: 'ro', role: 'read_only' })
    render(
      <AuthProvider>
        <RowActionSheet
          actionFor={fund} pos={undefined} anchor={null}
          onBuy={() => {}} onSell={() => {}} onSelect={() => {}} onDelete={() => {}} onClose={() => {}}
        />
      </AuthProvider>,
    )
    await waitFor(() => expect(screen.getByText('详情 / 走势')).toBeTruthy())
    expect(screen.queryByText('买入')).toBeNull()
    expect(screen.queryByText(/^卖出/)).toBeNull()
    expect(screen.queryByText('删除')).toBeNull()
  })

  it('未持仓行菜单给「录入持仓」,不再放灰掉的「卖出 · 未持仓」', async () => {
    statusMock.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    const onSetPosition = vi.fn()
    render(
      <AuthProvider>
        <RowActionSheet
          actionFor={fund} pos={undefined} anchor={null}
          onBuy={() => {}} onSell={() => {}} onSetPosition={onSetPosition} onSelect={() => {}} onDelete={() => {}} onClose={() => {}}
        />
      </AuthProvider>,
    )
    fireEvent.click(await screen.findByRole('button', { name: '录入持仓' }))
    expect(onSetPosition).toHaveBeenCalledWith(fund)
    expect(screen.queryByText(/^卖出/)).toBeNull()
  })

  it('202 重建时保留持仓身份但禁用依赖份额的卖出', async () => {
    statusMock.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    const position = { code: '007280', name: '测试基金', refresh_pending: true } as Position
    render(
      <AuthProvider>
        <RowActionSheet
          actionFor={fund} pos={position} anchor={null}
          onBuy={() => {}} onSell={() => {}} onSelect={() => {}} onDelete={() => {}} onClose={() => {}}
        />
      </AuthProvider>,
    )
    const sell = await screen.findByRole('button', { name: '卖出 · 数据更新中' })
    expect((sell as HTMLButtonElement).disabled).toBe(true)
  })

  it('详情抽屉在 202 重建时同时禁用卖出和调整', async () => {
    statusMock.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    const position = { code: '007280', name: '测试基金', refresh_pending: true } as Position
    render(<AuthProvider><DrawerActions code="007280" name="测试基金" position={position} /></AuthProvider>)
    const sell = await screen.findByRole('button', { name: '卖出 · 更新中' })
    const adjust = screen.getByRole('button', { name: '调整 · 更新中' })
    expect((sell as HTMLButtonElement).disabled).toBe(true)
    expect((adjust as HTMLButtonElement).disabled).toBe(true)
  })

  it('桌面行菜单忽略未改变坐标的延迟 scroll,实际滚动时关闭', async () => {
    statusMock.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
    const onClose = vi.fn()
    Object.defineProperty(window, 'scrollY', { configurable: true, value: 68 })
    render(
      <AuthProvider>
        <RowActionSheet
          actionFor={fund} pos={undefined}
          anchor={{ top: 100, right: 120, bottom: 120, left: 100, width: 20, height: 20, x: 100, y: 100, toJSON: () => ({}) }}
          onBuy={() => {}} onSell={() => {}} onSelect={() => {}} onDelete={() => {}} onClose={onClose}
        />
      </AuthProvider>,
    )
    await waitFor(() => expect(screen.getByRole('dialog', { name: /操作菜单/ })).toBeTruthy())

    fireEvent.scroll(window)
    expect(onClose).not.toHaveBeenCalled()

    Object.defineProperty(window, 'scrollY', { configurable: true, value: 69 })
    fireEvent.scroll(window)
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('codex R2-P2:status 在途(慢请求)期间写入口 fail-closed,落定后出现', async () => {
    let resolve!: (v: AuthStatus) => void
    statusMock.mockReturnValue(new Promise<AuthStatus>((res) => { resolve = res }))
    render(
      <AuthProvider>
        <DrawerActions code="007280" name="测试基金" position={null} />
      </AuthProvider>,
    )
    // 在途:写操作区整体收起(连「只读账号」提示也不挂 —— 身份未定),不闪现将被收回的入口
    expect(screen.queryByText('买入')).toBeNull()
    expect(screen.queryByText(/只读账号/)).toBeNull()
    resolve({ logged_in: true, user: 'admin', role: 'admin' })
    await waitFor(() => expect(screen.getByText('买入')).toBeTruthy())
  })

  it('status 拉取失败:fail-open,写入口保留(后端仍兜底)', async () => {
    statusMock.mockRejectedValue(new Error('network'))
    render(
      <AuthProvider>
        <DrawerActions code="007280" name="测试基金" position={null} />
      </AuthProvider>,
    )
    await waitFor(() => expect(screen.getByText('买入')).toBeTruthy())
  })
})

/** @vitest-environment jsdom */
// v1.9.40 UI-RESP:手机顶部系统 tab(汇总/持仓/自选)交给底栏后,用户自定义分组必须仍有
// 至少两条明显入口 —— 列表上方那排分组 tab(FundsTabs.test.tsx 守)+ 本文件守的
// 「更多」设置面分组区。分组为空时整段不渲染,不留空壳。
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { AuthStatus } from '../api/types'
import { AuthProvider } from './AuthContext'
import MobileSettingsSheet from './MobileSettingsSheet'

const statusMock = vi.fn<() => Promise<AuthStatus>>()
vi.mock('../api/authRole', () => ({
  fetchAuthStatus: () => statusMock(),
}))

beforeEach(() => {
  statusMock.mockResolvedValue({ logged_in: true, user: 'admin', role: 'admin' })
  window.matchMedia = vi.fn().mockImplementation((q: string) => ({
    matches: false, media: q, onchange: null,
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(), dispatchEvent: vi.fn(),
  }))
})
afterEach(() => cleanup())

function renderSheet(props: Partial<Parameters<typeof MobileSettingsSheet>[0]> = {}) {
  const onPickGroup = vi.fn()
  const onClose = vi.fn()
  render(
    <AuthProvider>
      <MobileSettingsSheet
        mask={false} onToggleMask={() => {}}
        profitAmt={false} onToggleProfit={() => {}}
        showCols={false} onOpenCols={() => {}}
        onClose={onClose}
        groups={['核心仓', '卫星仓']} tab="holding" onPickGroup={onPickGroup}
        {...props}
      />
    </AuthProvider>,
  )
  return { onPickGroup, onClose }
}

describe('MobileSettingsSheet 分组入口', () => {
  it('面板标题与设置分区清晰，退出只保留在顶部账户菜单', () => {
    renderSheet()
    expect(screen.getByRole('dialog', { name: '更多 / 设置' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: '显示' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: '数据与安全' })).toBeTruthy()
    expect(screen.getByRole('heading', { name: '帮助' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '退出登录' })).toBeNull()
  })

  it('渲染分组区,点分组切 tab 并关闭设置面', () => {
    const { onPickGroup, onClose } = renderSheet()
    expect(screen.getByText('我的分组')).toBeTruthy()
    const core = screen.getByRole('button', { name: '核心仓' })
    expect(core.className).toContain('mset-group-chip')
    expect(core.getAttribute('aria-pressed')).toBe('false')
    fireEvent.click(core)
    expect(onPickGroup).toHaveBeenCalledWith('核心仓')
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('当前 tab 即某分组时该 chip 为按下态', () => {
    renderSheet({ tab: '卫星仓' })
    expect(screen.getByRole('button', { name: '卫星仓' }).getAttribute('aria-pressed')).toBe('true')
    expect(screen.getByRole('button', { name: '核心仓' }).getAttribute('aria-pressed')).toBe('false')
  })

  it('页脚迁来的反馈 / GitHub 外链在手机侧可达', () => {
    renderSheet()
    const feedback = screen.getByRole('link', { name: /反馈 \/ 提问题/ })
    const repo = screen.getByRole('link', { name: /GitHub 项目主页/ })
    expect(feedback.getAttribute('href')).toBe('https://github.com/JingW-9977/fund-nav-cockpit/issues')
    expect(repo.getAttribute('href')).toBe('https://github.com/JingW-9977/fund-nav-cockpit')
    for (const link of [feedback, repo]) {
      expect(link.getAttribute('target')).toBe('_blank')
      expect(link.getAttribute('rel')).toBe('noopener noreferrer')
    }
  })

  it('无自定义分组时整段不渲染', () => {
    renderSheet({ groups: [] })
    expect(screen.queryByTestId('mset-groups')).toBeNull()
    expect(screen.queryByText('我的分组')).toBeNull()
    // 其余设置项照常在,不受影响
    expect(screen.getByText('金额脱敏')).toBeTruthy()
  })
})

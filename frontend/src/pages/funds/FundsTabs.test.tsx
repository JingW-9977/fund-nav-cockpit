/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import FundsTabs from './FundsTabs'

afterEach(cleanup)

describe('FundsTabs 键盘与 ARIA', () => {
  it('暴露 tablist/tab/aria-selected，并用方向键切换', () => {
    const setTab = vi.fn()
    render(<FundsTabs tab="holding" setTab={setTab} groups={['核心']} />)
    expect(screen.getByRole('tablist', { name: '基金视图' })).toBeTruthy()
    const holding = screen.getByRole('tab', { name: '持仓' })
    expect(holding.getAttribute('aria-selected')).toBe('true')
    holding.focus()
    fireEvent.keyDown(holding, { key: 'ArrowRight' })
    expect(setTab).toHaveBeenCalledWith('watch')
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: '自选' }))
  })

  it('手机隐藏系统 tab，但保留分组且给首项键盘焦点锚', () => {
    const setTab = vi.fn()
    render(<FundsTabs tab="holding" setTab={setTab} groups={['核心', '海外']} hideSystemTabs />)
    expect(screen.queryByRole('tab', { name: '持仓' })).toBeNull()
    const list = screen.getByRole('tablist', { name: '基金分组' })
    const core = screen.getByRole('tab', { name: '核心' })
    expect(list).toBeTruthy()
    expect(core.getAttribute('aria-selected')).toBe('false')
    expect(core.tabIndex).toBe(0)
    core.focus()
    fireEvent.keyDown(core, { key: 'ArrowRight' })
    expect(setTab).toHaveBeenCalledWith('海外')
  })

  it('手机无自定义分组时不留空 tablist', () => {
    render(<FundsTabs tab="holding" setTab={() => {}} groups={[]} hideSystemTabs />)
    expect(screen.queryByRole('tablist')).toBeNull()
  })
  it('当前分组不可见时，仍能用 Tab 进入主导航', () => {
    render(<FundsTabs tab="海外" setTab={() => {}} groups={[]} />)
    const home = screen.getByRole('tab', { name: '汇总' })
    expect(home.tabIndex).toBe(0)
    expect(home.getAttribute('aria-selected')).toBe('false')
  })
})

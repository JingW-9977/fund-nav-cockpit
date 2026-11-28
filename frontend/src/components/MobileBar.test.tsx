/** @vitest-environment jsdom */
// v1.9.4 M5:底栏主导航 —— 激活态 / 重复点当前视图回顶 / 切视图回顶 / 更多回调。
import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import MobileBar from './MobileBar'

const scrollTo = vi.fn()
beforeEach(() => {
  scrollTo.mockReset()
  window.scrollTo = scrollTo as unknown as typeof window.scrollTo
})
afterEach(() => cleanup())

describe('MobileBar 主导航', () => {
  it('当前 tab 格带 on 类 + aria-current=page;市场视图汇总格 on-soft', () => {
    const { container, rerender } = render(<MobileBar tab="holding" setTab={() => {}} onMore={() => {}} />)
    const btn = (label: string) =>
      Array.from(container.querySelectorAll('button')).find((b) => b.getAttribute('aria-label') === label)!
    expect(btn('持仓').className).toContain('on')
    expect(btn('持仓').getAttribute('aria-current')).toBe('page')
    expect(btn('汇总').className).not.toContain('on')
    rerender(<MobileBar tab="mkt:美股" setTab={() => {}} onMore={() => {}} />)
    expect(btn('汇总').className).toContain('on-soft')
    expect(btn('汇总').getAttribute('aria-current')).toBeNull()
  })

  it('点非当前视图 → setTab + 回顶;重复点当前视图 → 只回顶(smooth)不 setTab', () => {
    const setTab = vi.fn()
    const { getByLabelText } = render(<MobileBar tab="holding" setTab={setTab} onMore={() => {}} />)
    fireEvent.click(getByLabelText('自选'))
    expect(setTab).toHaveBeenCalledWith('watch')
    expect(scrollTo).toHaveBeenCalledWith({ top: 0 })
    setTab.mockClear(); scrollTo.mockClear()
    fireEvent.click(getByLabelText('持仓'))
    expect(setTab).not.toHaveBeenCalled()
    expect(scrollTo).toHaveBeenCalledWith({ top: 0, behavior: 'smooth' })
  })

  it('「更多」触发 onMore(设置面入口)', () => {
    const onMore = vi.fn()
    const { getByLabelText } = render(<MobileBar tab="summary" setTab={() => {}} onMore={onMore} />)
    fireEvent.click(getByLabelText('更多'))
    expect(onMore).toHaveBeenCalled()
  })
})

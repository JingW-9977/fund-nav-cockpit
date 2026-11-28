/** @vitest-environment jsdom */
// v1.10.17(T58):toast 前缀字符 → SVG 图标(call site 仍传纯字符串)。
import { act, render } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { MaskContext } from './MaskContext'
import Toast, { splitToastPrefix } from './Toast'

describe('splitToastPrefix', () => {
  it('语义前缀识别,正文去掉前缀与首空格;旧 emoji 前缀已无产出方，不再特殊处理', () => {
    expect(splitToastPrefix('✓ 已删除 3 只基金')).toEqual({ icon: { name: 'check', cls: 'toast-ok' }, text: '已删除 3 只基金' })
    expect(splitToastPrefix('✅ 已添加 X')).toEqual({ icon: null, text: '✅ 已添加 X' })
    expect(splitToastPrefix('✗ 批量删除全部失败')).toEqual({ icon: { name: 'x', cls: 'toast-err' }, text: '批量删除全部失败' })
    expect(splitToastPrefix('⏳ 已记录待结算买入')).toEqual({ icon: { name: 'clock', cls: 'toast-pending' }, text: '已记录待结算买入' })
    expect(splitToastPrefix('⚠️ 成功 1 只,失败 1 只')).toEqual({ icon: { name: 'alert', cls: 'toast-warn' }, text: '成功 1 只,失败 1 只' })
    expect(splitToastPrefix('⚠ 成功 1 只')).toEqual({ icon: { name: 'alert', cls: 'toast-warn' }, text: '成功 1 只' })
  })

  it('无前缀原样返回', () => {
    expect(splitToastPrefix('批量删除失败')).toEqual({ icon: null, text: '批量删除失败' })
  })
})

describe('Toast 渲染', () => {
  it('前缀渲染成 aria-hidden 的 SVG,正文不含前缀字符', () => {
    const { container } = render(<Toast msg="✓ 已删除「A」" onDone={vi.fn()} />)
    const toast = container.querySelector('[role="status"]')!
    expect(toast.className).toContain('toast-ok')
    expect(toast.querySelector('svg[data-icon="check"]')?.getAttribute('aria-hidden')).toBe('true')
    expect(toast.textContent).toBe('已删除「A」')
  })

  it('回执停留期间开启金额脱敏会立即切换到简短文案', () => {
    const msg = { text: '✓ 已买入样例 · ¥150.00', masked: '✓ 已买入样例' }
    const receipt = (mask: boolean) => <MaskContext.Provider value={mask}><Toast msg={msg} onDone={() => {}} /></MaskContext.Provider>
    const { container, rerender } = render(receipt(false))
    expect(container.textContent).toContain('150.00')
    rerender(receipt(true))
    expect(container.textContent).toBe('已买入样例')
  })

  it('父组件重渲染(内联 onDone 每次是新函数)不重置自动消失计时', () => {
    vi.useFakeTimers()
    try {
      const done = vi.fn()
      const { rerender } = render(<Toast msg="✓ 已加自选 A" onDone={() => done()} />)
      for (let i = 0; i < 5; i++) {
        act(() => { vi.advanceTimersByTime(500) })
        rerender(<Toast msg="✓ 已加自选 A" onDone={() => done()} />)
      }
      expect(done).toHaveBeenCalledTimes(1)
    } finally {
      vi.useRealTimers()
    }
  })

  it('无前缀:无图标、无语义类', () => {
    const { container } = render(<Toast msg="排序保存失败" onDone={vi.fn()} />)
    const toast = container.querySelector('[role="status"]')!
    expect(toast.className).toBe('toast')
    expect(toast.querySelector('svg')).toBeNull()
    expect(toast.textContent).toBe('排序保存失败')
  })
})

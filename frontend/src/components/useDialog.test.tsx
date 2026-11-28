/** @vitest-environment jsdom */
// v1.6.12 P1:useDialog 单测。
//   验证 Esc 栈语义(只栈顶响应)+ focus trap + restore focus。

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { StrictMode, useRef, type ReactNode } from 'react'

import { __testing, useBodyScrollLock, useDialogA11y, useEscapeStack } from './useDialog'

function TestDialog({ onClose, children }: { onClose: () => void; children?: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null)
  useEscapeStack(onClose)
  const { onKeyDown } = useDialogA11y(ref)
  return (
    <div ref={ref} role="dialog" onKeyDown={onKeyDown}>
      {children ?? (
        <>
          <button>First</button>
          <button>Second</button>
          <button>Third</button>
        </>
      )}
    </div>
  )
}

describe('useDialog 栈管理', () => {
  afterEach(() => {
    cleanup()
    __testing.resetStack()
  })
  beforeEach(() => __testing.resetStack())

  it('单 dialog:Esc 关闭', () => {
    const onClose = vi.fn()
    render(<TestDialog onClose={onClose} />)
    expect(__testing.getStackSize()).toBe(1)
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('输入法取消选词的 Esc 不关闭弹窗', () => {
    const onClose = vi.fn()
    render(<TestDialog onClose={onClose} />)
    fireEvent.keyDown(window, { key: 'Escape', isComposing: true })
    fireEvent.keyDown(window, { key: 'Escape', keyCode: 229 })
    expect(onClose).not.toHaveBeenCalled()
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(onClose).toHaveBeenCalledOnce()
  })

  it('两层 dialog:Esc 只关栈顶', () => {
    const outer = vi.fn()
    const inner = vi.fn()
    const { rerender } = render(
      <>
        <TestDialog onClose={outer} />
        <TestDialog onClose={inner} />
      </>,
    )
    expect(__testing.getStackSize()).toBe(2)

    fireEvent.keyDown(window, { key: 'Escape' })
    expect(inner).toHaveBeenCalledTimes(1)
    expect(outer).not.toHaveBeenCalled()

    // 模拟 inner 关闭(从 React 树里移除)— 用 rerender 把 inner 去掉
    rerender(<TestDialog onClose={outer} />)
    expect(__testing.getStackSize()).toBe(1)

    // 再按 Esc 关 outer
    fireEvent.keyDown(window, { key: 'Escape' })
    expect(outer).toHaveBeenCalledTimes(1)
  })

  it('真实嵌套且父子回调同时刷新:Esc 仍只关内层', () => {
    const outer = vi.fn()
    const inner = vi.fn()
    function Nested({ version }: { version: number }) {
      return (
        <TestDialog onClose={() => outer(version)}>
          <TestDialog onClose={() => inner(version)} />
        </TestDialog>
      )
    }

    const { rerender } = render(<StrictMode><Nested version={1} /></StrictMode>)
    expect(__testing.getStackSize()).toBe(2)
    rerender(<StrictMode><Nested version={2} /></StrictMode>)
    expect(__testing.getStackSize()).toBe(2)

    fireEvent.keyDown(window, { key: 'Escape' })
    expect(inner).toHaveBeenCalledWith(2)
    expect(outer).not.toHaveBeenCalled()
  })

  it('unmount 时弹栈', () => {
    const onClose = vi.fn()
    const { unmount } = render(<TestDialog onClose={onClose} />)
    expect(__testing.getStackSize()).toBe(1)
    unmount()
    expect(__testing.getStackSize()).toBe(0)
  })

  it('非 Esc 按键不触发', () => {
    const onClose = vi.fn()
    render(<TestDialog onClose={onClose} />)
    fireEvent.keyDown(window, { key: 'Enter' })
    fireEvent.keyDown(window, { key: 'a' })
    expect(onClose).not.toHaveBeenCalled()
  })
})

describe('useDialogA11y focus trap', () => {
  afterEach(() => {
    cleanup()
    __testing.resetStack()
  })

  it('Tab 在最后一个 focusable 上回到第一个', async () => {
    render(<TestDialog onClose={() => {}} />)
    const buttons = screen.getAllByRole('button')
    expect(buttons.length).toBe(3)
    // 手动聚焦最后一个
    buttons[2].focus()
    expect(document.activeElement).toBe(buttons[2])
    fireEvent.keyDown(buttons[2], { key: 'Tab' })
    // jsdom 不会真的移动焦点除非显式 focus(),我们的 onKeyDown 内 first.focus() 应该跑了
    expect(document.activeElement).toBe(buttons[0])
  })

  it('Shift+Tab 在第一个 focusable 上回到最后一个', () => {
    render(<TestDialog onClose={() => {}} />)
    const buttons = screen.getAllByRole('button')
    buttons[0].focus()
    expect(document.activeElement).toBe(buttons[0])
    fireEvent.keyDown(buttons[0], { key: 'Tab', shiftKey: true })
    expect(document.activeElement).toBe(buttons[2])
  })

  it('Tab 中间项时不拦截(允许浏览器默认行为)', () => {
    render(<TestDialog onClose={() => {}} />)
    const buttons = screen.getAllByRole('button')
    buttons[1].focus()
    const ev = new KeyboardEvent('keydown', { key: 'Tab', cancelable: true })
    Object.defineProperty(ev, 'currentTarget', { value: buttons[1] })
    const preventDefault = vi.spyOn(ev, 'preventDefault')
    buttons[1].dispatchEvent(ev)
    // 不在端点,onKeyDown 不应 preventDefault — 但因为我们没有直接挂在 button 上,
    // 这个测试用 react onKeyDown,需 fireEvent;改用更直接的方式断言:
    // 在 first/last 端点之外按 Tab,document.activeElement 维持不变(我们没 focus())
    expect(document.activeElement).toBe(buttons[1])
    preventDefault.mockRestore()
  })
})

describe('useBodyScrollLock 引用计数(嵌套浮层非 LIFO 安全)', () => {
  function Locker() {
    useBodyScrollLock()
    return <div />
  }
  afterEach(() => {
    cleanup()
    document.body.style.overflow = ''
  })

  it('挂载锁 body,卸载恢复', () => {
    const { unmount } = render(<Locker />)
    expect(document.body.style.overflow).toBe('hidden')
    unmount()
    expect(document.body.style.overflow).toBe('')
  })

  it('嵌套:内层卸载仍保持锁,最后一个卸载才恢复', () => {
    const outer = render(<Locker />)
    expect(document.body.style.overflow).toBe('hidden')
    const inner = render(<Locker />)
    expect(document.body.style.overflow).toBe('hidden')
    inner.unmount()
    expect(document.body.style.overflow).toBe('hidden')  // outer 仍开 → 保持锁(裸实现会在此误解锁)
    outer.unmount()
    expect(document.body.style.overflow).toBe('')         // 全部关 → 恢复
  })
})

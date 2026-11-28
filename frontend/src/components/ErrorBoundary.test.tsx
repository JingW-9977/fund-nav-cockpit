/** @vitest-environment jsdom */
// v1.6.18:ErrorBoundary 单测 —— 捕获子树渲染抛错 → 降级 UI → 重试恢复。

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import ErrorBoundary from './ErrorBoundary'

function Boom({ crash, msg = 'boom' }: { crash: boolean; msg?: string }) {
  if (crash) throw new Error(msg)
  return <div>子组件正常</div>
}

describe('ErrorBoundary', () => {
  beforeEach(() => {
    // React 渲染抛错会经 console.error 打印(含 componentDidCatch 自身的),静音以免污染测试输出。
    vi.spyOn(console, 'error').mockImplementation(() => {})
  })
  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
  })

  it('正常子组件直接透传渲染,不出降级 UI', () => {
    render(<ErrorBoundary><Boom crash={false} /></ErrorBoundary>)
    expect(screen.getByText('子组件正常')).toBeTruthy()
    expect(screen.queryByRole('alert')).toBeNull()
  })

  it('子组件抛错 → 展示降级 UI，但不向用户暴露原始错误信息', () => {
    render(<ErrorBoundary><Boom crash msg="炸了" /></ErrorBoundary>)
    expect(screen.getByRole('alert')).toBeTruthy()
    expect(screen.queryByText('炸了')).toBeNull()
    expect(screen.getByRole('button', { name: '重试' })).toBeTruthy()
    expect(screen.queryByText('子组件正常')).toBeNull()
  })

  it('label 透出到降级标题', () => {
    render(<ErrorBoundary label="详情内容"><Boom crash /></ErrorBoundary>)
    expect(screen.getByText(/详情内容/)).toBeTruthy()
  })

  it('点「重试」后错误已消除 → 子树恢复渲染', () => {
    const { rerender } = render(<ErrorBoundary><Boom crash /></ErrorBoundary>)
    expect(screen.getByRole('alert')).toBeTruthy()
    // 先去掉抛错条件(此时边界仍显示 fallback,error state 未清)
    rerender(<ErrorBoundary><Boom crash={false} /></ErrorBoundary>)
    expect(screen.queryByText('子组件正常')).toBeNull()
    // 点重试 → reset → 重渲染子树(已不抛)→ 恢复
    fireEvent.click(screen.getByText('重试'))
    expect(screen.getByText('子组件正常')).toBeTruthy()
    expect(screen.queryByRole('alert')).toBeNull()
  })
})

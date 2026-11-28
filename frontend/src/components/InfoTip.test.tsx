/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import InfoTip from './InfoTip'

afterEach(cleanup)

describe('InfoTip 口径说明(v1.13.3)', () => {
  it('点开显示浮层并关联读屏描述，再点收起；未展开时悬停提示同文', () => {
    render(<InfoTip label="总资产" text="按各基金最近官方净值计算" />)
    const button = screen.getByRole('button', { name: '总资产说明' })
    expect(button.getAttribute('aria-expanded')).toBe('false')
    expect(button.getAttribute('title')).toBe('按各基金最近官方净值计算')
    expect(screen.queryByRole('tooltip')).toBeNull()
    fireEvent.click(button)
    const tip = screen.getByRole('tooltip')
    expect(tip.textContent).toBe('按各基金最近官方净值计算')
    expect(button.getAttribute('aria-expanded')).toBe('true')
    expect(button.getAttribute('aria-describedby')).toBe(tip.id)
    fireEvent.click(button)
    expect(screen.queryByRole('tooltip')).toBeNull()
  })

  it('浮层越出视口左缘时向右挪回(留 8px)，收起后复位', () => {
    const spy = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return { left: this.classList.contains('info-tip-pop') ? -40 : 0, right: 200, top: 0, bottom: 0, width: 240, height: 20, x: -40, y: 0, toJSON: () => ({}) } as DOMRect
    })
    render(<InfoTip label="持有收益" text="说明" align="end" />)
    const button = screen.getByRole('button', { name: '持有收益说明' })
    fireEvent.click(button)
    expect(screen.getByRole('tooltip').style.transform).toBe('translateX(48px)')
    fireEvent.click(button)
    fireEvent.click(button)
    expect(screen.getByRole('tooltip').style.transform).toBe('translateX(48px)')
    spy.mockRestore()
  })

  it('按 Esc 或点浮层外收起；点击不冒泡到外层可点卡片', () => {
    let outerClicks = 0
    render(
      <div>
        <div role="button" tabIndex={0} onClick={() => { outerClicks += 1 }}><InfoTip label="市场分布" text="说明" align="end" /></div>
        <span data-testid="outside">外面</span>
      </div>,
    )
    const button = screen.getByRole('button', { name: '市场分布说明' })
    fireEvent.click(button)
    expect(outerClicks).toBe(0)
    expect(button.parentElement?.className).toBe('info-tip is-end')
    fireEvent.keyDown(document, { key: 'Escape' })
    expect(screen.queryByRole('tooltip')).toBeNull()
    fireEvent.click(button)
    fireEvent.pointerDown(screen.getByTestId('outside'))
    expect(screen.queryByRole('tooltip')).toBeNull()
  })
})

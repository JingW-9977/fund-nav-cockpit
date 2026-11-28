/** @vitest-environment jsdom */
// v1.10.17(T58):空态大图标改内联 SVG(ReactNode),字符串仍兼容。
import { render } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import EmptyState from './EmptyState'
import { Icon } from './icons'

describe('EmptyState', () => {
  it('SVG 图标 aria-hidden、尺寸 40,标题 / 说明照常', () => {
    const { container } = render(<EmptyState icon={<Icon name="briefcase" size={40} />} title="暂无持仓" hint="买入后展示" />)
    const svg = container.querySelector('.empty-icon svg[data-icon="briefcase"]')
    expect(svg?.getAttribute('aria-hidden')).toBe('true')
    expect(svg?.getAttribute('width')).toBe('40')
    expect(container.querySelector('.empty-title')?.textContent).toBe('暂无持仓')
    expect(container.querySelector('.empty-hint')?.textContent).toBe('买入后展示')
  })

  it('字符串图标仍兼容(老调用)', () => {
    const { container } = render(<EmptyState icon="—" title="T" />)
    expect(container.querySelector('.empty-icon')?.textContent).toBe('—')
  })
})

/** @vitest-environment jsdom */
// #7 a11y:可排序表头可点元素改用原生 <button> —— 键盘可聚焦 + Enter/Space 触发排序
// (由浏览器对 <button> 的原生处理保证,故测试只锚定"确实是 type=button 的原生按钮 +
// 点击触发 onSort + aria-sort 留在 <th>"这些结构契约;Enter/Space→click 是 jsdom 不模拟、
// 浏览器原生行为,不在此断言以免测假象)。
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import SortTh from './SortTh'
import type { SortState } from '../useSort'

// SortTh 必须在 <table> 上下文里才是合法 DOM。
function renderTh(sort: SortState, onSort = vi.fn()) {
  const r = render(
    <table>
      <thead>
        <tr>
          <SortTh label="估值涨跌" sortKey="est_rate" sort={sort} onSort={onSort} />
        </tr>
      </thead>
    </table>,
  )
  return { onSort, ...r }
}

describe('SortTh 可排序表头', () => {
  afterEach(() => cleanup())

  it('渲染原生 button(type=button,键盘可聚焦)+ aria-sort 留在 th', () => {
    const { container } = renderTh({ key: null, dir: 'desc' })
    const btn = screen.getByRole('button', { name: '估值涨跌' })
    expect(btn.tagName).toBe('BUTTON')
    expect(btn.getAttribute('type')).toBe('button')
    // aria-sort 在 <th>,未激活为 none
    const th = container.querySelector('th.sortable')
    expect(th?.getAttribute('aria-sort')).toBe('none')
  })

  it('点击 button → 触发 onSort(sortKey)', () => {
    const { onSort } = renderTh({ key: null, dir: 'desc' })
    fireEvent.click(screen.getByRole('button', { name: '估值涨跌' }))
    expect(onSort).toHaveBeenCalledWith('est_rate')
  })

  it('激活态 → aria-sort + 方向指示符(▲ 升 / ▼ 降)', () => {
    const { container } = renderTh({ key: 'est_rate', dir: 'asc' })
    const th = container.querySelector('th.sortable')
    expect(th?.getAttribute('aria-sort')).toBe('ascending')
    expect(container.querySelector('.sort-ind')?.textContent).toBe('▲')

    cleanup()
    const { container: c2 } = renderTh({ key: 'est_rate', dir: 'desc' })
    expect(c2.querySelector('th.sortable')?.getAttribute('aria-sort')).toBe('descending')
    expect(c2.querySelector('.sort-ind')?.textContent).toBe('▼')
  })

  it('不可比较的列禁用按钮并解释原因，不显示旧排序箭头', () => {
    renderTh({ key: 'est_rate', dir: 'desc' })
    // renderTh 的固定列不是 today；直接用同一组件契约渲染一张表。
    cleanup()
    render(
      <table><thead><tr>
        <SortTh label="当日收益" sortKey="today_amt" sort={{ key: 'today_amt', dir: 'desc' }} onSort={vi.fn()} disabled disabledReason="可显示收益金额少于 2 只，暂无可比较数据" />
      </tr></thead></table>,
    )
    const button = screen.getByRole('button', { name: '当日收益' })
    expect((button as HTMLButtonElement).disabled).toBe(true)
    expect(button.getAttribute('title')).toBe('可显示收益金额少于 2 只，暂无可比较数据')
    expect(document.querySelector('.sort-ind')).toBeNull()
  })
})

/** @vitest-environment jsdom */
// v1.9.4 #5:行级键盘守卫 —— 行容器 onKeyDown 只在焦点落在行本身时开详情抽屉。
// 行内子控件(checkbox / 收益标签按钮 / ⋯)的 Enter/Space 冒泡到行容器时,不判
// e.target 会既触发子控件又开抽屉(click 路径有 stopPropagation,键盘路径没有)。
import { fireEvent, render } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { Position } from '../../../api/types'
import type { FundsRow } from '../types'
import FundsDesktopTable from './FundsDesktopTable'
import FundsMobileList from './FundsMobileList'

const fund = { code: '998208', name: '示例日本股票(QDII)A', region: 'QDII' } as unknown as FundsRow

const pos = {
  code: '998208',
  official_daily_pnl: -136.24,
  official_daily_pnl_status: 'confirmed_today',
  estimated_daily_pnl: -159.85,
  daily_pnl_error: 23.61,
} as unknown as Position

function renderDesktop(onSelect: (f: FundsRow) => void, canSelect = true) {
  return render(
    <FundsDesktopTable
      sorted={[fund]}
      posMap={{ [fund.code]: pos }}
      watchMeta={{}}
      visibleCols={['today']}
      sort={{ key: null, dir: 'asc' }}
      toggle={() => {}}
      selCodes={new Set()}
      allSelected={false}
      toggleSel={() => {}}
      toggleSelAll={() => {}}
      canSelect={canSelect}
      canReorder={false}
      dragCode={null}
      setDragCode={() => {}}
      onReorder={() => {}}
      mask={false}
      profitAmt={false}
      riskFilter={null}
      toggleRisk={() => {}}
      onSelect={onSelect}
      onOpenAction={() => {}}
      onOpenDailyPnl={() => {}}
    />,
  )
}

describe('行级键盘守卫(桌面表格)', () => {
  it('焦点在行本身按 Enter → 开抽屉', () => {
    const onSelect = vi.fn()
    const { container } = renderDesktop(onSelect)
    fireEvent.keyDown(container.querySelector('tr.fund-row')!, { key: 'Enter' })
    expect(onSelect).toHaveBeenCalledWith(fund)
  })

  it('焦点在行内子控件(checkbox / 收益标签按钮)按 Enter/Space 冒泡 → 不开抽屉', () => {
    const onSelect = vi.fn()
    const { container } = renderDesktop(onSelect)
    const row = container.querySelector('tr.fund-row')!
    const checkbox = row.querySelector('input[type="checkbox"]')!
    const pnlBtn = row.querySelector('.tag-pnl-official')!
    // fireEvent.keyDown(child) 会沿 DOM 冒泡到行容器,target=child
    fireEvent.keyDown(checkbox, { key: ' ' })
    fireEvent.keyDown(pnlBtn, { key: 'Enter' })
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('read_only 关闭批量选择能力时不渲染无用途 checkbox 列', () => {
    const { container } = renderDesktop(vi.fn(), false)
    expect(container.querySelector('input[type="checkbox"]')).toBeNull()
    expect(container.querySelector('th.col-sel')).toBeNull()
  })
})

describe('行级键盘守卫(移动列表)', () => {
  function renderMobile(onSelect: (f: FundsRow) => void) {
    return render(
      <FundsMobileList
        sorted={[fund]}
        posMap={{ [fund.code]: pos }}
        mask={false}
        onSelect={onSelect}
        onOpenAction={() => {}}
        onOpenDailyPnl={() => {}}
      />,
    )
  }

  it('焦点在行容器按 Space → 开抽屉;子按钮 Enter 冒泡 → 不开', () => {
    const onSelect = vi.fn()
    const { container } = renderMobile(onSelect)
    const row = container.querySelector('.mrow')!
    fireEvent.keyDown(row, { key: ' ' })
    expect(onSelect).toHaveBeenCalledTimes(1)
    const btn = row.querySelector('button')
    if (btn) {
      fireEvent.keyDown(btn, { key: 'Enter' })
      expect(onSelect).toHaveBeenCalledTimes(1)
    }
  })
})

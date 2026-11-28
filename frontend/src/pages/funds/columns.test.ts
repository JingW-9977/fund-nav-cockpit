import { describe, expect, it } from 'vitest'

import { applicableColumns, holdingColumnsApplicable } from './columns'
import { DEFAULT_COLS } from './constants'
import { marketTabKey } from './market'

describe('持仓类列适用性', () => {
  const rows = [{ code: 'A' }, { code: 'B' }]

  it('自选页恒收起持仓类列，即使本地保存过这些列', () => {
    expect(holdingColumnsApplicable('watch', rows, { A: {} })).toBe(false)
    expect(applicableColumns(['est_rate', 'today', 'pnl', 'market_val', 'status', 'nav'], false))
      .toEqual(['est_rate', 'status', 'nav'])
  })

  it('持仓页与市场页保留用户列设置', () => {
    expect(holdingColumnsApplicable('holding', [], {})).toBe(true)
    expect(holdingColumnsApplicable(marketTabKey('海外'), [], {})).toBe(true)
    expect(applicableColumns(DEFAULT_COLS, true)).toEqual(DEFAULT_COLS)
  })

  it('自定义分组按当前行判断：无持仓行收起，含持仓或今日已卖行保留', () => {
    expect(holdingColumnsApplicable('观察', rows, {})).toBe(false)
    expect(holdingColumnsApplicable('观察', rows, { B: { cleared_today: true } })).toBe(true)
  })
})

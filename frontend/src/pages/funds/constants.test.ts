import { describe, expect, it } from 'vitest'

import { ALL_COL_KEYS, COL_GROUPS, COL_META, ESSENTIAL_COL_KEYS, SORT_GROUPS, SORT_KEYS } from './constants'

describe('显示列分组契约', () => {
  it('三组只提供可切换项，固定项与可切换项完整覆盖全部列', () => {
    const grouped = COL_GROUPS.flatMap((group) => group.keys)
    expect(COL_GROUPS.map((group) => group.label)).toEqual(['常用', '估值诊断', '持仓明细'])
    expect(new Set(grouped).size).toBe(grouped.length)
    expect(grouped.some((k) => ESSENTIAL_COL_KEYS.has(k))).toBe(false)
    expect(new Set([...grouped, ...ESSENTIAL_COL_KEYS])).toEqual(new Set(ALL_COL_KEYS))
  })
})

describe('排序分组契约', () => {
  it('排序项对应列表信息，并覆盖所有可点排序的表头', () => {
    const grouped = SORT_GROUPS.flatMap((group) => group.fields)
    const expectedOrder = [
      'est_rate', 'today_amt', 'pnl_rate', 'daily_pnl_error',
      'market_val', 'weight_pct', 'name',
    ]
    const independentlySortable = [
      'name',
      ...Object.values(COL_META).flatMap((meta) => meta.sortKey ? [meta.sortKey] : []),
    ]
    expect(SORT_GROUPS.map((group) => group.label)).toEqual(['收益', '持仓', '基金信息'])
    expect(grouped.map((field) => field.key)).toEqual(expectedOrder)
    expect(new Set(grouped.map((field) => field.key)).size).toBe(grouped.length)
    expect(SORT_KEYS).toEqual(new Set(expectedOrder))
    for (const key of independentlySortable) expect(SORT_KEYS.has(key)).toBe(true)
  })
})

import { describe, expect, it } from 'vitest'
import type { FundsRow, WatchMeta } from './types'
import { buildTrackedSearchRows, positionsForDisplay } from './trackedSearch'

describe('已有基金搜索索引', () => {
  it('没有首笔净值仍保留持仓身份，既有行和自选不变，统计表不补金额', () => {
    const meta = { name: '新持仓', has_position: true, desc: '', tags: [], group: '', dca: null }
    const watch = { A: meta, B: { ...meta, has_position: false } }
    const actual = {}
    const display = positionsForDisplay(actual, watch)
    expect(display.A).toMatchObject({
      name: '新持仓', unpriced: true, refresh_pending: false, shares: null, market_val: null, pnl_rate: null,
    })
    expect(positionsForDisplay(actual, watch, true).A).toMatchObject({
      refresh_pending: true, pending_buy_amount: null, shares: null,
    })
    expect(display.B).toBeUndefined()
    expect(actual).toEqual({})
    const ready = { ...display.A, refresh_pending: false, shares: 100 }
    expect(positionsForDisplay({ A: ready }, watch).A).toBe(ready)
  })

  it('持仓和跨 tab 自选都可查，估值缺失的零份额自选仍可打开详情', () => {
    const held = { code: '018229', name: '持仓基金' } as FundsRow
    const watchMeta: Record<string, WatchMeta> = {
      '018229': { name: '持仓基金', has_position: true, desc: '', tags: [], group: '', dca: null },
      '160213': { name: '未估值自选', has_position: false, desc: '', tags: [], group: '', dca: null,
        region: 'overseas', pending_buy_count: 1 },
    }
    const tracked = buildTrackedSearchRows([held], watchMeta)
    expect(tracked.size).toBe(2)
    expect(tracked.get('018229')).toBe(held)
    const missing = tracked.get('160213')
    expect(missing?.name).toBe('未估值自选')
    expect(missing?.actual).toBeNull()
    expect(missing?.market_val).toBeNull()
    expect(missing?.pending_buy_count).toBe(1)
    expect(missing?.code).toBe('160213')
  })
})

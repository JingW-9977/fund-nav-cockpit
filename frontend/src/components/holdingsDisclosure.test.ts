import { describe, expect, it } from 'vitest'

import type { HoldingsPayload } from '../api/types'
import { describeHoldingsDisclosure } from './holdingsDisclosure'

// v1.9.40 UI-COPY:「只披露少量 / 解析丢失 / 抓取失败」必须靠后端三字段区分,
// 不许拿 stocks.length 反推(旧行为把三种情况讲成同一句「暂无持仓披露」)。

const base = (over: Partial<HoldingsPayload> = {}): HoldingsPayload => ({
  code: '018229', stocks: [], ...over,
})

const stocks = (n: number) => Array.from({ length: n }, (_, i) => ({
  code: `60000${i}`, name: `股票${i}`, industry: '', position_pct: 1, change: 0, change_type: '',
}))

describe('describeHoldingsDisclosure', () => {
  it('满十只:不额外解释', () => {
    const d = describeHoldingsDisclosure(base({
      stocks: stocks(10), fetch_status: 'ok', source_count: 10, parsed_count: 10,
    }))
    expect(d.kind).toBe('full')
    expect(d.note).toBeNull()
  })

  it('上游只披露少量(FOF 常见):讲清是"只披露这么多",不是数据坏了', () => {
    const d = describeHoldingsDisclosure(base({
      stocks: stocks(3), fetch_status: 'ok', source_count: 3, parsed_count: 3,
    }))
    expect(d.kind).toBe('partial')
    expect(d.note).toBe('上游本期仅披露 3 只')
  })

  it('解析丢行:两个计数都报出来,与"只披露少量"分开', () => {
    const d = describeHoldingsDisclosure(base({
      stocks: stocks(7), fetch_status: 'ok', source_count: 10, parsed_count: 7,
    }))
    expect(d.kind).toBe('parse_loss')
    expect(d.note).toContain('上游披露 10 只')
    expect(d.note).toContain('仅解析到 7 只')
  })

  it('上游正常应答但本期 0 行:是"未披露",不是"没取到"', () => {
    const d = describeHoldingsDisclosure(base({ fetch_status: 'ok', source_count: 0, parsed_count: 0 }))
    expect(d.kind).toBe('empty')
    expect(d.note).toBe('上游本期未披露到个股')
  })

  it('限流与接口异常各自成句,且都提示可重试', () => {
    const throttled = describeHoldingsDisclosure(base({ fetch_status: 'throttled', source_count: 0, parsed_count: 0 }))
    expect(throttled.kind).toBe('throttled')
    expect(throttled.note).toContain('上游限流')
    const unavailable = describeHoldingsDisclosure(base({ fetch_status: 'unavailable', source_count: 0, parsed_count: 0 }))
    expect(unavailable.kind).toBe('unavailable')
    expect(unavailable.note).toContain('接口异常')
  })

  it('旧 payload 无三字段:落 unknown 不出文案(不拿 stocks.length 反推)', () => {
    expect(describeHoldingsDisclosure(base({ stocks: stocks(3) }))).toEqual({ kind: 'unknown', note: null })
    expect(describeHoldingsDisclosure(null)).toEqual({ kind: 'unknown', note: null })
  })

  it('计数字段类型不对(负数 / 非数)时也落 unknown,不编文案', () => {
    expect(describeHoldingsDisclosure(base({
      fetch_status: 'ok', source_count: -1, parsed_count: 0,
    })).kind).toBe('unknown')
    expect(describeHoldingsDisclosure(base({
      fetch_status: 'ok', source_count: 5, parsed_count: undefined,
    })).kind).toBe('unknown')
  })
})

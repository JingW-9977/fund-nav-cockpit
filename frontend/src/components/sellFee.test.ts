import { describe, expect, it } from 'vitest'

import { formatFeePercent, sellFeeClause } from './sellFee'

// 卖出 toast 的赎回费率子句：显示锁定费率与依据，非精确依据附后端说明(只陈述、不命令)。

describe('formatFeePercent', () => {
  it.each([
    [0.0087566, '0.876%'],
    [0.005, '0.5%'],
    [0.015, '1.5%'],
    [0.0013636, '0.136%'],
    [0, '0%'],
  ])('%s → %s', (rate, text) => {
    expect(formatFeePercent(rate)).toBe(text)
  })
})

describe('sellFeeClause', () => {
  it('本基金费率表 + 先进先出：只显示费率与依据', () => {
    expect(sellFeeClause({ fee_rate: '0.0087566', fee_basis: 'fund_schedule_fifo', fee_note: null }))
      .toBe(' · 赎回费率 0.876%（依据：本基金费率表·先进先出）')
  })

  it('互认按渠道阶梯加权，不显示境内基金费率表', () => {
    expect(sellFeeClause({ fee_rate: '0.005', fee_basis: 'channel_schedule_fifo' }))
      .toBe(' · 赎回费率 0.5%（依据：渠道阶梯费率·先进先出）')
  })

  it('非精确依据：附上后端说明', () => {
    expect(sellFeeClause({
      fee_rate: '0.0025', fee_basis: 'generic_first_buy',
      fee_note: '买入流水无法与当前份额逐批对应，按首笔买入日与通用费率档估算',
    })).toBe(' · 赎回费率 0.25%（依据：通用费率档·按首笔买入日；买入流水无法与当前份额逐批对应，按首笔买入日与通用费率档估算）')
  })

  it('场内交易按 0', () => {
    expect(sellFeeClause({ fee_rate: '0', fee_basis: 'exchange_traded', fee_note: '场内交易份额不收赎回费，按 0 计' }))
      .toBe(' · 赎回费率 0%（依据：场内交易；场内交易份额不收赎回费，按 0 计）')
  })

  it('未知依据原样显示', () => {
    expect(sellFeeClause({ fee_rate: '0.005', fee_basis: 'future_basis' })).toBe(' · 赎回费率 0.5%（依据：future_basis）')
  })

  it.each([undefined, null, {}, { fee_rate: '' }, { fee_rate: 'abc' }, { fee_rate: '-0.1' }])(
    '没有可用费率 → 空串 (%j)', (resp) => {
      expect(sellFeeClause(resp as never)).toBe('')
    })
})

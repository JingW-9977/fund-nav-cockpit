import { describe, expect, it } from 'vitest'
import { incomparableReasonLabel } from './incomparableReasons'

describe('incomparableReasons', () => {
  it('已登记的拦截原因给中文文案，未知原因原样显示', () => {
    expect(incomparableReasonLabel('multi_session_target')).toBe('多场目标不可比')
    expect(incomparableReasonLabel('fx_close_recovery')).toBe('汇率收盘回补')
    expect(incomparableReasonLabel('fx_neutral_reference')).toBe('假期汇率参考态')
    expect(incomparableReasonLabel('overnight_identity_unverified')).toBe('隔夜身份未证实')
    expect(incomparableReasonLabel('session_calendar_unknown')).toBe('交易日历未覆盖')
    expect(incomparableReasonLabel('market_closed_zero_capture')).toBe('休市当天的占位 0，不是有效估值')
    // 未登记的原因(含原型链上的名字)给通用中文，不露内部代号
    expect(incomparableReasonLabel('brand_new_block')).toBe('其他原因，暂不可比')
    expect(incomparableReasonLabel('constructor')).toBe('其他原因，暂不可比')
  })
})

import { describe, expect, it } from 'vitest'
import type { PortfolioReturnsPayload } from '../../../api/types'
import { degradedNotes, groupDegraded } from './returnsQuality'

type Quality = PortfolioReturnsPayload['quality']
const quality = (over: Partial<Quality> = {}): Quality => ({
  precision: 'inferred', degraded_codes: Object.keys(over.degraded_reasons ?? {}), degraded_reasons: {},
  nav_unavailable_codes: [], earnings_degraded_codes: [], ...over,
})
const labels = (over: Partial<Quality>) => degradedNotes(quality(over)).map((note) => note.label)

describe('收益曲线降级原因分类', () => {
  it.each([
    ['nav_history_unavailable', '官方净值资料不足 1 只'],
    ['nav_history_unavailable_fallback_exposure', '官方历史不足 1 只'],
    ['opening_shares_inferred', '流水或份额近似 1 只'],
    ['transactions_do_not_reconcile', '流水或份额近似 1 只'],
    ['cash_flow_date_adjusted', '流水或份额近似 1 只'],
    ['dividend_reinvestment_inferred', '流水或份额近似 1 只'],
    ['cash_flow_nav_missing', '交易日净值缺失 1 只'],
    ['history_entry_invalid', '流水不完整 1 只'],
    ['missing_timeline_anchor', '流水不完整 1 只'],
    ['brand_new_reason', '部分数据近似或缺失 1 只'],
    ['constructor', '部分数据近似或缺失 1 只'],
  ])('%s → %s', (reason, label) => {
    expect(labels({ degraded_reasons: { A: reason } })).toEqual([label])
  })

  it('互认待核由专用提示说明，不在这里重复', () => {
    expect(labels({ degraded_reasons: { A: 'mutual_return_unverified' } })).toEqual([])
    expect(labels({ degraded_codes: ['A'], degraded_reasons: {}, mutual_gap_codes: ['A'] })).toEqual([])
  })

  it('同一只基金在多份名单里只计一次；确有两种原因时分别说明', () => {
    const both = { nav_unavailable_codes: ['A'], degraded_reasons: { A: 'nav_history_unavailable' } }
    expect(labels(both)).toEqual(['官方净值资料不足 1 只'])
    expect(labels({ ...both, earnings_degraded_codes: ['A'] })).toEqual(['官方净值资料不足 1 只', '流水或份额近似 1 只'])
    expect(labels({ precision: 'unavailable', nav_unavailable_codes: ['A'], degraded_reasons: { A: 'history_entry_invalid' } }))
      .toEqual(['官方净值资料不足 1 只', '流水不完整 1 只'])
    expect(labels({ degraded_reasons: { A: 'cash_flow_nav_missing' }, mutual_gap_codes: ['A'] })).toEqual(['交易日净值缺失 1 只'])
  })

  it('多种原因共存时各计各的，说明里不出现内部代号', () => {
    const mixed = quality({
      precision: 'unavailable', earnings_degraded_codes: ['C', 'D'], nav_unavailable_codes: ['A', 'B'],
      degraded_reasons: {
        A: 'nav_history_unavailable', B: 'nav_history_unavailable_fallback_exposure', C: 'opening_shares_inferred',
        D: 'transactions_do_not_reconcile', E: 'cash_flow_nav_missing', F: 'raw_unknown_code',
      },
    })
    expect(groupDegraded(mixed)).toEqual({ navMissing: 1, navFallback: 1, cashFlowNav: 1, approximate: 2, unreadable: 0, unknown: 1 })
    expect(degradedNotes(mixed).map((n) => n.label + n.detail).join('')).not.toMatch(/[a-z]+_[a-z]+/)
  })

  it('精确结果或没有数据时没有说明', () => {
    expect(labels({ precision: 'exact' })).toEqual([])
    expect(degradedNotes(null)).toEqual([])
  })
})

import { describe, expect, it } from 'vitest'

import { formatMarketAlert, marketStatusAt, QUOTE_DELAY_ALERT_MS, relevantQuotesLive, staleMarketAlert } from './Funds'
import type { MarketTimes } from '../api/types'

// 本轮 monitor 计算市场状态的时钟(market_times.as_of)与同轮行情快照发布时间(snapshot.as_of)都是服务器时间。
const BUILT = new Date('2026-10-13T05:45:00Z')   // 北京 13:45:00
const snap = (asOfMsBeforeBuild: number, over: Partial<{ as_of: string | null; degraded: boolean }> = {}) => ({
  as_of: new Date(BUILT.getTime() - asOfMsBeforeBuild).toISOString(), age_ms: 999_999, seq: 1, source: 'stream',
  stale: true, degraded: false, ...over,
})

describe('v1.12.22 行情条异常提示', () => {
  it('状态计算时交易中、行情只旧了几秒：不提示(与响应时快照年龄、页面发布时间无关)', () => {
    expect(formatMarketAlert(snap(19_000), BUILT, true)).toBeNull()
  })

  it('状态计算时交易中、行情已超过 1 分钟未更新：提示延迟，按整分钟取整', () => {
    const alert = formatMarketAlert(snap(QUOTE_DELAY_ALERT_MS * 2 + 30_000), BUILT, true)
    expect(alert?.text).toBe('行情延迟 2 分钟')
    expect(alert?.title).toMatch(/^本轮估值计算时（.+）正值交易时段，行情已超过 1 分钟未更新；行情快照 /)
  })

  it('Review R2 / R3：只描述同一轮 monitor 那一刻——午休 / 收盘时算出的数据再旧也不提示，不推断当前', () => {
    expect(formatMarketAlert(snap(743_000), BUILT, false)).toBeNull()
  })

  it('覆盖不完整不论时段都如实提示', () => {
    expect(formatMarketAlert(snap(0, { degraded: true }), BUILT, false)?.text).toBe('行情覆盖不完整')
  })

  it('缺快照、缺快照发布时间或缺状态时钟(旧后端 / 旧快照)时不提示延迟', () => {
    expect(formatMarketAlert(null, BUILT, true)).toBeNull()
    expect(formatMarketAlert(snap(120_000, { as_of: null }), BUILT, true)).toBeNull()
    expect(formatMarketAlert(snap(120_000), null, true)).toBeNull()
  })

  it('marketStatusAt 解析 market_times.as_of，缺失或不可解析为 null', () => {
    expect(marketStatusAt({ as_of: '2026-10-13T11:29:50+08:00' } as MarketTimes)?.toISOString()).toBe('2026-10-13T03:29:50.000Z')
    expect(marketStatusAt({} as MarketTimes)).toBeNull()
    expect(marketStatusAt({ as_of: 'not-a-time' } as MarketTimes)).toBeNull()
    expect(marketStatusAt(null)).toBeNull()
  })

  it('交易时段判定只看持仓 / 自选所在市场(状态取自同一轮 monitor)', () => {
    const mt = {
      cn: { status: '午休', text: '午休', indices: [] },
      hk: { status: '交易中', text: '交易中 13:05', indices: [] },
      us: { status: '已休市', text: '已休市', indices: [] },
    } as unknown as MarketTimes
    expect(relevantQuotesLive(mt, ['cn', 'us'])).toBe(false)
    expect(relevantQuotesLive(mt, ['cn', 'hk'])).toBe(true)
    expect(relevantQuotesLive(null, ['cn'])).toBe(false)
  })
})

describe('休市与行情陈旧分开提示', () => {
  const slot = (status: string, quote_stale = false) => ({ status, text: status, ...(quote_stale ? { quote_stale } : {}) })
  const times = (over: Partial<MarketTimes>) => ({
    cn: slot('已休市'), hk: slot('已休市'), us: slot('已休市'), jp: slot('已休市'), gold: slot('实时'), ...over,
  }) as MarketTimes

  it('港股半日市收盘后只看港股的持仓不提示延迟;A 股仍在交易时只覆盖 A 股', () => {
    const halfDay = times({ cn: slot('交易中') })
    expect(relevantQuotesLive(halfDay, ['hk'])).toBe(false)
    expect(formatMarketAlert(snap(QUOTE_DELAY_ALERT_MS * 3), BUILT, relevantQuotesLive(halfDay, ['hk', 'us']))).toBeNull()
    expect(relevantQuotesLive(halfDay, ['cn', 'hk'])).toBe(true)
  })

  it('正常开市但指数行情停在旧日期:点名对应市场;休市、不相关或已跟上的市场不提', () => {
    const stale = times({ cn: slot('交易中', true), hk: slot('交易中', true), us: slot('已休市', true) })
    expect(staleMarketAlert(stale, ['cn', 'hk', 'us', 'gold'])?.text).toBe('A股、港股行情未更新')
    expect(staleMarketAlert(stale, ['hk'])?.title).toBe('港股今天正常开市，指数行情仍停在更早的交易日')
    expect(staleMarketAlert(stale, ['us'])).toBeNull()
    expect(staleMarketAlert(times({ hk: slot('交易中') }), ['hk'])).toBeNull()
    expect(staleMarketAlert(null, ['cn'])).toBeNull()
  })
})

/** @vitest-environment jsdom */
// v1.6.13:市场指数轮播偏好的数据模型 —— 纯函数(reorder/applyOrder/默认选择)+ hook 持久化。
import { act, renderHook } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import type { MarketTimes } from '../../api/types'
import {
  anyMarketTrading, applyOrder, buildAllIndices, defaultSelection, isSlotTrading, isTickTrading,
  marketsFromRegions, reorder, useMarketIndexPrefs,
} from './useMarketIndexPrefs'

const MT: MarketTimes = {
  cn: { status: '交易中', text: 'A股交易中', indices: [
    { name: '上证指数', price: 3024.1, change_pct: -0.8 },
    { name: '深证成指', price: 9800, change_pct: 0.3 },
  ] },
  hk: { status: '交易中', text: '港股交易中', indices: [{ name: '恒生指数', price: 17021, change_pct: 0.3 }] },
  us: { status: '已休市', text: '美股休市', indices: [{ name: '纳斯达克', price: 15990, change_pct: 1.1 }] },
  gold: { status: '实时', text: '', indices: [{ name: '黄金', price: 2032.5, change_pct: -0.2 }] },
}

describe('reorder', () => {
  it('把 from 位置移到 to', () => {
    expect(reorder(['a', 'b', 'c', 'd'], 0, 2)).toEqual(['b', 'c', 'a', 'd'])
  })
  it('反向移动', () => {
    expect(reorder(['a', 'b', 'c', 'd'], 3, 1)).toEqual(['a', 'd', 'b', 'c'])
  })
  it('原地 / 越界 → 原样返回', () => {
    expect(reorder(['a', 'b'], 1, 1)).toEqual(['a', 'b'])
    expect(reorder(['a', 'b'], -1, 0)).toEqual(['a', 'b'])
    expect(reorder(['a', 'b'], 0, 5)).toEqual(['a', 'b'])
  })
})

describe('buildAllIndices', () => {
  it('按 MARKETS 序拍平,带市场标签', () => {
    const all = buildAllIndices(MT)
    expect(all.map((x) => x.name)).toEqual(['上证指数', '深证成指', '恒生指数', '纳斯达克', '黄金'])
    expect(all[0].marketLabel).toBe('A股')
    expect(all[2].marketLabel).toBe('港股')
  })
  it('null → 空数组', () => {
    expect(buildAllIndices(null)).toEqual([])
    expect(buildAllIndices(undefined)).toEqual([])
  })
})

describe('marketsFromRegions', () => {
  it('region → market(A→cn / HK→hk / US,QDII→us / GOLD→gold)', () => {
    expect(marketsFromRegions(['A', 'QDII']).sort()).toEqual(['cn', 'us'])
    expect(marketsFromRegions(['HK', 'US', 'GOLD']).sort()).toEqual(['gold', 'hk', 'us'])
  })
  it('JP / null / 空 → 无市场(无 jp 指数)', () => {
    expect(marketsFromRegions([null, 'JP', '', undefined]).sort()).toEqual([])
  })
})

describe('defaultSelection', () => {
  it('无相关市场 → 每个市场的首只指数(回退)', () => {
    expect(defaultSelection(buildAllIndices(MT))).toEqual(['上证指数', '恒生指数', '纳斯达克', '黄金'])
    expect(defaultSelection(buildAllIndices(MT), new Set())).toEqual(['上证指数', '恒生指数', '纳斯达克', '黄金'])
  })
  it('UI-COPY:有相关市场 → 每个相关市场只取首只代表指数', () => {
    const all = buildAllIndices(MT)
    expect(defaultSelection(all, new Set(['cn']))).toEqual(['上证指数'])
    expect(defaultSelection(all, new Set(['cn', 'us']))).toEqual(['上证指数', '纳斯达克'])
  })
})

describe('applyOrder', () => {
  it('order 内先按其序,其余补在自然序尾', () => {
    const out = applyOrder(buildAllIndices(MT), ['纳斯达克', '恒生指数'])
    expect(out.map((x) => x.name)).toEqual(['纳斯达克', '恒生指数', '上证指数', '深证成指', '黄金'])
  })
  it('order 含已不存在的名 → 跳过', () => {
    const out = applyOrder(buildAllIndices(MT), ['日经', '黄金'])
    expect(out.map((x) => x.name)).toEqual(['黄金', '上证指数', '深证成指', '恒生指数', '纳斯达克'])
  })
})

describe('useMarketIndexPrefs', () => {
  afterEach(() => localStorage.clear())

  it('默认 tickerItems = 每市场首只', () => {
    const { result } = renderHook(() => useMarketIndexPrefs(MT))
    expect(result.current.tickerItems.map((x) => x.name)).toEqual(['上证指数', '恒生指数', '纳斯达克', '黄金'])
  })

  it('toggleTicker 取消一只 → 退出轮播 + 持久化', () => {
    const { result } = renderHook(() => useMarketIndexPrefs(MT))
    act(() => result.current.toggleTicker('恒生指数'))
    expect(result.current.tickerItems.map((x) => x.name)).toEqual(['上证指数', '纳斯达克', '黄金'])
    expect(JSON.parse(localStorage.getItem('fc-mkt-ticker')!)).not.toContain('恒生指数')
  })

  it('全部取消 → 兜底回默认(折叠条不空白)', () => {
    const { result } = renderHook(() => useMarketIndexPrefs(MT))
    act(() => { ['上证指数', '恒生指数', '纳斯达克', '黄金'].forEach((n) => result.current.toggleTicker(n)) })
    expect(result.current.tickerItems.length).toBeGreaterThan(0)
  })

  it('所有已选指数缺报价时，设置与行情条共用默认项，继续勾选也保留暂缺偏好', () => {
    localStorage.setItem('fc-mkt-ticker', JSON.stringify(['暂缺指数']))
    const { result } = renderHook(() => useMarketIndexPrefs(MT, ['cn']))
    expect([...result.current.selected]).toEqual(['上证指数'])
    expect(result.current.tickerItems.map((ix) => ix.name)).toEqual(['上证指数'])
    act(() => result.current.toggleTicker('上证指数'))
    expect(JSON.parse(localStorage.getItem('fc-mkt-ticker')!)).toEqual(['暂缺指数'])
    act(() => result.current.toggleTicker('深证成指'))
    expect([...result.current.selected]).toEqual(['上证指数', '深证成指'])
    expect(JSON.parse(localStorage.getItem('fc-mkt-ticker')!)).toEqual(['暂缺指数', '上证指数', '深证成指'])
  })

  it('moveIndex 重排 + 持久化 order', () => {
    const { result } = renderHook(() => useMarketIndexPrefs(MT))
    act(() => result.current.moveIndex(0, 2))   // 上证指数 → 第 3 位
    expect(result.current.ordered.map((x) => x.name)).toEqual(['深证成指', '恒生指数', '上证指数', '纳斯达克', '黄金'])
    expect(JSON.parse(localStorage.getItem('fc-mkt-order')!)[2]).toBe('上证指数')
  })

  it('P1-2:relevantMarkets 驱动默认 tickerItems', () => {
    const { result } = renderHook(() => useMarketIndexPrefs(MT, ['cn']))
    expect(result.current.tickerItems.map((x) => x.name)).toEqual(['上证指数'])
  })

  it('已有显式选择不受新默认收窄影响', () => {
    localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '深证成指']))
    const { result } = renderHook(() => useMarketIndexPrefs(MT, ['cn']))
    expect(result.current.tickerItems.map((x) => x.name)).toEqual(['上证指数', '深证成指'])
  })

  it('P1-1:resetPrefs 清自定义回默认', () => {
    const { result } = renderHook(() => useMarketIndexPrefs(MT, ['cn']))
    act(() => result.current.toggleTicker('深证成指'))   // 默认只有上证,显式加入深证
    expect(result.current.tickerItems.map((x) => x.name)).toEqual(['上证指数', '深证成指'])
    act(() => result.current.resetPrefs())
    expect(result.current.tickerItems.map((x) => x.name)).toEqual(['上证指数'])
    expect(localStorage.getItem('fc-mkt-ticker')).toBeNull()
  })
})

// v1.6.45:市场状态判定(中文契约收口)—— 盘中/盘后驱动自动刷新间隔 + marquee 只滚交易中。
describe('isSlotTrading / anyMarketTrading / isTickTrading', () => {
  it('isSlotTrading:仅「交易中」为 true;午休/已休市/实时/缺槽都是 false', () => {
    expect(isSlotTrading({ status: '交易中' })).toBe(true)
    expect(isSlotTrading({ status: '午休' })).toBe(false)
    expect(isSlotTrading({ status: '已休市' })).toBe(false)
    expect(isSlotTrading({ status: '实时' })).toBe(false)
    expect(isSlotTrading({ status: 'open' })).toBe(false)  // 旧前端误用的英文值,确认不再当真
    expect(isSlotTrading(null)).toBe(false)
    expect(isSlotTrading(undefined)).toBe(false)
  })

  it('anyMarketTrading:cn/hk/us/jp 任一交易中 → true;gold「实时」不参与', () => {
    expect(anyMarketTrading(MT)).toBe(true)  // cn/hk 交易中
    expect(anyMarketTrading({
      cn: { status: '已休市', text: '' }, us: { status: '已休市', text: '' },
      gold: { status: '实时', text: '' },
    })).toBe(false)
    expect(anyMarketTrading({ jp: { status: '交易中', text: '' } })).toBe(true)
    expect(anyMarketTrading(null)).toBe(false)
    expect(anyMarketTrading(undefined)).toBe(false)
  })

  it('isTickTrading:gold 跟随 cn 时段,其余按自身槽位', () => {
    expect(isTickTrading(MT, 'cn')).toBe(true)
    expect(isTickTrading(MT, 'us')).toBe(false)
    expect(isTickTrading(MT, 'gold')).toBe(true)   // cn 交易中 → gold 算交易中
    expect(isTickTrading({ cn: { status: '已休市', text: '' }, gold: { status: '实时', text: '' } }, 'gold')).toBe(false)
  })
})

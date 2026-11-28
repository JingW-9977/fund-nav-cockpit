// v1.8.3 市场分组视图:market.ts 单一口径(桶序 / tab 前缀 / URL slug / 兜底取桶)单测。

import { describe, expect, it } from 'vitest'
import {
  MARKET_ORDER, groupFromMarketTab, groupFromSlug, isMarketTab,
  marketGroupOf, marketTabKey, sanitizeStoredTab, slugFromGroup,
} from './market'
import type { WatchMeta } from './types'

const wm = (market_group?: string): WatchMeta => ({
  has_position: true, desc: '', tags: [], group: '', dca: null,
  market_group: market_group as WatchMeta['market_group'],
})

describe('market / tab 前缀', () => {
  it('marketTabKey / isMarketTab / groupFromMarketTab 往返一致', () => {
    const key = marketTabKey('海外')
    expect(key).toBe('mkt:海外')
    expect(isMarketTab(key)).toBe(true)
    expect(groupFromMarketTab(key)).toBe('海外')
  })

  it('非市场 tab 不被误判', () => {
    for (const t of ['all', 'holding', 'watch', 'summary', '海外']) {
      expect(isMarketTab(t)).toBe(false)
    }
  })
})

describe('market / URL slug 映射', () => {
  it('group ↔ slug 双向映射', () => {
    expect(slugFromGroup('A股')).toBe('cn')
    expect(slugFromGroup('海外')).toBe('overseas')
    expect(groupFromSlug('overseas')).toBe('海外')
    expect(groupFromSlug('us')).toBe('海外')  // v1.8.12:旧 'us' 深链 legacy 入口 → 海外
  })

  it('MARKET_ORDER 每个桶都有 slug,且 slug 回得来', () => {
    for (const g of MARKET_ORDER) {
      const slug = slugFromGroup(g)
      expect(slug).toBeTruthy()
      expect(groupFromSlug(slug!)).toBe(g)
    }
  })

  it('未知 slug / group → undefined(守门,不抛)', () => {
    // 旧 slug(hkjp / other,3 桶合并前)与未知值都不再回桶
    expect(groupFromSlug('hkjp')).toBeUndefined()
    expect(groupFromSlug('other')).toBeUndefined()
    expect(groupFromSlug('')).toBeUndefined()
    expect(slugFromGroup('不存在')).toBeUndefined()
  })
})

describe('market / sanitizeStoredTab(清洗旧版 fc-tab, codex Low)', () => {
  it('★ 老桶 mkt:港日/其他/美股/海外其他 → mkt:海外(防空视图)', () => {
    expect(sanitizeStoredTab('mkt:港日')).toBe('mkt:海外')
    expect(sanitizeStoredTab('mkt:其他')).toBe('mkt:海外')
    expect(sanitizeStoredTab('mkt:美股')).toBe('mkt:海外')
    expect(sanitizeStoredTab('mkt:海外其他')).toBe('mkt:海外')
  })

  it('现存桶 mkt:* 原样保留', () => {
    expect(sanitizeStoredTab('mkt:A股')).toBe('mkt:A股')
    expect(sanitizeStoredTab('mkt:海外')).toBe('mkt:海外')
  })

  it('无法识别的 mkt:* → 回汇总首页(不留空市场视图)', () => {
    expect(sanitizeStoredTab('mkt:未知桶')).toBe('summary')
    expect(sanitizeStoredTab('mkt:')).toBe('summary')
  })

  it('非市场 tab(系统 tab / 手动分组)原样返回', () => {
    for (const t of ['summary', 'all', 'holding', 'watch', '核心仓', '美股']) {
      expect(sanitizeStoredTab(t)).toBe(t)
    }
  })
})

describe('market / marketGroupOf 兜底取桶', () => {
  it('估值行自带 market_group 时直接用', () => {
    expect(marketGroupOf({ code: 'A', market_group: '美股' }, {})).toBe('美股')
  })

  it('估值缺失(无 market_group)回退 watchMeta', () => {
    const meta = { A: wm('海外其他') }
    expect(marketGroupOf({ code: 'A', market_group: null }, meta)).toBe('海外其他')
    expect(marketGroupOf({ code: 'A' }, meta)).toBe('海外其他')
  })

  it('行自带的优先于 watchMeta', () => {
    expect(marketGroupOf({ code: 'A', market_group: '美股' }, { A: wm('A股') })).toBe('美股')
  })

  it('两端都缺 → undefined', () => {
    expect(marketGroupOf({ code: 'A' }, {})).toBeUndefined()
  })
})

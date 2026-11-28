import { useCallback, useMemo, useState } from 'react'
import type { MarketTimes } from '../../api/types'
import { storageGet, storageRemove, storageSet } from '../../storage'

// v1.6.13:市场指数「折叠态轮播」偏好(选择哪些指数进 ticker + 顺序)。
// 数据模型按指数级粒度(用户选项):抽屉列全部指数,各带「轮播显示」勾选 + 拖拽排序;
// 折叠态 ticker 按选中的指数 + 顺序轮播,展开网格仍按市场分组显示全部。
//
// localStorage:
//   fc-mkt-ticker  选中进轮播的指数名数组;**键不存在=未自定义** → 用默认(每市场首只)。
//   fc-mkt-order   指数显示顺序(名数组);order 里的先按其序,新出现的指数补在自然序尾。
// 老用户(只有 v1.6.12 的 fc-mkt-hidden)无 fc-mkt-ticker → 默认=每市场首只,折叠态观感不变。

export type MarketKey = 'cn' | 'hk' | 'us' | 'gold'

export const MARKETS: { key: MarketKey; label: string }[] = [
  { key: 'cn', label: 'A股' },
  { key: 'hk', label: '港股' },
  { key: 'us', label: '美股' },
  { key: 'gold', label: '黄金' },
]

// v1.6.45:后端 market_times 的 status 是**中文契约**(monitor._build_market_times):
// 「交易中 / 午休 / 已休市」,gold 槽常驻「实时」(无开闭语义)。此前前端判 `=== 'open'`
// 从未命中(状态点恒灭),单测/e2e fixture 也 mock 成 'open' 自洽地错 —— 统一收口到这里。
export function isSlotTrading(slot: { status: string } | null | undefined): boolean {
  return slot?.status === '交易中'
}

// 盘中判定:任一真实交易时段市场(cn/hk/us/jp)交易中。gold 不参与 —— 它常驻「实时」,
// 计入会让「盘后」永远不成立;黄金联接基金的净值确定本就跟 A股时段走。
export function anyMarketTrading(mt: MarketTimes | null | undefined): boolean {
  if (!mt) return false
  return [mt.cn, mt.hk, mt.us, mt.jp].some(isSlotTrading)
}

// 单只 ticker 是否处于「交易中」:gold 槽无开闭信号,用 cn 时段作代理
// (上海金日盘 9:00-15:30 与 A股时段基本重合;夜盘行情虽动但联接基金估值意义弱)。
export function isTickTrading(mt: MarketTimes, marketKey: MarketKey): boolean {
  return isSlotTrading(marketKey === 'gold' ? mt.cn : mt[marketKey])
}

export interface TickerIndex {
  name: string
  marketKey: MarketKey
  marketLabel: string
  price: number
  change_pct: number
  date?: string
}

// 把 marketTimes 拍平成「自然序」指数列表(市场按 MARKETS 序,市场内按 slot.indices 序)。
export function buildAllIndices(mt: MarketTimes | null | undefined): TickerIndex[] {
  if (!mt) return []
  const out: TickerIndex[] = []
  for (const m of MARKETS) {
    for (const ix of mt[m.key]?.indices ?? []) {
      out.push({ name: ix.name, marketKey: m.key, marketLabel: m.label, price: ix.price, change_pct: ix.change_pct, date: ix.date })
    }
  }
  return out
}

// v1.6.13 P1-2:基金 region → 市场 key,默认轮播按持仓/自选驱动(让市场条=影响我今天估值的因素)。
//   QDII 多为海外指数基金(纳指/标普),归 us;HK QDII 用户可在抽屉手动加恒生。
const REGION_TO_MARKET: Record<string, MarketKey> = {
  A: 'cn', CN: 'cn', HK: 'hk', US: 'us', QDII: 'us', GOLD: 'gold',
}
export function marketsFromRegions(regions: (string | null | undefined)[]): MarketKey[] {
  const set = new Set<MarketKey>()
  for (const r of regions) {
    const m = r ? REGION_TO_MARKET[r.toUpperCase()] : undefined
    if (m) set.add(m)
  }
  return [...set]
}

// 默认轮播选择(v1.9.40 UI-COPY):
//   - 有相关市场(持仓/自选覆盖)→ 每个相关市场只取自然序首只作为代表指数。
//   - 无相关市场信息(冷启动 / 老调用)→ 回退每市场首只(保持 v1.6.12 观感)。
// 用户只要编辑过 fc-mkt-ticker,显式名单仍原样生效,不会被新默认收窄。
export function defaultSelection(all: TickerIndex[], relevant?: Set<MarketKey> | null): string[] {
  if (relevant && relevant.size > 0) {
    const seenRelevant = new Set<MarketKey>()
    const picked: string[] = []
    for (const ix of all) {
      if (!relevant.has(ix.marketKey) || seenRelevant.has(ix.marketKey)) continue
      seenRelevant.add(ix.marketKey)
      picked.push(ix.name)
    }
    if (picked.length > 0) return picked
  }
  const seen = new Set<MarketKey>()
  const out: string[] = []
  for (const ix of all) {
    if (seen.has(ix.marketKey)) continue
    seen.add(ix.marketKey)
    out.push(ix.name)
  }
  return out
}

// 按 order 给 all 排序:order 内已存在的指数先按其序排,其余(order 未覆盖的新指数)按 all 自然序补在后。
export function applyOrder(all: TickerIndex[], order: string[]): TickerIndex[] {
  const byName = new Map(all.map((ix) => [ix.name, ix]))
  const used = new Set<string>()
  const out: TickerIndex[] = []
  for (const name of order) {
    const ix = byName.get(name)
    if (ix && !used.has(name)) { out.push(ix); used.add(name) }
  }
  for (const ix of all) {
    if (!used.has(ix.name)) { out.push(ix); used.add(ix.name) }
  }
  return out
}

// 纯数组重排:把 from 位置的元素移到 to 位置(越界 / 原地 → 原样返回)。
export function reorder<T>(list: T[], from: number, to: number): T[] {
  if (from === to || from < 0 || to < 0 || from >= list.length || to >= list.length) return list
  const next = [...list]
  const [moved] = next.splice(from, 1)
  next.splice(to, 0, moved)
  return next
}

function readNames(key: string): string[] | null {
  const raw = storageGet(key)
  if (raw == null) return null
  try {
    const v = JSON.parse(raw)
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : null
  } catch { return null }
}

/** 行情接口临时少报指数时，只根据本次能显示的指数决定勾选状态。 */
function visibleSelection(all: TickerIndex[], relevant: Set<MarketKey>, saved: string[] | null): Set<string> {
  const available = all.filter((ix) => saved?.includes(ix.name)).map((ix) => ix.name)
  return new Set(available.length ? available : defaultSelection(all, relevant))
}

export function useMarketIndexPrefs(marketTimes: MarketTimes | null | undefined, relevantMarkets?: MarketKey[]) {
  const all = useMemo(() => buildAllIndices(marketTimes), [marketTimes])
  const relevant = useMemo(() => new Set(relevantMarkets ?? []), [relevantMarkets])
  const [order, setOrder] = useState<string[]>(() => readNames('fc-mkt-order') ?? [])
  // null = 未自定义 → 走默认;非 null = 用户已编辑过的显式名单
  const [sel, setSel] = useState<string[] | null>(() => readNames('fc-mkt-ticker'))

  const ordered = useMemo(() => applyOrder(all, order), [all, order])
  const selected = useMemo(() => visibleSelection(all, relevant, sel), [all, relevant, sel])
  const tickerItems = useMemo(() => ordered.filter((ix) => selected.has(ix.name)), [ordered, selected])

  const toggleTicker = useCallback((name: string) => {
    if (!all.some((ix) => ix.name === name)) return
    setSel((prev) => {
      const visible = visibleSelection(all, relevant, prev)
      if (visible.has(name) && visible.size === 1) return prev
      // 保留暂时缺报价的旧选择，同时从用户实际看到的勾选状态开始改。
      const next = new Set([...(prev ?? []), ...visible])
      if (visible.has(name)) next.delete(name)
      else next.add(name)
      const names = [...next]
      storageSet('fc-mkt-ticker', JSON.stringify(names))
      return names
    })
  }, [all, relevant])

  const moveIndex = useCallback((from: number, to: number) => {
    const nextNames = reorder(ordered, from, to).map((ix) => ix.name)
    setOrder(nextNames)
    storageSet('fc-mkt-order', JSON.stringify(nextNames))
  }, [ordered])

  // v1.6.13 P1-1:恢复默认 —— 清自定义,回到 region 驱动的默认选择 + 自然序。
  const resetPrefs = useCallback(() => {
    storageRemove('fc-mkt-ticker')
    storageRemove('fc-mkt-order')
    setSel(null)
    setOrder([])
  }, [])

  return { ordered, selected, tickerItems, toggleTicker, moveIndex, resetPrefs }
}

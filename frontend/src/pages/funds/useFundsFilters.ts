import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { useSearchParams } from 'react-router-dom'
import type { Position, ValuationPayload } from '../../api/types'
import { numericSortValue, useSort } from '../../useSort'
import { NUM_KEYS, SORT_FIELDS, SORT_KEYS } from './constants'
import { filterFundsRows } from './filterFundsRows'
import { MARKET_ORDER, groupFromMarketTab, groupFromSlug, isMarketTab, marketGroupOf, marketTabKey, sanitizeStoredTab, slugFromGroup } from './market'
import { displayDailyPnl, fallbackRow, holdingPnlCents, holdingPnlRate, pnlAmount } from './utils'
import type { FundsRow, WatchMeta } from './types'
import { storageGet, storageRemove, storageSet } from '../../storage'

export type RiskKey = 'low' | 'anomaly' | 'qdii'
export type PnlQualityFilterKey = 'locked' | 'live' | 'stale' | 'both_missing'
export type SortAvailability = Record<string, { available: boolean; reason?: string }>

interface Args {
  valuation: ValuationPayload | null
  watchMeta: Record<string, WatchMeta>
  posMap: Record<string, Position>
  initialTab: 'all' | 'holding'
  /** dashboard 是否仍在首载；false 后才有资格判定手动分组 tab 已失效。 */
  loading: boolean
  /** tab 偏好按登录用户隔离，避免同一浏览器切账户串分组。 */
  storageUser: string | null
  authReady: boolean
  /** 持有收益当前是否按金额显示；排序必须与显示模式一致。 */
  profitAmt?: boolean
  /** 刚删除、页面数据还没去掉的基金(usePendingFunds):列表与计数立即不再包含。 */
  hiddenCodes?: ReadonlySet<string>
}

const NO_HIDDEN: ReadonlySet<string> = new Set()

const BUILTIN_TABS = new Set(['summary', 'holding', 'watch', 'all'])

/**
 * 筛选与衍生集合:tab / 搜索 / 标签 / 风险 / 分组 / 排序 都在这里收口。
 * 行为与原 Funds.tsx 一致:tab 在主页(initialTab='all')持久化到 localStorage,
 * /portfolio 深链不持久化、恒显持仓;rows 合并持仓维度并兜底未在估值结果中的持仓。
 */
export function useFundsFilters({ valuation, watchMeta, posMap, initialTab, loading, storageUser, authReady, profitAmt = false, hiddenCodes = NO_HIDDEN }: Args) {
  const [searchParams, setSearchParams] = useSearchParams()
  const [tab, setTab] = useState<string>(() => {
    if (initialTab !== 'all') return initialTab
    // v1.8.3:URL ?market=<slug> 深链优先于 localStorage —— 分享/刷新直达该市场视图。
    const mg = groupFromSlug(searchParams.get('market') ?? '')
    if (mg) return marketTabKey(mg)
    // 清洗旧版残留的市场 tab(v1.8.3 港日/其他、v1.8.12 美股/海外其他 → 海外;无法识别的 mkt:* → 汇总),防空视图。
    // v1.8.12 拍板:「全部」tab 删除 → 存量 fc-tab='all' 残留清洗为 'holding'(否则落在无按钮
    // 高亮的死视图);新用户默认也统一 'holding'(原桌面默认 'all' 已无对应导航入口,与移动一致)。
    const stored = storageGet('fc-tab')
    if (stored) {
      const t = sanitizeStoredTab(stored)
      return t === 'all' ? 'holding' : t
    }
    return 'holding'
  })
  const [tabStorageReady, setTabStorageReady] = useState(initialTab !== 'all')
  const hydratedUserRef = useRef<string | null>(null)
  const skipTabPersistRef = useRef(false)
  const tabStorageKey = storageUser ? `fc-tab:${storageUser}` : 'fc-tab'

  // Auth 落定后再读用户级偏好；首次迁移没有 scoped 值时沿用 legacy fc-tab。
  useEffect(() => {
    if (initialTab !== 'all' || !authReady) return
    const scope = storageUser ?? '__anonymous__'
    if (hydratedUserRef.current === scope) return
    hydratedUserRef.current = scope
    skipTabPersistRef.current = true
    const deepLinkedMarket = groupFromSlug(searchParams.get('market') ?? '')
    if (deepLinkedMarket) {
      setTab(marketTabKey(deepLinkedMarket))
      setTabStorageReady(true)
      return
    }
    const scoped = storageGet(tabStorageKey)
    if (scoped) {
      const clean = sanitizeStoredTab(scoped)
      setTab(clean === 'all' ? 'holding' : clean)
    } else if (storageUser) {
      const legacy = storageGet('fc-tab')
      if (legacy) {
        const clean = sanitizeStoredTab(legacy)
        storageSet(tabStorageKey, clean === 'all' ? 'holding' : clean)
        storageRemove('fc-tab')
        setTab(clean === 'all' ? 'holding' : clean)
      } else {
        setTab('holding')
      }
    }
    setTabStorageReady(true)
  }, [authReady, initialTab, searchParams, storageUser, tabStorageKey])

  useEffect(() => {
    if (skipTabPersistRef.current) { skipTabPersistRef.current = false; return }
    if (initialTab === 'all' && tabStorageReady) storageSet(tabStorageKey, tab)
  }, [tab, initialTab, tabStorageKey, tabStorageReady])
  // v1.8.3:市场 tab ↔ URL ?market= 同步(仅主页 initialTab==='all';/portfolio 深链不参与)。
  //   市场 tab → 写 slug;非市场 tab → 删除参数。replace 模式不堆 history(tab 切换不污染前进/后退,
  //   故无需反向 URL→tab 同步)。幂等检查(desired===current 早退)防 setSearchParams 自触发循环。
  useEffect(() => {
    if (initialTab !== 'all') return
    const current = searchParams.get('market')
    const desired = isMarketTab(tab) ? slugFromGroup(groupFromMarketTab(tab)) ?? null : null
    if (desired === current) return
    setSearchParams((prev) => {
      const next = new URLSearchParams(prev)
      if (desired) next.set('market', desired)
      else next.delete('market')
      return next
    }, { replace: true })
  }, [tab, initialTab, searchParams, setSearchParams])

  const [searchQ, setSearchQ] = useState('')
  const [activeTag, setActiveTag] = useState<string | null>(null)
  const [riskFilter, setRiskFilter] = useState<null | RiskKey>(null)
  const [pnlQualityFilter, setPnlQualityFilter] = useState<null | PnlQualityFilterKey>(null)

  const clearFilters = useCallback(() => {
    setSearchQ(''); setActiveTag(null); setRiskFilter(null); setPnlQualityFilter(null)
  }, [])

  // 摘要风险筛选切换:在汇总页点击自动切到持仓页以可见
  const toggleRisk = useCallback((k: RiskKey) => {
    const next = riskFilter === k ? null : k
    setRiskFilter(next)
    if (next && tab === 'summary') setTab('holding')
  }, [riskFilter, tab])

  // v1.6.10 review fix:收益质量 chip 必须能定位到对应基金(official_status=stale 且仍有
  // estimated_daily_pnl 的基金也要命中「等待官方更新」)。再点相同 chip 清空;只有持仓才有
  // 收益字段,汇总 / 自选页点击自动切到持仓。
  const togglePnlQualityFilter = useCallback((k: PnlQualityFilterKey) => {
    const next = pnlQualityFilter === k ? null : k
    setPnlQualityFilter(next)
    if (next && (tab === 'summary' || tab === 'watch')) setTab('holding')
  }, [pnlQualityFilter, tab])

  const funds = valuation?.funds ?? []

  // v1.6.7:groups / allTags 直接从 watchMeta 派生,不再 join valuation.funds。
  // 旧实现 `for (const f of funds) ... watchMeta[f.code]?.group` 在某持仓估值 row
  // 缺失时(monitor 抓数失败 / 新加基金 / 节假日海外停更),该基金的分组 tab 和
  // 标签会从 UI 消失,用户找不到组导致信任崩。watchMeta 来自 dashboard.watchlist 是
  // 全量自选清单,与估值结果无关 —— 派生口径锁住"分组/标签是用户自定义元数据,
  // 不该被估值可用性影响"。
  const groups = useMemo(() => {
    const s = new Set<string>()
    for (const w of Object.values(watchMeta)) { if (w.group) s.add(w.group) }
    return Array.from(s).sort()
  }, [watchMeta])

  // 存储中的手动分组可能已删除或来自另一账户；首载完成后不存在就回到持仓，
  // 避免无 tab 高亮且永远空白的“幽灵分组”页。市场/内建 tab 不走这里。
  useEffect(() => {
    if (loading || valuation === null || BUILTIN_TABS.has(tab) || isMarketTab(tab)) return
    if (!groups.includes(tab)) setTab('holding')
  }, [groups, loading, tab, valuation])

  const allTags = useMemo(() => {
    const s = new Set<string>()
    for (const w of Object.values(watchMeta)) for (const t of w.tags) s.add(t)
    return Array.from(s).sort()
  }, [watchMeta])

  // 已跟踪代码集(估值 ∪ 自选)→ 给添加搜索条标注「已持仓/自选/可导入」
  const trackedCodes = useMemo(() => {
    const s = new Set<string>()
    for (const f of funds) s.add(f.code)
    for (const c of Object.keys(watchMeta)) s.add(c)
    return s
  }, [funds, watchMeta])

  const fundStatus = useCallback(
    (code: string): 'held' | 'watch' | null => {
      // v1.6.57:cleared_today 虚拟行不算 held(已清仓,语义上是"今日已了结",不是当前持仓)
      const p = posMap[code]
      if (p && !p.cleared_today) return 'held'
      return trackedCodes.has(code) ? 'watch' : null
    },
    [posMap, trackedCodes],
  )

  // 合并持仓维度到行(供 market_val/pnl_rate/weight_pct 排序);未持仓基金保持原样
  const rows: FundsRow[] = useMemo(() => {
    const seen = new Set<string>(hiddenCodes)
    const out: FundsRow[] = funds.filter((f) => !hiddenCodes.has(f.code)).map((f) => {
      seen.add(f.code)
      const p = posMap[f.code]
      const flat = {
        // 排序与单元格显示同源;历史/待披露也参与金额比较,汇总仍走各自日期口径。
        today_amt: displayDailyPnl(p).value,
        pnl_amount: pnlAmount(p),
        daily_pnl_error: p?.daily_pnl_error ?? null,
        // T52:零份额自选只有 watchlist 带在途笔数;持仓行两边都有,取 position 的(同一 helper)
        pending_buy_count: p?.pending_buy_count ?? watchMeta[f.code]?.pending_buy_count ?? 0,
        mutual_unchecked_count: p?.mutual_unchecked_count ?? watchMeta[f.code]?.mutual_unchecked_count,
      }
      return p
        ? { ...f, market_val: p.market_val, pnl_rate: holdingPnlRate(p), weight_pct: p.weight_pct, ...flat }
        : { ...f, ...flat }
    })
    // 兜底:持仓里有、但本轮估值结果暂缺的基金也补进来,避免持仓从列表消失
    for (const code of Object.keys(posMap)) {
      if (!seen.has(code)) {
        const p = posMap[code]
        out.push({
          ...fallbackRow({ ...p, pnl_rate: holdingPnlRate(p) }),
          region: watchMeta[code]?.region ?? null,
          today_amt: displayDailyPnl(p).value,
          pnl_amount: pnlAmount(p),
          daily_pnl_error: p.daily_pnl_error ?? null,
          pending_buy_count: p.pending_buy_count ?? 0,
          mutual_unchecked_count: p.mutual_unchecked_count,
        })
      }
    }
    return out
  }, [funds, posMap, watchMeta, hiddenCodes])

  // v1.8.3:实际存在的市场桶(系统视图 tab/卡用)。按 MARKET_ORDER 固定序过滤出非空桶 ——
  // 「有基金才出」。market_group 取桶口径与 region/group 一致:估值行直接带,估值缺失的
  // 兜底行回退 watchMeta(marketGroupOf),不依赖估值可用性。
  // v1.8.12 codex P2 fold:桶的「存在性」也只由**真持仓**撑起 —— 市场分布改仅持仓口径后,
  // 仅自选/cleared_today 撑起的桶会渲染出 0 资产空卡,点进去是空市场视图(误导性入口)。
  const marketGroups = useMemo(() => {
    const present = new Set<string>()
    for (const r of rows) {
      const p = posMap[r.code]
      if (!p || p.cleared_today) continue
      const mg = marketGroupOf(r, watchMeta)
      if (mg) present.add(mg)
    }
    return MARKET_ORDER.filter((g) => present.has(g)) as string[]
  }, [rows, watchMeta, posMap])

  const q = searchQ.trim().toLowerCase()
  const filtered = useMemo(
    () => filterFundsRows(rows, { tab, activeTag, q, riskFilter, pnlQualityFilter, watchMeta, posMap }),
    [rows, watchMeta, posMap, tab, activeTag, q, riskFilter, pnlQualityFilter],
  )

  const getSortValue = useCallback((row: FundsRow, key: string) => {
    // pnl_rate 是既有语义键；金额模式只替换比较值，不改 API/列名契约。
    if (profitAmt && key === 'pnl_rate') return row.pnl_amount == null ? null : holdingPnlCents(row.pnl_amount)
    return (row as unknown as Record<string, unknown>)[key]
  }, [profitAmt])
  const { sorted, sort, setSort } = useSort(filtered, NUM_KEYS, undefined, getSortValue)
  // v1.12.59:数值排序项按当前列表实际可比较的值判可用 —— 有数值的少于 2 只，或各只数值都相同时，
  // 升降序都不会改变顺序(如零份额自选的持有收益 / 持仓金额),入口置灰并给出原因。
  const sortAvailability = useMemo(() => {
    const out: Record<string, { available: boolean; reason?: string }> = {}
    for (const field of SORT_FIELDS) {
      if (!NUM_KEYS.has(field.key)) {
        out[field.key] = { available: true }
        continue
      }
      let comparable = 0
      const values = new Set<number | bigint>()
      for (const row of filtered) {
        const n = numericSortValue(getSortValue(row, field.key))
        if (n === null) continue
        comparable += 1
        values.add(n)
      }
      out[field.key] = comparable < 2
        ? { available: false, reason: field.key === 'today_amt' ? '可显示收益金额少于 2 只，暂无可比较数据' : `有${field.label}数据的基金少于 2 只，暂无可比较数据` }
        : values.size < 2
          ? { available: false, reason: `各只${field.label}相同，排序不会改变顺序` }
          : { available: true }
    }
    return out
  }, [filtered, getSortValue])
  // 页面数据暂时重算(202 占位清空金额)或整页暂缺(503 清空列表)时，「不可比较」只是暂时的，数据回来还要按原选择排。
  const rebuilding = useMemo(
    () => rows.length === 0 || Object.values(posMap).some((p) => p.refresh_pending),
    [rows, posMap],
  )
  // 当日收益确实不可比较时退回默认序(既有口径);其余字段只在入口置灰、不丢掉已选排序 ——
  // 刷新期间金额暂隐、切到自选再切回持仓时，原来选的排序照常生效。
  useEffect(() => {
    if (sort.key && (!SORT_KEYS.has(sort.key)
      || (!rebuilding && sort.key === 'today_amt' && sortAvailability.today_amt?.available === false))) {
      setSort({ key: null, dir: 'desc' })
    }
  }, [sort.key, sortAvailability, rebuilding, setSort])
  const sortBy = useCallback(
    (k: string) => {
      if (sortAvailability[k]?.available === false) return
      setSort((s) => (s.key === k ? { key: k, dir: s.dir === 'asc' ? 'desc' : 'asc' } : { key: k, dir: 'desc' }))
    },
    [setSort, sortAvailability],
  )
  const toggleSort = useCallback((k: string) => sortBy(k), [sortBy])

  return {
    tab, setTab,
    searchQ, setSearchQ, q,
    activeTag, setActiveTag,
    riskFilter, setRiskFilter, toggleRisk,
    pnlQualityFilter, setPnlQualityFilter, togglePnlQualityFilter,
    clearFilters,
    groups, marketGroups, allTags, trackedCodes, fundStatus,
    rows, filtered,
    sort, toggle: toggleSort, setSort, sortBy, sorted, sortAvailability,
  }
}

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import MarketIndexBar from '../components/MarketIndexBar'
import MobileBar from '../components/MobileBar'
import RefreshButton from '../components/RefreshButton'
import { isTickTrading, MARKETS, marketsFromRegions, type MarketKey } from './funds/useMarketIndexPrefs'
import SearchAddBar from '../components/SearchAddBar'
import SummaryView from '../components/SummaryView'
import EmptyState from '../components/EmptyState'
import { Icon } from '../components/icons'
import { Skeleton, SkeletonSummary } from '../components/Skeleton'
import TodayMovers from './funds/summary/TodayMovers'
import { useAuth } from '../components/AuthContext'
import { useConfirmDialog } from '../components/useConfirmDialog'
import { useMediaQuery } from '../useMediaQuery'
import { useOnClickAway } from '../useOnClickAway'
import { isBookedToday } from './funds/summary/deriveSummaryDailyPnl'
import { useFundsData } from './funds/useFundsData'
import { useFundsFilters } from './funds/useFundsFilters'
import { useFundsActions } from './funds/useFundsActions'
import { useFundsOverlays, type PosFormTarget } from './funds/useFundsOverlays'
import { orderRows, pendingRowsFor, usePendingFunds } from './funds/usePendingFunds'
import { useFundsPreferences } from './funds/useFundsPreferences'
import FundsTabs from './funds/FundsTabs'
import FundsSummaryBar from './funds/FundsSummaryBar'
import MarketSummaryBar from './funds/MarketSummaryBar'
import { groupFromMarketTab, isMarketTab } from './funds/market'
import FundsToolbar from './funds/FundsToolbar'
import FundsGrid from './funds/FundsGrid'
import FundsTable from './funds/FundsTable'
import FundsModals from './funds/FundsModals'
import FundsEmptyState from './funds/FundsEmptyState'
import { HOLDING_ONLY_COL_KEYS, PAGE_SIZE } from './funds/constants'
import { applicableColumns, holdingColumnsApplicable } from './funds/columns'
import { buildTrackedSearchRows, positionsForDisplay } from './funds/trackedSearch'
import { bjtClock } from '../businessDate'
import { toNum } from '../format'
import { navReferenceStatus, officialNavOf, pendingDeleteInfo } from './funds/utils'
import { ApiError, api } from '../api/client'
import type { AddKind } from '../components/fundSearch'
import type { FundSearchResult, ValuationPayload } from '../api/types'

type SnapshotStatus = NonNullable<ValuationPayload['snapshot']>

/** 交易时段行情快照超过这么久未更新才提示延迟；5 秒热流偶尔慢一两拍不值得占位提示。 */
export const QUOTE_DELAY_ALERT_MS = 60_000

export interface MarketAlert {
  text: string
  title: string
}

/** v1.12.22:行情条右侧只放真正影响阅读的行情问题。刷新进度（后台更新中 / 失败）只在顶栏刷新钮显示，
 *  数据时间由行情条「截至」给出，不再在行情条下另起一行重复。
 *
 *  延迟只描述「这批数据算出来的那一刻」，不推断当前：`statusAt`(market_times.as_of，本轮 monitor 计算市场状态的
 *  时钟)与行情快照 `as_of` 出自同一次 monitor 运行，二者之差即该时刻行情已多旧；`quotesLiveAtStatus` 取同一时钟下
 *  算出的市场状态。该时刻交易中且行情已超过 1 分钟未更新才提示 —— 两个时间点同源，不混用页面发布时刻，也不涉及
 *  当前时刻与浏览器时钟(Review R2 / R3)；缺 `market_times.as_of`(旧后端 / 旧快照)时不提示延迟。 */
export function formatMarketAlert(
  snapshot: SnapshotStatus | null | undefined,
  statusAt: Date | null,
  quotesLiveAtStatus: boolean,
): MarketAlert | null {
  if (!snapshot) return null
  const at = snapshot.as_of ? new Date(snapshot.as_of) : null
  const atValid = at !== null && Number.isFinite(at.getTime())
  const atSuffix = atValid ? `；行情快照 ${bjtClock(at)}` : ''
  if (snapshot.degraded) return { text: '行情覆盖不完整', title: `部分指数或基金行情本轮未取到${atSuffix}` }
  if (!quotesLiveAtStatus || !atValid || !statusAt || !Number.isFinite(statusAt.getTime())) return null
  const lag = statusAt.getTime() - at.getTime()
  if (!Number.isFinite(lag) || lag < QUOTE_DELAY_ALERT_MS) return null
  return {
    text: `行情延迟 ${Math.floor(lag / 60_000)} 分钟`,
    title: `本轮估值计算时（${bjtClock(statusAt)}）正值交易时段，行情已超过 1 分钟未更新${atSuffix}`,
  }
}

/** market_times.as_of → Date；缺失或不可解析时为 null。 */
export function marketStatusAt(marketTimes: ValuationPayload['market_times'] | null | undefined): Date | null {
  const raw = marketTimes?.as_of
  if (!raw) return null
  const d = new Date(raw)
  return Number.isFinite(d.getTime()) ? d : null
}

/** 持仓 / 自选所在市场里有任一处于交易时段（黄金按 A 股时段代理）。状态取自页面数据，描述的是该数据构建时。 */
export function relevantQuotesLive(marketTimes: ValuationPayload['market_times'] | null | undefined,
  relevantMarkets: MarketKey[]): boolean {
  if (!marketTimes) return false
  return relevantMarkets.some((key) => isTickTrading(marketTimes, key))
}

/** 正常开市、但指数行情没跟上的相关市场(不是休市，后端按交易日历区分)。延迟提示已经给出时不再叠加。 */
export function staleMarketAlert(marketTimes: ValuationPayload['market_times'] | null | undefined,
  relevantMarkets: MarketKey[]): MarketAlert | null {
  if (!marketTimes) return null
  const labels = MARKETS.filter(({ key }) => key !== 'gold' && relevantMarkets.includes(key)
    && isTickTrading(marketTimes, key) && marketTimes[key]?.quote_stale).map(({ label }) => label)
  return labels.length ? {
    text: `${labels.join('、')}行情未更新`,
    title: `${labels.join('、')}今天正常开市，指数行情仍停在更早的交易日`,
  } : null
}

// v1.6.3:Funds 主页面 = 5 个 hook 编排器 +  渲染。state 全部下沉到专门 hook:
//   useFundsData       → 后端数据(estimation/portfolio/dashboard quality+accuracy)
//   useFundsFilters    → tab / 搜索 / 标签 / 风险 / 今日收益筛选 + 排序
//   useFundsActions    → demo / 批量 / 拖拽 / 行内删 / toast 触发
//   useFundsPreferences→ view/mask/profitAmt/listCols(localStorage 记忆)
//   useFundsOverlays   → modal/sheet/drawer/toast 短生命周期状态
// 本文件只剩 hook composition + refs + media query + renderEmpty + JSX。
export default function Funds({ initialTab = 'all' }: { initialTab?: 'all' | 'holding' }) {
  const { valuation, watchMeta, posMap: valuedPositions, summary, loading, fetching, error, refreshState, refreshLayer, hasLoaded, refreshSec, lastFetched, rebuiltAt, nextRefreshAt, fundsRevision, reload } = useFundsData()
  const { canWrite, user, ready: authReady } = useAuth()
  const isMobile = useMediaQuery('(max-width: 640px)')
  // 表格在 ≤768px 由 CSS 换成紧凑 mrow；该区间不消费桌面列配置，不能显示无效入口。
  const isCompactList = useMediaQuery('(max-width: 768px)')
  // v1.6.40 #1:传全量自选/持仓基金数,桌面 >DESKTOP_LIST_THRESHOLD 默认列表视图(用户手动切过则尊重)
  const prefs = useFundsPreferences(isMobile, valuation?.funds.length ?? 0)
  // 加入 / 删除后的乐观状态:页面数据后台重建期间,新基金先占一行、删掉的立即隐藏。
  const rebuilding = refreshState === 'refreshing' && !summary
  const posMap = useMemo(() => positionsForDisplay(valuedPositions, watchMeta, rebuilding),
    [valuedPositions, watchMeta, rebuilding])
  const pending = usePendingFunds({ valuation, watchMeta, posMap: valuedPositions, fundsRevision })
  const f = useFundsFilters({ valuation, watchMeta, posMap, initialTab, loading, storageUser: user, authReady, profitAmt: prefs.profitAmt, hiddenCodes: pending.removedCodes })
  const { tab, setTab, searchQ, setSearchQ, q, activeTag, setActiveTag, riskFilter, setRiskFilter, toggleRisk } = f
  const { pnlQualityFilter, setPnlQualityFilter, togglePnlQualityFilter, clearFilters, groups, marketGroups, allTags, fundStatus, rows, filtered, sort, toggle, setSort, sortBy, sorted: filteredSorted, sortAvailability } = f
  // 默认排序下本次会话新加入的基金置顶:「刚加入」占位换成正式行时停在原位,不跳到列表末尾(首屏分页外);
  // 拖拽排序后取消置顶,并在页面数据带上新顺序前按刚提交的顺序展示。
  // 批量选择 / 拖拽排序与渲染共用这份顺序,所见即所排。
  const { recentCodes, savedOrder } = pending
  const sorted = useMemo(
    () => (sort.key ? filteredSorted : orderRows(filteredSorted, recentCodes, savedOrder)),
    [filteredSorted, sort.key, recentCodes, savedOrder],
  )
  const columns = tab === 'watch' ? prefs.watchColumns : prefs
  // 自选 / 无持仓的自定义分组不显示整列「—」的持仓类列;只过滤展示,不改写已保存的列偏好。
  const holdingColsApplicable = holdingColumnsApplicable(tab, filtered, posMap)
  const tableCols = applicableColumns(columns.visibleCols, holdingColsApplicable)
  const ov = useFundsOverlays()

  // 浮层点外/Esc 关闭(统一 hook)
  const sortRef = useRef<HTMLDivElement>(null)
  const settingsRef = useRef<HTMLDivElement>(null)
  const filterRef = useRef<HTMLDivElement>(null)
  // v1.6.40 #4:「筛选(N)」popover 点外关闭
  useOnClickAway(filterRef, ov.showFilter, () => ov.setShowFilter(false))
  useOnClickAway(sortRef, ov.showSortMore, () => ov.setShowSortMore(false))
  // codex P0 #5:列设置 popover 与 ⚙ 共用 settingsRef(同在 settings-wrap 内),点外同时关两者。
  useOnClickAway(settingsRef, ov.showSettings || ov.showColCfg, () => { ov.setShowSettings(false); ov.setShowColCfg(false) })

  // v1.6.7:批量删/移动 + 行内删用 Modal-based confirm/prompt(替代 window.confirm/prompt)
  const { confirm, prompt, dialog: confirmDialog } = useConfirmDialog()
  // 用户动作(演示 / 批量 / 拖拽 / 行内删)
  const { demoBusy, loadDemo, selCodes, dragCode, setDragCode, bulkBusy, batchWaiting, allSelected, toggleSel, toggleSelAll, clearSel, bulkDelete, bulkMove, reorderTo, rowDelete } = useFundsActions({
    sorted, fundsRevision, fetching, batchUpdating: refreshState === 'refreshing',
    refreshFailed: !!error || refreshState === 'error', reload, onToast: ov.setToast, confirm, prompt, groups,
    onRemoved: pending.markRemoved, onReorder: pending.markReordered,
    pendingInfoOf: (code) => pendingDeleteInfo(posMap[code], watchMeta[code]),
  })

  const reorderBlocked = Boolean(q || activeTag || riskFilter || pnlQualityFilter || sort.key)
  // 拖拽排序门控:仅在「持仓 + 无筛选 + 默认序 + 列表视图」下允许。
  // v1.8.12 拍板:「全部」tab 删除(实景复验嫌重)→ 门控挪到 holding(TODO 记录过的替代方案)。
  // 注:持仓子集重排后,后端 ReorderPayload 语义是「列出的在前、未列出的保持原相对序接后」,
  // 自选基金相对顺序不受影响。
  // v1.9.4 #3:read_only 禁拖拽排序(PUT 必 403)
  const canReorder = canWrite && prefs.view === 'list' && tab === 'holding' && !reorderBlocked

  // v1.6.18 #10:抽屉打开期间,reload 拉到新 rows 后把 ov.selected 重导出为最新行 —— 否则
  //   抽屉里读的是 openDrawer 时冻结的快照(份额/估值都是旧值),买/卖/调整后看到的是改前数据。
  //   用 setSelected(非 openDrawer)保留当前 tab;仅当匹配行 identity 真的变了才 setState
  //   (rows 是稳定 useMemo,数据未变时 identity 不变 → 不会死循环)。基金在当前(可能被筛选的)
  //   rows 里找不到时**什么都不做**(保留抽屉),不靠"缺失即关闭",避免筛选隐藏时误关。
  const selectedCode = ov.selected?.code
  const { setSelected } = ov
  useEffect(() => {
    if (!selectedCode) return
    const fresh = rows.find((r) => r.code === selectedCode)
    if (fresh) setSelected((prev) => (prev?.code === selectedCode && prev !== fresh ? fresh : prev))
  }, [rows, selectedCode, setSelected])

  // v1.6.17:切 tab / 改筛选时清空批量选择 —— 否则跨视图残留的已选 code 会被 bulkDelete/bulkMove
  // 操作到当前列表看不见的基金(#3);批量选择语义是"当前视图内"。
  useEffect(() => { clearSel() }, [tab, activeTag, riskFilter, pnlQualityFilter, q, clearSel])

  // v1.6.40 #5:首屏分页 —— 只渲染前 visibleCount 行,「加载更多」每次 +PAGE_SIZE。
  //   useFundsActions 仍吃全量 sorted(全选/拖拽 reorder 需全量:reorder 只传可见会丢未渲染行的排序,
  //   全选语义=当前筛选全集);分页只裁"渲染"这一层。筛选 / 搜索(上下文变)时回到首屏 PAGE_SIZE。
  //   v1.12.59:已加载数量按 tab 记住 —— 自选加载到 27 / 27 后切到汇总再回来，不再退回 20 / 27。
  const [visibleByTab, setVisibleByTab] = useState<Record<string, number>>({})
  const visibleCount = visibleByTab[tab] ?? PAGE_SIZE
  const loadMore = useCallback(() => {
    setVisibleByTab((m) => ({ ...m, [tab]: (m[tab] ?? PAGE_SIZE) + PAGE_SIZE }))
  }, [tab])
  useEffect(() => { setVisibleByTab({}) }, [activeTag, riskFilter, pnlQualityFilter, q])
  const visibleRows = useMemo(() => sorted.slice(0, visibleCount), [sorted, visibleCount])
  const { removedCodes, pendingCodes, kindOf, added: pendingAdded, markAdded, markRemoved } = pending
  const trackedRows = useMemo(() => {
    const tracked = buildTrackedSearchRows(rows, watchMeta)
    for (const code of removedCodes) tracked.delete(code)
    return tracked
  }, [rows, watchMeta, removedCodes])
  const trackedResults = useMemo(() => {
    const term = searchQ.trim().toLowerCase()
    if (!term) return []
    const matches = (name: string, code: string) => `${name}${code}`.toLowerCase().includes(term)
    return [
      ...pendingAdded.filter((p) => !trackedRows.has(p.code) && matches(p.name, p.code)),
      ...Array.from(trackedRows.values()).filter((row) => matches(row.name, row.code)),
    ].map((row) => ({ code: row.code, name: row.name }))
  }, [trackedRows, pendingAdded, searchQ])
  // 搜索 / 添加面板的状态:刚加入的立即算「已自选 / 已持仓」,刚删除的立即可再加。
  const addStatus = useCallback((code: string): 'held' | 'watch' | null => {
    if (removedCodes.has(code)) return null
    const kind = kindOf.get(code)
    if (kind) return kind === 'hold' ? 'held' : 'watch'
    return fundStatus(code)
  }, [removedCodes, kindOf, fundStatus])
  // 列表顶部的「刚加入」占位行;标签 / 风险 / 收益筛选下不放(占位行没有这些属性)。
  const rowFiltersActive = !!(activeTag || riskFilter || pnlQualityFilter)
  const pendingRows = useMemo(
    () => (rowFiltersActive ? [] : pendingRowsFor(pendingAdded, tab, q, trackedRows)),
    [rowFiltersActive, pendingAdded, tab, q, trackedRows],
  )
  const displayRows = useMemo(
    () => (pendingRows.length ? [...pendingRows, ...visibleRows] : visibleRows),
    [pendingRows, visibleRows],
  )

  // 加入方式:持仓 / 市场页默认加持仓,其余默认加自选(只决定高亮与回车行为,两个按钮都在)。
  // 自定义分组页加入的基金直接归入该分组。
  const defaultAddKind: AddKind = tab === 'holding' || isMarketTab(tab) ? 'hold' : 'watch'
  const addGroup = tab !== 'summary' && tab !== 'holding' && tab !== 'watch' && tab !== 'all' && !isMarketTab(tab) ? tab : ''
  const busyRef = useRef<ReadonlySet<string>>(new Set())
  const [busyCodes, setBusyCodes] = useState<ReadonlySet<string>>(busyRef.current)
  const setBusy = useCallback((code: string, on: boolean) => {
    const next = new Set(busyRef.current)
    if (on) next.add(code)
    else next.delete(code)
    busyRef.current = next
    setBusyCodes(next)
  }, [])
  const { setToast, setPosForm, openDrawer } = ov
  const addWatch = useCallback(async (fund: FundSearchResult) => {
    const code = fund.code
    if (busyRef.current.has(code)) return
    const label = fund.name || code
    setBusy(code, true)
    try {
      await api.post('/api/funds', { code, name: fund.name || undefined })
      // 建行与分组两阶段:基金已加入后分组失败只提示,不回滚。
      let groupFailed = false
      if (addGroup) {
        try { await api.put(`/api/funds/${code}`, { group: addGroup }) } catch (e) {
          if (e instanceof ApiError && e.status === 401) return
          groupFailed = true
        }
      }
      markAdded({ code, name: label, kind: 'watch', group: groupFailed ? '' : addGroup })
      setToast(groupFailed ? `⚠ 已加自选 ${label}，但分组设置失败` : `✓ 已加自选 ${label}`)
      void reload()
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 401)) {
        setToast(`✗ 加自选失败 ${label}：${e instanceof Error ? e.message : '未知错误'}`)
      }
    } finally {
      setBusy(code, false)
    }
  }, [addGroup, markAdded, reload, setBusy, setToast])
  const addHold = useCallback((fund: FundSearchResult) => {
    setPosForm({
      code: fund.code, name: fund.name, create: true, group: addGroup || undefined,
      officialNav: fund.nav && fund.nav_date ? { nav: fund.nav, date: fund.nav_date } : null,
    })
  }, [addGroup, setPosForm])
  const onPosFormDone = useCallback((target: PosFormTarget, summary?: string, info?: { groupFailed?: boolean }) => {
    if (target.create) {
      markAdded({
        code: target.code, name: target.name || target.code, kind: 'hold',
        group: info?.groupFailed ? '' : target.group ?? '',
      })
    }
    void reload()
    if (summary) setToast(summary)
  }, [markAdded, reload, setToast])
  const showTracked = useCallback((_kind: 'held' | 'watch', code: string) => {
    const row = trackedRows.get(code)
    if (row) openDrawer(row)
  }, [trackedRows, openDrawer])

  const fundsLen = valuation?.funds.length ?? 0
  const cached = valuation?.cached ?? false
  const elapsed = valuation?.server_elapsed_ms ?? null
  // v1.6.45:刷新按钮移顶栏(App 壳层 #fc-header-refresh 插槽),数据态留在本页,portal 注入。
  // App 与页面同次挂载，提交 DOM 后、浏览器绘制前取得刷新插槽。
  const [headerSlot, setHeaderSlot] = useState<HTMLElement | null>(null)
  useLayoutEffect(() => {
    setHeaderSlot(document.getElementById('fc-header-refresh'))
  }, [])
  // v1.6.6:收益图与详情抽屉误差时间线用这个版本号决定缓存失效 —— lastFetched 时间戳
  // 每次主刷新都会更新(useFundsData),作 key 唯一,无需额外 counter state。
  // lastFetched=null 时取 0(冷启动)。
  const refreshVersion = lastFetched?.getTime() ?? 0
  // v1.6.13 P1-2:市场指数默认轮播按持仓/自选所在市场驱动(无关市场不进默认,只在展开看)
  const relevantMarkets = useMemo(
    () => marketsFromRegions((valuation?.funds ?? []).map((f) => f.region)),
    [valuation],
  )
  // 手机只保留自定义分组。列表页放在标题旁，汇总与市场页保留原有独立入口。
  const inlineGroups = isMobile && tab !== 'summary' && !isMarketTab(tab)
  const mobileGroups = isMobile ? (
    <FundsTabs tab={tab} setTab={setTab} groups={groups} marketActive={isMarketTab(tab)} hideSystemTabs />
  ) : null
  const marketAlert = formatMarketAlert(valuation?.snapshot, marketStatusAt(valuation?.market_times), relevantQuotesLive(valuation?.market_times, relevantMarkets))
    ?? staleMarketAlert(valuation?.market_times, relevantMarkets)
  const references = (valuation?.funds ?? []).flatMap(fund => {
    const status = navReferenceStatus(fund)
    const pos = posMap[fund.code]
    return status && pos && !pos.cleared_today && !pending.removedCodes.has(fund.code) ? [{ fund, status }] : []
  })
  const withdrawnCount = references.filter(({ status }) => status === 'withdrawn').length
  const referenceDetails = references.map(({ fund, status }) => {
    const label = { lagging: '净值日期落后', expired: '净值已过期', withdrawn: '净值待核实', missing: '暂无可用净值' }[status]
    return (
      <div key={fund.code}>
        <b>{fund.name || fund.code} · {label}</b>{' '}
        {status === 'missing' || !fund.actual?.date ? '份额已保留，市值和持有收益暂未计入合计。' : <>
          {status === 'lagging' && `账本已到 ${fund.nav_lag_ledger_date}，`}
          {status === 'withdrawn' && '该日净值已撤回，暂不计持有收益。'}
          市值暂按 {fund.actual.date} 的净值 {fund.actual.nav} 显示。
        </>}
      </div>
    )
  })
  return (
    // v1.9.4 #2 → codex R2-P2:MaskProvider 已提升到 App 壳层(useFundsPreferences.mask 同源),
    // 本页不再自挂 Provider;深层金额消费方 useMask() / 浅层 prop 链两条路照旧。
    <div className="page">
      {headerSlot ? createPortal(
        <RefreshButton
          loading={fetching} cached={cached} elapsed={elapsed}
          lastFetched={lastFetched} rebuiltAt={rebuiltAt} dataVersion={`${lastFetched?.getTime() ?? ''}:${valuation?.snapshot?.as_of ?? ''}`} error={error}
          refreshState={refreshState} refreshLayer={refreshLayer}
          refreshSec={refreshSec} nextRefreshAt={nextRefreshAt}
          onReload={() => void reload()}
          compact={isMobile}
        />,
        headerSlot,
      ) : null}
      {/* 首载(含冷启动 202 轮询)先放同高占位:行情条随首个 payload 出现时,导航与正文不再整体下移。
          有 payload 后交给 MarketIndexBar 自行决定是否渲染(无相关指数时为 null)。
          v1.12.41:按「尚未成功加载且未失败」判断，202 轮询两次请求之间不再撤掉占位(每 2 秒上下跳)。 */}
      {valuation ? (
        <MarketIndexBar
          marketTimes={valuation.market_times} relevantMarkets={relevantMarkets}
          lastFetched={lastFetched} alert={marketAlert}
        />
      ) : !hasLoaded && !error ? (
        <div className="mkt-bar-placeholder" aria-hidden="true">
          <div className="mkt-groups">
            <span className="mkt-group">
              <span className="mkt-group-head"><span className="mkt-group-label"><Skeleton w={56} h={10} /></span></span>
              <span className="mkt-item"><span className="mkt-item-chg"><Skeleton w={72} h={12} /></span></span>
            </span>
          </div>
          <div className="mkt-ctrl">
            <span className="mkt-meta"><span className="mkt-updated"><Skeleton w={96} h={10} /></span></span>
          </div>
        </div>
      ) : null}

      {references.length > 0 && (
        <div className="form-error" role="status">
          {references.length === 1 ? referenceDetails : (
            <details>
              <summary>
                {references.length} 只持仓缺少有效净值{withdrawnCount > 0 && `，其中 ${withdrawnCount} 只净值待核实`}
              </summary>
              {referenceDetails}
            </details>
          )}
          {references.some(({ status }) => status !== 'missing') && '参考净值不用于记账或结算。'}
        </div>
      )}

      {Object.entries(watchMeta).map(([code, meta]) => meta.cost_review_invalid ? (
        <div key={code} className="form-error" role="alert">
          <b>{meta.name || code} · 成本核对记录异常</b>{' '}
          这只基金的定投记账和在途结算暂缓，原记录已保留。修复核对记录后会继续处理，不影响渠道扣款。
        </div>
      ) : meta.cost_review ? (
        <div key={code} className="form-error" role="status">
          <b>{meta.name || code} · 成本待核对</b>{' '}
          {meta.cost_review.retracted?.length ? `${meta.cost_review.retracted.join('、')} 的成交净值已撤回。核对前暂缓这只基金的买卖记账和定投补记。` : null}
          {meta.cost_review.deferred.length ? `从 ${meta.cost_review.deferred[0]} 起定投补记与卖出冲突，这只基金暂缓自动记账，不影响渠道扣款。` : null}
          {meta.cost_review.late.length ? '买入份额已入账，相关卖出收益和剩余持仓成本待核对。' : null}
          {canWrite ? <button type="button" className="btn" onClick={() => setPosForm({
            code, name: meta.name || code, create: false,
          })}>核对持仓</button> : null}
        </div>
      ) : null)}

      {/* 桌面导航回到行情条下方，与正文左侧对齐；手机仍使用底栏。 */}
      {!isMobile ? <FundsTabs tab={tab} setTab={setTab} groups={groups} marketActive={isMarketTab(tab)} /> : null}

      {isMarketTab(tab) && summary ? (
        <MarketSummaryBar
          rows={rows} posMap={valuedPositions} watchMeta={watchMeta}
          market={groupFromMarketTab(tab)} mask={prefs.mask}
          onClose={() => setTab('summary')}
          bookedIsToday={isBookedToday(summary)}
          portfolioTotalCost={toNum(summary.daily_cost ?? summary.total_cost)}
        />
      ) : (
        <div className="cockpit-page-head">
          <div>
            <h1>{tab === 'summary' ? '资产总览' : tab === 'holding' ? '我的持仓' : tab === 'watch' ? '自选观察' : isMarketTab(tab) ? `${groupFromMarketTab(tab)}账户` : tab}</h1>
          </div>
          {inlineGroups ? mobileGroups : (
            <div className="row-actions">
              {canWrite && tab === 'summary' ? <button type="button" className="btn btn-primary" onClick={() => ov.setShowAdd(true)}>＋ 添加基金</button> : null}
            </div>
          )}
        </div>
      )}

      {/* v1.9.4 M3:汇总页不渲染搜索框 —— 汇总是市场/分组卡片视图,无列表可过滤、非添加场景
          (实景截图核实首屏被推走 ~50px);列表页(持仓/自选/分组/市场)保留搜索 + 添加。 */}
      {tab !== 'summary' ? (
        <SearchAddBar
          query={searchQ} onQuery={setSearchQ} status={addStatus}
          trackedResults={trackedResults}
          onShowTracked={showTracked}
          defaultAddKind={defaultAddKind} busyCodes={busyCodes} pendingCodes={pendingCodes}
          onAddWatch={(fund) => void addWatch(fund)}
          onAddHold={addHold}
          onAddManual={(kw) => { ov.setAddPrefill(kw ?? ''); ov.setShowAdd(true) }}
        />
      ) : null}

      {!inlineGroups && mobileGroups}

      {!isMarketTab(tab) && (summary || (hasLoaded && tab === 'summary')) ? (
        <FundsSummaryBar
          summary={summary ?? { total_market: null, total_cost: null, total_rate: null }}
          pending={!summary} pendingError={error}
          rows={rows} posMap={valuedPositions} watchMeta={watchMeta}
          // v1.9.47:汇总页保留完整收益图；持仓/自选/分组列表统一用一行摘要，避免桌面表格也被顶部曲线推走。
          compact={tab !== 'summary'}
          onCompactTap={() => setTab('summary')}
          mask={prefs.mask} profitAmt={prefs.profitAmt}
          cached={cached} elapsedMs={elapsed} lastFetched={lastFetched}
          refreshVersion={refreshVersion}
          onPickMarket={setTab}
        />
      ) : null}

      {tab === 'summary' && !summary && error ? (
        <EmptyState
          icon={<Icon name="alert" size={40} />}
          title="加载失败"
          hint={error}
          action={<button type="button" className="btn btn-sm" onClick={() => void reload()}>重试</button>}
        />
      ) : tab === 'summary' && !summary && !hasLoaded ? (
        // 首载与冷启动 202 轮询：骨架常驻到首个结果，不在两次请求之间换成空状态
        <SkeletonSummary />
      ) : tab === 'summary' && !summary && refreshState === 'refreshing' ? (
        // v1.12.41:资金事实变化后 202 清空了旧金额(useFundsData),后台重算完成前持续显示「更新中」,
        // 不出「暂无汇总数据 + 重试」(那像故障),也不在每轮轮询之间闪烁。
        <div role="status" aria-label="汇总数据更新中">
          <EmptyState
            icon={<Icon name="clock" size={40} />}
            title="汇总更新中"
            hint="数据有更新，正在重新计算，完成后自动显示"
          />
        </div>
      ) : tab === 'summary' && !summary && loading ? (
        null
      ) : tab === 'summary' && !summary && !loading ? (
        <EmptyState
          icon={<Icon name="chart" size={40} />}
          title="暂无汇总数据"
          action={<button type="button" className="btn btn-sm" onClick={() => void reload()}>重试</button>}
        />
      ) : tab === 'summary' && summary ? (
        <>
          <SummaryView rows={rows} posMap={valuedPositions} watchMeta={watchMeta} groups={groups} marketGroups={marketGroups} mask={prefs.mask} onPick={setTab} bookedIsToday={summary ? isBookedToday(summary) : false} portfolioTotalCost={toNum(summary.daily_cost ?? summary.total_cost)} />
          {/* v1.6.21:今日动向(持仓今日涨跌榜)—— 点行进详情抽屉「我的收益」tab */}
          {/* v1.6.57 codex round-2 P3:cleared_today 虚拟行已清仓,不该出现在"持仓涨跌榜",
              在传给 TodayMovers 前过滤掉(组件语义就是 current holdings) */}
          <TodayMovers
            positions={Object.values(valuedPositions).filter((p) => !p.cleared_today)}
            mask={prefs.mask}
            onSelect={(code) => { const r = rows.find((x) => x.code === code); if (r) ov.openDrawer(r, 'mine') }}
          />
        </>
      ) : (
        <>
          <FundsToolbar
            filteredCount={valuation ? filtered.length + pendingRows.length : null}
            riskFilter={riskFilter} toggleRisk={toggleRisk} clearRisk={() => setRiskFilter(null)}
            activeTag={activeTag} setActiveTag={setActiveTag} clearTag={() => setActiveTag(null)} allTags={allTags}
            pnlQualityFilter={pnlQualityFilter} togglePnlQualityFilter={togglePnlQualityFilter} clearPnlQualityFilter={() => setPnlQualityFilter(null)}
            showFilter={ov.showFilter} setShowFilter={ov.setShowFilter} filterRef={filterRef}
            sort={sort} setSort={setSort} sortBy={sortBy}
            sortAvailability={sortAvailability}
            showSortMore={ov.showSortMore} setShowSortMore={ov.setShowSortMore} sortRef={sortRef}
            isMobile={isMobile} isCompactList={isCompactList} view={prefs.view} changeView={prefs.changeView}
            showSettings={ov.showSettings} setShowSettings={ov.setShowSettings} settingsRef={settingsRef}
            mask={prefs.mask} toggleMask={prefs.toggleMask}
            profitAmt={prefs.profitAmt} toggleProfit={prefs.toggleProfit}
            showColCfg={ov.showColCfg} setShowColCfg={ov.setShowColCfg}
            toggleCol={columns.toggleCol} listCols={columns.listCols} resetCols={columns.resetCols}
            hiddenColKeys={holdingColsApplicable ? undefined : HOLDING_ONLY_COL_KEYS}
          />

          {/* v1.6.40 #4:标签 chip 行移入「筛选(N)」popover(原 .tagfilter 独占一行已删) */}

          {selCodes.size > 0 ? (
            <div className="bulk-bar">
              <span>已选 <b>{selCodes.size}</b> 只{batchWaiting ? ' · 正在核对' : ''}</span>
              {/* v1.9.4 #3:read_only 隐藏批量写操作(移动分组/删除必 403),清空选择保留 */}
              {canWrite ? (
                <>
                  <button className="btn btn-sm" onClick={() => void bulkMove()} disabled={bulkBusy || batchWaiting}>移动分组</button>
                  <button className="btn btn-sm btn-danger" onClick={() => void bulkDelete()} disabled={bulkBusy || batchWaiting}>{bulkBusy ? '处理中…' : '删除'}</button>
                </>
              ) : null}
              <button className="btn btn-sm" onClick={clearSel} disabled={bulkBusy}>清空</button>
            </div>
          ) : null}

          {sorted.length === 0 && pendingRows.length === 0 ? (
            <FundsEmptyState
              error={error} loading={loading} view={prefs.view} fundsLen={fundsLen}
              q={q} searchQ={searchQ} activeTag={activeTag} riskFilter={riskFilter} pnlQualityFilter={pnlQualityFilter} tab={tab}
              onReload={() => void reload()}
              onAddFund={() => ov.setShowAdd(true)}
              onLoadDemo={() => void loadDemo()} demoBusy={demoBusy}
              onAddManualWithPrefill={(kw) => { ov.setAddPrefill(kw); ov.setShowAdd(true) }}
              onClearFilters={clearFilters}
            />
          ) : (
            <>
              {/* 复审#4 搜索时标明:下方是「你列表中的匹配」,与搜索框下拉的「可添加新基金」区分。
                  v1.9.40 UI-COPY:read_only 的搜索框下拉整个不展开(SearchAddBar showDD 由 canWrite 门控),
                  「用上方搜索框下拉可添加」指向一个不存在的入口 —— 只读时只留匹配计数。 */}
              {q ? (
                <div className="search-context">列表中匹配「{searchQ.trim()}」 · {sorted.length + pendingRows.length} 只</div>
              ) : null}
              {prefs.view === 'card' ? (
                <FundsGrid
                  sorted={displayRows} posMap={posMap} watchMeta={watchMeta} mask={prefs.mask} profitAmt={prefs.profitAmt}
                  onSelect={(f) => ov.openDrawer(f)}
                  onOpenDailyPnl={(f) => ov.openDrawer(f, 'mine')}
                />
              ) : (
                <FundsTable
                  sorted={displayRows} posMap={posMap} watchMeta={watchMeta}
                  visibleCols={tableCols} sort={sort} toggle={toggle} sortAvailability={sortAvailability}
                  selCodes={selCodes} allSelected={allSelected} toggleSel={toggleSel} toggleSelAll={toggleSelAll}
                  canSelect={canWrite}
                  canReorder={canReorder} dragCode={dragCode} setDragCode={setDragCode} onReorder={reorderTo}
                  mask={prefs.mask} profitAmt={prefs.profitAmt} riskFilter={riskFilter} toggleRisk={toggleRisk}
                  onSelect={(f) => ov.openDrawer(f)}
                  onBuy={(fd) => ov.setBuyFund({ code: fd.code, name: fd.name })}
                  onSell={(fd, p) => ov.setSellFund({ code: fd.code, name: fd.name, shares: p?.shares ?? null })}
                  onSetPosition={(fd) => ov.setPosForm({ code: fd.code, name: fd.name, create: false, officialNav: officialNavOf(fd) })}
                  onDelete={(code, name) => void rowDelete(code, name)}
                  onOpenDailyPnl={(f) => ov.openDrawer(f, 'mine')}
                />
              )}

              {/* v1.6.40 #5:加载更多(卡片/列表共用,在视图分支外层)—— 仅当还有未渲染行时显示 */}
              {visibleCount < sorted.length ? (
                <div className="load-more-bar">
                  <button type="button" className="load-more-btn" onClick={loadMore}>
                    加载更多 · 已显示 {visibleRows.length} / {sorted.length}
                  </button>
                </div>
              ) : null}
            </>
          )}
        </>
      )}

      <FundsModals
        holdingUnavailable={hasLoaded && !valuation} selected={ov.selected} selectedDrawerTab={ov.selectedDrawerTab} onCloseDrawer={() => ov.setSelected(null)}
        onDrawerChanged={() => void reload()}
        onDrawerDeleted={() => {
          if (ov.selected) markRemoved([ov.selected.code])
          ov.setSelected(null)
          void reload()
        }}
        posMap={posMap} watchMeta={watchMeta} bookedDate={summary?.booked_date ?? null} fundStatus={addStatus} groups={groups}
        tab={tab} setTab={setTab}
        showAdd={ov.showAdd} setShowAdd={ov.setShowAdd}
        addPrefill={ov.addPrefill} setAddPrefill={ov.setAddPrefill}
        defaultAddKind={defaultAddKind} busyCodes={busyCodes} pendingCodes={pendingCodes}
        onAddWatch={(fund) => void addWatch(fund)} onAddHold={addHold} onShowTracked={showTracked}
        posForm={ov.posForm} setPosForm={ov.setPosForm} onPosFormDone={onPosFormDone}
        buyFund={ov.buyFund} setBuyFund={ov.setBuyFund}
        sellFund={ov.sellFund} setSellFund={ov.setSellFund}
        toast={ov.toast} setToast={ov.setToast}
        showMobileSet={ov.showMobileSet} setShowMobileSet={ov.setShowMobileSet}
        view={prefs.view} mask={prefs.mask} toggleMask={prefs.toggleMask}
        profitAmt={prefs.profitAmt} toggleProfit={prefs.toggleProfit}
        onOpenCols={() => ov.setShowColCfg(true)} onReload={() => void reload()}
        refreshVersion={refreshVersion}
        fundsRevision={fundsRevision}
      />
      {/* v1.9.4 M5:移动底部主导航(fixed,≤640 显示;「更多」= 设置面) */}
      <MobileBar tab={tab} setTab={setTab} onMore={() => ov.setShowMobileSet(true)} />
      {/* v1.6.7:Modal-based confirm/prompt 替代 window.confirm/window.prompt(批量删/移动 + 行内删) */}
      {confirmDialog}
    </div>
  )
}

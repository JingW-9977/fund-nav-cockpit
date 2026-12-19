import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, api } from '../../api/client'
import type {
  DashboardPayload, PageRefresh, PageRefreshLayer, PortfolioSummary, Position, ValuationPayload,
} from '../../api/types'
import {
  LOAD_TIMEOUT_MS,
  REFRESH_BOUNDARY_GRACE_MS, REFRESH_BOUNDARY_RECHECK_MS, REFRESH_BOUNDARY_STALE_MS,
  REFRESH_IDLE_SEC, REFRESH_RETRY_SEC, REFRESH_TRADING_SEC, REFRESH_WAKE_STALE_SEC,
} from './constants'
import { anyMarketTrading } from './useMarketIndexPrefs'
import type { WatchMeta } from './types'
import { storageRemove } from '../../storage'



















export function useFundsData() {
  const [fundsRevision, setFundsRevision] = useState<string | null>(null)
  const [valuation, setValuation] = useState<ValuationPayload | null>(null)
  const [watchMeta, setWatchMeta] = useState<Record<string, WatchMeta>>({})
  const [posMap, setPosMap] = useState<Record<string, Position>>({})
  const [summary, setSummary] = useState<PortfolioSummary | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [refreshState, setRefreshState] = useState<PageRefresh['state'] | null>(null)
  // 最近一次 200 整页的发布层(cycle / overlay / funds_event / restored)；202 / 503 / 网络失败不改写。
  // 只透给顶栏刷新钮的 data-refresh-layer 供 e2e 与 DevTools 观察，不参与任何展示或清空判断。
  const [refreshLayer, setRefreshLayer] = useState<PageRefreshLayer | null>(null)
  const [retrySec, setRetrySec] = useState(5)
  const [hasLoaded, setHasLoaded] = useState(false)
  const failuresRef = useRef(0)
  // v1.6.45:自动刷新间隔由市场状态推导(盘中 5s / 盘后 5m),不再用户可选。
  // 旧 localStorage 'fc-refresh' 偏好作废,见下方一次性清理 effect。
  // v1.6.2:最后成功加载时戳,顶栏刷新按钮与行情条展示最后更新时间。
  // 比 cached/live 文字更具象 —— 用户能直接知道数据多新,而不是猜"实时"是几分钟前。
  const [lastFetched, setLastFetched] = useState<Date | null>(null)
  // v1.15.3:完整重建最近一次成功的时间(行情覆盖不算);重建失败时刷新按钮分开展示两个时间。
  const [rebuiltAt, setRebuiltAt] = useState<Date | null>(null)
  // v1.6.13:下次自动刷新的时间戳(ms epoch),喂顶栏 RefreshButton 倒计时进度环。
  // 不能用 lastFetched + refreshSec 反推 —— 手动刷新会更新 lastFetched 但不一定
  // 与自动刷新周期对齐;这里显式记录调度点,手动刷新时 reschedule 一并重置。
  const [nextRefreshAt, setNextRefreshAt] = useState<number | null>(null)
  const intervalRef = useRef<number | undefined>(undefined)
  // v1.6.7:竞态保护
  // - abortRef:上一次 in-flight 请求的 AbortController,新 load() 触发时 abort 它
  // - seqRef:request seq 计数,setState 之前比对 seq 防止旧请求 finally 还在跑
  //   (abort 抓 fetch reject;但 AbortError 之后的 outer try 块代码可能继续执行)
  const abortRef = useRef<AbortController | null>(null)
  const seqRef = useRef(0)
  // v1.8.13:唤醒补刷用的 ref 镜像 —— 事件监听器里读,避免把 state 塞进依赖导致反复重订阅。
  // lastFetchedRef = 最近一次成功加载的 ms epoch(0 = 从未成功);inFlightRef = 有请求在跑;
  // nextTradingTsRef = 最近 payload 的 next_trading_ts(epoch 秒,0 = 无),wake 判「错过边界」用。
  const lastFetchedRef = useRef(0)
  const inFlightRef = useRef(false)
  const nextTradingTsRef = useRef(0)
  // v1.9.2 codex P2:边界补刷因 in-flight 被跳过的「欠账」标记 —— 边界 timer 是一次性
  // 的,跳过后若在途请求带回的是边界前旧 payload 且已超出 STALE 容忍窗,boundary effect
  // 会直接放弃,最坏等 300s idle tick(回退 v1.8.13)。置此标记,最新请求 finally 清掉
  // in-flight 时若边界确已过且页面可见,立即补打一发;hidden 场景交给 wake 的
  // missedBoundary 分支,不在这里重复。
  const boundaryPendingRef = useRef(false)
  // v1.9.2 codex P3:卸载标记 —— 卸载 cleanup abort 在途请求后其 finally 仍会执行,
  // 若欠账在位会在组件已卸载后再发一笔 /api/dashboard(请求泄漏)。cleanup 置此标记
  // 闸死补打;setup 时复位(StrictMode 挂载重放会先跑一次 cleanup,标记不能残留)。
  const disposedRef = useRef(false)

  const load = useCallback(async () => {
    // 取消上次 in-flight(若有),避免后到响应覆盖新数据。v1.9.2 起走到这里且真有
    // 在途请求的只剩手动刷新(自动 tick / wake / 边界补刷都在入口处 in-flight 即跳过)。
    abortRef.current?.abort()
    const controller = new AbortController()
    abortRef.current = controller
    const seq = ++seqRef.current
    inFlightRef.current = true
    setLoading(true)
    // v1.9.2 超时兜底:到点主动 abort 本请求。timedOut 标记让 catch 能区分
    // 「超时中断」(要显式报错)与「被新请求顶替」(静默)两种 AbortError。
    let timedOut = false
    const timeoutId = window.setTimeout(() => {
      timedOut = true
      controller.abort()
    }, LOAD_TIMEOUT_MS)
    try {
      // 本 hook 已用 LOAD_TIMEOUT_MS 统一管理 dashboard 请求的生命周期；
      // 关闭 client 默认 timer，避免两个同值计时器竞态改变“超时/被顶替”判据。
      const dash = await api.get<DashboardPayload>('/api/dashboard', {
        signal: controller.signal,
        timeoutMs: 0,
      })
      const val = dash.valuation, watch = dash.watchlist, port = dash.portfolio
      const refresh: PageRefresh | undefined = dash.refresh
      // seq 兜底:若 await 过程中又触发了新 load,放弃本次 setState
      if (seqRef.current !== seq) return
      const meta: Record<string, WatchMeta> = {}
      for (const w of watch.funds) {
        meta[w.code] = {
          name: w.name, has_position: w.has_position, desc: w.desc,
          tags: w.tags ?? [], group: w.group ?? '', dca: w.dca ?? null,
          cost_review: w.cost_review,
          cost_review_invalid: w.cost_review_invalid,
          region: w.region ?? null,
          market_group: w.market_group ?? undefined,
          pending_buy_count: w.pending_buy_count ?? undefined,
          mutual_unchecked_count: w.mutual_unchecked_count,
          pending_buy_amount: w.pending_buy_amount ?? undefined,
          pending_sell_count: w.pending_sell_count ?? undefined,
          failed_pending_count: w.failed_pending_count ?? undefined,
        }
      }
      const pm: Record<string, Position> = {}
      for (const p of port.positions) pm[p.code] = p
      setValuation(val)
      setFundsRevision(dash.funds_revision ?? null)
      setHasLoaded(true)
      setWatchMeta(meta)
      setPosMap(pm)
      setSummary(port.summary)
      lastFetchedRef.current = Date.now()
      nextTradingTsRef.current = val.market_times?.next_trading_ts ?? 0
      const computedAt = refresh ? Date.parse(refresh.computed_at) : Date.now()
      setLastFetched(Number.isFinite(computedAt) ? new Date(computedAt) : null)
      const rebuilt = refresh?.rebuilt_at ? Date.parse(refresh.rebuilt_at) : NaN
      setRebuiltAt(Number.isFinite(rebuilt) ? new Date(rebuilt) : null)
      setRefreshState(refresh?.state ?? null)
      setRefreshLayer(refresh?.layer ?? null)
      failuresRef.current = 0
      if (refresh?.state === 'refreshing' && Number.isFinite(refresh.retry_after_ms)) {
        // 已有快照也按后端给出的重建节奏轮询；最短 2 秒避免异常值造成请求风暴。
        setRetrySec(Math.max(2, Math.min(30, Math.ceil(refresh.retry_after_ms / 1000))))
      } else if (refresh?.state === 'error' && Number.isFinite(refresh.retry_after_ms)) {
        // 错误退避继续至少 5 秒，避免上游异常时高频重试。
        setRetrySec(Math.max(5, Math.min(30, Math.ceil(refresh.retry_after_ms / 1000))))
      } else {
        setRetrySec(5)
      }
      // 失败态要持续到下一次成功。若在请求开始时清空,5s 自动重试期间会反复闪掉「失败」。
      setError(null)
    } catch (e) {
      if (e instanceof DOMException && e.name === 'AbortError') {
        // v1.9.2:超时主动 abort(此时 seq 仍最新,没有新请求顶替)→ 显式报超时,
        // 不静默吞掉 —— 用户能看到「为什么没刷出来」;下一 tick 由 finally 清
        // inFlightRef 后照常重试。被新 load 顶替的 AbortError 仍静默(新请求在跑)。
        if (timedOut && seqRef.current === seq) {
          setError('刷新超时,已中断本次请求,下个周期自动重试')
          failuresRef.current += 1
          setRetrySec(Math.min(30, 5 * 3 ** (failuresRef.current - 1)))
          setRefreshState((state) => state === null ? null : 'error')
        }
        return
      }
      if (seqRef.current !== seq) return  // 兜底:被新 load 顶替了
      if (!(e instanceof ApiError && (e.status === 202 || e.status === 401))) {
        failuresRef.current += 1
        setRetrySec(e instanceof ApiError && e.retryAfterMs != null
          ? Math.max(5, Math.min(30, Math.ceil(e.retryAfterMs / 1000)))
          : Math.min(30, 5 * 3 ** (failuresRef.current - 1)))
      }
      if (e instanceof ApiError && (e.status === 202 || e.status === 503)) {
        if (e.status === 202) {
          const retryAfterMs = Number.isFinite(e.retryAfterMs) ? e.retryAfterMs as number : 2000
          setRetrySec(Math.max(2, Math.min(30, Math.ceil(retryAfterMs / 1000))))
        }
        // 202 表示新资金事实正在重建。已有成功 payload 时保留名称、排序、持仓身份，
        // 但清空旧金额/份额并用 refreshState 明示「后台更新中」；否则会把资金写入前快照
        // 当成新余额，或让详情抽屉瞬间误报未持仓。
        // 503 仍表示服务端拒绝旧快照，按原契约清空。
        if (e.status === 202 && lastFetchedRef.current > 0) {
          setPosMap((previous) => Object.fromEntries(Object.entries(previous).map(([code, pos]) => [code, {
            ...pos,
            refresh_pending: true,
            shares: null, cost: null, nav: null, market_val: null, total_cost: null,
            pnl_rate: null, est_rate: null, weight_pct: null,
            estimated_daily_pnl: null, official_daily_pnl: null, preview_daily_pnl: null,
            booked_daily_pnl: null, daily_pnl_error: null, booking_preview: null,
            cash_dividend: null, cash_dividend_counted: null,
            estimated_daily_pnl_pct: null, official_daily_pnl_pct: null,
            daily_pnl_error_pct: null, pending_buy_amount: null, pnl_history_shares: null,
          }])))
          setSummary(null)
          nextTradingTsRef.current = 0
        } else if (e.status === 503) {
          setFundsRevision(null)
          setValuation(null); setWatchMeta({}); setPosMap({}); setSummary(null)
          setLastFetched(null)
          setRebuiltAt(null)
          nextTradingTsRef.current = 0
        } else {
          nextTradingTsRef.current = 0
        }
        boundaryPendingRef.current = false
        setRefreshState(e.status === 202 ? 'refreshing' : 'error')
        setError(e.status === 202 ? null : e.message)
        return
      }
      if (!(e instanceof ApiError && e.status === 401)) {
        setError(e instanceof Error ? e.message : '加载失败')
        setRefreshState((state) => state === null ? null : 'error')
      }
    } finally {
      window.clearTimeout(timeoutId)
      // loading/inFlight 只在 seq 仍最新时清掉,避免旧 finally 把新请求的状态弄脏
      // (超时 abort 走这里:seq 最新 → inFlightRef 必被清,自动刷新不停摆)
      if (seqRef.current === seq) {
        setLoading(false)
        inFlightRef.current = false
        // v1.9.2 codex P2:补上被 in-flight 跳过的边界一发。条件同 wake 的
        // missedBoundary:页面可见 + 边界确已成过去(本请求若带回开盘后新 payload,
        // nextTradingTsRef 已指向未来的下个边界 → 条件不成立,自然不补)。每次跳过
        // 至多补一发:补打那发不再经过边界 timer,不会再置标记,无连打回路;若在途
        // 请求 hang 到超时,LOAD_TIMEOUT_MS abort 后也走这里 → 欠账最迟 20s 内补上。
        if (boundaryPendingRef.current) {
          boundaryPendingRef.current = false
          const visible = typeof document === 'undefined' || !document.hidden
          const boundary = nextTradingTsRef.current
          // disposedRef:卸载后不再补打(codex P3,防卸载后请求泄漏)
          if (!disposedRef.current && visible && boundary > 0 && Date.now() >= boundary * 1000) void load()
        }
      }
    }
  }, [])

  // v1.6.45:盘中(任一市场交易中)5s / 盘后 5m。首屏 valuation 未到时按盘后起步,
  // 首次加载返回 market_times 后若在盘中,refreshSec 翻转 → schedule effect 自动重建 interval。
  // v1.8.13:首屏就失败(valuation 从未拿到)走 30s 重试档 —— market_times 未知时按 300s 睡,
  // 手机唤醒瞬间网络未就绪这类瞬时失败会白等 5 分钟。已有数据后的失败仍按市场档重试。
  const refreshSec = refreshState === 'refreshing' ? (valuation ? retrySec : 2) : refreshState === 'error' ? retrySec : valuation
    ? (anyMarketTrading(valuation.market_times) ? REFRESH_TRADING_SEC : REFRESH_IDLE_SEC)
    : error ? REFRESH_RETRY_SEC : REFRESH_IDLE_SEC

  // v1.6.13:可重排的自动刷新调度。清掉旧 interval → 重建,并记下 nextRefreshAt。
  // 抽成独立函数(而非内联 effect)是为了让"手动刷新"也能调用它重置倒计时。
  const schedule = useCallback(() => {
    window.clearInterval(intervalRef.current)
    setNextRefreshAt(Date.now() + refreshSec * 1000)
    intervalRef.current = window.setInterval(() => {
      // v1.8.13:跳过(hidden)也先推进 nextRefreshAt —— 它语义是「下一次自动刷新尝试」,
      // 不推进的话回前台后倒计时环长时间显示"已过期"却没动静,加重"没在刷"的观感。
      setNextRefreshAt(Date.now() + refreshSec * 1000)
      // v1.6.17:后台标签页 / 锁屏(document.hidden)跳过自动刷新 —— /api/dashboard 是重操作
      // (跑全量估值引擎),挂后台持续打后端无意义;回前台由 wake 补刷或下一 tick 恢复。
      if (typeof document !== 'undefined' && document.hidden) return
      // v1.9.2 轮询抗卡死:有请求在跑就跳过本 tick(同 wake 的闸)—— 原先无条件
      // load() 会掐掉上一轮慢请求,「每发都 >5s」时页面持续冻结(每发响应都进不了
      // setState);让慢请求跑完,LOAD_TIMEOUT_MS 保证它必然终结。
      if (inFlightRef.current) return
      void load()
    }, refreshSec * 1000)
  }, [refreshSec, load])

  // v1.6.13:手动刷新 = 立刻 load + 重排下次自动刷新(倒计时归零重走),符合
  // "手动刷新后重置倒计时"。
  // v1.9.2 自审(codex P3 同类):await 期间若已卸载,不再 schedule() —— 卸载后重建
  // 的 interval 没有任何 cleanup 会清它(schedule effect 的 cleanup 已跑过),变成
  // 每周期都在卸载后发 /api/dashboard 的僵尸轮询,比 P3 的一次性泄漏更重。
  const reload = useCallback(async () => {
    await load()
    if (disposedRef.current) return
    schedule()
  }, [load, schedule])

  useEffect(() => { void load() }, [load])
  useEffect(() => {
    const onRestore = () => { void load() }
    window.addEventListener('fc:data-restored', onRestore)
    return () => window.removeEventListener('fc:data-restored', onRestore)
  }, [load])

  // v1.6.45:旧「自动刷新间隔」用户偏好键作废,一次性清掉,避免残留误导排查
  useEffect(() => { storageRemove('fc-refresh') }, [])

  useEffect(() => {
    schedule()
    return () => window.clearInterval(intervalRef.current)
  }, [schedule])

  // v1.8.13:回前台立即补刷 —— 后台 tick 被 document.hidden 跳过后,若停在盘后 300s 档
  // (隔夜/午休/盘前留着的标签页或 PWA),下一次自动刷新最远 5 分钟,期间数据冻结,
  // 用户只能手动刷新页面。回前台时距上次成功加载超过 REFRESH_WAKE_STALE_SEC 就立刻
  // load + 重排调度;加载成功后 market_times 若显示盘中,refreshSec 翻转会再重建 interval。
  // pageshow(persisted)兜 bfcache 恢复的同症状;in-flight 时不叠加请求。
  const wake = useCallback(() => {
    if (typeof document !== 'undefined' && document.hidden) return
    if (inFlightRef.current) return
    // codex P2:hidden 跨过 next_trading_ts 边界(边界定时器到点被跳过)后回前台,
    // 若恰在 30s 新鲜窗内,原闸门会把这次补刷也吞掉 —— 开盘前刚加载过的页面会继续
    // 显示休市 payload 直到 300s tick。边界已成过去 → 无视新鲜窗强制补刷。
    const boundary = nextTradingTsRef.current
    const missedBoundary = boundary > 0 && Date.now() >= boundary * 1000
    const last = lastFetchedRef.current
    if (!missedBoundary && last && Date.now() - last < REFRESH_WAKE_STALE_SEC * 1000) return
    void load()
    schedule()
  }, [load, schedule])

  useEffect(() => {
    if (typeof document === 'undefined') return
    const onVisible = () => wake()
    const onPageShow = (e: PageTransitionEvent) => { if (e.persisted) wake() }
    document.addEventListener('visibilitychange', onVisible)
    window.addEventListener('pageshow', onPageShow)
    return () => {
      document.removeEventListener('visibilitychange', onVisible)
      window.removeEventListener('pageshow', onPageShow)
    }
  }, [wake])

  // v1.8.13:盘后档按 market_times.next_trading_ts 对齐一发唤醒 —— 前台跨 09:30 开盘 /
  // 13:00 午休恢复时,不再等最长 300s 的 idle tick 才发现开盘。到点 load 后若确实开盘,
  // refreshSec 翻转由 schedule effect 重建 5s interval;若是节假日(仍休市),新 payload
  // 会带指向再下一时段的 ts,本 effect 依 valuation 重挂再睡 —— 不预测日历,自愈零维护。
  // 边界刚过 ≤STALE 窗仍短重查(后端 5s TTL 旧 payload / 客户端钟快时不放弃);
  // hidden 时到点不打(回前台由 wake 补刷);后端算不出下一时段(null)→ 不挂定时器,行为同 v1.8.12。
  useEffect(() => {
    if (refreshSec !== REFRESH_IDLE_SEC) return
    const ts = valuation?.market_times?.next_trading_ts
    if (!ts) return
    const sinceBoundary = Date.now() - ts * 1000 // >0 = 边界已过
    let delay: number
    if (sinceBoundary <= 0) delay = -sinceBoundary + REFRESH_BOUNDARY_GRACE_MS
    else if (sinceBoundary <= REFRESH_BOUNDARY_STALE_MS) delay = REFRESH_BOUNDARY_RECHECK_MS
    else return // 边界已过超出容忍窗:陈旧 payload,交给常规 tick
    const timer = window.setTimeout(() => {
      if (typeof document !== 'undefined' && document.hidden) return
      // v1.9.2:同 tick 的 in-flight 闸 —— 不打断在途请求;其响应自带最新
      // market_times,若确已开盘 refreshSec 翻转仍会由 schedule effect 重建 interval。
      // codex P2:timer 一次性,跳过即置欠账标记 —— 在途请求若带回边界前旧 payload
      // 且已超出 STALE 窗,boundary effect 会放弃短重查;由 load finally 兜底补打。
      if (inFlightRef.current) {
        boundaryPendingRef.current = true
        return
      }
      void load()
      schedule()
    }, delay)
    return () => window.clearTimeout(timer)
  }, [refreshSec, valuation, load, schedule])

  // 组件卸载时取消 in-flight 请求,避免 setState on unmounted warning。
  // v1.9.2 codex P3:先标记卸载 + 清边界欠账再 abort —— abort 触发的 finally 若仍消费
  // 欠账,会在卸载后再发一笔 /api/dashboard。setup 复位标记:StrictMode 会「挂载→
  // cleanup→重放」,不复位的话 dev 下重放后欠账补打被永久闸死。
  useEffect(() => {
    disposedRef.current = false
    return () => {
      disposedRef.current = true
      boundaryPendingRef.current = false
      abortRef.current?.abort()
    }
  }, [])

  return {
    valuation, watchMeta, posMap, fundsRevision, summary,
    loading: loading || (refreshState === 'refreshing' && !valuation), fetching: loading, error, refreshState, refreshLayer, hasLoaded,
    refreshSec,
    lastFetched, rebuiltAt, nextRefreshAt,
    reload,
  }
}

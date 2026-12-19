import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
} from 'react'
import { ApiError, api } from '../../../api/client'
import { fetchAndCacheReturnsValue, getReturnsBrowserCacheIdentity, readReturnsBrowserCaches, sameReturnsCacheIdentity, writeReturnsBrowserCaches, type ReturnsCacheIdentity, type ReturnsCacheToken } from '../../../api/returnsBrowserCache'
import type {
  PortfolioReturnPoint,
  PortfolioReturnPreview,
  PortfolioReturnScope,
  PortfolioReturnsPayload,
} from '../../../api/types'
import { dirClass, fmtMoney, fmtPct } from '../../../format'
import { maskMoney } from '../../../components/MaskContext'
import InfoTip from '../../../components/InfoTip'
import Modal from '../../../components/Modal'
import EarningsCalendar, { MONTHLY_EARNINGS_URL } from '../../../components/EarningsCalendar'
import { useMediaQuery } from '../../../useMediaQuery'
import { moneyAxisLabels, niceAxis } from './returnsAxis'

type ChartMode = 'rate' | 'pnl'
type RangeKey = '7' | '30' | '90' | 'ytd' | 'holding'
type OverviewRefreshState = 'idle' | 'retrying' | 'failed' | 'success'
type ReturnsBootstrapPayload = {
  schema: 'portfolio_returns_bootstrap_v1'
  ranges: Record<string, Record<PortfolioReturnScope, PortfolioReturnsPayload>>
  cache_identity?: ReturnsCacheToken
}
const BOOTSTRAP_RANGE_KEYS = ['days=7&period=days', 'days=30&period=days', 'days=90&period=days', 'days=30&period=ytd', 'days=30&period=holding'] as const

const VB_W = 720
const VB_H = 176
const PAD = { left: 52, right: 16, top: 32, bottom: 44 }
const OVERVIEW_VB_H = 120
const OVERVIEW_PAD = { left: 0, right: 6, top: 6, bottom: 4 }
const ALIGNMENT_REFRESH_MS = 5 * 60 * 1000

const RANGES: Array<{ key: RangeKey; label: string; title: string; period: 'days' | 'ytd' | 'holding'; days: number }> = [
  { key: '7', label: '7日', title: '近7日收益', period: 'days', days: 7 },
  { key: '30', label: '30日', title: '近30日收益', period: 'days', days: 30 },
  { key: '90', label: '90日', title: '近90日收益', period: 'days', days: 90 },
  { key: 'ytd', label: '今年', title: '今年收益', period: 'ytd', days: 30 },
  { key: 'holding', label: '持仓以来', title: '持仓以来收益', period: 'holding', days: 30 },
]

const SCOPES: Array<{ key: PortfolioReturnScope; label: string }> = [
  { key: 'all', label: '组合' },
  { key: 'a_share', label: 'A股' },
  { key: 'overseas', label: '海外' },
]

const EVENT_LABELS: Record<string, string> = {
  buy: '买入',
  sell: '卖出',
  cash_dividend: '分红',
  share_conversion: '份额折算',
}
interface PlotDatum {
  key: string
  x: number
  y: number
  value: number
  point?: PortfolioReturnPoint
  preview?: PortfolioReturnPreview
}

/** 「数据说明」里的持仓数据状态与刷新时间(只读;v1.12.60 删除误差诊断后不再可点)。 */
interface ReturnsDataStatus {
  label: string
  detail: string
  tone: 'ok' | 'waiting' | 'risk'
  freshness: string
  freshnessKind: 'live' | 'cache'
}

interface DataNote {
  key: string
  label: string
  detail: string
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function isNullableNumber(value: unknown): value is number | null {
  return value === null || (typeof value === 'number' && Number.isFinite(value))
}

function isNullableString(value: unknown): value is string | null {
  return value === null || typeof value === 'string'
}

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === 'string')
}

function isPrecision(value: unknown): boolean {
  return value === 'exact' || value === 'inferred' || value === 'unavailable'
}

function isQuality(value: unknown): boolean {
  return value === 'baseline' || value === 'official' || value === 'partial'
    || value === 'unavailable' || value === 'no_exposure'
}

/** API 客户端的泛型只做编译期约束；滚动发布或测试旧 mock 可能返回旧/空结构。
 *  收益图必须 fail closed 成局部错误态，不能让 malformed payload 拖垮整个持仓页。 */
function isPortfolioReturnsPayload(value: unknown): value is PortfolioReturnsPayload {
  if (!isRecord(value)
    || value.formula_version !== 'portfolio_twr_official_v1'
    || !['all', 'a_share', 'overseas'].includes(String(value.scope))
    || !isNullableString(value.as_of)
    || !isRecord(value.range)
    || !['days', 'ytd', 'holding'].includes(String(value.range.period))
    || !isNullableNumber(value.range.days)
    || !isNullableString(value.range.requested_start)
    || !isNullableString(value.range.period_start)
    || typeof value.range.period_complete !== 'boolean'
    || typeof value.range.end !== 'string'
    || !isRecord(value.coverage_thresholds)
    || typeof value.coverage_thresholds.official_min_pct !== 'number'
    || typeof value.coverage_thresholds.partial_min_pct !== 'number'
    || !isRecord(value.summary)
    || !isNullableNumber(value.summary.period_return)
    || !isNullableNumber(value.summary.period_pnl)
    || !isNullableNumber(value.summary.holding_return)
    || !isPrecision(value.summary.precision)
    || !Array.isArray(value.points)
    || !isRecord(value.comparison_domain)
    || !isRecord(value.comparison_domain.cumulative_return)
    || !isRecord(value.comparison_domain.cumulative_pnl)
    || typeof value.comparison_domain.cumulative_return.min !== 'number'
    || typeof value.comparison_domain.cumulative_return.max !== 'number'
    || typeof value.comparison_domain.cumulative_pnl.min !== 'number'
    || typeof value.comparison_domain.cumulative_pnl.max !== 'number'
    || !isRecord(value.quality)
    || !isPrecision(value.quality.precision)
    || !isStringArray(value.quality.degraded_codes)
    || !isRecord(value.quality.degraded_reasons)
    || (value.quality.mutual_gap_dates !== undefined && !isStringArray(value.quality.mutual_gap_dates))
    || (value.quality.mutual_gap_codes !== undefined && !isStringArray(value.quality.mutual_gap_codes))
    || !isStringArray(value.quality.nav_unavailable_codes)
    || !isStringArray(value.quality.earnings_degraded_codes)
    || !isRecord(value.fingerprints)
    || typeof value.fingerprints.transactions !== 'string'
    || typeof value.fingerprints.nav_data !== 'string') return false

  const pointsValid = value.points.every((point) => isRecord(point)
    && typeof point.date === 'string'
    && isNullableString(point.interval_start)
    && isNullableNumber(point.daily_return)
    && isNullableNumber(point.cumulative_return)
    && isNullableNumber(point.daily_pnl)
    && isNullableNumber(point.cumulative_pnl)
    && isNullableNumber(point.actual_exposure)
    && isNullableNumber(point.covered_exposure)
    && isNullableNumber(point.closing_exposure)
    && isNullableNumber(point.coverage_pct)
    && isQuality(point.quality)
    && isPrecision(point.precision)
    && isStringArray(point.events))
  if (!pointsValid) return false

  if (value.preview !== null) {
    const preview = value.preview
    if (!isRecord(preview)
      || typeof preview.date !== 'string'
      || !isNullableString(preview.base_date)
      || !(preview.base_quality === null || isQuality(preview.base_quality))
      || !isNullableNumber(preview.base_exposure)
      || !isNullableNumber(preview.base_age_days)
      || !isNullableString(preview.as_of)
      || !isNullableNumber(preview.daily_return)
      || !isNullableNumber(preview.cumulative_return)
      || !isNullableNumber(preview.daily_pnl)
      || !isNullableNumber(preview.cumulative_pnl)
      || preview.quality !== 'estimated'
      || typeof preview.contribution_count !== 'number'
      || typeof preview.missing_count !== 'number'
      || typeof preview.deduplicated_count !== 'number'
      || typeof preview.mixed_nav_dates !== 'boolean') return false
  }
  return true
}

function mutualGapNote(payload?: PortfolioReturnsPayload | null) {
  if (!payload) return null
  const count = payload.quality.mutual_gap_codes?.length ?? Object.values(payload.quality.degraded_reasons)
    .filter((reason) => reason === 'mutual_return_unverified').length
  if (!count) return null
  const threshold = payload.coverage_thresholds.partial_min_pct
  const dates = new Set(payload.quality.mutual_gap_dates ?? [])
  const points = payload.points.filter((point) => dates.has(point.date))
  const below = points.filter((point) => point.coverage_pct != null && point.coverage_pct < threshold).length
  const examples = points.slice(-3).map((point) => {
    const coverage = point.coverage_pct == null ? '' : ` 覆盖 ${point.coverage_pct.toFixed(2)}%`
    const blank = point.cumulative_return == null ? '，累计留空' : ''
    return point.date + coverage + blank
  }).join('、')
  const when = dates.size ? `${dates.size} 天有待核收益${examples ? '（' + examples + '）' : ''}。` : ''
  return {
    count,
    summary: below ? `${below} 天覆盖低于 ${threshold}%，当天累计收益留空` : '累计只计已核实部分',
    detail: `${when}覆盖率按全部期初市值计算。低于 ${threshold}% 时，当天收益和累计收益均留空。`
      + '达到门槛时只显示已核实部分。恢复计算后，累计包含此前已核实的贡献，不补算待核部分。',
  }
}

function parseDate(value: string): number | null {
  const timestamp = Date.parse(`${value}T00:00:00Z`)
  return Number.isFinite(timestamp) ? timestamp : null
}

function signedMoney(value: number | null, mask: (value: string) => string): string {
  if (value == null) return '—'
  return mask(`${value > 0 ? '+' : ''}${fmtMoney(value)}`)
}

function md(value: string | null | undefined): string {
  return value && /^\d{4}-\d{2}-\d{2}$/.test(value) ? value.slice(5) : (value ?? '—')
}

// 曲线终点的 date 只负责横轴定位。估算时间来自同一份预览，不用终点或浏览器当前时钟补缺。
const previewClock = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})

function previewTimeLabel(value: string | null | undefined): string | null {
  if (!value || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$/.test(value)) return null
  // Date.parse 会把 2 月 30 日等无效日期自动滚到下个月，不能展示这样的时间。
  const day = value.slice(0, 10)
  const midnight = parseDate(day)
  if (midnight == null || new Date(midnight).toISOString().slice(0, 10) !== day) return null
  const time = Date.parse(value)
  return Number.isFinite(time) ? `估算于 ${previewClock.format(time).replace('/', '-')}` : null
}

/** 收益图纵轴收益率：最多两位小数，去掉末尾 0(「2.5%」「0%」)。 */
function axisPct(value: number): string {
  return `${Number(value.toFixed(2))}%`
}

function eventText(events: string[]): string {
  return events.map((event) => EVENT_LABELS[event] ?? event).join('、')
}

export default function PortfolioReturnsChart({
  mask,
  totalMarket,
  totalMarketTitle,
  totalMarketNote,
  detailSummary,
  overviewSummary,
  overviewNote,
  refreshVersion = 0,
  invalidated = false,
  dataStatus,
}: {
  mask?: boolean
  totalMarket?: string
  totalMarketTitle?: string
  /** v1.12.16:总资产后的覆盖标注(如「部分确认」),由头条按持仓覆盖给出。 */
  totalMarketNote?: ReactNode
  detailSummary?: ReactNode
  /** 首页卡顶部与总资产并排的官方持有收益块。 */
  overviewSummary?: ReactNode
  /** 首页卡顶部下方整行的补充(在途申购 / 赎回中市值)。 */
  overviewNote?: ReactNode
  refreshVersion?: number
  invalidated?: boolean
  dataStatus?: ReturnsDataStatus
}) {
  const [mode, setMode] = useState<ChartMode>('rate')
  const [rangeKey, setRangeKey] = useState<RangeKey>('30')
  const [scope, setScope] = useState<PortfolioReturnScope>('all')
  const [storedPayloads, setPayloads] = useState<Partial<Record<PortfolioReturnScope, PortfolioReturnsPayload>>>({})
  const payloads = invalidated ? {} : storedPayloads
  const [fetching, setLoading] = useState(true)
  const loading = fetching || invalidated
  const [error, setError] = useState<string | null>(null)
  const [retryVersion, setRetryVersion] = useState(0)
  const [pollVersion, setPollVersion] = useState(0)
  const backgroundPendingRef = useRef(false)
  const overviewPendingRef = useRef(false)
  const invalidatedRef = useRef(false)
  const failuresRef = useRef(0)
  const [selectedIndex, setSelectedIndex] = useState<number | null>(null)
  const [notesOpen, setNotesOpen] = useState(false)
  const [detailsOpen, setDetailsOpen] = useState(false)
  const [detailsView, setDetailsView] = useState<'trend' | 'monthly'>('trend')
  const [cacheCheckedKey, setCacheCheckedKey] = useState('')
  const [cacheFreshKey, setCacheFreshKey] = useState('')
  const [bootstrapFailureVersion, setBootstrapFailureVersion] = useState(0)
  const [rangesVersion, setRangesVersion] = useState(0)
  const [storedOverviewPayload, setOverviewPayload] = useState<PortfolioReturnsPayload | null>(null)
  const overviewPayload = invalidated ? null : storedOverviewPayload
  const [overviewRefreshState, setOverviewRefreshState] = useState<OverviewRefreshState>('idle')
  const [monthlyIdentityVersion, setMonthlyIdentityVersion] = useState(0)
  const detailsButtonRef = useRef<HTMLButtonElement>(null)
  const overviewRetryRequestedRef = useRef(false)
  const monthlyKickRef = useRef(false)
  const monthlyIdentityRef = useRef<ReturnsCacheIdentity | null>(null)
  const monthlyExpiresAtRef = useRef(0)
  const detailRangesRef = useRef<Record<string, Record<PortfolioReturnScope, PortfolioReturnsPayload>>>({})
  const detailIdentityRef = useRef<ReturnsCacheIdentity | null>(null)
  const detailExpiresAtRef = useRef(0)
  const previewRefreshRef = useRef<Record<string, number>>({})
  const requestKeyRef = useRef('')
  const isMobileLayout = useMediaQuery('(max-width: 640px)')
  // 总资产 | 持有收益两栏按金额实际宽度决定是否改上下排(Review R2 P2)：金额不折行、且收缩到内容宽，
  // 量到的宽度与当前排法无关，改排后再量不会来回切换；卡片变宽变窄或字体加载完成后重新量。标签可在词间换行，不参与判断。
  const overviewTopRef = useRef<HTMLDivElement>(null)
  const [kpiStacked, setKpiStacked] = useState(false)
  const measureKpis = useCallback(() => {
    const top = overviewTopRef.current
    if (!top) return
    const need = (selector: string, extra: number) => Math.max(0, ...Array.from(top.querySelectorAll<HTMLElement>(selector)).map((el) => el.scrollWidth)) + extra
    const half = top.clientWidth / 2
    // 总资产栏右内边距 20；持有收益栏左内边距 20 + 竖线 1(见 cockpit.css)。
    const stacked = half > 0 && (
      need('.returns-overview-total > strong, .returns-overview-total-row', 20) > half + 0.5
      || need('.official-holding-value > *', 21) > half + 0.5
    )
    setKpiStacked(stacked)
  }, [])
  useLayoutEffect(() => { measureKpis() })
  useEffect(() => {
    const top = overviewTopRef.current
    if (!top || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => measureKpis())
    observer.observe(top)
    void document.fonts?.ready.then(() => measureKpis())
    return () => observer.disconnect()
  }, [measureKpis])
  // SVG 渐变 id 需全页唯一且不含冒号(useId 形如 «r1» / :r1:)。
  const overviewAreaId = `returns-overview-area-${useId().replace(/[^a-zA-Z0-9_-]/g, '')}`
  const alignmentRef = useRef({ requestKey: '', refreshedAt: 0, retryVersion: -1 })
  const alignmentFailedScopesRef = useRef(new Set<PortfolioReturnScope>())
  const overviewRefreshRef = useRef({ refreshVersion: -1, retryVersion: -1 })
  const range = RANGES.find((item) => item.key === rangeKey) ?? RANGES[1]
  const requestKey = `days=${range.days}&period=${range.period}`
  requestKeyRef.current = requestKey
  const mm = maskMoney(mask)

  useEffect(() => {
    if (invalidated || !detailsOpen) {
      monthlyKickRef.current = false
      return
    }
    if (detailsView !== 'trend' || monthlyKickRef.current) return
    monthlyKickRef.current = true
    // 打开收益明细即读一次月度收益：结果还没有或已过期时后端开始后台校准，切到月度时
    // 通常已算完；读到什么都不在这里展示，失败也由日历自己重试。
    void api.get(MONTHLY_EARNINGS_URL).catch(() => { /* 预热失败不影响走势 */ })
  }, [detailsOpen, detailsView, invalidated])

  useEffect(() => {
    if (!detailsOpen || detailsView !== 'trend' || invalidated) return
    const inMemory = detailRangesRef.current[requestKey]
    if (inMemory && Date.now() < detailExpiresAtRef.current) {
      setPayloads(inMemory)
      setCacheFreshKey(requestKey)
      setCacheCheckedKey(requestKey)
      const expiryTimer = window.setTimeout(
        () => setBootstrapFailureVersion((value) => value + 1),
        Math.max(1, detailExpiresAtRef.current - Date.now()),
      )
      return () => window.clearTimeout(expiryTimer)
    }
    let alive = true
    let retryTimer: number | undefined
    let bootstrapFailures = 0
    const scheduleBootstrap = (delay: number) => {
      const retry = () => {
        if (!alive) return
        if (document.hidden) {
          retryTimer = window.setTimeout(retry, 2000)
          return
        }
        void fetchBootstrap()
      }
      retryTimer = window.setTimeout(retry, delay)
    }
    const fetchBootstrap = () => api.get<ReturnsBootstrapPayload>('/api/portfolio/returns/bootstrap')
      .then(async (bootstrap) => {
        if (!alive) return
        const exactKeys = Object.keys(bootstrap.ranges ?? {}).sort()
        if (bootstrap.schema !== 'portfolio_returns_bootstrap_v1'
            || exactKeys.join('|') !== [...BOOTSTRAP_RANGE_KEYS].sort().join('|')
            || !BOOTSTRAP_RANGE_KEYS.every((rangeId) => SCOPES.every(({ key }) => isPortfolioReturnsPayload(bootstrap.ranges[rangeId]?.[key])))) {
          throw new Error('收益全集数据格式无效')
        }
        const currentIdentity = await getReturnsBrowserCacheIdentity()
        if (!alive) return
        const responseIdentity = bootstrap.cache_identity
          ? { token: bootstrap.cache_identity, version: currentIdentity.version } : null
        if (!responseIdentity || !sameReturnsCacheIdentity(responseIdentity, currentIdentity)) {
          throw new Error('收益全集身份已变化')
        }
        detailRangesRef.current = bootstrap.ranges
        detailIdentityRef.current = currentIdentity
        detailExpiresAtRef.current = Date.now() + currentIdentity.token.exact_revalidate_after_seconds * 1000
        const refreshedAt = Date.now()
        previewRefreshRef.current = Object.fromEntries(
          BOOTSTRAP_RANGE_KEYS.flatMap((rangeId) => SCOPES.map(({ key }) => [`${rangeId}:${key}`, refreshedAt])),
        )
        const selectedKey = requestKeyRef.current
        setPayloads(bootstrap.ranges[selectedKey])
        const cacheEntries: Array<readonly [string, PortfolioReturnsPayload]> = []
        for (const rangeId of BOOTSTRAP_RANGE_KEYS) {
          for (const { key } of SCOPES) {
            const value = bootstrap.ranges[rangeId][key]
            cacheEntries.push([`trend:${rangeId}:${key}`, { ...value, preview: null }])
          }
        }
        void writeReturnsBrowserCaches(cacheEntries, currentIdentity).catch(() => {})
        setCacheFreshKey(selectedKey)
        setCacheCheckedKey(selectedKey)
        setError(null)
        setRangesVersion((value) => value + 1)
        alignmentRef.current = { requestKey: selectedKey, refreshedAt: Date.now(), retryVersion }
      })
      .catch((reason) => {
        if (!alive) return
        if (reason instanceof ApiError && reason.status === 202) {
          scheduleBootstrap(reason.retryAfterMs ?? 2000)
          return
        }
        if (reason instanceof ApiError && reason.status === 503 && bootstrapFailures < 3) {
          bootstrapFailures += 1
          setError('收益全集后台更新失败，正在重试')
          scheduleBootstrap(reason.retryAfterMs ?? 5000)
          return
        }
        detailRangesRef.current = {}
        detailIdentityRef.current = null
        detailExpiresAtRef.current = 0
        previewRefreshRef.current = {}
        setPayloads({})
        setCacheFreshKey('')
        setError(reason instanceof Error ? reason.message : '收益全集加载失败')
        setCacheCheckedKey(requestKeyRef.current)
      })
    const keys = BOOTSTRAP_RANGE_KEYS.flatMap((rangeId) => SCOPES.map(({ key }) => `trend:${rangeId}:${key}`))
    readReturnsBrowserCaches<PortfolioReturnsPayload>(keys).then((cached) => {
        if (!alive) return
        if (!cached?.exactFresh) { void fetchBootstrap(); return }
        const restored: Record<string, Record<PortfolioReturnScope, PortfolioReturnsPayload>> = {}
        for (const rangeId of BOOTSTRAP_RANGE_KEYS) {
          restored[rangeId] = {} as Record<PortfolioReturnScope, PortfolioReturnsPayload>
          for (const { key } of SCOPES) {
            const value = cached.values[`trend:${rangeId}:${key}`]
            if (!isPortfolioReturnsPayload(value) || value.preview != null) { void fetchBootstrap(); return }
            restored[rangeId][key] = value
          }
        }
        detailRangesRef.current = restored
        detailIdentityRef.current = cached.identity
        detailExpiresAtRef.current = cached.expiresAt
        previewRefreshRef.current = {}
        const selectedKey = requestKeyRef.current
        setPayloads(restored[selectedKey])
        setCacheFreshKey(selectedKey)
        setCacheCheckedKey(selectedKey)
        setError(null)
        setRangesVersion((value) => value + 1)
      }).catch(() => { if (alive) void fetchBootstrap() })
    return () => {
      alive = false
      window.clearTimeout(retryTimer)
    }
  }, [detailsOpen, detailsView, invalidated, retryVersion, bootstrapFailureVersion])

  useEffect(() => {
    if (!detailsOpen || detailsView !== 'trend' || invalidated) return
    const selected = detailRangesRef.current[requestKey]
    if (!selected) return
    setPayloads(selected)
    setCacheFreshKey(requestKey)
    setCacheCheckedKey(requestKey)
  }, [detailsOpen, detailsView, invalidated, requestKey, rangesVersion])

  useEffect(() => {
    if (!detailsOpen || detailsView !== 'trend' || invalidated || !detailIdentityRef.current) return
    let alive = true
    getReturnsBrowserCacheIdentity().then((current) => {
      if (!alive || !detailIdentityRef.current) return
      if (!sameReturnsCacheIdentity(current, detailIdentityRef.current)
          || Date.now() >= detailExpiresAtRef.current) {
        monthlyKickRef.current = false
        detailRangesRef.current = {}
        detailIdentityRef.current = null
        detailExpiresAtRef.current = 0
        previewRefreshRef.current = {}
        setPayloads({})
        setCacheFreshKey('')
        setCacheCheckedKey('')
        setBootstrapFailureVersion((value) => value + 1)
      }
    }).catch(() => { /* 身份校验失败时保留当前官方数据并显示既有刷新状态 */ })
    return () => { alive = false }
  }, [detailsOpen, detailsView, invalidated, refreshVersion])

  useEffect(() => {
    if (!detailsOpen || detailsView !== 'monthly' || invalidated) return
    let alive = true
    getReturnsBrowserCacheIdentity().then((current) => {
      if (!alive) return
      const now = Date.now()
      const identityChanged = Boolean(monthlyIdentityRef.current
        && !sameReturnsCacheIdentity(current, monthlyIdentityRef.current))
      const expired = Boolean(monthlyIdentityRef.current && monthlyExpiresAtRef.current > 0
        && now >= monthlyExpiresAtRef.current)
      if (identityChanged || expired) {
        monthlyKickRef.current = false
        if (identityChanged) {
          detailRangesRef.current = {}
          detailIdentityRef.current = null
          detailExpiresAtRef.current = 0
          previewRefreshRef.current = {}
          setPayloads({})
          setCacheFreshKey('')
          setCacheCheckedKey('')
          setBootstrapFailureVersion((value) => value + 1)
        }
        setMonthlyIdentityVersion((value) => value + 1)
      }
      monthlyIdentityRef.current = current
      // 月度结果的新鲜度由后端按流水指纹判断；这里只在资金事实身份变化或超过重验周期时
      // 重新挂载日历，让它重新读取一次后端状态。
      if (!monthlyExpiresAtRef.current || expired || identityChanged) {
        monthlyExpiresAtRef.current = now + current.token.exact_revalidate_after_seconds * 1000
      }
    }).catch(() => { /* 身份校验失败时保留当前官方数据，下一次打开再校验 */ })
    return () => { alive = false }
  }, [detailsOpen, detailsView, invalidated, refreshVersion])

  useEffect(() => {
    if (invalidated && !invalidatedRef.current) {
      // 保留弹层与筛选外壳；资金事实变化后，旧金额立即不可见，也不能在失败后复活。
      monthlyKickRef.current = false
      monthlyIdentityRef.current = null
      monthlyExpiresAtRef.current = 0
      setPayloads({}); setOverviewPayload(null)
      detailRangesRef.current = {}
      detailIdentityRef.current = null
      detailExpiresAtRef.current = 0
      previewRefreshRef.current = {}
      setCacheFreshKey('')
      alignmentRef.current = { requestKey: '', refreshedAt: 0, retryVersion: -1 }
      overviewRefreshRef.current = { refreshVersion: -1, retryVersion: -1 }
    }
    invalidatedRef.current = invalidated
    const controller = new AbortController()
    let alive = true
    let pollTimer: number | undefined
    const poll = () => {
      if (!alive) return
      if (document.hidden) { pollTimer = window.setTimeout(poll, 2000); return }
      setPollVersion((value) => value + 1)
    }
    const alignment = alignmentRef.current
    const detailReady = !detailsOpen || detailsView !== 'trend' || cacheCheckedKey === requestKey
    const hasBootstrapRange = Boolean(detailRangesRef.current[requestKey])
    const previewKey = `${requestKey}:${scope}`
    const previewRefreshDue = hasBootstrapRange && detailsOpen && detailsView === 'trend'
      && Date.now() - (previewRefreshRef.current[previewKey] ?? 0) >= 5 * 60 * 1000
    const fetchAllScopes = detailsOpen && detailsView === 'trend' && !hasBootstrapRange && cacheFreshKey !== requestKey && (alignment.requestKey !== requestKey
      || alignment.retryVersion !== retryVersion
      || backgroundPendingRef.current
      || Date.now() - alignment.refreshedAt >= ALIGNMENT_REFRESH_MS)
    const requestedScopes = detailsOpen && detailsView === 'trend' && detailReady
      ? (hasBootstrapRange ? (previewRefreshDue ? [scope] : []) : fetchAllScopes ? SCOPES.map(({ key }) => key) : cacheFreshKey === requestKey ? [] : [scope])
      : []
    const requests: Array<{
      scope: PortfolioReturnScope
      days: number
      period: 'days' | 'ytd' | 'holding'
      detailScope: PortfolioReturnScope | null
    }> = requestedScopes.map((key) => ({
      scope: key,
      days: range.days,
      period: range.period,
      detailScope: key,
    }))
    const currentIncludesOverview = range.period === 'days'
      && range.days === 30
      && requestedScopes.includes('all')
    const overviewNeedsRefresh = overviewRefreshRef.current.refreshVersion !== refreshVersion
      || overviewRefreshRef.current.retryVersion !== retryVersion
      || overviewPendingRef.current
    // 明细停留在 7 日/海外等口径时，主刷新也必须同步刷新首页固定的「组合·30日」；
    // 否则弹层筛选会间接让首页概览长期停在旧版本。当前批次已包含该请求时不重复调用。
    if (overviewNeedsRefresh && !currentIncludesOverview) {
      requests.push({ scope: 'all', days: 30, period: 'days', detailScope: null })
    }
    const requestsOverview = requests.some((request) => (
      request.scope === 'all' && request.days === 30 && request.period === 'days'
    ))
    if (requests.length === 0) {
      setLoading(false)
      return () => {
        alive = false
        controller.abort()
      }
    }
    setLoading(true)
    Promise.allSettled(requests.map(async (request) => {
      const path = `/api/portfolio/returns?days=${request.days}&scope=${request.scope}&period=${request.period}`
      const fetcher = () => api.get<PortfolioReturnsPayload>(path, { signal: controller.signal })
      const next = request.detailScope && !hasBootstrapRange
        ? await fetchAndCacheReturnsValue(
          `trend:${requestKey}:${request.detailScope}`, fetcher,
          (value) => ({ ...value, preview: null }),
        )
        : await fetcher()
      if (!isPortfolioReturnsPayload(next) || next.scope !== request.scope) throw new Error('收益曲线数据格式无效')
      return next
    }))
      .then((results) => {
        if (!alive) return
        const nextPayloads: Partial<Record<PortfolioReturnScope, PortfolioReturnsPayload>> = {}
        let nextOverview: PortfolioReturnsPayload | null = null
        let overviewFailed = false
        let overviewPending = false
        let pending = false
        let needsPoll = false
        let coldPending = false
        let retryMs = 5000
        const invalidScopes: PortfolioReturnScope[] = []
        const failures: unknown[] = []
        const failedScopeKeys: PortfolioReturnScope[] = []
        for (const [index, result] of results.entries()) {
          const request = requests[index]
          const isOverviewRequest = request.scope === 'all' && request.days === 30 && request.period === 'days'
          if (result.status === 'fulfilled') {
            if (request.detailScope) {
              const base = detailRangesRef.current[requestKey]?.[request.detailScope]
              const previewAligned = Boolean(base
                && result.value.as_of === base.as_of
                && result.value.fingerprints.transactions === base.fingerprints.transactions)
              // 请求启动后 bootstrap 可能先落地；提交响应时必须重新读取 ref，不能沿用
              // effect 启动时的 hasBootstrapRange 快照把单窗响应整对象覆盖进整包。
              const nextValue = base
                ? { ...base, preview: previewAligned ? result.value.preview : null, refresh: result.value.refresh }
                : result.value
              nextPayloads[request.detailScope] = nextValue
              if (base) {
                detailRangesRef.current[requestKey][request.detailScope] = nextValue
                if (previewAligned) previewRefreshRef.current[`${requestKey}:${request.detailScope}`] = Date.now()
              }
            }
            if (isOverviewRequest) nextOverview = result.value
            const state = result.value.refresh?.state
            if (state === 'refreshing' || state === 'error') needsPoll = true
            if (state === 'refreshing') pending = true
            if (state === 'error') {
              const delay = result.value.refresh?.retry_after_ms ?? 5000
              retryMs = Math.max(retryMs, Number.isFinite(delay) ? Math.min(30000, delay) : 5000)
              if (request.detailScope) failedScopeKeys.push(request.detailScope)
              if (isOverviewRequest) overviewFailed = true
            }
          } else {
            const status = result.reason instanceof ApiError ? result.reason.status : null
            if (status === 202 || status === 503) {
              needsPoll = true
              if (request.detailScope) invalidScopes.push(request.detailScope)
              if (isOverviewRequest) setOverviewPayload(null)
              if (status === 503) {
                const delay = result.reason.retryAfterMs ?? 5000
                retryMs = Math.max(retryMs, Number.isFinite(delay) ? Math.min(30000, delay) : 5000)
              }
            }
            if (status === 202) {
              coldPending = true
              pending = true
              if (isOverviewRequest) overviewPending = true
              continue
            }
            failures.push(result.reason)
            if (request.detailScope) failedScopeKeys.push(request.detailScope)
            if (isOverviewRequest) overviewFailed = true
          }
        }
        const nextFailedScopes = fetchAllScopes
          ? new Set(failedScopeKeys)
          : new Set(alignmentFailedScopesRef.current)
        if (!fetchAllScopes) {
          requestedScopes.forEach((key) => {
            if (failedScopeKeys.includes(key)) nextFailedScopes.add(key)
            else nextFailedScopes.delete(key)
          })
        }
        alignmentFailedScopesRef.current = nextFailedScopes
        if (nextOverview) {
          setOverviewPayload(nextOverview)
          // 整包在手时首页 all/30 只能补同一官方截止日的 preview/refresh；官方曲线与
          // 三分组仍保持整包同源。官净截止日已变化时先隐藏 preview，等事实 token 触发重建。
          const overviewRangeKey = 'days=30&period=days'
          const overviewBase = detailRangesRef.current[overviewRangeKey]?.all
          if (overviewBase) {
            const aligned = nextOverview.as_of === overviewBase.as_of
              && nextOverview.fingerprints.transactions === overviewBase.fingerprints.transactions
            const merged = aligned
              ? { ...overviewBase, preview: nextOverview.preview, refresh: nextOverview.refresh }
              : { ...overviewBase, preview: null }
            detailRangesRef.current[overviewRangeKey].all = merged
            if (aligned) previewRefreshRef.current[`${overviewRangeKey}:all`] = Date.now()
            if (requestKey === overviewRangeKey) {
              nextPayloads.all = merged
            }
          } else if (requestKey === overviewRangeKey) {
            nextPayloads.all = nextOverview as PortfolioReturnsPayload
          }
          overviewRefreshRef.current = { refreshVersion, retryVersion }
        }
        if (requestsOverview) {
          overviewPendingRef.current = overviewPending || overviewFailed
            || Boolean(nextOverview?.refresh && nextOverview.refresh.state !== 'fresh')
          const retryRequested = overviewRetryRequestedRef.current
          setOverviewRefreshState(overviewFailed ? 'failed' : !overviewPending && !needsPoll && retryRequested ? 'success' : 'idle')
          overviewRetryRequestedRef.current = false
        }
        backgroundPendingRef.current = invalidScopes.length > 0
        if (failures.some((reason) => !(reason instanceof ApiError && reason.status === 401))) {
          failuresRef.current += 1
          needsPoll = true
          retryMs = Math.max(retryMs, Math.min(30000, 5000 * 3 ** (failuresRef.current - 1)))
        } else failuresRef.current = 0
        if (needsPoll) pollTimer = window.setTimeout(poll, coldPending ? 2000 : retryMs)
        setPayloads((current) => {
          // 一组被服务端判为不可用时，其余旧分组也不能参与共同口径对齐。
          const next = invalidScopes.length > 0
            ? { ...nextPayloads } : { ...current, ...nextPayloads }
          invalidScopes.forEach((key) => { delete next[key] })
          return next
        })
        // 只在本轮确有请求失败时判整轮失败：明细停在非 30 日、只补刷首页「组合·30日」概览时，
        // 明细本就没有增量，概览成功不能被当成收益曲线加载失败（v1.13.5 Review P2）。
        if (Object.keys(nextPayloads).length === 0 && !pending && failures.length > 0) {
          throw failures[0] instanceof Error ? failures[0] : new Error('收益曲线加载失败')
        }
        if (fetchAllScopes && !coldPending) {
          alignmentRef.current = { requestKey, refreshedAt: Date.now(), retryVersion }
        }
        setError(nextFailedScopes.size > 0 || overviewFailed ? '部分收益数据加载失败' : null)
        setLoading(pending)
      })
      .catch((reason: unknown) => {
        if (!alive || (reason instanceof DOMException && reason.name === 'AbortError')) return
        setError(reason instanceof Error ? reason.message : '收益曲线加载失败')
        setLoading(false)
      })
    return () => {
      alive = false
      window.clearTimeout(pollTimer)
      controller.abort()
    }
  }, [range.days, range.period, refreshVersion, requestKey, retryVersion, scope, pollVersion, invalidated, detailsOpen, detailsView, cacheCheckedKey, cacheFreshKey, bootstrapFailureVersion])

  useEffect(() => {
    if (overviewRefreshState !== 'success') return
    detailsButtonRef.current?.focus()
    const timeoutId = window.setTimeout(() => setOverviewRefreshState('idle'), 2500)
    return () => window.clearTimeout(timeoutId)
  }, [overviewRefreshState])

  useEffect(() => setSelectedIndex(null), [requestKey, scope, mode])

  const matchesRange = useCallback((candidate: PortfolioReturnsPayload | undefined) => Boolean(candidate
    && candidate.range.period === range.period
    && (range.period !== 'days' || candidate.range.days === range.days)), [range.days, range.period])
  const currentPayloads = SCOPES.flatMap(({ key }) => {
    const candidate = payloads[key]
    return matchesRange(candidate) ? [candidate as PortfolioReturnsPayload] : []
  })
  const candidatePayload = payloads[scope]
  const candidateMatches = matchesRange(candidatePayload) && candidatePayload?.scope === scope
  const visiblePayload = candidateMatches && candidatePayload
    ? candidatePayload : null
  const hasBootstrapRange = detailIdentityRef.current != null
    && detailRangesRef.current[requestKey] != null
  const scopesAligned = currentPayloads.length === SCOPES.length
    && new Set(currentPayloads.map((item) => item.fingerprints.transactions)).size === 1
    && (hasBootstrapRange
      || new Set(currentPayloads.map((item) => item.refresh?.computed_at ?? 'legacy')).size === 1)
  const activeScopePayloads = currentPayloads.filter((candidate) => candidate.points.some((point) => (
    (point.actual_exposure ?? 0) > 0 || (point.closing_exposure ?? 0) > 0
  )))
  const scopePayloadsForAlignment = activeScopePayloads.length > 0 ? activeScopePayloads : currentPayloads
  const officialDates = scopePayloadsForAlignment
    .map((candidate) => candidate.as_of)
    .filter((value): value is string => value != null)
  // 三个 scope 的最早 official_as_of 才是共同官方截止日。这里只选择服务端已经计算的
  // 同日累计点；更晚的官方点继续浅色延伸，但不冒充「部分净值未披露」，也不在浏览器重算。
  const commonOfficialAsOf = scopesAligned && officialDates.length > 0
    ? officialDates.reduce((earliest, value) => value < earliest ? value : earliest)
    : (visiblePayload?.as_of ?? null)
  const usesCommonPoint = Boolean(visiblePayload && commonOfficialAsOf && commonOfficialAsOf !== visiblePayload.as_of)
  const commonPointCandidate = usesCommonPoint && visiblePayload
    ? visiblePayload.points.find((point) => point.date === commonOfficialAsOf) ?? null
    : null
  // 共同截止日 KPI 只能消费后端标成 official/no_exposure 的累计点。partial 即使有累计值，
  // 也只能画浅色虚线，不能借「共同截止」之名冒充官方摘要。
  const officialPoint = commonPointCandidate
    && (commonPointCandidate.quality === 'official' || commonPointCandidate.quality === 'no_exposure')
    ? commonPointCandidate
    : null
  const officialPeriodReturn = usesCommonPoint
    ? (officialPoint?.cumulative_return ?? null)
    : (visiblePayload?.summary.period_return ?? null)
  const officialPeriodPnl = usesCommonPoint
    ? (officialPoint?.cumulative_pnl ?? null)
    : (visiblePayload?.summary.period_pnl ?? null)
  const latestEstimatedReturn = visiblePayload?.preview?.cumulative_return ?? null
  const detailTimeLabel = previewTimeLabel(visiblePayload?.preview?.as_of)
  const isAfterCommonCutoff = useCallback((point: PortfolioReturnPoint) => point.quality === 'official'
    && Boolean(commonOfficialAsOf && point.date > commonOfficialAsOf), [commonOfficialAsOf])

  // 首页概览永远固定为「组合 · 近30日 · 收益率」(v1.13.3 按改版稿加纵轴收益率与横轴日期，标题另给收益金额)。
  // 明细里的筛选只影响弹层，不能让用户关掉明细后发现首页口径跟着变成 7 日/海外/收益金额。
  const overviewGeom = useMemo(() => {
    if (!overviewPayload) return null
    const timeline = overviewPayload.points.flatMap((point) => {
      const time = parseDate(point.date)
      return time == null ? [] : [{ point, time, value: point.cumulative_return }]
    })
    const valuedPoints = timeline.filter((item): item is typeof item & { value: number } => item.value != null)
    if (timeline.length === 0 || valuedPoints.length === 0) return null

    const previewTime = overviewPayload.preview ? parseDate(overviewPayload.preview.date) : null
    const previewValue = overviewPayload.preview?.cumulative_return ?? null
    const previewBasePoint = overviewPayload.preview?.base_date
      ? timeline.find((item) => item.point.date === overviewPayload.preview?.base_date && item.value != null)
      : null
    const hasDrawablePreview = previewBasePoint != null && previewTime != null && previewValue != null
    const values = valuedPoints.map((item) => item.value)
    if (hasDrawablePreview) values.push(previewValue)
    const axis = niceAxis(Math.min(0, ...values), Math.max(0, ...values), 0.1)
    const { min, max } = axis
    const span = Math.max(Number.EPSILON, max - min)
    const start = Math.min(...timeline.map((item) => item.time))
    const end = Math.max(...timeline.map((item) => item.time), hasDrawablePreview ? previewTime : start)
    const timeSpan = Math.max(1, end - start)
    const width = VB_W - OVERVIEW_PAD.left - OVERVIEW_PAD.right
    const height = OVERVIEW_VB_H - OVERVIEW_PAD.top - OVERVIEW_PAD.bottom
    const xOfTime = (time: number) => OVERVIEW_PAD.left + ((time - start) / timeSpan) * width
    const yOf = (value: number) => OVERVIEW_PAD.top + ((max - value) / span) * height
    const plotted = timeline.map((item) => ({
      ...item,
      x: xOfTime(item.time),
      y: item.value == null ? null : yOf(item.value),
    }))
    const historySegments: Array<{
      key: string
      kind: 'official' | 'partial'
      x1: number
      y1: number
      x2: number
      y2: number
    }> = []
    for (let index = 1; index < plotted.length; index += 1) {
      const previous = plotted[index - 1]
      const current = plotted[index]
      if (previous.y == null || current.y == null) continue
      // 迷你图保留完整走势，但不把部分披露冒充官方：浅色虚线只做视觉编码，
      // 具体覆盖率与原因仍全部留在收益明细。
      if (current.point.quality !== 'official' && current.point.quality !== 'partial') continue
      historySegments.push({
        key: `${previous.point.date}-${current.point.date}`,
        kind: current.point.quality,
        x1: previous.x, y1: previous.y, x2: current.x, y2: current.y,
      })
    }
    // 面积只铺在已画出的官方 / 部分披露线段下方(首尾相接的线段连成一片)，预估段不铺。
    const bottom = OVERVIEW_VB_H - OVERVIEW_PAD.bottom
    const areas: Array<{ key: string; d: string }> = []
    let run: Array<{ x: number; y: number }> = []
    let runKey = ''
    const flushRun = () => {
      if (run.length >= 2) {
        const path = run.map((point) => `L${point.x.toFixed(2)},${point.y.toFixed(2)}`).join(' ')
        areas.push({
          key: runKey,
          d: `M${run[0].x.toFixed(2)},${bottom} ${path} L${run[run.length - 1].x.toFixed(2)},${bottom} Z`,
        })
      }
      run = []
    }
    for (const segment of historySegments) {
      const last = run[run.length - 1]
      if (!last || last.x !== segment.x1 || last.y !== segment.y1) {
        flushRun()
        runKey = segment.key
        run.push({ x: segment.x1, y: segment.y1 })
      }
      run.push({ x: segment.x2, y: segment.y2 })
    }
    flushRun()
    const previewBase = hasDrawablePreview && overviewPayload.preview?.base_date
      ? plotted.find((item) => item.point.date === overviewPayload.preview?.base_date)
      : null
    const preview = previewBase?.y != null && previewTime != null && previewValue != null
      ? {
          x1: previewBase.x,
          y1: previewBase.y,
          x2: xOfTime(previewTime),
          y2: yOf(previewValue),
        }
      : null
    // 横轴日期：首尾必出，中间按等距目标取最近的数据日；预估点画出时末端是画图坐标，不代表贡献净值日。
    const tickCandidates = [...new Set([
      ...timeline.map((item) => item.point.date),
      ...(preview && overviewPayload.preview ? [overviewPayload.preview.date] : []),
    ])]
      .map((date) => ({ date, time: parseDate(date) }))
      .filter((item): item is { date: string; time: number } => item.time != null)
      .sort((a, b) => a.time - b.time)
    const lastTime = tickCandidates[tickCandidates.length - 1]?.time ?? end
    const tickSpan = Math.max(1, lastTime - start)
    const tickCount = Math.min(isMobileLayout ? 4 : 5, tickCandidates.length)
    const selectedTicks = tickCount <= 1
      ? tickCandidates
      : Array.from({ length: tickCount }, (_, index) => {
          const target = start + (index / (tickCount - 1)) * tickSpan
          return tickCandidates.reduce((nearest, candidate) => (
            Math.abs(candidate.time - target) < Math.abs(nearest.time - target) ? candidate : nearest
          ))
        }).filter((candidate, index, candidates) => candidates.findIndex((item) => item.date === candidate.date) === index)
    const xTicks = selectedTicks.map((item, index) => ({
      date: item.date,
      frac: xOfTime(item.time) / VB_W,
      anchor: index === 0 ? 'start' as const : index === selectedTicks.length - 1 ? 'end' as const : 'middle' as const,
    }))
    const yTicks = axis.ticks.map((value) => ({ value, y: yOf(value), frac: yOf(value) / OVERVIEW_VB_H }))

    const hasOfficial = historySegments.some((segment) => segment.kind === 'official')
    const hasPartial = historySegments.some((segment) => segment.kind === 'partial')
    const lineGuide = [
      hasOfficial && '实线为官方收益',
      hasPartial && '浅色短虚线为部分披露',
      preview && '末端带圆点的虚线为含预估走势',
    ].filter(Boolean).join('，')
    return {
      historySegments,
      hasOfficial,
      hasPartial,
      lineGuide,
      areas,
      preview,
      zeroY: yOf(0),
      xTicks,
      yTicks,
    }
  }, [isMobileLayout, overviewPayload])

  const field = mode === 'rate' ? 'cumulative_return' : 'cumulative_pnl'
  // 整包保存官方曲线，盘中只更新预估。用当前已对齐的预估一起扩轴，切市场仍可比较。
  const scalePayloads = scopesAligned ? currentPayloads : (visiblePayload ? [visiblePayload] : [])
  let rawMin = 0
  let rawMax = 0
  for (const item of scalePayloads) {
    const domain = item.comparison_domain[field]
    const previewValue = item.preview?.[field] ?? 0
    rawMin = Math.min(rawMin, domain.min, previewValue)
    rawMax = Math.max(rawMax, domain.max, previewValue)
  }
  const geom = useMemo(() => {
    if (!visiblePayload) return null
    const { min, max, ticks } = niceAxis(rawMin, rawMax, 0.01, true)
    const span = max - min
    const previewValue = visiblePayload.preview?.[field] ?? null
    const previewBasePoint = visiblePayload.preview?.base_date
      ? visiblePayload.points.find((point) => (
          point.date === visiblePayload.preview?.base_date && point[field] != null
        ))
      : null
    const previewTime = visiblePayload.preview ? parseDate(visiblePayload.preview.date) : null
    const hasDrawablePreview = previewBasePoint != null && previewTime != null && previewValue != null
    const dates = visiblePayload.points.map((point) => parseDate(point.date)).filter((value): value is number => value != null)
    if (hasDrawablePreview) dates.push(previewTime)
    if (dates.length === 0) return null
    const start = Math.min(...dates)
    const end = Math.max(...dates)
    const timeSpan = Math.max(1, end - start)
    const left = isMobileLayout ? 96 : PAD.left
    const plotW = VB_W - left - PAD.right
    const plotH = VB_H - PAD.top - PAD.bottom
    const xOf = (date: string) => left + (((parseDate(date) ?? start) - start) / timeSpan) * plotW
    const yOf = (value: number) => PAD.top + ((max - value) / span) * plotH
    const points = visiblePayload.points.map((point) => {
      const value = point[field]
      return {
        point,
        value,
        x: xOf(point.date),
        y: value == null ? null : yOf(value),
      }
    })
    const segments = []
    for (let index = 1; index < points.length; index += 1) {
      const previous = points[index - 1]
      const current = points[index]
      if (previous.value == null || previous.y == null || current.value == null || current.y == null) continue
      segments.push({
        key: `${previous.point.date}-${current.point.date}`,
        x1: previous.x,
        y1: previous.y,
        x2: current.x,
        y2: current.y,
        // quality 描述的是「上一点 → 当前点」这个收益区间，线型应跟当前点走；
        // 否则一个 partial 点会把下一段已完整披露的官方收益也误画成虚线。
        kind: current.point.quality === 'partial'
          ? 'partial'
          : isAfterCommonCutoff(current.point) ? 'after-cutoff' : 'official',
      })
    }
    const base = hasDrawablePreview && visiblePayload.preview?.base_date
      ? points.find((item) => item.point.date === visiblePayload.preview?.base_date && item.value != null && item.y != null)
      : null
    const preview = visiblePayload.preview && previewValue != null && base
      ? {
          x1: base.x,
          y1: base.y as number,
          x2: xOf(visiblePayload.preview.date),
          y2: yOf(previewValue),
          value: previewValue,
        }
      : null
    const selectables: PlotDatum[] = points.flatMap((item) => item.value == null || item.y == null ? [] : [{
      key: `official-${item.point.date}`,
      x: item.x,
      y: item.y,
      value: item.value,
      point: item.point,
    }])
    if (visiblePayload.preview && preview) {
      selectables.push({
        key: `preview-${visiblePayload.preview.date}`,
        x: preview.x2,
        y: preview.y2,
        value: preview.value,
        preview: visiblePayload.preview,
      })
    }
    selectables.sort((a, b) => a.x - b.x)
    const tickCandidates = [...new Set([
      ...visiblePayload.points.map((point) => point.date),
      ...(hasDrawablePreview && visiblePayload.preview ? [visiblePayload.preview.date] : []),
    ])]
      .map((date) => ({ date, time: parseDate(date) }))
      .filter((item): item is { date: string; time: number } => item.time != null)
      .sort((a, b) => a.time - b.time)
    const tickCount = Math.min(isMobileLayout ? 3 : 5, tickCandidates.length)
    const selectedTickDates = tickCount <= 1
      ? tickCandidates
      : Array.from({ length: tickCount }, (_, index) => {
          const target = start + (index / (tickCount - 1)) * timeSpan
          return tickCandidates.reduce((nearest, candidate) => (
            Math.abs(candidate.time - target) < Math.abs(nearest.time - target) ? candidate : nearest
          ))
        }).filter((candidate, index, candidates) => candidates.findIndex((item) => item.date === candidate.date) === index)
    const xTicks = selectedTickDates.map((item, index) => ({
      date: item.date,
      x: xOf(item.date),
      anchor: index === 0 ? 'start' as const : index === selectedTickDates.length - 1 ? 'end' as const : 'middle' as const,
    }))
    return {
      left,
      yTicks: ticks.map((value) => ({ value, y: yOf(value) })),
      moneyLabels: moneyAxisLabels(ticks),
      zeroY: yOf(0),
      points,
      segments,
      preview,
      selectables,
      xTicks,
    }
  }, [field, isAfterCommonCutoff, isMobileLayout, rawMin, rawMax, visiblePayload])

  const selectNearest = useCallback((event: ReactPointerEvent<SVGSVGElement>) => {
    if (!geom?.selectables.length) return
    const rect = event.currentTarget.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return
    const viewX = ((event.clientX - rect.left) / rect.width) * VB_W
    const viewY = ((event.clientY - rect.top) / rect.height) * VB_H
    const points = geom.selectables
    let closest = 0
    for (let i = 1; i < points.length; i += 1) {
      const point = points[i]
      const best = points[closest]
      // 先选日期；同日有历史与预估两点时，点哪条线就读哪个值。
      if (Math.abs(point.x - viewX) < Math.abs(best.x - viewX)
          || (point.x === best.x && Math.abs(point.y - viewY) < Math.abs(best.y - viewY))) closest = i
    }
    // 完全重合时保留悬停选择，再点同一位置可以切换两条记录。
    const next = points[closest + 1]
    if (next && next.x === points[closest].x && next.y === points[closest].y) {
      const toggle = event.type === 'pointerdown'
      setSelectedIndex((old) => {
        if (old !== closest && old !== closest + 1) return closest + 1
        if (!toggle) return old
        return old === closest ? closest + 1 : closest
      })
    } else {
      setSelectedIndex(closest)
    }
  }, [geom])

  const onPointerMove = useCallback((event: ReactPointerEvent<SVGSVGElement>) => {
    if (event.pointerType !== 'touch') selectNearest(event)
  }, [selectNearest])

  const onPointerDown = useCallback((event: ReactPointerEvent<SVGSVGElement>) => {
    event.currentTarget.focus({ preventScroll: true })
    selectNearest(event)
  }, [selectNearest])

  const onPointerLeave = useCallback((event: ReactPointerEvent<SVGSVGElement>) => {
    if (event.pointerType !== 'touch') setSelectedIndex(null)
  }, [])

  const onKeyDown = useCallback((event: ReactKeyboardEvent<SVGSVGElement>) => {
    if (!geom?.selectables.length || (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight')) return
    event.preventDefault()
    setSelectedIndex((current) => {
      const initial = current ?? geom.selectables.length - 1
      return Math.max(0, Math.min(geom.selectables.length - 1, initial + (event.key === 'ArrowRight' ? 1 : -1)))
    })
  }, [geom])

  const active = geom && selectedIndex != null
    ? geom.selectables[Math.min(selectedIndex, geom.selectables.length - 1)]
    : null
  const partialPoints = visiblePayload?.points.filter((point) => point.quality === 'partial') ?? []
  const afterCutoffOfficialPoints = visiblePayload?.points.filter(isAfterCommonCutoff) ?? []
  const partial = partialPoints.length > 0
  const hasAfterCutoffOfficial = afterCutoffOfficialPoints.length > 0
  const unavailablePrecision = visiblePayload?.quality.precision === 'unavailable'
  const gapNote = mutualGapNote(visiblePayload)
  const overviewGap = mutualGapNote(overviewPayload)
  const mutualGaps = gapNote?.count ?? 0
  const reasons = visiblePayload?.quality.degraded_reasons ?? {}
  const cashFlowGaps = Object.values(reasons).filter((reason) => reason === 'cash_flow_nav_missing').length
  const inferredCount = visiblePayload?.quality.degraded_codes.filter((code) => (
    reasons[code] !== 'mutual_return_unverified' && reasons[code] !== 'cash_flow_nav_missing'
  )).length ?? 0
  const approximate = visiblePayload?.quality.precision === 'inferred' || inferredCount > 0
  const navUnavailableCount = visiblePayload?.quality.nav_unavailable_codes.length ?? 0
  const partialCoverages = partialPoints
    .map((point) => point.coverage_pct)
    .filter((value): value is number => value != null)
  const minimumPartialCoverage = partialCoverages.length > 0 ? Math.min(...partialCoverages) : null
  const unavailableDays = visiblePayload?.points.filter((point) => point[field] == null) ?? []
  const lastCoverage = visiblePayload?.points.slice().reverse().find((point) => (
    point.coverage_pct != null && point.quality !== 'baseline' && point.quality !== 'no_exposure'
  ))
  const distinctOfficialDates = [...new Set(scopePayloadsForAlignment.map((candidate) => candidate.as_of).filter(Boolean))]
  const notes: DataNote[] = []
  if (gapNote) {
    notes.push({
      key: 'mutual-gap',
      label: `互认收益待核 ${mutualGaps} 只`,
      detail: gapNote.detail,
    })
  }
  if (cashFlowGaps) {
    notes.push({
      key: 'cash-flow-nav',
      label: `交易日缺净值 ${cashFlowGaps} 只`,
      detail: '买入或卖出当天缺少官方净值，无法区分交易前后的收益。从该日起累计收益留空，等官方净值补齐后重算。',
    })
  }
  if (approximate) {
    const count = inferredCount
    notes.push({
      key: 'approximate',
      label: '近似',
      detail: count > 0
        ? `交易流水或公司行动需要推断，涉及 ${count} 只基金。`
        : '交易流水或公司行动需要推断，结果不冒充精确值。',
    })
  }
  if (unavailablePrecision) {
    notes.push({ key: 'precision', label: '流水不完整', detail: '无法可靠计算的收益区间保持留空。' })
  }
  if (navUnavailableCount > 0) {
    notes.push({
      key: 'nav-unavailable',
      label: `官净缺 ${navUnavailableCount} 只`,
      detail: `历史官净抓取失败涉及 ${navUnavailableCount} 只基金；本金覆盖只使用服务端已有的最近官方净值。`,
    })
  }
  if (partial) {
    const coverageText = minimumPartialCoverage == null
      ? '仓位覆盖比例暂无可用值'
      : `最低覆盖 ${minimumPartialCoverage.toFixed(2)}%，未覆盖仓位 ${Math.max(0, 100 - minimumPartialCoverage).toFixed(2)}%`
    notes.push({
      key: 'partial',
      label: gapNote ? '部分收益待核' : '部分净值未披露',
      detail: gapNote
        ? `${partialPoints.length} 天只有部分持仓的收益已核实，${coverageText}。`
        : `${partialPoints.length} 天的官方净值只覆盖部分持仓；${coverageText}。`,
    })
  }
  if (unavailableDays.length) {
    const dates = unavailableDays.slice(-3).map((point) => point.date).join('、')
    const shownDates = unavailableDays.length > 3 ? `${dates} 等 ${unavailableDays.length} 天` : dates
    notes.push({
      key: 'unavailable-days',
      label: `累计收益缺 ${unavailableDays.length} 天`,
      detail: `${shownDates} 的累计收益留空，当前数据不足以算出连续的收益走势。`,
    })
  }
  if (visiblePayload && !visiblePayload.range.period_complete) {
    notes.push({ key: 'range', label: '按可用区间', detail: '所选起点早于当前可用官方历史，曲线从可计算的首日开始。' })
  }
  if ((visiblePayload?.preview?.missing_count ?? 0) > 0) {
    const preview = visiblePayload?.preview
    notes.push({
      key: 'preview-missing',
      label: `预估缺 ${preview?.missing_count} 只`,
      detail: `所选范围缺 ${preview?.missing_count} 只基金的预估，${preview?.contribution_count ?? 0} 只已计入曲线增量；`
        + (lastCoverage?.coverage_pct == null ? '暂无净值覆盖数据。' : `${lastCoverage.date} 的净值覆盖为 ${lastCoverage.coverage_pct.toFixed(2)}%（按持仓本金）。`),
    })
  }
  if (visiblePayload?.preview?.mixed_nav_dates) {
    notes.push({ key: 'mixed-preview', label: '预估日期不一', detail: '所选基金的预估对应不同净值日。' })
  }
  if ((visiblePayload?.preview?.base_age_days ?? 0) > 1) {
    notes.push({
      key: 'preview-span',
      label: `预估点间隔 ${visiblePayload?.preview?.base_age_days} 日`,
      detail: '预估点与曲线基点的间隔按自然日计算，期间可能包含休市日。',
    })
  }
  if (scopesAligned && distinctOfficialDates.length > 1) {
    notes.push({
      key: 'common-cutoff',
      label: '市场截止日不一',
      detail: `顶部统一截至 ${commonOfficialAsOf ?? '—'}；更新较晚的官方数据只在曲线中浅色延伸，不计入顶部摘要。`,
    })
  }
  if (hasAfterCutoffOfficial) {
    notes.push({
      key: 'after-common-cutoff',
      label: '晚于共同截止',
      detail: `${afterCutoffOfficialPoints.length} 个官方点晚于共同截止日，以浅色虚线延伸；这些点不是“部分净值未披露”。`,
    })
  }
  if (!scopesAligned && visiblePayload) {
    notes.push({ key: 'scope-alignment', label: '市场对齐暂不可用', detail: '组合、A股和海外的收益数据尚未对齐到同一次计算（可能仍在加载、计算时刻不同，或个别市场加载失败），当前摘要暂按所选市场自己的官方截止日展示。' })
  }
  if (usesCommonPoint && !commonPointCandidate) {
    notes.push({ key: 'common-point-missing', label: '共同日期无可用点', detail: '所选市场在共同官方截止日没有可显示的服务端累计点，摘要保持留空。' })
  }
  if (usesCommonPoint && commonPointCandidate && !officialPoint) {
    notes.push({
      key: 'common-point-nonofficial',
      label: commonPointCandidate.quality === 'partial' ? '共同日期部分披露' : '共同日期非官方',
      detail: '所选市场在共同截止日不是完整官方点，官方累计收益率与收益金额保持留空；'
        + '“含最新预估”仍按所选市场自己的服务端收益链展示，不能与本项作加减比较。',
    })
  }
  if (usesCommonPoint && officialPoint
    && (officialPoint.cumulative_return == null || officialPoint.cumulative_pnl == null)) {
    notes.push({ key: 'common-point-incomplete', label: '共同日期收益不完整', detail: '共同官方截止日的服务端累计收益率或收益金额缺失，对应顶部指标保持留空。' })
  }
  const dataNoteCount = notes.length
  const dataStatusNeedsAttention = dataStatus?.tone === 'risk'
  let dataNoteLabel = dataStatusNeedsAttention ? '状态待看' : dataStatus?.tone === 'waiting' ? '等待更新' : '正常'
  if (!visiblePayload) dataNoteLabel = error ? '未能加载' : '加载中'
  else if (dataNoteCount > 0) dataNoteLabel = `${dataNoteCount}项`
  else if (error || visiblePayload.refresh?.state === 'error') dataNoteLabel = '上次数据'
  const eventDateCount = visiblePayload?.points.filter((point) => point.events.length > 0).length ?? 0
  const awaitingPayload = loading || (!visiblePayload && !error)
  const overviewRetrying = overviewRefreshState === 'retrying'
  const showOverviewRetry = Boolean(overviewPayload
    && (overviewRefreshState === 'failed' || overviewRetrying))
  const overviewLiveMessage = overviewRefreshState === 'success'
    ? '收益概览已更新'
    : overviewRetrying
      ? '收益概览更新中'
      : overviewRefreshState === 'failed' && overviewPayload
        ? '收益概览更新失败，可重试'
        : !overviewPayload && loading
          ? '收益概览加载中…'
          : !overviewPayload && !error
            ? '暂无可计算收益'
            : ''
  let activeLabel = '官方'
  if (active?.preview) activeLabel = '预估'
  else if (active?.point) {
    if (active.point.quality === 'baseline') activeLabel = '曲线起点'
    else if (active.point.quality === 'no_exposure') activeLabel = '区间无持仓本金'
    else if (active.point.quality === 'partial') activeLabel = '部分披露'
    else if (isAfterCommonCutoff(active.point)) activeLabel = '官方 · 晚于共同截止'
  }

  const closeDetails = () => {
    monthlyKickRef.current = false
    monthlyIdentityRef.current = null
    monthlyExpiresAtRef.current = 0
    setDetailsOpen(false)
    setNotesOpen(false)
    setSelectedIndex(null)
  }

  const retryOverview = () => {
    overviewRetryRequestedRef.current = true
    setOverviewRefreshState('retrying')
    setRetryVersion((value) => value + 1)
  }

  const footerActions = (
    <div className="returns-footer">
      <button
        type="button"
        className={`returns-info${dataNoteCount > 0 || dataStatusNeedsAttention ? ' has-notes' : ''}`}
        aria-expanded={notesOpen}
        aria-controls={notesOpen ? 'returns-data-notes' : undefined}
        title={dataStatusNeedsAttention ? dataStatus?.detail : undefined}
        onClick={() => setNotesOpen((current) => !current)}
      >
        数据说明 · {dataNoteLabel}
      </button>
      {loading && visiblePayload ? <span className="returns-refresh-state">更新中…</span> : null}
      <span className="returns-live-status" role="status" aria-live="polite">
        {visiblePayload ? (loading ? '收益曲线更新中' : error ? '收益曲线更新失败，可重试' : '') : ''}
      </span>
      {error && visiblePayload ? (
        <button
          type="button"
          className="returns-retry"
          title="收益曲线更新失败，点击重新获取组合与市场收益"
          aria-label="收益曲线更新失败，重试收益"
          onClick={() => setRetryVersion((value) => value + 1)}
        >
          重试收益
        </button>
      ) : null}
    </div>
  )

  const overviewOfficialReturn = overviewPayload?.summary.period_return ?? null
  const overviewOfficialPnl = overviewPayload?.summary.period_pnl ?? null
  const overviewEstimatedReturn = overviewPayload?.preview?.cumulative_return ?? null
  const overviewEstimatedPnl = overviewPayload?.preview?.cumulative_pnl ?? null
  const overviewTimeLabel = previewTimeLabel(overviewPayload?.preview?.as_of)
  // 近30日收益率与金额成对显示(收益率在前，与纵轴同口径)；两者都缺时只出一个「—」。金额随脱敏隐藏，收益率照常显示。
  const overviewMetric = (pnl: number | null, rate: number | null, emptyTitle?: string) => (
    pnl == null && rate == null ? (
      <strong className="returns-overview-empty" title={emptyTitle}>—</strong>
    ) : (
      // 收益率与金额绑成一组：窄卡放不下时整组换到标签下一行，不把金额单独甩到下一行。
      <div className="returns-overview-values">
        <strong className={rate == null ? 'returns-overview-empty' : dirClass(rate)}>{fmtPct(rate)}</strong>
        <b className={pnl == null ? 'returns-overview-empty' : dirClass(pnl)}>{signedMoney(pnl, mm)}</b>
      </div>
    )
  )

  return (
    <>
      <section className="returns-overview" data-testid="portfolio-returns-chart" aria-label="近30日资金流调整后的收益概览">
        <div ref={overviewTopRef} className={`returns-overview-top${overviewPayload?.refresh ? " has-refresh-status" : ""}${kpiStacked ? ' is-stacked' : ''}`}>
          <div className="returns-overview-total" title={totalMarketTitle}>
            <div className="returns-overview-label">
              <span>总资产</span>
              {totalMarketTitle ? <InfoTip label="总资产" text={totalMarketTitle} /> : null}
            </div>
            {/* 有覆盖标注时金额与标注同一行；没有时结构不变。 */}
            {totalMarketNote ? (
              <div className="returns-overview-total-row"><strong>{totalMarket ?? '—'}</strong>{totalMarketNote}</div>
            ) : <strong>{totalMarket ?? '—'}</strong>}
          </div>
          {overviewSummary}
          {overviewPayload?.refresh ? (
            <span className="returns-page-status" role="status">
              {overviewPayload.refresh.state !== 'fresh' ? <>
              {overviewPayload.refresh.state === 'error' ? '更新失败 · 上次数据' : '后台更新中'}
              {' · 数据时间 '}{new Date(overviewPayload.refresh.computed_at).toLocaleTimeString('zh-CN', { hour12: false })}
              </> : null}
            </span>
          ) : null}
        </div>
        {overviewNote}
        {overviewGap && (
          <p className="form-note" title={overviewGap.detail}>
            {overviewGap.count} 只互认基金有待核收益，{overviewGap.summary}。
          </p>
        )}
        {!!overviewPayload?.nav_only_excluded_count && (
          <p className="form-note">收益曲线未纳入 {overviewPayload.nav_only_excluded_count} 只互认基金</p>
        )}
        <div className="returns-overview-panel">
          <div className="returns-overview-head">
            <div className="returns-overview-metrics">
              <div className={overviewGeom?.hasOfficial ? 'is-official has-line' : 'is-official'}>
                <span className="returns-overview-metric-label">
                  <span>近30日收益<span className="official-suffix">（官方）</span></span>
                  <InfoTip label="近30日收益" text={'资金流调整后的时间加权收益率与累计收益金额，只用官方净值。「含预估」还包括未计入曲线的预估收益，可能来自更早的净值日。' + (overviewGeom?.lineGuide ?? '')} />
                </span>
                {overviewPayload?.as_of && (overviewOfficialPnl != null || overviewOfficialReturn != null) && (
                  <small className="metric-asof">截至 {md(overviewPayload.as_of)}</small>
                )}
                {overviewMetric(overviewOfficialPnl, overviewOfficialReturn)}
              </div>
              <div className={overviewGeom?.preview ? 'is-preview has-line' : 'is-preview'} title="在最近的累计收益上加计预估，起点可能包含部分披露的收益">
                <span>含预估</span>
                {overviewTimeLabel && (overviewEstimatedPnl != null || overviewEstimatedReturn != null) && (
                  <small className="metric-asof">{overviewTimeLabel}</small>
                )}
                {overviewMetric(overviewEstimatedPnl, overviewEstimatedReturn, overviewPayload ? '暂无新增预估' : undefined)}
              </div>
              {overviewGeom?.hasPartial && <span className="returns-overview-partial">部分披露</span>}
            </div>
            <div className="returns-overview-actions">
              <span className="returns-live-status" role="status" aria-live="polite">
                {overviewLiveMessage}
              </span>
              {showOverviewRetry ? (
                <button
                  type="button"
                  className="returns-overview-retry"
                  title={overviewRetrying ? '正在重新获取近30日收益' : '收益概览更新失败，点击重新获取近30日收益'}
                  aria-label={overviewRetrying ? '收益概览更新中…' : '收益概览更新失败 · 重试'}
                  aria-busy={overviewRetrying}
                  disabled={overviewRetrying}
                  onClick={retryOverview}
                >
                  {overviewRetrying ? '更新中…' : <><span className="returns-overview-retry-context">更新失败 · </span>重试</>}
                </button>
              ) : null}
              <button
                ref={detailsButtonRef}
                type="button"
                className="returns-detail-link"
                aria-haspopup="dialog"
                aria-expanded={detailsOpen}
                onClick={() => { setDetailsView('trend'); setDetailsOpen(true) }}
              >
                收益明细 <span aria-hidden="true">›</span>
              </button>
            </div>
          </div>
          <div className="returns-overview-chart">
            {overviewGeom ? (
              <div className="returns-overview-plot" title={overviewGeom.lineGuide || undefined}>
                <div className="returns-overview-yaxis" aria-hidden="true">
                  {overviewGeom.yTicks.map((tick) => (
                    <span key={tick.value} style={{ top: `${(tick.frac * 100).toFixed(3)}%` }}>{axisPct(tick.value)}</span>
                  ))}
                </div>
                <div className="returns-overview-canvas">
                  <svg viewBox={`0 0 ${VB_W} ${OVERVIEW_VB_H}`} preserveAspectRatio="none" role="img" aria-label={['近30日累计收益率', overviewGeom.lineGuide].filter(Boolean).join('，')}>
                    <defs>
                      <linearGradient id={overviewAreaId} x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" className="returns-overview-area-top" />
                        <stop offset="100%" className="returns-overview-area-bottom" />
                      </linearGradient>
                    </defs>
                    {overviewGeom.yTicks.filter((tick) => tick.value !== 0).map((tick) => (
                      <line key={tick.value} className="returns-overview-grid" x1={OVERVIEW_PAD.left} y1={tick.y} x2={VB_W - OVERVIEW_PAD.right} y2={tick.y} />
                    ))}
                    <line className="returns-overview-zero" x1={OVERVIEW_PAD.left} y1={overviewGeom.zeroY} x2={VB_W - OVERVIEW_PAD.right} y2={overviewGeom.zeroY} />
                    {overviewGeom.areas.map((area) => (
                      <path key={area.key} className="returns-overview-area" d={area.d} fill={`url(#${overviewAreaId})`} />
                    ))}
                    {overviewGeom.historySegments.map((segment) => (
                      <line
                        key={segment.key}
                        className={`returns-overview-line is-${segment.kind}`}
                        x1={segment.x1} y1={segment.y1} x2={segment.x2} y2={segment.y2}
                      />
                    ))}
                    {overviewGeom.preview ? (
                      <>
                        <line
                          className="returns-overview-line is-preview"
                          x1={overviewGeom.preview.x1} y1={overviewGeom.preview.y1}
                          x2={overviewGeom.preview.x2} y2={overviewGeom.preview.y2}
                        />
                        <circle className="returns-overview-preview-dot" cx={overviewGeom.preview.x2} cy={overviewGeom.preview.y2} r="3.4" />
                      </>
                    ) : null}
                  </svg>
                </div>
                <div className="returns-overview-dates" aria-hidden="true">
                  {overviewGeom.xTicks.map((tick) => (
                    <span key={tick.date} className={`is-${tick.anchor}`} style={{ left: `${(tick.frac * 100).toFixed(3)}%` }}>{md(tick.date)}</span>
                  ))}
                </div>
              </div>
            ) : loading ? (
              <div className="returns-overview-empty-plot returns-skeleton">收益概览加载中…</div>
            ) : error && !overviewPayload ? (
              <div className="returns-overview-empty-plot is-error" role="alert">
                <span>收益概览加载失败</span>
                <button type="button" onClick={() => setRetryVersion((value) => value + 1)}>重试</button>
              </div>
            ) : (
              <div className="returns-overview-empty-plot">暂无可计算收益</div>
            )}
          </div>
        </div>
      </section>

      {detailsOpen ? (
        <Modal title="收益明细" onClose={closeDetails} className="returns-detail-dialog">
          <div className="returns-detail-header">
            <div className="returns-toggle" aria-label="收益明细视图">
              <button type="button" className={detailsView === 'trend' ? 'on' : ''} aria-pressed={detailsView === 'trend'} onClick={() => setDetailsView('trend')}>收益走势</button>
              <button type="button" className={detailsView === 'monthly' ? 'on' : ''} aria-pressed={detailsView === 'monthly'} onClick={() => setDetailsView('monthly')}>月度收益</button>
            </div>
            {detailsView === 'trend' ? detailSummary : null}
          </div>
          {detailsView === 'monthly' ? invalidated ? (
            <div className="returns-overview-empty-plot returns-skeleton" data-testid="earnings-invalidated" role="status">
              收益数据更新中…
            </div>
          ) : (
            <EarningsCalendar
              key={`monthly-identity-${monthlyIdentityVersion}`}
              embedded
              onClose={closeDetails}
            />
          ) : (
          <section className="returns-chart is-expanded" data-testid="portfolio-returns-detail" aria-label="资金流调整后的收益曲线">
            {visiblePayload?.refresh ? (
              <span className="returns-page-status" role="status">
                {visiblePayload.refresh.state !== 'fresh' ? <>
                {visiblePayload.refresh.state === 'error' ? '更新失败 · 上次数据' : '后台更新中'}
                {' · 数据时间 '}{new Date(visiblePayload.refresh.computed_at).toLocaleTimeString('zh-CN', { hour12: false })}
                </> : null}
              </span>
            ) : null}
            {!!visiblePayload?.nav_only_excluded_count && (
              <p className="form-note">当前范围的收益曲线未纳入 {visiblePayload.nav_only_excluded_count} 只互认基金</p>
            )}
            <div className="returns-controls">
              <div className="returns-control-row returns-control-primary">
                <div className="returns-toggle" aria-label="收益图指标">
                  <button type="button" className={mode === 'rate' ? 'on' : ''} aria-pressed={mode === 'rate'} onClick={() => setMode('rate')}>收益率</button>
                  <button type="button" className={mode === 'pnl' ? 'on' : ''} aria-pressed={mode === 'pnl'} onClick={() => setMode('pnl')}>收益金额</button>
                </div>
                <div className="returns-toggle" aria-label="收益图市场范围">
                  {SCOPES.map((item) => (
                    <button key={item.key} type="button" className={scope === item.key ? 'on' : ''} aria-pressed={scope === item.key} onClick={() => setScope(item.key)}>{item.label}</button>
                  ))}
                </div>
              </div>
              <div className="returns-control-row returns-control-period">
                <div className="returns-ranges-wrap">
                  <div className="returns-ranges" aria-label="收益图时间范围">
                    {RANGES.map((item) => (
                      <button key={item.key} type="button" className={rangeKey === item.key ? 'on' : ''} aria-pressed={rangeKey === item.key} onClick={() => setRangeKey(item.key)}>{item.label}</button>
                    ))}
                  </div>
                </div>
              </div>
              {!isMobileLayout ? footerActions : null}
              <div className="returns-kpis">
                <div className="returns-kpi returns-kpi-main">
                  <span>{gapNote ? '已核实部分累计收益' : '官方累计收益'} {commonOfficialAsOf ? <em>截至 {md(commonOfficialAsOf)}</em> : null}</span>
                  <strong className={officialPeriodReturn == null ? 'returns-kpi-empty' : dirClass(officialPeriodReturn)}>{fmtPct(officialPeriodReturn)}</strong>
                </div>
                <div className="returns-kpi">
                  <span>含最新预估 {latestEstimatedReturn != null && detailTimeLabel ? <em>{detailTimeLabel}</em> : null}</span>
                  <strong className={latestEstimatedReturn == null ? 'returns-kpi-empty' : dirClass(latestEstimatedReturn)}>
                    {!visiblePayload ? '—' : latestEstimatedReturn == null ? '盘中预估待更新' : fmtPct(latestEstimatedReturn)}
                  </strong>
                </div>
                <div className="returns-kpi">
                  <span>累计收益金额 {commonOfficialAsOf ? <em>截至 {md(commonOfficialAsOf)}</em> : null}</span>
                  <strong className={officialPeriodPnl == null ? 'returns-kpi-empty' : dirClass(officialPeriodPnl)}>{signedMoney(officialPeriodPnl, mm)}</strong>
                </div>
                <div className="returns-kpi">
                  <span>曲线预估增量 {visiblePayload?.preview && (
                    <>
                      <em>计入 {visiblePayload.preview.contribution_count} 只</em>
                      {visiblePayload.preview.missing_count > 0 && <> · <em>缺 {visiblePayload.preview.missing_count} 只</em></>}
                    </>
                  )}</span>
                  <strong className={visiblePayload?.preview?.daily_pnl == null ? 'returns-kpi-empty' : dirClass(visiblePayload.preview.daily_pnl)}>
                    {!visiblePayload
                      ? '—'
                      : visiblePayload.preview?.daily_pnl == null
                      ? '盘中预估待更新'
                      : signedMoney(visiblePayload.preview.daily_pnl, mm)}
                  </strong>
                </div>
              </div>

              {!visiblePayload && awaitingPayload ? (
                <div className="returns-empty returns-skeleton" role="status">收益曲线加载中…</div>
              ) : !visiblePayload && error ? (
                <div className="returns-empty" role="alert">
                  <span>收益曲线加载失败</span>
                  <button type="button" onClick={() => setRetryVersion((value) => value + 1)}>重新加载</button>
                </div>
              ) : !visiblePayload || !geom || geom.selectables.length === 0 ? (
                <div className="returns-empty">暂无可计算的官方收益</div>
              ) : (
                <div className="returns-plot-wrap">
                  <svg
                    viewBox={`0 0 ${VB_W} ${VB_H}`}
                    preserveAspectRatio="none"
                    role="img"
                    tabIndex={0}
                    aria-label={`${range.title}，按资金流调整后的${mode === 'rate' ? '时间加权收益率' : '累计收益金额'}展示，可用左右方向键浏览数据点`}
                    onPointerMove={onPointerMove}
                    onPointerDown={onPointerDown}
                    onPointerLeave={onPointerLeave}
                    onBlur={() => setSelectedIndex(null)}
                    onKeyDown={onKeyDown}
                    onFocus={() => { if (geom.selectables.length) setSelectedIndex(geom.selectables.length - 1) }}
                  >
                    <line className="returns-zero" x1={geom.left} y1={geom.zeroY} x2={VB_W - PAD.right} y2={geom.zeroY} />
                    {geom.segments.map((segment) => (
                      <line
                        key={segment.key}
                        className={`returns-line is-${segment.kind}`}
                        x1={segment.x1} y1={segment.y1} x2={segment.x2} y2={segment.y2}
                      />
                    ))}
                    {geom.preview ? (
                      <>
                        <line className="returns-line is-preview" x1={geom.preview.x1} y1={geom.preview.y1} x2={geom.preview.x2} y2={geom.preview.y2} />
                        <circle className="returns-preview-dot" cx={geom.preview.x2} cy={geom.preview.y2} r="3.5" />
                      </>
                    ) : null}
                    {geom.points.map((item) => item.y != null && item.point.events.length > 0 ? (
                      <circle key={`event-${item.point.date}`} className="returns-event" cx={item.x} cy={item.y} r="3" />
                    ) : null)}
                    {active ? (
                      <>
                        <line className="returns-crosshair" x1={active.x} y1={PAD.top} x2={active.x} y2={VB_H - PAD.bottom} />
                        <circle className={active.preview ? 'returns-active is-preview' : 'returns-active'} cx={active.x} cy={active.y} r="4" />
                      </>
                    ) : null}
                  </svg>
                  <div className="returns-axis-overlay" aria-hidden="true">
                    {geom.yTicks.map((tick, index) => (
                      <span key={tick.value} className="returns-axis-label"
                        style={{ left: `${((geom.left - 7) / VB_W) * 100}%`, top: `${(tick.y / VB_H) * 100}%` }}>
                        {mode === 'rate' ? axisPct(tick.value) : (mask ? '••' : geom.moneyLabels[index])}
                      </span>
                    ))}
                    {geom.xTicks.map((tick) => (
                      <span
                        key={tick.date}
                        className={`returns-x-label is-${tick.anchor}`}
                        style={{ left: `${(tick.x / VB_W) * 100}%` }}
                      >
                        {md(tick.date)}
                      </span>
                    ))}
                    {geom.preview ? (
                      <span
                        className="returns-preview-label"
                        style={{
                          left: `${(Math.min(VB_W - 35, geom.preview.x2 + 7) / VB_W) * 100}%`,
                          top: `${(Math.max(PAD.top + 12, geom.preview.y2 - 7) / VB_H) * 100}%`,
                        }}
                      >
                        预估
                      </span>
                    ) : null}
                  </div>
                  {active ? (
                    <div
                      className="returns-tooltip"
                      style={{
                        left: `clamp(184px, ${(active.x / VB_W) * 100}%, calc(100% - 184px))`,
                      }}
                      role="status"
                    >
                      <div>
                        <strong>{active.preview ? detailTimeLabel : active.point?.date}</strong>
                        <span>{activeLabel}</span>
                      </div>
                      <dl>
                        <dt>{active.preview ? '预估增量收益率' : '当日收益率'}</dt><dd className={dirClass(active.preview?.daily_return ?? active.point?.daily_return)}>{fmtPct(active.preview?.daily_return ?? active.point?.daily_return)}</dd>
                        <dt>累计收益率</dt><dd className={dirClass(active.preview?.cumulative_return ?? active.point?.cumulative_return)}>{fmtPct(active.preview?.cumulative_return ?? active.point?.cumulative_return)}</dd>
                        <dt>{active.preview ? '曲线预估增量' : '当日收益金额'}</dt><dd className={dirClass(active.preview?.daily_pnl ?? active.point?.daily_pnl)}>{signedMoney(active.preview?.daily_pnl ?? active.point?.daily_pnl ?? null, mm)}</dd>
                        <dt>累计收益金额</dt><dd className={dirClass(active.preview?.cumulative_pnl ?? active.point?.cumulative_pnl)}>{signedMoney(active.preview?.cumulative_pnl ?? active.point?.cumulative_pnl ?? null, mm)}</dd>
                        {active.point?.coverage_pct != null && active.point.quality !== 'baseline' && active.point.quality !== 'no_exposure' ? <><dt>净值覆盖</dt><dd>{active.point.coverage_pct.toFixed(2)}%</dd></> : null}
                      </dl>
                      {active.point?.events.length ? <p>{eventText(active.point.events)}</p> : null}
                    </div>
                  ) : null}
                  <div className="returns-legend" aria-hidden="true">
                    <span><i className="is-official" />官方收益</span>
                    {partial ? <span><i className="is-partial" />部分披露</span> : null}
                    {hasAfterCutoffOfficial ? <span><i className="is-after-cutoff" />截止后官方</span> : null}
                    {geom.preview ? <span><i className="is-preview" />含预估走势</span> : null}
                    {eventDateCount > 0 ? (
                      <span><i className="is-event" />交易事件</span>
                    ) : null}
                  </div>
                </div>
              )}
              {isMobileLayout ? footerActions : null}
            </div>

            {visiblePayload ? (
              <div className="returns-detail-panel">
                {notes.length > 0 ? (
                  <div className="returns-quality" aria-label="完整收益数据质量">
                    {notes.map((note) => <span key={note.key} title={note.detail}>{note.label}</span>)}
                  </div>
                ) : null}
                {/* 计算口径默认收起：主界面只给中文含义，公式版本号留在悬停说明里供排障。 */}
                <details className="returns-advanced">
                  <summary>计算说明</summary>
                  <ul>
                    <li title={`公式版本 ${visiblePayload.formula_version}`}>按资金流调整的时间加权收益，只用官方净值</li>
                    <li>估算时间按北京时间显示。虚线终点是画图位置，所含基金可能对应不同净值日。</li>
                    <li>曲线预估增量只计入所选范围内尚未进入曲线的预估收益。首页按预计入账日汇总。</li>
                    <li>当日官方净值覆盖 ≥{visiblePayload.coverage_thresholds.official_min_pct}% 计为官方点，≥{visiblePayload.coverage_thresholds.partial_min_pct}% 标为部分披露</li>
                    {gapNote && <li>互认收益待核时，覆盖率低于 {visiblePayload.coverage_thresholds.partial_min_pct}% 的日期留空，达到门槛也最多标为部分披露。后续累计保留已核实的贡献。</li>}
                    <li>区间内 {eventDateCount} 个交易事件日(买入 / 卖出 / 现金分红 / 份额折算)</li>
                  </ul>
                </details>
              </div>
            ) : null}

            {notesOpen ? (
              <div className="returns-notes" id="returns-data-notes">
                <div>
                  <strong>收益数据说明</strong>
                  <p>「含预估」在区间累计收益上加计尚未计入曲线的预估收益。「今日预估（按入账日）」只看今天预计入账的部分，两者可能对应不同净值日。</p>
                  {notes.length > 0 ? (
                    <ul>{notes.map((note) => <li key={note.key}><b>{note.label}</b><span>{note.detail}</span></li>)}</ul>
                  ) : <p>{visiblePayload ? '暂无说明' : (error ? '收益数据加载失败，重试后可查看说明。' : '正在读取收益数据…')}</p>}
                </div>
                {dataStatus ? (
                  <div className={`returns-data-status is-${dataStatus.tone}`} title={dataStatus.detail}>
                    <span>{dataStatus.label}</span>
                    <small className={`asset-refresh-${dataStatus.freshnessKind}`}>{dataStatus.freshness}</small>
                  </div>
                ) : null}
              </div>
            ) : null}
          </section>
          )}
        </Modal>
      ) : null}
    </>
  )
}

import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { ApiError, api } from '../api/client'
import type { BenchmarkPoint, NavHistoryPayload } from '../api/types'
import { dirClass, fmtNav, fmtPct, fmtSignedNum, isMutualFund } from '../format'
import { Skeleton } from './Skeleton'

// 复权总收益走势:本基金 vs F10 对口中证全收益指数 + 十字线 hover + 历史净值表。
// 零依赖 SVG。showTable 时(详情抽屉)在图下展开 日期/净值/日收益 表;卡片内联不展开保持轻量。
const PERIODS: { d: number; label: string }[] = [
  { d: 30, label: '近1月' }, { d: 90, label: '近3月' }, { d: 180, label: '近6月' },
  { d: 365, label: '近1年' }, { d: 1095, label: '近3年' }, { d: 0, label: '成立来' },
]
const VB_W = 600
const VB_H = 150
const PAD = 8

function dateMs(value: string): number | null {
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value)
  if (!match) return null
  const ts = Date.UTC(Number(match[1]), Number(match[2]) - 1, Number(match[3]))
  return Number.isFinite(ts) ? ts : null
}

function closestPointAtOrBefore(points: BenchmarkPoint[], targetDate: string): BenchmarkPoint | null {
  let low = 0
  let high = points.length
  while (low < high) {
    const mid = low + Math.floor((high - low) / 2)
    if (points[mid].date <= targetDate) low = mid + 1
    else high = mid
  }
  return low > 0 ? points[low - 1] : null
}

function closestTimestampIndex(timestamps: number[], targetMs: number): number {
  let low = 0
  let high = timestamps.length
  while (low < high) {
    const mid = low + Math.floor((high - low) / 2)
    if (timestamps[mid] < targetMs) low = mid + 1
    else high = mid
  }
  if (low === 0) return 0
  if (low === timestamps.length) return timestamps.length - 1
  return targetMs - timestamps[low - 1] <= timestamps[low] - targetMs ? low - 1 : low
}

export default function NavChart({ code, showTable = false, active = true, officialNavRevision = null }: { code: string; showTable?: boolean; active?: boolean; officialNavRevision?: string | null }) {
  const [days, setDays] = useState(90)
  const [displayed, setDisplayed] = useState<{ days: number; data: NavHistoryPayload } | null>(null)
  const payload = displayed?.data ?? null
  const [showUnit, setShowUnit] = useState(false)
  const mutual = isMutualFund(code)
  const rawList = payload?.raw_nav_list
  const viewingUnit = payload?.nav_only === true || (showUnit && !!rawList)
  const incomplete = mutual && (payload?.period_complete === false || payload?.summary?.period_complete === false || !!payload?.unverified_count)
  const remaining = payload?.pending_batches ?? 0
  const [loading, setLoading] = useState(true)
  const [err, setErr] = useState<'network' | 'empty' | 'sync' | null>(null)
  const [hover, setHover] = useState<number | null>(null)   // 悬停的本基金序号
  const [retryKey, setRetryKey] = useState(0)
  const [visible, setVisible] = useState(() => !document.hidden)
  const loadedKey = useRef<string | null>(null)
  // 先比较待补月份，再比较总量。月份补齐时才可能发现还需查哪些年报。
  const lastBatch = useRef<{ window: string; months: number; remaining: number } | null>(null)
  const [stalled, setStalled] = useState(false)
  const [rows, setRows] = useState(8)                       // 历史净值表展开行数
  const svgRef = useRef<SVGSVGElement>(null)
  const rafRef = useRef<number | null>(null)   // pointermove rAF 节流句柄
  const touchActive = useRef(false)
  const cancelPointer = useCallback(() => {
    if (rafRef.current != null) cancelAnimationFrame(rafRef.current)
    rafRef.current = null
    touchActive.current = false
  }, [])
  // 取数期间旧图仍可交互。新序列真正替换时清掉旧索引和排队中的指针回调。
  useLayoutEffect(() => {
    setHover(null)
    return cancelPointer
  }, [displayed, viewingUnit, cancelPointer])
  const pendingFrac = useRef(0)                 // 最近一次指针的 x 比例,留给 rAF 取用

  useEffect(() => {
    const onVisibility = () => setVisible(!document.hidden)
    document.addEventListener('visibilitychange', onVisibility)
    return () => document.removeEventListener('visibilitychange', onVisibility)
  }, [])
  useEffect(() => {
    if (!active || !visible) return
    const windowKey = `${code}:${days}:${officialNavRevision ?? ''}`
    const requestKey = `${windowKey}:${retryKey}`
    if (loadedKey.current === requestKey) {
      // 切回仍在屏幕上的成功窗口，清掉另一个窗口留下的加载或失败状态。
      setErr(null)
      setLoading(false)
      return
    }
    let alive = true
    if (rafRef.current != null) { cancelAnimationFrame(rafRef.current); rafRef.current = null }
    // v1.6.37-C6:切 days(用户点近1月/3月/年限 picker)时**不清空 payload**,
    // 旧图保留显示直到新数据返回再替换 —— 避免每次切 days 都「图清掉再画」的闪。
    // code 切换走 DetailDrawer key={code} 整体 remount,NavChart 是 fresh,payload
    // 天然是 useState 初值 null,所以这里不需要为 code 切换专门清空。
    // setHover/setRows 重置:切 days 时 hover 索引 / 历史表展开行数语义对新窗口失效,
    // 重置回缺省更合理;setErr 重置:防旧错误残留遮盖新拉取成功的图。
    setErr(null); setHover(null); setRows(8); setLoading(true)
    const [officialDate, officialNav, , officialLjjz] = (officialNavRevision ?? '').split(':')
    const query = new URLSearchParams({ days: String(days) })
    if (officialDate) query.set('official_date', officialDate)
    if (officialNav) query.set('official_nav', officialNav)
    if (officialLjjz) query.set('official_ljjz', officialLjjz)
    api
      .get<NavHistoryPayload>(`/api/funds/${code}/nav-history?${query}`)
      .then((p) => {
        if (!alive) return
        const needsSync = p.official_revision_matched === false
        if (p.nav_list?.length) {
          // 缓存标记只属于正在显示的那份数据；待同步或降级结果仍需重新获取。
          loadedKey.current = needsSync || p.history_refresh_failed || p.pending_batches ? null : requestKey
          const last = lastBatch.current
          const pending = p.pending_batches ?? 0
          const months = p.pending_months ?? 0
          setStalled(pending > 0 && last?.window === windowKey && months >= last.months && pending >= last.remaining)
          lastBatch.current = pending ? { window: windowKey, months, remaining: pending } : null
          setDisplayed({ days, data: p })
        }
        if (needsSync) setErr('sync')
        else if (!p.nav_list?.length) setErr('empty')
        setLoading(false)
      })
      .catch((e) => {
        if (!alive) return
        if (!(e instanceof ApiError && e.status === 401)) setErr('network')
        setLoading(false)
      })
    return () => { alive = false }
  }, [code, days, active, visible, officialNavRevision, retryKey])

  useEffect(() => {
    if (err !== 'sync' || !active || !visible) return
    const timer = window.setTimeout(() => setRetryKey((key) => key + 1), 60_000)
    return () => window.clearTimeout(timer)
  }, [err, active, visible])

  // 仅在当前图表可见时接着补证；切范围、切页和请求失败都会停止旧窗口的重试。
  useEffect(() => {
    if (!remaining || stalled || loading || err || displayed?.days !== days || !active || !visible) return
    const timer = window.setTimeout(() => setRetryKey(key => key + 1), 1500)
    return () => window.clearTimeout(timer)
  }, [remaining, stalled, loading, err, displayed, days, active, visible])

  const navList = viewingUnit && rawList ? rawList : payload?.nav_list ?? []
  const navOnly = viewingUnit
  const benchmark = navOnly || incomplete ? null : payload?.benchmark
  const reference = benchmark?.kind === 'price_reference'
  const benchPts = benchmark?.points ?? []

  const geom = useMemo(() => {
    if (!navList.length || (!navOnly && navList.length < 2)) return null
    const fundPct = navList.map((p) => navOnly ? p.nav : p.return_pct ?? null)
    const values = fundPct.filter((v): v is number => v != null && Number.isFinite(v))
    if (!values.length || (!mutual && values.length !== fundPct.length)) return null
    const benchPct = benchPts.map((p) => p.return_pct)
    const all = navOnly ? values : [...values, ...benchPct, 0]
    const min = Math.min(...all)
    const max = Math.max(...all)
    const span = max - min || 1
    const startMs = dateMs(navList[0].date) ?? 0
    const fundTimes = navList.map((point) => dateMs(point.date) ?? startMs)
    const endMs = fundTimes[fundTimes.length - 1]
    const timeSpan = Math.max(1, endMs - startMs)
    const xOfMs = (ts: number) => {
      return PAD + ((ts - startMs) / timeSpan) * (VB_W - 2 * PAD)
    }
    const xOfDate = (value: string) => xOfMs(dateMs(value) ?? startMs)
    const fundX = fundTimes.length === 1 ? [VB_W / 2] : fundTimes.map(xOfMs)
    const yOf = (v: number) => PAD + (1 - (v - min) / span) * (VB_H - 2 * PAD)
    const poly = (points: BenchmarkPoint[]) => points.length < 2
      ? ''
      : points.map((point) => `${xOfDate(point.date).toFixed(1)},${yOf(point.return_pct).toFixed(1)}`).join(' ')
    // 横轴始终按完整日期范围。线与填充分别分段，待核日不能被折线或底色跨过。
    const segments: { start: number; end: number; points: string[] }[] = []
    for (const [i, value] of fundPct.entries()) {
      if (value == null || !Number.isFinite(value)) continue
      const point = navList[i]
      const starts = !navOnly && 'segment_start' in point && point.segment_start === point.date
      if (starts || segments.at(-1)?.end !== i - 1) segments.push({ start: i, end: i, points: [] })
      const segment = segments.at(-1)!
      segment.end = i
      segment.points.push(`${fundX[i].toFixed(1)},${yOf(value).toFixed(1)}`)
    }
    const paths = segments.map(({ start, end, points }) => ({
      start, end, line: points.join(' '),
      area: `${fundX[start]},${VB_H} ${points.join(' ')} ${fundX[end]},${VB_H}`,
    }))
    return {
      fundPct, fundTimes, fundX, startMs, timeSpan, paths,
      benchLine: poly(benchPts),
      fundLast: fundPct[fundPct.length - 1],
      cls: dirClass(navOnly ? null : fundPct[fundPct.length - 1]),
      zeroY: yOf(0),
      yOf,
      range: viewingUnit ? `${navList[0].date} ~ ${navList.at(-1)?.date}` : payload?.date_range ?? '',
    }
  }, [payload?.nav_list, rawList, benchmark?.points, payload?.date_range, navOnly, viewingUnit, mutual])

  // 历史净值表:date/nav/复权日收益(倒序,最近在前)
  const navRows = useMemo(() => {
    const out: { date: string; nav: number; chg: number | null }[] = []
    for (let i = navList.length - 1; i >= 0; i--) {
      out.push({ date: navList[i].date, nav: navList[i].nav, chg: navList[i].daily_return_pct ?? null })
    }
    return out
  }, [payload?.nav_list, rawList, viewingUnit])

  // 指针在图上移动:仅 fine pointer(鼠标/笔)响应,触屏早退,避免滚动时误触十字线(#6)。
  // 日期时间戳 / x 坐标在 geom 一次预计算,每帧只做二分定位；再叠加 rAF 节流与序号去重，
  // 成立来长序列也不会逐点正则解析日期或线性扫描全部点。
  const onPointerMove = useCallback((e: React.PointerEvent<SVGSVGElement>) => {
    if (e.pointerType === 'touch' && !touchActive.current) return
    if (!geom || geom.fundPct.length < 2) return
    const rect = svgRef.current?.getBoundingClientRect()
    if (!rect || rect.width === 0) return
    pendingFrac.current = (e.clientX - rect.left) / rect.width
    if (rafRef.current != null) return
    rafRef.current = requestAnimationFrame(() => {
      rafRef.current = null
      const frac = Math.min(1, Math.max(0, pendingFrac.current))
      const plotFrac = Math.min(1, Math.max(0, (frac * VB_W - PAD) / (VB_W - 2 * PAD)))
      const targetMs = geom.startMs + plotFrac * geom.timeSpan
      const next = closestTimestampIndex(geom.fundTimes, targetMs)
      setHover((prev) => (prev === next ? prev : next))
    })
  }, [geom])

  const onPointerLeave = useCallback((e: React.PointerEvent<SVGSVGElement>) => {
    if (e.pointerType === 'touch') return
    if (rafRef.current != null) { cancelAnimationFrame(rafRef.current); rafRef.current = null }
    setHover(null)
  }, [])

  const onPointerDown = useCallback((e: React.PointerEvent<SVGSVGElement>) => {
    if (e.pointerType !== 'touch') return
    touchActive.current = true
    onPointerMove(e)
  }, [onPointerMove])

  const handleMore = useCallback(() => setRows((n) => n + 12), [])

  const lastIndex = navList.length - 1
  const index = hover ?? lastIndex
  const onChartKey = (e: React.KeyboardEvent<HTMLDivElement>) => {
    let next: number
    switch (e.key) {
      case 'Home': next = 0; break
      case 'End': next = lastIndex; break
      case 'ArrowLeft': case 'ArrowDown': next = index - 1; break
      case 'ArrowRight': case 'ArrowUp': next = index + 1; break
      default: return
    }
    e.preventDefault()
    cancelPointer()
    setHover(Math.max(0, Math.min(lastIndex, next)))
  }

  // 悬停时各线取悬停点值,否则取末值
  const hv = geom && hover != null ? geom.fundPct[hover] : geom?.fundLast
  const hvDate = hover != null && navList[hover] ? navList[hover].date : null
  const nearest = hvDate ? closestPointAtOrBefore(benchPts, hvDate) : benchPts.at(-1)
  const benchPoint = mutual && hvDate && nearest?.date !== hvDate ? null : nearest
  const current = navList[index]
  const base = current && 'segment_start' in current ? current.segment_start : null
  const fundLabel = incomplete && !navOnly ? (hv == null ? '该日收益待核' : `本段自 ${base ?? navList[0]?.date}`) : '本基金'
  const hvBench = benchPoint?.return_pct
  const priorWindow = displayed && displayed.days !== days
    ? PERIODS.find((period) => period.d === displayed.days)?.label : null
  const summary = navOnly || incomplete ? null : payload?.summary

  return (
    <div className="navchart">
      <div className="navchart-head">
        <div className="seg">
          {PERIODS.map((p) => (
            <button key={p.d} className={p.d === days ? 'on' : ''} aria-pressed={p.d === days} disabled={loading} onClick={() => setDays(p.d)}>{p.label}</button>
          ))}
        </div>
        <div className="navchart-head-state">
          {loading && payload !== null ? <span className="navchart-loading" role="status">加载中…</span> : null}
          {priorWindow && <span className="navchart-loading">图中为{priorWindow}数据</span>}
          {geom ? <span className="navchart-range">{hvDate ?? geom.range}</span> : null}
        </div>
      </div>

      {(rawList || (mutual && payload?.nav_only)) && <>
        <div className="navchart-mode">
          <div className="seg" role="group" aria-label="走势类型">
            <button type="button" className={viewingUnit ? '' : 'on'} aria-pressed={!viewingUnit} disabled={payload?.nav_only} onClick={() => setShowUnit(false)}>含分红收益</button>
            <button type="button" className={viewingUnit ? 'on' : ''} aria-pressed={viewingUnit} onClick={() => setShowUnit(true)}>单位净值</button>
          </div>
          {!err && (stalled || (!remaining && (!!payload?.unverified_count || payload?.nav_only))) && (
            <button type="button" className="acc-chip" disabled={loading}
              onClick={() => { lastBatch.current = null; setRetryKey(key => key + 1) }}>重新核对历史</button>
          )}
        </div>
        {remaining > 0 && !err && <p className="navchart-note" role="status">{stalled ? '暂未取得新数据' : '正在分批核对历史数据'}，剩余 {remaining} 份资料。</p>}
        {payload?.nav_only ? <p className="navchart-note">尚无可核实的连续收益，先显示单位净值。</p>
          : payload?.unverified_count ? <p className="navchart-note">{payload.unverified_count} 个净值日的收益待核，缺口处断开，每段从首日重算，不显示全期收益。</p>
          : incomplete ? <p className="navchart-note">历史不足，按实际净值日期展示，不显示所选区间累计收益。</p> : null}
        {reference && <p className="navchart-note">对照线为估值参照的原币价格走势，未计汇率与分红，仅供参考。</p>}
        {benchmark?.effective_from && <p className="navchart-note">人民币全收益业绩基准，自 {benchmark.effective_from} 生效。仅比较相同起止日期。</p>}
      </>}
      {err ? <p className="drawer-empty">
        {err === 'sync' ? (payload ? '官净已更新，历史走势图待同步；稍后自动重试' : '历史净值暂不可用；稍后自动重试') : err === 'empty' ? '历史净值暂不可用' : '净值数据加载失败'}
        {' · '}<button type="button" className="acc-chip" onClick={() => setRetryKey((k) => k + 1)}>重试当前窗口</button>
      </p> : null}
      {payload === null && !err ? (
        // 首次取数时骨架上直接说明在等什么，避免纯色块被读成空白或失败;文字覆盖在骨架内，不改高度。
        <div className="chart-skel" role="status">
          <Skeleton h={150} r={8} />
          <span className="chart-skel-label">正在加载历史净值…</span>
        </div>
      ) : payload === null ? null : !geom ? (
        <p className="drawer-empty">该窗口数据不足 · <button type="button" className="acc-chip" onClick={() => setRetryKey((k) => k + 1)}>重试当前窗口</button></p>
      ) : (
        <>
          <div className="navchart-legend">
            {navOnly ? <span className="lg-item">单位净值 <b>{fmtNav(hv)} 元</b>（未复权）</span> :
              <span className="lg-item"><i className={`lg-line ${dirClass(hv)}`} />{fundLabel} <b className={dirClass(hv)}>{fmtPct(hv)}</b></span>}
            {benchPts.length > 0 && (
              <span className="lg-item">
                <i className="lg-line lg-bench" />{payload.benchmark?.name} <b className={dirClass(hvBench)}>{fmtPct(hvBench)}</b>
                {benchPoint && <time dateTime={benchPoint.date}>（截至 {benchPoint.date}）</time>}
              </span>
            )}
          </div>
          <div className="navchart-plot" role="slider" tabIndex={0}
            aria-label={navOnly ? '逐日查看单位净值' : reference ? '逐日查看基金收益与价格参照' : '逐日比较基金和基准收益'} aria-valuemin={0} aria-valuemax={lastIndex} aria-valuenow={index}
            aria-valuetext={navOnly ? `${navList[index]?.date}，单位净值 ${fmtNav(hv)} 元` : `${navList[index]?.date}，${fundLabel} ${fmtPct(hv)}` + (benchmark
              ? `，${benchmark.name} ${fmtPct(hvBench)}${benchPoint ? '，截至 ' + benchPoint.date : ''}` : '')}
            onKeyDown={onChartKey} onBlur={() => { cancelPointer(); setHover(null) }}>
            <svg
              ref={svgRef}
              viewBox={`0 0 ${VB_W} ${VB_H}`}
              className={geom.cls}
              preserveAspectRatio="none"
              role="img"
              aria-label={navOnly ? '单位净值走势' : '复权收益走势'}
              onPointerMove={onPointerMove}
              onPointerDown={onPointerDown}
              onPointerUp={() => { touchActive.current = false }}
              onPointerCancel={() => { touchActive.current = false }}
              onPointerLeave={onPointerLeave}
            >
              {!navOnly && <line x1={PAD} y1={geom.zeroY} x2={VB_W - PAD} y2={geom.zeroY} stroke="var(--border)" strokeWidth="1" strokeDasharray="4 4" />}
              {geom.paths.map(path => path.start === path.end
                ? <circle key={path.start} cx={geom.fundX[path.start]} cy={geom.yOf(geom.fundPct[path.start]!)} r="3" fill="currentColor" />
                : <polygon key={path.start} points={path.area} fill="currentColor" opacity="0.1" />)}
              {geom.benchLine ? <polyline points={geom.benchLine} fill="none" stroke="var(--text-faint)" strokeWidth="1.5" strokeDasharray="5 4" /> : null}
              {geom.paths.map(path => <polyline key={path.start} points={path.line} fill="none" stroke="currentColor" strokeWidth="2" strokeLinejoin="round" strokeLinecap="round" />)}
              {hover != null && geom.fundX[hover] != null ? (
                <>
                  <line x1={geom.fundX[hover]} y1={PAD} x2={geom.fundX[hover]} y2={VB_H} stroke="var(--text-faint)" strokeWidth="1" />
                  {geom.fundPct[hover] != null && <circle cx={geom.fundX[hover]} cy={geom.yOf(geom.fundPct[hover])} r="3" fill="currentColor" />}
                </>
              ) : null}
            </svg>
          </div>
          <div className="navchart-foot">
            <span>{geom.range}</span>
            {payload.history_refresh_failed ? <span className="navchart-stale-hint">本次刷新失败，显示缓存历史</span> : null}
          </div>

          {summary && (rawList || (summary.benchmark_return_pct != null && summary.excess_return_pp != null)) ? (
            <div className="navchart-summary" aria-label="区间收益摘要">
              <span>基金 <b className={dirClass(summary.fund_return_pct)}>{fmtPct(summary.fund_return_pct)}</b></span>
              {benchmark && <span>{benchmark.name} <b className={dirClass(summary.benchmark_return_pct)}>{fmtPct(summary.benchmark_return_pct)}</b></span>}
              {reference && summary.reference_difference_pp != null ? (
                <span>与参照相差 <b className={dirClass(summary.reference_difference_pp)}>{fmtSignedNum(summary.reference_difference_pp)}个百分点</b></span>
              ) : summary.excess_return_pp != null ? (
                <span>超额 <b className={dirClass(summary.excess_return_pp)}>{fmtSignedNum(summary.excess_return_pp)}个百分点</b></span>
              ) : null}
            </div>
          ) : null}
          {summary && !summary.period_complete ? (
            <p className="navchart-note">
              {payload.benchmark ? '历史不足，按可用共同区间展示' : '历史不足，按可用区间展示'}
            </p>
          ) : null}

          {showTable ? <NavTable navOnly={navOnly && !rawList} navRows={navRows} rows={rows} onMore={handleMore} /> : null}
        </>
      )}
    </div>
  )
}

// 历史净值表抽成 memo 子组件:只依赖 navRows/rows,与 hover 无关。父组件每次 hover
// 重渲染时,这里 props 引用不变(navRows memo 化、onMore 用 useCallback)→ memo 跳过,
// 表格不重算不重排(#5)。
const NavTable = memo(function NavTable({ navOnly, navRows, rows, onMore }: {
  navOnly: boolean
  navRows: { date: string; nav: number; chg: number | null }[]
  rows: number
  onMore: () => void
}) {
  return (
    <>
      <table className="cand-table navtable">
        <thead><tr><th>日期</th><th>净值</th>{!navOnly && <th>日收益</th>}</tr></thead>
        <tbody>
          {navRows.slice(0, rows).map((r) => (
            <tr key={r.date}>
              <td>{r.date}</td>
              <td>{fmtNav(r.nav)}</td>
              {!navOnly && <td className={dirClass(r.chg)}>{r.chg == null ? '—' : fmtPct(r.chg)}</td>}
            </tr>
          ))}
        </tbody>
      </table>
      {rows < navRows.length ? (
        <button className="navtable-more" onClick={onMore}>加载更多历史净值</button>
      ) : null}
    </>
  )
})

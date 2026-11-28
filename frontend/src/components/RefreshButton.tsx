import { useEffect, useRef, useState } from 'react'
import type { PageRefreshLayer } from '../api/types'

// v1.6.13:刷新按钮 = 动作入口 + 倒计时进度环 + 可见状态文字。
// v1.6.45:移入顶栏(主题切换左侧),自动刷新间隔改「盘中 5s / 盘后 5m」自动定(不再可选)。
//   5s 高频轮询下,若每次后台 tick 都走 spin/disabled/「已更新」,顶栏会常态闪烁 ——
//   瞬态反馈(刷新中 / 已更新)只对**手动点击**展示;后台自动刷新静默,只动进度环与时间戳。
//   「缓存」不再单列文字(5s 轮询与后端 5s TTL 交错,文字会高频跳变),收进状态点 + tooltip。
//   失败是持久态(下次成功才消),自动/手动都显示。
// v1.12.21(D11):手动请求落在后台重算中(拿到的是重算中的旧快照)时,先显示「后台更新中」,等本轮重算发布
//   (后续轮询拿到 fresh)再补「已更新 / 数据未变」;挂起期间失败只留「失败」,超过 60s 未发布不补结论。
// 状态文字悬浮在按钮左侧、不占布局(funds-table.css .fc-refresh-status):按钮固定紧贴主题切换 / 用户菜单,
//   文字出现与消失都不推挤顶栏;手机(compact)只给结论短文案,不再隐藏。
interface Props {
  loading: boolean
  cached: boolean
  elapsed: number | null
  lastFetched: Date | null
  /** v1.15.3:完整重建最近一次成功的时间;重建失败时与行情时间分开写进提示。 */
  rebuiltAt?: Date | null
  dataVersion?: string | null
  error: string | null
  refreshState?: 'fresh' | 'refreshing' | 'error' | null
  /** 最近一次 200 整页的发布层；只挂到根元素 data-refresh-layer 供 e2e / DevTools 观察，不改文案与样式。 */
  refreshLayer?: PageRefreshLayer | null
  refreshSec: number
  nextRefreshAt: number | null
  onReload: () => void
  /** ≤640px 顶栏:结果只给结论(已更新 / 数据未变)、不带时间戳 —— 文字悬浮在按钮左侧,空间有限。 */
  compact?: boolean
}

function fmtHMS(d: Date | null): string {
  if (!d) return ''
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`
}

function fmtInterval(sec: number): string {
  return sec >= 60 ? `${Math.round(sec / 60)}分钟` : `${sec}秒`
}

const RING_R = 16
const RING_C = 2 * Math.PI * RING_R
// v1.12.21(D11):手动请求落在后台重算中时,结论最多挂起这么久;超时不补结论,免得很久以后冒出一句「已更新」。
const AWAIT_FRESH_MS = 60_000

export default function RefreshButton(p: Props) {
  const [now, setNow] = useState(() => Date.now())
  // v1.6.45:手动点击跟踪 —— 瞬态反馈(刷新中/已更新)只给手动刷新,后台 tick 静默
  const [manualBusy, setManualBusy] = useState(false)
  const [justUpdated, setJustUpdated] = useState(false)
  const [unchanged, setUnchanged] = useState(false)
  // v1.12.21(D11):手动请求返回时后台仍在重算(refreshState=refreshing)→ 结论挂起,等本轮发布再补
  const [awaitingFresh, setAwaitingFresh] = useState(false)
  const [visible, setVisible] = useState(() => !document.hidden)
  const clickedVersion = useRef<string | null>(null)

  // 手动请求结束(loading 抬起后落下)→ 成功短暂「已更新」;失败由持久 error 态接管。
  // armedRef:点击与父层 setLoading(true) 之间有一拍间隙,必须先观察到 loading=true
  // 再认"完成",否则点击当拍就误判结束、假报「已更新」。
  // 3s 计时器放 ref、不走本 effect 的 cleanup —— setManualBusy(false) 本身就触发
  // effect 重跑,若返回 cleanup 会把刚设的计时器立刻清掉(「已更新」永不消失)。
  const armedRef = useRef(false)
  const okTimerRef = useRef<number | undefined>(undefined)
  const awaitTimerRef = useRef<number | undefined>(undefined)
  useEffect(() => {
    if (!manualBusy) return
    if (p.loading) { armedRef.current = true; return }
    if (!armedRef.current) return
    armedRef.current = false
    setManualBusy(false)
    if (p.error || p.refreshState === 'error') return
    if (p.refreshState === 'refreshing') {
      // D11:本次手动请求拿到的是重算中的旧快照 —— 先显示「后台更新中」,结论等本轮发布(下方 effect)
      setAwaitingFresh(true)
      window.clearTimeout(awaitTimerRef.current)
      awaitTimerRef.current = window.setTimeout(() => setAwaitingFresh(false), AWAIT_FRESH_MS)
      return
    }
    setUnchanged(clickedVersion.current === (p.dataVersion ?? null))
    setJustUpdated(true)
    window.clearTimeout(okTimerRef.current)
    okTimerRef.current = window.setTimeout(() => setJustUpdated(false), 3000)
  }, [manualBusy, p.loading, p.error, p.refreshState, p.dataVersion])
  // D11:挂起期间后台轮询拿到 fresh(本轮重算已发布)→ 补结论;期间失败只留「失败」,不再补。
  // 版本口径同手动直达:与点击当拍的 dataVersion 比,重算发布了新结果即「已更新」。
  useEffect(() => {
    if (!awaitingFresh) return
    if (p.error || p.refreshState === 'error') {
      setAwaitingFresh(false)
      window.clearTimeout(awaitTimerRef.current)
      return
    }
    if (p.loading || p.refreshState === 'refreshing') return
    setAwaitingFresh(false)
    window.clearTimeout(awaitTimerRef.current)
    setUnchanged(clickedVersion.current === (p.dataVersion ?? null))
    setJustUpdated(true)
    window.clearTimeout(okTimerRef.current)
    okTimerRef.current = window.setTimeout(() => setJustUpdated(false), 3000)
  }, [awaitingFresh, p.loading, p.error, p.refreshState, p.dataVersion])
  useEffect(() => () => { window.clearTimeout(okTimerRef.current); window.clearTimeout(awaitTimerRef.current) }, [])

  // 进度环:非手动刷新中、非 error 时画(自动刷新常开,环 = "在自动刷新"的常驻提示)
  const spinning = manualBusy && p.loading
  const showRing = visible && p.nextRefreshAt != null && !spinning && !p.error
  useEffect(() => {
    const update = () => { setVisible(!document.hidden); if (!document.hidden) setNow(Date.now()) }
    document.addEventListener('visibilitychange', update)
    return () => document.removeEventListener('visibilitychange', update)
  }, [])
  useEffect(() => {
    if (!showRing) return
    const id = window.setInterval(() => setNow(Date.now()), 250)
    return () => window.clearInterval(id)
  }, [showRing, p.nextRefreshAt])

  const remainMs = showRing && p.nextRefreshAt != null ? Math.max(0, p.nextRefreshAt - now) : 0
  const fraction = showRing ? Math.min(1, remainMs / (p.refreshSec * 1000)) : 0
  const secsLeft = Math.ceil(remainMs / 1000)

  let statusText = ''
  let statusClass = ''
  if (p.error) { statusText = '失败'; statusClass = 'is-error' }
  else if (p.refreshState === 'error') { statusText = '失败'; statusClass = 'is-error' }
  else if (p.refreshState === 'refreshing') { statusText = '后台更新中'; statusClass = 'is-loading' }
  else if (spinning) { statusText = '刷新中'; statusClass = 'is-loading' }
  else if (justUpdated) {
    const verdict = unchanged ? '数据未变' : '已更新'
    statusText = p.compact ? verdict : `${verdict} · 截至 ${fmtHMS(p.lastFetched)}`
    statusClass = 'is-ok'
  }

  const autoLabel = `自动 ${fmtInterval(p.refreshSec)}`
  const title = p.error
    ? `刷新失败 · ${p.error}`
    : spinning
      ? '刷新中…'
      : `刷新${p.refreshState === 'refreshing' ? ' · 后台更新中' : p.refreshState === 'error' ? ` · 完整重建失败，展示上次数据${p.rebuiltAt ? `(上次完整重建 ${fmtHMS(p.rebuiltAt)}，行情另行更新)` : ''}` : ''} · ${p.cached ? '缓存' : '实时'}数据${p.elapsed != null ? ` · ${p.elapsed}ms` : ''}${p.lastFetched ? ` · 页面数据截至 ${fmtHMS(p.lastFetched)}` : ''} · ${autoLabel}${showRing ? ` · 下次 ${secsLeft}s` : ''}`

  return (
    <div className="fc-refresh-wrap" data-refresh-layer={p.refreshLayer ?? undefined}>
      <button
        className={`icon-btn fc-refresh${spinning ? ' is-loading' : ''}${p.error ? ' is-error' : ''}`}
        onClick={() => {
          clickedVersion.current = p.dataVersion ?? null
          setJustUpdated(false)
          setAwaitingFresh(false)
          window.clearTimeout(awaitTimerRef.current)
          setManualBusy(true)
          p.onReload()
        }}
        disabled={spinning}
        title={title}
        aria-label={spinning ? '刷新中' : p.error ? '刷新失败,点击重试' : `刷新${p.lastFetched ? ` · 页面数据截至 ${fmtHMS(p.lastFetched)}` : ''}`}
        aria-busy={spinning}
      >
        {showRing ? (
          <svg className="fc-refresh-ring" viewBox="0 0 36 36" aria-hidden>
            <circle className="fc-refresh-ring-track" cx="18" cy="18" r={RING_R} />
            <circle
              className="fc-refresh-ring-arc"
              cx="18" cy="18" r={RING_R}
              style={{ strokeDasharray: RING_C, strokeDashoffset: RING_C * (1 - fraction) }}
            />
          </svg>
        ) : null}
        <span className="fc-refresh-arrow" aria-hidden>↻</span>
        <span className={`live-dot ${p.cached ? 'is-cache' : 'is-live'}`} aria-hidden />
      </button>
      <span className={`fc-refresh-status ${statusClass}`} aria-live="polite">{statusText}</span>
    </div>
  )
}

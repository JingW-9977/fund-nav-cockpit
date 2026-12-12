import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import type { MarketTimes } from '../api/types'
import { dirClass, fmtMD, fmtPct, fmtQuote, fmtSignedNum } from '../format'
import { Icon } from './icons'
import { isTickTrading, useMarketIndexPrefs, type MarketKey, type TickerIndex } from '../pages/funds/useMarketIndexPrefs'
import MarketIndexSettingsDrawer from './MarketIndexSettingsDrawer'

// 市场指数条(借鉴 real-time-fund,原创实现)。
// codex P0 #2:桌面「一行连续横向滚动」展示全部选中指数,每只带交易中/休市状态点;右侧 ⚙ 设置。
//   中式红涨绿跌:价格/涨跌额/涨跌幅同向 dirClass。marquee 走 CSS transform(轨道渲染两份 →
//   translateX(-50%) 无缝循环;hover/focus 由 CSS 暂停。减少动态效果通过媒体查询 Hook
//   切换为单份静态轨道并保留键盘横滚,样式见 funds-summary.css。
// v1.6.40 #6:① 删行情条自带刷新按钮 —— 行情来自 /api/dashboard,与主刷新(RefreshButton)
//   是同一个 reload(),重复;主刷新已够。② 移动端只显示第一个相关指数且静态不滚(单条滚动观感差),
//   看全部去 ⚙ 设置抽屉。
// v1.6.45:① 修状态点契约 bug —— 后端 status 是中文「交易中/午休/已休市」,此前判 `=== 'open'`
//   恒 false(点恒灭),收口到 isSlotTrading/isTickTrading。② marquee 只滚交易中市场的指数;
//   全部休市时退化为静态展示全部选中(不滚动),休市指数仍可去 ⚙ 抽屉看。

// v1.12.22:行情条整体重做为「按市场分组」—— 每个市场一组，交易状态与报价日期各写一次，组内放指数简称与
//   涨跌幅(v1.13.3 起按设计稿常显点位与涨跌三角，点位按报价原精度；涨跌点数在悬停提示里)。不再跑马灯:一行放不下时横向滑动(键盘可横滚)、
//   不换行，行情条高度恒定，导航与正文不位移。交易中的市场排前面，组内按勾选顺序。
const SHORT_NAMES: Record<string, string> = {
  上证指数: '上证', 深证成指: '深成', 创业板指: '创业板', 恒生指数: '恒生', 纳斯达克: '纳指', 标普500: '标普',
}
/** 涨跌额 = 现价 - 昨收。后端只给现价与舍入到 2 位的涨跌幅，昨收 = 现价 / (1 + pct/100) 反推，所以只是约数：
 *  悬停里写「约」、保留 2 位，不按报价精度显示到第 3 位，免得把近似值写成精确值(v1.13.3 Review final R2 P2)。 */
function changeAmt(price: number, pct: number): number {
  if (!Number.isFinite(price) || !Number.isFinite(pct) || pct === -100) return 0
  return price - price / (1 + pct / 100)
}

export function shortIndexName(name: string): string {
  return SHORT_NAMES[name] ?? name
}

function ymdDigits(raw: string | null | undefined): string | null {
  const m = raw ? String(raw).match(/^(\d{4})-?(\d{2})-?(\d{2})/) : null
  return m ? `${m[1]}${m[2]}${m[3]}` : null
}

function localTodayDigits(now: Date): string {
  return `${now.getFullYear()}${String(now.getMonth() + 1).padStart(2, '0')}${String(now.getDate()).padStart(2, '0')}`
}

export interface MarketGroupItem {
  ix: TickerIndex
  /** 组内各指数报价日不一致时，这只指数自己的报价日(不是今天才给)；一致时恒为 null。 */
  date: string | null
  dateMissing?: boolean
}

export interface MarketGroup {
  key: MarketKey
  label: string
  trading: boolean
  statusText: string
  /** 组内各指数报价日一致且不是今天时的共同报价日；不一致时为 null，改由各指数自己标出，不让旧报价被掩盖。 */
  date: string | null
  /** 整组都没有报价日期（黄金行情本身不带日期，不算）：在组名旁标一次，不把它当作今天的报价。 */
  dateMissing?: boolean
  items: MarketGroupItem[]
}

/** 按市场分组:组序 = 交易中优先，其次按组内首只指数在勾选顺序里的位置。 */
export function groupIndices(items: TickerIndex[], marketTimes: MarketTimes, now: Date = new Date()): MarketGroup[] {
  const groups = new Map<MarketKey, { key: MarketKey; label: string; trading: boolean; statusText: string; items: TickerIndex[]; first: number }>()
  items.forEach((ix, index) => {
    let group = groups.get(ix.marketKey)
    if (!group) {
      const trading = isTickTrading(marketTimes, ix.marketKey)
      const slotStatus = marketTimes[ix.marketKey]?.status
      group = {
        key: ix.marketKey, label: ix.marketLabel, trading,
        statusText: trading ? '交易中' : slotStatus === '午休' ? '午休' : '休市',
        items: [], first: index,
      }
      groups.set(ix.marketKey, group)
    }
    group.items.push(ix)
  })
  const today = localTodayDigits(now)
  const ordered = [...groups.values()].sort((a, b) => Number(b.trading) - Number(a.trading) || a.first - b.first)
  return ordered.map(({ first: _first, items, ...group }) => {
    const dates = items.map((ix) => ymdDigits(ix.date))
    const distinct = new Set(dates)
    if (distinct.size <= 1) {
      const only = dates[0]
      return {
        ...group, date: only && only !== today ? only : null, dateMissing: only === null && group.key !== 'gold',
        items: items.map((ix) => ({ ix, date: null })),
      }
    }
    return {
      ...group, date: null,
      items: items.map((ix, i) => ({ ix, date: dates[i] !== today ? dates[i] : null, dateMissing: dates[i] === null })),
    }
  })
}

function fmtHMS(d: Date): string {
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`
}
function fmtMDHMS(d: Date): string {
  return `${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')} ${fmtHMS(d)}`
}
// v1.12.22:当天只给时分秒，跨日才带月日 —— 「行情 10-13 · 截至 10-13 13:45:49」日期重复两遍。
function fmtAsOf(d: Date, now: Date = new Date()): string {
  const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate()
  return sameDay ? fmtHMS(d) : fmtMDHMS(d)
}

/** 文字按实际排版超出可见宽度即算被截断，不足 1 像素的超出也算（这时已显示省略号）。 */
function isTruncated(el: HTMLElement): boolean {
  if (getComputedStyle(el).display === 'none') return false
  if (el.scrollWidth > el.clientWidth) return true
  const range = document.createRange()
  range.selectNodeContents(el)
  if (typeof range.getBoundingClientRect !== 'function') return false
  return range.getBoundingClientRect().width - el.getBoundingClientRect().width > 0.01
}

/** 展开后各段仍排在同一行、也没有自己折行：窗口已经放得下（如转成横屏），可以收起。 */
function fitsOnOneLine(meta: HTMLElement): boolean {
  const boxes = Array.from(meta.children)
    .filter((el): el is HTMLElement => el instanceof HTMLElement && !el.classList.contains('mkt-meta-toggle')
      && getComputedStyle(el).display !== 'none')
    .map((el) => el.getBoundingClientRect())
  // 没有排版信息（如测试环境）时不判断，保持展开。
  if (boxes.length === 0 || boxes.some((box) => box.height === 0)) return false
  const line = Math.min(...boxes.map((box) => box.height))
  return boxes.every((box) => Math.abs(box.top - boxes[0].top) < line / 2 && box.height < line * 1.5)
}

/** 箭头只在对应一侧还有内容时出现，覆盖在边缘，不挤压行情或改变首屏高度。 */
function MarketScroller({ children, groupKeys }: { children: ReactNode; groupKeys: string }) {
  const ref = useRef<HTMLDivElement>(null)
  const [edges, setEdges] = useState({ left: false, right: false })
  // 同组报价变化由尺寸监听处理，只有分组节点变化才重新订阅。
  useLayoutEffect(() => {
    const el = ref.current
    if (!el) return
    const update = () => {
      const left = el.scrollLeft > 1
      const right = el.scrollWidth - el.clientWidth - el.scrollLeft > 1
      setEdges((prev) => prev.left === left && prev.right === right ? prev : { left, right })
    }
    update()
    el.addEventListener('scroll', update, { passive: true })
    const observer = typeof ResizeObserver !== 'undefined' ? new ResizeObserver(update) : null
    observer?.observe(el)
    for (const group of el.children) observer?.observe(group)
    return () => {
      el.removeEventListener('scroll', update)
      observer?.disconnect()
    }
  }, [groupKeys])

  // 键盘直接用方向键横滚，触屏可滑动，边缘按钮只补鼠标入口。
  const slide = (direction: number) => {
    const el = ref.current
    if (el) el.scrollBy({ left: direction * Math.max(1, el.clientWidth - 64) })
  }
  return (
    <div className="mkt-viewport">
      <div ref={ref} className="mkt-groups" role="region" tabIndex={0} aria-label="市场行情，可横向滚动">
        {children}
      </div>
      {edges.left && <button type="button" tabIndex={-1} className="mkt-scroll is-left" aria-label="向左查看行情" onClick={() => slide(-1)}>‹</button>}
      {edges.right && <button type="button" tabIndex={-1} className="mkt-scroll is-right" aria-label="向右查看行情" onClick={() => slide(1)}>›</button>}
    </div>
  )
}

interface Props {
  marketTimes?: MarketTimes | null
  relevantMarkets?: MarketKey[]
  lastFetched?: Date | null
  /** v1.12.22:行情异常(覆盖不完整 / 交易时段延迟)的简短提示,放在「截至」之前;常规刷新态不进这里。 */
  alert?: { text: string; title: string } | null
}

export default function MarketIndexBar({ marketTimes, relevantMarkets, lastFetched = null, alert = null }: Props) {
  const prefs = useMarketIndexPrefs(marketTimes, relevantMarkets)
  const [drawerOpen, setDrawerOpen] = useState(false)
  // 窄屏截断的提示点按后在原地展开；记下展开时的提示内容，内容变化或提示消失即收起。
  const [hintsOpenFor, setHintsOpenFor] = useState<string | null>(null)
  // 只有提示真被截断时才放「展开」按钮；窗口宽、放得下时不放。
  const [hintsTruncated, setHintsTruncated] = useState(false)
  const metaRef = useRef<HTMLSpanElement>(null)

  const visible = Boolean(marketTimes) && prefs.ordered.length > 0
  const groups = visible && marketTimes ? groupIndices(prefs.tickerItems, marketTimes) : []
  const undated = groups.filter((group) => group.dateMissing).map((group) => group.label)
  const undatedNote = undated.length ? `${undated.join('、')}日期未提供` : ''
  const hintsKey = visible && (alert || undatedNote) ? `${alert?.text ?? ''}|${undatedNote}` : null
  // 提示消失后再出现时不沿用上次的展开状态。
  if (hintsOpenFor !== null && hintsOpenFor !== hintsKey) setHintsOpenFor(null)
  const hintsOpen = hintsKey !== null && hintsOpenFor === hintsKey
  const updatedText = lastFetched ? fmtAsOf(lastFetched) : ''

  useLayoutEffect(() => {
    const meta = metaRef.current
    if (!meta || !hintsKey) { setHintsTruncated(false); return }
    const check = () => {
      if (hintsOpen) {
        if (fitsOnOneLine(meta)) {
          setHintsTruncated(false)
          setHintsOpenFor(null)
        }
        return
      }
      setHintsTruncated(Array.from(meta.querySelectorAll<HTMLElement>('.mkt-alert, .mkt-date-missing')).some(isTruncated))
    }
    check()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(check)
    observer.observe(meta)
    return () => observer.disconnect()
  }, [hintsKey, hintsOpen, updatedText])

  if (!visible || !marketTimes) return null

  return (
    <div className="mkt-bar">
      <MarketScroller groupKeys={groups.map((group) => group.key).join(',')}>
        {groups.map((group) => (
          <div key={group.key} className={`mkt-group${group.trading ? ' is-live' : ''}`}>
            <span className="mkt-group-head">
              <span className="mkt-group-label">{group.label}</span>
              <span className={`mkt-group-dot${group.trading ? ' live' : ''}`} aria-hidden="true" />
              {/* 手机窄屏只留状态点：状态文字在样式里视觉隐藏，读屏照常朗读。 */}
              <span className="mkt-group-status">{group.statusText}</span>
              {group.date ? <span className="mkt-group-date">{fmtMD(group.date)}</span> : null}
              {group.dateMissing ? <span className="mkt-group-date is-missing">日期未提供</span> : null}
            </span>
            {group.items.map(({ ix, date, dateMissing }) => {
              const dateLabel = dateMissing ? '日期未提供' : date ? fmtMD(date) : ''
              const quoteDate = dateMissing || group.dateMissing ? '，报价日期未提供' : date ? `，报价日 ${dateLabel}` : ''
              return (
                <span key={ix.name} className="mkt-item"
                  title={`${ix.name} ${fmtQuote(ix.price)}（约 ${fmtSignedNum(changeAmt(ix.price, ix.change_pct))}，${fmtPct(ix.change_pct)}）${quoteDate}`}
                  aria-label={`${ix.name} ${fmtQuote(ix.price)}，${fmtPct(ix.change_pct)}${quoteDate}`}>
                  <span className="mkt-item-quote" aria-hidden="true">
                    <span className="mkt-item-name">{shortIndexName(ix.name)}</span>
                    <span className={`mkt-item-price ${dirClass(ix.change_pct)}`}>{fmtQuote(ix.price)}</span>
                  </span>
                  {dateLabel && <span className="mkt-item-date" aria-hidden="true">{dateLabel}</span>}
                  <span className={`mkt-item-chg ${dirClass(ix.change_pct)}`} aria-hidden="true">{fmtPct(ix.change_pct)}</span>
                  {ix.change_pct !== 0 ? (
                    <span className={`mkt-item-arrow ${dirClass(ix.change_pct)}`} aria-hidden="true">{ix.change_pct > 0 ? '▲' : '▼'}</span>
                  ) : null}
                </span>
              )
            })}
          </div>
        ))}
      </MarketScroller>
      <div className="mkt-ctrl">
        {alert || lastFetched || undatedNote ? (
          <span ref={metaRef} className={`mkt-meta${hintsOpen ? ' is-open' : ''}`}>
            {alert ? <span className="mkt-alert" role="status" title={alert.title}>{alert.text}</span> : null}
            {/* 手机上整组缺日期的提示放在这一行，不加宽指数那一行；桌面仍标在组名旁。 */}
            {undatedNote ? <span className="mkt-date-missing" title={undatedNote}>{undatedNote}</span> : null}
            {lastFetched ? (
              <span className="mkt-updated" title={`页面数据计算时间 ${fmtMDHMS(lastFetched)}；各市场报价日见分组`}>
                截至 {updatedText}
              </span>
            ) : null}
            {/* 手机没有悬停：提示被截断时在这一行上盖一层透明按钮，点按展开或收起全文。 */}
            {hintsKey && (hintsTruncated || hintsOpen) ? (
              <button type="button" className="mkt-meta-toggle" aria-expanded={hintsOpen}
                aria-label={hintsOpen ? '收起行情提示' : '展开行情提示全文'}
                onClick={() => {
                  // 收起时先保留按钮（只有截断时才能展开），键盘焦点不会掉回正文；随后按实际排版复核。
                  if (hintsOpen) {
                    setHintsTruncated(true)
                    setHintsOpenFor(null)
                  } else setHintsOpenFor(hintsKey)
                }} />
            ) : null}
          </span>
        ) : null}
        {/* v1.6.40 #6:删行情条自带刷新按钮(与工具栏主刷新重复) */}
        <button className="mkt-cfg-btn" onClick={() => setDrawerOpen(true)} title="指数设置" aria-label="指数设置"><Icon name="gear" /></button>
      </div>

      {/* 抽屉 portal 到 body:.mkt-bar 有 backdrop-filter,会成为 fixed 后代的包含块,
          不 portal 的话 position:fixed 抽屉会被限制在市场条内。 */}
      {drawerOpen ? createPortal(
        <MarketIndexSettingsDrawer
          ordered={prefs.ordered}
          selected={prefs.selected}
          previewNames={groups.flatMap((group) => group.items.map(({ ix }) => ix.name))}
          onToggle={prefs.toggleTicker}
          onMove={prefs.moveIndex}
          onReset={prefs.resetPrefs}
          onClose={() => setDrawerOpen(false)}
        />,
        document.body,
      ) : null}
    </div>
  )
}

import { useEffect, useRef, useState } from 'react'
import type { CostReview, Position, ValuationFund } from '../api/types'
import NavChart from './NavChart'
import HoldingsPanel from './HoldingsPanel'
import MutualFacts from './detail-drawer/MutualFacts'
import EstimateDecisionSection from './detail-drawer/EstimateDecisionSection'
import DailyPnlPanel from './detail-drawer/DailyPnlPanel'
import DrawerActions from './detail-drawer/DrawerActions'
import HistoryList from './detail-drawer/HistoryList'
import ErrorBoundary from './ErrorBoundary'
import { useDialogA11y, useEscapeStack, useBodyScrollLock } from './useDialog'
import { dirClass, fmtNav, fmtPct, isDailyExcluded, isMutualFund, MUTUAL_GAP_TEXT, mutualGap, mutualRateMissing, quotePresentation, srcShort, toNum } from '../format'
import { isModelLowConfidence } from '../pages/funds/rowStatus'
import { displayDailyPnl, officialNavOf } from '../pages/funds/utils'

type DrawerTab = 'chart' | 'hold' | 'mine'
type DetailSection = 'estimate' | 'history'
/** 'auto' = 详情入口缺省:按是否持仓决定默认 tab(持仓→mine、自选→chart)。
 *  卡片「走势」入口显式传 'chart'、「重仓」传 'hold',即便持仓也直达对应 tab(不被 auto 改写)。 */
type InitialTab = DrawerTab | 'auto'

interface Props {
  fund: ValuationFund | null
  position?: Position | null
  costReview?: CostReview | null
  /** v1.15.3:删除确认里的在途提示(没有在途为 null)。 */
  pendingDeleteNote?: string | null
  holdingUnavailable?: boolean
  onRetry?: () => void
  onClose: () => void
  /** v1.6.18 #10:买/卖/调整/编辑后通知父组件原地刷新(抽屉保持打开)。 */
  onChanged?: () => void
  /** v1.6.18 #10:删除成功后通知父组件关闭抽屉(基金已不存在)。 */
  onDeleted?: () => void
  /** v1.6.6:主刷新版本号(lastFetched.getTime()),透传到 FundErrorHistory 触发 hook 缓存失效。 */
  refreshVersion?: number
  fundsRevision?: string | null
  /** v1.6.12 P2:初始 tab。'mine'=今日收益小标签;'chart'=卡片「走势」;'hold'=卡片「重仓」;
   *  'auto'=详情入口(按持仓决定)。后续 prop 变化会切到新 tab(已开 drawer 再点 tag 跳我的收益)。 */
  initialTab?: InitialTab
  /** v1.8.12 #10:既有分组名(→ DrawerActions → FundMetaModal datalist 建议,防手打错字裂组)。 */
  groups?: string[]
  /** 组合 summary.booked_date(行级 booked_daily_pnl 所属入账日)→ 我的收益「入账」行标签。 */
  bookedDate?: string | null
}

/** 右侧详情抽屉：我的收益、历史走势、前十重仓，以及误差和交易记录。
 *  v1.6.8 P1-4:从 541 行薄到 ~80 行 —— 子组件全部在 ./detail-drawer/ 目录,
 *  本组件负责抽屉结构、报价、标签切换，以及误差和交易记录入口，
 *  其它内容委托给 EstimateDecisionSection / DailyPnlPanel / DrawerActions / FundErrorHistory。 */
export default function DetailDrawer({ fund, position, holdingUnavailable, onRetry, costReview, pendingDeleteNote = null, onClose, onChanged, onDeleted, refreshVersion = 0, fundsRevision = null, initialTab = 'auto', groups, bookedDate }: Props) {
  // v1.6.14 P0 #5 / codex P0 #1:默认 tab 持仓→「我的收益」、自选→「业绩走势」= 'auto'(详情入口缺省)。
  //   卡片「走势」显式传 'chart' → 即便持仓也直达业绩走势(不被 auto 改写);「重仓」传 'hold' 同理。
  const mutual = !!fund && isMutualFund(fund.code)
  // 只有单位净值、或参照指数尚未核实的互认份额没有盘中估值；其余互认份额的估值与误差和普通基金同样展示。
  const unestimated = !!fund && isDailyExcluded(fund)
  const preferredTab = initialTab
  const [dtab, setDtab] = useState<DrawerTab>(() => (preferredTab === 'auto' ? (position ? 'mine' : 'chart') : preferredTab))
  // v1.6.37-C4:lazy mount + 保留 —— 已点过的 tab 不 unmount,只 display 切换,
  // 切回 instant 不闪。原方案每次切 tab 都 unmount/remount,NavChart useEffect 入口
  // setPayload(null) 把图清掉再发请求,用户体感「业绩走势」每次点都闪一下。
  const [mountedTabs, setMountedTabs] = useState<Set<DrawerTab>>(() => new Set([dtab]))
  // 误差与交易记录一次只展开一项，缩短移动端页面。
  const [openSection, setOpenSection] = useState<DetailSection | null>(null)
  const [historyMounted, setHistoryMounted] = useState(false)
  const toggleSection = (section: DetailSection) => (event: React.SyntheticEvent<HTMLDetailsElement>) => {
    const isOpen = event.currentTarget.open
    if (isOpen && section === 'history') setHistoryMounted(true)
    setOpenSection((current) => (isOpen ? section : current === section ? null : current))
  }
  useEffect(() => {
    setMountedTabs((prev) => prev.has(dtab) ? prev : new Set([...prev, dtab]))
  }, [dtab])
  // 仅在 initialTab *相对上次变化*(已开抽屉 → 点收益 tag 跳"我的收益")时切 tab。
  // 比较 prev≠cur(而非"首挂载标志")—— StrictMode 下 effect 会双跑,标志法第二跑会把
  // 上面算出的默认 tab 覆盖回去;prev≠cur 是幂等的,双跑不误伤。
  const prevInitial = useRef(initialTab)
  useEffect(() => {
    if (prevInitial.current !== initialTab) {
      prevInitial.current = initialTab
      setDtab(preferredTab === 'auto' ? (position ? 'mine' : 'chart') : preferredTab)
    }
  }, [initialTab, position, preferredTab])
  // v1.6.17:与 Modal 对齐 —— Esc 关闭 + focus trap + 关闭后 restore 焦点。
  // 此前最高频浮层(详情抽屉)独缺这套(只有点 scrim / × 能关),与 Modal /
  // MarketIndexSettingsDrawer 不一致。useDialog 基建已就绪。
  // v1.6.37-C5 codex P2:HistoryList 不能只依赖父组件抬升的 refreshVersion,
  // 因为 refreshVersion = lastFetched.getTime()(Funds.tsx:93)— DrawerActions
  // 买/卖完成调 onChanged → 父 reload(),但 reload 中 /api/dashboard 若失败,
  // lastFetched 不更新,refreshVersion 不抬升 → HistoryList 不刷新,显示交易前数据。
  // historyVersion 是本组件内的 mutation-specific 信号,不依赖任何外部 fetch 结果。
  const [historyVersion, setHistoryVersion] = useState(0)
  const handleChanged = () => {
    setHistoryVersion((v) => v + 1)
    onChanged?.()
  }

  const drawerRef = useRef<HTMLElement>(null)
  const estimateRef = useRef<HTMLDetailsElement>(null)
  const historyRef = useRef<HTMLDetailsElement>(null)
  // 份额资料可同时展开。只定位本次切换的栏目，避免把正文滚出视野。
  useEffect(() => {
    if (!openSection) return
    const section = openSection === 'estimate' ? estimateRef.current : historyRef.current
    if (section?.open) section.scrollIntoView?.({ block: 'start' })
  }, [openSection])
  useEscapeStack(onClose)
  useBodyScrollLock()
  const { onKeyDown } = useDialogA11y(drawerRef)
  if (!fund) return null

  const quote = quotePresentation(fund)
  const source = quote.official ? '' : srcShort(fund.est_source)
  const lowConfidence = isModelLowConfidence(fund)
  const navAvailable = toNum(fund.est_nav) !== null
  // 互认份额缺官方涨跌幅或不出估值的原因：分红待核 / 证据不足 / 只有单位净值 / 参照指数待核。
  const gap = mutualGap(fund)
  const gapText = gap ? MUTUAL_GAP_TEXT[gap] : null
  // 入账日预览和历史回显展示的是净值日，不占用行情估值时间的位置。
  const visiblePnlTime = dtab === 'mine' && position && !position.booking_preview && !displayDailyPnl(position).echo
    ? position.estimated_daily_pnl_time : null

  return (
    <>
      <div className="drawer-scrim" onClick={onClose} />
      <aside ref={drawerRef} className="drawer fund-detail-drawer" role="dialog" aria-modal="true" aria-label="基金估值详情" onKeyDown={onKeyDown}>
        <header className="drawer-head">
          <div>
            <div className="drawer-name">{fund.name}</div>
            <div className="drawer-code">{fund.code}</div>
          </div>
          <button className="drawer-close" onClick={onClose} aria-label="关闭">×</button>
        </header>

        <div className="drawer-content">
        {holdingUnavailable ? (
          <div className="drawer-scroll">
            <p role="alert">持仓数据暂时无法获取，当前持仓状态未知。</p>
            <button type="button" className="btn" onClick={onRetry}>重新加载持仓</button>
          </div>
        ) : unestimated ? (
          <div className="drawer-hero">
            <div>
              <div className="hero-label">人民币单位净值 · {fund.actual?.date ?? '待公布'}</div>
              <div className="hero-rate">{fmtNav(fund.actual?.nav)}</div>
            </div>
            <div className="hero-meta">
              {gap === 'nav_only'
                ? '香港互认基金 · 目前只有单位净值，涨跌幅待核实'
                : mutualRateMissing(fund) && gapText
                ? <>香港互认基金 · {gapText.label}：{gapText.detail}{gap === 'dividend' || gap === 'coverage' ? ' · 参照指数待核实，暂无盘中估值' : ''}</>
                : <>香港互认基金 · 官方涨跌幅 <span className={dirClass(fund.est_rate)}>{fmtPct(fund.est_rate)}</span> · 参照指数待核实，暂无盘中估值</>}
            </div>
          </div>
        ) : (
        <div className="drawer-hero">
          <div>
            <div className="hero-label">{quote.rateLabel} · {quote.date}</div>
            <div className={`hero-rate ${dirClass(fund.est_rate)}`}>{fmtPct(fund.est_rate)}</div>
          </div>
          {navAvailable || source || lowConfidence ? (
            <div className="hero-meta">
              {navAvailable && <div>{quote.navLabel} <b>{fmtNav(fund.est_nav)}</b></div>}
              {source && <div>估值来源 · {source}</div>}
              {lowConfidence && <span className="tag tag-low" title={fund.model_confidence_reason ?? undefined}>模型低可信</span>}
            </div>
          ) : null}
          {gapText && (gap === 'dividend' || gap === 'coverage') ? (
            <div className="hero-meta">最新净值日 {fund.actual?.date ?? '未知'} · {gapText.label}：{gapText.detail}</div>
          ) : null}
        </div>

        )}
        {/* 刷新失败仅替换展示区，保留编辑草稿、已提交请求的回执及提示。 */}
        <DrawerActions unavailable={holdingUnavailable} onRetry={onRetry} costReview={costReview} code={fund.code} name={fund.name} position={position ?? null} pendingNote={pendingDeleteNote ?? null} currentAnchor={fund.anchor_code ?? ''} mutualProfile={fund.mutual_profile} onChanged={handleChanged} onDeleted={onDeleted} groups={groups} officialNav={officialNavOf(fund)} />

        {!holdingUnavailable ? (
        <div className="drawer-scroll">
        {mutual ? <MutualFacts fund={fund} /> : null}
        {costReview ? <div className="form-error" role="status">
          {costReview.deferred.length ? `定投记账待核对 · ${costReview.deferred.join('、')}。后续记账暂缓，不影响渠道扣款。` : null}
          {costReview.late.length ? `${costReview.late.join('、')} 的买入已入账。相关卖出收益和剩余持仓成本待核对，受影响的卖出已在交易记录里标出。` : null}
        </div> : null}
        {/* v1.6.14 P0 #5:可操作内容(我的收益/业绩/重仓 tabs)提到顶,误差与交易记录默认折叠,
            不再首屏压一大段候选源/误差(移动端尤其压迫)。 */}
        <div className="dt-tabs">
          <button className={dtab === 'mine' ? 'dt-tab on' : 'dt-tab'} aria-pressed={dtab === 'mine'} onClick={() => setDtab('mine')}>我的收益</button>
          <button className={dtab === 'chart' ? 'dt-tab on' : 'dt-tab'} aria-pressed={dtab === 'chart'} onClick={() => setDtab('chart')}>{mutual ? '净值走势' : '业绩走势'}</button>
          <button className={dtab === 'hold' ? 'dt-tab on' : 'dt-tab'} aria-pressed={dtab === 'hold'} onClick={() => setDtab('hold')}>前十重仓</button>
        </div>
        {/* v1.6.18:tab 面板包 ErrorBoundary —— NavChart / 重仓 / 收益任一渲染崩了只换
            该面板的降级 UI,不拖垮整页。ErrorBoundary 自带「重试」按钮(用户主动 reset)。
            v1.6.37-C4:不再用 key={dtab} 触发 unmount/remount —— 改 lazy mount + display
            切换(已点过的 tab 保留挂载),切回不闪。错误自动恢复语义换给 ErrorBoundary
            按钮 + 抽屉重开;闪是高频体感问题,优先治。 */}
        <div className="dt-panel">
          {mountedTabs.has('mine') ? (
            <div style={{ display: dtab === 'mine' ? undefined : 'none' }}>
              <ErrorBoundary label="详情内容">
                <DailyPnlPanel position={position ?? null} bookedDate={bookedDate} />
              </ErrorBoundary>
            </div>
          ) : null}
          {mountedTabs.has('chart') ? (
            <div style={{ display: dtab === 'chart' ? undefined : 'none' }}>
              <ErrorBoundary label="详情内容">
                <NavChart key={mutual ? historyVersion : 0} code={fund.code} showTable active={dtab === 'chart'} officialNavRevision={fund.actual ? [fund.actual.date, fund.actual.nav, fund.actual.rate, fund.actual.ljjz].join(':') : null} />
              </ErrorBoundary>
            </div>
          ) : null}
          {mountedTabs.has('hold') ? (
            <div style={{ display: dtab === 'hold' ? undefined : 'none' }}>
              <ErrorBoundary label="详情内容">
                <HoldingsPanel code={fund.code} active={dtab === 'hold'} />
              </ErrorBoundary>
            </div>
          ) : null}
        </div>

        {/* "估值误差"(误差概况 / 最近记录 / 风险提示)默认折叠 */}
        {!unestimated && <details ref={estimateRef} className="dt-explain" open={openSection === 'estimate'} onToggle={toggleSection('estimate')}>
          <summary className="dt-explain-sum">估值误差</summary>
          <ErrorBoundary label="估值误差">
            {openSection === 'estimate' ? <EstimateDecisionSection key={fund.code} fund={fund} refreshVersion={refreshVersion} visiblePnlTime={visiblePnlTime} /> : null}
          </ErrorBoundary>
        </details>}

        {/* v1.6.37:本基金交易流水(buy / sell / ⏳ 待结算赎回),默认折叠;
            首次展开才挂载，之后保留缓存；仅本基金交易变动触发重拉。 */}
        <details ref={historyRef} className="dt-explain" open={openSection === 'history'} onToggle={toggleSection('history')}>
          <summary className="dt-explain-sum">交易记录</summary>
          <ErrorBoundary label="交易记录">
            {historyMounted ? <HistoryList code={fund.code} hasHoldingDays={position?.holding_days != null} refreshVersion={historyVersion} fundsRevision={fundsRevision} active={openSection === 'history'} onChanged={handleChanged} /> : null}
          </ErrorBoundary>
        </details>

        </div>
        ) : null}
        </div>
      </aside>
    </>
  )
}

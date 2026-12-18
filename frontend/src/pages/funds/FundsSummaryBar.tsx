import { useId } from 'react'
import type { PortfolioSummary, Position } from '../../api/types'
import { isMutualFund, dirClass, fmtMoney, fmtPct, toNum } from '../../format'
import PortfolioReturnsChart from './summary/PortfolioReturnsChart'
import TodayFocus from './summary/TodayFocus'
import { holdingCoverage, pnlCoverageTitle, unpricedTitle } from './summary/computeGroupStat'
import { formatDateSpan, signed, summableHoldingPnl, summaryPnlAmount } from './utils'
import { deriveSummaryDailyPnl } from './summary/deriveSummaryDailyPnl'
import { deriveSummaryDataStatus } from './summary/summarySignals'
import type { FundsRow, WatchMeta } from './types'
import { maskMoney } from '../../components/MaskContext'
import InfoTip from '../../components/InfoTip'

interface Props {
  summary: PortfolioSummary
  pending?: boolean
  pendingError?: string | null
  rows: FundsRow[]
  posMap: Record<string, Position>
  watchMeta?: Record<string, WatchMeta>
  mask: boolean
  profitAmt: boolean
  cached: boolean
  elapsedMs: number | null
  lastFetched: Date | null    // v1.6.3:asset-side 刷新状态显示
  /** 收益走势图的数据版本，与 dashboard 刷新事实一致。 */
  refreshVersion?: number
  /** 今日预估卡的分市场行点击后跳到对应市场列表(传入市场 tab key)。 */
  onPickMarket?: (tab: string) => void
  /** 列表首屏减法:紧凑摘要(桌面单行、手机双行) —— 总资产 + 今日收益 + 风险/数据状态,
   *  点击整条跳汇总看完整卡;月度收益/走势线等只在完整形态(汇总页)。
   *  所有非汇总 tab 均传 true，桌面与移动端保持同一信息层级。 */
  compact?: boolean
  /** compact 条整条点击(跳汇总)。 */
  onCompactTap?: () => void
}

function fmtHMS(d: Date | null): string {
  if (!d) return ''
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}:${String(d.getSeconds()).padStart(2, '0')}`
}

/**
 * Demo2 首页将当日收益与官方账户分开；组合曲线仍使用原资金流调整口径。
 * 列表页保留精简摘要，月度收益直接在汇总页可达。
 */
export default function FundsSummaryBar(p: Props) {
  const mm = maskMoney(p.mask)
  const pendingSummaryId = useId()
  // 持有收益金额只从官方口径 total_rate × 可算收益的持仓成本 派生；首页固定双显，明细按 profitAmt 切换。
  const totalPnl = summaryPnlAmount(p.summary)
  const heldPositions = Object.values(p.posMap).filter((pos) => !pos.cleared_today)
  const assetDates = formatDateSpan(heldPositions.map((pos) => pos.official_nav_date))
  const mutualPending = new Set(heldPositions.filter((pos) => isMutualFund(pos.code) && summableHoldingPnl(pos) === null))
  const officialDateSpan = formatDateSpan(heldPositions.filter((pos) => !mutualPending.has(pos)).map((pos) => pos.official_nav_date))
  const officialDateHint = officialDateSpan ? `；官方净值日 ${officialDateSpan}` : ''
  // v1.12.16:后端汇总只合计持仓行。份额 > 0 却尚无官方净值的持仓(没有持仓行)不在总资产与持有收益里，
  // 持仓行算不出持有收益的也不计入；与汇总卡同一判据标「部分确认」，全部没有持仓行时总资产显示「—」。
  // 页面更新中(无 summary)不标。
  const coverage = p.pending ? null : holdingCoverage(p.posMap, p.watchMeta ?? {})
  const assetsUnknown = !!coverage && coverage.unpriced > 0 && coverage.priced === 0
  const totalMarketText = assetsUnknown ? '—' : mm(fmtMoney(p.summary.total_market))
  const totalPnlText = mm(totalPnl === null ? '—' : signed(totalPnl))
  const assetsNote = coverage && coverage.unpriced > 0 && !assetsUnknown ? (
    <span className="tag tag-pending asset-partial" title={unpricedTitle(coverage.unpriced, '总资产', false)}>部分确认</span>
  ) : null
  const assetsUnknownTitle = assetsUnknown && coverage ? unpricedTitle(coverage.unpriced, '总资产', true) : null
  const pnlNote = coverage && coverage.pnlMissing > 0 ? <>
    {mutualPending.size > 0 ? (
      <span className="tag tag-pending asset-partial" title="互认基金实收现金分红待核对，市值仍计入总资产">{mutualPending.size} 只分红待核对，未计入</span>
    ) : null}
    {coverage.pnlMissing > mutualPending.size && totalPnl !== null ? (
      <span className="tag tag-pending asset-partial" title={pnlCoverageTitle({ pnlAmt: totalPnl, pnlMissingCount: coverage.pnlMissing - mutualPending.size })}>部分确认</span>
    ) : null}
  </> : null

  // 「待更新」与工具栏同口径。留意项中的重叠部分明说，不能当作额外的基金相加。
  const dataStatus = deriveSummaryDataStatus(p.rows, p.posMap)
  const { lowConfidence, missing, waitingUpdate, total } = dataStatus
  // 尚无首个净值的持仓不在 posMap 内，和行情缺数、低可信不重叠。
  const unpriced = coverage?.unpriced ?? 0
  const unpricedText = unpriced ? `未计价${unpriced}只` : ''
  const needsAttentionN = lowConfidence + missing
  const overlap = needsAttentionN + waitingUpdate - total
  const waitingText = waitingUpdate ? `待更新${waitingUpdate}` : ''
  const attentionText = needsAttentionN
    ? `${overlap === needsAttentionN ? '其中' : ''}${missing ? '留意' : '低可信'}${needsAttentionN}` : ''
  const overlapText = overlap > 0 && overlap < needsAttentionN ? `重合${overlap}` : ''
  const dataStatusText = `持仓数据状态 · ${[waitingText, attentionText, overlapText, unpricedText].filter(Boolean).join(' · ') || '正常'}`
  const dataStatusTitle = total + unpriced === 0
    ? '全账户持仓数据状态 · 全部正常'
    : `全账户持仓中有状态的 ${total + unpriced} 只，等待官方更新 ${waitingUpdate} 只，缺数 ${missing} 只，模型低可信 ${lowConfidence} 只。`
      + (unpriced ? `其中 ${unpriced} 只尚无官方净值，未计价。` : '')
      + (overlap ? `需留意的基金中有 ${overlap} 只也在等待更新。` : '')
  const dataStatusTone = needsAttentionN + unpriced > 0 ? 'risk' : dataStatus.waitingUpdate > 0 ? 'waiting' : 'ok'


  // v1.6.39:pending 副标签 —— 用户从养基宝/招商证券对账时"少了一块"的体感缺口
  //   (v1.6.37 sell 立扣 shares 后,这部分不在 total_market 里;但基金公司 T+2 才正式
  //   扣减,养基宝口径仍在持有市值)。仅 pending_market > 0 时显示,不打扰无 pending 的用户。
  // v1.6.63:文案从「待回款」改名「赎回中市值」—— 后端 _compute_pending_market 算的是
  //   sell_shares × 当前 NAV 的**毛市值**(不扣赎回费),刻意对齐养基宝/招商证券「确认前
  //   持有市值」口径;「待回款」字面像"到手现金"会让人以为已净额,改名贴合毛额语义。
  const pendingMarket = toNum(p.summary.pending_market)
  const pendingCount = p.summary.pending_count ?? 0
  const hasPending = pendingMarket !== null && pendingMarket > 0 && pendingCount > 0
  const totalWithPending = hasPending && pendingMarket !== null
    ? (toNum(p.summary.total_market) ?? 0) + pendingMarket
    : null

  // v1.8.5:申购在途副标签(对称赎回中市值)—— pending_buys 入队后钱已扣、份额未确认,
  //   不在 total_market 里。Σ buy_amount(含申购费的扣款总额)。仅 > 0 时显示,不打扰无 pending 的用户。
  const pendingBuyMarket = toNum(p.summary.pending_buy_market)
  const pendingBuyCount = p.summary.pending_buy_count ?? 0
  const hasPendingBuy = pendingBuyMarket !== null && pendingBuyMarket > 0 && pendingBuyCount > 0
  // v1.15.3(11-10 审查 P2):自动结算失败、等人工处理的在途单列「待处理」,有笔数就显示(金额算不出时只报笔数)。
  const failedCount = p.summary.failed_pending_count ?? 0
  const failedMarket = toNum(p.summary.failed_pending_market)
  const hasFailed = failedCount > 0
  const pendingSummary = hasPending || hasPendingBuy || hasFailed ? (
    <span id={pendingSummaryId} className="asset-pending-summary" data-testid="asset-pending-summary"
      title="以下在途资金未计入上方总资产；金额与笔数可在汇总页的收益明细核对">
      {hasPendingBuy ? <span>另有申购在途 {mm(fmtMoney(pendingBuyMarket))}（{pendingBuyCount} 笔）</span> : null}
      {hasPending ? <span>另有赎回中市值 {mm(fmtMoney(pendingMarket))}（{pendingCount} 笔）</span> : null}
      {hasFailed ? (
        <span data-testid="asset-failed-pending" title="自动结算没有成功、等待人工处理的在途(赎回份额已扣 / 申购钱已扣)，不在上面的正常在途里；明细在该基金的交易记录里">
          另有待处理 {failedMarket !== null && failedMarket > 0 ? `${mm(fmtMoney(failedMarket))}（${failedCount} 笔）` : `${failedCount} 笔`}
        </span>
      ) : null}
    </span>
  ) : null

  // 列表页紧凑条(实景截图核实完整收益图会把首行基金/自选内容推到首屏下方)。
  // 复用上方派生(mm / dataStatus / deriveSummaryDailyPnl),口径与完整卡同源;整条即「进汇总」按钮,
  // 内部不再嵌套可点元素(风险数在此仅展示,筛选动作在汇总页/工具栏)。
  if (p.compact) {
    // 与汇总页头条同一派生(今日预估 / 今晚入账)，同值同标签；无值 → '--'(宁缺勿伪)。
    const compactView = deriveSummaryDailyPnl(p.summary)
    const compactToday = compactView.mainValue
    return (
      <button
        type="button"
        className={`asset-bar asset-bar-compact${pendingSummary ? ' has-pending' : ''}`}
        onClick={p.onCompactTap}
        title="点击进汇总页看完整资产摘要"
        aria-label="资产摘要(精简),点击进入汇总"
        aria-describedby={pendingSummary ? pendingSummaryId : undefined}
      >
        <span className="asset-label">总资产</span>
        <span className={assetsUnknown ? 'asset-val-sm muted' : 'asset-val-sm'} title={assetsUnknownTitle ?? undefined}>
          {totalMarketText}{assetsNote}
        </span>
        <span className="asset-compact-today">
          <span className="asset-k" title={compactView.mainTitle}>{compactView.mainLabel}</span>
          <span className={compactToday == null ? 'muted' : dirClass(compactToday)}>
            {compactToday == null ? '--' : mm(signed(compactToday))}
          </span>
        </span>
        {total + unpriced > 0 ? (
          <span className="asset-status asset-compact-status" title={dataStatusTitle}>
            <span className="asset-compact-status-k">全账户持仓</span>
            {unpricedText && <span className="asset-attention">{unpricedText}</span>}
            {waitingText && <span>{waitingText}</span>}
            {attentionText && <span className="asset-attention">{attentionText}</span>}
            {overlapText && <span>{overlapText}</span>}
          </span>
        ) : (
          <span
            className="asset-compact-fresh"
            title={`数据状态正常 · ${p.cached ? '缓存' : '实时'}${p.lastFetched ? ` ${fmtHMS(p.lastFetched)}` : ''}`}
          >
            {p.cached ? '缓存' : '实时'}{p.lastFetched ? ` ${fmtHMS(p.lastFetched)}` : ''}
          </span>
        )}
        <span className="asset-compact-arrow" aria-hidden>›</span>
        {pendingSummary}
      </button>
    )
  }

  return (
    <div className="summary-cockpit">
      {p.pending ? <div className="today-focus" role="status">{p.pendingError ?? '数据更新中…'}</div>
        : <TodayFocus summary={p.summary} rows={p.rows} posMap={p.posMap} watchMeta={p.watchMeta ?? {}} mask={p.mask} onPick={p.onPickMarket} />}
      <div className="asset-bar asset-bar-full">
        <PortfolioReturnsChart
          invalidated={p.pending}
          mask={p.mask}
          totalMarket={totalMarketText}
          totalMarketTitle={assetsUnknownTitle ?? `按各基金最近官方净值计算${assetDates ? `；官方净值日 ${assetDates}` : ''}`}
          totalMarketNote={assetsNote}
          overviewSummary={(
            <div className="official-holding-summary" title={`仅按最新官方净值计算${officialDateHint}`}>
              <div className="returns-overview-label">
                <span>持有收益<span className="official-suffix">（官方）</span></span>
                <InfoTip label="持有收益" align="end" text={`仅按最新官方净值计算，盘中或待披露估值不计入${officialDateHint}`} />
              </div>
              <div className="official-holding-value">
                <strong className={dirClass(totalPnl)}>{totalPnlText}</strong>
                <b className={dirClass(p.summary.total_rate)}>{fmtPct(p.summary.total_rate)}</b>
                {pnlNote}
              </div>
            </div>
          )}
          overviewNote={pendingSummary}
          detailSummary={(
            <div className="returns-detail-account" aria-label="账户收益补充信息">
              <div className="asset-kv" title={`按最新官方净值计算；盘中或待披露估值不计入持有收益${officialDateHint}`}>
                <span className="asset-k">全账户持有收益{p.profitAmt ? '金额' : '率'}（官方）</span>
                <span className={dirClass(p.summary.total_rate)}>
                  {p.profitAmt ? mm(totalPnl === null ? '—' : signed(totalPnl)) : fmtPct(p.summary.total_rate)}
                </span>
                {pnlNote}
              </div>
              {hasPending ? (
                <span
                  className="asset-pending"
                  data-testid="asset-pending"
                  // v1.6.39-C2 codex P1 fold:title 里的金额也走 mm 脱敏,
                  //   原版 chip 主体脱敏但 title 仍泄露精确金额,hover 即破坏 mask 模式。
                  title={`已卖待结算 ${pendingCount} 笔(基金公司确认前仍未正式扣减,养基宝/招商证券口径) — 主市值 ${mm(fmtMoney(p.summary.total_market))} + 赎回中市值 ${mm(fmtMoney(pendingMarket))} = 账户总额 ${mm(fmtMoney(totalWithPending))}`}
                >
                  + 赎回中市值 {mm(fmtMoney(pendingMarket))} ⏳<span className="asset-pending-n">({pendingCount} 笔)</span>
                </span>
              ) : null}
              {hasPendingBuy ? (
                <span
                  className="asset-pending"
                  data-testid="asset-pending-buy"
                  title={`待结算申购 ${pendingBuyCount} 笔(钱已扣、份额待官净确认)— 申购在途 ${mm(fmtMoney(pendingBuyMarket))},等净值公布后自动算份额入账`}
                >
                  + 申购在途 {mm(fmtMoney(pendingBuyMarket))} ⏳<span className="asset-pending-n">({pendingBuyCount} 笔)</span>
                </span>
              ) : null}
            </div>
          )}
          refreshVersion={p.refreshVersion}
          dataStatus={p.pending ? undefined : {
            label: `全账户${dataStatusText}`,
            detail: dataStatusTitle,
            tone: dataStatusTone,
            freshness: `${p.cached ? '缓存' : '实时'}${p.lastFetched ? ` ${fmtHMS(p.lastFetched)}` : ''}${p.elapsedMs != null ? ` · 服务端 ${p.elapsedMs}ms` : ''}`,
            freshnessKind: p.cached ? 'cache' : 'live',
          }}
        />
      </div>
    </div>
  )
}

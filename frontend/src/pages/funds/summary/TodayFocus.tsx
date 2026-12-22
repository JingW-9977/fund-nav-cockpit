import type { PortfolioSummary, Position } from '../../../api/types'
import { bjtDateDaysAgo } from '../../../businessDate'
import { isDailyExcluded, dirClass, fmtPct, toNum, pctDir } from '../../../format'
import { maskMoney } from '../../../components/MaskContext'
import InfoTip from '../../../components/InfoTip'
import { PREVIEW_FILTER_KEYS, previewCounts, previewStatusFor } from '../../../previewStatus'
import type { FundsRow, WatchMeta } from '../types'
import { marketGroupOf, marketTabKey, marketTone, MARKET_ORDER } from '../market'
import { signed } from '../utils'
import { computeStat, heldCodesOf, todayCoverageTitle } from './computeGroupStat'
import { deriveSummaryDailyPnl, isBookedToday } from './deriveSummaryDailyPnl'

interface Props {
  summary: PortfolioSummary
  rows: FundsRow[]
  posMap: Record<string, Position>
  watchMeta: Record<string, WatchMeta>
  mask: boolean
  /** 分市场行点击跳到对应市场列表；不传时行只展示、不可点。 */
  onPick?: (tab: string) => void
}

/** preview_as_of(北京时间 ISO)→ 当天「HH:MM」、跨日「MM-DD HH:MM」；格式不符时不显示。 */
function asOfLabel(asOf: string | null | undefined): string | null {
  const m = asOf?.match(/^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})/)
  if (!m) return null
  return m[1] === bjtDateDaysAgo(0) ? m[2] : `${m[1].slice(5)} ${m[2]}`
}

/** 分市场行的统计范围，写进标题 ⓘ 说明(不加常驻文字)。 */
const MARKET_ROWS_SCOPE = '下方分市场行只含当前持仓，不含今日已清仓或已清仓基金延迟入账的收益；百分比为对组合贡献，各行分别四舍五入，相加可能与上方合计不同'

/** 首页焦点只消费既有收益投影，独立于收益曲线的去重预估增量。 */
export default function TodayFocus({ summary, rows, posMap, watchMeta, mask, onPick }: Props) {
  const mm = maskMoney(mask)
  const view = deriveSummaryDailyPnl(summary)
  const rate = toNum(view.kind === 'preview' ? (summary.booking_preview ? summary.booking_preview.pct : summary.preview_daily_pnl_pct) : summary.booked_daily_pnl_pct)
  // 市场是否出现只由真持仓行决定(与市场卡同口径)；只数另含份额 > 0 却还没有持仓行的持仓。
  const markets = MARKET_ORDER.flatMap((market) => {
    const held = rows.filter((row) => !isDailyExcluded(posMap[row.code], row.code) && posMap[row.code] && !posMap[row.code].cleared_today && marketGroupOf(row, watchMeta) === market)
    if (held.length === 0) return []
    return [computeStat(market, market, held, posMap, isBookedToday(summary), toNum(summary.daily_cost ?? summary.total_cost),
      heldCodesOf(watchMeta, (meta) => meta.market_group === market).filter((code) => !isDailyExcluded(posMap[code], code)))]
  })
  // 盈亏金额条(v1.12.39，参考同花顺涨跌条)：下方各市场行同一批持仓、同一口径的逐只今日金额按正负分两边，
  // 左绿 = 亏的合计、右红 = 赚的合计，条长按金额；0 与缺值两边都不计。没有任何今日金额时不画。
  const gain = markets.reduce((sum, market) => sum + market.todayGain, 0)
  const loss = markets.reduce((sum, market) => sum + market.todayLoss, 0)
  const gainCount = markets.reduce((sum, market) => sum + market.todayGainCount, 0)
  const lossCount = markets.reduce((sum, market) => sum + market.todayLossCount, 0)
  const splitTotal = gain - loss
  const hasSplit = markets.some((market) => market.todayAmt !== null)
  const preview = toNum(summary.booking_preview ? summary.booking_preview.amount : summary.preview_daily_pnl)
  const asOf = view.kind === 'preview' ? asOfLabel(summary.booking_preview?.as_of ?? summary.preview_as_of) : null
  // 今日预估来源七档(后端计数，只数当前持仓)，只列非零档；用词典完整名称(如「净值待披露」)，
  // 与资产条「持仓数据状态」的计数区分开。
  const counts = previewCounts(summary)
  const statusInfo = previewStatusFor(summary)
  const excluded = heldCodesOf(watchMeta, () => true).filter((code) => isDailyExcluded(posMap[code], code)).length
  const costLabel = excluded ? '参与今日收益的持仓成本' : '组合总成本'
  const focusInfo = `${view.mainTitle}；${MARKET_ROWS_SCOPE}`
  const statuses = PREVIEW_FILTER_KEYS.filter((key) => counts[key] > 0)
  return (
    <section className="today-focus" aria-label="今日收益概览" data-testid="today-focus">
      {excluded > 0 ? <div className="form-note">今日收益及其成本基数未纳入 {excluded} 只互认基金</div> : null}
      {/* v1.13.3 按改版稿：标题 + ⓘ 在左，来源胶囊在右，截至时间在胶囊下方右对齐。 */}
      <div className="today-focus-head">
        <span className="today-focus-title">
          {/* 标签悬停与 ⓘ 用同一段说明(Review R2 P3)。 */}
          <span className="today-focus-label" title={focusInfo}>{view.mainLabel}</span>
          <InfoTip label={view.mainLabel} text={focusInfo} />
        </span>
        {statuses.length > 0 ? (
          <span className="tf-status" role="group" aria-label="今日预估来源">
            {statuses.map((key) => (
              <span key={key} className={`tf-st tf-st-${key}`} title={statusInfo[key].description}>
                <i aria-hidden="true" />{statusInfo[key].label}<b>{counts[key]}</b>
              </span>
            ))}
          </span>
        ) : null}
        {asOf ? <span className="today-focus-asof">截至 {asOf}</span> : null}
      </div>
      <div className="today-focus-value" title={view.mainValueTitle}>
        <strong className={dirClass(view.mainValue)}>{view.mainValue === null ? '—' : mm(signed(view.mainValue))}</strong>
        {rate !== null ? <span className={pctDir(rate)} title={`占${costLabel}`}>{fmtPct(rate)}</span> : null}
      </div>

      {view.kind !== 'preview' && preview !== null ? (
        <p className="today-focus-ref" title={summary.booking_preview ? '已入账部分加尚待更新部分的预览；不能与入账金额相加' : '预估与入账口径不同，不相加'}>
          {summary.booking_preview ? '入账日参考' : '预估参考'} <span className={dirClass(preview)}>{mm(signed(preview))}</span>
        </p>
      ) : null}
      {summary.booking_preview && !summary.booking_preview.complete ? (
        <p className="today-focus-ref">待确认 {summary.booking_preview.missing_count} 只
          {summary.booking_preview.learning_count > 0 ? ' · 更新节奏识别中 ' + summary.booking_preview.learning_count + ' 只，依据净值日期和入账记录判断' : ''}
        </p>
      ) : null}
      <div className="today-focus-breakdown">
        {hasSplit ? (
          <div className="tf-split" data-testid="today-focus-split" title="盈亏与市场仅含当前持仓；各市场净值日期可能不同">
            <span className="tf-split-label down">{mm(signed(loss))} · {lossCount} 只</span>
            <span className="tf-split-bar" aria-hidden="true">
              {loss < 0 ? <span className="tf-split-fill down" style={{ width: `${(-loss / splitTotal) * 100}%` }} /> : null}
              {gain > 0 ? <span className="tf-split-fill up" style={{ width: `${(gain / splitTotal) * 100}%` }} /> : null}
            </span>
            <span className="tf-split-label up">{mm(signed(gain))} · {gainCount} 只</span>
          </div>
        ) : null}
        <div className="today-focus-markets">
          {/* 每行 名称 | 金额 | 对组合贡献 | 净值日 | ›；百分比分母是组合总成本。各行只含当前持仓，头条另含今日已清仓 /
              已清仓基金延迟入账的收益，且各行分别四舍五入，所以各行相加不一定等于头条(Review R1 P2)。 */}
          {markets.map((market) => {
            const partial = todayCoverageTitle(market)
            const title = `${market.todayTitle ?? ''}；只含当前持仓${market.todayPct !== null ? `；百分比为对组合贡献(该市场今日收益 ÷ ${costLabel})` : ''}`
              + `${partial ? `；${partial}` : ''}`
              + `${market.todayDate ? `；净值日期 ${market.todayDate}` : ''}${onPick ? `；点击查看${market.name}持仓` : ''}`
            const cells = (
              <>
                <span className="tf-mkt-name"><i className="mkt-dot" aria-hidden="true" />{market.name}<small>{market.count} 只{partial ? ' · 部分' : ''}</small></span>
                <strong className={`tf-mkt-amt ${dirClass(market.todayAmt)}`}>{market.todayAmt === null ? '—' : mm(signed(market.todayAmt))}</strong>
                <span className={`tf-mkt-pct ${pctDir(market.todayPct)}`}>{market.todayPct === null ? '' : fmtPct(market.todayPct)}</span>
                <span className="today-market-date">{market.todayDate ? <><span className="tf-date-k">净值日 </span>{market.todayDate}</> : null}</span>
                <span className="tf-mkt-go" aria-hidden="true">{onPick ? '›' : ''}</span>
              </>
            )
            return onPick ? (
              <button
                key={market.key}
                type="button"
                className={`tf-mkt is-link tone-${marketTone(market.name)}`}
                title={title}
                onClick={() => onPick(marketTabKey(market.name))}
              >
                {cells}
              </button>
            ) : (
              <div key={market.key} className={`tf-mkt tone-${marketTone(market.name)}`} title={title}>{cells}</div>
            )
          })}
        </div>
      </div>
    </section>
  )
}

import type { Position, ValuationFund } from '../api/types'
import { confidenceLabel, dirClass, estUpdatedStamp, fmtMD, fmtMoney, fmtNav, fmtPct, MUTUAL_GAP_TEXT, mutualGap, mutualRateMissing, quotePresentation, srcShort, toNum, pctDir } from '../format'
import { deriveRowStatus } from '../pages/funds/rowStatus'
import { clearedPreviewNote, clearedPreviewText, clearedPreviewTitle, clearedTodayTitle, dailyPnlTagClass, dailyPnlTooltip, displayDailyPnl, echoNavDate, holdingPnlRate, pnlAmount, signed } from '../pages/funds/utils'
import { maskMoney } from './MaskContext'

interface Props {
  fund: ValuationFund
  hasPosition?: boolean
  tags?: string[]
  hasDca?: boolean
  position?: Position | null
  mask?: boolean
  profitAmt?: boolean
  // v1.6.40 #3:整卡可点打开详情(stretched-link overlay 按钮 .fc-cardlink 全覆盖),
  //   删原右上角「详情」+ 底部「走势/重仓」按钮 —— 走势/重仓改由详情抽屉内 tab 栏切换。
  onOpenDetail: () => void
  // #12:与桌面表格 / 移动列表一致 —— 当日收益 / 误差标签可点进抽屉「我的收益」tab。
  //   不传则降级为纯展示 <span>(让 FundsGrid 不依赖父级时序仍能 type-check)。
  //   FundsGrid 闭包持 FundsRow,这里只需无参回调;命名对齐桌面/移动列表的 onOpenDailyPnl。
  onOpenDailyPnl?: () => void
}

// 估值台主卡片(v1.3 P0 重心前移）。
// v1.6.40 #3:整卡可点打开详情 —— 透明全覆盖按钮 .fc-cardlink(stretched-link),accessible name
//   仍为「{名称} 详情」(e2e/单测靠此名定位);卡片内容保留在 a11y 树(不把整卡塞进 button name),
//   PnL 标签等内部可交互元素靠 CSS z-index 抬到 overlay 之上独立可点。删原右上「详情」+ 底部「走势/重仓」。
export default function FundCard({ fund, hasPosition, tags, hasDca, position, mask, profitAmt, onOpenDetail, onOpenDailyPnl }: Props) {
  const mm = maskMoney(mask)
  // v1.9.40 UI-SEMANTICS:状态徽标与桌面表格 / 移动列表共用 rowStatus 投影。
  // 修前这里读裸 fund.confidence —— 海外 echo 会把它覆盖成 high,卡片就丢掉了「低可信」,
  // 与桌面 status 列(走 adapt_status)结论打架。
  const rowStatus = deriveRowStatus(fund, position ?? undefined)
  const low = rowStatus.all.some((b) => b.kind === 'low_confidence')
  const lowReason = fund.model_confidence_reason ?? fund.confidence_reason ?? null
  // 模型可信度徽标只讲模型质量;不适用(stale fallback / 官净已公布)时显式标「不适用」
  const modelConf = fund.model_confidence !== undefined ? fund.model_confidence : fund.confidence
  const bandLow = toNum(fund.est_rate_low)
  const bandHigh = toNum(fund.est_rate_high)
  const bandText = bandLow !== null && bandHigh !== null ? `${fmtPct(bandLow)} ~ ${fmtPct(bandHigh)}` : ''
  // 卡片常驻显示数据所属的净值日；估值的更新时间另外标注(同日只写时刻)，不把更新时间当成所属日期。
  // 「更新」只用真实时间戳；没有时只显示净值日，不按区域收盘时分补。
  const quote = quotePresentation(fund)
  const navDay = fmtMD(fund.effective_date) || null
  const updated = quote.official ? '' : estUpdatedStamp(fund.est_time, fund.est_accumulation)
  const updatedText = navDay && updated.startsWith(navDay) ? updated.slice(navDay.length).trim() : updated
  const isCleared = !!position?.cleared_today
  // 互认份额与桌面表格同口径：涨跌幅位置只放带正负号的官方涨跌幅；没有可用涨幅时放「—」与原因，
  // 单位净值另起一项，不再顶替涨跌幅。普通基金 gap 恒为 null，展示不变。
  const gap = mutualGap(fund)
  const gapText = gap ? MUTUAL_GAP_TEXT[gap] : null
  const rateMissing = mutualRateMissing(fund)
  const srcText = gapText && (rateMissing || quote.official) ? gapText.label : srcShort(fund.est_source) || '—'
  const mutualDay = rateMissing ? fmtMD(fund.actual?.date) || navDay : navDay

  return (
    <div className="fund-card">
      {/* 整卡点击入口:透明覆盖按钮,键盘可达(原生 button 自带 Enter/Space) */}
      <button type="button" className="fc-cardlink" aria-label={`${fund.name} 详情`} onClick={onOpenDetail} />
      {/* —— 头部:名称 + 持仓/定投/波动徽标 | 右侧 置信度 —— */}
      <div className="fc-head">
        <div className="fc-title">
          <span className="fc-name" title={fund.name}>{fund.name}</span>
          {/* v1.6.57:虚拟「今日已卖」清仓行 — 显示「今日已卖」chip 而非「持仓」,
              避免被当成正常持仓误读(后端虚拟行 cleared_today=true,shares=0) */}
          {hasPosition && isCleared ? (
            <span className="tag tag-pnl-cleared" title={clearedTodayTitle(position)}>今日已卖</span>
          ) : null}
          {hasDca ? <span className="tag tag-dca">定</span> : null}
          {/* v1.9.40:主状态 + 至多一条 QDII 归属,顺序与优先级由 rowStatus 决定 ——
              低可信不再被 QDII 标挤掉,也不会同时堆四个标。 */}
          {[rowStatus.primary, rowStatus.secondary]
            .filter((b) => b != null && b.kind !== 'low_confidence')
            .map((b) => <span key={b!.kind} className={`tag ${b!.cls}`} title={b!.title}>{b!.label}</span>)}
        </div>
        {modelConf && fund.adapt_status !== 'verifying' ? (
          <div className="fc-head-right">
            <span className={`badge conf-${modelConf}`} title={lowReason ?? '模型可信度'}>
              模型{confidenceLabel(modelConf)}
            </span>
          </div>
        ) : null}
      </div>

      {/* —— P1 主视区:估值涨跌(大字)+ 区间 + 来源 / 时间 —— */}
      <div className="fc-est">
        <div className="fc-est-main">
          <span className={`fc-est-rate ${rateMissing ? 'flat' : pctDir(fund.est_rate)}`}>{rateMissing ? '—' : fmtPct(fund.est_rate)}</span>
          {bandText ? <span className="fc-est-band">区间 {bandText}</span> : null}
        </div>
        <div className="fc-est-meta">
          <span className="fc-est-src" title={gapText && srcText === gapText.label ? gapText.detail : fund.est_source ?? ''}>{srcText}</span>
          <span className="fc-est-date">· {mutualDay ? `净值日 ${mutualDay}` : '净值日未知'}</span>
          {rateMissing && toNum(fund.actual?.nav) !== null ? <span className="fc-est-date">· 单位净值 {fmtNav(fund.actual?.nav)}</span> : null}
          {updatedText ? <span className="fc-est-time" title="估值更新时间">更新 {updatedText}</span> : null}
        </div>
      </div>

      {/* —— P2 次视区:持仓三联(仅持仓显示)—— */}
      {position ? (() => {
        const pa = pnlAmount(position)
        const td = displayDailyPnl(position)
        // 最近确认 / 待披露的金额不属于今日：标题直接写状态与所属净值日(与手机列表一致)。
        const echoDate = echoNavDate(td)
        if (isCleared) {
          // v1.12.16 D02:主值为空但这笔卖出已按净值日计入今日预估时，在两格下方整行补一句说明。
          const clearedNote = clearedPreviewNote(position)
          return (
            <div className={clearedNote ? 'fc-hold-grid fc-hold-grid-noted' : 'fc-hold-grid'}>
              <div className="fc-hcell"><span className="fc-hk">账户状态</span><span className="fc-hv">今日已清仓</span></div>
              <div className="fc-hcell">
                <span className="fc-hk">卖出日收益</span>
                <span className={`fc-hv ${td.value !== null ? dirClass(td.value) : ''}`}>
                  {td.value === null ? '—' : mm(signed(td.value))}
                  {td.kind && onOpenDailyPnl ? (
                    <button type="button" className={`tag ${dailyPnlTagClass(td)} tag-btn`} title={dailyPnlTooltip(position)} onClick={(e) => { e.stopPropagation(); onOpenDailyPnl() }}>{td.label}</button>
                  ) : td.kind ? (
                    <span className={`tag ${dailyPnlTagClass(td)}`} title={dailyPnlTooltip(position)}>{td.label}</span>
                  ) : null}
                </span>
              </div>
              {clearedNote ? (
                <div className="fc-cleared-preview" title={clearedPreviewTitle(clearedNote)}>{clearedPreviewText(clearedNote, mm)}</div>
              ) : null}
            </div>
          )
        }
        return (
          <div className="fc-hold-grid">
            <div className="fc-hcell"><span className="fc-hk">持仓金额</span><span className="fc-hv">{mm(fmtMoney(position.market_val))}</span></div>
            <div className="fc-hcell">
              <span className="fc-hk">持有收益</span>
              <span className={`fc-hv ${profitAmt ? dirClass(pa) : pctDir(holdingPnlRate(position))}`}>
                {profitAmt ? mm(pa === null ? '—' : signed(pa)) : fmtPct(holdingPnlRate(position))}
              </span>
            </div>
            <div className="fc-hcell">
              <span className="fc-hk">{echoDate ? `${td.label} ${echoDate}` : '当日收益'}</span>
              <span className={`fc-hv ${td.value !== null ? dirClass(td.value) : ''}`}>
                {td.value === null ? '—' : mm(signed(td.value))}
                {/* #12:确认/预估 标签可点 → 进抽屉「我的收益」tab(对齐桌面表格 / 移动列表);
                    无 onOpenDailyPnl 时降级为纯展示 span。最近确认 / 待披露已写在标题里，不再重复挂标签。 */}
                {td.kind && !echoDate && onOpenDailyPnl ? (
                  <button
                    type="button"
                    className={`tag ${dailyPnlTagClass(td)} tag-btn`}
                    title={dailyPnlTooltip(position)}
                    onClick={(e) => { e.stopPropagation(); onOpenDailyPnl() }}
                  >{td.label}</button>
                ) : td.kind && !echoDate ? (
                  <span className={`tag ${dailyPnlTagClass(td)}`} title={dailyPnlTooltip(position)}>{td.label}</span>
                ) : null}
                {td.kind === 'official' && position.daily_pnl_error != null ? (
                  onOpenDailyPnl ? (
                    <button
                      type="button"
                      className="tag tag-est-error tag-btn"
                      title="今日收益误差 = 盘中预估 − 官方确认(元);+ 估高 / − 估低 · 点击看时间线"
                      onClick={(e) => { e.stopPropagation(); onOpenDailyPnl() }}
                    >收益误差 {mm(signed(position.daily_pnl_error))}</button>
                  ) : (
                    <span className="tag tag-est-error" title="今日收益误差 = 盘中预估 − 官方确认(元);+ 估高 / − 估低">
                      收益误差 {mm(signed(position.daily_pnl_error))}
                    </span>
                  )
                ) : null}
              </span>
            </div>
          </div>
        )
      })() : null}

      {/* 数据状态 / 风险提示排在收益与持仓之后，异常信号不再抢占主数阅读顺序。 */}
      {low ? (
        <div className="fc-warn" title={lowReason ?? '模型低可信'}>
          <span className="fc-warn-ic" aria-hidden>⚠</span>
          <span className="fc-warn-tx">模型低可信</span>
        </div>
      ) : null}

      {/* —— P3 弱视区:用户标签 + 代码 —— */}
      {tags && tags.length > 0 ? (
        <div className="fc-tags">
          {tags.slice(0, 2).map((t) => <span key={t} className="tag tag-flat">{t}</span>)}
          {tags.length > 2 ? <span className="tag tag-flat" title={tags.slice(2).join('、')}>+{tags.length - 2}</span> : null}
        </div>
      ) : null}
      <div className="fc-code">{fund.code}</div>
      {/* v1.6.40 #3:删底部「走势/重仓」按钮 —— 整卡点开详情后,走势/重仓由抽屉内 tab 栏切换 */}
    </div>
  )
}

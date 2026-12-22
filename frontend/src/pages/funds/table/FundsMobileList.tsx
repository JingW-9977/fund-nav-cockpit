import type { Position } from '../../../api/types'
import { dirClass, estStampShort, fmtDate, fmtMD, fmtMoney, fmtNav, fmtPct, MUTUAL_GAP_TEXT, mutualGap, mutualRateMissing, quotePresentation, srcShort, toNum, pctDir } from '../../../format'
import { abnormalRowBadge, deriveRowStatus } from '../rowStatus'
import { clearedPreviewNote, clearedPreviewText, clearedPreviewTitle, dailyPnlTagClass, dailyPnlTooltip, displayDailyPnl, formatDateSpan, holdingPnlRate, isNotableDailyPnlError, pnlAmount, signed } from '../utils'
import type { FundsRow } from '../types'
import { maskMoney } from '../../../components/MaskContext'

interface Props {
  sorted: FundsRow[]
  posMap: Record<string, Position>
  mask: boolean
  onSelect: (f: FundsRow) => void
  /* v1.6.47 codex fold #1:⋯ 带上按钮 rect —— 表格↔列表切换断点提到 768 后,641~768
     区间 RowActionSheet 走桌面锚定 popover(≤640 仍底部 sheet,isMobile 分支忽略 anchor)。 */
  onOpenAction: (f: FundsRow, anchor: DOMRect) => void
  /** v1.6.12 P2:点收益小标签直接进抽屉「我的收益」tab(移动端 tooltip 不可见)。 */
  onOpenDailyPnl?: (f: FundsRow) => void
}

/** 自选行的日期标签：同日盘中只给估值时刻，其余一律标净值所属日 ——
 *  estStampShort 的跨日分支可能是海外累计的截至日期，不能直接当净值日展示。 */
function watchStampLabel(stamp: string, effectiveDate: string | null | undefined): string {
  if (/^\d{2}:\d{2}$/.test(stamp)) return `估值 ${stamp}`
  const navDate = effectiveDate ? fmtDate(effectiveDate) : ''
  return /^\d{4}-\d{2}-\d{2}$/.test(navDate) ? `净值日 ${navDate.slice(5)}` : (stamp || '待更新')
}

/** Demo2 紧凑行。持仓行两段式：名称 + 代码独占首行，持仓金额 / 当日收益 / 持有收益放第二行，
 *  窄屏不再把名称挤成三列中的一窄列；自选行保持名称 + 估值比例的单行结构。 */
export default function FundsMobileList({ sorted, posMap, mask, onSelect, onOpenAction, onOpenDailyPnl }: Props) {
  const mm = maskMoney(mask)
  return (
    <div className="fund-mlist">
      {sorted.map((f) => {
        if (f.pending_add) {
          return (
            <div key={f.code} className="mrow cockpit-mrow cockpit-mrow-watch is-pending-add" aria-busy="true">
              <div className="mrow-identity">
                <span className="mrow-name" title={f.name}>{f.name}</span>
                <div className="mrow-meta">
                  <span>{f.code}</span>
                  <span className="tag tag-pending-add">刚加入</span>
                </div>
              </div>
              <div className="mrow-estimate">
                <span className="mrow-caption">{f.pending_add === 'hold' ? '持仓' : '自选'}</span>
                <strong className="mrow-rate muted">计算中…</strong>
              </div>
            </div>
          )
        }
        const pos = posMap[f.code]
        const isCleared = !!pos?.cleared_today
        const held = !!pos && !isCleared
        const td = displayDailyPnl(pos)
        // v1.12.16 D02:清仓行当日收益为空、这笔卖出已按净值日计入今日预估时，三列下方整行直接写明
        // (手机没有悬停说明；放窄列里会把金额与日期折断)。
        const clearedNote = isCleared ? clearedPreviewNote(pos) : null
        const quote = quotePresentation(f)
        const stamp = quote.official ? quote.date : estStampShort(f.effective_date, f.est_time, f.est_accumulation)
        const src = srcShort(f.est_source)
        const rate = toNum(f.est_rate)
        // 互认份额没有可用涨跌幅时与桌面表格同口径：涨跌幅位置放「—」、净值日与原因，单位净值写在日期后。
        const gap = mutualGap(f)
        const gapText = gap ? MUTUAL_GAP_TEXT[gap] : null
        const rateMissing = mutualRateMissing(f)
        const mutualNavDay = fmtMD(f.actual?.date ?? f.effective_date) || '未知'
        const pnlNavDate = td.date ? fmtDate(td.date.slice(0, 10)) : null
        const estimateNavDate = f.effective_date ? fmtDate(f.effective_date) : null
        const dates = [...new Set(pos?.booking_preview?.nav_dates ?? [])]
        const span = dates.length > 1 ? formatDateSpan(dates) : null
        const crossDate = !!span || (!!pnlNavDate && !!estimateNavDate && pnlNavDate !== estimateNavDate)
        const holdingPnl = held ? pnlAmount(pos) : null
        const holdingRate = held ? holdingPnlRate(pos) : null
        const canOpenPnl = !!pos && !!td.kind && !!onOpenDailyPnl
        const Estimate = canOpenPnl ? 'button' : 'div'
        const badge = abnormalRowBadge(f, pos)
        const waveBadge = deriveRowStatus(f, pos).all.find((b) => b.kind === 'anomaly') ?? null
        return (
          <div key={f.code} className={`mrow cockpit-mrow${!pos ? ' cockpit-mrow-watch' : ''}`}
            onClick={(event) => {
              // 原生按钮各自处理点击。其余区域保留各自的悬停说明，点击仍可从名称按钮进详情。
              if (event.target instanceof Element && event.target.closest('button')) return
              event.currentTarget.querySelector<HTMLButtonElement>('button.mrow-name')?.focus({ preventScroll: true })
              onSelect(f)
            }}>
            <div className="mrow-identity">
              <button type="button" className="mrow-name" title={f.name} aria-label={`${f.name} ${f.code} 详情`}
                onClick={() => onSelect(f)}><span>{f.name}</span></button>
              <div className="mrow-meta">
                <span>{f.code}</span>
                {isCleared ? <span className="tag tag-pnl-cleared">今日已卖</span> : null}
                {badge ? <span className={`tag ${badge.cls}`} title={badge.title}>{badge.label}</span>
                  : waveBadge ? <span className={`tag ${waveBadge.cls}`} title={waveBadge.title}>{waveBadge.label}</span> : null}
              </div>
              {!pos ? <span className="mrow-money"><span className="mrow-src" title={f.est_source ?? ''}>{src || '未持仓'}</span></span> : null}
            </div>
            {pos ? (
              <div className="mrow-position">
                <span className="mrow-caption">持仓金额</span>
                <strong className="mrow-money">{isCleared ? '今日已清仓' : mm(fmtMoney(pos.market_val))}</strong>
                {td.kind === 'official' && isNotableDailyPnlError(pos) ? (
                  <button type="button" className="mrow-error-hint" title="今日收益误差 = 盘中预估 − 官方确认；查看时间线"
                    onClick={() => (onOpenDailyPnl ?? onSelect)(f)}>收益误差 {mm(signed(pos.daily_pnl_error ?? null))}</button>
                ) : null}
              </div>
            ) : null}
            <Estimate className={`mrow-estimate${canOpenPnl ? ' tag-btn' : ''}`} type={canOpenPnl ? 'button' : undefined}
              title={`${pos ? dailyPnlTooltip(pos) : `${quote.rateLabel} ${fmtPct(rate)} · 来源 ${src || '未知'}`}；数据时间 ${stamp || '未知'}`}
              onClick={canOpenPnl ? () => onOpenDailyPnl(f) : undefined}>
              {rateMissing ? <>
                {/* 这一栏在手机上只有三分之一宽：原因是要紧的信息，不参与省略(标题放不下时省略标题)；
                    净值日和单位净值各占一行，不挤成一长行压到右边的持有收益上。 */}
                <span className="mrow-caption" title={gapText?.detail}>
                  <span className="mrow-caption-label">官方涨跌幅</span>
                  <span className="mrow-caption-reason">{gapText?.label ?? '待核实'}</span>
                </span>
                <strong className="mrow-rate flat">—</strong>
                <small className="mrow-time">净值日 {mutualNavDay}</small>
                {toNum(f.actual?.nav) !== null ? <small className="mrow-time">净值 {fmtNav(f.actual?.nav)}</small> : null}
              </> : pos ? <>
                {/* 最近确认 / 待披露的金额不属于今日，所属净值日紧跟在标题后(标题过长时先省略标题、日期不丢)。 */}
                <span className={`mrow-caption${td.kind ? ` ${dailyPnlTagClass(td)}` : ''}`}>
                  <span className="mrow-caption-label">{td.echo ? td.label : td.kind === 'estimated' ? (td.label === '锁定' ? '锁定预估' : '当日预估') : td.kind === 'official' ? '今日确认' : td.kind ? td.label : '当日收益'}</span>
                  {td.echo && pnlNavDate ? <span className="mrow-caption-date" title={`收益所属净值日 ${pnlNavDate}`}>{pnlNavDate.slice(5)}</span> : null}
                </span>
                {span ? <span className="mrow-multiday">{dates.length} 日合计<br />{span}</span> : null}
                <strong className={`mrow-today ${dirClass(td.value)}`}>{td.value === null ? '—' : mm(signed(td.value))}</strong>
                {!crossDate ? (
                  <span className={`mrow-rate ${pctDir(rate)}`} aria-label={`${quote.rateLabel} ${fmtPct(rate)}`}>{quote.shortLabel} {fmtPct(rate)}</span>
                ) : (
                  <span className="mrow-rate muted" title={`${estimateNavDate ?? "日期待定"} ${quote.rateLabel}，与 ${span ?? pnlNavDate} 金额不属于同一净值日`}>
                    {quote.shortLabel} {estimateNavDate?.slice(5) ?? "日期待定"}
                  </span>
                )}
              </> : <>
                <span className="mrow-caption">{quote.rateLabel}</span>
                <strong className={`mrow-rate ${pctDir(rate)}`}>{fmtPct(rate)}</strong>
                <small className="mrow-time">{watchStampLabel(stamp, f.effective_date)}</small>
              </>}
            </Estimate>
            {pos ? <div className="mrow-holding" title={`仅使用官方净值；净值日期 ${pos.official_nav_date || '未知'}`}>
              <span className="mrow-caption">持有收益</span>
              <strong className={dirClass(holdingPnl)}>{holdingPnl === null ? '—' : mm(signed(holdingPnl))}</strong>
              <span className={`mrow-holding-rate ${pctDir(holdingRate)}`}>{fmtPct(holdingRate)}</span>
            </div> : null}
            {clearedNote ? (
              <small className="mrow-cleared-preview" title={clearedPreviewTitle(clearedNote)}>{clearedPreviewText(clearedNote, mm)}</small>
            ) : null}
            <button type="button" className="mrow-more" aria-label={`${f.name} 操作`}
              onClick={(e) => onOpenAction(f, e.currentTarget.getBoundingClientRect())}>⋯</button>
          </div>
        )
      })}
    </div>
  )
}

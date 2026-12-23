import { cloneElement } from 'react'

import type { Position } from '../../../api/types'
import { confidenceLabel, dirClass, fmtMoney, fmtNav, fmtNum, fmtPct, isMutualFund, MUTUAL_GAP_TEXT, mutualGap, mutualRateMissing, quotePresentation, srcShort, toNum, pctDir } from '../../../format'
import { maskMoney } from '../../../components/MaskContext'
import { COL_META, HOLDING_ONLY_COL_KEYS, type ColKey } from '../constants'
import { deriveRowStatus, type RiskKey } from '../rowStatus'
import { clearedPreviewNote, clearedPreviewText, clearedPreviewTitle, clearedTodayTitle, dailyPnlTagClass, dailyPnlTooltip, displayDailyPnl, echoNavDate, holdingMoneyText, holdingPnlRate, pendingDailyPnlLabel, pnlAmount, signed } from '../utils'
import type { FundsRow, WatchMeta } from '../types'

export type { RiskKey }

const FIXED_NUMBER_COLS = new Set<ColKey>([
  'est_rate', 'nav', ...HOLDING_ONLY_COL_KEYS,
])

interface CellDeps {
  showWeightWithAmount?: boolean
  compactSource?: boolean
  watchMeta: Record<string, WatchMeta>
  mask: boolean
  profitAmt: boolean
  riskFilter: null | RiskKey
  toggleRisk: (k: RiskKey) => void
  /** v1.6.12 P2:点 today 列里的 确认/预估 tag → 进抽屉「我的收益」tab,无需走 row click。 */
  onOpenDailyPnl?: (f: FundsRow) => void
}

export function pnlDisplay(pos: Position | undefined, profitAmt: boolean, mask: boolean): { cls: string; text: string } {
  const mm = maskMoney(mask)
  if (!pos) return { cls: '', text: '—' }
  if (profitAmt) {
    const amt = pnlAmount(pos)
    return { cls: dirClass(amt), text: amt === null ? '—' : mm(holdingMoneyText(amt)) }
  }
  const rate = holdingPnlRate(pos)
  return { cls: pctDir(rate), text: fmtPct(rate) }
}

/** 今日收益主金额与标签的统一展示口径，供单元格和完整持仓列宽预留共用。 */
export function todayDisplay(pos: Position | undefined, mask: boolean) {
  const daily = displayDailyPnl(pos)
  const isCleared = !!pos?.cleared_today
  const label = isCleared ? '今日已卖' : daily.kind ? daily.label : pendingDailyPnlLabel(pos)
  // 最近确认 / 待披露的金额不属于今日：标签带上所属净值日(与手机列表一致)，减少「当日」误读。
  const echoDate = isCleared ? null : echoNavDate(daily)
  return {
    daily, isCleared,
    text: daily.value === null ? '—' : maskMoney(mask)(signed(daily.value)),
    label,
    /** 行内状态标签的实际文字(列宽预留与单元格同源)。 */
    tag: echoDate ? `${label} ${echoDate}` : label,
  }
}

/** 官方确认行的「收益误差」角标文字；不显示时为 null(单元格与列宽预留同源)。 */
export function todayErrorText(pos: Position | undefined, mask: boolean): string | null {
  if (!pos || pos.daily_pnl_error == null) return null
  const { daily, isCleared } = todayDisplay(pos, mask)
  if (isCleared || daily.kind !== 'official') return null
  return `收益误差 ${maskMoney(mask)(signed(pos.daily_pnl_error))}`
}

function formatWeight(pos: Position) {
  return pos.weight_pct == null ? '—' : `${fmtNum(pos.weight_pct, 1)}%`
}

export { COL_META }

export type DataColumn = Exclude<ColKey, 'tags' | 'status'>

export function renderFundIdentity(f: FundsRow, pos: Position | undefined, deps: CellDeps, showTags: boolean, showStatus: boolean) {
  const meta = deps.watchMeta[f.code]
  const status = showStatus ? deriveRowStatus(f, pos) : null
  const badges = [status?.primary, status?.secondary].filter((badge) => badge != null)
  const hasQdiiBadge = badges.some((badge) => badge.kind === 'qdii' || badge.kind === 'qdii_alpha')
  const tags = showTags ? (meta?.tags ?? []).filter((tag) => !(hasQdiiBadge && tag.trim().toUpperCase() === 'QDII')) : []
  return (
    <td className="col-name">
      <div className="cell-name" title={f.name}>
        <span className="cell-name-tx">{f.name}</span>
        {meta?.dca ? <span className="tag tag-dca">定</span> : null}
      </div>
      <div className="cell-identity">
        <span className="cell-code">{f.code}</span>
        {deps.compactSource && <span className="cell-inline-source" title={f.est_source ?? ''}>{srcShort(f.est_source) || '—'}</span>}
        {tags.length > 0 ? <span className="cell-identity-tags" title={tags.join(' ')}>{tags.slice(0, 3).join(' · ')}</span> : null}
        {badges.length > 0 ? (
          <span className="col-status">
            {badges.map((badge) => badge.riskKey ? (
              <button key={badge.kind} type="button" className={`tag ${badge.cls} riskbadge${deps.riskFilter === badge.riskKey ? ' on' : ''}`}
                aria-pressed={deps.riskFilter === badge.riskKey}
                title={`${badge.title} · 点击${deps.riskFilter === badge.riskKey ? '取消筛选' : '筛选同类基金'}`} onClick={(e) => { e.stopPropagation(); deps.toggleRisk(badge.riskKey!) }}>{badge.label}</button>
            ) : <span key={badge.kind} className={`tag ${badge.cls}`} title={badge.title}>{badge.label}</span>)}
          </span>
        ) : null}
      </div>
    </td>
  )
}

export function renderCell(k: DataColumn, f: FundsRow, pos: Position | undefined, deps: CellDeps) {
  const cell = renderCellInner(k, f, pos, deps)
  if (!cell) return cell
  // 空值、未持仓占位和实际金额使用相同内容盒，排序 / 脱敏 / 分页不再改变列的固有宽度。
  const content = FIXED_NUMBER_COLS.has(k)
    ? <span className="cell-number">{cell.props.children}</span> : cell.props.children
  return cloneElement(cell, { className: [cell.props.className, `col-${k}`].filter(Boolean).join(' ') }, content)
}

function renderCellInner(k: DataColumn, f: FundsRow, pos: Position | undefined, deps: CellDeps) {
  const mm = maskMoney(deps.mask)
  // 分组里持仓与自选混排时，未持仓行的持仓类列是「不适用」而不是缺数：弱化占位，不与真实空值同色。
  if (!pos && HOLDING_ONLY_COL_KEYS.has(k)) return <td key={k} className="num cell-na" title="未持仓，不适用">—</td>
  switch (k) {
    // 互认份额没有可用涨跌幅(只有单价 / 分红待核 / 证据不足)：显示占位与原因，不把净值重复写进这一列
    // (净值见「最新净值」列)。回显官方涨跌幅、不出估值的份额照常显示数值，同样带上原因。
    case 'est_rate': {
      const gap = mutualGap(f)
      const gapText = gap ? MUTUAL_GAP_TEXT[gap] : null
      if (mutualRateMissing(f)) {
        return <td key={k} className="num cell-rate cell-na" title={gapText?.detail ?? '涨跌幅待核实'}>—<small className="cell-valuation-date">净值日 {f.actual?.date ?? quotePresentation(f).date}{gapText ? ` · ${gapText.label}` : ''}</small></td>
      }
      const note = gapText && quotePresentation(f).official ? gapText : null
      return <td key={k} className={`num cell-rate ${pctDir(f.est_rate)}`} title={note?.detail}>{fmtPct(f.est_rate)}<small className="cell-valuation-date">净值日 {quotePresentation(f).date}{note ? ` · ${note.label}` : ''}</small></td>
    }
    case 'est_source': return <td key={k} className="col-src" title={f.est_source ?? ''}><span className="cell-src">{srcShort(f.est_source) || '—'}</span></td>
    case 'confidence': {
      // v1.9.40 UI-SEMANTICS:只显示**模型质量**。model_confidence 为 null = 不适用
      // (展示值来自 stale fallback / 已发布官净,不是模型算出来的)—— 显示 N/A 而不是
      // 沿用旧口径把「官净未披露」画成一个低/中徽标。
      const mc = f.model_confidence
      if (!mc) {
        return <td key={k} className="col-conf"><span className="badge badge-dim" title="本行展示值不是模型估算(沿用昨日结算 / 官方净值已公布),模型可信度不适用">无需模型评分</span></td>
      }
      return <td key={k} className="col-conf"><span className={`badge conf-${mc}`} title={f.model_confidence_reason ?? ''}>{confidenceLabel(mc)}</span></td>
    }
    case 'est_band': {
      const lo = toNum(f.est_rate_low), hi = toNum(f.est_rate_high)
      const half = toNum(f.est_rate_band)
      const text = lo !== null && hi !== null
        ? `${fmtPct(lo)} ~ ${fmtPct(hi)}`
        : half !== null ? `±${fmtNum(half)} pp` : '—'
      return <td key={k} className="num col-band"><span className="cell-band" title={text}>{text}</span></td>
    }
    case 'nav': return (
      <td key={k} className="num">
        {fmtNav(f.actual?.nav ?? pos?.nav)}
        {isMutualFund(f.code) && f.actual?.date ? <small className="cell-valuation-date">净值日 {f.actual.date}</small> : null}
      </td>
    )
    case 'market_val': return (
      <td key={k} className="num">
        {pos ? mm(fmtMoney(pos.market_val)) : '—'}
        {deps.showWeightWithAmount && pos ? <small className="cell-pnl-secondary" title="持仓占比">占比 {formatWeight(pos)}</small> : null}
      </td>
    )
    case 'today': {
      // v1.6.0:加 kind 小标记 "确认"/"预估"(43 持仓里不同来源差异极大,统一叫"当日收益"误导);
      // v1.6.1:tooltip 走 utils.dailyPnlTooltip,文案集中维护(stale → 提示最近 NAV 日期等)。
      // v1.6.12 P0:官方确认且 estimated 同时存在时,行内附「误差 ±¥X.XX」小字 —— 用户能立刻
      //   评估"今天估准了吗",不用进详情抽屉。daily_pnl_error = estimated - official(后端给值)。
      // v1.6.57:cleared_today 虚拟行(今日清仓+今日有 sell)挂「今日已卖」chip,
      //   优先级最高(不显示"确认/预估"),提示用户这是 sell 当日浮动而非持仓收益。
      const { daily: td, isCleared, text, label, tag: tagText } = todayDisplay(pos, deps.mask)
      // v1.12.16 D02:清仓行主值为空但这笔卖出已按净值日计入今日预估时，金额下补一行说明。
      const clearedNote = isCleared ? clearedPreviewNote(pos) : null
      const errText = todayErrorText(pos, deps.mask)

      // 最近确认 10-16),金额右缘随之参差；分行后各行金额右缘对齐，与涨跌幅、持有收益列的两行式一致。
      const statusTag = isCleared ? (
        <span className="tag tag-pnl-cleared" title={clearedTodayTitle(pos)}>{label}</span>
      ) : td.kind && deps.onOpenDailyPnl ? (
        <button
          type="button"
          className={`tag ${dailyPnlTagClass(td)} tag-btn`}
          title={`${dailyPnlTooltip(pos)} · 点击查看我的收益`}
          onClick={(e) => { e.stopPropagation(); deps.onOpenDailyPnl?.(f) }}
        >{tagText}</button>
      ) : td.kind ? (
        <span className={`tag ${dailyPnlTagClass(td)}`} title={dailyPnlTooltip(pos)}>{tagText}</span>
      ) : tagText ? <span className="tag tag-pnl-missing" title={dailyPnlTooltip(pos)}>{tagText}</span> : null
      // review-fix(codex P3):误差也做成 button 进「我的收益」,与 确认/预估 标签一致。
      const errTag = errText === null ? null : deps.onOpenDailyPnl ? (
        <button
          type="button"
          className="tag tag-est-error tag-btn"
          title="今日收益误差 = 盘中预估 − 官方确认(元);+ 表示估高,- 表示估低 · 点击看时间线"
          onClick={(e) => { e.stopPropagation(); deps.onOpenDailyPnl?.(f) }}
        >{errText}</button>
      ) : (
        <span className="tag tag-est-error" title="今日收益误差 = 盘中预估 − 官方确认(元);+ 表示估高,- 表示估低">{errText}</span>
      )
      return (
        <td key={k} className={`num ${td.value !== null ? dirClass(td.value) : ''}`}>
          {text}

          {statusTag || errTag ? <span className="cell-pnl-tag-line">{statusTag}{errTag}</span> : null}
          {clearedNote ? (
            <small className="cell-cleared-preview" title={clearedPreviewTitle(clearedNote)}>{clearedPreviewText(clearedNote, mm)}</small>
          ) : null}
        </td>
      )
    }
    case 'pnl': {
      const { cls, text } = pnlDisplay(pos, deps.profitAmt, deps.mask)
      const secondary = pnlDisplay(pos, !deps.profitAmt, deps.mask)
      return <td key={k} className={`num ${cls}`} title="持有收益仅使用官方净值；排序跟随收益显示偏好">
        <span>{text}</span>
        {pos ? <small className="cell-pnl-secondary">{secondary.text}</small> : null}
      </td>
    }
    case 'weight': return <td key={k} className="num muted">{pos ? formatWeight(pos) : '—'}</td>
    case 'total_cost': return <td key={k} className="num">{pos ? mm(fmtMoney(pos.total_cost)) : '—'}</td>
  }
}

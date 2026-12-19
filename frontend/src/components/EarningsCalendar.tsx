import { Fragment, useCallback, useEffect, useId, useMemo, useState } from 'react'
import { ApiError, api } from '../api/client'
import type {
  MonthlyEarningsApproxFund,
  MonthlyEarningsApproxReason,
  MonthlyEarningsMonth,
  MonthlyEarningsPayload,
  MonthlyEarningsResult,
  MonthlyEarningsYear,
} from '../api/types'
import { bjtYear } from '../businessDate'
import Modal from './Modal'
import { maskMoney, useMask } from './MaskContext'
import { dirClass, fmtMD, isMutualFund } from '../format'
import { LOAD_TIMEOUT_MS } from '../pages/funds/constants'
import { signed } from '../pages/funds/utils'

export const MONTHLY_EARNINGS_URL = '/api/portfolio/earnings/monthly'
/** 校准超过这个时长仍未完成只转入「较慢」提示；前端继续轮询，后台算完自动显示。 */
const SLOW_HINT_MS = LOAD_TIMEOUT_MS
const DEFAULT_POLL_MS = 2000
const MIN_POLL_MS = 1000
/** 缺失 / 待公布日期列表最多直接列出的天数，其余折成「等 N 天」。 */
const DATE_LIST_LIMIT = 3

// 收益日历(v1.12.12):月度收益完全由后端按官方净值日、真实历史份额逐日计算并标好完整性。
// 前端不再用资产快照的「市值变化 − 成本变化」兜底 —— 那是浮动盈亏变化，卖出兑现会被算成
// 亏损、旧快照还缺已清仓基金，金额可能与真实收益方向相反。没有可靠结果时只显示「待校准」。

function isStringArray(value: unknown): value is string[] {
  return Array.isArray(value) && value.every((item) => typeof item === 'string')
}

function isResult(value: unknown): value is MonthlyEarningsResult {
  if (!value || typeof value !== 'object') return false
  const result = value as MonthlyEarningsResult
  return typeof result.computed_at === 'string'
    && Array.isArray(result.months) && Array.isArray(result.years)
    && Array.isArray(result.approximate_funds)
    && result.approximate_funds.every((fund) => fund && typeof fund.code === 'string' && isStringArray(fund.reasons))
    && isStringArray(result.unavailable_codes) && isStringArray(result.stale_codes)
    && result.months.every((month) => month && typeof month.month === 'string'
      && isStringArray(month.missing_dates) && isStringArray(month.pending_dates)
      && isStringArray(month.approximate_codes) && isStringArray(month.missing_codes))
    && result.years.every((year) => year && typeof year.year === 'string' && isStringArray(year.partial_months))
}

export function isMonthlyEarningsPayload(value: unknown): value is MonthlyEarningsPayload {
  if (!value || typeof value !== 'object') return false
  const payload = value as MonthlyEarningsPayload
  return ['ready', 'refreshing', 'calibrating', 'failed'].includes(payload.state)
    && (payload.result === null || isResult(payload.result))
}

function computedClock(iso: string | undefined): string {
  if (!iso) return ''
  const time = new Date(iso)
  if (Number.isNaN(time.getTime())) return ''
  return time.toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  })
}

function datesText(dates: string[], limit = DATE_LIST_LIMIT): string {
  const shown = dates.slice(0, limit).map(fmtMD).join('、')
  return dates.length > limit ? `${shown} 等 ${dates.length} 天` : shown
}

// 近似基金按原因分组说明：每组一句标题，组内只列基金与份数(份数两位小数，隐私模式同样遮罩)。
const APPROX_GROUPS: {
  reason: MonthlyEarningsApproxReason
  title: string
  shares?: (fund: MonthlyEarningsApproxFund) => number | null
}[] = [
  {
    reason: 'transactions_do_not_reconcile',
    title: '流水与当前份额对不上，按已记流水计算、差额未计入',
    shares: (fund) => fund.residual_shares,
  },
  {
    reason: 'opening_shares_inferred',
    title: '建仓日期初份额由当前份额减已记流水倒推（已计入）',
    shares: (fund) => fund.opening_shares,
  },
  { reason: 'cash_flow_date_adjusted', title: '有流水日期不是净值日，已顺延到下一净值日' },
]

function approxFundText(
  fund: MonthlyEarningsApproxFund,
  shares: number | null | undefined,
  mask: (text: string) => string,
): string {
  const label = fund.name && fund.name !== fund.code ? `${fund.name}（${fund.code}）` : fund.code
  return shares == null ? label : `${label}${mask(shares.toFixed(2))} 份`
}

function monthNote(month: MonthlyEarningsMonth): string {
  if (month.status === 'partial') return '部分确认'
  if (month.status === 'in_progress') {
    return month.confirmed_through ? `截至 ${fmtMD(month.confirmed_through)}` : '待公布'
  }
  return ''
}

function monthDetails(month: MonthlyEarningsMonth, limit = Infinity): string[] {
  const parts: string[] = []
  if (month.missing_dates.length) {
    const funds = month.missing_codes.length ? `（${month.missing_codes.join('、')}）` : ''
    parts.push(month.missing_codes.some(isMutualFund)
      ? `${datesText(month.missing_dates, limit)}${funds}的净值或分红依据不足，合计只含已确认部分`
      : `缺少官方净值：${datesText(month.missing_dates, limit)}${funds}，合计只含已确认部分`)
  }
  if (month.pending_dates.length) parts.push(`尚未公布：${datesText(month.pending_dates, limit)}`)
  if (month.approximate) parts.push(`近似收益涉及：${month.approximate_codes.join('、')}`)
  return parts
}

function yearConfirmedThrough(months: MonthlyEarningsMonth[]): string | null {
  for (let index = months.length - 1; index >= 0; index -= 1) {
    if (months[index].confirmed_through) return months[index].confirmed_through
  }
  return null
}

export default function EarningsCalendar({ onClose, embedded = false }: {
  onClose: () => void
  embedded?: boolean
}) {
  const mm = maskMoney(useMask())
  const [payload, setPayload] = useState<MonthlyEarningsPayload | null>(null)
  const [requestFailed, setRequestFailed] = useState(false)
  const [slow, setSlow] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const [selectedYear, setYear] = useState<number | null>(null)
  const [expandedKey, setExpandedKey] = useState<string | null>(null)
  const detailId = useId()
  const changeYear = (next: number) => {
    setYear(next)
    setExpandedKey(null)
  }

  useEffect(() => {
    let alive = true
    let pollTimer: number | undefined
    const controller = new AbortController()
    setRequestFailed(false)
    setSlow(false)
    const slowTimer = window.setTimeout(() => { if (alive) setSlow(true) }, SLOW_HINT_MS)
    const settle = () => {
      window.clearTimeout(slowTimer)
      setSlow(false)
    }
    const load = (refresh: boolean) => {
      api.get<MonthlyEarningsPayload>(refresh ? `${MONTHLY_EARNINGS_URL}?refresh=1` : MONTHLY_EARNINGS_URL, {
        signal: controller.signal,
      })
        .then((next) => {
          if (!alive) return
          if (!isMonthlyEarningsPayload(next)) throw new Error('月度收益数据格式无效')
          setPayload(next)
          if (next.state === 'calibrating' || next.state === 'refreshing') {
            // 后台仍在计算：按服务端建议间隔继续读取，不设放弃上限；关闭弹层即停止。
            const delay = Math.max(MIN_POLL_MS, next.retry_after_ms ?? DEFAULT_POLL_MS)
            pollTimer = window.setTimeout(() => load(false), delay)
          } else {
            settle()
          }
        })
        .catch((error: unknown) => {
          if (!alive || controller.signal.aborted) return
          // 401 已由 api client 跳登录。
          if (error instanceof ApiError && error.status === 401) return
          settle()
          setRequestFailed(true)
        })
    }
    load(attempt > 0)
    return () => {
      alive = false
      controller.abort()
      window.clearTimeout(pollTimer)
      window.clearTimeout(slowTimer)
    }
  }, [attempt])

  const retry = useCallback(() => setAttempt((n) => n + 1), [])

  const result = payload?.result ?? null
  const state = payload?.state ?? null
  const polling = state === 'calibrating' || state === 'refreshing'
  const failed = requestFailed || state === 'failed'
  const months = useMemo(
    () => new Map((result?.months ?? []).map((month) => [month.month, month])),
    [result],
  )
  const currentYear = bjtYear()
  const years = [...new Set([currentYear, ...(result?.years ?? [])
    .map((item) => Number(item.year)).filter((y) => Number.isInteger(y) && y > 0 && y <= currentYear)])]
    .sort((a, b) => a - b)
  const year = selectedYear != null && years.includes(selectedYear) ? selectedYear : currentYear
  const yearIndex = years.indexOf(year)
  const yearMonths = useMemo(
    () => (result?.months ?? []).filter((month) => month.month.startsWith(`${year}-`)),
    [result, year],
  )
  const expandedMonth = yearMonths.find((month) => month.month === expandedKey)
  const expandedDetails = expandedMonth ? monthDetails(expandedMonth) : []
  const expandedNumber = expandedMonth ? Number(expandedMonth.month.slice(5)) : 0
  // 在选中月份所在行的下面展开整行，窄屏也能读完基金代码和日期。
  const rowEnd = Math.ceil(expandedNumber / 3) * 3
  const yearInfo: MonthlyEarningsYear | null = result?.years.find((item) => item.year === String(year)) ?? null
  const confirmedThrough = result?.confirmed_through ? fmtMD(result.confirmed_through) : ''
  const computedAt = computedClock(result?.computed_at)

  const status = !payload && !requestFailed ? (
    <div className="cal-load-status" role="status" data-testid="earnings-loading">
      <span className="cal-spinner" aria-hidden="true" />
      <span className="cal-load-copy">
        <b>正在读取月度收益…</b>
      </span>
    </div>
  ) : !result && failed ? (
    <div className="cal-load-status is-error" role="alert" data-testid="earnings-failed">
      <span className="cal-load-icon" aria-hidden="true">⚠</span>
      <span className="cal-load-copy">
        <b>真实份额校准未完成</b>
      </span>
      <button type="button" className="btn btn-sm" onClick={retry}>重试校准</button>
    </div>
  ) : !result && polling ? (
    <div className={`cal-load-status${slow ? ' is-slow' : ''}`} role="status" data-testid={slow ? 'earnings-slow' : 'earnings-calibrating'}>
      <span className="cal-spinner" aria-hidden="true" />
      <span className="cal-load-copy">
        <b>{slow ? '真实份额校准较慢，仍在进行…' : '正在按真实历史份额校准…'}</b>
        <small>正在逐日核对持仓份额和官方净值，完成后自动显示结果，无需刷新。</small>
      </span>
    </div>
  ) : result && failed ? (
    <div className="cal-load-status is-error" role="alert" data-testid="earnings-stale">
      <span className="cal-load-icon" aria-hidden="true">⚠</span>
      <span className="cal-load-copy">
        <b>本次更新失败</b>
        <small>显示 {computedAt} 的结果{confirmedThrough ? ` · 确认至 ${confirmedThrough}` : ''}</small>
      </span>
      <button type="button" className="btn btn-sm" onClick={retry}>重试校准</button>
    </div>
  ) : result && polling ? (
    <div className={`cal-load-status${slow ? ' is-slow' : ''}`} role="status" data-testid="earnings-refreshing">
      <span className="cal-spinner" aria-hidden="true" />
      <span className="cal-load-copy">
        <b>{slow ? '正在更新，净值接口响应较慢…' : '正在更新…'}</b>
        <small>显示 {computedAt} 的结果{confirmedThrough ? ` · 确认至 ${confirmedThrough}` : ''}</small>
      </span>
    </div>
  ) : null

  const partialMonths = yearMonths.filter((month) => month.status === 'partial')
  // 只列当年月份里实际涉及的近似基金：后来才买入的基金不出现在更早年份的说明里。
  const yearApproxCodes = new Set(yearMonths.flatMap((month) => month.approximate_codes))
  const approximateFunds = (result?.approximate_funds ?? []).filter((fund) => yearApproxCodes.has(fund.code))
  const totalLabel = !result ? '合计'
    : yearInfo?.status === 'partial' ? '已确认部分合计'
    : yearInfo?.status === 'in_progress' && yearConfirmedThrough(yearMonths)
      ? `合计（截至 ${fmtMD(yearConfirmedThrough(yearMonths))}）`
      : '合计'

  const content = (
    <>
      {status}
      <div className="cal-head">
        <button className="btn btn-sm" disabled={yearIndex === 0} onClick={() => changeYear(years[yearIndex - 1])} aria-label="上一年">‹</button>
        <span className="cal-year">{year} 年</span>
        <button className="btn btn-sm" disabled={yearIndex === years.length - 1} onClick={() => changeYear(years[yearIndex + 1])} aria-label="下一年">›</button>
      </div>
      <div className="cal-total" data-testid="earnings-year-total">
        {!result ? (
          <>合计 <b className="cal-pending">待校准</b></>
        ) : yearInfo && yearInfo.pnl !== null ? (
          <>
            {totalLabel} <b className={dirClass(yearInfo.pnl)}>{mm(signed(yearInfo.pnl))}</b>
            {yearInfo.approximate ? <span className="cal-badge">含近似</span> : null}
          </>
        ) : (
          <>{yearInfo ? '合计' : '该年暂无收益记录'} <b>—</b></>
        )}
      </div>
      <div className={`cal-grid${result ? '' : ' is-pending'}`}>
        {Array.from({ length: 12 }, (_, i) => i + 1).map((mn) => {
          const key = `${year}-${String(mn).padStart(2, '0')}`
          const month = months.get(key)
          const note = month ? monthNote(month) : ''
          const title = month ? monthDetails(month, 5).join('；') : ''
          const Cell = title ? 'button' : 'div'
          const expanded = key === expandedKey
          return (
            <Fragment key={key}>
              <Cell
                className={`cal-cell${month?.status === 'partial' ? ' is-partial' : ''}${month?.approximate ? ' is-approx' : ''}`}
                data-testid={`earnings-month-${mn}`}
                {...(title ? {
                  type: 'button' as const,
                  title,
                  'aria-expanded': expanded,
                  'aria-controls': expanded ? detailId : undefined,
                  onClick: () => setExpandedKey(expanded ? null : key),
                } : {})}
              >
                <span className="cal-m">{mn}月</span>
                <span className={`cal-v ${month && month.pnl !== null ? dirClass(month.pnl) : ''}`}>
                  {month && month.pnl !== null ? mm(signed(month.pnl)) : '—'}
                </span>
                {note || month?.approximate ? (
                  <span className="cal-note">
                    {note}
                    {month?.approximate ? <span className="cal-badge">近似</span> : null}
                  </span>
                ) : null}
              </Cell>
              {mn === rowEnd && expandedDetails.length > 0 && (
                <div className="cal-month-detail" id={detailId} role="region" aria-label={`${expandedNumber}月收益说明`}>
                  <b>{expandedNumber}月收益说明</b>
                  {expandedDetails.map((detail) => <p key={detail}>{detail}</p>)}
                </div>
              )}
            </Fragment>
          )
        })}
      </div>
      {!!result?.nav_only_excluded_count && (
        <p className="form-note">收益日历未纳入 {result.nav_only_excluded_count} 只互认基金</p>
      )}
      {partialMonths.length > 0 ? (
        <p className="form-note" data-testid="earnings-partial-note">
          部分确认：
          {partialMonths.map((month) => `${Number(month.month.slice(5))}月（${datesText(month.missing_dates)}）`).join('；')}。
        </p>
      ) : null}
      {result && result.stale_codes.length > 0 ? (
        <p className="form-note" data-testid="earnings-stale-note">
          {result.stale_codes.join('、')} 官方净值未刷新，近期暂未计入。
        </p>
      ) : null}
      {approximateFunds.length > 0 ? (
        <details className="cal-approx-detail" data-testid="earnings-approx-detail">
          <summary>近似收益涉及 {approximateFunds.length} 只基金</summary>
          {APPROX_GROUPS.map((group) => {
            const funds = approximateFunds.filter((fund) => fund.reasons.includes(group.reason))
            return funds.length > 0 ? (
              <p key={group.reason} data-testid={`earnings-approx-${group.reason}`}>
                <b>{group.title}：</b>
                {funds.map((fund) => approxFundText(fund, group.shares?.(fund), mm)).join('；')}。
              </p>
            ) : null
          })}
        </details>
      ) : null}
    </>
  )
  return embedded ? content : (
    <Modal title="月度收益" onClose={onClose} footer={<button className="btn" onClick={onClose}>关闭</button>}>
      {content}
    </Modal>
  )
}

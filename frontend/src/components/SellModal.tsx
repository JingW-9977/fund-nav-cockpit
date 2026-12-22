import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { api } from '../api/client'
import type { Num } from '../api/types'
import { feeRateConversion, fmtNum, isMutualFund, toNum } from '../format'
import { formatDecimal, multiplyDecimal, parseDecimal, roundDecimal } from '../decimal'
import Modal from './Modal'
import { sellFeeClause, type SellFeeResp } from './sellFee'
import { bjtHour, bjtToday, type CutoffMode, type FindWorkdayResp } from './tradeCutoff'
import {
  newRequestKey, planSubmit, rememberSubmit, REPLAYED_NOTE, submitFailed, submitSucceeded, tradeErrorMessage,
} from './tradeSubmit'

// v1.6.36 北京时间与下单时段工具(bjtToday / bjtHour / CutoffMode)v1.12.22 起抽到 ./tradeCutoff,与买入待结算共用。
type DateResolveState = 'resolving' | 'auto_ready' | 'auto_failed' | 'manual_ready' | 'manual_empty'

interface Props {
  code: string
  name: string
  shares?: Num // 当前持仓份额(用于快捷份额换算与提示)
  /** 批次资料不全:不填费率时赎回费只能近似估算。只提示，不要求填写、不拦提交。 */
  feeApprox?: boolean
  onClose: () => void
  // v1.6.4:onDone 接 summary 字符串(基金名 + 卖出份额或"全部"),给父组件做 toast。
  onDone: (summary?: string) => void
}

// 预览和提交使用相同的十进制百分比，按服务端的份额精度舍入。
const FRACTIONS = [
  { label: '1/4', pct: 25 },
  { label: '1/3', pct: 100 / 3 },
  { label: '1/2', pct: 50 },
]

export default function SellModal({ code, name, shares: held, feeApprox = false, onClose, onDone }: Props) {
  // a11y(v1.6.28 #10):label↔input 显式关联(htmlFor/id),读屏点 label 聚焦对应输入框。
  const uid = useId()
  const mutual = isMutualFund(code)
  const curShares = toNum(held)
  const [shares, setShares] = useState('')
  const [all, setAll] = useState(false)
  // v1.6.21:点了比例 chip 时记 {label, pct},提交走 percent 模式;手动改份额 / 点全部时清空回 shares 模式。
  const [picked, setPicked] = useState<{ label: string; pct: number } | null>(null)
  const [nav, setNav] = useState('')
  const [date, setDate] = useState('')
  const [feeRate, setFeeRate] = useState('')
  const [tiered, setTiered] = useState(false)
  const [confirmDays, setConfirmDays] = useState('')
  const [steps, setSteps] = useState([{ start: '0', rate: '' }])
  const byChannel = mutual && tiered
  const editStep = (i: number, key: 'start' | 'rate', value: string) =>
    setSteps((all) => all.map((s, j) => i === j ? { ...s, [key]: value } : s))
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // v1.14.3:这次打开弹窗的去重标识，重试沿用(超时 / 断网后服务端可能已记账，见 ./tradeSubmit)。
  const [requestKey] = useState(newRequestKey)
  // v1.6.36:下单时段(决定 sell_date 是 today 还是下一交易日)。智能默认按 BJT 时间:
  //   15:00 前选「before15」(sell_date=today,T 日 NAV 成交)
  //   15:00 后选「after15」(sell_date=下一交易日,按下一交易日 NAV 成交)
  // mount 时 useEffect 调 /api/calendar/find-workday 算 date;用户切 mode 也 sync;
  // 用户手动改 date input 后 mode 仍可再覆盖(切 mode 是显式动作,以最后操作为准)。
  const [cutoffMode, setCutoffMode] = useState<CutoffMode>(() => bjtHour() < 15 ? 'before15' : 'after15')
  const [cutoffFallback, setCutoffFallback] = useState(false)
  const [dateResolveState, setDateResolveState] = useState<DateResolveState>('resolving')
  // v1.12.22(Review R4 同类):手改成交日即取消在途请求，晚到的自动结果不得覆盖手填日期。
  const resolveRef = useRef<AbortController | null>(null)
  const manualDateRef = useRef(false)
  const futureDate = !!date && date > bjtToday()

  // 未来成交日只能走 pending；清掉用户此前填入的即时净值，避免提交后才收到后端拒绝。
  useEffect(() => {
    if (futureDate && nav.trim()) {
      setNav('')
      setError('未来成交日将按待结算处理，卖出净值已清空')
    }
  }, [futureDate, nav])

  useEffect(() => {
    let cancelled = false
    const controller = new AbortController()
    resolveRef.current = controller
    manualDateRef.current = false
    const delta = cutoffMode === 'before15' ? 0 : 1
    // 切换时段后旧日期立即失效，避免用户在新请求返回前把上一模式日期提交出去。
    setDate('')
    setCutoffFallback(false)
    setDateResolveState('resolving')
    api.get<FindWorkdayResp>(`/api/calendar/find-workday?from=${bjtToday()}&delta=${delta}${mutual ? '&mutual=true' : ''}`, { signal: controller.signal })
      .then(r => {
        if (cancelled || manualDateRef.current) return
        if (!/^\d{4}-\d{2}-\d{2}$/.test(r.date)) throw new Error('invalid workday response')
        setDate(r.date)
        setCutoffFallback(r.fallback)
        setDateResolveState('auto_ready')
      })
      .catch(() => {
        if (cancelled || manualDateRef.current) return
        // 成交日决定结算 NAV，不能回退给后端按 today_bjt() 猜；失败后要求用户手动选日期。
        setDateResolveState('auto_failed')
      })
    return () => {
      cancelled = true
      controller.abort()
      if (resolveRef.current === controller) resolveRef.current = null
    }
  }, [cutoffMode, mutual])

  const pickFraction = (f: typeof FRACTIONS[number]) => {
    setAll(false)
    setPicked({ label: f.label, pct: f.pct })
    // 输入框显示预览份额(仅展示);真正卖出份额由后端按 percent 精确算。curShares 未知时留空。
    const amount = parseDecimal(String(held))
    const pct = parseDecimal(String(f.pct))
    if (!amount || !pct) return setShares('')
    const product = multiplyDecimal(amount, pct)
    setShares(formatDecimal(roundDecimal({ ...product, scale: product.scale + 2 }, 2)))
  }

  const submit = useCallback(async () => {
    if (dateResolveState === 'resolving') {
      setError('正在计算成交日期，请稍候')
      return
    }
    if (!date) {
      setError(dateResolveState === 'auto_failed'
        ? '自动计算成交日期失败，请手动选择后再提交'
        : '成交日期已清空，请重新选择后再提交')
      return
    }
    // v1.6.35:nav 可选 — 留空走待结算分支(后端 sell_fund payload.nav is None → pending_sells 入队)
    if (nav.trim()) {
      const nN = Number(nav)
      if (!Number.isFinite(nN) || nN <= 0) {
        setError('卖出净值需为大于 0 的数字')
        return
      }
    }
    if (mutual && !byChannel && !feeRate.trim()) {
      setError('互认卖出按渠道回单填写赎回费率，免手续费填 0')
      return
    }
    if (!byChannel && feeRate) {
      const fN = Number(feeRate)
      if (!Number.isFinite(fN) || fN < 0 || fN >= 1) {
        setError('赎回费率需为 0 ~ 1 之间(如 0.005 = 0.5%)')
        return
      }
    }
    if (!/^\d{4}-\d{2}-\d{2}$/.test(date)) {
      setError('日期格式应为 YYYY-MM-DD')
      return
    }
    if (futureDate && nav.trim()) {
      setError('未来成交日只能留空净值，按净值公布后自动结算')
      return
    }
    // v1.6.51:原 v1.6.35「全部清仓必填 nav」拦截已删 —— 全清 + 留空净值现与部分卖出同路径,
    //   不发 nav 字段 → 后端入 pending_sells(is_clear=true)等净值公布自动结算。根因(结算抹
    //   cost 误伤后续加仓)已在 core/engine/monitor.py _settle_pending_sells 治本(仅当结算时
    //   shares≈0 才抹 cost)。下方 isPending 分支已为全清 pending 备好 toast 文案。
    // v1.6.35:nav 留空时不发字段 → 后端 SellPayload.nav 为 None → 进入 pending_sells 队列
    const body: Record<string, unknown> = {
      nav: nav.trim() ? nav : undefined, date,
      // 自动成交日附带所选时段；手改过的日期不附时段，由后端按今天 / 下一交易日校验，避免日期与时段互相矛盾。
      cutoff_mode: dateResolveState === 'auto_ready' ? cutoffMode : undefined,
      redeem_fee_rate: byChannel ? undefined : feeRate || undefined,
    }
    if (byChannel) {
      if (!/^([0-9]|10)$/.test(confirmDays)) {
        setError('填写渠道确认周期 T+N，N 取 0 到 10 的整数')
        return
      }
      if (steps.some((s, i) => !/^\d{1,5}$/.test(s.start) || Number(s.start) > 36500 ||
        (i > 0 && Number(s.start) <= Number(steps[i - 1].start)) ||
        !/^(?:0|0?\.\d{1,8})$/.test(s.rate))) {
        setError('核对每档的起始天数和费率。天数从 0 递增，费率用小数，免手续费填 0')
        return
      }
      body.mutual_fee_schedule = {
        confirm_days: Number(confirmDays),
        tiers: steps.map((s) => ({ start_days: Number(s.start), rate: s.rate })),
      }
    }
    if (all) {
      body.all = true
    } else if (picked) {
      // v1.6.21:比例 chip → 发 percent,服务端 resolve_sell_shares 按 old_shares*percent/100 精确算份额。
      // percent ≤ 50(chip 最大 1/2),恒在持仓内,无需上限校验。
      body.percent = picked.pct
    } else {
      if (!shares.trim()) { setError('请填写卖出份额,或点「全部」'); return }
      const sN = Number(shares)
      if (!Number.isFinite(sN) || sN <= 0) {
        setError('卖出份额需为大于 0 的数字')
        return
      }
      body.shares = shares
    }
    // 内容与本地记着的某笔提交相同就沿用那笔的标识(提交途中刷新、超时后重开弹窗再原样重提，仍算同一笔);
    //   发出之前先记下，请求返回前页面没了也认得回来。
    const plan = planSubmit('sell', code, body, requestKey, undefined, dateResolveState === 'auto_ready')
    if (plan.body.date !== date) {
      manualDateRef.current = true
      setDate(String(plan.body.date))
      setDateResolveState('manual_ready')
      setError(`上次 ${plan.body.date} 的相同卖出结果未知，已恢复原日期。再次确认会先核对上次记录。`)
      return
    }
    // 已落账的卖出会使可用份额减少。先让服务端核对原请求，新卖出仍在本地检查上限。
    if (!plan.retry && !all && !picked && curShares !== null && Number(shares) > curShares + 1e-6) {
      setError(`卖出份额 ${shares} 超过当前持仓 ${fmtNum(curShares, 2)} 份;请点「全部」或调小份额`)
      return
    }
    rememberSubmit('sell', code, plan)
    setSubmitting(true)
    setError(null)
    try {
      const resp = await api.post<SellFeeResp & { replayed?: boolean }>(
        `/api/funds/${code}/sell`, plan.body, { idempotencyKey: plan.key, idempotencyRetry: plan.retry })
      submitSucceeded('sell', code, plan)
      // v1.6.4:成功 summary —— 全部 / 具体份额。金额由后端清算,这里只给"卖了多少"。
      // v1.6.35:nav 留空时走待结算分支,prefix ⏳ + 动词改"已记录待结算赎回" + 尾部追"(等净值自动结算)";
      //   all 分支 immediate 仍用现状文案"全部清仓",pending 用"全部赎回 · 等净值确认"避免"了结"语感。
      // v1.6.36:tail 从 "(T+1 算金额)" 改为 "(等净值自动结算)" 去 T+1 术语歧义(避免被理解为
      //   T+1 日 NAV — 实际是按 sell_date 当日 NAV 算, 结算时点在 T+1)。
      const isPending = !nav.trim()
      const verb = isPending ? '已记录待结算赎回' : '已卖出'
      const prefix = isPending ? '⏳' : '✓'
      const tail = isPending ? '(等净值自动结算)' : ''
      const allClause = isPending ? '全部赎回 · 等净值确认' : '全部清仓'
      // 卖出时锁定的赎回费率与依据(后端按本基金费率表 + 先进先出批次计算);非精确依据附一句说明。
      const feeClause = sellFeeClause(resp)
      const summary = all
        ? `${prefix} ${verb} ${name} · ${allClause}${tail}${feeClause}`
        : picked
          ? `${prefix} ${verb} ${name} · ${picked.label}${shares ? `（约 ${shares} 份）` : ''}${tail}${feeClause}`
          : `${prefix} ${verb} ${name} · ${shares} 份${tail}${feeClause}`
      // v1.14.3:重试命中已记录的那一笔(服务端没有再写)时附一句说明
      onDone(resp?.replayed ? `${summary}${REPLAYED_NOTE}` : summary)
    } catch (e) {
      // v1.14.3:没收到回应(超时 / 断网 / 5xx)与明确失败分开提示;401 由会话层处理
      submitFailed('sell', code, plan, e)
      const message = tradeErrorMessage(e, '卖出')
      if (message !== null) setError(message)
    } finally {
      setSubmitting(false)
    }
  }, [code, name, all, picked, shares, nav, date, dateResolveState, feeRate, curShares, cutoffMode, futureDate, onDone, requestKey, mutual, byChannel, confirmDays, steps])

  return (
    <Modal
      title={`卖出 · ${name}`}
      onClose={onClose}
      busy={submitting}
      onSubmit={() => void submit()}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={submitting}>取消</button>
          <button type="submit" className="btn btn-primary" onClick={(e) => { e.preventDefault(); void submit() }} disabled={submitting || dateResolveState === 'resolving' || !date}>
            {submitting ? '提交中…' : dateResolveState === 'resolving' ? '计算成交日…' : '确认卖出'}
          </button>
        </>
      }
    >
      {mutual && <div className="form-note">按销售渠道回单记账。日期参考内地和香港共同交易日，核对渠道截止时间、实际成交日和费率后再记录。待结算卖出将先扣份额。</div>}
      <div className="form-row">
        <label className="form-label" htmlFor={`${uid}-shares`}>卖出份额</label>
        <div className="chip-row">
          {FRACTIONS.map((f) => (
            <button
              key={f.label}
              type="button"
              className={picked?.pct === f.pct ? 'frac-chip on' : 'frac-chip'}
              aria-pressed={picked?.pct === f.pct}
              disabled={curShares === null}
              onClick={() => pickFraction(f)}
            >{f.label}</button>
          ))}
          <button
            type="button"
            className={all ? 'frac-chip on' : 'frac-chip'}
            onClick={() => { setAll((v) => !v); setShares(''); setPicked(null) }}
            aria-pressed={all}
          >全部</button>
        </div>
        <input
          id={`${uid}-shares`}
          className="input"
          type={all ? 'text' : 'number'}
          step="0.01"
          min="0"
          {...(curShares !== null && !all ? { max: String(curShares) } : {})}
          value={all ? '全部卖出' : shares}
          onChange={(e) => { setAll(false); setPicked(null); setShares(e.target.value) }}
          placeholder="输入卖出份额"
          inputMode="decimal"
          disabled={all}
        />
        {curShares !== null ? <div className="form-hint muted">当前持仓 {fmtNum(curShares, 2)} 份</div> : null}
      </div>
      <div className="form-row">
        <label className="form-label" htmlFor={`${uid}-nav`}>卖出净值(留空则待结算)</label>
        <input id={`${uid}-nav`} className="input" type="number" step={mutual ? 'any' : '0.0001'} min="0" value={nav} onChange={(e) => setNav(e.target.value)} placeholder="确认净值" inputMode="decimal" disabled={futureDate} />
        {futureDate ? <div className="form-hint muted">未来成交日只能待结算</div> : null}
      </div>
      <div className="form-row">
        <label className="form-label">下单时段</label>
        <div className="chip-row" role="radiogroup" aria-label="下单时段">
          <button
            type="button"
            role="radio"
            aria-checked={cutoffMode === 'before15'}
            className={cutoffMode === 'before15' ? 'frac-chip on' : 'frac-chip'}
            onClick={() => setCutoffMode('before15')}
          >{mutual ? '渠道截止前' : '15:00 前'}</button>
          <button
            type="button"
            role="radio"
            aria-checked={cutoffMode === 'after15'}
            className={cutoffMode === 'after15' ? 'frac-chip on' : 'frac-chip'}
            onClick={() => setCutoffMode('after15')}
          >{mutual ? '渠道截止后' : '15:00 后'}</button>
        </div>
        {cutoffFallback ? <div className="form-hint muted">⚠ 节假日数据未覆盖，请核对日期</div> : null}
      </div>
      <div className="form-grid">
        <div className="form-row">
          <label className="form-label" htmlFor={`${uid}-date`}>成交日期</label>
          <input
            id={`${uid}-date`}
            className="input"
            type="date"
            value={date}
            aria-describedby={`${uid}-date-status`}
            onChange={(e) => {
              const value = e.target.value
              manualDateRef.current = true
              resolveRef.current?.abort()
              setDate(value)
              setDateResolveState(value ? 'manual_ready' : 'manual_empty')
            }}
          />
          <div
            id={`${uid}-date-status`}
            className={`form-hint${dateResolveState === 'auto_failed' || dateResolveState === 'manual_empty' ? ' form-error' : ' muted'}`}
            role={dateResolveState === 'auto_failed' || dateResolveState === 'manual_empty' ? 'alert' : 'status'}
          >
            {dateResolveState === 'resolving'
              ? '正在计算成交日期…'
              : dateResolveState === 'auto_failed'
                ? '自动计算失败，请手动选择成交日期'
                : dateResolveState === 'manual_empty'
                  ? '请选择成交日期'
                  : ''}
          </div>
        </div>
        <div className="form-row">
          {mutual && <label className="form-label form-label-check">
            <input type="checkbox" checked={tiered} onChange={(e) => setTiered(e.target.checked)} />
            按渠道费率表先进先出
          </label>}
          {!byChannel && <>
          <label className="form-label" htmlFor={`${uid}-fee`}>{mutual ? '赎回费率' : '赎回费率(可选)'}</label>
          <input id={`${uid}-fee`} className="input" type="number" step="0.0001" min="0" max="1" value={feeRate} onChange={(e) => setFeeRate(e.target.value)} placeholder="如 0.005" inputMode="decimal" aria-describedby={`${uid}-fee-conv ${uid}-fee-hint`} />
          <div id={`${uid}-fee-conv`} className="form-hint fee-convert" aria-live="polite">{feeRateConversion(feeRate, '0.005')}</div>
          <div id={`${uid}-fee-hint`} className="form-hint muted">{mutual ? '填写本次实际综合费率，免手续费填 0'
            : feeApprox && !feeRate.trim() ? '留空按费率表自动计算。买入流水与当前份额未完全对上，赎回费为近似估算（场内份额不收）'
              : '留空按费率表自动计算'}</div>
          </>}
        </div>
      </div>
      {byChannel && <>
        <div className="form-row">
          <label className="form-label" htmlFor={`${uid}-confirm`}>份额确认周期 T+N</label>
          <input id={`${uid}-confirm`} type="number" min="0" max="10" className="input"
            inputMode="numeric" value={confirmDays} onChange={e => setConfirmDays(e.target.value)} />
          <div className="form-hint muted">按两地共同交易日推算确认日，持有天数从确认日算到赎回成交日。各档起始天数含当天，最后一档无上限。</div>
        </div>
        {steps.map((s, i) => <div className="form-grid" key={i}>
          <div className="form-row">
            <label htmlFor={`${uid}-from-${i}`} className="form-label">第 {i + 1} 档起始天数</label>
            <input id={`${uid}-from-${i}`} className="input" type="number" min="0" max="36500" disabled={i === 0}
              inputMode="numeric" value={s.start} onChange={e => editStep(i, 'start', e.target.value)} />
          </div>
          <div className="form-row">
            <label htmlFor={`${uid}-rate-${i}`} className="form-label">第 {i + 1} 档费率</label>
            <input id={`${uid}-rate-${i}`} className="input" type="number" min="0" max="1" step="any"
              inputMode="decimal" value={s.rate} onChange={e => editStep(i, 'rate', e.target.value)} />
            <div className="form-hint muted">{feeRateConversion(s.rate, '0.005')}</div>
          </div>
        </div>)}
        <div className="chip-row">
          <button type="button" className="frac-chip" disabled={steps.length >= 20}
            onClick={() => setSteps(prev => [...prev, { start: '', rate: '' }])}>添加一档</button>
          <button type="button" className="frac-chip" disabled={steps.length === 1}
            onClick={() => setSteps(prev => prev.slice(0, -1))}>移除末档</button>
        </div>
      </>}
      {error ? <div className="form-error">{error}</div> : null}
    </Modal>
  )
}

import { useCallback, useEffect, useId, useRef, useState } from 'react'
import { api } from '../api/client'
import { feePercent, feeRateConversion, isMutualFund } from '../format'
import Modal from './Modal'
import { bjtToday, defaultCutoffMode, type CutoffMode, type FindWorkdayResp } from './tradeCutoff'
import {
  newRequestKey, planSubmit, rememberSubmit, REPLAYED_NOTE, submitFailed, submitSucceeded, tradeErrorMessage,
} from './tradeSubmit'

// 买入双模式(v1.8.5):
//   - 即时:份额 + 买入净值(已确认)→ POST {shares, nav}。当场加权落账。
//   - 待结算:只填申购金额(下单当天还没出净值)→ POST {amount}。后端入 pending_buys 队列,
//     等官净公布由 monitor 自动算份额落账(对称卖出的「留空净值 → pending_sells」路径)。
// v1.6.4:onDone 接 summary 字符串(基金名 + 份额×净值≈金额 / 待结算金额),给父组件做 toast。
// v1.6.12 P0:前端校验加强 —— 数值需 > 0,日期走 type=date 原生选择器,费率限制 0~1。
//   旧实现只判 truthy,可填入 "abc" / "-5" 等非法值;后端虽会拒,但用户被打回时
//   错误来源远(toast 通用文案 "买入失败"),修正成本高。前端先拦截写出有意义文案。
// v1.12.22:待结算补「下单时段」(与卖出一致)。此前不填日期时服务端按**录入 App 的时刻**判 15:00 前后 ——

//   日期提交(服务端无日期时不采信客户端时段，带日期即按原样记账);手动改日期视为补录，不再附带时段。
// v1.12.26:申购费率默认按招行口径(原费率 × 一折，取不到 0.08%)。打开即向 /api/funds/{code}/buy-fee 取默认值，
//   用户没动过费率就预填并说明依据(可改);取不到不预填，留空提交时服务端按同一口径计算。
interface Props {
  code: string
  name: string
  onClose: () => void
  onDone: (summary: string, maskedSummary: string) => void
}

type BuyMode = 'immediate' | 'pending'
type PendingDateState = 'resolving' | 'auto_ready' | 'auto_failed' | 'manual'

interface BuyFeeResp {
  code: string
  fee_rate: string
  source_rate: string | null
  discount: string
  basis: 'cmb_discount' | 'fallback' | 'previous_trade' | 'channel'
}

const FEE_TEXT = /^\d+(\.\d+)?$/

function feeHint(state: 'loading' | 'ready' | 'failed', info: BuyFeeResp | null): string {
  if (state === 'loading') return '正在取默认费率…'
  if (state === 'failed' || !info) return '默认费率未取到，留空自动计算'
  if (info.basis === 'cmb_discount' && info.source_rate) {
    return `招行一折：${feePercent(info.source_rate)} × 0.1 = ${feePercent(info.fee_rate)}`
  }
  return `默认 ${feePercent(info.fee_rate)}`
}

export default function BuyModal({ code, name, onClose, onDone }: Props) {
  // a11y(v1.6.28 #10):label↔input 显式关联(htmlFor/id),读屏点 label 聚焦对应输入框。
  const uid = useId()
  const mutual = isMutualFund(code)
  // v1.8.5:默认即时模式(行为/文案与历史一致);切到待结算只填金额。
  const [mode, setMode] = useState<BuyMode>('immediate')
  const [shares, setShares] = useState('')
  const [nav, setNav] = useState('')
  const [amount, setAmount] = useState('')
  const [date, setDate] = useState('')
  const [feeRate, setFeeRate] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState<string | null>(null)
  // v1.14.3:这次打开弹窗的去重标识，重试沿用(超时 / 断网后服务端可能已记账，见 ./tradeSubmit)。
  const [requestKey] = useState(newRequestKey)
  const [cutoffMode, setCutoffMode] = useState<CutoffMode>(defaultCutoffMode)
  const [cutoffFallback, setCutoffFallback] = useState(false)
  const [pendingDateState, setPendingDateState] = useState<PendingDateState>('resolving')
  // 在途的成交日请求与「本轮已手动改过日期」标记:手改即取消在途请求，晚到的自动结果不得覆盖手填日期(Review R4)。
  const resolveRef = useRef<AbortController | null>(null)
  const manualDateRef = useRef(false)
  // v1.12.26:默认申购费率(招行口径)。用户动过费率输入框就不再用晚到的默认值覆盖。
  const [feeDefault, setFeeDefault] = useState<BuyFeeResp | null>(null)
  const [feeDefaultState, setFeeDefaultState] = useState<'loading' | 'ready' | 'failed'>('loading')
  const feeTouchedRef = useRef(false)
  // v1.14.3:费率是不是用户在这次弹窗里亲手改的。自动预填的费率不算这笔提交的内容(留空时服务端按同一口径取默认值):
  //   首次在默认值到之前提交、重开后已预填，仍是同一笔。
  const feeEditedRef = useRef(false)

  useEffect(() => {
    let cancelled = false
    const controller = new AbortController()
    setFeeDefaultState('loading')
    api.get<BuyFeeResp>(`/api/funds/${code}/buy-fee`, { signal: controller.signal })
      .then((r) => {
        if (cancelled) return
        if (!r || typeof r.fee_rate !== 'string' || !FEE_TEXT.test(r.fee_rate) || Number(r.fee_rate) >= 1) {
          throw new Error('invalid buy-fee response')
        }
        setFeeDefault(r)
        setFeeDefaultState('ready')
        if (!feeTouchedRef.current && !mutual) setFeeRate(r.fee_rate)
      })
      .catch(() => {
        if (!cancelled) setFeeDefaultState('failed')
      })
    return () => {
      cancelled = true
      controller.abort()
    }
  }, [code, mutual])

  // 进入待结算或切换时段 → 按服务端交易日历算成交日(15:00 前 = 今天起最近交易日，15:00 后 = 下一交易日)。
  // 切换后旧日期立即作废，避免在新结果返回前把上一时段的日期提交出去。
  useEffect(() => {
    if (mode !== 'pending') return
    let cancelled = false
    const controller = new AbortController()
    resolveRef.current = controller
    manualDateRef.current = false
    setDate('')
    setCutoffFallback(false)
    setPendingDateState('resolving')
    const delta = cutoffMode === 'before15' ? 0 : 1
    api.get<FindWorkdayResp>(`/api/calendar/find-workday?from=${bjtToday()}&delta=${delta}${mutual ? '&mutual=true' : ''}`, { signal: controller.signal })
      .then((r) => {
        if (cancelled || manualDateRef.current) return
        if (!/^\d{4}-\d{2}-\d{2}$/.test(r.date)) throw new Error('invalid workday response')
        setDate(r.date)
        setCutoffFallback(r.fallback)
        setPendingDateState('auto_ready')
      })
      .catch(() => {
        if (!cancelled && !manualDateRef.current) setPendingDateState('auto_failed')
      })
    return () => {
      cancelled = true
      controller.abort()
      if (resolveRef.current === controller) resolveRef.current = null
    }
  }, [mode, cutoffMode, mutual])

  const submit = useCallback(async () => {
    const isPending = mode === 'pending'
    if (mutual && (!date || !feeRate.trim())) {
      setError('互认买入按渠道回单填写成交日期和申购费率，免手续费填 0')
      return
    }
    if (feeRate) {
      const fN = Number(feeRate)
      if (!Number.isFinite(fN) || fN < 0 || fN >= 1) {
        setError('申购费率需为 0 ~ 1 之间(如 0.0015 = 0.15%)')
        return
      }
    }
    if (date && !/^\d{4}-\d{2}-\d{2}$/.test(date)) {
      setError('日期格式应为 YYYY-MM-DD')
      return
    }
    let body: Record<string, unknown>
    if (isPending) {
      if (pendingDateState === 'resolving') {
        setError('正在计算成交日期，请稍候')
        return
      }
      if (!date) {
        setError('请填写成交日期')
        return
      }
      if (!amount.trim()) {
        setError('请填写申购金额')
        return
      }
      const aN = Number(amount)
      if (!Number.isFinite(aN) || aN <= 0) {
        setError('申购金额需为大于 0 的数字')
        return
      }
      // 自动成交日附带所选时段;手动改过的日期按补录处理，不附时段，避免日期与时段互相矛盾。
      body = {
        amount, date, cutoff_mode: pendingDateState === 'auto_ready' ? cutoffMode : undefined,
        fee_rate: feeRate || undefined,
      }
    } else {
      if (!shares.trim() || !nav.trim()) {
        setError('份额和买入净值必填')
        return
      }
      const sN = Number(shares)
      if (!Number.isFinite(sN) || sN <= 0) {
        setError('份额需为大于 0 的数字')
        return
      }
      const nN = Number(nav)
      if (!Number.isFinite(nN) || nN <= 0) {
        setError('买入净值需为大于 0 的数字')
        return
      }
      body = { shares, nav, date: date || undefined, fee_rate: feeRate || undefined }
    }
    // v1.14.3:提交过就不再用晚到的默认费率改表单 —— 重试的请求体须与首次一致(服务端按内容核对同一标识);
    //   费率留空提交时服务端按同一口径取默认值，结果相同。
    feeTouchedRef.current = true
    // 内容与本地记着的某笔提交相同就沿用那笔的标识和当时的请求体(提交途中刷新、超时后重开弹窗再原样重提，仍算同一笔);
    //   发出之前先记下，请求返回前页面没了也认得回来。
    const plan = planSubmit('buy', code, body, requestKey, { field: 'fee_rate', edited: feeEditedRef.current },
      isPending && pendingDateState === 'auto_ready')
    if (isPending && plan.body.date !== date) {
      // 不能将本次页面显示的日期悄悄换成上次日期。恢复原日期，等再次确认再发。
      manualDateRef.current = true
      setDate(String(plan.body.date))
      setPendingDateState('manual')
      setError(`上次 ${plan.body.date} 的同额买入结果未知，已恢复原日期。再次确认会先核对上次记录。`)
      return
    }
    rememberSubmit('buy', code, plan)
    setSubmitting(true)
    setError(null)
    try {
      const resp = await api.post<{ replayed?: boolean } | null>(
        `/api/funds/${code}/buy`, plan.body, { idempotencyKey: plan.key, idempotencyRetry: plan.retry })
      submitSucceeded('buy', code, plan)
      // v1.14.3:重试命中已记录的那一笔(服务端没有再写)时附一句说明
      const replayNote = resp?.replayed ? REPLAYED_NOTE : ''
      // 成功 summary:即时给「✓ 已买入 名 ≈¥金额(N 份 × NAV)」;
      //   待结算给「⏳ 已记录待结算买入 名 · ¥金额(等净值自动结算)」(对称 sell 的 ⏳ 文案)。
      if (isPending) {
        const timing = `(按 ${date} 净值确认)${replayNote}`
        onDone(`⏳ 已记录待结算买入 ${name} · ¥${amount}${timing}`, `⏳ 已记录待结算买入 ${name}${timing}`)
      } else {
        // 金额按 shares*nav 近似(不算申购费,精确金额由后端 ledger 写入)
        const amt = (Number(shares) * Number(nav)).toFixed(2)
        onDone(`✓ 已买入 ${name} · ≈¥${amt}(${shares} 份 × ${nav})${replayNote}`, `✓ 已买入 ${name}${replayNote}`)
      }
    } catch (e) {
      // v1.14.3:没收到回应(超时 / 断网 / 5xx)与明确失败分开提示;401 由会话层处理
      submitFailed('buy', code, plan, e)
      const message = tradeErrorMessage(e, '买入')
      if (message !== null) setError(message)
    } finally {
      setSubmitting(false)
    }
  }, [code, name, mode, shares, nav, amount, date, feeRate, onDone, pendingDateState, cutoffMode, requestKey, mutual])

  return (
    <Modal
      title={`买入 · ${name}`}
      onClose={onClose}
      busy={submitting}
      onSubmit={() => void submit()}
      footer={
        <>
          <button type="button" className="btn" onClick={onClose} disabled={submitting}>取消</button>
          <button type="submit" className="btn btn-primary" onClick={(e) => { e.preventDefault(); void submit() }}
            disabled={submitting || (mode === 'pending' && pendingDateState === 'resolving')}>
            {submitting ? '提交中…' : mode === 'pending' && pendingDateState === 'resolving' ? '计算成交日…' : '确认买入'}
          </button>
        </>
      }
    >
      {mutual && <div className="form-note">按销售渠道回单记账。成交日参考内地和香港共同交易日，渠道截止时间、开放状态和实际日期以回单为准。净值未公布时选待结算。</div>}
      {/* v1.8.5:买入模式切换 —— 即时(份额+净值)/ 待结算(只填金额) */}
      <div className="form-row">
        <label className="form-label">买入方式</label>
        <div className="chip-row" role="radiogroup" aria-label="买入方式">
          <button
            type="button"
            role="radio"
            aria-checked={mode === 'immediate'}
            className={mode === 'immediate' ? 'frac-chip on' : 'frac-chip'}
            onClick={() => { if (mode !== 'immediate') setDate(''); setMode('immediate'); setError(null) }}
          >即时(份额+净值)</button>
          <button
            type="button"
            role="radio"
            aria-checked={mode === 'pending'}
            className={mode === 'pending' ? 'frac-chip on' : 'frac-chip'}
            onClick={() => { setMode('pending'); setError(null) }}
          >待结算(只填金额)</button>
        </div>
      </div>
      {mode === 'immediate' ? (
        <>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-shares`}>份额</label>
            <input id={`${uid}-shares`} className="input" type="number" step="0.01" min="0" value={shares} onChange={(e) => setShares(e.target.value)} placeholder="申购确认份额" inputMode="decimal" autoFocus />
          </div>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-nav`}>买入净值</label>
            <input id={`${uid}-nav`} className="input" type="number" step={mutual ? 'any' : '0.0001'} min="0" value={nav} onChange={(e) => setNav(e.target.value)} placeholder="确认净值" inputMode="decimal" />
          </div>
        </>
      ) : (
        <>
          <div className="form-row">
            <label className="form-label" htmlFor={`${uid}-amount`}>申购金额</label>
            <input id={`${uid}-amount`} className="input" type="number" step="0.01" min="0" value={amount} onChange={(e) => setAmount(e.target.value)} placeholder="含申购费的扣款总金额(与券商 App 一致)" inputMode="decimal" autoFocus />
          </div>
          <div className="form-row">
            <label className="form-label">下单时段</label>
            <div className="chip-row" role="radiogroup" aria-label="下单时段">
              <button
                type="button"
                role="radio"
                aria-checked={cutoffMode === 'before15'}
                className={cutoffMode === 'before15' ? 'frac-chip on' : 'frac-chip'}
                onClick={() => { setCutoffMode('before15'); setError(null) }}
              >{mutual ? '渠道截止前' : '15:00 前'}</button>
              <button
                type="button"
                role="radio"
                aria-checked={cutoffMode === 'after15'}
                className={cutoffMode === 'after15' ? 'frac-chip on' : 'frac-chip'}
                onClick={() => { setCutoffMode('after15'); setError(null) }}
              >{mutual ? '渠道截止后' : '15:00 后'}</button>
            </div>
            <div
              className={`form-hint${pendingDateState === 'auto_failed' || (pendingDateState === 'manual' && !date) ? ' form-error' : ' muted'}`}
              role={pendingDateState === 'auto_failed' ? 'alert' : 'status'}
            >
              {pendingDateState === 'resolving'
                ? '正在计算成交日期…'
                : pendingDateState === 'auto_failed'
                  ? '自动计算失败，请手动选择成交日期'
                  : pendingDateState === 'manual'
                    ? (date ? `按 ${date} 净值确认（手动）` : '请填写成交日期')
                    : `按 ${date} 净值确认`}
              {pendingDateState === 'auto_ready' && cutoffFallback ? <span> ⚠ 节假日数据未覆盖，请核对日期</span> : null}
            </div>
          </div>
        </>
      )}
      <div className="form-grid">
        <div className="form-row">
          <label className="form-label" htmlFor={`${uid}-date`}>{mode === 'pending' || mutual ? '成交日期' : '日期(可选)'}</label>
          <input id={`${uid}-date`} className="input" type="date" value={date}
            onChange={(e) => {
              setDate(e.target.value)
              if (mode === 'pending') {
                manualDateRef.current = true
                resolveRef.current?.abort()
                setPendingDateState('manual')
              }
            }} />
        </div>
        <div className="form-row">
          <label className="form-label" htmlFor={`${uid}-fee`}>{mutual ? '申购费率' : '申购费率(可选)'}</label>
          <input id={`${uid}-fee`} className="input" type="number" step="0.0001" min="0" max="1" value={feeRate}
            onChange={(e) => { feeTouchedRef.current = true; feeEditedRef.current = true; setFeeRate(e.target.value) }}
            placeholder="如 0.0015" inputMode="decimal" aria-describedby={`${uid}-fee-conv ${uid}-fee-hint`} />
          <div id={`${uid}-fee-conv`} className="form-hint fee-convert" aria-live="polite">{feeRateConversion(feeRate, '0.0015')}</div>
          <div id={`${uid}-fee-hint`} className="form-hint muted">{mutual
            ? <>按渠道填写，免手续费填 0。{feeDefault?.basis === 'previous_trade' &&
              <button type="button" className="link" onClick={() => {
                feeTouchedRef.current = true
                feeEditedRef.current = true
                setFeeRate(feeDefault.fee_rate)
              }}>采用上次同份额费率 {feePercent(feeDefault.fee_rate)}</button>}</>
            : feeHint(feeDefaultState, feeDefault)}</div>
        </div>
      </div>
      {error ? <div className="form-error">{error}</div> : null}
    </Modal>
  )
}

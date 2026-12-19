import { useId, useRef, useState } from 'react'
import { ApiError, api } from '../../api/client'
import { feeRateConversion, fmtNum } from '../../format'
import { maskMoney, useMask } from '../MaskContext'
import Modal from '../Modal'
import { bjtToday } from '../tradeCutoff'
import type { HistoryItem } from './HistoryList'

export interface PendingSelection {
  code: string
  action: 'correct' | 'void'
  row: HistoryItem
  // 只有打开时和刷新后都能唯一辨认的同一笔，才能由用户重新核对并沿用草稿。
  uniqueRef?: string
}

interface Props {
  selection: PendingSelection
  name: string
  history: HistoryItem[]
  loading: boolean
  readError: boolean
  refresh: () => void
  close: () => void
  done: (message: string) => void
}

/** 交易列表会随资金版本刷新。弹窗持有打开时那笔的快照和草稿，不自动把输入交给新凭证。 */
export default function MutualPendingDialog({ selection, name, history, loading, readError, refresh, close, done }: Props) {
  const uid = useId()
  const { code, action, uniqueRef } = selection
  const [row, setRow] = useState(selection.row)
  const [date, setDate] = useState('')
  const [fee, setFee] = useState('')
  const [checked, setChecked] = useState(false)
  const [revealed, setRevealed] = useState(false)
  const [message, setMessage] = useState('')
  const [busy, setBusy] = useState(false)
  const sending = useRef(false)
  const masked = useMask() && !revealed
  const mm = maskMoney(masked)
  const correcting = action === 'correct'
  const sale = row.type === 'sell'
  const manual = !correcting && row.void_mode === 'confirm_holding'
  const holding = row.void_holding
  const min = row.correction_min_date ?? '2000-01-01'
  const today = bjtToday()
  const max = row.correction_max_date && row.correction_max_date < today ? row.correction_max_date : today
  const id = correcting ? row.correction_id : row.void_id
  const current = !!id && history.some(h => h.pending && (correcting ? h.correction_id === id : h.void_id === id))
  const matches = !current && correcting && uniqueRef
    ? history.filter(h => h.pending && h.correction_id && h.correction_ref === uniqueRef)
    : []
  const replacement = matches.length === 1 ? matches[0] : null
  const feeText = feeRateConversion(fee, '0.005')
  const validInput = correcting
    ? !!date && min <= date && date <= max && (!sale || (!!fee.trim() && !!feeText))
    : checked && (!manual || (!!holding && !masked))
  const canSubmit = current && !loading && !readError && !busy && validInput

  async function submit() {
    if (!canSubmit || sending.current) return
    sending.current = true
    setBusy(true)
    setMessage('')
    try {
      const result = await api.post<{ message: string }>('/api/funds/' + code + '/mutual-pending/' + action,
        correcting
          ? { correction_id: id, date, ...(sale ? { redeem_fee_rate: fee } : {}) }
          : { void_id: id, mode: row.void_mode })
      done(result.message)
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) return
      const rejected = e instanceof ApiError && [400, 403, 404, 409, 422].includes(e.status)
      setMessage(rejected ? e.message : '结果尚未确认，先核对最新交易记录再操作。')
      if (!rejected || e.status === 409) refresh()
    } finally {
      sending.current = false
      setBusy(false)
    }
  }

  return (
    <Modal title={correcting ? '核对实际成交日' : '撤销未成交记录'} busy={busy} onClose={close}
      onSubmit={() => void submit()} footer={<>
        <button type="button" className="btn" disabled={busy} onClick={close}>取消</button>
        <button type="submit" className={correcting ? 'btn btn-primary' : 'btn btn-danger'} disabled={!canSubmit}>
          {correcting ? '按回单恢复结算' : '确认撤销记录'}
        </button>
      </>}>
      <p className="form-note">{name}（{code}）原定 {row.date}
        {sale ? ' 卖出 ' + fmtNum(row.shares, 2) + ' 份。' : ' 买入 ¥' + mm(fmtNum(row.amount, 2)) + '。'}
        {row.submitted_at && '录入时间 ' + row.submitted_at}
      </p>
      {correcting ? <>
        <p className="form-note">
          {sale ? '份额已扣，不会重复扣减。' : '按原扣款金额和费率核对。'}
          只记录渠道已成交的交易，按填写日期的官方净值结算。原日补发净值后也能填写原日。
        </p>
        <div className="form-row">
          <label className="form-label" htmlFor={uid + '-day'}>回单成交日</label>
          <input className="input" id={uid + '-day'} type="date" required min={min} max={max} value={date}
            onChange={e => { setDate(e.target.value); setMessage('') }} />
          {row.correction_min_date && <div className="form-hint">选择 {min} 至 {max} 内两地共同开市且已有净值的日期。</div>}
        </div>
        {sale && <div className="form-row">
          <label className="form-label" htmlFor={uid + '-rate'}>实际赎回费率（小数）</label>
          <input className="input" id={uid + '-rate'} type="number" required inputMode="decimal" min="0" max="1"
            step="any" value={fee} onChange={e => { setFee(e.target.value); setMessage('') }} />
          <div className="form-hint" aria-live="polite">
            {feeText ? feeText + '，免手续费填 0' : '赎回费率应大于等于 0 且小于 1，免手续费填 0。'}
          </div>
        </div>}
      </> : <>
        <p className="form-note">这里只撤销看板中的记账记录，不会向渠道发送撤单指令。</p>
        <p>{manual ? '持仓已变化或缺少原始记录。先在调整持仓中核对份额、原始投入和实收分红。此处只移除记录，不再增加持仓。'
          : sale ? '将恢复卖出前的份额、原始投入和实收分红。' : '移除这笔申购后，不再等待净值结算，持仓不变。'}</p>
        {manual && holding && (masked
          ? <button className="btn" type="button" onClick={() => setRevealed(true)}>仅在本次核对中显示金额</button>
          : <p className="form-note">当前持仓 {holding.shares} 份，原始投入 {holding.total_cost} 元，
              实收分红{holding.cash_dividend == null ? '未填写' : ' ' + holding.cash_dividend + ' 元（截至 ' + holding.cash_dividend_date + '）'}。</p>)}
        <label className="form-label form-label-check">
          <input type="checkbox" checked={checked} disabled={manual && (!holding || masked)}
            onChange={e => setChecked(e.target.checked)} />
          {manual ? '已核实渠道未成交，当前持仓已含这笔份额、成本和分红，只移除记录'
            : '已核实渠道未成交，确认撤销这笔记账记录'}
        </label>
      </>}
      {message && <p className="form-error" role="alert">{message}</p>}
      {loading ? <p role="status">正在刷新交易记录…</p>
        : readError ? <p role="alert">交易记录更新失败，已保留输入。<button className="btn" type="button" onClick={refresh}>重新读取</button></p>
        : !current && !busy ? <div role="alert" className="form-note">
          资金记录已更新，原操作已失效。
          {replacement ? <>
            已找到同一笔原单，核对后可沿用当前输入。
            <button type="button" className="btn" onClick={() => { setRow(replacement); setMessage('') }}>核对原单并沿用输入</button>
          </> : '无法确认仍是同一笔，关闭后从最新交易记录重新选择。'}
        </div> : null}
    </Modal>
  )
}

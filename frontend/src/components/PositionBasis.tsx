import { useEffect, useState, type ReactNode } from 'react'
import { api } from '../api/client'
import type { Position } from '../api/types'
import { toNum } from '../format'
import Modal from './Modal'

/** 缺估值时只在打开记账表单时取一次真实持仓。只取记账依据，详情接口的零市值不进入页面。 */
export default function PositionBasis({ code, position, onClose, children }: {
  code: string; position: Position | null; onClose: () => void
  children: (basis: Position | null) => ReactNode
}) {
  const [placeholder] = useState(() => position?.unpriced ? position : null)
  const [basis, setBasis] = useState<Position | null>(null)
  const [failed, setFailed] = useState(false)
  const [attempt, setAttempt] = useState(0)
  const waiting = position?.refresh_pending
  useEffect(() => {
    if (!placeholder || waiting || basis) return
    const controller = new AbortController()
    void api.get<{ fund: Position }>(`/api/funds/${encodeURIComponent(code)}`, { signal: controller.signal })
      .then(({ fund }) => {
        if (controller.signal.aborted) return
        if (fund?.code !== code || !['string', 'number'].includes(typeof fund.shares)
            || (toNum(fund.shares) ?? 0) <= 0 || !['string', 'number'].includes(typeof fund.total_cost)
            || (toNum(fund.total_cost) ?? -1) < 0) {
          setFailed(true)
          return
        }
        setBasis({
          ...placeholder, unpriced: false, refresh_pending: false, shares: fund.shares, total_cost: fund.total_cost,
          cash_dividend: fund.cash_dividend, cash_dividend_date: fund.cash_dividend_date,
          cash_dividend_counted: fund.cash_dividend_counted, cash_dividend_counted_date: fund.cash_dividend_counted_date,
          holding_days: fund.holding_days, holding_days_approx: fund.holding_days_approx,
          redeem_fee_approx: fund.redeem_fee_approx,
        })
      }).catch(() => { if (!controller.signal.aborted) setFailed(true) })
    return () => controller.abort()
  }, [placeholder, code, attempt, waiting, basis])
  if (!placeholder) return children(position)
  if (basis) return children(basis)
  return (
    <Modal title="核对持仓" onClose={onClose}>
      {failed ? <>
        <p role="alert">暂时无法核对持仓份额和成本，尚未打开记账表单。</p>
        <button className="btn" onClick={() => { setFailed(false); setAttempt(n => n + 1) }}>重新核对</button>
      </> : <p role="status">正在核对账面份额和成本…</p>}
    </Modal>
  )
}

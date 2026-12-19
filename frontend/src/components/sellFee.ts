// 卖出结果提示里的「赎回费率 X%（依据…）」。后端 POST /api/funds/{code}/sell 返回卖出时锁定的赎回费率
// (fee_rate,小数定点串)、依据(fee_basis)与非精确依据的一句话说明(fee_note,精确时为 null)。

export interface SellFeeResp {
  fee_rate?: string | null
  fee_basis?: string | null
  fee_note?: string | null
}

const FEE_BASIS_LABEL: Record<string, string> = {
  explicit: '手动填写',
  channel_schedule_fifo: '渠道阶梯费率·先进先出',
  fund_schedule_fifo: '本基金费率表·先进先出',
  approx_large: '本基金费率表·先进先出，批次近似',
  generic_fifo: '通用费率档·先进先出',
  generic_first_buy: '通用费率档·按首笔买入日',
  exchange_traded: '场内交易',
}

/** 小数费率 → 百分比文本:0.0087566 → "0.876%"、0.005 → "0.5%"、0 → "0%"(最多 3 位小数)。 */
export function formatFeePercent(rate: number): string {
  return `${(rate * 100).toFixed(3).replace(/\.?0+$/, '')}%`
}

/** 拼进卖出 toast 的费率子句(含前导「 · 」);接口没给费率(旧后端 / 异常)时返回空串。 */
export function sellFeeClause(resp: SellFeeResp | null | undefined): string {
  const raw = resp?.fee_rate
  if (raw == null || raw === '') return ''
  const rate = Number(raw)
  if (!Number.isFinite(rate) || rate < 0) return ''
  const basis = resp?.fee_basis ? (FEE_BASIS_LABEL[resp.fee_basis] ?? resp.fee_basis) : ''
  const note = resp?.fee_note ? resp.fee_note : ''
  const detail = [basis ? `依据：${basis}` : '', note].filter(Boolean).join('；')
  return ` · 赎回费率 ${formatFeePercent(rate)}${detail ? `（${detail}）` : ''}`
}

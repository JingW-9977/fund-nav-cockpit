// v1.12.22:买入 / 卖出弹窗共用的「下单时段」工具(原在 SellModal 内，买入待结算补同款时段后抽出)。
// 交易渠道 15:00 前提交按当天官方净值成交，15:00 后按下一交易日；成交日由 /api/calendar/find-workday 按
// 服务端交易日历算出后**明确带上日期**提交(服务端在无日期时只认自己的提交时刻，不采信客户端时段)。

export type CutoffMode = 'before15' | 'after15'

export interface FindWorkdayResp {
  from: string
  delta: number
  date: string
  fallback: boolean
}

/** 北京时间今天(YYYY-MM-DD)。 */
export function bjtToday(): string {
  const utcMs = new Date().getTime()
  const bjtMs = utcMs + 8 * 60 * 60 * 1000
  return new Date(bjtMs).toISOString().slice(0, 10)
}

/** 北京时间小时(0-23)。 */
export function bjtHour(): number {
  return (new Date().getUTCHours() + 8) % 24
}

/** 智能默认:北京时间 15:00 前选「15:00 前」，否则「15:00 后」。 */
export function defaultCutoffMode(): CutoffMode {
  return bjtHour() < 15 ? 'before15' : 'after15'
}

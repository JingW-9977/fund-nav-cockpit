const BJT_OFFSET_MS = 8 * 3600_000

/** 北京时间年份；只读 UTC 分量，避免浏览器本地时区改变业务日期。 */
export function bjtYear(now: number = Date.now()): number {
  return new Date(now + BJT_OFFSET_MS).getUTCFullYear()
}

/** 北京时间往前 n 个自然日的 YYYY-MM-DD；用于持仓业务日期。 */
export function bjtDateDaysAgo(days: number, now: number = Date.now()): string {
  const d = new Date(now + BJT_OFFSET_MS)
  d.setUTCDate(d.getUTCDate() - days)
  return d.toISOString().slice(0, 10)
}

// 页面上的业务时间(数据截至、行情延迟、重建时间)一律按北京时间显示:平移到 UTC+8 后只读 UTC 字段，
// 不随浏览器时区变化。交易所当地时间与纯日期字段不经过这里。
function bjtFields(d: Date | null | undefined): { ymd: string; clock: string } | null {
  const ms = d ? d.getTime() : NaN
  if (!Number.isFinite(ms)) return null
  const iso = new Date(ms + BJT_OFFSET_MS).toISOString()
  return { ymd: iso.slice(0, 10), clock: iso.slice(11, 19) }
}

/** 北京时间 HH:MM:SS；缺失或无效时为空串。 */
export function bjtClock(d: Date | null | undefined): string {
  return bjtFields(d)?.clock ?? ''
}

/** 北京时间 MM-DD HH:MM:SS；缺失或无效时为空串。 */
export function bjtDayClock(d: Date | null | undefined): string {
  const fields = bjtFields(d)
  return fields ? `${fields.ymd.slice(5)} ${fields.clock}` : ''
}

/** 北京时间日期 YYYY-MM-DD；缺失或无效时为空串。 */
export function bjtDay(d: Date | null | undefined): string {
  return bjtFields(d)?.ymd ?? ''
}

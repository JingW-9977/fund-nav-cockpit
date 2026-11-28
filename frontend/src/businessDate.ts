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

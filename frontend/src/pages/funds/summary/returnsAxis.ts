import { fmtMoney } from '../../../format'

/** 截取落在可绘范围内的等距刻度，零点始终是基准。 */
function ticksBetween(min: number, max: number, step: number): number[] {
  const low = Math.floor(min / step)
  const high = Math.ceil(max / step)
  return Array.from({ length: high - low + 1 }, (_, offset) => (low + offset) * step)
    .filter((value) => value >= min && value <= max)
}

/** 步长是显示精度的整数倍时，刻度标签不会被四舍五入成别的数。 */
function isMultipleOf(value: number, unit: number): boolean {
  const ratio = value / unit
  return Math.abs(ratio - Math.round(ratio)) < 1e-9
}

/** 收益图纵轴：含 0 的整齐刻度，步长不小于显示精度，最多标五格。 */
export function niceAxis(rawMin: number, rawMax: number, minStep: number, fitToData = false): { min: number; max: number; ticks: number[] } {
  const span = rawMax - rawMin
  const target = Math.max(span / 4, minStep)
  const multipliers = [1, 2, 5, 10]
  let power = 10 ** Math.floor(Math.log10(target))
  let index = multipliers.findIndex((multiplier) => multiplier * power >= target)
  // 明细的市场共用同一范围，每端最多留 5% 空白；极小波动仍保留可区分的刻度。
  const padding = fitToData && span >= 3 * minStep ? span * 0.05 : Infinity
  for (;;) {
    const step = Math.max(minStep, multipliers[index] * power)
    const low = Math.floor(rawMin / step)
    const high = Math.max(low + 1, Math.ceil(rawMax / step))
    const min = Math.max(low * step, rawMin - padding)
    const max = Math.min(high * step, rawMax + padding)
    const ticks = ticksBetween(min, max, step)
    if (ticks.length <= 5) {
      if (fitToData && ticks.length <= 3 && step > minStep) {
        const finerStep = Math.max(minStep, (index === 0 ? 0.5 : multipliers[index - 1]) * power)
        const finer = ticksBetween(min, max, finerStep)
        if (finer.length <= 5) return { min, max, ticks: finer }
        if (ticks.length < 3) {
          // 步长 5 只有两格、步长 2 却超过五格：先用常见的 2.5（0、2.5、5、7.5），
          // 只有 2.5 会多出一位小数时，才退回每两个细格一标。
          const quarterStep = 2.5 * power
          const quarter = index === 2 && isMultipleOf(quarterStep, minStep) ? ticksBetween(min, max, quarterStep) : []
          if (quarter.length >= 3 && quarter.length <= 5) return { min, max, ticks: quarter }
          return { min, max, ticks: ticksBetween(min, max, 2 * finerStep) }
        }
      }
      return { min, max, ticks }
    }
    index += 1
    if (index >= multipliers.length) { index = 1; power *= 10 }
  }
}

/** 金额纵轴：同一根轴统一单位和小数位，不出现「-5,000」与「-1.0万」混排。 */
export function moneyAxisLabels(ticks: number[]): string[] {
  const inWan = ticks.some((value) => Math.abs(value) >= 10_000)
  if (!inWan) {
    const digits = ticks.every((value) => isMultipleOf(value, 1)) ? 0 : 2
    return ticks.map((value) => fmtMoney(value, digits))
  }
  const scaled = ticks.map((value) => value / 10_000)
  const digits = [0, 1, 2].find((d) => scaled.every((value) => isMultipleOf(value, 10 ** -d))) ?? 2
  return scaled.map((value) => (value === 0 ? '0' : `${value.toFixed(digits)}万`))
}

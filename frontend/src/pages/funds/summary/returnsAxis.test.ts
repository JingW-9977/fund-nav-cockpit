import { describe, expect, it } from 'vitest'
import { moneyAxisLabels, niceAxis } from './returnsAxis'

/** 步长的首位数字，例如 0.25 → 2.5、40 → 4。 */
function stepMantissa(ticks: readonly number[]): number {
  const step = ticks[1] - ticks[0]
  return Number((step / 10 ** Math.floor(Math.log10(step))).toPrecision(3))
}

describe('收益明细纵轴', () => {
  it.each([
    [0, 8.2, [0, 2, 4, 6, 8]],
    [-12_000, 9_000, [-10_000, -5_000, 0, 5_000, 10_000]],
    [-12_100, 8_700, [-10_000, -5_000, 0, 5_000]],
    // 步长 5 只有两格、步长 2 超过五格时用 2.5，不再出现每 4 一格。
    [-4, 8.6, [-2.5, 0, 2.5, 5, 7.5]],
    [-0.37, 0.82, [-0.25, 0, 0.25, 0.5, 0.75]],
    // 0.025% 超出两位小数的显示精度，这时才退回每两个细格一标。
    [-0.037, 0.082, [-0.04, 0, 0.04, 0.08]],
  ] as const)('范围 %s 到 %s 有均匀的中间读数', (min, max, expected) => {
    expect(niceAxis(min, max, 0.01, true).ticks).toEqual(expected)
  })

  it('扫描正、负及跨零范围，明细保留零点、三至五个刻度和九成绘图高度', () => {
    for (const scale of [0.01, 0.37, 1, 13.7, 1000]) {
      for (let left = 0; left <= 100; left++) {
        for (let right = 0; right <= 100; right++) {
          if (left + right < 3) continue
          const min = -left * scale, max = right * scale
          const axis = niceAxis(min, max, 0.01, true)
          const ticks = axis.ticks
          const mantissa = stepMantissa(ticks)
          if (ticks.length < 3 || ticks.length > 5 || !ticks.includes(0)
            || ticks[0] < axis.min || ticks[ticks.length - 1] > axis.max
            || axis.min > min || axis.max < max || (max - min) / (axis.max - axis.min) < 0.90
            // 常见步长 1 / 2 / 2.5 / 5；每 4 一格只留给 0.025 这类超出两位小数的情形。
            || !([1, 2, 2.5, 5].includes(mantissa) || (mantissa === 4 && ticks[1] - ticks[0] < 0.1))
            // 刻度按两位小数显示时不能被四舍五入成别的数。
            || ticks.some((value) => Math.abs(Number(value.toFixed(2)) - value) > 1e-9)) {
            throw new Error(`范围 ${min} 到 ${max} 的纵轴异常：${JSON.stringify(axis)}`)
          }
        }
      }
    }
  })
})

describe('收益明细金额刻度', () => {
  it.each([
    [[-10_000, -5_000, 0, 5_000], ['-1.0万', '-0.5万', '0', '0.5万']],
    [[0, 25_000, 50_000, 75_000], ['0', '2.5万', '5.0万', '7.5万']],
    [[0, 50_000, 100_000, 150_000], ['0', '5万', '10万', '15万']],
    [[-125_000, 0, 125_000], ['-12.5万', '0', '12.5万']],
    [[-1_000, -500, 0], ['-1,000', '-500', '0']],
    [[0, 0.5, 1], ['0.00', '0.50', '1.00']],
  ] as const)('同一根轴单位和小数位一致：%j', (ticks, expected) => {
    expect(moneyAxisLabels([...ticks])).toEqual(expected)
  })
})

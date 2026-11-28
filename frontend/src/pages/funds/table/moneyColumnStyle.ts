import type { CSSProperties } from 'react'
import type { Position } from '../../../api/types'
import { maskMoney } from '../../../components/MaskContext'
import { fmtMoney } from '../../../format'
import { pnlDisplay, todayDisplay, todayErrorText } from './FundTableCells'

/** 按完整持仓集合预留金额宽度，不受当前排序、分页和筛选首屏影响。 */
export function moneyColumnStyle(
  posMap: Record<string, Position>, profitAmt: boolean, mask: boolean,
): CSSProperties {
  const positions = Object.values(posMap)
  const mm = maskMoney(mask)
  // 金额用等宽数字；千分位、小数点也各预留一个完整数字宽度，百分号额外留一位。
  const size = (texts: string[]) => Math.max(9, ...texts.map((text) => text.replaceAll('%', '%%').length))
  const today = positions.map((pos) => todayDisplay(pos, mask))
  // 标签宽度按实际文字估：中文 1em，数字 / 空格 / 连字符约 0.6em(「最近确认 10-16」≈ 7.6em)。
  // v1.12.35 起标签在金额下方另起一行，CSS 取金额与标签两者较宽者作列宽(funds-table.css .col-today)。
  const emWidth = (text: string) => Math.ceil([...text].reduce((w, ch) => w + (ch.charCodeAt(0) < 0x100 ? 0.6 : 1), 0) * 10) / 10
  // v1.12.66 起收益误差角标与状态标签同行：列宽按「状态 + 间距 + 误差」最宽的一行预留(文字按 em 估，
  // 内边距按 px 实算：状态标签两侧各 7px、误差角标各 4px，见 funds-table.css)；另给出只按状态标签预留的
  // 一组值，≤1100px 窄窗由 CSS 切换使用，误差角标放不下时折到下一行、不把表格挤出横滚。
  const STATUS_PAD = 14, ERROR_PAD = 8, TAG_GAP_EM = 0.4
  const labels = positions.map((pos, i) => {
    const status = today[i].tag, err = todayErrorText(pos, mask)
    const single = status ? emWidth(status) : 0
    const sum = single + (err ? emWidth(err) + (status ? TAG_GAP_EM : 0) : 0)
    return {
      single, singlePad: status ? STATUS_PAD : 0,
      sum, sumPad: (status ? STATUS_PAD : 0) + (err ? ERROR_PAD : 0),
    }
  })
  const widest = (key: 'single' | 'sum') => labels.reduce((best, item) => item[key] > best[key] ? item : best, { single: 0, singlePad: 0, sum: 0, sumPad: 0 })
  const em = (value: number) => `${Math.ceil(value * 10) / 10}em`
  const wideLine = widest('sum'), statusLine = widest('single')
  return {
    '--number-market': `${size(positions.map((pos) => mm(fmtMoney(pos.market_val))))}ch`,
    '--number-cost': `${size(positions.map((pos) => mm(fmtMoney(pos.total_cost))))}ch`,
    '--number-pnl': `${size(positions.flatMap((pos) => [
      pnlDisplay(pos, profitAmt, mask).text, pnlDisplay(pos, !profitAmt, mask).text,
    ]))}ch`,
    '--number-today': `${Math.max(0, ...today.map((item) => item.text.length))}ch`,
    '--number-today-label': em(wideLine.sum),
    '--number-today-pad': `${wideLine.sumPad}px`,
    '--number-today-label-single': em(statusLine.single),
    '--number-today-pad-single': `${statusLine.singlePad}px`,
  } as CSSProperties
}

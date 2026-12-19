import type { Position } from '../../../api/types'
import { dirClass, isDailyExcluded } from '../../../format'
import { displayDailyPnl, signed } from '../utils'
import { maskMoney } from '../../../components/MaskContext'
import { bjtDateDaysAgo } from '../../../businessDate'

interface Props {
  positions: Position[]
  onSelect: (code: string) => void
  mask?: boolean
  topN?: number
}

interface Mover { p: Position; v: number }

/** v1.6.21:今日动向(持仓今日涨跌榜)—— 持仓按今日收益(displayDailyPnl,优先 official>estimated)
 *  排序,领涨 / 领跌各 Top N,点行进详情抽屉「我的收益」tab。
 *
 *  区别于「误差 Top N」(按估值 MAE 排,看哪只估不准);这里按**真实今日 PnL**排,看哪只今天赚/亏最多。
 *  P0(v1.6.21)修复后,休市海外基金当日收益归零(displayDailyPnl.value=null)→ 自动被 filter 掉,
 *  不会把休市日的虚构涨幅混进榜单。空态(全休市 / 盘前 / 等净值公布,无任一 today value)整块隐藏。
 */
export default function TodayMovers({ positions, onSelect, mask, topN = 3 }: Props) {
  const mm = maskMoney(mask)
  const today = bjtDateDaysAgo(0)
  const movers: Mover[] = positions.filter((p) => !isDailyExcluded(p))
    // locked 也可能是历史快照；只接纳日期明确属于北京时间今天的真实持仓。
    .map((p) => {
      // 行情动向仍按市场当日涨跌排名，入账日预览不改行情日期。
      const d = displayDailyPnl(p.booking_preview ? { ...p, booking_preview: null } : p)
      // 均值/持仓穿透可能没有行情时刻；仅用同一估值状态的明确净值日兜底。
      const matchingPreview = d.kind === 'estimated' && (
        (p.estimated_daily_pnl_status === 'live_row' && p.preview_kind === 'live')
        || (p.estimated_daily_pnl_status === 'locked_intraday' && p.preview_kind === 'locked')
        || (p.estimated_daily_pnl_status === 'mean_estimate' && p.preview_kind === 'estimate')
      )
      const date = d.date || (matchingPreview ? p.preview_nav_date : null)
      const current = date?.slice(0, 10) === today && !d.echo
        && !p.cleared_today && !p.market_closed_today && p.preview_kind !== 'closed'
      return { p, v: current ? d.value : null }
    })
    .filter((m): m is Mover => m.v !== null)
    .sort((a, b) => b.v - a.v)
  const gainers = movers.filter((m) => m.v > 0).slice(0, topN)
  const losers = movers.filter((m) => m.v < 0).slice(-topN).reverse()
  if (gainers.length === 0 && losers.length === 0) return null
  // 横条长度 = 金额绝对值 ÷ 榜单里的最大绝对值；领涨领跌共用一个尺度，便于互相比较。
  const maxAbs = Math.max(...[...gainers, ...losers].map((m) => Math.abs(m.v)))

  const row = (m: Mover) => (
    <button
      key={m.p.code}
      type="button"
      className="tm-row"
      onClick={() => onSelect(m.p.code)}
      title="点击进详情抽屉「我的收益」"
    >
      <span className="tm-name">{m.p.name}</span>
      <span className="tm-bar" aria-hidden="true">
        <span className={`tm-fill ${dirClass(m.v)}`} style={{ width: `${(Math.abs(m.v) / maxAbs) * 100}%` }} />
      </span>
      <span className={`tm-amt ${dirClass(m.v)}`}>{mm(signed(m.v))}</span>
    </button>
  )

  return (
    <div className="today-movers">
      <div className="tm-title">今日行情盈亏榜（按金额）</div>
      <div className="tm-cols">
        <div className="tm-col">
          <div className="tm-col-h up">盈利最多</div>
          {gainers.length ? gainers.map(row) : <div className="tm-empty muted">今日行情暂无盈利持仓</div>}
        </div>
        <div className="tm-col">
          <div className="tm-col-h down">亏损最多</div>
          {losers.length ? losers.map(row) : <div className="tm-empty muted">今日行情暂无亏损持仓</div>}
        </div>
      </div>
    </div>
  )
}

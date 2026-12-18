import { useMemo } from 'react'
import type { Position, ValuationFund } from '../../api/types'
import { dirClass, fmtMoney, fmtPct } from '../../format'
import { computeStat, heldCodesOf, pnlCoverageTitle, todayCoverageTitle, unpricedTitle } from './summary/computeGroupStat'
import { marketGroupOf, marketTabKey } from './market'
import type { WatchMeta } from './types'
import { signed } from './utils'
import { maskMoney } from '../../components/MaskContext'

// v1.8.3:市场视图顶部「上下文条」—— 从汇总页市场卡进入某市场后,列表顶部显示「{市场}账户 资产/当日/
// 持有/涨跌家数 ×」,× 关闭即清除市场过滤回汇总(Funds.tsx 传 onClose=setTab('summary'))。
// 口径限定该市场子集(computeStat 与汇总页市场卡同函数同口径)。区别于 FundsSummaryBar(全组合 +
// 诊断/风险/日历入口):市场视图是聚焦子集的轻量条,诊断等全局入口回「全部」列表(汇总页「全部」卡)访问。
interface Props {
  rows: ValuationFund[]
  posMap: Record<string, Position>
  watchMeta: Record<string, WatchMeta>
  market: string
  mask?: boolean
  onClose: () => void
  /** v1.9.20:今晚披露批次已入账 → 当日收益切 booked 口径,与头条同挡。 */
  bookedIsToday?: boolean
  portfolioTotalCost?: number | null
}

export default function MarketSummaryBar({ rows, posMap, watchMeta, market, mask, onClose, bookedIsToday, portfolioTotalCost }: Props) {
  // v1.8.12 拍板:市场视图只算持仓(与汇总页市场卡、filterFundsRows 市场分支同口径)。
  const stat = useMemo(
    () => computeStat(
      marketTabKey(market), market,
      rows.filter((f) => {
        const p = posMap[f.code]
        return !!p && !p.cleared_today && marketGroupOf(f, watchMeta) === market
      }),
      posMap,
      bookedIsToday,
      portfolioTotalCost,
      heldCodesOf(watchMeta, (meta) => meta.market_group === market),
    ),
    [rows, posMap, watchMeta, market, bookedIsToday, portfolioTotalCost],
  )
  const mm = maskMoney(mask)

  return (
    <div className="asset-bar mkt-sumbar">
      <div className="mkt-sumbar-main">
        <h1 className="mkt-sumbar-name">{market}账户</h1>
        <span
          className="mkt-sumbar-count"
          title={stat.watchCount > 0 ? `估值涨跌家数含自选未持仓 ${stat.watchCount} 只;账户资产/收益仅统计持仓` : undefined}
        >
          <span className="up">{stat.up} ▲</span> <span className="down">{stat.down} ▼</span>
        </span>
      </div>
      <div className="mkt-sumbar-side">
        <div className="asset-kv">
          {/* v1.8.12 #6:「资产」→「账户资产」,与汇总页分组/市场卡同级同名(组合级 hero 是「总资产」)。 */}
          <span className="asset-k">账户资产</span>
          {stat.assets === null ? (
            <span className="asset-val-sm muted" title={unpricedTitle(stat.unpricedCount, '账户资产', true)}>—</span>
          ) : (
            <span className="asset-val-sm">
              {mm(fmtMoney(stat.assets))}
              {stat.unpricedCount > 0 ? <span className="tag tag-pending asset-partial" title={unpricedTitle(stat.unpricedCount, '账户资产', false)}>部分确认</span> : null}
            </span>
          )}
        </div>
        <div className="asset-kv">
          <span
            className="asset-k"
            title={`${stat.todayTitle ?? ''}；该市场收益占参与今日收益的持仓成本${stat.todayDate ? `；估值目标日 ${stat.todayDate}` : ''}`}
          >{stat.todayLabel}</span>
          {stat.todayAmt == null ? (
            <span className="muted" title={stat.navOnlyCount && !stat.todayMissingCount ? '互认基金暂不计算今日收益' : stat.todayKind === 'preview' ? '当前市场今日预估缺失' : stat.todayKind === 'booked' ? '暂无入账(账本冷启动 / 等净值披露)' : '暂无今日估值(休市 / 盘前 / 等净值公布)'}>--</span>
          ) : (
            <span className={dirClass(stat.todayAmt)}>
              {mm(signed(stat.todayAmt))}
              {stat.todayPct != null ? <span className="asset-sub asset-sub-inline" title="对组合贡献：该市场今日收益 ÷ 参与今日收益的持仓成本">{fmtPct(stat.todayPct)}</span> : null}
              {todayCoverageTitle(stat) ? <span className="tag tag-pending sum-pnl-partial" title={todayCoverageTitle(stat)}>部分</span> : null}
            </span>
          )}
        </div>
        <div className="asset-kv">
          <span
            className="asset-k"
            title={`按最新官方净值计算；估值不计入持有收益${stat.officialDate ? `；官方净值日 ${stat.officialDate}` : ''}`}
          >持有收益</span>
          {stat.pnlAmt === null ? (
            <span className="muted" title={pnlCoverageTitle(stat)}>—{stat.mutualPendingCount > 0 ? <> <span className="tag tag-pending sum-pnl-partial">{stat.mutualPendingCount} 只分红待核对，未计入</span></> : null}</span>
          ) : (
            <span className={dirClass(stat.pnlAmt)}>
              {mm(signed(stat.pnlAmt))}
              {stat.pnlPct != null ? <span className="asset-sub asset-sub-inline">{fmtPct(stat.pnlPct)}</span> : null}
              {stat.mutualPendingCount > 0 ? <span className="tag tag-pending sum-pnl-partial">{stat.mutualPendingCount} 只分红待核对，未计入</span> : null}
              {stat.pnlMissingCount > stat.mutualPendingCount ? <span className="tag tag-pending sum-pnl-partial" title={pnlCoverageTitle(stat)}>部分确认</span> : null}
            </span>
          )}
        </div>
        <button
          type="button"
          className="mkt-sumbar-close"
          onClick={onClose}
          aria-label={`关闭${market}账户视图`}
          title="清除市场过滤,回汇总"
        >×</button>
      </div>
    </div>
  )
}

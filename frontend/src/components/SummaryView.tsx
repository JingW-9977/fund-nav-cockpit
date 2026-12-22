import { useMemo } from 'react'
import type { Position, ValuationFund } from '../api/types'
import { dirClass, fmtMoney, fmtPct, pctDir } from '../format'
import { signed } from '../pages/funds/utils'
import { computeStat, heldCodesOf, pnlCoverageTitle, todayCoverageTitle, unpricedTitle, type GroupStat } from '../pages/funds/summary/computeGroupStat'
import { isMarketTab, marketGroupOf, marketTabKey, marketTone } from '../pages/funds/market'
import type { WatchMeta } from '../pages/funds/types'
import { maskMoney } from './MaskContext'
import { Icon } from './icons'
import InfoTip from './InfoTip'


// 这里只给「市场分布」(A股/海外两桶)+「我的分组」(手动分组卡)。
// v1.9.46 起资产金额走势退出收益位置；收益曲线统一由顶部 PortfolioReturnsChart 展示。
// v1.13.3 汇总页改版：市场卡带图标与「持仓占比」条，只写账户资产与持有收益；各市场今日金额与对组合贡献
// 收进上方「今日预估」卡的分市场行(同一批持仓、同一口径)，不在这里重复。
interface Props {
  rows: ValuationFund[]
  posMap: Record<string, Position>
  watchMeta: Record<string, WatchMeta>
  groups: string[]
  // v1.8.3:系统级市场桶(有基金才出),渲染成「市场分布」卡。
  marketGroups: string[]
  mask?: boolean
  onPick: (tab: string) => void
  /** v1.9.20:今晚披露批次已入账(booked_date==北京今日)→ 卡片当日收益切 booked 口径,与头条同挡。 */
  bookedIsToday?: boolean
  portfolioTotalCost?: number | null
}

export default function SummaryView({ rows, posMap, watchMeta, groups, marketGroups, mask, onPick, bookedIsToday, portfolioTotalCost }: Props) {

  // 市场卡(每个非空市场桶一张,复用 computeStat)。key 用 mkt: 前缀,点击经 onPick→setTab
  // 跳对应市场列表;取桶用 marketGroupOf(估值缺失回退 watchMeta)。

  // 不再有「含自选」的混合计数;cleared_today 虚拟行同样不算持仓。
  const isHeldReal = (code: string) => { const p = posMap[code]; return !!p && !p.cleared_today }
  const marketStats = useMemo(
    () => marketGroups.map((mg) =>
      computeStat(marketTabKey(mg), mg,
        rows.filter((f) => isHeldReal(f.code) && marketGroupOf(f, watchMeta) === mg), posMap,
        bookedIsToday, portfolioTotalCost, heldCodesOf(watchMeta, (meta) => meta.market_group === mg))),
    [marketGroups, rows, posMap, watchMeta, bookedIsToday, portfolioTotalCost],  // isHeldReal 由 posMap 派生,不单列依赖
  )

  // 手动分组卡(无「全部」总览卡 —— 总资产已在顶部 hero)。
  const groupStats = useMemo(
    () => groups.map((g) => computeStat(g, g, rows.filter((f) => watchMeta[f.code]?.group === g), posMap, bookedIsToday, portfolioTotalCost,
      heldCodesOf(watchMeta, (meta) => meta.group === g))),
    [groups, rows, posMap, watchMeta, bookedIsToday, portfolioTotalCost],
  )

  const mm = maskMoney(mask)

  // 各市场账户资产之和(组合里已有官方净值的持仓市值)，作为市场卡「持仓占比」与分组卡「占比」的分母。
  const totalAssets = marketStats.reduce((sum, s) => sum + (s.assets ?? 0), 0)
  // 市场卡的占比条只在有两个及以上有资产的市场时画(只有一个市场时满格没有信息)；
  // 分组不一定覆盖全部持仓，分组卡仍各自写「占 x%」。
  const showDist = marketStats.filter((s) => s.assets !== null && s.assets > 0).length > 1

  // 市场卡保留独立 class，市场桶与手动分组通过分区标题与图标 / 色点区分。
  const renderCard = (s: GroupStat) => {
    const market = isMarketTab(s.key)
    const share = s.assets !== null && totalAssets > 0 ? (s.assets / totalAssets) * 100 : null
    const marketShare = market && showDist && share !== null ? share : null
    return (
      <div
        key={s.key}
        className={market ? `sum-card sum-card-market tone-${marketTone(s.name)}` : 'sum-card tone-group'}
        role="button"
        tabIndex={0}
        onClick={() => onPick(s.key)}
        onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); onPick(s.key) } }}
      >
        {/* v1.13.3 按改版稿：市场卡图标独占左列，名称、资产与占比在右(见 cockpit.css .sum-card-market)。 */}
        {market ? <span className="sum-icon" aria-hidden="true"><Icon name={s.name === '海外' ? 'globe' : 'chart'} /></span> : null}
        <div className="sum-head">
          <span className="sum-title">
            {market ? null : <i className="mkt-dot" aria-hidden="true" />}
            <span className="sum-name">{s.name}</span>
            <span className="sum-n" title={s.watchCount > 0 ? `含自选未持仓 ${s.watchCount} 只` : undefined}>{s.count} 只</span>
            <span className="sum-go" aria-hidden="true">›</span>
          </span>
          {/* v1.8.12 #5:▲▼ 是「全组估值涨跌家数」(含自选未持仓),资产/收益仅持仓 ——
              口径维持 2026-06-23 拍板不改,含自选时挂 tooltip 消歧。 */}
          <span
            className="sum-count"
            title={s.watchCount > 0 ? `估值涨跌家数含自选未持仓 ${s.watchCount} 只;账户资产/收益仅统计持仓` : undefined}
          >
            <span className="up">{s.up} ▲</span> <span className="down">{s.down} ▼</span>
          </span>
        </div>
        {/* v1.12.40:资产与「持有收益 | 今日」包一层，卡够宽时并排一行(见 funds-summary.css .sum-body)。 */}
        <div className="sum-body">
          <div className="sum-mid">
            <div className="sum-asset-line">
              {/* v1.12.16:尚无官方净值的持仓不在账户资产里，标「部分确认」;本卡都没有持仓行时显示「—」。 */}
              {s.assets === null ? (
                <div className="sum-assets muted" title={unpricedTitle(s.unpricedCount, '账户资产', true)}>—</div>
              ) : (
                <div className="sum-assets">
                  {mm(fmtMoney(s.assets))}
                  {s.unpricedCount > 0 ? <span className="tag tag-pending asset-partial" title={unpricedTitle(s.unpricedCount, '账户资产', false)}>部分确认</span> : null}
                </div>
              )}
              {!market && share !== null ? <span className="sum-share" title="占各市场账户资产合计的比例">占 {share.toFixed(1)}%</span> : null}
            </div>
          </div>
          {marketShare !== null ? (
            <div className="sum-share-line" title="占各市场账户资产合计的比例">
              <span className="sum-share"><span>持仓占比</span> <b>{marketShare.toFixed(1)}%</b></span>
              <span className="sum-share-bar" aria-hidden="true"><span style={{ width: `${marketShare.toFixed(2)}%` }} /></span>
            </div>
          ) : null}
          <div className="sum-foot">
            <div className="sum-cell">
              <div
                className="sum-k"
                title={`按最新官方净值计算；估值不计入持有收益${s.officialDate ? `；官方净值日 ${s.officialDate}` : ''}`}
              >持有收益<span className="official-suffix">（官方）</span></div>
              {/* v1.12.16 #12:持仓全部缺可用持有收益显示「—」(不按 0、不走脱敏占位);部分缺失标「部分确认」。 */}
              {s.pnlAmt === null ? (
                <div className="muted" title={pnlCoverageTitle(s)}>—{s.mutualPendingCount > 0 ? <> <span className="tag tag-pending sum-pnl-partial">{s.mutualPendingCount} 只分红待核对，未计入</span></> : null}</div>
              ) : (
                <div className={dirClass(s.pnlAmt)}>
                  {mm(signed(s.pnlAmt))}
                  {s.pnlPct != null ? <span className={`sum-pct ${pctDir(s.pnlPct)}`}>{fmtPct(s.pnlPct)}</span> : null}
                  {s.mutualPendingCount > 0 ? <span className="tag tag-pending sum-pnl-partial">{s.mutualPendingCount} 只分红待核对，未计入</span> : null}
                  {s.pnlMissingCount > s.mutualPendingCount ? <span className="tag tag-pending sum-pnl-partial" title={pnlCoverageTitle(s)}>部分确认</span> : null}
                </div>
              )}
            </div>
            {market ? null : (
              <div className="sum-cell">
                <div
                  className="sum-k"
                  title={`${s.todayTitle ?? ''}；该分组收益占参与今日收益的持仓成本${s.todayDate ? `；估值目标日 ${s.todayDate}` : ''}`}
                >{s.todayLabel}</div>
                {s.todayAmt == null ? (
                  <div className="muted" title={s.navOnlyCount && !s.todayMissingCount ? '互认基金暂不计算今日收益' : s.todayKind === 'preview' ? '当前分组今日预估缺失' : s.todayKind === 'booked' ? '暂无入账(账本冷启动 / 等净值披露)' : '暂无今日估值(休市 / 盘前 / 等净值公布)'}>--</div>
                ) : (
                  <div className={dirClass(s.todayAmt)}>
                    {mm(signed(s.todayAmt))}
                    {s.todayPct != null ? <span className={`sum-pct ${pctDir(s.todayPct)}`} title="对组合贡献：该分组今日收益 ÷ 参与今日收益的持仓成本">{fmtPct(s.todayPct)}</span> : null}
                    {todayCoverageTitle(s) ? <span className="tag tag-pending sum-pnl-partial" title={todayCoverageTitle(s)}>部分</span> : null}
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      </div>
    )
  }

  return (
    <>
      {marketStats.length > 0 ? (
        <>
          {/* v1.13.3 按改版稿：市场分布整块放进一张面板，标题与 ⓘ 在面板内。 */}
          <section className="sum-panel sum-panel-markets" aria-label="市场分布">
            <div className="sum-panel-head">
              <div className="sum-section-title">市场分布</div>
              <InfoTip label="市场分布" text="按市场汇总当前持仓：账户资产与持有收益只用官方净值；持仓占比为占各市场账户资产合计的比例；各市场今日金额见上方今日预估卡" />
            </div>
            <div className="sum-grid sum-grid-markets">{marketStats.map((s) => renderCard(s))}</div>
          </section>
        </>
      ) : null}
      {groupStats.length > 0 ? (
        <>
          <div className="sum-section-title">我的分组</div>
          <div className="sum-grid">{groupStats.map((s) => renderCard(s))}</div>
        </>
      ) : null}
    </>
  )
}

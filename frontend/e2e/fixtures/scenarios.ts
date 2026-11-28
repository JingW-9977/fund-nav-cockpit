import { dashboardPayload, deriveDataStatus, deriveModelConfidence, fund, position } from './funds'

// v1.6.27 极端数据 scenario pack(集中化)。
//
// 背景:funds-*.spec.ts 此前各自在 test 内联手搓 dashboard payload 变体
// (长基金名 / 空仓 / 非持仓 / QDII / 官方滞后 / 波动+低可信组合态),同一份 baseline
// 被 spread 改写散落多处,字段名一改全得逐文件追,且容易写歪。
//
// 本文件把这些变体收口成一组 builder:
//   - 纯函数:每个 builder 先 structuredClone(dashboardPayload)(或传入的
//     payload),只改克隆体,绝不 mutate 入参 —— 同一 baseline 反复构造不串味。
//   - 可组合:builder 的第一个参数都是 payload(默认 fresh clone),返回同型
//     Dashboard,所以能层层套用,例如 withLongNames(qdiiFund())。
//   - 复用 funds.ts 的 fund() / position() builder 造新行,不重复声明字段。
//
// structuredClone 是 Node 测试运行时全局可用的深拷贝;这里整份深拷贝默认
// payload 最简单也够快(payload 很小),不做按分支精细 clone。

export type Dashboard = typeof dashboardPayload

// 复现 funds-mobile.spec.ts「今日动向长基金名横向溢出」回归用的两个超长真名。
export const LONG_GAINER_NAME = '广发纳斯达克100指数证券投资基金(QDII)美元现汇联接A'
export const LONG_LOSER_NAME = '招商中证白酒指数分级证券投资基金LOF场外联接A类'

// fresh clone helper:每次构造都从干净 baseline 出发,杜绝跨 test 残留。
const freshClone = (payload?: Dashboard): Dashboard =>
  structuredClone(payload ?? dashboardPayload)

// withLongNames:把涨/跌两只持仓的名字换成超长真名,复现窄屏横向溢出场景。
// 镜像 funds-mobile.spec.ts 当前内联 positions.map(by code)的写法。
export function withLongNames(
  payload?: Dashboard,
  names?: { gainer?: string; loser?: string },
): Dashboard {
  const next = freshClone(payload)
  const gainer = names?.gainer ?? LONG_GAINER_NAME
  const loser = names?.loser ?? LONG_LOSER_NAME
  for (const p of next.portfolio.positions) {
    if (p.code === '270042') p.name = gainer
    else if (p.code === '161725') p.name = loser
  }
  return next
}

// withAllLongNames:把全部基金(valuation/watchlist/positions 三处所有匹配 code)都换超长真名,
// 压测移动端各视图(列表/卡片/汇总)390px 不横向溢出。与 withLongNames(只改 TodayMovers 用的两只
// positions)区分:这个覆盖所有基金、所有视图,供 mobile-overflow.spec.ts 通用守卫用。
export const ALL_LONG_NAMES: Record<string, string> = {
  '270042': '广发纳斯达克100指数证券投资基金(QDII)美元现汇联接A类份额',
  '161725': '招商中证白酒指数分级证券投资基金LOF场外联接A类份额',
  '000001': '华夏成长混合型证券投资基金A类(超长名压测移动端布局不溢出)',
}
export function withAllLongNames(payload?: Dashboard): Dashboard {
  const next = freshClone(payload)
  const rn = (f: { code: string; name: string }): void => {
    const long = ALL_LONG_NAMES[f.code]
    if (long) f.name = long
  }
  next.valuation.funds.forEach(rn)
  next.watchlist.funds.forEach(rn)
  next.portfolio.positions.forEach(rn)
  return next
}

// emptyPortfolio:清空持仓与估值(positions=[] / valuation.funds=[]),summary
// 原样保留;watchlist.funds 可经 opts 覆盖(默认保留 baseline)。镜像
// funds-regression.spec.ts「估值缺失但 watchMeta 仍派生分组/标签」的空仓构造。
export function emptyPortfolio(opts?: {
  watchlistFunds?: Dashboard['watchlist']['funds']
}): Dashboard {
  const next = freshClone()
  next.portfolio.positions = []
  next.valuation.funds = []
  if (opts?.watchlistFunds !== undefined) {
    // structuredClone 隔离:不把 caller 数组按引用塞进返回值,守住「builder 全程不共享入参状态」契约
    next.watchlist.funds = structuredClone(opts.watchlistFunds)
  }
  return next
}

// zeroHoldings:追加一只「只在 watchlist / valuation,不在 positions」的非持仓
// 基金,用于卖出按钮 disabled 等场景。同时塞进 valuation.funds(走 fund())与
// watchlist.funds(字面行)。镜像 funds-mobile.spec.ts 非持仓覆盖的字段。
export function zeroHoldings(
  payload?: Dashboard,
  spec?: { code?: string; name?: string; region?: string },
): Dashboard {
  const next = freshClone(payload)
  const code = spec?.code ?? '300033'
  const name = spec?.name ?? '新基金未持仓'
  const region = spec?.region ?? 'A'
  // 镜像 funds-mobile.spec.ts:valuation 行走 fund(code,name,{est_rate:0.1})——
  // region 不进 valuation override(fund() 默认 region:'A'),只用于下方 watchlist 字面行。
  next.valuation.funds.push(fund(code, name, { est_rate: 0.1 }))
  next.watchlist.funds.push({
    code,
    name,
    region,
    has_position: false,
    algo_id: null,
    desc: '',
    tags: [],
    group: '',
    dca: null,
  })
  return next
}

// qdiiFund:把目标基金标成 QDII(region:'QDII' + medium 置信度 + 'QDII Alpha
// 风险' 理由),同时改 valuation.funds 与 watchlist.funds 两处。默认 270042
// (baseline 本就是 QDII);若 code 不在 payload 里,则补一只全新 QDII 行。
export function qdiiFund(payload?: Dashboard, spec?: { code?: string; name?: string }): Dashboard {
  const next = freshClone(payload)
  const code = spec?.code ?? '270042'
  const valRow = next.valuation.funds.find((f) => f.code === code)
  const watchRow = next.watchlist.funds.find((w) => w.code === code)
  const name = spec?.name ?? valRow?.name ?? watchRow?.name ?? '海外基金'
  if (valRow) {
    valRow.name = name
    valRow.region = 'QDII'
    valRow.confidence = 'medium'
    valRow.confidence_reason = 'QDII Alpha 风险'
    valRow.model_confidence = deriveModelConfidence(valRow)
    valRow.model_confidence_reason = valRow.model_confidence ? valRow.confidence_reason : null
  }
  if (watchRow) {
    watchRow.name = name
    watchRow.region = 'QDII'
  }
  // baseline 里没有这只 → 同时补 valuation 与 watchlist,保持两处一致。
  if (!valRow) {
    next.valuation.funds.push(
      fund(code, name, { region: 'QDII', confidence: 'medium', confidence_reason: 'QDII Alpha 风险' }),
    )
  }
  if (!watchRow) {
    next.watchlist.funds.push({
      code,
      name,
      region: 'QDII',
      has_position: false,
      algo_id: null,
      desc: '',
      tags: [],
      group: '',
      dca: null,
    })
  }
  return next
}

// withOfficialLag:把目标持仓标成「官方滞后」(official_daily_pnl_status='stale'
// + official_nav_date=navDate),estimated_daily_pnl 维持不变 —— 复现「有盘中
// 预估但官方 nav 滞后」的精确定位场景。默认 161725 / '2026-05-26'(同 baseline)。
export function withOfficialLag(
  payload?: Dashboard,
  spec?: { code?: string; navDate?: string },
): Dashboard {
  const next = freshClone(payload)
  const code = spec?.code ?? '161725'
  const navDate = spec?.navDate ?? '2026-05-26'
  for (const p of next.portfolio.positions) {
    if (p.code === code) {
      p.official_daily_pnl_status = 'stale'
      p.official_nav_date = navDate
      p.data_status = deriveDataStatus(p.estimated_daily_pnl_status, p.official_daily_pnl_status, p.market_closed_today)
    }
  }
  return next
}

// allQdii:把全组合(valuation.funds + watchlist.funds 两处所有行)统统标成
// region:'QDII',压测「列表/卡片每一行都挂 QDII 徽标」不崩。复用 qdiiFund 的
// 单行口径,但范围覆盖所有 code(qdiiFund 只改一只)。confidence/reason 不强改 ——
// 各行保留 baseline 置信度(270042 已 medium,161725/000001 维持原值),只动 region,
// 让"全 QDII"与"普通/低可信"正交,断言只锁 region 徽标本体不受置信度耦合。
// v1.12.17 #13:估值行同时标 active_qdii(后端判定的主动管理型跨境基金),主动风险仍只按指标升 alpha。
export function allQdii(payload?: Dashboard): Dashboard {
  const next = freshClone(payload)
  for (const f of next.valuation.funds) {
    f.region = 'QDII'
    f.active_qdii = true
  }
  for (const w of next.watchlist.funds) w.region = 'QDII'
  return next
}

// allOfficialLag:把全部持仓标成官方滞后(official_daily_pnl_status='stale' +
// official_nav_date=navDate),且清掉 official_daily_pnl(滞后时官方金额本就缺,
// 留着会让 displayDailyPnl 误判成 'official' 档)。estimated_daily_pnl 维持 baseline ——
// 复现「全组合官方 NAV 滞后但仍有盘中预估」汇总态(SummaryBar「收益质量 · 滞后 N」chip)。
// 与 withOfficialLag(只改一只)区分:这个一次性覆盖全部持仓。
export function allOfficialLag(payload?: Dashboard, spec?: { navDate?: string }): Dashboard {
  const next = freshClone(payload)
  const navDate = spec?.navDate ?? '2026-05-26'
  for (const p of next.portfolio.positions) {
    p.official_daily_pnl_status = 'stale'
    p.official_nav_date = navDate
    // 官方滞后 = 今日官方金额未公布;清掉以免 displayDailyPnl 仍走 'official' 确认档。
    p.official_daily_pnl = null
    p.official_daily_pnl_pct = null
    p.official_daily_pnl_date = null
    p.daily_pnl_error = null
    p.daily_pnl_error_pct = null
    p.data_status = deriveDataStatus(p.estimated_daily_pnl_status, p.official_daily_pnl_status, p.market_closed_today)
  }
  return next
}

// emptyWatchlist:清空 watchlist.funds(positions / valuation 原样保留),复现
// 「有持仓/估值但自选列表为空」——「自选」tab 空态(FundsEmptyState「暂无自选」)
// 不应崩。与 emptyPortfolio(清持仓+估值、保留 watchlist)互为镜像极端态。
export function emptyWatchlist(payload?: Dashboard): Dashboard {
  const next = freshClone(payload)
  next.watchlist.funds = []
  return next
}

// withValuationException:把目标估值行标成 anomaly=true + low 置信度 + 理由,复现
// 「波动 + 低可信」组合态。v1.9.6 P2-3 拆义:anomaly 是跨日波动提示、confidence 是质量,
// 二者独立;status 徽标低可信优先。默认 000001(baseline 本就 confidence:'low')。
export function withValuationException(
  payload?: Dashboard,
  spec?: { code?: string; reason?: string },
): Dashboard {
  const next = freshClone(payload)
  const code = spec?.code ?? '000001'
  const reason = spec?.reason ?? '近窗实测误差偏大'
  for (const f of next.valuation.funds) {
    if (f.code === code) {
      f.anomaly = true
      f.confidence = 'low'
      f.confidence_reason = reason
      // 同后端口径:估值源为空 / 官方时模型质量不适用(null),其余才是模型 low。
      f.model_confidence = deriveModelConfidence(f)
      f.model_confidence_reason = f.model_confidence ? reason : null
    }
  }
  return next
}

// position re-export:供 consumer 在需要时直接造持仓行(与 fund 同源 funds.ts)。
export { position }

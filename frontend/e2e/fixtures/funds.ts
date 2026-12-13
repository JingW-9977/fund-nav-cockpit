import { type Page } from '@playwright/test'

// 与后端 web/services/valuation_semantics.py 同一把尺子:估值源为空 / 「官方」时展示值不是模型估算,
// 模型质量不适用(null)。夹具只给 confidence 时按此派生 model_confidence;显式覆写优先。
export const isLifecycleSource = (src: unknown) => {
  const text = String(src ?? '').trim()
  return !text || text === '官方'
}

/** 场景在构造后改了 confidence / est_source 时用它重算 model_confidence(同后端口径)。 */
export const deriveModelConfidence = (row: { est_source?: unknown; confidence?: unknown }) => (
  isLifecycleSource(row.est_source) ? null : row.confidence
)

// 与 valuation_semantics.derive_data_status 同序:持仓行恒带 data_status,夹具按两台状态机派生。
export function deriveDataStatus(est: unknown, off: unknown, marketClosed: unknown): string {
  if (est === 'cleared_today') return 'cleared_today'
  if (off === 'confirmed_today') return 'confirmed'
  if (est === 'echo_official') return 'echo_official'
  if (est === 'echo_estimate') return 'pending_disclosure'
  if (est === 'locked_intraday') return 'locked'
  if (est === 'live_row') return 'live'
  if (marketClosed) return 'closed'
  if (off === 'stale') return 'awaiting_official'
  return 'missing'
}

const fundRow = (code: string, name: string, overrides: Record<string, unknown> = {}) => ({
  code,
  name,
  effective_date: '20260527',
  est_rate: 0.42,
  est_nav: 1.501,
  est_source: '实时拟合',
  est_rate_raw: 0.45,
  error_offset: 0.03,
  error_history_n: 12,
  fit_mae: 0.22,
  est_rate_band: 0.45,
  // v1.9.3 #4(codex round-5):band 现行契约 —— source=error_history_resid(校正后残差),
  // n ≤ _BAND_RECENT_N=10(旧夹具 rolling_mae/n=12 不存在于生产者,bandSourceLabel 对未知
  // 值原样透出,抽屉会显示技术串)。
  est_rate_band_source: 'error_history_resid',
  est_rate_band_n: 10,
  est_rate_low: -0.03,
  est_rate_high: 0.87,
  fx_adjustment_pp: 0,
  fx_pair: null,
  region: 'A',
  is_today_real: true,
  est_time: '2026-05-27 14:30',
  anomaly: false,
  confidence: 'high',
  confidence_reason: '有效盘中估值',
  candidates: [
    { method: 'fit', rate: 0.42, error_recent: 0.18, selected: true, win_rate_recent: 0.6, sample_n: 8 },
  ],
  actual: { nav: 1.5, rate: 0.12, date: '2026-05-27' },
  accuracy: {
    mae_recent_5: 0.21,
    bias_recent_5: -0.03,
    last_error: 0.08,
    worst_recent: 0,
    sample_count: 12,
  },
  ...overrides,
})

export const fund = (code: string, name: string, overrides: Record<string, unknown> = {}) => {
  const row = fundRow(code, name, overrides)
  const lifecycle = isLifecycleSource(row.est_source)
  return {
    model_confidence: lifecycle ? null : row.confidence,
    model_confidence_reason: lifecycle ? null : row.confidence_reason,
    official_rate_unusable: false,
    ...row,
  }
}

const positionRow = (code: string, name: string, overrides: Record<string, unknown> = {}) => ({
  code,
  name,
  shares: 1000,
  cost: 1.4,
  nav: 1.5,
  market_val: 1500,
  total_cost: 1400,
  pnl_rate: 7.14,
  est_rate: 0.42,
  holding_days: 365,
  is_today_real: true,
  pending: false,
  tags: null,
  weight_pct: 33.3,
  estimated_daily_pnl: 6,
  estimated_daily_pnl_pct: 0.42,
  estimated_daily_pnl_source: '实时拟合',
  estimated_daily_pnl_time: '2026-05-27 14:30',
  estimated_daily_pnl_status: 'live_row',
  estimated_daily_pnl_locked_at: null,
  official_daily_pnl: null,
  official_daily_pnl_pct: null,
  official_daily_pnl_date: null,
  official_daily_pnl_status: 'missing',
  official_nav_date: null,
  daily_pnl_error: null,
  daily_pnl_error_pct: null,
  // v1.9.15:汇总/市场卡只读闭合 preview 契约；默认行模拟 A 股实时估值。
  preview_daily_pnl: 6,
  preview_kind: 'live',
  preview_nav_date: '2026-05-27',
  pnl_est_confidence: 'high',
  pnl_est_reason: '有效盘中估值',
  ...overrides,
})

export const position = (code: string, name: string, overrides: Record<string, unknown> = {}) => {
  const row = positionRow(code, name, overrides)
  const lifecycle = isLifecycleSource(row.estimated_daily_pnl_source)
  return {
    data_status: deriveDataStatus(row.estimated_daily_pnl_status, row.official_daily_pnl_status, row.market_closed_today),
    pnl_model_confidence: lifecycle ? null : row.pnl_est_confidence,
    pnl_model_confidence_reason: lifecycle ? null : row.pnl_est_reason,
    ...row,
  }
}

export const dashboardPayload = {
  funds_revision: 'fixture-rev1',
  valuation: {
    cached: false,
    server_elapsed_ms: 18,
    market_times: {
      // v1.6.45:status 对齐后端真实中文契约(交易中/已休市;旧 'open' 是前端自创值)。
      // 基线给「已休市」= 盘后 5m 自动刷新 —— 测试期间零自动 tick,需要盘中行为的 spec 自行覆写。
      cn: { status: '已休市', text: '已休市', indices: [] },
      us: { status: '已休市', text: '美股休市', indices: [] },
    },
    funds: [
      fund('270042', '广发纳指', { region: 'QDII', market_group: '海外', confidence: 'medium', confidence_reason: 'QDII Alpha 风险' }),
      fund('161725', '招商白酒', { est_rate: -0.35, est_nav: 1.195, region: 'A', market_group: 'A股' }),
      fund('000001', '华夏成长', { est_rate: null, est_nav: null, est_source: null, is_today_real: false, confidence: 'low', market_group: 'A股' }),
    ],
  },
  watchlist: {
    funds: [
      { code: '270042', name: '广发纳指', region: 'QDII', market_group: '海外', has_position: true, algo_id: 'qdii_fit', desc: '', tags: ['海外'], group: '海外', dca: null },
      { code: '161725', name: '招商白酒', region: 'A', market_group: 'A股', has_position: true, algo_id: 'industry_fit', desc: '', tags: ['消费'], group: '', dca: null },
      { code: '000001', name: '华夏成长', region: 'A', market_group: 'A股', has_position: true, algo_id: null, desc: '', tags: [], group: '', dca: null },
    ],
  },
  portfolio: {
    positions: [
      position('270042', '广发纳指', {
        official_daily_pnl: 5.5,
        official_daily_pnl_pct: 0.39,
        official_daily_pnl_date: '2026-05-27',
        official_daily_pnl_status: 'confirmed_today',
        official_nav_date: '2026-05-27',
        daily_pnl_error: 0.5,
        daily_pnl_error_pct: 0.03,
        preview_daily_pnl: 5.5,
        preview_kind: 'official',
        preview_nav_date: '2026-05-27',
      }),
      position('161725', '招商白酒', {
        estimated_daily_pnl: -4.9,
        preview_daily_pnl: -4.9,
        preview_kind: 'live',
        preview_nav_date: '2026-05-27',
        official_daily_pnl_status: 'stale',
        official_nav_date: '2026-05-26',
        pnl_est_confidence: 'medium',
      }),
      position('000001', '华夏成长', {
        estimated_daily_pnl: null,
        estimated_daily_pnl_pct: null,
        estimated_daily_pnl_source: null,
        estimated_daily_pnl_time: null,
        estimated_daily_pnl_status: 'missing',
        official_daily_pnl_status: 'missing',
        preview_daily_pnl: null,
        preview_kind: 'missing',
        preview_nav_date: '2026-05-27',
        pnl_est_confidence: null,
        pnl_est_reason: null,
      }),
    ],
    summary: {
      total_market: 4500,
      total_cost: 4200,
      total_rate: 7.14,
      estimated_daily_pnl: 1.1,
      estimated_daily_pnl_pct: 0.03,
      official_daily_pnl: 5.5,
      official_daily_pnl_pct: 0.13,
      daily_pnl_error: 0.5,
      daily_pnl_error_pct: 0.01,
      preview_daily_pnl: 0.6,
      preview_daily_pnl_pct: 0.01,
      preview_holding_pnl: 0.6,
      preview_sell_pnl: 0,
      preview_as_of: '2026-05-27T14:30:00+08:00',
      preview_official_count: 1,
      preview_live_count: 1,
      preview_locked_count: 0,
      preview_pending_count: 0,
      preview_closed_count: 0,
      preview_missing_count: 1,
      booked_daily_pnl: 25,
      booked_daily_pnl_pct: 0.6,
      booked_date: '2026-05-26',
      booked_count: 2,
      booked_missing_count: 1,
      booked_cleared_pnl: 3,
      daily_pnl_official_count: 1,
      daily_pnl_estimated_count: 1,
      daily_pnl_missing_count: 1,
      daily_pnl_error_matched_count: 1,
    },
  },
  // v1.6.8 P1-6:portfolio_history 字段从 /api/dashboard 移除(v1.6.7 P1-1
  // 已经走 /api/portfolio/history 懒加载),mock 不再帮老契约兜底。
  low_confidence_count: 1,
}

// v1.6.8 P1-6:/api/portfolio/history 是首屏 trust panel 展开走的懒加载端点。
// 之前 dashboardPayload 自带 portfolio_history 字段,实际只是 mock 兜底 v1.6.7 前
// 的老契约,有掩盖 hook 重发请求的风险。现在单独 fulfill,与生产契约一致。
function historyDateBjt(daysAgo: number): string {
  return new Date(Date.now() + 8 * 3600_000 - daysAgo * 86_400_000).toISOString().slice(0, 10)
}

export const portfolioHistoryPayload = {
  days: 365,
  history: [
    // v1.8.3:by_market(按市场每日市值)供汇总页市场卡走势线;A股 + 海外其他 之和 = market_val。
    // 资产条严格取最近 30 个自然日；测试夹具按北京时间滚动，避免固定日期随时间变成陈旧数据。
    { date: historyDateBjt(2), market_val: 4400, total_cost: 4200, pnl_rate: 4.7, fund_count: 3, by_market: { 'A股': 3000, '海外其他': 1400 } },
    { date: historyDateBjt(1), market_val: 4500, total_cost: 4200, pnl_rate: 7.14, fund_count: 3, by_market: { 'A股': 3100, '海外其他': 1400 } },
  ],
}

/** v1.12.12:收益日历由后端按官方净值日逐月计算并标完整性；夹具给两个已完成月份与一个进行中月份。 */
function earningsMonth(month: string, pnl: number, status: 'complete' | 'in_progress' = 'complete') {
  return {
    month, pnl, status, approximate: false, approximate_codes: [], missing_dates: [], missing_codes: [],
    pending_dates: [], confirmed_through: status === 'complete' ? `${month}-28` : `${month}-26`,
  }
}

export const monthlyEarningsPayload = {
  schema: 'portfolio_monthly_earnings_v1',
  state: 'ready',
  retry_after_ms: null,
  result: {
    algorithm_version: 'monthly_official_earnings_v1',
    computed_at: '2026-05-27T06:00:00+00:00',
    business_day: '2026-05-27',
    start: '2026-03-02',
    confirmed_through: '2026-05-26',
    frozen_from: '2026-05-20',
    months: [earningsMonth('2026-03', 820.5), earningsMonth('2026-04', -310.25), earningsMonth('2026-05', 284.53, 'in_progress')],
    years: [{ year: '2026', pnl: 794.78, status: 'in_progress', approximate: false, partial_months: [] }],
    approximate_funds: [],
    unavailable_codes: [],
    stale_codes: [],
  },
}

/** v1.9.46:/api/portfolio/returns 正式收益曲线；资产历史仅留给资产走势与兼容测试。 */
export const portfolioReturnsPayload = {
  formula_version: 'portfolio_twr_official_v1',
  as_of: '2026-05-27',
  scope: 'all',
  range: {
    period: 'days', days: 30, requested_start: '2026-04-27', period_start: '2026-05-23',
    period_complete: true, end: '2026-05-28',
  },
  coverage_thresholds: { official_min_pct: 95, partial_min_pct: 80 },
  summary: { period_return: 2.31, period_pnl: 284.53, holding_return: 7.14, precision: 'exact' },
  points: [
    {
      date: '2026-05-23', interval_start: null, daily_return: 0, cumulative_return: 0,
      daily_pnl: 0, cumulative_pnl: 0, actual_exposure: 0, covered_exposure: 0,
      closing_exposure: 4_200, coverage_pct: 100, quality: 'baseline', precision: 'exact', events: ['buy'],
    },
    {
      date: '2026-05-26', interval_start: '2026-05-23', daily_return: 1.2, cumulative_return: 1.2,
      daily_pnl: 50.4, cumulative_pnl: 50.4, actual_exposure: 4_200, covered_exposure: 3_780,
      closing_exposure: 4_250.4, coverage_pct: 90, quality: 'partial', precision: 'exact', events: [],
    },
    {
      date: '2026-05-27', interval_start: '2026-05-26', daily_return: 1.096838, cumulative_return: 2.31,
      daily_pnl: 234.13, cumulative_pnl: 284.53, actual_exposure: 4_250.4, covered_exposure: 4_250.4,
      closing_exposure: 4_484.53, coverage_pct: 98.7, quality: 'official', precision: 'exact', events: ['cash_dividend'],
    },
  ],
  preview: {
    date: '2026-05-28', base_date: '2026-05-27', base_quality: 'official',
    base_exposure: 4_484.53, base_age_days: 1, as_of: '2026-05-28T14:30:00+08:00',
    daily_return: -0.044495, cumulative_return: 2.264477, daily_pnl: -1.9954, cumulative_pnl: 282.53,
    quality: 'estimated', contribution_count: 2, missing_count: 1, deduplicated_count: 1, mixed_nav_dates: false,
  },
  comparison_domain: {
    cumulative_return: { min: -0.5, max: 3.2 },
    cumulative_pnl: { min: -40, max: 360 },
  },
  quality: {
    precision: 'exact', degraded_codes: [], degraded_reasons: {},
    nav_unavailable_codes: [], earnings_degraded_codes: [],
  },
  fingerprints: { transactions: 'sha256:e2e-transactions', nav_data: 'sha256:e2e-nav' },
}

export const portfolioReturnsCacheToken = {
  schema: 'portfolio_returns_cache_token_v1' as const,
  account: 'admin',
  data_token: 'e2e-returns-facts',
  exact_revalidate_after_seconds: 21600,
}

// 收益明细首开走全集接口；夹具也提供五个期间 × 三个市场，覆盖切换范围时的缓存路径。
export function portfolioReturnsBootstrapPayload(
  transform: (payload: typeof portfolioReturnsPayload, scope: 'all' | 'a_share' | 'overseas', period: 'days' | 'ytd' | 'holding', days: number | null) => typeof portfolioReturnsPayload = (payload) => payload,
) {
  const ranges = Object.fromEntries(([
    ['days=7&period=days', 'days', 7],
    ['days=30&period=days', 'days', 30],
    ['days=90&period=days', 'days', 90],
    ['days=30&period=ytd', 'ytd', 30],
    ['days=30&period=holding', 'holding', 30],
  ] as const).map(([key, period, days]) => [key, Object.fromEntries(
    (['all', 'a_share', 'overseas'] as const).map((scope) => [scope, {
      ...transform(structuredClone(portfolioReturnsPayload), scope, period, period === 'days' ? days : null),
      scope,
      range: { ...portfolioReturnsPayload.range, period, days: period === 'days' ? days : null },
    }]),
  )]))
  return {
    schema: 'portfolio_returns_bootstrap_v1' as const,
    ranges,
    cache_identity: portfolioReturnsCacheToken,
  }
}

export async function mockApi(page: Page) {
  await page.route('**/*', async (route) => {
    const requestUrl = new URL(route.request().url())
    const path = requestUrl.pathname
    if (path === '/healthz') {
      // 新版顶栏读取版本信息；演示测试不依赖真实后端，也不把连接失败刷进日志。
      await route.fulfill({ json: { status: 'ok', version: 'e2e' } })
      return
    }
    if (path === '/api/auth/status') {
      // v1.6.42:对齐真实契约 logged_in(旧 mock 误写 authenticated,UserMenu 永远兜底「账户」);
      // expires_at 固定远期(2100-01-01),不触发临期预警、保持像素确定。
      await route.fulfill({ json: { logged_in: true, user: 'admin', role: 'admin', expires_at: 4102444800 } })
      return
    }
    if (path === '/api/portfolio/returns/cache-token') {
      await route.fulfill({ json: portfolioReturnsCacheToken })
      return
    }
    if (path === '/api/dashboard') {
      await route.fulfill({ json: dashboardPayload })
      return
    }
    if (path === '/api/portfolio/history') {
      await route.fulfill({ json: portfolioHistoryPayload })
      return
    }
    if (path === '/api/portfolio/earnings/monthly') {
      await route.fulfill({ json: monthlyEarningsPayload })
      return
    }
    if (path === '/api/portfolio/returns/bootstrap') {
      await route.fulfill({ json: portfolioReturnsBootstrapPayload() })
      return
    }
    if (path === '/api/portfolio/returns') {
      const scope = requestUrl.searchParams.get('scope') ?? 'all'
      const period = requestUrl.searchParams.get('period') ?? 'days'
      const days = Number(requestUrl.searchParams.get('days') ?? 30)
      await route.fulfill({
        json: {
          ...portfolioReturnsPayload,
          scope,
          range: {
            ...portfolioReturnsPayload.range,
            period,
            days: period === 'days' ? days : null,
          },
        },
      })
      return
    }
    const buyFee = /^\/api\/funds\/(\d{6})\/buy-fee$/.exec(path)
    if (buyFee) {
      // v1.12.26:买入弹窗默认申购费率(招行口径：原费率 × 一折)
      await route.fulfill({
        json: { code: buyFee[1], fee_rate: '0.0012', source_rate: '0.012', discount: '0.1', basis: 'cmb_discount' },
      })
      return
    }
    if (path === '/api/fund-search') {
      // SearchAddBar 对 fund-search 响应做 results.filter —— 缺 results 字段会 .filter 炸白屏。
      // 默认回合法空结果(对齐生产契约形态);需具体命中的 test 自行后注册 route 覆盖(后注册优先)。
      await route.fulfill({ json: { keyword: '', results: [] } })
      return
    }
    if (path.startsWith('/api/')) {
      await route.fulfill({ json: {} })
      return
    }
    await route.continue()
  })
}

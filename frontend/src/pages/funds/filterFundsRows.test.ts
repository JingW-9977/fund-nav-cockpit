// v1.6.11 P1:filterFundsRows 纯函数单测。
//   重点覆盖 pnlQualityFilter 的边界(v1.6.10 review-fix 核心:官方滞后但仍有估值的
//   基金在 pnlQualityFilter='stale' 能命中)。

import { describe, expect, it } from 'vitest'
import type { Position } from '../../api/types'
import { filterFundsRows, type FilterOptions } from './filterFundsRows'
import type { FundsRow, WatchMeta } from './types'

const row = (overrides: Partial<FundsRow> = {}): FundsRow => ({
  code: '000001', name: 'A', tags: [], dca: null,
  effective_date: '2026-05-27', region: 'A',
  est_rate: 1.0, est_nav: 1.1, est_source: 'x', est_time: '14:30',
  confidence: 'high', anomaly: false,
  today_amt: null, daily_pnl_error: null,
  ...overrides,
} as FundsRow)

const pos = (overrides: Partial<Position> = {}): Position => ({
  code: '000001', name: 'A',
  shares: 100, cost: 1, nav: 1.1,
  market_val: 110, total_cost: 100, pnl_rate: 0.1,
  weight_pct: 10, holding_days: 30,
  ...overrides,
} as Position)

const wm = (overrides: Partial<WatchMeta> = {}): WatchMeta => ({
  has_position: true, desc: '', tags: [], group: '', dca: null,
  ...overrides,
})

const base = (): FilterOptions => ({
  tab: 'all', activeTag: null, q: '',
  riskFilter: null, pnlQualityFilter: null,
  watchMeta: {}, posMap: {},
})

describe('filterFundsRows / tab', () => {
  it("tab='holding' 排除非持仓基金", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' })]
    const opts = { ...base(), tab: 'holding', posMap: { A: pos({ code: 'A' }) } }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  it("tab='watch' 排除持仓基金", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' })]
    const opts = { ...base(), tab: 'watch', posMap: { A: pos({ code: 'A' }) } }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['B'])
  })

  // v1.9.16:「全部」tab 下线后,cleared_today 虚拟行归入持仓 tab 展示当日卖出结果；
  // watch tab 继续排除,避免同一基金在持仓/自选重复出现。
  it("tab='holding' 保留 cleared_today 虚拟行供清仓当日核对", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' })]
    const opts = {
      ...base(), tab: 'holding',
      posMap: { A: pos({ code: 'A' }), B: pos({ code: 'B', shares: 0, cleared_today: true }) },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A', 'B'])
  })

  it("tab='watch' 也排除 cleared_today 虚拟行(今天有 sell 不算 watch)", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' })]
    const opts = {
      ...base(), tab: 'watch',
      posMap: { B: pos({ code: 'B', shares: 0, cleared_today: true }) },
    }
    // A 无 pos → watch tab 显示;B 是虚拟行,虽非真持仓但 posMap 有,仍按 watch 排除
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  it("tab='<group>' 命中 watchMeta.group", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' }), row({ code: 'C' })]
    const opts = {
      ...base(), tab: '股票',
      watchMeta: { A: wm({ group: '股票' }), B: wm({ group: '债券' }), C: wm({ group: '股票' }) },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code).sort()).toEqual(['A', 'C'])
  })
})

describe('filterFundsRows / activeTag + q', () => {
  it('activeTag 命中 tags 中含此 tag 的', () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' })]
    const opts = {
      ...base(), activeTag: 'core',
      watchMeta: { A: wm({ tags: ['core', 'tech'] }), B: wm({ tags: ['satellite'] }) },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  it('q 模糊命中 name 或 code(小写匹配)', () => {
    const rows = [row({ code: '000001', name: '招商白酒' }), row({ code: '000002', name: '广发纳指' })]
    const opts = { ...base(), q: '白酒' }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['000001'])
    const opts2 = { ...base(), q: '000002' }
    expect(filterFundsRows(rows, opts2).map((r) => r.code)).toEqual(['000002'])
  })
})

describe('filterFundsRows / riskFilter', () => {
  it("riskFilter='low' 在当前范围命中低可信基金；holding 仍只匹配持仓", () => {
    const rows = [
      row({ code: 'A', model_confidence: 'low' }),  // 不持仓
      row({ code: 'B', model_confidence: 'low' }),
      row({ code: 'C', model_confidence: 'high' }),
    ]
    const opts = {
      ...base(), riskFilter: 'low' as const,
      posMap: { B: pos({ code: 'B' }), C: pos({ code: 'C' }) },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A', 'B'])
    expect(filterFundsRows(rows, { ...opts, tab: 'holding' }).map((r) => r.code)).toEqual(['B'])
    expect(filterFundsRows(rows, { ...opts, tab: 'watch' }).map((r) => r.code)).toEqual(['A'])
  })

  it("riskFilter='low' 只看 model_confidence:冷启动 verifying 排除、官净未披露(null)不算低可信", () => {
    const rows = [
      // 冷启动降档:模型 low 但效果层 verifying → 不算数据风险(与汇总计数同口径)
      row({ code: 'A', model_confidence: 'low', adapt_status: 'verifying' }),
      // FOF 波动守门:adapt_status=exact 但 model_confidence=low → 仍是真实模型质量风险
      row({ code: 'B', model_confidence: 'low', adapt_status: 'exact' }),
      // 生命周期裁决:裸 confidence=low(沿用昨日结算)而 model_confidence=null → 不入选
      row({ code: 'C', confidence: 'low', model_confidence: null, adapt_status: 'exact' }),
    ]
    const opts = {
      ...base(), riskFilter: 'low' as const,
      posMap: { A: pos({ code: 'A' }), B: pos({ code: 'B' }), C: pos({ code: 'C' }) },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['B'])
  })

  it("riskFilter='qdii' 仅筛主动 QDII 风险，不把被动 QDII 归属带入", () => {
    const rows = [
      row({ code: 'A', region: 'QDII', confidence: 'high', fit_mae: 0.2 }),
      row({ code: 'B', region: 'QDII', active_qdii: true, confidence: 'high', fit_mae: 0.9 }),
      row({ code: 'D', region: 'US', active_qdii: false, confidence: 'high', fit_mae: 0.9 }),  // 美股指数 QDII
      row({ code: 'C', region: 'A', confidence: 'low', fit_mae: 1.2 }),
    ]
    const opts = {
      ...base(), riskFilter: 'qdii' as const,
      posMap: { A: pos({ code: 'A' }), B: pos({ code: 'B' }), C: pos({ code: 'C' }), D: pos({ code: 'D' }) },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['B'])
  })

  // v1.6.57 codex P2-3:风险 filter 语义是"当前持仓内 X" — 虚拟「今日已卖」行虽然 posMap 命中,
  // 已清仓不算持仓,不该通过风险 filter chip 显示。
  it("riskFilter='qdii' 排除 cleared_today 虚拟行(已清仓不算持仓)", () => {
    const rows = [
      row({ code: 'A', region: 'QDII', active_qdii: true, fit_mae: 0.9 }),  // 真持仓主动 QDII
      row({ code: 'B', region: 'QDII', active_qdii: true, fit_mae: 0.9 }),  // 虚拟「今日已卖」QDII
    ]
    const opts = {
      ...base(), riskFilter: 'qdii' as const,
      posMap: {
        A: pos({ code: 'A' }),
        B: pos({ code: 'B', shares: 0, cleared_today: true }),
      },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  it("riskFilter='anomaly' 命中 anomaly=true 且持仓", () => {
    const rows = [row({ code: 'A', anomaly: true }), row({ code: 'B', anomaly: false })]
    const opts = {
      ...base(), riskFilter: 'anomaly' as const,
      posMap: { A: pos({ code: 'A' }), B: pos({ code: 'B' }) },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })
})

describe('filterFundsRows / pnlQualityFilter (精筛 locked/live/stale/both_missing)', () => {
  it("pnlQualityFilter='locked' 命中 est_status='locked_intraday'", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' })]
    const opts = {
      ...base(), pnlQualityFilter: 'locked' as const,
      posMap: {
        A: pos({ code: 'A', estimated_daily_pnl_status: 'locked_intraday' }),
        B: pos({ code: 'B', estimated_daily_pnl_status: 'live_row' }),
      },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  // v1.6.58:'locked' 严格只命中 locked_intraday(今日盘中冻结),echo_official 不命中
  // (echo 是昨日同源,不是盘中预估)。
  it("pnlQualityFilter='locked' 不命中 echo_official(v1.6.58 语义分离)", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' }), row({ code: 'C' })]
    const opts = {
      ...base(), pnlQualityFilter: 'locked' as const,
      posMap: {
        A: pos({ code: 'A', estimated_daily_pnl_status: 'locked_intraday' }),
        B: pos({ code: 'B', estimated_daily_pnl_status: 'echo_official' }),
        C: pos({ code: 'C', estimated_daily_pnl_status: 'live_row' }),
      },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  it("pnlQualityFilter='live' 命中 est_status='live_row'", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' })]
    const opts = {
      ...base(), pnlQualityFilter: 'live' as const,
      posMap: {
        A: pos({ code: 'A', estimated_daily_pnl_status: 'locked_intraday' }),
        B: pos({ code: 'B', estimated_daily_pnl_status: 'live_row' }),
      },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['B'])
  })

  // ★ v1.6.10 review-fix 核心:招商白酒 stale + 仍有 estimated 必须能定位
  it("★ pnlQualityFilter='stale' 命中 official_status='stale'(含仍有 estimated 的基金)", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' })]
    const opts = {
      ...base(), pnlQualityFilter: 'stale' as const,
      posMap: {
        A: pos({
          code: 'A',
          official_daily_pnl: null,
          official_daily_pnl_status: 'stale',
          estimated_daily_pnl: 8.5,
          estimated_daily_pnl_status: 'locked_intraday',
        }),
        B: pos({ code: 'B', official_daily_pnl_status: 'confirmed_today' }),
      },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  // ★ 用户要求:both_missing 只命中两端都缺,不要命中半 missing 的
  it("★ pnlQualityFilter='both_missing' 只命中 est_status='missing' AND off_status='missing'", () => {
    const rows = [row({ code: 'A' }), row({ code: 'B' }), row({ code: 'C' }), row({ code: 'D' })]
    const opts = {
      ...base(), pnlQualityFilter: 'both_missing' as const,
      posMap: {
        // data_status 由后端 derive_data_status 投影(两端都缺 → missing),前端只认它。
        A: pos({ code: 'A', estimated_daily_pnl_status: 'missing', official_daily_pnl_status: 'missing', data_status: 'missing' }),
        B: pos({ code: 'B', estimated_daily_pnl_status: 'missing', official_daily_pnl_status: 'stale', data_status: 'awaiting_official' }),
        C: pos({ code: 'C', estimated_daily_pnl_status: 'live_row', official_daily_pnl_status: 'missing', data_status: 'live' }),
        D: pos({ code: 'D', estimated_daily_pnl_status: 'live_row', official_daily_pnl_status: 'confirmed_today', data_status: 'confirmed' }),
      },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  it('非持仓基金 pnlQualityFilter 不命中', () => {
    const rows = [row({ code: 'A' })]
    const opts = { ...base(), pnlQualityFilter: 'locked' as const, posMap: {} }
    expect(filterFundsRows(rows, opts)).toEqual([])
  })
})

describe('filterFundsRows / 市场视图 (mkt: 前缀, v1.8.3)', () => {
  it("tab='mkt:海外' 命中 row.market_group==='海外' 且持仓(v1.8.12 市场视图只算持仓)", () => {
    const rows = [
      row({ code: 'A', market_group: '海外' }),
      row({ code: 'B', market_group: 'A股' }),
      row({ code: 'C', market_group: 'A股' }),
    ]
    const posMap = { A: pos({ code: 'A' }), B: pos({ code: 'B' }), C: pos({ code: 'C' }) }
    expect(filterFundsRows(rows, { ...base(), tab: 'mkt:海外', posMap }).map((r) => r.code)).toEqual(['A'])
  })

  it('市场视图排除未持仓自选与 cleared_today 虚拟行(未持仓全归自选 tab)', () => {
    const rows = [
      row({ code: 'A', market_group: '海外' }),   // 持仓 → 显示
      row({ code: 'B', market_group: '海外' }),   // 未持仓自选 → 不显示
      row({ code: 'C', market_group: '海外' }),   // 今日清仓虚拟行 → 不显示
    ]
    const posMap = { A: pos({ code: 'A' }), C: pos({ code: 'C', shares: 0, cleared_today: true }) }
    expect(filterFundsRows(rows, { ...base(), tab: 'mkt:海外', posMap }).map((r) => r.code)).toEqual(['A'])
  })

  it("tab='mkt:海外' 命中美股 + 港股 + 全部 QDII 合并桶(v1.8.12 两桶)", () => {
    const rows = [row({ code: 'A', market_group: '海外' }), row({ code: 'B', market_group: 'A股' })]
    const posMap = { A: pos({ code: 'A' }), B: pos({ code: 'B' }) }
    expect(filterFundsRows(rows, { ...base(), tab: 'mkt:海外', posMap }).map((r) => r.code)).toEqual(['A'])
  })

  // ★ 核心:估值缺失的持仓兜底行 row.market_group=undefined,靠 watchlist 全量口径(watchMeta)
  //   回退落桶,不从市场视图消失(与 region/group 同款"不依赖估值可用性")。
  it("★ 估值缺失行(无 market_group)回退 watchMeta.market_group 落桶", () => {
    const rows = [row({ code: 'A', market_group: undefined }), row({ code: 'B', market_group: undefined })]
    const opts = {
      ...base(), tab: 'mkt:海外',
      watchMeta: { A: wm({ market_group: '海外' }), B: wm({ market_group: 'A股' }) },
      posMap: { A: pos({ code: 'A' }), B: pos({ code: 'B' }) },
    }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  it('row.market_group 优先于 watchMeta(估值行直接带)', () => {
    const rows = [row({ code: 'A', market_group: '海外' })]
    const opts = { ...base(), tab: 'mkt:海外', watchMeta: { A: wm({ market_group: 'A股' }) },
      posMap: { A: pos({ code: 'A' }) } }
    expect(filterFundsRows(rows, opts).map((r) => r.code)).toEqual(['A'])
  })

  // ★ mkt: 前缀的核心价值:系统市场桶与用户手动 group 即使同名也互不干扰。
  it('★ 市场 tab 与手动 group 同名不串(mkt: 前缀隔离)', () => {
    const rows = [
      row({ code: 'A', market_group: '海外' }),  // 系统桶=海外,无手动 group
      row({ code: 'B', market_group: 'A股' }),    // 手动 group=海外,系统桶=A股
    ]
    const watchMeta = { B: wm({ group: '海外' }) }
    const posMap = { A: pos({ code: 'A' }), B: pos({ code: 'B' }) }
    // mkt:海外(系统桶)只认 market_group → A
    expect(filterFundsRows(rows, { ...base(), tab: 'mkt:海外', watchMeta, posMap }).map((r) => r.code)).toEqual(['A'])
    // 裸「海外」(手动 group)只认 watchMeta.group → B
    expect(filterFundsRows(rows, { ...base(), tab: '海外', watchMeta, posMap }).map((r) => r.code)).toEqual(['B'])
  })
})

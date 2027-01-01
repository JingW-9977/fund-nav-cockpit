// v1.8.3:computeStat 分组统计口径单测 —— 资产/持有/当日/涨跌家数,子集求和正确。
// 市场汇总条(MarketSummaryBar)与汇总页市场卡共用此函数,口径在这里钉死。

import { describe, expect, it } from 'vitest'
import type { Position, ValuationFund } from '../../../api/types'
import type { WatchMeta } from '../types'
import { computeStat, heldCodesOf, holdingCoverage, pnlCoverageTitle, todayCoverageTitle, unpricedTitle } from './computeGroupStat'

const fund = (o: Partial<ValuationFund> = {}): ValuationFund => ({
  code: 'A', name: 'A', effective_date: null, est_rate: null, est_nav: null, est_source: null,
  est_rate_raw: null, error_offset: null, error_history_n: null, fit_mae: null,
  fit_amp_beta: null, fit_amp_mae: null, fit_amp_n: null,
  est_rate_band: null, est_rate_band_source: null, est_rate_band_n: null,
  est_rate_low: null, est_rate_high: null, fx_adjustment_pp: null, fx_pair: null,
  region: null, is_today_real: null, est_time: null, anomaly: null,
  confidence: null, confidence_reason: null, candidates: null, actual: null,
  ...o,
})

const pos = (o: Partial<Position> = {}): Position => ({
  code: 'A', name: 'A', shares: 100, cost: 1, nav: 1.1,
  market_val: 110, total_cost: 100, pnl_rate: 10, weight_pct: 10, holding_days: 30,
  ...o,
} as Position)

describe('computeStat', () => {
  it('分组按整数分相加，收益率仍按未舍入的官方收益率加权', () => {
    const rows = ['0.10', '0.20', '-0.29', '0.00', null].map((amount, i) =>
      pos({ code: String(i), holding_pnl_amount: amount, pnl_rate: i === 4 ? 0 : 0.001 }),
    )
    const result = computeStat('all', '全部', rows.map(({ code }) => fund({ code })),
      Object.fromEntries(rows.map((row) => [row.code, row])))
    expect(result.pnlAmt).toBe('0.01')
    expect(result.pnlPct).toBeCloseTo(0.001, 8)
    expect(result.pnlMissingCount).toBe(1)
  })

  it('新旧响应共存时保留定点行的尾分', () => {
    const s = computeStat('all', '全部', [fund(), fund({ code: 'B' })], {
      A: pos({ holding_pnl_amount: '-0.01' }),
      B: pos({ code: 'B', total_cost: '1e21', pnl_rate: 100 }),
    })
    expect(s.pnlAmt).toBe('999999999999999999999.99')
  })

  it('分组大额相抵后剩一分，与定点组合金额一致', () => {
    const s = computeStat('all', '全部', [fund(), fund({ code: 'B' })], {
      A: pos({ holding_pnl_amount: '9007199254740993.01' }),
      B: pos({ code: 'B', holding_pnl_amount: '-9007199254740993.00' }),
    })
    expect(s.pnlAmt).toBe('0.01')
  })

  it('除息日未核实不计入收益或持有本金，其它持仓仍可汇总', () => {
    const code = '968998', day = '2026-07-22'
    const funds = [fund(), fund({ code, est_rate: null, official_pending: 'dividend', daily_ready: true })]
    const positions = {
      A: pos({ total_cost: 90000, preview_kind: 'live', preview_daily_pnl: 900 }),
      [code]: pos({ code, total_cost: 10000, market_val: 9900, pnl_method: 'unavailable', pnl_rate: 0,
        preview_daily_pnl: null, preview_kind: 'missing', daily_ready: true, official_pending: 'dividend',
        preview_nav_date: day, official_nav_date: day }),
    }
    const result = computeStat('g', 'g', funds, positions, false, 100000)
    expect(result).toMatchObject({ todayAmt: 900, todayMissingCount: 1, pnlAmt: 9000, pnlMissingCount: 1 })
    expect(result.todayPct).toBeCloseTo(0.9, 8)
  })

  it.each([30, null])('预览不完整只记一次缺失，保留已入账金额 %s', amount => {
    const p = pos({ booking_preview: {
      amount, nav_dates: ['2026-03-10'], date: '2026-03-11', target_nav_date: '2026-03-11',
      kind: 'official', complete: false, reason: null, policy: { status: 'identified', lag: 0, sample_count: 10 },
    } })
    const result = computeStat('group', '测试', [fund()], { A: p })
    expect(result.todayAmt).toBe(amount)
    expect(result.todayMissingCount).toBe(1)
  })

  it('★ 资产按官方市值求和，持有收益按官方 pnl_rate × cost 求和', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'B' })]
    const posMap = {
      A: pos({ code: 'A', market_val: 110, total_cost: 100 }),
      B: pos({ code: 'B', market_val: 220, total_cost: 200 }),
    }
    const s = computeStat('mkt:美股', '美股', funds, posMap)
    expect(s.assets).toBe(330)
    expect(s.pnlAmt).toBe(30)
    expect(s.pnlPct).toBeCloseTo(10)  // 30 / 300 * 100
    expect(s.count).toBe(2)
  })

  it('涨跌家数按 est_rate 符号统计(0/null 不计)', () => {
    const funds = [
      fund({ code: 'A', est_rate: 1.2 }), fund({ code: 'B', est_rate: -0.5 }),
      fund({ code: 'C', est_rate: 0 }), fund({ code: 'D', est_rate: null }),
    ]
    const s = computeStat('mkt:A股', 'A股', funds, {})
    expect(s.up).toBe(1)
    expect(s.down).toBe(1)
    expect(s.count).toBe(4)
  })

  it('当日收益 = 子集持仓 preview_daily_pnl 之和(不看旧 official / estimated 字段)', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'B' })]
    const posMap = {
      A: pos({ code: 'A', preview_kind: 'official', preview_daily_pnl: 12, official_daily_pnl: 99 }),
      B: pos({ code: 'B', preview_kind: 'live', preview_daily_pnl: 8, estimated_daily_pnl: 77 }),
    }
    expect(computeStat('k', 'n', funds, posMap).todayAmt).toBe(20)
  })

  it('preview 值为 null(缺失)的行不进当日收益 —— 分子分母同排除', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'B' })]
    const posMap = {
      A: pos({ code: 'A', preview_kind: 'official', preview_daily_pnl: 12, preview_nav_date: '2026-07-22' }),
      B: pos({ code: 'B', market_val: 220, preview_kind: 'missing', preview_daily_pnl: null, preview_nav_date: null }),
    }
    const s = computeStat('k', 'n', funds, posMap)
    expect(s.todayAmt).toBe(12)
    expect(s.todayPct).toBeCloseTo((12 / 100) * 100) // 分母也只算 A 总成本
    expect(s.todayDate).toBe('07-22')
  })

  it('子集 preview 全为 null → 当日收益 null(宁缺勿伪)', () => {
    const funds = [fund({ code: 'B' })]
    const posMap = { B: pos({ code: 'B', preview_kind: 'pending', preview_daily_pnl: null }) }
    expect(computeStat('k', 'n', funds, posMap).todayAmt).toBeNull()
  })

  it('子集无持仓 → 资产 0、当日/持有比率 null(不虚构)', () => {
    const s = computeStat('k', 'n', [fund({ code: 'A' })], {})
    expect(s.assets).toBe(0)
    expect(s.todayAmt).toBeNull()
    expect(s.todayPct).toBeNull()
    expect(s.pnlPct).toBeNull()
  })

  it('cleared_today 虚拟行保留计数但不进入资产/持有收益/当日收益', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'C', est_rate: 1.5 })]
    const posMap = {
      A: pos({ code: 'A', market_val: 110, total_cost: 100, preview_kind: 'official', preview_daily_pnl: 5 }),
      C: pos({
        code: 'C', cleared_today: true, market_val: 999, total_cost: 500,
        preview_kind: 'cleared', preview_daily_pnl: 77,
      } as Partial<Position>),
    }
    const s = computeStat('g', 'g', funds, posMap)
    expect(s.count).toBe(2)
    expect(s.up).toBe(1)          // 虚拟行仍留在分组估值涨跌家数
    expect(s.watchCount).toBe(1)  // 但语义是未持仓
    expect(s.assets).toBe(110)
    expect(s.pnlAmt).toBe(10)
    expect(s.todayAmt).toBe(5)
  })

  it('v1.12.39 当日金额按正负拆出赚 / 亏合计与只数(0、缺值、已清仓行不计)', () => {
    const funds = ['A', 'B', 'C', 'D', 'E', 'F'].map((code) => fund({ code }))
    const posMap = {
      A: pos({ code: 'A', preview_kind: 'live', preview_daily_pnl: 12 }),
      B: pos({ code: 'B', preview_kind: 'live', preview_daily_pnl: -8 }),
      C: pos({ code: 'C', preview_kind: 'official', preview_daily_pnl: 0 }),
      D: pos({ code: 'D', preview_kind: 'missing', preview_daily_pnl: null }),
      E: pos({ code: 'E', cleared_today: true, preview_kind: 'cleared', preview_daily_pnl: 77 } as Partial<Position>),
      F: pos({ code: 'F', preview_kind: 'pending', preview_daily_pnl: 3 }),
    }
    const s = computeStat('k', 'n', funds, posMap)
    expect(s.todayAmt).toBe(7)
    expect([s.todayGain, s.todayGainCount, s.todayLoss, s.todayLossCount]).toEqual([15, 2, -8, 1])
    expect(s.todayGain + s.todayLoss).toBe(s.todayAmt)
  })

  it('只对子集 funds 求和,不含 posMap 里子集外的持仓', () => {
    // funds 只有 A;posMap 含 A + 子集外的 Z → Z 不计入资产
    const s = computeStat('k', 'n', [fund({ code: 'A' })], {
      A: pos({ code: 'A', market_val: 110, total_cost: 100 }),
      Z: pos({ code: 'Z', market_val: 999, total_cost: 999 }),
    })
    expect(s.assets).toBe(110)
  })
})

describe('computeStat.watchCount(v1.8.12 #5 口径消歧)', () => {
  it('未持仓自选 + cleared_today 虚拟行都算 watchCount,真持仓不算', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'B' }), fund({ code: 'C' })]
    const posMap = {
      A: pos({ code: 'A' }),                                  // 真持仓
      C: pos({ code: 'C', cleared_today: true } as Partial<Position>),  // 今日清仓虚拟行
    }
    const s = computeStat('g', 'g', funds, posMap)
    expect(s.watchCount).toBe(2)   // B(无持仓)+ C(cleared_today)
    expect(s.count).toBe(3)
  })
  it('只数含份额 > 0 却没有持仓行的持仓，去重后不重复计', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'V' })]   // V 有估值行、没有持仓行
    const s = computeStat('g', 'g', funds, { A: pos({ code: 'A' }) }, false, undefined, ['A', 'V', 'N'])
    expect(s.count).toBe(3)            // A + V + N(N 不在 funds 里)
    expect(s.unpricedCount).toBe(2)    // V、N 尚无官方净值
  })
  it('全持仓时 watchCount=0(卡片不挂 tooltip)', () => {
    const funds = [fund({ code: 'A' })]
    const s = computeStat('g', 'g', funds, { A: pos({ code: 'A' }) })
    expect(s.watchCount).toBe(0)
  })

  describe('v1.9.20 入账当晚(bookedIsToday=true 且行上挂了 booked 字段)', () => {
    it('当日收益 = Σ booked_daily_pnl,分母只含有入账的持仓;preview 与旧口径值被无视', () => {
      const funds = [fund({ code: 'A' }), fund({ code: 'B' }), fund({ code: 'C' })]
      const posMap = {
        // A:入账 -700(preview 是白天预估,不看)
        A: pos({ code: 'A', market_val: 100, booked_daily_pnl: -700, preview_kind: 'live', preview_daily_pnl: -705 }),
        // B:该入账日无事件 → null,不进分子分母
        B: pos({ code: 'B', market_val: 200, booked_daily_pnl: null, preview_kind: 'official', preview_daily_pnl: 12 }),
        // C:入账 +300
        C: pos({ code: 'C', market_val: 300, booked_daily_pnl: 300, preview_kind: 'pending', preview_daily_pnl: 1 }),
      }
      const s = computeStat('k', 'n', funds, posMap, true)
      expect(s.todayKind).toBe('booked')
      expect(s.todayAmt).toBe(-400)
      expect(s.todayPct).toBeCloseTo((-400 / 200) * 100)  // 分母 = A+C 总成本
      // 赚 / 亏拆分与 todayAmt 同用入账金额(v1.12.39)
      expect([s.todayGain, s.todayGainCount, s.todayLoss, s.todayLossCount]).toEqual([300, 1, -700, 1])
    })

    it('入账当晚但组内行没挂 booked 字段(账本冷启动不挂)→ 仍用 preview', () => {
      const funds = [fund({ code: 'A' })]
      const s = computeStat('k', 'n', funds, { A: pos({ code: 'A', preview_kind: 'official', preview_daily_pnl: 12 }) }, true)
      expect(s.todayKind).toBe('preview')
      expect(s.todayAmt).toBe(12)
    })

    it('白天(bookedIsToday=false)即使挂了 booked 字段也用 preview', () => {
      const funds = [fund({ code: 'A' })]
      const s = computeStat('k', 'n', funds, { A: pos({ code: 'A', booked_daily_pnl: 50, preview_kind: 'live', preview_daily_pnl: 7 }) })
      expect(s.todayKind).toBe('preview')
      expect(s.todayAmt).toBe(7)
    })

    it('booked 模式下全 null → todayAmt=null(显示 --,不冒充 0)', () => {
      const funds = [fund({ code: 'A' })]
      const s = computeStat('k', 'n', funds, { A: pos({ code: 'A', booked_daily_pnl: null }) }, true)
      expect(s.todayKind).toBe('booked')
      expect(s.todayAmt).toBeNull()
    })
  })

  describe('v1.9.15 行级 preview 口径(优先于 booked)', () => {
    it('市场卡 = Σ 当前持仓 preview，已清仓不进卡，持有收益只取官方 pnl_rate', () => {
      const funds = [fund({ code: 'A' }), fund({ code: 'B' }), fund({ code: 'C' })]
      const posMap = {
        A: pos({
          code: 'A', market_val: 110, total_cost: 100,
          official_nav_date: '2026-07-21',
          preview_daily_pnl: 12, preview_kind: 'live', preview_nav_date: '2026-07-22',
          booked_daily_pnl: 999,
        }),
        B: pos({
          code: 'B', market_val: 220, total_cost: 200,
          official_nav_date: '2026-07-20',
          preview_daily_pnl: -2, preview_kind: 'pending', preview_nav_date: '2026-07-21',
          booked_daily_pnl: 999,
        }),
        C: pos({
          code: 'C', cleared_today: true, market_val: 0, total_cost: 0,
          preview_daily_pnl: 77, preview_kind: 'cleared', booked_daily_pnl: 999,
        } as Partial<Position>),
      }
      const s = computeStat('mkt:A股', 'A股', funds, posMap)
      expect(s.todayKind).toBe('preview')
      expect(s.todayLabel).toBe('今日预估')
      expect(s.todayAmt).toBe(10)
      // v1.9.20:今晚批次已入账(bookedIsToday=true)→ booked 反超 preview,
      // 卡片与头条同挡(已清仓 C 仍不进卡)。
      const sb = computeStat('mkt:A股', 'A股', funds, posMap, true)
      expect(sb.todayKind).toBe('booked')
      expect(sb.todayLabel).toBe('当日收益(入账)')
      expect(sb.todayAmt).toBe(1998)
      expect(s.todayPct).toBeCloseTo((10 / 300) * 100)
      expect(s.pnlAmt).toBe(30)
      expect(s.officialDate).toBe('07-20～07-21')
      expect(s.todayDate).toBe('07-21～07-22')
      expect('pnlPreviewAmt' in s).toBe(false)
    })

    it('海外市场统一标「今日预估」，tooltip 保留最近收盘净值日解释', () => {
      const s = computeStat('mkt:海外', '海外', [fund({ code: 'A' })], {
        A: pos({ code: 'A', preview_daily_pnl: 8, preview_kind: 'pending' }),
      })
      expect(s.todayKind).toBe('preview')
      expect(s.todayLabel).toBe('今日预估')
      expect(s.todayTitle).toContain('最近已收盘 session')
      expect(s.todayTitle).toContain('不计入持有收益')
    })

    it('跨卡百分比统一按组合总成本，缺值持仓仍留在分母', () => {
      const a = computeStat('mkt:A股', 'A股', [fund({ code: 'A' })], {
        A: pos({ code: 'A', total_cost: 100, preview_daily_pnl: 10, preview_kind: 'live' }),
      }, false, 1000)
      const overseas = computeStat('mkt:海外', '海外', [fund({ code: 'B' }), fund({ code: 'C' })], {
        B: pos({ code: 'B', total_cost: 200, preview_daily_pnl: 20, preview_kind: 'live' }),
        C: pos({ code: 'C', total_cost: 700, preview_daily_pnl: null, preview_kind: 'pending' }),
      }, false, 1000)
      expect(a.todayPct).toBeCloseTo(1)
      expect(overseas.todayPct).toBeCloseTo(2)
      expect(a.todayPct! + overseas.todayPct!).toBeCloseTo((30 / 1000) * 100)
    })

    it('组合总成本显式缺失时不回落卡内分母', () => {
      const s = computeStat('mkt:A股', 'A股', [fund({ code: 'A' })], {
        A: pos({ code: 'A', total_cost: 100, preview_daily_pnl: 10, preview_kind: 'live' }),
      }, false, null)
      expect(s.todayAmt).toBe(10)
      expect(s.todayPct).toBeNull()
    })

    it('未披露 preview 与持有收益正交，估值不会改变官方确认收益', () => {
      const s = computeStat('mkt:A股', 'A股', [fund({ code: 'A' })], {
        A: pos({
          code: 'A', market_val: 110, total_cost: 100,
          preview_daily_pnl: 12, preview_kind: 'live',
        }),
      })
      expect(s.todayAmt).toBe(12)
      expect(s.pnlAmt).toBe(10)
      expect('pnlPreviewAmt' in s).toBe(false)
    })

    it('分红修正场景金额与比例同源，不回退 market_val - cost', () => {
      const s = computeStat('mkt:A股', 'A股', [fund({ code: 'A' })], {
        A: pos({
          code: 'A', market_val: 140, total_cost: 100, pnl_rate: 12.5,
          preview_daily_pnl: 999, preview_kind: 'live',
        }),
      })
      expect(s.pnlAmt).toBe(12.5)
      expect(s.pnlPct).toBe(12.5)
      expect(s.pnlAmt).not.toBe(40)
    })

    it('closed 是已知 0 且可完整显示；missing 不伪造 0', () => {
      const closed = computeStat('mkt:海外', '海外', [fund({ code: 'A' })], {
        A: pos({ code: 'A', preview_daily_pnl: 0, preview_kind: 'closed' }),
      })
      expect(closed.todayAmt).toBe(0)

      const missing = computeStat('mkt:海外', '海外', [fund({ code: 'A' })], {
        A: pos({ code: 'A', preview_daily_pnl: null, preview_kind: 'missing' }),
      })
      expect(missing.todayKind).toBe('preview')
      expect(missing.todayAmt).toBeNull()
    })
  })
})

describe('v1.12.16 #12 持有收益缺失不按 0 合计', () => {
  it('部分持仓缺可用持有收益：金额只含有值者，收益率分母同一批，记缺失只数', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'B' }), fund({ code: 'C' })]
    const posMap = {
      A: pos({ code: 'A', total_cost: 100, pnl_rate: 10 }),
      // 后端算不出时给兼容值 pnl_rate=0 并标 unavailable:不是真实的 0
      B: pos({ code: 'B', total_cost: 300, pnl_rate: 0, pnl_method: 'unavailable', pnl_fallback_reason: 'cost_invalid' }),
      C: pos({ code: 'C', total_cost: 200, pnl_rate: null }),
    }
    const s = computeStat('g', 'g', funds, posMap)
    expect(s.pnlAmt).toBe(10)
    expect(s.pnlPct).toBeCloseTo(10)   // 10 / 100,不是 10 / 600
    expect(s.pnlMissingCount).toBe(2)
    expect(s.assets).toBe(330)         // 账户资产口径不变
  })

  it('持仓全部缺失 → 金额与收益率为 null(显示「—」),不冒充 0', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' })], {
      A: pos({ code: 'A', pnl_rate: 0, pnl_method: 'unavailable' }),
    })
    expect(s.pnlAmt).toBeNull()
    expect(s.pnlPct).toBeNull()
    expect(s.pnlMissingCount).toBe(1)
  })

  it('页面 202 重建期间金额已清空(pnl_rate / total_cost 为 null)→ 持有收益为 null', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' })], {
      A: pos({ code: 'A', refresh_pending: true, pnl_rate: null, total_cost: null, market_val: null }),
    })
    expect(s.pnlAmt).toBeNull()
    expect(s.pnlMissingCount).toBe(1)
  })

  it('全部有效时口径不变；组内无持仓仍为 0、缺失只数 0', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' })], { A: pos({ code: 'A' }) })
    expect(s.pnlAmt).toBe(10)
    expect(s.pnlPct).toBeCloseTo(10)
    expect(s.pnlMissingCount).toBe(0)
    const empty = computeStat('g', 'g', [fund({ code: 'W' })], {})
    expect(empty.pnlAmt).toBe(0)
    expect(empty.pnlPct).toBeNull()
    expect(empty.pnlMissingCount).toBe(0)
  })

  it('今日已卖虚拟行不是持仓，不计缺失只数', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' }), fund({ code: 'C' })], {
      A: pos({ code: 'A' }),
      C: pos({ code: 'C', cleared_today: true, pnl_rate: null, total_cost: 0 } as Partial<Position>),
    })
    expect(s.pnlAmt).toBe(10)
    expect(s.pnlMissingCount).toBe(0)
  })

  it('pnlCoverageTitle:全部缺失与部分确认各给说明，完整时无', () => {
    expect(pnlCoverageTitle({ pnlAmt: null, pnlMissingCount: 2 })).toContain('暂无可用持有收益')
    const partial = pnlCoverageTitle({ pnlAmt: 10, pnlMissingCount: 2 })
    expect(partial).toContain('2 只持仓')
    expect(partial).toContain('只含其余已确认持仓')
    expect(pnlCoverageTitle({ pnlAmt: 10, pnlMissingCount: 0 })).toBeUndefined()
  })
})

describe('v1.12.16 #12 Review R1:份额 > 0 却没有持仓行的基金', () => {
  // 从未取到官方净值时，后端 positions 与估值结果都跳过它；只有 watchlist 的 has_position 记得它是持仓。
  it('不在 funds 里(没有估值行也没有持仓行)也计缺失 → 部分确认', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' })], { A: pos({ code: 'A' }) }, false, undefined, ['A', 'N'])
    expect(s.pnlAmt).toBe(10)
    expect(s.pnlPct).toBeCloseTo(10)
    expect(s.pnlMissingCount).toBe(1)
    expect(s.watchCount).toBe(0)
  })

  it('有估值行但没有持仓行：计缺失、不算自选未持仓，涨跌家数照常', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' }), fund({ code: 'N', est_rate: 1 })],
      { A: pos({ code: 'A' }) }, false, undefined, ['A', 'N'])
    expect(s.pnlMissingCount).toBe(1)
    expect(s.watchCount).toBe(0)
    expect(s.up).toBe(1)
  })

  it('本卡持仓全都没有持仓行 → 持有收益与收益率为 null', () => {
    const s = computeStat('g', 'g', [], {}, false, undefined, ['N'])
    expect(s.pnlAmt).toBeNull()
    expect(s.pnlPct).toBeNull()
    expect(s.pnlMissingCount).toBe(1)
  })

  it('不传 heldCodes 时口径不变(今日焦点只用当日预估)', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' }), fund({ code: 'N' })], { A: pos({ code: 'A' }) })
    expect(s.pnlMissingCount).toBe(0)
    expect(s.watchCount).toBe(1)
  })

  it('heldCodesOf 只取 has_position 且属于本卡的代码', () => {
    const meta = (o: Partial<WatchMeta>): WatchMeta => ({ has_position: false, desc: '', tags: [], group: '', dca: null, ...o })
    expect(heldCodesOf({
      A: meta({ has_position: true, group: '观察' }),
      B: meta({ has_position: false, group: '观察' }),
      C: meta({ has_position: true, group: '其他' }),
    }, (m) => m.group === '观察')).toEqual(['A'])
  })
})

describe('v1.12.16 尚无官方净值的持仓:账户资产与组合级覆盖', () => {
  const meta = (o: Partial<WatchMeta>): WatchMeta => ({ has_position: true, desc: '', tags: [], group: '', dca: null, ...o })

  it('账户资产只含有持仓行的持仓，另记尚无官方净值的只数', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' })], { A: pos({ code: 'A', market_val: 110 }) }, false, undefined, ['A', 'N'])
    expect(s.assets).toBe(110)
    expect(s.unpricedCount).toBe(1)
  })

  it('无价持仓保留份额，市值缺失时不以零计入已确认只数', () => {
    const N = pos({ code: 'N', market_val: null, nav: null, holding_pnl_amount: null, pnl_method: 'unavailable' })
    const group = computeStat('g', 'g', [fund({ code: 'N' })], { N }, false, undefined, ['N'])
    expect(group.assets).toBeNull()
    expect(group.unpricedCount).toBe(1)
    expect(group.watchCount).toBe(0)
    expect(holdingCoverage({ N }, { N: meta({}) })).toEqual({ unpriced: 1, priced: 0, pnlMissing: 1 })
    const A = pos({ code: 'A', market_val: 200 })
    expect(holdingCoverage({ A, N }, { A: meta({}), N: meta({}) })).toEqual({ unpriced: 1, priced: 1, pnlMissing: 1 })
  })

  it('本卡持仓都没有持仓行 → 账户资产为 null(显示「—」),不冒充 0', () => {
    const s = computeStat('g', 'g', [], {}, false, undefined, ['N'])
    expect(s.assets).toBeNull()
    expect(s.unpricedCount).toBe(1)
    const watchOnly = computeStat('g', 'g', [fund({ code: 'W' })], {})
    expect(watchOnly.assets).toBe(0)        // 只有自选、没有持仓的组仍为 0
    expect(watchOnly.unpricedCount).toBe(0)
  })

  it('holdingCoverage:尚无官方净值 / 有持仓行 / 持有收益缺失三项计数，今日已卖与自选不计', () => {
    const posMap = {
      A: pos({ code: 'A' }),
      B: pos({ code: 'B', pnl_rate: 0, pnl_method: 'unavailable' }),
      C: pos({ code: 'C', cleared_today: true, shares: 0 } as Partial<Position>),
    }
    const watchMeta = {
      A: meta({}), B: meta({}), N: meta({}),
      C: meta({ has_position: false }), W: meta({ has_position: false }),
    }
    expect(holdingCoverage(posMap, watchMeta)).toEqual({ unpriced: 1, priced: 2, pnlMissing: 2 })
    expect(holdingCoverage({ A: pos({ code: 'A' }) }, { A: meta({}) })).toEqual({ unpriced: 0, priced: 1, pnlMissing: 0 })
  })

  it('unpricedTitle:部分缺失讲未计入，全部缺失讲暂无法计算', () => {
    expect(unpricedTitle(2, '总资产', false)).toContain('2 只持仓尚无官方净值')
    expect(unpricedTitle(2, '总资产', false)).toContain('未计入总资产与持有收益')
    expect(unpricedTitle(1, '账户资产', true)).toContain('暂无法计算账户资产与持有收益')
  })
})

describe('v1.15.3 今日金额缺数标「部分」', () => {
  it('preview:有值的子集求和，缺估值的只数单列；份额 > 0 无持仓行也算缺', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'B' })]
    const posMap = {
      A: pos({ code: 'A', preview_kind: 'live', preview_daily_pnl: 12, preview_nav_date: '2026-11-13' }),
      B: pos({ code: 'B', preview_kind: 'missing', preview_daily_pnl: null }),
    }
    const s = computeStat('g', 'g', funds, posMap, false, 1000, ['A', 'B', 'C'])
    expect(s.todayAmt).toBe(12)
    expect(s.todayMissingCount).toBe(2)
    expect(todayCoverageTitle(s)).toBe('2 只持仓今日预估缺失，金额只含其余持仓')
  })

  it('booked:今晚未入账的只数单列；全部有值时不标', () => {
    const funds = [fund({ code: 'A' }), fund({ code: 'B' })]
    const posMap = {
      A: pos({ code: 'A', booked_daily_pnl: 5 }),
      B: pos({ code: 'B', booked_daily_pnl: null }),
    }
    const s = computeStat('g', 'g', funds, posMap, true)
    expect(s.todayKind).toBe('booked')
    expect(s.todayAmt).toBe(5)
    expect(s.todayMissingCount).toBe(1)
    expect(todayCoverageTitle(s)).toBe('1 只持仓今晚尚未入账(等净值披露)，金额只含已入账部分')
    const full = computeStat('g', 'g', [fund({ code: 'A' })], { A: posMap.A }, true)
    expect(full.todayMissingCount).toBe(0)
    expect(todayCoverageTitle(full)).toBeUndefined()
  })

  it('全部缺失时金额为 null，不标「部分」(卡片显示「--」)', () => {
    const s = computeStat('g', 'g', [fund({ code: 'A' })], { A: pos({ code: 'A', preview_kind: 'missing' }) })
    expect(s.todayAmt).toBeNull()
    expect(s.todayMissingCount).toBe(1)
    expect(todayCoverageTitle(s)).toBeUndefined()
  })
})

it('互认持仓保留市值和核对后的收益，不进入今日金额、缺数或已入账判定', () => {
  const code = '968998'
  const funds = [fund(), fund({ code })]
  const positions = {
    A: pos({ total_cost: 90000, preview_kind: 'live', preview_daily_pnl: 900 }),
    [code]: pos({ code, market_val: 11000, total_cost: 10000, booked_daily_pnl: 500 }),
  }
  const result = computeStat('g', 'g', funds, positions, true, 90000, ['A', code, '968997'])
  expect(result).toMatchObject({ assets: 11110, todayKind: 'preview', todayAmt: 900, todayPct: 1,
    todayMissingCount: 0, unpricedCount: 1, pnlMissingCount: 1, pnlAmt: 10000 })
})

it('参与今日汇总的互认持仓与普通基金同一口径相加，未参与的照旧单列', () => {
  const code = '968998'
  const funds = [fund(), fund({ code, est_rate: 1.2, nav_only: false, daily_ready: true }), fund({ code: '968997', est_rate: 5 })]
  const positions = {
    A: pos({ total_cost: 90000, preview_kind: 'live', preview_daily_pnl: 900 }),
    [code]: pos({ code, market_val: 12000, total_cost: 10000, preview_kind: 'live', preview_daily_pnl: 120,
      nav_only: false, daily_ready: true }),
    '968997': pos({ code: '968997', market_val: 5000, total_cost: 5000, preview_kind: 'live', preview_daily_pnl: 50 }),
  }
  const result = computeStat('g', 'g', funds, positions, false, 100000, ['A', code, '968997'])
  // 90,000 + 10,000 的成本、900 + 120 的预估：合计 1,020 元、1.02%；没有标记的那只不进金额也不算缺数。
  expect(result).toMatchObject({ todayKind: 'preview', todayAmt: 1020, todayPct: 1.02, todayMissingCount: 0 })
  // 涨跌家数：带官方涨跌幅的互认份额计入；没有标记(只有单位净值)的那只即使带着数也不计。
  expect(result.up).toBe(1)
})

// v1.6.0:displayDailyPnl 单元测试 —— 锁住"official > estimated > null"优先级 +
// kind/label/date/confidence meta 透出。防止以后又退回 is_today_real / est_rate 老口径
// (review 第二轮跟进的核心警示:43 持仓里 29 只 official 被旧 todayAmt 漏掉)。
//
// 4 主场景 + 边界:
//   official + estimated 都在 → official(优先)
//   只有 estimated         → estimated
//   只有 official          → official
//   两者都 null            → null + label='—'
//   undefined position     → null + label='—'(防御性)

import { describe, expect, it } from 'vitest'
import type { Position } from '../../api/types'
import {
  clearedPreviewNote,
  clearedPreviewText,
  clearedPreviewTitle,
  clearedTodayTitle,
  dailyPnlBigLabel,
  dailyPnlTagClass,
  dailyPnlTooltip,
  displayDailyPnl,
  displayPreviewPnl,
  isNotableDailyPnlError,
  estStatusText,
  explainDailyPnl,
  officialNavOf,
  officialStatusText,
  pendingAddNote,
  holdingPnlRate,
  bulkPendingNote,
  pendingDeleteInfo,
  pendingDeleteNote,
  pnlAmount,
  signed,
  summableHoldingPnl,
  summaryPnlAmount,
} from './utils'

// #9:signed 去重后吸收 DailyPnlPanel 的 null 变体 —— 入参 number | null,
// null → '—',非 null 沿用旧口径(>=0 加 +,千分位 + 2 位小数),保持各 call site 输出不变。
describe('officialNavOf / pendingAddNote(加入持仓表单)', () => {
  it('只取有效的最新官方单位净值与净值日', () => {
    expect(officialNavOf({ actual: { nav: 1.2345, date: '2026-10-09' } })).toEqual({ nav: '1.2345', date: '2026-10-09' })
    expect(officialNavOf({ actual: { nav: '0.9871', date: '2026-10-09T00:00:00' } })).toEqual({ nav: '0.9871', date: '2026-10-09' })
    expect(officialNavOf({ actual: { nav: 0, date: '2026-10-09' } })).toBeNull()
    expect(officialNavOf({ actual: { nav: 1.2, date: '' } })).toBeNull()
    expect(officialNavOf({ actual: { nav: 1e-7, date: '2026-10-09' } })).toBeNull()
    expect(officialNavOf({ actual: { nav: 2, date: '2026-08-03' }, nav_lag_ledger_date: '2026-08-05' })).toBeNull()
    for (const status of ['expired', 'withdrawn', 'missing'] as const) {
      expect(officialNavOf({ actual: { nav: 2, date: '2026-08-03' }, nav_reference_status: status })).toBeNull()
    }
    expect(officialNavOf({ actual: null })).toBeNull()
    expect(officialNavOf(null)).toBeNull()
  })
  it('占位行说明区分加自选与加持仓', () => {
    expect(pendingAddNote('watch')).toBe('已加入自选，正在计算估值')
    expect(pendingAddNote('hold')).toBe('已加入持仓，正在计算估值与收益')
  })
})

describe('signed(金额带符号,#9 去重)', () => {
  it('null → 占位符 —', () => {
    expect(signed(null)).toBe('—')
  })
  it('0 无符号(v1.8.12 #8:与 dirClass(0)=flat 中性语义对齐,不再 +0.00)', () => {
    expect(signed(0)).toBe('0.00')
  })
  it('正数加 + + 千分位', () => {
    expect(signed(1234.5)).toBe('+1,234.50')
  })
  it('负数带 -(不另加 +)', () => {
    expect(signed(-1234.5)).toBe('-1,234.50')
  })
})

// 最小 Position fixture(只填 displayDailyPnl 关心的字段),避开 Num/Decimal 完整 typing。
function pos(overrides: Partial<Position>): Position {
  return {
    code: 'X', name: 'X', shares: '100', cost: '1', nav: '1', market_val: '100',
    total_cost: '100', pnl_rate: 0, est_rate: 0, holding_days: 1,
    is_today_real: true, pending: false, tags: null, weight_pct: 0,
    ...overrides,
  }
}

describe('持有收益官方净值单一真源', () => {
  it.each([['0.01', '0.01'], ['-0.01', '-0.01'], ['0.00', '0.00'], [null, null], ['oops', null]] as const)(
    '持仓和汇总优先显示官方定点值 %s，显式缺失不反推',
    (amount, expected) => {
      const p = pos({ total_cost: '51.50', pnl_rate: 100, holding_pnl_amount: amount, market_val: '999' })
      expect(pnlAmount(p)).toBe(expected)
      expect(pnlAmount({ ...p, pnl_method: 'unavailable' })).toBeNull()
      expect(pnlAmount({ ...p, cleared_today: true })).toBeNull()
      expect(summaryPnlAmount({ total_cost: '51.50', total_rate: 100, holding_pnl_amount: amount })).toBe(expected)
    },
  )

  it('显示大额时不丢尾分，负的一分保留负号', () => {
    expect(signed(pnlAmount(pos({ holding_pnl_amount: '9007199254740993.01' })))).toBe('+9,007,199,254,740,993.01')
    expect(signed(pnlAmount(pos({ holding_pnl_amount: '-0.01' })))).toBe('-0.01')
  })

  it('旧响应缺金额时用 pnl_rate × total_cost，完全忽略 market_val 与 preview/estimate', () => {
    const p = pos({
      total_cost: '200', pnl_rate: 12.5, market_val: '9999',
      estimated_daily_pnl: 888, preview_daily_pnl: 777, preview_kind: 'live',
    })
    expect(pnlAmount(p)).toBe(25)
    expect(pnlAmount({ ...p, estimated_daily_pnl: -999, preview_daily_pnl: -999 })).toBe(25)
  })

  it('组合金额与后端 cost-weighted total_rate 同源', () => {
    expect(summaryPnlAmount({ total_cost: '300', total_rate: 10 })).toBe(30)
    expect(summaryPnlAmount({ total_cost: '300', total_rate: null })).toBeNull()
  })
})

describe('displayDailyPnl', () => {
  it('两者都在 → 优先 official(确认 > 预估)', () => {
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: 0.75,
      estimated_daily_pnl_time: '2026-05-26 15:00',
      official_daily_pnl: 0.80,
      official_daily_pnl_date: '2026-05-26',
      pnl_est_confidence: 'high',
    }))
    expect(r.value).toBe(0.80)
    expect(r.kind).toBe('official')
    expect(r.label).toBe('确认')
    expect(r.date).toBe('2026-05-26')
    expect(r.confidence).toBe('high')
  })

  it('只有 estimated(snapshot 保留盘中,官方还没出)→ kind=estimated', () => {
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: 1.20,
      estimated_daily_pnl_time: '2026-05-26 14:30',
      official_daily_pnl: null,
      pnl_est_confidence: 'medium',
    }))
    expect(r.value).toBe(1.20)
    expect(r.kind).toBe('estimated')
    expect(r.label).toBe('预估')
    expect(r.date).toBe('2026-05-26 14:30')
    expect(r.confidence).toBe('medium')
  })

  it('只有 official(全新基金 / 没盘中估值但今日 NAV 公布)→ kind=official', () => {
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: null,
      official_daily_pnl: 3.0,
      official_daily_pnl_date: '2026-05-26',
    }))
    expect(r.value).toBe(3.0)
    expect(r.kind).toBe('official')
    expect(r.label).toBe('确认')
  })

  it('两者都 null(QDII 滞后 / 新加 / 抓数失败)→ value=null + label=—', () => {
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: null,
      official_daily_pnl: null,
      pnl_est_confidence: null,
    }))
    expect(r.value).toBeNull()
    expect(r.kind).toBeNull()
    expect(r.label).toBe('—')
    expect(r.date).toBeNull()
    expect(r.confidence).toBeNull()
  })

  it('undefined position(filter 未命中等)→ 安全返回 null,label=—', () => {
    const r = displayDailyPnl(undefined)
    expect(r.value).toBeNull()
    expect(r.kind).toBeNull()
    expect(r.label).toBe('—')
  })

  it('echo_official:label=最近确认 + echo=official(值属历史确认日,非今日)', () => {
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: 48.08,
      estimated_daily_pnl_time: '2026-06-11',
      estimated_daily_pnl_status: 'echo_official',
      official_daily_pnl: null,
    }))
    expect(r.value).toBe(48.08)
    expect(r.kind).toBe('estimated')
    expect(r.label).toBe('最近确认')
    expect(r.echo).toBe('official')
    expect(r.date).toBe('2026-06-11')
  })

  it('echo_estimate:label=待披露 + echo=estimate', () => {
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: -35.2,
      estimated_daily_pnl_time: '2026-07-10',
      estimated_daily_pnl_status: 'echo_estimate',
      official_daily_pnl: null,
    }))
    expect(r.label).toBe('待披露')
    expect(r.echo).toBe('estimate')
  })

  it('v1.9.4 #1 普通盘中预估(live_row/locked/无 status)echo=null,official 恒 echo=null', () => {
    expect(displayDailyPnl(pos({ estimated_daily_pnl: 1, estimated_daily_pnl_status: 'live_row', official_daily_pnl: null })).echo).toBeNull()
    expect(displayDailyPnl(pos({ estimated_daily_pnl: 1, official_daily_pnl: null })).echo).toBeNull()
    expect(displayDailyPnl(pos({ official_daily_pnl: 2, official_daily_pnl_date: '2026-07-10' })).echo).toBeNull()
  })

  it('v1.6.21 休市:无估值无官方 + market_closed_today → kind=closed + "X休市" label(解释归零)', () => {
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: null,
      official_daily_pnl: null,
      market_closed_today: '美股',
    }))
    expect(r.value).toBeNull()        // 归零,value=null → 不参与 SummaryView 聚合
    expect(r.kind).toBe('closed')
    expect(r.label).toBe('美股休市')
  })

  it('v1.6.21 休市优先级:仍有 estimated 时不被 closed 覆盖(估值 > 休市兜底)', () => {
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: 0.5,
      official_daily_pnl: null,
      market_closed_today: '美股',
    }))
    expect(r.kind).toBe('estimated')
  })

  it('stale official(后端 P1 校验通过 → official_daily_pnl=null)→ 不展示成 official', () => {
    // 后端契约:act.date != today 时 official_daily_pnl 必须 None。即使 official_nav_date
    // 还在(QDII 滞后场景),前端也不能把它当作 official 展示。
    const r = displayDailyPnl(pos({
      estimated_daily_pnl: null,
      official_daily_pnl: null,                              // P1 fix:stale → null
      official_nav_date: '2026-05-22',                       // 滞后 4 天
      official_daily_pnl_status: 'stale',
    }))
    expect(r.kind).toBeNull()   // 不能错把 stale 当 official
    expect(r.value).toBeNull()
    expect(r.label).toBe('—')
  })
})

describe('explainDailyPnl 休市(codex P2)', () => {
  it('market_closed_today 设 + 两端 PnL 缺 → status closed / statusLabel 休市(优先于 stale/missing)', () => {
    const r = explainDailyPnl(pos({
      official_daily_pnl: null,
      estimated_daily_pnl: null,
      official_daily_pnl_status: 'stale',   // 即便 official stale,休市分支也优先
      market_closed_today: '美股',
    }))
    expect(r.status).toBe('closed')
    expect(r.statusLabel).toBe('休市')
    expect(r.reason).toContain('休市')
  })
})

describe('displayPreviewPnl(v1.9.15 闭合预览契约)', () => {
  it('missing 返回 value=null(不当 0);没有持仓行 / 缺 preview_kind 返回 null', () => {
    expect(displayPreviewPnl(pos({
      preview_daily_pnl: null,
      preview_kind: 'missing',
      preview_nav_date: '2026-07-22',
    }))).toEqual({ value: null, kind: 'missing', navDate: '2026-07-22' })
    expect(displayPreviewPnl(pos({}))).toBeNull()
    expect(displayPreviewPnl(undefined)).toBeNull()
  })

  it('pending 直读后端净值日，不解析 echo_estimate 字符串', () => {
    expect(displayPreviewPnl(pos({
      preview_daily_pnl: 12.3,
      preview_kind: 'pending',
      preview_nav_date: '2026-07-21',
      estimated_daily_pnl_status: 'echo_official', // 故意相反：preview 契约应独立取胜
    }))).toEqual({ value: 12.3, kind: 'pending', navDate: '2026-07-21' })
  })
})

// v1.6.1:helpers 三态展示文案锁 —— 集中在 utils 里,改文案只改一处。
// 对应 FundCard / FundsTable / DetailDrawer / FundsSummaryBar 的 [确认]/[预估]/[—] 显示。
describe('dailyPnlBigLabel(大字标题)', () => {
  it('official → 今日确认收益', () => {
    expect(dailyPnlBigLabel('official')).toBe('今日确认收益')
  })
  it('estimated → 今日预估收益', () => {
    expect(dailyPnlBigLabel('estimated')).toBe('今日预估收益')
    // v1.9.4 #1:echo 态不冒充「今日」
    expect(dailyPnlBigLabel('estimated', 'official')).toBe('最近确认收益')
    expect(dailyPnlBigLabel('estimated', 'estimate')).toBe('待披露估值')
  })
  it('null → 今日收益(中性标题,不暗示来源)', () => {
    expect(dailyPnlBigLabel(null)).toBe('今日收益')
  })
  it('closed → 今日休市', () => {
    expect(dailyPnlBigLabel('closed')).toBe('今日休市')
  })
})

describe('dailyPnlTooltip(badge hover 文案)', () => {
  it('official + date → 含今日 NAV 日期', () => {
    const t = dailyPnlTooltip(pos({
      official_daily_pnl: 0.8, official_daily_pnl_date: '2026-05-21',
    }))
    expect(t).toContain('今日官方确认值')
    expect(t).toContain('2026-05-21')
  })
  it('estimated + source + time → 含源与时戳', () => {
    const t = dailyPnlTooltip(pos({
      estimated_daily_pnl: 0.75, official_daily_pnl: null,
      estimated_daily_pnl_source: '实时拟合(海外)',
      estimated_daily_pnl_time: '12:30',
    }))
    expect(t).toContain('盘中预估')
    expect(t).toContain('海外盘中走势模型')
    expect(t).toContain('12:30')
  })
  it('estimated 但无 source/time → 仅"盘中预估(官方尚未公布)"', () => {
    const t = dailyPnlTooltip(pos({
      estimated_daily_pnl: 0.5, official_daily_pnl: null,
    }))
    expect(t).toBe('盘中预估(官方尚未公布)')
  })
  it('两端都缺 + stale → 明示 QDII 滞后 + 最近 NAV 日期', () => {
    const t = dailyPnlTooltip(pos({
      estimated_daily_pnl: null, official_daily_pnl: null,
      official_daily_pnl_status: 'stale',
      official_nav_date: '2026-05-22',
    }))
    expect(t).toContain('最近官方净值 2026-05-22')
    expect(t).toContain('QDII 滞后')
  })
  it('两端都缺 + missing → 通用解释(休市 / 盘前 / 抓数失败)', () => {
    const t = dailyPnlTooltip(pos({
      estimated_daily_pnl: null, official_daily_pnl: null,
      official_daily_pnl_status: 'missing',
    }))
    expect(t).toContain('今日无估值数据')
    expect(t).not.toContain('QDII')
  })
  it('undefined → 不抛错,返回 missing 通用文案', () => {
    expect(dailyPnlTooltip(undefined)).toContain('今日无估值数据')
  })
})

describe('officialStatusText(DetailDrawer 官方行三态)', () => {
  it('confirmed_today + value → kind=confirmed,带 date', () => {
    const r = officialStatusText(pos({
      official_daily_pnl: 0.8,
      official_daily_pnl_date: '2026-05-21',
      official_daily_pnl_status: 'confirmed_today',
    }))
    expect(r.kind).toBe('confirmed')
    expect(r.date).toBe('2026-05-21')
    expect(r.hint).toBeNull()
  })
  it('stale + nav_date → kind=stale,hint="最近官方净值 YYYY-MM-DD"', () => {
    const r = officialStatusText(pos({
      official_daily_pnl: null,                // P1:stale 必须为 null
      official_daily_pnl_status: 'stale',
      official_nav_date: '2026-05-22',
    }))
    expect(r.kind).toBe('stale')
    expect(r.hint).toBe('最近官方净值 2026-05-22')
    expect(r.date).toBeNull()
  })
  it('stale 但无 nav_date(异常)→ kind=stale,hint=null', () => {
    const r = officialStatusText(pos({
      official_daily_pnl: null,
      official_daily_pnl_status: 'stale',
      official_nav_date: null,
    }))
    expect(r.kind).toBe('stale')
    expect(r.hint).toBeNull()
  })
  it('missing(新基金 / 抓数失败)→ kind=missing,DetailDrawer 此行不应渲染', () => {
    const r = officialStatusText(pos({
      official_daily_pnl: null,
      official_daily_pnl_status: 'missing',
    }))
    expect(r.kind).toBe('missing')
  })
  it('undefined position → kind=missing(防御性)', () => {
    expect(officialStatusText(undefined).kind).toBe('missing')
  })
  it('official 在但 status 缺失(老 payload)→ 视为 confirmed', () => {
    const r = officialStatusText(pos({
      official_daily_pnl: 0.5,
      official_daily_pnl_date: '2026-05-21',
      // 无 status
    }))
    expect(r.kind).toBe('confirmed')
    expect(r.date).toBe('2026-05-21')
  })
})

// v1.6.64:estStatusText 把 estimated_daily_pnl_status 五态翻成直白中文。
describe('estStatusText(预估态直白化)', () => {
  it('live_row → 盘中实时', () => {
    expect(estStatusText('live_row')).toBe('盘中实时')
  })
  it('locked_intraday → 盘中锁定', () => {
    expect(estStatusText('locked_intraday')).toBe('盘中锁定')
  })
  it('echo_official → 最近官方确认', () => {
    expect(estStatusText('echo_official')).toBe('最近官方确认')
  })
  it('echo_estimate → 等待官方披露', () => {
    expect(estStatusText('echo_estimate')).toBe('等待官方披露')
  })
  it('missing / cleared_today / undefined → null(不展示直白态)', () => {
    expect(estStatusText('missing')).toBeNull()
    expect(estStatusText('cleared_today')).toBeNull()
    expect(estStatusText(undefined)).toBeNull()
  })

  it('dailyPnlTooltip:locked_intraday 明示盘中锁定与等待官净', () => {
    const t = dailyPnlTooltip(pos({
      estimated_daily_pnl: 0.5, official_daily_pnl: null,
      estimated_daily_pnl_status: 'locked_intraday',
      estimated_daily_pnl_source: '实时拟合', estimated_daily_pnl_time: '12:30',
    }))
    expect(t).toContain('盘中锁定估值(等待官方净值)')
    expect(t).toContain('盘中走势模型')
  })
  it('dailyPnlTooltip:echo_official 使用通俗的最近净值日文案,不再含"盘中预估"', () => {
    const t = dailyPnlTooltip(pos({
      estimated_daily_pnl: 7.1, official_daily_pnl: null,
      estimated_daily_pnl_status: 'echo_official',
    }))
    expect(t).toContain('最近净值日官方确认收益')
    expect(t).not.toContain('盘中预估')
  })
  it('dailyPnlTooltip:echo_estimate 首句「待披露净值日估值(官方未公布)」', () => {
    const t = dailyPnlTooltip(pos({
      estimated_daily_pnl: 7.1, official_daily_pnl: null,
      estimated_daily_pnl_status: 'echo_estimate',
    }))
    expect(t).toContain('待披露净值日估值(官方未公布)')
    expect(t).not.toContain('盘中预估')
  })
})

describe('isNotableDailyPnlError(v1.9.4 M4 移动误差角标阈值)', () => {
  it('|误差| ≥ 市值×0.3% 才算值得露出;边界值含等号', () => {
    expect(isNotableDailyPnlError(pos({ daily_pnl_error: 29.9, market_val: 10000 }))).toBe(false)
    expect(isNotableDailyPnlError(pos({ daily_pnl_error: 30, market_val: 10000 }))).toBe(true)
    expect(isNotableDailyPnlError(pos({ daily_pnl_error: -45, market_val: 10000 }))).toBe(true)
  })
  it('无误差 → false;市值缺失/非正 → 保守露出(分母不可信不吞提示)', () => {
    expect(isNotableDailyPnlError(pos({ daily_pnl_error: null }))).toBe(false)
    expect(isNotableDailyPnlError(undefined)).toBe(false)
    expect(isNotableDailyPnlError(pos({ daily_pnl_error: 1, market_val: null }))).toBe(true)
    expect(isNotableDailyPnlError(pos({ daily_pnl_error: 1, market_val: 0 }))).toBe(true)
  })
})

describe('explainDailyPnl echo 态(v1.9.4 codex R1-P2)', () => {
  it('echo_official:chip=最近确认,reason 不再说「用盘中估值代替」', () => {
    const ex = explainDailyPnl(pos({
      estimated_daily_pnl: 48.08,
      estimated_daily_pnl_time: '2026-06-11',
      estimated_daily_pnl_status: 'echo_official',
      official_daily_pnl: null,
      official_daily_pnl_status: 'stale',
      official_nav_date: '2026-06-11',
    }))
    expect(ex.status).toBe('estimated')          // chip CSS 视觉体系不动
    expect(ex.statusLabel).toBe('最近确认')
    expect(ex.reason).toContain('官方确认收益')
    expect(ex.reason).not.toContain('盘中估值代替')
  })

  it('echo_estimate:chip=待披露,reason 标明留存估值非今日盘中值', () => {
    const ex = explainDailyPnl(pos({
      estimated_daily_pnl: -35.2,
      estimated_daily_pnl_time: '2026-06-12',
      estimated_daily_pnl_status: 'echo_estimate',
      official_daily_pnl: null,
    }))
    expect(ex.statusLabel).toBe('待披露')
    expect(ex.reason).toContain('留存估值')
    expect(ex.reason).toContain('非今日盘中值')
  })

  it('普通 live_row 统一为实时 + 原 reason', () => {
    const ex = explainDailyPnl(pos({
      estimated_daily_pnl: 1.2,
      estimated_daily_pnl_status: 'live_row',
      official_daily_pnl: null,
    }))
    expect(ex.statusLabel).toBe('实时')
    expect(ex.reason).toContain('用盘中估值代替')
  })
})

describe('explainDailyPnl 海外分场累计', () => {
  it('echo_estimate + 多场累计 → 原因写清场次 / 盘中 / 截至 / 起点推算', () => {
    const r = explainDailyPnl(pos({
      estimated_daily_pnl: 3.32, official_daily_pnl: null,
      estimated_daily_pnl_status: 'echo_estimate', estimated_daily_pnl_time: '2026-10-08',
      official_daily_pnl_status: 'stale', official_nav_date: '2026-09-29',
      preview_accumulation: {
        target_nav_date: '2026-10-08', cutoff_session: '2026-10-02', includes_inflight: true,
        inflight_session: '2026-10-02', session_count: 2, inflight_count: 1,
        sessions: ['2026-10-01', '2026-10-02'], session_range: ['2026-10-01', '2026-10-02'],
        expected_count: 2, missing_sessions: [], completeness: 'complete', completeness_reason: 'ok',
        issues: [], as_of: '2026-10-03 01:05', quote_as_of: null, value_kind: 'compound',
        compound_block: null, formula_versions: [], legacy_slot: false, session_aware: true,
        base_kind: 'estimated_chain', estimated_nav: '1.1332', amount_available: true,
      },
    }))
    expect(r.status).toBe('estimated')
    expect(r.statusLabel).toBe('待披露')
    expect(r.reason).toBe('当日收益（含在途）：显示 2026-10-08 的累计估值（含 2 场，其中 1 场盘中，截至 01:05），官方净值尚未公布；起点净值由前序未确认日推算')
  })
  // 归属前缀:当日收益说明与「误差概览」头部估值累计明细并排时各自标明对应哪个数
  const accPos = (acc: Partial<NonNullable<Position['preview_accumulation']>>) => pos({
    estimated_daily_pnl: 4.1, official_daily_pnl: null,
    estimated_daily_pnl_status: 'echo_estimate', estimated_daily_pnl_time: '2026-10-08',
    official_daily_pnl_status: 'stale', official_nav_date: '2026-09-30',
    preview_accumulation: {
      target_nav_date: '2026-10-08', cutoff_session: '2026-10-06', includes_inflight: false,
      inflight_session: null, session_count: 5, inflight_count: 0,
      sessions: ['2026-10-01', '2026-10-02', '2026-10-03', '2026-10-05', '2026-10-06'],
      session_range: ['2026-10-01', '2026-10-06'], expected_count: 5, missing_sessions: [],
      completeness: 'complete', completeness_reason: 'ok', issues: [], as_of: '2026-10-07 23:30',
      quote_as_of: null, value_kind: 'compound', compound_block: null, formula_versions: [],
      legacy_slot: false, session_aware: true, base_kind: 'official', estimated_nav: '1.2',
      amount_available: true, state: 'closed', complete: true,
      ...acc,
    },
  })
  it('零点前累计只到已收盘场 → 前缀「当日收益（已收盘场）」', () => {
    expect(explainDailyPnl(accPos({})).reason)
      .toBe('当日收益（已收盘场）：显示 2026-10-08 的累计估值（含 5 场，截至 23:30），官方净值尚未公布')
  })
  it('零点后同源含在途 → 前缀「当日收益（含在途）」', () => {
    expect(explainDailyPnl(accPos({
      cutoff_session: '2026-10-07', includes_inflight: true, inflight_session: '2026-10-07',
      session_count: 6, inflight_count: 1, session_range: ['2026-10-01', '2026-10-07'],
      expected_count: 6, as_of: '2026-10-08 00:30', state: 'inflight_after_midnight',
    })).reason).toBe('当日收益（含在途）：显示 2026-10-08 的累计估值（含 6 场，其中 1 场盘中，截至 00:30），官方净值尚未公布')
  })
  it('常规单场累计(不单独展示明细)→ 不加前缀,措辞不变', () => {
    expect(explainDailyPnl(accPos({
      session_count: 1, expected_count: 1, sessions: ['2026-10-07'],
      session_range: ['2026-10-07', '2026-10-07'], value_kind: 'single',
    })).reason).toBe('显示 2026-10-08 的留存估值，官方净值尚未公布；非今日盘中值')
  })
  it('单场 echo_estimate 措辞不变', () => {
    const r = explainDailyPnl(pos({
      estimated_daily_pnl: 1.1, official_daily_pnl: null,
      estimated_daily_pnl_status: 'echo_estimate', estimated_daily_pnl_time: '2026-09-11',
      official_daily_pnl_status: 'stale', official_nav_date: '2026-09-10',
    }))
    expect(r.reason).toBe('显示 2026-09-11 的留存估值，官方净值尚未公布；非今日盘中值')
  })
  it('累计不完整 → 金额留空,状态「待补齐」并原样给出后端原因', () => {
    const r = explainDailyPnl(pos({
      estimated_daily_pnl: null, official_daily_pnl: null,
      estimated_daily_pnl_status: 'missing', official_daily_pnl_status: 'stale',
      official_nav_date: '2026-09-29',
      preview_note: '2026-10-08 累计估值不完整:缺少 1 场(已记录 2 场)',
    }))
    expect(r.status).toBe('stale')
    expect(r.statusLabel).toBe('待补齐')
    expect(r.reason).toBe('2026-10-08 累计估值不完整:缺少 1 场(已记录 2 场)')
  })
})

describe('dailyPnlTagClass 状态色', () => {
  const tag = (status: Position['estimated_daily_pnl_status']) => dailyPnlTagClass(displayDailyPnl({
    code: 'X', estimated_daily_pnl: 1, estimated_daily_pnl_status: status,
  } as Position))

  it('最近确认与锁定走流程蓝灰，盘中实时走主色，待披露与旧口径预估走弱化等待色', () => {
    expect(tag('echo_official')).toBe('tag-pnl-estimated tag-pnl-is-confirmed')
    expect(tag('locked_intraday')).toBe('tag-pnl-estimated tag-pnl-is-locked')
    expect(tag('live_row')).toBe('tag-pnl-estimated tag-pnl-is-live')
    expect(tag('echo_estimate')).toBe('tag-pnl-estimated tag-pnl-is-pending')
    expect(tag(undefined)).toBe('tag-pnl-estimated tag-pnl-is-pending')
  })

  it('官方确认、休市与无值保持原类名', () => {
    expect(dailyPnlTagClass(displayDailyPnl({ code: 'X', official_daily_pnl: 1 } as Position))).toBe('tag-pnl-official')
    expect(dailyPnlTagClass(displayDailyPnl({ code: 'X', market_closed_today: '美股' } as Position))).toBe('tag-pnl-closed')
    expect(dailyPnlTagClass(displayDailyPnl(undefined))).toBe('')
  })
})

describe('v1.12.16 D02 今日已卖行「计入今日预估」补充', () => {
  const cleared = (o: Partial<Position> = {}): Position => ({
    code: 'C', name: 'C', shares: 0, cost: 0, nav: 1, market_val: 0, total_cost: 0,
    pnl_rate: 0, weight_pct: 0, holding_days: 0, cleared_today: true,
    estimated_daily_pnl: null, official_daily_pnl: null,
    preview_kind: 'cleared', preview_daily_pnl: 16.75, preview_nav_date: '2026-09-11',
    ...o,
  } as Position)

  it('行内主值为空、预览有效且净值日明确 → 返回金额与净值日', () => {
    expect(clearedPreviewNote(cleared())).toEqual({ value: 16.75, navDate: '2026-09-11' })
  })

  it('行内就是更早净值日的待披露收益：标明是哪一天，不说成今天卖出的浮动', () => {
    const p = cleared({
      preview_source: 'pending', estimated_daily_pnl: 16.75, estimated_daily_pnl_status: 'cleared_today',
      estimated_daily_pnl_time: '2026-09-11',
    })
    expect(displayDailyPnl(p)).toMatchObject({ value: 16.75, label: '待披露', echo: 'estimate', date: '2026-09-11' })
    const note = clearedPreviewNote(p)!
    expect(note).toEqual({ value: 16.75, navDate: '2026-09-11', inRow: true })
    expect(clearedPreviewText(note, (text) => text)).toBe('净值日 09-11 · 待披露')
    expect(clearedTodayTitle(p)).toBe('今日已清仓 — 净值日 2026-09-11 的待披露收益，按那一天的适用份额计算，不是今天卖出的浮动')
    expect(explainDailyPnl(p)).toMatchObject({ status: 'estimated', statusLabel: '待披露', estTime: '2026-09-11' })
    // 今天的实时 / 锁定值照旧
    const live = { ...p, preview_source: 'live' as const, estimated_daily_pnl_time: '2026-09-14 10:30' }
    expect(displayDailyPnl(live).echo).toBeNull()
    expect(clearedPreviewNote(live)).toBeNull()
    expect(clearedTodayTitle(live)).toContain('卖出当日的净值浮动收益')
  })

  it('行内留空、官净已出并计入今日预估：详情说明计入了哪一天，不说缺失或抓数失败', () => {
    const explained = explainDailyPnl(cleared({ preview_source: 'official', official_nav_date: '2026-09-11' }))
    expect(explained).toMatchObject({ status: 'estimated', statusLabel: '最近确认', estTime: null })
    expect(explained.reason).toContain('净值日 2026-09-11')
    expect(explained.reason).not.toMatch(/缺失|抓数失败/)
    // 预览也缺失:仍按原来的缺失口径
    expect(explainDailyPnl(cleared({ preview_source: 'missing', preview_daily_pnl: null })).statusLabel).toBe('缺失')
  })

  it('有效的 0(休市卖出调整)照常返回，不与缺失混同', () => {
    expect(clearedPreviewNote(cleared({ preview_daily_pnl: 0 }))).toEqual({ value: 0, navDate: '2026-09-11' })
  })

  it('预览缺失 / 净值日不明 / 非清仓行 / 行内已有官方或估值主值 → null', () => {
    expect(clearedPreviewNote(cleared({ preview_daily_pnl: null }))).toBeNull()
    expect(clearedPreviewNote(cleared({ preview_nav_date: null }))).toBeNull()
    expect(clearedPreviewNote(cleared({ preview_nav_date: '20260911' }))).toBeNull()
    expect(clearedPreviewNote(cleared({ cleared_today: false }))).toBeNull()
    expect(clearedPreviewNote(cleared({ official_daily_pnl: 12 }))).toBeNull()
    expect(clearedPreviewNote(cleared({ estimated_daily_pnl: 8 }))).toBeNull()
    expect(clearedPreviewNote(undefined)).toBeNull()
  })

  it('文案为带符号金额 + 净值日 MM-DD;金额走调用方脱敏，悬停说明不带金额', () => {
    const note = { value: 16.75, navDate: '2026-09-11' }
    expect(clearedPreviewText(note, (text) => text)).toBe('计入今日预估 +16.75 · 净值日 09-11')
    expect(clearedPreviewText({ value: -3.2, navDate: '2026-09-11' }, (text) => text)).toBe('计入今日预估 -3.20 · 净值日 09-11')
    expect(clearedPreviewText({ value: 0, navDate: '2026-09-11' }, (text) => text)).toBe('计入今日预估 0.00 · 净值日 09-11')
    expect(clearedPreviewText(note, () => '••••')).toBe('计入今日预估 •••• · 净值日 09-11')
    expect(clearedPreviewTitle(note)).toContain('2026-09-11')
    expect(clearedPreviewTitle(note)).not.toContain('16.75')
  })

  it('「今日已卖」悬停说明：有补充时讲明已按净值日计入今日预估(不带金额)', () => {
    expect(clearedTodayTitle(cleared())).toContain('已按净值日 2026-09-11 计入今日预估')
    expect(clearedTodayTitle(cleared())).not.toContain('16.75')
    expect(clearedTodayTitle(cleared({ preview_daily_pnl: null }))).toBe('今日已清仓 — 卖出当日收益待今日估值或官方净值公布')
    expect(clearedTodayTitle(cleared({ official_daily_pnl: 12 }))).toBe('今日已清仓 — 卖出当日的净值浮动收益，非持仓贡献')
  })
})

describe('v1.12.16 #12 summableHoldingPnl', () => {
  const held = (o: Partial<Position> = {}): Position => ({
    code: 'A', name: 'A', shares: 100, cost: 1, nav: 1, market_val: 100, total_cost: 100,
    pnl_rate: 0, weight_pct: 0, holding_days: 1, ...o,
  } as Position)

  it('unavailable 的兼容 0 与缺值都不可求和；真实的 0 与正常值照常', () => {
    expect(summableHoldingPnl(held({ pnl_method: 'unavailable' }))).toBeNull()
    expect(summableHoldingPnl(held({ pnl_rate: null }))).toBeNull()
    expect(summableHoldingPnl(held({ total_cost: null }))).toBeNull()
    expect(summableHoldingPnl(held({ pnl_method: 'cost_based' }))).toBe(0)
    expect(summableHoldingPnl(held({ pnl_rate: 10, pnl_method: 'dividend_adjusted' }))).toBe(10)
    expect(summableHoldingPnl(undefined)).toBeNull()
  })

  it('v1.15.3:pnlAmount / holdingPnlRate 对 unavailable 返回 null(显示「—」，不显示兼容值 0)', () => {
    expect(pnlAmount(held({ pnl_method: 'unavailable' }))).toBeNull()
    expect(holdingPnlRate(held({ pnl_method: 'unavailable' }))).toBeNull()
    expect(holdingPnlRate(held({ pnl_method: 'cost_based' }))).toBe(0)
    expect(holdingPnlRate(held({ pnl_rate: '3.5', pnl_method: 'dividend_adjusted' }))).toBe(3.5)
    expect(holdingPnlRate(undefined)).toBeNull()
  })
})

describe('债基均值估算(v1.12.36)', () => {
  const mean = pos({
    estimated_daily_pnl: 1.37, official_daily_pnl: null, estimated_daily_pnl_status: 'mean_estimate',
    estimated_daily_pnl_time: '2026-10-19', official_daily_pnl_status: 'stale', official_nav_date: '2026-10-16',
  })

  it('标签写「均值估算」，按今日预估计入、不当回显', () => {
    const r = displayDailyPnl(mean)
    expect(r).toMatchObject({ value: 1.37, kind: 'estimated', label: '均值估算', echo: null, date: '2026-10-19' })
    expect(dailyPnlTagClass(r)).toBe('tag-pnl-estimated tag-pnl-is-pending')
    expect(dailyPnlBigLabel(r.kind, r.echo)).toBe('今日预估收益')
  })

  it('直白态、悬停说明与详情原因都说明无实时行情', () => {
    expect(estStatusText('mean_estimate')).toBe('债基均值估算(无实时行情)')
    expect(dailyPnlTooltip(mean)).toContain('债基均值估算(无实时行情,等待官方净值)')
    const explain = explainDailyPnl(mean)
    expect(explain.status).toBe('estimated')
    expect(explain.statusLabel).toBe('均值估算')
    expect(explain.reason).toContain('近期官方涨幅均值')
  })
})

describe('v1.15.3 pendingDeleteNote / bulkPendingNote', () => {
  it('持仓行带申购、赎回与待处理;零份额基金取 watchlist(含赎回与待处理);没有为 null', () => {
    expect(pendingDeleteNote({ pending_buy_count: 2, pending_buy_amount: '600', pending_sell_count: 1 }))
      .toBe('这只基金还有在途申购 2 笔(约 600.00 元)、在途赎回 1 笔,删除后这些记录一并移除、之后不会再结算。')
    expect(pendingDeleteNote(undefined, { pending_buy_count: 1, pending_buy_amount: 300, pending_sell_count: 1, failed_pending_count: 2 }))
      .toBe('这只基金还有在途申购 1 笔(约 300.00 元)、在途赎回 1 笔、结算失败待处理 2 笔,删除后这些记录一并移除、之后不会再结算。')
    expect(pendingDeleteNote({ pending_buy_count: 0, pending_sell_count: 0 })).toBeNull()
    expect(pendingDeleteNote(null, null)).toBeNull()
  })

  it('批量删除合计笔数与金额,最多列 3 只', () => {
    const a = pendingDeleteInfo({ pending_buy_count: 1, pending_buy_amount: '100' })
    const b = pendingDeleteInfo(undefined, { pending_sell_count: 2, failed_pending_count: 1 })
    expect(bulkPendingNote([['A', a], ['B', b], ['C', null]]))
      .toBe(' 其中 A、B 还有在途申购 1 笔(约 100.00 元)、在途赎回 2 笔、结算失败待处理 1 笔,删除后这些记录一并移除、之后不会再结算。')
    expect(bulkPendingNote([['C', null]])).toBe('')
    const many = ['A', 'B', 'C', 'D'].map((code) => [code, a] as [string, typeof a])
    expect(bulkPendingNote(many)).toContain('A、B、C 等 4 只')
  })
})

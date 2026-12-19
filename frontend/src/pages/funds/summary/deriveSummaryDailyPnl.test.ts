// 组合头条两态单测:今晚入账 → 「今日收益(入账)」;其余 → 「今日预估」。
// v1.12.13 删除老后端 count 四态 / mixed / 历史入账日主位后，旧用例随之移除。

import { describe, expect, it } from 'vitest'
import type { PortfolioSummary } from '../../../api/types'
import { BOOKED_HEADLINE_FROM_MINUTES, bjtNow, deriveSummaryDailyPnl, isBookedToday } from './deriveSummaryDailyPnl'

/** 北京时刻(显式 +08:00,与宿主时区无关)。 */
const at = (day: string, hhmm = '20:00') => new Date(`${day}T${hhmm}:00+08:00`)

const baseSummary: PortfolioSummary = {
  total_market: '10000',
  total_cost: '9500',
  total_rate: 5.26,
}

describe('deriveSummaryDailyPnl', () => {
  describe('v1.9.16 今日预估(白天主位)', () => {
    it('入账日除息待核时不可用次一净值日行情预览填补', () => {
      const day = '2026-07-23'
      const view = deriveSummaryDailyPnl({
        ...baseSummary, preview_daily_pnl: 99, preview_live_count: 1,
        booking_preview: { date: day, amount: null, pct: null, as_of: day + 'T14:15:00+08:00',
          counts: { missing: 1 }, complete: false, missing_count: 1, learning_count: 0 },
      }, at(day, '14:15'))
      expect(view.mainValue).toBeNull()
      expect(view.mainLabel).toBe('今日预估（按入账日）')
    })

    it('preview 只派生今日预估主数，口径说明与覆盖只数进 tooltip', () => {
      const view = deriveSummaryDailyPnl(
        {
          ...baseSummary,
          preview_daily_pnl: 303.56,
          preview_holding_pnl: 280,
          preview_sell_pnl: 23.56,
          preview_as_of: '2026-07-22T10:25:37+08:00',
          preview_official_count: 3,
          preview_live_count: 9,
          preview_locked_count: 2,
          preview_pending_count: 4,
          preview_closed_count: 1,
          preview_missing_count: 2,
          booked_daily_pnl: 5388.26,
          booked_date: '2026-07-21',
          booked_cleared_pnl: 999.16,
          // 旧口径字段即使也在，白天仍只看 preview。
          official_daily_pnl: 99999,
          estimated_daily_pnl: -99999,
        },
        at('2026-07-22'),
      )
      expect(view.kind).toBe('preview')
      expect(view.mainLabel).toBe('今日预估')
      expect(view.mainValue).toBe(303.56)
      expect(view.mainTitle).toContain('不计入持有收益')
      expect(view.mainValueTitle).toBe(
        '预览时点 2026-07-22T10:25:37+08:00 · 官方 3 只 · 实时 9 只 · 锁定 2 只 · 均值估算 0 只 · 待披露 4 只 · 休市 1 只 · 缺失 2 只',
      )
    })

    it('v1.12.36 只有均值估算持仓时，口径说明与计数都写明均值估算(Review P2)', () => {
      const view = deriveSummaryDailyPnl(
        {
          ...baseSummary, preview_daily_pnl: 1.37, preview_estimate_count: 1,
          preview_official_count: 0, preview_live_count: 0, preview_locked_count: 0, preview_pending_count: 0,
          preview_closed_count: 0, preview_missing_count: 0, preview_as_of: '2026-10-19T10:52:59+08:00',
        },
        at('2026-10-19'),
      )
      expect(view.mainValue).toBe(1.37)
      expect(view.mainTitle).toContain('近期官方涨幅均值估算')
      expect(view.mainValueTitle).toBe(
        '预览时点 2026-10-19T10:52:59+08:00 · 官方 0 只 · 实时 0 只 · 锁定 0 只 · 均值估算 1 只 · 待披露 0 只 · 休市 0 只 · 缺失 0 只',
      )
    })

    it('preview_daily_pnl 为 null 仍显示今日预估「—」，不回退到昨日入账', () => {
      const view = deriveSummaryDailyPnl(
        { ...baseSummary, preview_daily_pnl: null, preview_missing_count: 3, booked_daily_pnl: 5388.26, booked_date: '2026-07-21' },
        at('2026-07-22'),
      )
      expect(view.kind).toBe('preview')
      expect(view.mainLabel).toBe('今日预估')
      expect(view.mainValue).toBeNull()
    })

    it('待披露里含在途 / 缺汇率参考态时 tooltip 注明只数', () => {
      const view = deriveSummaryDailyPnl(
        { ...baseSummary, preview_daily_pnl: 1, preview_pending_count: 5, preview_inflight_count: 2, preview_reference_count: 1 },
        at('2026-07-22'),
      )
      expect(view.mainValueTitle).toContain('待披露 5 只（含在途 2 只，含参考 1 只）')
    })

    it('账本冷启动(booked_date=null)→ 今日预估', () => {
      const view = deriveSummaryDailyPnl(
        { ...baseSummary, preview_daily_pnl: 42, booked_date: null, booked_daily_pnl: null },
        at('2026-07-20'),
      )
      expect(view.kind).toBe('preview')
      expect(view.mainValue).toBe(42)
    })

    it('booked_date == 昨日(白天，今晚批次未入账)→ 仍显示今日预估', () => {
      const view = deriveSummaryDailyPnl(
        { ...baseSummary, preview_daily_pnl: 42.75, booked_daily_pnl: 36.25, booked_date: '2026-06-25' },
        at('2026-06-26'),
      )
      expect(view.kind).toBe('preview')
      expect(view.mainLabel).toBe('今日预估')
      expect(view.mainValue).toBe(42.75)
    })
  })

  describe('v1.9.20 入账当晚反超 preview(未出净值前显示估值，净值出后显示入账)', () => {
    it('booked_date == 今日 → 主数切「今日收益(入账)」，tooltip 带入账 / 待披露只数', () => {
      const view = deriveSummaryDailyPnl(
        {
          ...baseSummary,
          preview_daily_pnl: -27.55,
          preview_official_count: 6,
          preview_missing_count: 1,
          booked_daily_pnl: -33.45,
          booked_date: '2026-06-25',
          booked_count: 8,
          booked_missing_count: 3,
        },
        at('2026-06-25'),
      )
      expect(view.kind).toBe('booked')
      expect(view.mainLabel).toBe('今日收益(入账)')
      expect(view.mainValue).toBe(-33.45)
      expect(view.mainValueTitle).toBe('2026-06-25 入账 8 只,待披露 3 只')
      expect(view.mainTitle).toContain('按披露日入账口径')
    })

    it('无待披露时 tooltip 不带待披露', () => {
      const view = deriveSummaryDailyPnl(
        { ...baseSummary, booked_daily_pnl: 36.25, booked_date: '2026-06-25', booked_count: 7, booked_missing_count: 0 },
        at('2026-06-25'),
      )
      expect(view.mainValueTitle).toBe('2026-06-25 入账 7 只')
    })

    it('isBookedToday:同日才真;booked 值缺/日期缺 → 假', () => {
      expect(isBookedToday({ ...baseSummary, booked_daily_pnl: 1, booked_date: '2026-06-25' }, at('2026-06-25'))).toBe(true)
      expect(isBookedToday({ ...baseSummary, booked_daily_pnl: 1, booked_date: '2026-06-24' }, at('2026-06-25'))).toBe(false)
      expect(isBookedToday({ ...baseSummary, booked_date: '2026-06-25' }, at('2026-06-25'))).toBe(false)
      expect(isBookedToday({ ...baseSummary, booked_daily_pnl: 1 }, at('2026-06-25'))).toBe(false)
    })
  })


  // 入账,北京 19:30 前不能把头条顶成「今日收益(入账)」。
  describe('v1.12.45 北京 19:30 前一律今日预估', () => {
    const morningBooked = {
      ...baseSummary, preview_daily_pnl: -10.20, booked_daily_pnl: 0, booked_date: '2026-09-23', booked_count: 1,
    }

    it('凌晨入账、白天 13:40 → 今日预估(主数为 preview)', () => {
      const view = deriveSummaryDailyPnl(morningBooked, at('2026-09-23', '13:40'))
      expect(view.kind).toBe('preview')
      expect(view.mainLabel).toBe('今日预估')
      expect(view.mainValue).toBe(-10.20)
    })

    it('收盘后少量海外基金已入账，仍显示今日预估', () => {
      const afternoon = { ...morningBooked, booked_daily_pnl: 6.75, booked_count: 2, preview_daily_pnl: -14.60 }
      const view = deriveSummaryDailyPnl(afternoon, at('2026-09-23', '15:09'))
      expect(view.kind).toBe('preview')
      expect(view.mainValue).toBe(-14.60)
    })

    it('边界:19:29 仍预估,19:30 起切入账', () => {
      expect(isBookedToday(morningBooked, at('2026-09-23', '19:29'))).toBe(false)
      expect(isBookedToday(morningBooked, at('2026-09-23', '19:30'))).toBe(true)
      expect(deriveSummaryDailyPnl(morningBooked, at('2026-09-23', '19:30')).mainLabel).toBe('今日收益(入账)')
      expect(BOOKED_HEADLINE_FROM_MINUTES).toBe(19 * 60 + 30)
    })

    it('北京时间按 +08:00 计,与宿主时区无关(UTC 16:30 = 北京次日 00:30)', () => {
      expect(bjtNow(Date.UTC(2026, 9, 20, 16, 30))).toEqual({ iso: '2026-10-21', minutes: 30 })
      expect(bjtNow(Date.UTC(2026, 9, 21, 7, 0))).toEqual({ iso: '2026-10-21', minutes: 900 })
      expect(isBookedToday(morningBooked, Date.UTC(2026, 9, 20, 16, 30))).toBe(false)
    })
  })
})

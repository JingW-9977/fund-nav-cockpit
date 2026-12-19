/** @vitest-environment jsdom */
// v1.9.4 M4:移动列表正常态降噪 —— ①普通 QDII 不显标签(市场归属非警示),仅 alpha 风险
// 显「QDII ⚠」;②收益误差角标阈值化(|误差|≥市值×0.3% 才露出,普通误差进详情看)。
import { cleanup, fireEvent, render, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { Position } from '../../../api/types'
import type { FundsRow } from '../types'
import FundsMobileList from './FundsMobileList'

afterEach(() => cleanup())

const row = (o: Partial<FundsRow>): FundsRow => ({
  code: 'X', name: 'X', region: null, est_rate: 1, confidence: null, anomaly: null,
  effective_date: null, est_time: null, est_source: null,
  ...o,
} as unknown as FundsRow)

const pos = (o: Partial<Position>): Position => ({
  code: 'X', name: 'X', shares: 100, cost: 1, nav: 1, market_val: 10000, total_cost: 10000,
  pnl_rate: 0, weight_pct: 0, holding_days: 1,
  ...o,
} as Position)

function renderList(funds: FundsRow[], posMap: Record<string, Position>) {
  return render(
    <FundsMobileList sorted={funds} posMap={posMap} mask={false}
      onSelect={() => {}} onOpenAction={() => {}} onOpenDailyPnl={() => {}} />,
  )
}

describe('移动列表降噪(v1.9.4 M4)', () => {
  it('互认基金除息待核只展示官净和原因，不用旧估值或零金额解释当天收益', () => {
    const code = '968998', day = '2026-07-22'
    const f = row({ code, actual: { date: day, nav: 0.99 }, est_rate: null, official_pending: 'dividend',
      nav_only: false, daily_ready: true })
    const p = pos({ code, nav: 0.99, pnl_method: 'unavailable', preview_daily_pnl: null, preview_kind: 'missing',
      nav_only: false, daily_ready: true, official_pending: 'dividend', preview_nav_date: day, official_nav_date: day })
    const { container } = renderList([f], { [code]: p })
    const estimate = container.querySelector('.mrow-estimate')!
    expect(estimate.textContent).toContain('分红待核')
    expect(estimate.textContent).toContain('0.9900')
    expect(estimate.querySelector('.mrow-rate')?.textContent).toBe('—')
    expect(container.querySelector('.mrow-holding')?.textContent).not.toContain('0.00')
  })

  it('未持仓基金的说明使用估值来源，不因没有持仓收益而误报无估值', () => {
    const { container } = renderList([row({ est_rate: -3.78, est_source: '拟合(海外)' })], {})
    const estimate = container.querySelector('.mrow-estimate')!
    expect(estimate.textContent).toContain('-3.78%')
    expect(estimate.getAttribute('title')).toContain('估值涨跌幅 -3.78%')
    expect(estimate.getAttribute('title')).toContain('来源')
    expect(estimate.getAttribute('title')).not.toContain('今日无估值数据')
  })

  it('估值比例常驻，持有收益保持官方口径，金额遮罩不泄露新列', () => {
    const f = row({ code: 'A', est_rate: -3.78 })
    const p = pos({ code: 'A', total_cost: 1000, pnl_rate: 5, market_val: 9999, estimated_daily_pnl: -378 })
    const { container, rerender } = renderList([f], { A: p })
    expect(container.querySelector('.mrow-rate')?.textContent).toBe('估值 -3.78%')
    expect(container.querySelector('.mrow-holding')?.textContent).toContain('+50.00')
    expect(container.querySelector('.mrow-holding')?.textContent).toContain('+5.00%')
    expect(container.querySelector('.mrow-holding')?.textContent).not.toContain('8,999')
    rerender(<FundsMobileList sorted={[f]} posMap={{ A: p }} mask onSelect={() => {}} onOpenAction={() => {}} />)
    expect(container.textContent).not.toContain('9,999')
    expect(container.textContent).not.toContain('+50.00')
    expect(container.textContent).not.toContain('-378.00')
    expect(container.querySelector('.mrow-rate')?.textContent).toBe('估值 -3.78%')
  })

  it('整个当日收益列可点击，不触发行选择；海外昨日确认保留日期', () => {
    const f = row({ code: 'A' })
    const p = pos({ code: 'A', estimated_daily_pnl: 42, estimated_daily_pnl_status: 'echo_official',
      estimated_daily_pnl_time: '2026-08-28', official_daily_pnl: null })
    const onSelect = vi.fn(), onOpenDailyPnl = vi.fn()
    const { container } = render(<FundsMobileList sorted={[f]} posMap={{ A: p }} mask={false}
      onSelect={onSelect} onOpenAction={() => {}} onOpenDailyPnl={onOpenDailyPnl} />)
    const estimate = container.querySelector('.mrow-estimate') as HTMLButtonElement
    expect(estimate.tagName).toBe('BUTTON')
    expect(within(estimate).getByText('08-28')).toBeTruthy()
    fireEvent.click(estimate)
    expect(onOpenDailyPnl).toHaveBeenCalledWith(f)
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('金额与估值不属同一净值日时不并排展示百分比', () => {
    const f = row({ code: 'A', est_rate: 1.23, effective_date: '20260909' })
    const p = pos({ code: 'A', estimated_daily_pnl: 42, estimated_daily_pnl_status: 'echo_official',
      estimated_daily_pnl_time: '2026-09-08' })
    const { container } = renderList([f], { A: p })
    expect(container.querySelector('.mrow-rate')?.textContent).toContain('09-09')
    expect(container.querySelector('.mrow-rate')?.textContent).not.toContain('1.23%')
  })

  it('紧凑与带横线的同一净值日仍展示估值百分比', () => {
    const f = row({ code: 'A', est_rate: 1.23, effective_date: '20260908' })
    const p = pos({ code: 'A', estimated_daily_pnl: 42, estimated_daily_pnl_status: 'echo_official',
      estimated_daily_pnl_time: '2026-09-08' })
    const { container } = renderList([f], { A: p })
    expect(container.querySelector('.mrow-rate')?.textContent).toContain('1.23%')
  })
  it('普通 QDII 不显标签;alpha 风险显「QDII ⚠」;波动标照常(v1.9.6 拆义改名)', () => {
    // isQdiiAlphaRisk:主动 QDII(active_qdii)+ fit_mae 高。v1.9.40 起徽标按优先级只出一条,模型低可信
    // 排在 QDII 之前 —— 想单测 QDII⚠ 就不能再拿 confidence=low 当触发器(那会被
    // 「低可信」抢走主位,见下面 it),改用 fit_mae 触发。
    const plain = row({ code: 'A', name: '海外基金甲', region: 'QDII', confidence: 'high', est_source: '拟合(海外)' })
    const alpha = row({ code: 'B', name: '海外基金乙', region: 'QDII', active_qdii: true, confidence: 'high', fit_mae: 0.9, est_source: '拟合(海外)' })
    const wave = row({ code: 'C', name: '波动基金', anomaly: true })
    const { container } = renderList([plain, alpha, wave], {})
    const rows = container.querySelectorAll('.mrow')
    expect(rows[0].querySelector('.tag-qdii')).toBeNull()
    const alphaTag = rows[1].querySelector('.tag-qdii-alpha')
    expect(alphaTag).not.toBeNull()
    expect(alphaTag!.textContent).toBe('QDII ⚠')
    expect(rows[2].querySelector('.tag-wave')?.textContent).toBe('波动')
    expect(rows[2].querySelector('.tag-warn')).toBeNull()
  })

  it('误差角标:|误差| < 市值×0.3% 不露出,≥ 阈值露出', () => {
    const f1 = row({ code: 'S', name: '小误差' })
    const f2 = row({ code: 'L', name: '大误差' })
    const posMap = {
      S: pos({ code: 'S', official_daily_pnl: 10, daily_pnl_error: 5, market_val: 10000 }),   // 5 < 30
      L: pos({ code: 'L', official_daily_pnl: 10, daily_pnl_error: 45, market_val: 10000 }),  // 45 ≥ 30
    }
    const { container } = renderList([f1, f2], posMap)
    const rows = container.querySelectorAll('.mrow')
    expect(rows[0].textContent).not.toContain('收益误差')
    expect(rows[1].textContent).toContain('收益误差 +45.00')
  })

  it('cleared_today 行明确显示今日已卖/已清仓，不展示为零元正常持仓', () => {
    const f = row({ code: 'C', name: '今日清仓基金' })
    const cleared = pos({ code: 'C', shares: 0, market_val: 0, total_cost: 0, cleared_today: true, official_daily_pnl: 12 })
    const { container } = renderList([f], { C: cleared })
    expect(container.textContent).toContain('今日已卖')
    expect(container.textContent).toContain('今日已清仓')
    expect(container.querySelector('.mrow-money')?.textContent).not.toContain('0.00')
  })

  it.each([
    { flags: { model_confidence: 'low' } as Partial<FundsRow>, label: '低可信' },
    { flags: { anomaly: true } as Partial<FundsRow>, label: '波动' },
  ])('清仓状态与 $label 提示同时保留', ({ flags, label }) => {
    const f = row({ code: 'C', ...flags })
    const cleared = pos({ code: 'C', shares: 0, market_val: 0, total_cost: 0, cleared_today: true })
    const { container } = renderList([f], { C: cleared })
    const meta = container.querySelector('.mrow-meta')!
    expect(meta.textContent).toContain('今日已卖')
    expect(meta.textContent).toContain(label)
    expect(container.querySelector('.mrow-holding')?.textContent).not.toContain('0.00')
  })
})

describe('v1.12.16 D02 清仓行补充「计入今日预估」(手机无悬停，直接可见)', () => {
  const cleared = pos({
    code: 'C', shares: 0, market_val: 0, total_cost: 0, cleared_today: true,
    estimated_daily_pnl: null, official_daily_pnl: null,
    preview_kind: 'cleared', preview_daily_pnl: 16.75, preview_nav_date: '2026-09-11',
  })

  it('三列下方整行写明计入今日预估的金额与净值日，当日收益仍为「—」', () => {
    const { container } = renderList([row({ code: 'C', name: '海外清仓' })], { C: cleared })
    expect(container.querySelector('.mrow-position')!.textContent).toContain('今日已清仓')
    const note = container.querySelector('.mrow > .mrow-cleared-preview')!
    expect(note.textContent).toBe('计入今日预估 +16.75 · 净值日 09-11')
    expect(container.querySelector('.mrow-today')!.textContent).toBe('—')
  })

  it('金额隐藏时同步脱敏', () => {
    const { container } = render(
      <FundsMobileList sorted={[row({ code: 'C' })]} posMap={{ C: cleared }} mask
        onSelect={() => {}} onOpenAction={() => {}} />,
    )
    expect(container.querySelector('.mrow-cleared-preview')!.textContent).toBe('计入今日预估 •••• · 净值日 09-11')
    expect(container.innerHTML).not.toContain('16.75')
  })

  it('预览缺失时不补', () => {
    const { container } = renderList([row({ code: 'C' })], { C: { ...cleared, preview_daily_pnl: null } })
    expect(container.querySelector('.mrow-cleared-preview')).toBeNull()
  })
})

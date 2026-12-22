/** @vitest-environment jsdom */
// v1.12.16 D02:卡片视图清仓行在「卖出日收益 —」下补「计入今日预估 ±金额 · 净值日」,金额随隐藏脱敏。
import { cleanup, render } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import type { Position, ValuationFund } from '../api/types'
import FundCard from './FundCard'

afterEach(() => cleanup())

const fund = {
  code: 'C', name: '海外清仓', region: 'QDII', est_rate: 1.2, est_source: '拟合(海外)',
  effective_date: '2026-09-11', est_time: null, actual: null,
} as unknown as ValuationFund

const cleared = (o: Partial<Position> = {}): Position => ({
  code: 'C', name: '海外清仓', shares: 0, cost: 0, nav: 1, market_val: 0, total_cost: 0,
  pnl_rate: 0, weight_pct: 0, holding_days: 0, cleared_today: true,
  estimated_daily_pnl: null, official_daily_pnl: null,
  preview_kind: 'cleared', preview_daily_pnl: 16.75, preview_nav_date: '2026-09-11',
  ...o,
} as Position)

describe('FundCard 清仓行补充「计入今日预估」', () => {
  it('卖出日收益仍为「—」,下方写明计入今日预估的金额与净值日', () => {
    const { container } = render(<FundCard fund={fund} hasPosition position={cleared()} onOpenDetail={() => {}} />)
    const note = container.querySelector('.fc-cleared-preview')!
    expect(note.textContent).toBe('计入今日预估 +16.75 · 净值日 09-11')
    expect(note.getAttribute('title')).not.toContain('16.75')
    expect(container.querySelector('.fc-hold-grid')!.textContent).toContain('卖出日收益—')
  })

  it('金额隐藏时同步脱敏', () => {
    const { container } = render(<FundCard fund={fund} hasPosition position={cleared()} mask onOpenDetail={() => {}} />)
    expect(container.querySelector('.fc-cleared-preview')!.textContent).toBe('计入今日预估 •••• · 净值日 09-11')
    expect(container.innerHTML).not.toContain('16.75')
  })

  it('已有主值或预览缺失时不补', () => {
    const { container, rerender } = render(
      <FundCard fund={fund} hasPosition position={cleared({ estimated_daily_pnl: 8 })} onOpenDetail={() => {}} />,
    )
    expect(container.querySelector('.fc-cleared-preview')).toBeNull()
    rerender(<FundCard fund={fund} hasPosition position={cleared({ preview_daily_pnl: null })} onOpenDetail={() => {}} />)
    expect(container.querySelector('.fc-cleared-preview')).toBeNull()
  })
})

describe('FundCard 净值日常驻，更新时间另标', () => {
  const est = { ...fund, est_source: '盘中走势模型', effective_date: '2026-10-16', est_time: '2026-10-16 14:30:00' } as unknown as ValuationFund

  it('估值卡写所属净值日，更新时间同日只写时刻、跨日带日期', () => {
    const { container, rerender } = render(<FundCard fund={est} onOpenDetail={() => {}} />)
    expect(container.querySelector('.fc-est-date')!.textContent).toBe('· 净值日 10-16')
    expect(container.querySelector('.fc-est-time')!.textContent).toBe('更新 14:30')
    rerender(<FundCard fund={{ ...est, est_time: '2026-10-18 21:37:00' } as ValuationFund} onOpenDetail={() => {}} />)
    expect(container.querySelector('.fc-est-date')!.textContent).toBe('· 净值日 10-16')
    expect(container.querySelector('.fc-est-time')!.textContent).toBe('更新 10-18 21:37')
  })

  it('没有真实时间戳时只写净值日，不按区域收盘时分补「更新」', () => {
    const { container } = render(<FundCard fund={{ ...est, est_time: null, region: 'QDII' } as unknown as ValuationFund} onOpenDetail={() => {}} />)
    expect(container.querySelector('.fc-est-date')!.textContent).toBe('· 净值日 10-16')
    expect(container.querySelector('.fc-est-time')).toBeNull()
  })

  it('官方净值只写净值日，不标更新时间', () => {
    const { container } = render(<FundCard fund={{ ...est, est_source: '官方' } as ValuationFund} onOpenDetail={() => {}} />)
    expect(container.querySelector('.fc-est-date')!.textContent).toBe('· 净值日 10-16')
    expect(container.querySelector('.fc-est-time')).toBeNull()
  })

  it('最近确认的金额不叫「当日收益」，标题写状态与所属净值日', () => {
    const position = {
      code: 'C', name: '海外清仓', shares: 100, cost: 1, nav: 1, market_val: 1000, total_cost: 900, pnl_rate: 11.11,
      official_daily_pnl: null, estimated_daily_pnl: 48.65, estimated_daily_pnl_status: 'echo_official',
      estimated_daily_pnl_time: '2025-04-17',
    } as unknown as Position
    const { container } = render(<FundCard fund={est} hasPosition position={position} onOpenDetail={() => {}} />)
    const keys = Array.from(container.querySelectorAll('.fc-hcell .fc-hk')).map((el) => el.textContent)
    expect(keys).toContain('最近确认 04-17')
    expect(keys).not.toContain('当日收益')
  })
})

it('清仓行取待披露的更早净值日收益时，卡片写明净值日', () => {
  const { container } = render(<FundCard fund={fund} hasPosition position={cleared({
    preview_source: 'pending', estimated_daily_pnl: 16.75, estimated_daily_pnl_status: 'cleared_today', estimated_daily_pnl_time: '2026-09-11',
  })} onOpenDetail={() => {}} />)
  expect(container.querySelector('.fc-cleared-preview')!.textContent).toBe('净值日 09-11 · 待披露')
})

describe('FundCard 持有收益的颜色', () => {
  const held = (rate: number, total: number) => ({
    code: 'C', name: '样例', shares: 100, cost: 1, nav: 1, market_val: total, total_cost: total, pnl_rate: rate,
    official_daily_pnl: null, estimated_daily_pnl: null,
  } as unknown as Position)
  const cell = (rate: number, profitAmt: boolean, total = 1_000_000) => {
    const { container, unmount } = render(<FundCard fund={fund} hasPosition position={held(rate, total)} profitAmt={profitAmt} onOpenDetail={() => {}} />)
    const value = Array.from(container.querySelectorAll('.fc-hcell')).find((el) => el.textContent?.startsWith('持有收益'))!.querySelector('.fc-hv')!
    const seen = [value.textContent, value.className.replace('fc-hv ', '')]
    unmount()
    return seen
  }

  it.each([
    [-0.004, '0.00%', 'flat'], [0.004, '0.00%', 'flat'], [0, '0.00%', 'flat'],
    [-0.005, '-0.01%', 'down'], [0.005, '+0.01%', 'up'], [-1.2, '-1.20%', 'down'],
  ])('百分比模式按显示结果定方向：%s → %s %s', (rate, text, dir) => {
    expect(cell(rate, false)).toEqual([text, dir])
  })

  it('金额模式按金额自己的方向', () => {
    expect(cell(-0.004, true)).toEqual(['-40.00', 'down'])
    expect(cell(0.004, true)).toEqual(['+40.00', 'up'])
  })
})

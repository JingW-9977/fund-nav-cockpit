/** @vitest-environment jsdom */
// v1.6.21:TodayMovers(今日涨跌榜)组件单测 —— 排序 / Top N 截断 / 点击 / 休市过滤 / 空态隐藏。

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { Position } from '../../../api/types'
import TodayMovers from './TodayMovers'

beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(new Date('2026-09-05T17:00:00Z')) })
afterEach(() => { cleanup(); vi.useRealTimers() })

// 最小 Position fixture：只填 displayDailyPnl(official>estimated)+ 展示关心的字段。
function pos(code: string, name: string, official: number | null, estimated: number | null = null): Position {
  return {
    code, name, shares: '100', cost: '1', nav: '1', market_val: '100', total_cost: '100',
    pnl_rate: 0, est_rate: 0, holding_days: 1, is_today_real: true, pending: false, tags: null, weight_pct: 0,
    official_daily_pnl: official, estimated_daily_pnl: estimated,
    official_daily_pnl_date: '2026-09-06', estimated_daily_pnl_time: '2026-09-06 00:55',
  } as Position
}

describe('TodayMovers', () => {
  it('无行情时刻的实时/锁定估值按明确净值日入榜；不借目标日复活历史或不匹配状态', () => {
    vi.setSystemTime(new Date('2026-09-07T02:00:00Z'))
    const live = {
      ...pos('bond', '均值债基', null, 20), estimated_daily_pnl_time: null,
      estimated_daily_pnl_status: 'live_row', preview_kind: 'live', preview_nav_date: '2026-09-07',
    } as Position
    const positions = [
      live,
      { ...live, code: 'basket', name: '锁定穿透', estimated_daily_pnl: -10,
        estimated_daily_pnl_status: 'locked_intraday', preview_kind: 'locked' },
      { ...live, code: 'old-date', name: '历史净值日', preview_nav_date: '2026-09-04' },
      { ...live, code: 'old-time', name: '历史行情时刻', estimated_daily_pnl_time: '2026-09-04 15:00' },
      { ...live, code: 'no-date', name: '无日期', preview_nav_date: null },
      { ...live, code: 'mismatch', name: '状态不匹配', preview_kind: 'missing' },
      { ...live, code: 'echo', name: '历史回显', estimated_daily_pnl_status: 'echo_estimate' },
      { ...live, code: 'official', name: '官方缺日期', official_daily_pnl: 100, official_daily_pnl_date: null },
    ] as Position[]
    render(<TodayMovers positions={positions} onSelect={() => {}} />)
    expect(screen.getByText('均值债基')).toBeTruthy()
    expect(screen.getByText('锁定穿透')).toBeTruthy()
    for (const name of ['历史净值日', '历史行情时刻', '无日期', '状态不匹配', '历史回显', '官方缺日期']) {
      expect(screen.queryByText(name)).toBeNull()
    }
  })

  it('周日排除周五锁定、无日期、休市和已卖行；北京时间跨日仍接纳当天值', () => {
    const positions = [
      pos('now', '今日基金', 20),
      { ...pos('old', '周五锁定', null, 126), estimated_daily_pnl_status: 'locked_intraday', estimated_daily_pnl_time: '2026-09-04 16:14' },
      { ...pos('none', '未知日期', 50), official_daily_pnl_date: null },
      { ...pos('closed', '休市残留', null, 80), preview_kind: 'closed' },
      { ...pos('sold', '已卖基金', 100), cleared_today: true },
    ] as Position[]
    render(<TodayMovers positions={positions} onSelect={() => {}} />)
    expect(screen.getByText('今日行情盈亏榜（按金额）')).toBeTruthy()
    expect(screen.getByText('今日行情暂无亏损持仓')).toBeTruthy()
    expect(screen.getByText('今日基金')).toBeTruthy()
    for (const name of ['周五锁定', '未知日期', '休市残留', '已卖基金']) expect(screen.queryByText(name)).toBeNull()
  })
  it('v1.12.36 债基均值估算按今日净值日入榜', () => {
    vi.setSystemTime(new Date('2026-10-19T03:00:00Z'))
    const mean = {
      ...pos('630007', '华商稳健双利债券A', null, 1.37), estimated_daily_pnl_time: '2026-10-19',
      estimated_daily_pnl_status: 'mean_estimate', preview_kind: 'estimate', preview_nav_date: '2026-10-19',
    } as Position
    render(<TodayMovers positions={[mean, { ...mean, code: 'no-time', name: '无日期均值', estimated_daily_pnl_time: null }]} onSelect={() => {}} />)
    expect(screen.getByText('华商稳健双利债券A')).toBeTruthy()
    expect(screen.getByText('无日期均值')).toBeTruthy()
  })

  it('按今日 PnL 排序,领涨/领跌各取 Top N,点行触发 onSelect', () => {
    const onSelect = vi.fn()
    const positions = [pos('A', '基金A', 30), pos('B', '基金B', -50), pos('C', '基金C', 10), pos('D', '基金D', -5)]
    render(<TodayMovers positions={positions} onSelect={onSelect} topN={1} />)
    // 领涨 Top1 = A(+30),领跌 Top1 = B(-50);topN=1 → C/D 不出现
    expect(screen.getByText('基金A')).toBeTruthy()
    expect(screen.getByText('基金B')).toBeTruthy()
    expect(screen.queryByText('基金C')).toBeNull()
    expect(screen.queryByText('基金D')).toBeNull()
    fireEvent.click(screen.getByText('基金A'))
    expect(onSelect).toHaveBeenCalledWith('A')
  })

  it('v1.9.4 #1:echo 行(海外回显历史/待确认日)不进今日榜', () => {
    const echoPos = {
      ...pos('E', '回显基金', null, 888),
      estimated_daily_pnl_status: 'echo_official',
    } as Position
    render(<TodayMovers positions={[pos('A', '基金A', 20), echoPos]} onSelect={() => {}} />)
    expect(screen.getByText('基金A')).toBeTruthy()
    expect(screen.queryByText('回显基金')).toBeNull()
  })

  it('休市基金(displayDailyPnl=null)被过滤,不混入榜单', () => {
    render(<TodayMovers positions={[pos('A', '基金A', 20), pos('B', '休市基金', null, null)]} onSelect={() => {}} />)
    expect(screen.getByText('基金A')).toBeTruthy()
    expect(screen.queryByText('休市基金')).toBeNull()
  })

  it('全无今日估值(休市/盘前/等净值公布)→ 整块隐藏返回 null', () => {
    const { container } = render(<TodayMovers positions={[pos('A', '基金A', null, null)]} onSelect={() => {}} />)
    expect(container.firstChild).toBeNull()
  })
})

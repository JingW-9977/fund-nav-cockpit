/** @vitest-environment jsdom */
// v1.6.40 #3:整卡可点打开详情(stretched-link overlay 按钮 .fc-cardlink,accessible name「{名称} 详情」);
//   删原右上「详情」+ 底部「走势/重仓」按钮 —— 走势/重仓改由详情抽屉内 tab 切换。
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { Position } from '../../api/types'
import type { FundsRow } from './types'
import FundsGrid from './FundsGrid'

function row(code: string, name: string): FundsRow {
  return {
    code, name, est_rate: 0.5, est_nav: 1.5, est_source: '实时拟合', confidence: 'high',
    region: 'A', effective_date: '20260527', est_rate_low: 0.1, est_rate_high: 0.9,
    est_time: null, anomaly: false, confidence_reason: null,
  } as unknown as FundsRow
}

describe('FundsGrid 整卡点击打开详情(#3)', () => {
  afterEach(cleanup)
  it('官方卡片区分模型成熟度与展示来源，不再并排显示含糊的不适用', () => {
    render(<FundsGrid sorted={[{ ...row('001', '基金A'), est_source: '官方', model_confidence: null, adapt_status: 'verifying' }]}
      posMap={{}} watchMeta={{}} mask={false} profitAmt={false} onSelect={() => {}} />)
    expect(screen.getByText('模型验证')).toBeTruthy()
    expect(screen.getByText('官方净值')).toBeTruthy()
    expect(screen.queryByText('不适用')).toBeNull()
    // 卡片常驻所属净值日；官方净值没有估值更新时间。
    expect(screen.getByText('· 净值日 05-27')).toBeTruthy()
  })
  const rows = [row('001', '基金A'), row('002', '基金B')]
  const renderGrid = () => {
    const onSelect = vi.fn()
    render(
      <FundsGrid
        sorted={rows} posMap={{}} watchMeta={{}} mask={false} profitAmt={false}
        onSelect={onSelect}
      />,
    )
    return { onSelect }
  }

  it('整卡(.fc-cardlink,name=「{名称} 详情」)点击 → onSelect 对应基金', () => {
    const { onSelect } = renderGrid()
    fireEvent.click(screen.getByRole('button', { name: '基金A 详情' }))
    expect(onSelect).toHaveBeenCalledTimes(1)
    expect(onSelect.mock.calls[0][0].code).toBe('001')
    fireEvent.click(screen.getByRole('button', { name: '基金B 详情' }))
    expect(onSelect.mock.calls[1][0].code).toBe('002')
  })

  it('整卡入口保留 accessible name「{名称} 详情」(e2e/单测靠此定位,不可改名)', () => {
    renderGrid()
    expect(screen.getByRole('button', { name: '基金A 详情' })).toBeTruthy()
  })

  it('删底部「走势」「重仓」按钮(改由抽屉内 tab 切换)', () => {
    renderGrid()
    expect(screen.queryByRole('button', { name: '基金A 业绩走势' })).toBeNull()
    expect(screen.queryByRole('button', { name: '基金A 前十重仓' })).toBeNull()
    expect(screen.queryByText('走势')).toBeNull()
    expect(screen.queryByText('重仓')).toBeNull()
  })

  it('卡片不再有内联展开(无「走势 ▾」「收起 ▴」)', () => {
    renderGrid()
    expect(screen.queryByText('走势 ▾')).toBeNull()
    expect(screen.queryByText('收起 ▴')).toBeNull()
  })
})

// #12:当日收益/误差标签可点 —— 传 onOpenDailyPnl 时 确认/预估 标签渲染为 <button> 进抽屉
//   「我的收益」tab(对齐桌面表格 / 移动列表);不传时降级为纯展示 span。
describe('FundsGrid 当日收益标签可点(#12)', () => {
  afterEach(cleanup)
  // 持仓 + 官方当日收益 → 卡片渲染 [确认] 标签
  const pos = (code: string): Position => ({
    code, name: '基金A', shares: 1000, cost: 1, nav: 1.1, market_val: 1100,
    total_cost: 1000, pnl_rate: 0.1, est_rate: 0, holding_days: 30,
    is_today_real: true, pending: false, tags: null, weight_pct: 10,
    official_daily_pnl: 50, official_daily_pnl_date: '2026-05-28',
  } as Position)
  const rows = [row('001', '基金A')]

  it('传 onOpenDailyPnl:确认标签是 <button>,点击回调对应基金(且不冒泡触发整卡详情)', () => {
    const onOpenDailyPnl = vi.fn()
    const onSelect = vi.fn()
    render(
      <FundsGrid
        sorted={rows} posMap={{ '001': pos('001') }} watchMeta={{}} mask={false} profitAmt={false}
        onSelect={onSelect} onOpenDailyPnl={onOpenDailyPnl}
      />,
    )
    const btn = screen.getByRole('button', { name: '确认' })
    fireEvent.click(btn)
    expect(onOpenDailyPnl).toHaveBeenCalledTimes(1)
    expect(onOpenDailyPnl.mock.calls[0][0].code).toBe('001')
    // PnL 标签 stopPropagation —— 点它不应连带触发整卡详情(overlay 是兄弟节点,且 z-index 抬升)
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('不传 onOpenDailyPnl:确认标签降级为纯展示(无 button 角色)', () => {
    render(
      <FundsGrid
        sorted={rows} posMap={{ '001': pos('001') }} watchMeta={{}} mask={false} profitAmt={false}
        onSelect={vi.fn()}
      />,
    )
    expect(screen.queryByRole('button', { name: '确认' })).toBeNull()
    expect(screen.getByText('确认')).toBeTruthy()
  })

  it('cleared_today 卡片显示清仓语义，不再伪装成正常持仓三联', () => {
    const cleared = { ...pos('001'), shares: 0, market_val: 0, total_cost: 0, cleared_today: true }
    render(
      <FundsGrid
        sorted={rows} posMap={{ '001': cleared }} watchMeta={{}} mask={false} profitAmt={false}
        onSelect={vi.fn()}
      />,
    )
    expect(screen.getByText('今日已卖')).toBeTruthy()
    expect(screen.getByText('今日已清仓')).toBeTruthy()
    expect(screen.getByText('卖出日收益')).toBeTruthy()
    expect(screen.queryByText('持仓金额')).toBeNull()
    expect(screen.queryByText('持有收益')).toBeNull()
    expect(screen.getByText('今日已卖').getAttribute('title')).toBe('今日已清仓 — 卖出当日的净值浮动收益，非持仓贡献')
  })

  it('v1.12.14:当天无估值也无官净的清仓卡片同样挂「今日已卖」，卖出日收益显示「—」并说明待公布', () => {
    const cleared = {
      ...pos('001'), shares: 0, market_val: 0, total_cost: 0, cleared_today: true, est_rate: null,
      official_daily_pnl: null, official_daily_pnl_date: null, estimated_daily_pnl: null,
      estimated_daily_pnl_status: 'cleared_today', official_daily_pnl_status: 'missing',
      preview_daily_pnl: null, preview_kind: 'cleared', data_status: 'cleared_today',
    } as unknown as Position
    render(
      <FundsGrid
        sorted={rows} posMap={{ '001': cleared }} watchMeta={{}} mask={false} profitAmt={false}
        onSelect={vi.fn()}
      />,
    )
    const chip = screen.getByText('今日已卖')
    expect(chip.getAttribute('title')).toBe('今日已清仓 — 卖出当日收益待今日估值或官方净值公布')
    expect(screen.getByText('卖出日收益').parentElement?.textContent).toContain('—')
  })
})

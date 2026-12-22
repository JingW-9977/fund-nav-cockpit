/** @vitest-environment jsdom */
// v1.6.39:FundsSummaryBar 「+ 赎回中市值 ¥XXX(N 笔)」副标签
// 仅 pending_market > 0 && pending_count > 0 时显示,补 v1.6.37 sell 立扣 shares 后
// 用户跟养基宝/招商证券对账的体感缺口(基金公司 T+2 才正式扣减,养基宝口径仍在持有市值)。

import { useState, type ComponentProps, type ReactNode } from 'react'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import FundsSummaryBar from './FundsSummaryBar'
import type { PortfolioSummary, Position } from '../../api/types'
import type { FundsRow } from './types'

// 收益图有独立契约测试；这里用轻量壳保留 FundsSummaryBar 传入的数据状态，
// 避免异步取数干扰摘要行为定位。
vi.mock('./summary/PortfolioReturnsChart', () => ({
  default: function PortfolioReturnsChartStub({
    dataStatus,
    detailSummary,
    overviewSummary,
    overviewNote,
    totalMarket,
    totalMarketTitle,
    totalMarketNote,
  }: {
    dataStatus?: { label: string; detail: string; freshness: string }
    detailSummary?: ReactNode
    overviewSummary?: ReactNode
    overviewNote?: ReactNode
    totalMarket?: string
    totalMarketTitle?: string
    totalMarketNote?: ReactNode
  }) {
    const [open, setOpen] = useState(false)
    return (
      <div data-testid="returns-chart-stub">
        <div data-testid="returns-overview-stub">
          <span title={totalMarketTitle} data-testid="total-market-label">总资产</span><strong data-testid="total-market">{totalMarket}</strong>
          {totalMarketNote}
          {overviewSummary}
          {overviewNote}
          <span>近30日收益</span><span>含预估</span>
          <svg role="img" aria-label="近30日收益简线图" />
          <button type="button" onClick={() => setOpen(true)}>收益明细</button>
        </div>
        {open ? (
          <div data-testid="returns-detail-stub">
            {detailSummary}
            {dataStatus ? <span data-testid="data-status-stub" title={dataStatus.detail}>{dataStatus.label}</span> : null}
          </div>
        ) : null}
      </div>
    )
  },
}))

afterEach(() => cleanup())

function baseSummary(overrides: Partial<PortfolioSummary> = {}): PortfolioSummary {
  return {
    total_market: '72000.50',
    total_cost: '60000.00',
    total_rate: 20.00,
    estimated_daily_pnl: 100,
    estimated_daily_pnl_pct: 0.14,
    official_daily_pnl: null,
    official_daily_pnl_pct: null,
    daily_pnl_error: null,
    daily_pnl_error_pct: null,
    daily_pnl_official_count: 0,
    daily_pnl_estimated_count: 40,
    daily_pnl_missing_count: 0,
    daily_pnl_error_matched_count: 0,
    // 后端 summary 恒带 preview 契约(api_service.get_portfolio_payload 全键投影)
    preview_daily_pnl: 100,
    preview_daily_pnl_pct: 0.14,
    preview_official_count: 0,
    preview_live_count: 40,
    preview_locked_count: 0,
    preview_pending_count: 0,
    preview_closed_count: 0,
    preview_missing_count: 0,
    booked_daily_pnl: null,
    booked_date: null,
    ...overrides,
  }
}

function setup(summary: PortfolioSummary, overrides: Partial<ComponentProps<typeof FundsSummaryBar>> = {}) {
  return render(
    <FundsSummaryBar
      summary={summary}
      rows={[]}
      posMap={{}}
      mask={false}
      profitAmt={false}
      cached={false}
      elapsedMs={null}
      lastFetched={null}
      {...overrides}
    />,
  )
}

describe('FundsSummaryBar 数据状态', () => {
  it('收益明细只读显示持仓数据状态与刷新时间，不再提供诊断入口(v1.12.60)', () => {
    setup(baseSummary())
    openSummaryDetails()
    const status = screen.getByTestId('data-status-stub')
    expect(status.textContent).toBe('全账户持仓数据状态 · 正常')
    expect(status.getAttribute('title')).toBe('全账户持仓数据状态 · 全部正常')
    expect(screen.queryByRole('button', { name: /数据状态/ })).toBeNull()
  })
})

function openSummaryDetails() {
  fireEvent.click(screen.getByRole('button', { name: '收益明细' }))
  return screen.getByTestId('returns-detail-stub')
}

describe('FundsSummaryBar pending 赎回中市值副标签 (v1.6.39)', () => {
  it('pending_market > 0 + pending_count > 0 → 显示副标签 + 金额 + 笔数', () => {
    setup(baseSummary({ pending_market: '416.75', pending_count: 3 }))
    expect(screen.queryByTestId('asset-pending')).toBeNull()
    openSummaryDetails()
    const chip = screen.getByTestId('asset-pending')
    expect(chip).toBeTruthy()
    expect(chip.textContent).toMatch(/\+ 赎回中市值/)
    expect(chip.textContent).toMatch(/416/)
    expect(chip.textContent).toMatch(/3 笔/)
    // title hover 提示完整账户视图(主市值 + 赎回中市值 = 账户总额)
    expect(chip.getAttribute('title')).toMatch(/账户总额/)
    expect(chip.getAttribute('title')).toMatch(/养基宝.*招商证券口径/)
  })

  it('pending_market 缺失 / 为空 → 不显示副标签', () => {
    setup(baseSummary())  // 无 pending_market 字段
    openSummaryDetails()
    expect(screen.queryByTestId('asset-pending')).toBeNull()
  })

  it('pending_market = 0 → 不显示(无 pending 的用户不打扰)', () => {
    setup(baseSummary({ pending_market: '0', pending_count: 0 }))
    openSummaryDetails()
    expect(screen.queryByTestId('asset-pending')).toBeNull()
  })

  it('pending_count = 0(异常状态:金额 > 0 但笔数 = 0)→ 不显示(防御性)', () => {
    setup(baseSummary({ pending_market: '100', pending_count: 0 }))
    openSummaryDetails()
    expect(screen.queryByTestId('asset-pending')).toBeNull()
  })

  it('mask=true:金额脱敏,但仍显示「+ 赎回中市值 ⏳(N 笔)」结构', () => {
    const summary = baseSummary({ pending_market: '416.75', pending_count: 3 })
    render(
      <FundsSummaryBar
        summary={summary}
        rows={[]} posMap={{}}
        mask={true} profitAmt={false}
        cached={false} elapsedMs={null} lastFetched={null}
        />,
    )
    openSummaryDetails()
    const chip = screen.getByTestId('asset-pending')
    expect(chip.textContent).toMatch(/••••/)  // 脱敏掩码
    expect(chip.textContent).not.toMatch(/416/)
    expect(chip.textContent).toMatch(/3 笔/)  // 笔数不脱敏
  })

  // v1.6.39-C2 codex P1 fold:mask=true 时 title 里的金额也要脱敏,
  //   原版 chip 主体脱敏但 title 仍泄露主市值 / 赎回中市值 / 账户总额三个精确金额,
  //   用户 hover 即破坏 mask 模式(竞品上诉:"金额脱敏防偷看,hover 一下又看到了")。
  it('mask=true:title 里的主市值/赎回中市值/账户总额都脱敏(防 hover 泄露)', () => {
    const summary = baseSummary({ total_market: '72000.50', pending_market: '416.75', pending_count: 3 })
    render(
      <FundsSummaryBar
        summary={summary}
        rows={[]} posMap={{}}
        mask={true} profitAmt={false}
        cached={false} elapsedMs={null} lastFetched={null}
        />,
    )
    openSummaryDetails()
    const chip = screen.getByTestId('asset-pending')
    const title = chip.getAttribute('title') ?? ''
    // 三个精确金额都不该出现在 title 里(mask 后应该是 ••••)
    expect(title).not.toMatch(/72,000/)
    expect(title).not.toMatch(/416/)
    expect(title).not.toMatch(/72,417/)
    // title 结构保留:笔数、对账注解都不脱敏
    expect(title).toMatch(/3 笔/)
    expect(title).toMatch(/账户总额/)
    expect(title).toMatch(/养基宝/)
  })

  it('账户总额 = total_market + pending_market(算术正确,塞 title 给用户对账)', () => {
    setup(baseSummary({ total_market: '72000.50', pending_market: '416.75', pending_count: 3 }))
    openSummaryDetails()
    const chip = screen.getByTestId('asset-pending')
    const title = chip.getAttribute('title') ?? ''
    expect(title).toMatch(/账户总额/)
    expect(title).toMatch(/72,417/)  // 72,000.50 + 416.75 ≈ 72,417.25
  })
})

// v1.8.5:「+ 申购在途 ¥XXX(N 笔)」副标签(对称赎回中市值)。仅 pending_buy_market>0 && count>0 显示。
describe('FundsSummaryBar pending 申购在途副标签 (v1.8.5)', () => {
  it('无需打开明细即可看见在途金额、笔数及未计入总资产的说明', () => {
    setup(baseSummary({ pending_buy_market: '400.00', pending_buy_count: 3 }))
    const hint = screen.getByTestId('asset-pending-summary')
    expect(hint.textContent).toContain('申购在途 400.00（3 笔）')
    expect(hint.title).toContain('未计入上方总资产')
    expect(screen.queryByTestId('returns-detail-stub')).toBeNull()
  })
  it('pending_buy_market > 0 + count > 0 → 显示副标签 + 金额 + 笔数', () => {
    setup(baseSummary({ pending_buy_market: '2000.00', pending_buy_count: 2 }))
    expect(screen.queryByTestId('asset-pending-buy')).toBeNull()
    openSummaryDetails()
    const chip = screen.getByTestId('asset-pending-buy')
    expect(chip.textContent).toMatch(/\+ 申购在途/)
    expect(chip.textContent).toMatch(/2,000/)
    expect(chip.textContent).toMatch(/2 笔/)
    expect(chip.getAttribute('title')).toMatch(/待结算申购/)
  })

  it('缺失 / 为空 → 不显示', () => {
    setup(baseSummary())
    openSummaryDetails()
    expect(screen.queryByTestId('asset-pending-buy')).toBeNull()
  })

  it('pending_buy_market = 0 → 不显示', () => {
    setup(baseSummary({ pending_buy_market: '0', pending_buy_count: 0 }))
    openSummaryDetails()
    expect(screen.queryByTestId('asset-pending-buy')).toBeNull()
  })

  it('count = 0(金额>0 但笔数=0)→ 不显示(防御性)', () => {
    setup(baseSummary({ pending_buy_market: '100', pending_buy_count: 0 }))
    openSummaryDetails()
    expect(screen.queryByTestId('asset-pending-buy')).toBeNull()
  })

  it('mask=true:金额脱敏但保留「+ 申购在途 ⏳(N 笔)」结构', () => {
    const summary = baseSummary({ pending_buy_market: '2000.00', pending_buy_count: 2 })
    render(
      <FundsSummaryBar
        summary={summary}
        rows={[]} posMap={{}}
        mask={true} profitAmt={false}
        cached={false} elapsedMs={null} lastFetched={null}
        />,
    )
    openSummaryDetails()
    const chip = screen.getByTestId('asset-pending-buy')
    expect(chip.textContent).toMatch(/••••/)
    expect(chip.textContent).not.toMatch(/2,000/)
    expect(chip.textContent).toMatch(/2 笔/)
    // title 金额也脱敏(防 hover 泄露)
    expect(chip.getAttribute('title') ?? '').not.toMatch(/2,000/)
  })

  it('赎回中市值 + 申购在途 可同时显示(两 chip 并存)', () => {
    setup(baseSummary({ pending_market: '416.75', pending_count: 3, pending_buy_market: '2000.00', pending_buy_count: 2 }))
    openSummaryDetails()
    expect(screen.getByTestId('asset-pending')).toBeTruthy()
    expect(screen.getByTestId('asset-pending-buy')).toBeTruthy()
  })
})

describe('FundsSummaryBar 首页收益概览', () => {
  it('首页同时展示今日焦点、官方资产/持有收益、简线图与日历入口', () => {
    setup(baseSummary({
      estimated_daily_pnl: 702.31,
      official_daily_pnl: 1203.193709,
      actual_daily_pnl: 564.52,
      daily_pnl_official_count: 16,
      daily_pnl_estimated_count: 7,
      daily_pnl_missing_count: 0,
      preview_daily_pnl: 702.31,
    }))

    const overview = screen.getByTestId('returns-overview-stub')
    expect(overview.textContent).toContain('总资产')
    expect(overview.textContent).toContain('72,000.50')
    expect(overview.textContent).toContain('近30日收益')
    expect(overview.textContent).toContain('含预估')
    expect(screen.getByRole('img', { name: '近30日收益简线图' })).toBeTruthy()
    expect(screen.getByRole('button', { name: '收益明细' })).toBeTruthy()
    expect(screen.queryByText('今日估算收益')).toBeNull()
    expect(screen.getByText('今日预估')).toBeTruthy()
    expect(screen.getByTestId('today-focus').textContent).toContain('+702.31')
    expect(document.querySelector('.official-holding-summary .returns-overview-label')?.textContent).toBe('持有收益（官方）')
    expect(screen.queryByRole('button', { name: '月度收益' })).toBeNull()
    expect(screen.queryByText(/数据状态/)).toBeNull()
    expect(screen.queryByText(/已确认收益/)).toBeNull()
    expect(screen.queryByText(/待确认影响/)).toBeNull()
  })

  it('首页与明细持有收益金额均与官方 total_rate 同源', () => {
    renderBar({ summary: baseSummary(), profitAmt: true })
    expect(document.querySelector('.official-holding-summary .returns-overview-label')?.textContent).toBe('持有收益（官方）')
    expect(screen.getByText('+12,000.00')).toBeTruthy()
    const details = openSummaryDetails()
    expect(within(details).getByText('全账户持有收益金额（官方）')).toBeTruthy()
    expect(within(details).getByText('+12,000.00')).toBeTruthy()
    expect(screen.queryByText(/估值后约/)).toBeNull()
    expect(screen.queryByText('+12,000.50')).toBeNull()
  })

  it('首页和明细都保留持有收益的官方净值日期说明', () => {
    renderBar({
      summary: baseSummary(),
      posMap: {
        '000001': {
          code: '000001', name: '测试基金', official_nav_date: '2026-07-21',
        } as Position,
      },
    })
    expect(screen.queryByText(/净值 07-21/)).toBeNull()
    expect(screen.getByText('总资产').getAttribute('title')).toContain('官方净值日 07-21')
    // v1.12.40:去掉常显的「官方净值」小字，口径与日期只在悬停里
    expect(screen.queryByText('官方净值')).toBeNull()
    expect(document.querySelector('.official-holding-summary')?.getAttribute('title')).toContain('官方净值日 07-21')
    const details = openSummaryDetails()
    expect(within(details).getByText('全账户持有收益率（官方）').closest('.asset-kv')?.getAttribute('title')).toContain('官方净值日 07-21')
  })
})

function renderBar(over: Partial<ComponentProps<typeof FundsSummaryBar>> = {}) {
  return render(
    <FundsSummaryBar
      summary={baseSummary()}
      rows={[]} posMap={{}}
      mask={false} profitAmt={false}
      cached={false} elapsedMs={null} lastFetched={null}
      {...over}
    />,
  )
}

describe('FundsSummaryBar 首页信号收敛', () => {
  it('统一「数据状态」：低可信/两端缺算需留意，官方滞后算待更新，verifying 不计', () => {
    const rows = [
      { code: 'A', adapt_status: 'verifying', model_confidence: 'low' },
      { code: 'B', adapt_status: 'low_confidence', model_confidence: 'low' },
      { code: 'C' },
      { code: 'D' },
    ] as unknown as FundsRow[]
    const posMap: Record<string, Position> = {
      A: { code: 'A' } as Position,
      B: { code: 'B' } as Position,
      C: { code: 'C', estimated_daily_pnl_status: 'missing', official_daily_pnl_status: 'missing', data_status: 'missing' } as Position,
      D: { code: 'D', official_daily_pnl_status: 'stale' } as Position,
    }
    renderBar({ rows, posMap })
    expect(screen.queryByRole('button', { name: /数据状态/ })).toBeNull()
    openSummaryDetails()
    expect(screen.getByTestId('data-status-stub').textContent).toBe('全账户持仓数据状态 · 待更新1 · 留意2')
    expect(screen.queryByText(/数据风险/)).toBeNull()
  })

  it('留意与待更新部分重叠时列出交集，已清仓和自选不计入', () => {
    const rows = ['990001', '990002', '990003', '990004', '990005'].map((code) => ({
      code, model_confidence: code === '990003' ? 'high' : 'low',
    })) as FundsRow[]
    const posMap = {
      '990001': { official_daily_pnl_status: 'stale' },
      '990002': { official_daily_pnl_status: 'confirmed_today' },
      '990003': { official_daily_pnl_status: 'stale' },
      '990004': { official_daily_pnl_status: 'stale', cleared_today: true },
    } as unknown as Record<string, Position>
    renderBar({ rows, posMap })
    const status = within(openSummaryDetails()).getByTestId('data-status-stub')
    expect(status.textContent).toBe('全账户持仓数据状态 · 待更新2 · 低可信2 · 重合1')
    expect(status.title).toContain('有状态的 3 只')
  })

  it('数据全正常仍显示单一状态', () => {
    renderBar()
    openSummaryDetails()
    expect(screen.getByTestId('data-status-stub').textContent).toBe('全账户持仓数据状态 · 正常')
  })
})

describe('FundsSummaryBar 统一收益入口', () => {
  it('汇总首页只提供收益明细入口', () => {
    setup(baseSummary())
    expect(screen.queryByRole('button', { name: '月度收益' })).toBeNull()
    expect(openSummaryDetails()).toBeTruthy()
  })
})

describe('compact 一行条(v1.9.4 M6 移动首屏减法)', () => {
  it.each([false, true])('在途资金进入精简条的辅助描述且遵循遮罩(mask=%s)', (mask) => {
    renderBar({ compact: true, mask,
      summary: baseSummary({ pending_buy_market: '400', pending_buy_count: 3, pending_market: '416.75', pending_count: 2 }),
    })
    const description = mask
      ? /申购在途 ••••（3 笔）.*赎回中市值 ••••（2 笔）/
      : /申购在途 400.00（3 笔）.*赎回中市值 416.75（2 笔）/
    expect(screen.getByRole('button', { name: '资产摘要(精简),点击进入汇总', description })).toBeTruthy()
    const hint = screen.getByTestId('asset-pending-summary')
    expect(hint.title).toContain('汇总页的收益明细')
    if (mask) expect(hint.textContent).not.toMatch(/400|416/)
  })

  function setupCompact(onTap: () => void) {
    return render(
      <FundsSummaryBar
        summary={baseSummary()} rows={[]} posMap={{}}
        compact onCompactTap={onTap}
          mask={false} profitAmt={false}
        cached={false} elapsedMs={null} lastFetched={new Date('2026-07-21T22:49:23+08:00')}
      />,
    )
  }

  it('渲染总资产 + 今日收益,不渲染完整卡的诊断面板/月度收益/持有收益', () => {
    const { container, queryByText, getByText } = setupCompact(() => {})
    expect(container.querySelector('.asset-bar-compact')).not.toBeNull()
    expect(getByText('总资产')).toBeTruthy()
    expect(getByText('72,000.50')).toBeTruthy()
    expect(getByText('今日预估')).toBeTruthy()   // 与汇总页头条同一派生
    expect(getByText('+100.00')).toBeTruthy()
    expect(queryByText(/诊断面板/)).toBeNull()
    expect(queryByText('月度收益')).toBeNull()
    expect(queryByText('持有收益')).toBeNull()
    expect(getByText('实时 22:49:23')).toBeTruthy()
    expect(queryByText('数据正常')).toBeNull()
  })

  it('移动精简条复用数据状态口径，不再显示笼统风险数', () => {
    const rows = [
      { code: 'LOW', adapt_status: 'low_confidence', model_confidence: 'low' },
      { code: 'WAIT' },
    ] as unknown as FundsRow[]
    const posMap = {
      LOW: { code: 'LOW' },
      WAIT: { code: 'WAIT', official_daily_pnl_status: 'stale' },
    } as unknown as Record<string, Position>
    const { queryByText, getByText } = render(
      <FundsSummaryBar
        summary={baseSummary()} rows={rows} posMap={posMap}
        compact onCompactTap={() => {}}
        mask={false} profitAmt={false}
        cached={false} elapsedMs={null} lastFetched={null}
        />,
    )
    expect(getByText('低可信1').classList.contains('asset-attention')).toBe(true)
    expect(getByText('待更新1').classList.contains('asset-attention')).toBe(false)
    expect(getByText('全账户持仓')).toBeTruthy()
    expect(queryByText(/数据风险/)).toBeNull()
  })

  it('compact 与头条同源:今晚入账后显示「今日收益(入账)」;无预估值显示 --', () => {
    const rows = [{ code: 'A' }] as unknown as FundsRow[]
    const posMap = { A: { code: 'A', estimated_daily_pnl: 999, estimated_daily_pnl_status: 'echo_official' } } as unknown as Record<string, Position>
    const booked = baseSummary({ preview_daily_pnl: 50, booked_daily_pnl: -12.5, booked_date: '2026-07-23', booked_count: 3 })
    const renderCompact = () => render(
      <FundsSummaryBar
        summary={booked}
        rows={rows} posMap={posMap}
        compact onCompactTap={() => {}}
        mask={false} profitAmt={false}
        cached={false} elapsedMs={null} lastFetched={null}
        />,
    )
    vi.useFakeTimers({ toFake: ['Date'] })
    try {
      // v1.12.45:同一份今日入账,北京 19:30 前(含收盘后的下午)仍是今日预估,19:30 起才切入账(与头条同一开关)。
      vi.setSystemTime(new Date('2026-07-23T15:09:00+08:00'))
      const r0 = renderCompact()
      expect(r0.getByText('今日预估')).toBeTruthy()
      expect(r0.getByText('+50.00')).toBeTruthy()
      cleanup()
      vi.setSystemTime(new Date('2026-07-23T20:00:00+08:00'))
      const r1 = renderCompact()
      expect(r1.getByText('今日收益(入账)')).toBeTruthy()
      expect(r1.getByText('-12.50')).toBeTruthy()
      cleanup()
    } finally {
      vi.useRealTimers()
    }
    const r2 = render(
      <FundsSummaryBar
        summary={baseSummary({ preview_daily_pnl: null })} rows={rows} posMap={posMap}
        compact onCompactTap={() => {}}
        mask={false} profitAmt={false}
        cached={false} elapsedMs={null} lastFetched={null}
        />,
    )
    expect(r2.getByText('今日预估')).toBeTruthy()
    expect(r2.getByText('--')).toBeTruthy()       // 行级 echo 值不再被拿来自算
  })

  it('v1.9.15:compact 直读组合 preview 主数，不回退行级旧口径', () => {
    render(
      <FundsSummaryBar
        summary={baseSummary({
          preview_daily_pnl: 303.56,
          preview_holding_pnl: 280,
          preview_sell_pnl: 23.56,
          preview_missing_count: 0,
          booked_daily_pnl: 5388.26,
          booked_date: '2026-07-21',
        })}
        rows={[]} posMap={{}} compact onCompactTap={() => {}}
        mask={false} profitAmt={false}
        cached={false} elapsedMs={null} lastFetched={null}
        />,
    )
    expect(screen.getByText('今日预估')).toBeTruthy()
    expect(screen.getByText('+303.56')).toBeTruthy()
    expect(screen.queryByText(/\u6700\u65b0\u5165\u8d26/)).toBeNull()
  })

  it('整条点击触发 onCompactTap(跳汇总)', () => {
    const onTap = vi.fn()
    const { container } = setupCompact(onTap)
    fireEvent.click(container.querySelector('.asset-bar-compact')!)
    expect(onTap).toHaveBeenCalled()
  })
})

describe('v1.12.16 尚无官方净值的持仓(后端汇总只合计持仓行)', () => {
  const heldPos = (code: string): Position => ({
    code, name: code, shares: 100, cost: 1, nav: 1.1, market_val: 110, total_cost: 100,
    pnl_rate: 10, weight_pct: 50, holding_days: 30,
  } as Position)
  const meta = (hasPosition: boolean) => ({ has_position: hasPosition, desc: '', tags: [], group: '', dca: null })

  it('总资产与持有收益标「部分确认」,说明尚无官方净值的只数', () => {
    setup(baseSummary(), { posMap: { A: heldPos('A') }, watchMeta: { A: meta(true), N: meta(true), W: meta(false) } })
    const overview = screen.getByTestId('returns-overview-stub')
    const tags = within(overview).getAllByText('部分确认')
    expect(tags.length).toBe(2)
    expect(tags[0].getAttribute('title')).toContain('1 只持仓尚无官方净值')
    expect(tags[1].getAttribute('title')).toContain('1 只持仓暂无可用持有收益')
    const detail = openSummaryDetails()
    const status = within(detail).getByTestId('data-status-stub')
    expect(status.textContent).toContain('未计价1只')
    expect(status.title).toContain('其中 1 只尚无官方净值')
    expect(status.title).not.toContain('另有')
    expect(within(detail).getByText('部分确认')).toBeTruthy()
  })

  it('紧凑条总资产同样标「部分确认」', () => {
    const { container } = setup(baseSummary(), {
      compact: true, posMap: { A: heldPos('A') }, watchMeta: { A: meta(true), N: meta(true) },
    })
    const value = container.querySelector('.asset-val-sm')!
    expect(value.querySelector('.asset-partial')?.textContent).toBe('部分确认')
  })

  it('持仓都没有持仓行 → 总资产显示「—」(金额隐藏时也不打码)', () => {
    setup(baseSummary({ total_market: 0, total_cost: 0, total_rate: null }), {
      mask: true, posMap: {}, watchMeta: { N: meta(true) },
    })
    expect(screen.getByTestId('total-market').textContent).toBe('—')
    expect(screen.getByTestId('total-market-label').getAttribute('title')).toContain('暂无法计算总资产')
    expect(screen.queryByText('部分确认')).toBeNull()
  })

  it('全部有持仓行且可算 → 不标；页面更新中(无 summary)也不标', () => {
    setup(baseSummary(), { posMap: { A: heldPos('A') }, watchMeta: { A: meta(true) } })
    expect(screen.queryByText('部分确认')).toBeNull()
    cleanup()
    setup({ total_market: null, total_cost: null, total_rate: null }, {
      pending: true, posMap: {}, watchMeta: { N: meta(true) },
    })
    expect(screen.queryByText('部分确认')).toBeNull()
  })
})

describe('v1.15.3 待处理(结算失败)在途单列', () => {
  it('有笔数就显示待处理金额与笔数，不混进申购在途 / 赎回中市值', () => {
    setup(baseSummary({ failed_pending_count: 2, failed_pending_market: '500.00', pending_buy_market: '400.00', pending_buy_count: 3 }))
    const failed = screen.getByTestId('asset-failed-pending')
    expect(failed.textContent).toBe('另有待处理 500.00（2 笔）')
    expect(screen.getByTestId('asset-pending-summary').textContent).toContain('另有申购在途 400.00（3 笔）')
  })

  it('金额算不出时只报笔数；没有待处理时不显示', () => {
    setup(baseSummary({ failed_pending_count: 1, failed_pending_market: '0' }))
    expect(screen.getByTestId('asset-failed-pending').textContent).toBe('另有待处理 1 笔')
    cleanup()
    setup(baseSummary({ failed_pending_count: 0 }))
    expect(screen.queryByTestId('asset-failed-pending')).toBeNull()
  })
})

it('即使没有可合计的持有收益，也在首页和明细标出分红待核对', () => {
  renderBar({ summary: baseSummary({ total_rate: null, holding_pnl_count: 0 }),
    posMap: { '968998': { code: '968998', pnl_method: 'unavailable', official_nav_date: '2026-07-21' } as Position } })
  expect(screen.getByText('1 只分红待核对，未计入')).toBeTruthy()
  expect(within(openSummaryDetails()).getByText('1 只分红待核对，未计入')).toBeTruthy()
})

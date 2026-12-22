/** @vitest-environment jsdom */
// v1.6.9 P1-5:DailyPnlPanel 四态单测(confirmed/estimated/stale/missing)。
//   覆盖 displayDailyPnl + explainDailyPnl 在
//   不同 Position 字段组合下的渲染分支。

import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { Position } from '../../api/types'

import { MaskContext } from '../MaskContext'
import DailyPnlPanel from './DailyPnlPanel'

afterEach(cleanup)

const basePosition: Position = {
  code: '000001',
  name: '测试基金',
  shares: 1000,
  cost: 1.0,
  nav: 1.1,
  market_val: 1100,
  total_cost: 1000,
  pnl_rate: 0.1,
  weight_pct: 10,
  holding_days: 30,
  // 其它 ValuationFund / DailyPnlFields 字段按需在每个 case 覆盖
} as Position

describe('DailyPnlPanel', () => {
  afterEach(() => cleanup())

  it('未持仓时显示空态文案', () => {
    render(<DailyPnlPanel position={null} />)
    expect(screen.getByText(/未持仓/)).toBeTruthy()
  })

  it('持有收益只取官方 pnl_rate，盘中估值不进入金额', () => {
    render(<DailyPnlPanel position={{
      ...basePosition,
      pnl_rate: 2.5,
      total_cost: 1000,
      market_val: 5000,
      official_daily_pnl: null,
      estimated_daily_pnl: 999,
    }} />)
    expect(screen.getByText(/\+25\.00/)).toBeTruthy()
    expect(screen.queryByText(/\+4,000\.00/)).toBeNull()
  })

  it('清仓行的收益算在更早净值日上：抽屉写明计入哪一天、多少，不显示缺失', () => {
    const { container } = render(<DailyPnlPanel position={{
      ...basePosition, shares: 0, total_cost: 0, market_val: 0, cleared_today: true, estimated_daily_pnl: null, official_daily_pnl: null,
      estimated_daily_pnl_status: 'cleared_today', official_nav_date: '2026-12-25',
      preview_kind: 'cleared', preview_source: 'official', preview_daily_pnl: 1, preview_nav_date: '2026-12-25',
    }} />)
    expect(container.textContent).toContain('计入今日预估+1.00（净值日 12-25）')
    expect(container.textContent).toContain('最近确认')
    expect(container.textContent).not.toMatch(/缺失|抓数失败/)
  })

  it.each([[-0.004, 'down', 'flat', '0.00%'], [0.004, 'up', 'flat', '0.00%'], [-0.005, 'down', 'down', '-0.01%']])(
    '持有收益率 %s：金额按金额着色，旁边的百分比按显示结果着色', (rate, amount, percent, text) => {
      const { container } = render(<DailyPnlPanel position={{ ...basePosition, pnl_rate: rate, total_cost: 1_000_000, market_val: 1_000_000 }} />)
      const pct = container.querySelector('.myret-pct')!
      expect(pct.textContent).toBe(text)
      expect(pct.classList.contains(percent)).toBe(true)
      expect(pct.closest('.myret-v')!.classList.contains(amount)).toBe(true)
    })

  it('confirmed 态(official 已出):大字"今日确认收益" + status chip "确认"', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: 50,
      official_daily_pnl_date: '2026-05-27',
    } as Position
    render(<DailyPnlPanel position={position} />)
    expect(screen.getByText(/今日确认收益/)).toBeTruthy()
    expect(screen.getAllByText('确认').length).toBeGreaterThan(0)
    // v1.12.40:原因长句不再常显
    expect(screen.queryByText(/官方净值已公布/)).toBeNull()
  })

  it('estimated 态(仅盘中预估):大字"今日预估收益" + status chip "预估"', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: null,
      estimated_daily_pnl: 20,
      estimated_daily_pnl_time: '12:30',
      estimated_daily_pnl_source: '实时拟合',
    } as Position
    render(<DailyPnlPanel position={position} />)
    expect(screen.getByText(/今日预估收益/)).toBeTruthy()
    expect(screen.getAllByText('预估').length).toBeGreaterThan(0)
    expect(screen.getByText('盘中估值时间')).toBeTruthy()
    expect(screen.getAllByText(/12:30/).length).toBeGreaterThan(0)
  })

  it('estimated + status=locked_intraday → 状态显示锁定，不重复展示预估状态行', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: null,
      estimated_daily_pnl: 20,
      estimated_daily_pnl_status: 'locked_intraday',
    } as Position
    render(<DailyPnlPanel position={position} />)
    expect(screen.queryByText('预估状态')).toBeNull()
    expect(screen.getAllByText('锁定').length).toBeGreaterThan(0)
  })

  it('v1.6.64:status 缺失(老后端)→ 不渲染「预估状态」行', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: null,
      estimated_daily_pnl: 20,
      // estimated_daily_pnl_status 未设
    } as Position
    render(<DailyPnlPanel position={position} />)
    expect(screen.queryByText('预估状态')).toBeNull()
  })

  it('v1.6.64:confirmed 态(official 已出)不挂「预估状态」行(即便 status 字段在)', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: 50,
      official_daily_pnl_date: '2026-05-27',
      estimated_daily_pnl: 20,
      estimated_daily_pnl_status: 'locked_intraday',
    } as Position
    render(<DailyPnlPanel position={position} />)
    expect(screen.queryByText('预估状态')).toBeNull()
  })

  it('stale 态(两端都缺 + official_daily_pnl_status=stale):chip "等待更新" + 只列官方净值日期', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: null,
      estimated_daily_pnl: null,
      official_daily_pnl_status: 'stale',
      official_nav_date: '2026-05-25',
    } as Position
    render(<DailyPnlPanel position={position} />)
    expect(screen.getByText('等待更新')).toBeTruthy()
    // v1.12.40:滞后原因长句不再常显，日期只在官方净值日期行
    expect(screen.queryByText(/官方净值滞后/)).toBeNull()
    expect(screen.getAllByText(/2026-05-25/)).toHaveLength(1)
  })

  it('missing 态(全 null):chip "缺失" + 不渲染收益时间线', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: null,
      estimated_daily_pnl: null,
    } as Position
    render(<DailyPnlPanel position={position} />)
    expect(screen.getByText('缺失')).toBeTruthy()
    // missing 时不渲染"当日收益时间线"
    expect(screen.queryByText(/当日收益时间线/)).toBeNull()
  })

  it('closed 态(market_closed_today 设):chip "休市" + 隐藏 stale est_rate%(codex P2)', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: null,
      estimated_daily_pnl: null,
      is_today_real: false,
      market_closed_today: '美股',
      est_rate: 7.77,   // stale 拟合率,休市时不该露出来
    } as Position
    render(<DailyPnlPanel position={position} />)
    expect(screen.getByText('休市')).toBeTruthy()
    // ★ 隐藏 stale est_rate%:7.77% 不出现(后端只归零 daily PnL,est_rate 仍 stale)
    expect(screen.queryByText(/7\.77/)).toBeNull()
  })

  it('echo_official 态(v1.9.4 codex R1-P2):大标题/净值日 Row 全程不冒充「今日/盘中」', () => {
    const position: Position = {
      ...basePosition,
      estimated_daily_pnl: 48.08,
      estimated_daily_pnl_time: '2026-06-11',
      estimated_daily_pnl_status: 'echo_official',
      estimated_daily_pnl_source: '官方',
      est_rate: 9.99,   // 原始 monitor 行今日拟合率 —— echo 态必须隐藏(R2-P2)
      official_daily_pnl: null,
      official_daily_pnl_status: 'stale',
      official_nav_date: '2026-06-11',
    } as Position
    render(<DailyPnlPanel position={position} />)
    // 大标题 + 行标签
    expect(screen.getByText('最近确认收益')).toBeTruthy()
    // 大标题旁行标签 + explain chip 均使用统一的「最近确认」。
    expect(screen.getAllByText('最近确认').length).toBeGreaterThanOrEqual(2)
    expect(screen.queryByText(/官方确认收益；该值不属于今日收益/)).toBeNull()
    expect(screen.queryByText('当日收益时间线')).toBeNull()
    expect(screen.queryByText('盘中预估')).toBeNull()
    // estTime Row label 如实为净值日
    expect(screen.getByText('最近确认净值日')).toBeTruthy()
    expect(screen.queryByText('盘中估值时间')).toBeNull()
    // 收益与官方净值同日时只展示一次日期。
    expect(screen.queryByText('官方净值日期')).toBeNull()
    expect(screen.getAllByText('2026-06-11')).toHaveLength(1)
    // codex R2-P2:大字旁不再露今日 est_rate 百分比(跨日组合);R2-P3:不再挂自相矛盾的
    // 「官方确认 暂无」行(首行即该官方值的回显)
    expect(screen.queryByText(/9\.99/)).toBeNull()
    expect(screen.queryByText('暂无')).toBeNull()
  })

  it('金额脱敏:持仓与收益误差金额遮挡，份额和收益比例保留', () => {
    const position: Position = {
      ...basePosition,
      official_daily_pnl: 50,
      official_daily_pnl_date: '2026-05-27',
      estimated_daily_pnl: 48,
      daily_pnl_error: -2,
    } as Position
    const { container } = render(
      <MaskContext.Provider value={true}>
        <DailyPnlPanel position={position} />
      </MaskContext.Provider>,
    )
    const text = container.textContent ?? ''
    // 持仓与收益金额遮挡，用户要求保留的份额不遮挡。
    expect(text).not.toContain('+50.00')
    expect(text).not.toContain('+48.00')
    expect(text).not.toContain('-2.00')
    expect(text).not.toContain('1,100')
    expect(text).toContain('••••')
    const sharesRow = screen.getByText('持仓份额').closest('.drawer-row')!
    expect(within(sharesRow as HTMLElement).getByText('1,000.00')).toBeTruthy()
    expect(text).toContain('+0.10%')
  })

  // v1.10.16 E 批:持有收益方法轻提示 —— 只陈述后端真实分支;旧后端无字段不渲染。
  it('旧后端无 pnl_method 字段:不显示方法提示', () => {
    render(<DailyPnlPanel position={basePosition} />)
    expect(screen.queryByTestId('holding-pnl-method')).toBeNull()
  })

  it('成本法回退(买入净值覆盖不足)显示原因,不写成故障', () => {
    render(<DailyPnlPanel position={{
      ...basePosition, pnl_method: 'cost_based', pnl_fallback_reason: 'buy_nav_coverage_insufficient',
    } as Position} />)
    expect(screen.getByTestId('holding-pnl-method').textContent).toBe('买入净值资料不足,当前按成本法计算')
  })

  it('v1.12.58 分红记录未取到 / 持有期份额折算:如实提示按成本法', () => {
    const { rerender } = render(<DailyPnlPanel position={{
      ...basePosition, pnl_method: 'cost_based', pnl_fallback_reason: 'dividend_records_missing',
    } as Position} />)
    expect(screen.getByTestId('holding-pnl-method').textContent).toBe('暂未取到官方分红记录,当前按成本法计算')
    rerender(<DailyPnlPanel position={{
      ...basePosition, pnl_method: 'cost_based', pnl_fallback_reason: 'share_conversion',
    } as Position} />)
    expect(screen.getByTestId('holding-pnl-method').textContent).toBe('持有期内有份额折算,当前按成本法计算')
  })

  it('无异常的正常成本法不展示专业方法说明', () => {
    render(<DailyPnlPanel position={{ ...basePosition, pnl_method: 'cost_based', pnl_fallback_reason: null } as Position} />)
    expect(screen.queryByTestId('holding-pnl-method')).toBeNull()
  })

  it('unavailable + cost_invalid 且有份额:提示成本不可用,兼容零值不冒充真实收益(Review P2)', () => {
    render(<DailyPnlPanel position={{ ...basePosition, pnl_rate: 0, pnl_method: 'unavailable', pnl_fallback_reason: 'cost_invalid' } as Position} />)
    expect(screen.getByTestId('holding-pnl-method').textContent).toBe('持仓成本不可用,持有收益待计算')
  })

  it('unavailable + cost_invalid 但零份额(自选 / 已清仓):不显示提示', () => {
    render(<DailyPnlPanel position={{ ...basePosition, shares: 0, pnl_rate: 0, pnl_method: 'unavailable', pnl_fallback_reason: 'cost_invalid' } as Position} />)
    expect(screen.queryByTestId('holding-pnl-method')).toBeNull()
  })

  it('正常分红修正不展示专业方法说明', () => {
    render(<DailyPnlPanel position={{ ...basePosition, pnl_method: 'dividend_adjusted', pnl_fallback_reason: null } as Position} />)
    expect(screen.queryByTestId('holding-pnl-method')).toBeNull()
  })

  it('v1.12.59 已收现金分红:记录不全提示原因，正常时显示已计入的合计与对应日期', () => {
    // 份额也带千分位后，使用与原始投入不同的数，避免误把公开份额当成金额泄露。
    const recorded = { ...basePosition, shares: 1234.56, pnl_method: 'recorded_dividend', cash_dividend: 82.50, cash_dividend_date: '2026-07-08' }
    const { rerender } = render(<DailyPnlPanel position={{ ...recorded, pnl_fallback_reason: 'dividend_records_missing' } as Position} />)
    expect(screen.getByTestId('holding-pnl-method').textContent)
      .toBe('含已收现金分红 82.50 元(截至 2026-07-08),之后的官方分红记录暂未取到、暂未计入')
    rerender(<DailyPnlPanel position={{ ...recorded, pnl_fallback_reason: 'share_conversion' } as Position} />)
    expect(screen.getByTestId('holding-pnl-method').textContent)
      .toBe('含已收现金分红 82.50 元(截至 2026-07-08),之后有份额折算、截至日后的分红暂未计入')
    const counted = { ...recorded, cash_dividend_counted: 99.75, cash_dividend_counted_date: '2026-07-16', pnl_fallback_reason: null } as Position
    rerender(<DailyPnlPanel position={counted} />)
    expect(screen.getByTestId('holding-pnl-method').textContent).toBe('含已收现金分红 99.75 元(截至 2026-07-16)')
    fireEvent.click(screen.getByText('持仓明细'))
    expect(screen.getByText('每份原始成本')).toBeTruthy()
    expect(screen.getByText('原始投入')).toBeTruthy()
    for (const position of [counted, { ...counted, pnl_fallback_reason: 'dividend_records_missing' as const }]) {
      rerender(<MaskContext.Provider value><DailyPnlPanel position={position} /></MaskContext.Provider>)
      expect(screen.getByTestId('holding-pnl-method').textContent).toContain('••••')
      expect(document.body.textContent).not.toMatch(/99\.75|82\.50|1,000\.00/)
    }
  })

  it('v1.12.59 已收现金分红资料异常:持有收益待计算', () => {
    render(<DailyPnlPanel position={{ ...basePosition, pnl_rate: 0, pnl_method: 'unavailable', pnl_fallback_reason: 'cash_dividend_invalid' } as Position} />)
    expect(screen.getByTestId('holding-pnl-method').textContent).toBe('已收现金分红资料异常,持有收益待计算(可在「调整」里重新填写)')
  })
})

describe('v1.12.40:资料完整性提示不再显示(D03 已拍板近似处理)', () => {
  it('history_basis_incomplete / unknown 都不渲染提示', () => {
    const a = render(<DailyPnlPanel position={{
      ...basePosition, shares: 1750.25, pnl_method: 'dividend_adjusted', pnl_fallback_reason: null,
      pnl_data_warning: 'history_basis_incomplete', pnl_history_shares: '151.90',
    } as Position} />)
    expect(a.container.querySelector('[data-testid="holding-pnl-data"]')).toBeNull()
    expect(a.container.textContent).not.toContain('未覆盖')
    expect(a.container.querySelector('.myret-notice')).toBeNull()
    const b = render(<DailyPnlPanel position={{ ...basePosition, pnl_data_warning: 'unknown' } as Position} />)
    expect(b.container.textContent).not.toContain('不自洽')
  })

  it('成本法回退的方法提示仍在双卡下方通栏', () => {
    const { container } = render(<DailyPnlPanel position={{
      ...basePosition, shares: 1750.25, pnl_method: 'cost_based', pnl_fallback_reason: 'buy_nav_coverage_insufficient',
      pnl_data_warning: 'history_basis_incomplete', pnl_history_shares: '151.90',
    } as Position} />)
    const method = screen.getByTestId('holding-pnl-method')
    expect(container.querySelector('.myret-big')!.contains(method)).toBe(false)
    expect(method.closest('.myret-notice')).not.toBeNull()
    expect(container.querySelector('[data-testid="holding-pnl-data"]')).toBeNull()
  })
})

describe('我的收益默认精简', () => {
  afterEach(cleanup)
  it('持仓金额和份额直接可见，移除成本等技术字段与收益对照入口', () => {
    render(<DailyPnlPanel position={{ ...basePosition, official_daily_pnl: 50,
      official_daily_pnl_date: '2026-05-27', official_nav_date: '2026-05-27',
      estimated_daily_pnl: 48, daily_pnl_error: -2 }} />)
    expect(screen.getByText('持有收益')).toBeTruthy()
    expect(screen.getByText('官方净值日期')).toBeTruthy()
    expect(screen.getByText('持仓金额')).toBeTruthy()
    expect(screen.getByText('持仓份额')).toBeTruthy()
    expect(screen.getByText('收益误差（预估 − 官方）')).toBeTruthy()
    expect(screen.getByText('-2.00 元')).toBeTruthy()
    for (const label of ['持仓成本', '成本净值', '最新净值', '持有天数', '持仓占比', '模型可信度']) {
      expect(screen.queryByText(label)).toBeNull()
    }
    const details = screen.getByRole('button', { name: '持仓明细' })
    expect(details.getAttribute('aria-expanded')).toBe('false')
    fireEvent.click(details)
    const region = screen.getByRole('region', { name: '持仓明细' })
    expect(within(region).getByText('持有天数')).toBeTruthy()
    expect(within(region).getByText('30 天')).toBeTruthy()
    expect(within(region).getByText('成本净值')).toBeTruthy()
    expect(within(region).getByText('1.0000')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '收益对照 · 预估与确认' })).toBeNull()
  })
  it.each([
    [{ holding_days: 0 }, '0 天', false],
    [{ holding_days: 55, holding_days_approx: false }, '55 天', false],
    [{ holding_days: 55, holding_days_approx: true }, '约 55 天', true],
    [{ holding_days: null, holding_days_approx: true }, '—', false],
  ])('持有天数 %o 显示 %s，只有估算的才附说明', (days, text, hint) => {
    render(<DailyPnlPanel position={{ ...basePosition, ...days }} />)
    fireEvent.click(screen.getByRole('button', { name: '持仓明细' }))
    const region = screen.getByRole('region', { name: '持仓明细' })
    expect(within(region).getByText(text)).toBeTruthy()
    expect(within(region).queryByText(/买卖流水不足以确定起算日，按现有记录估算/) !== null).toBe(hint)
  })
  it('低可信只在状态行标「模型低可信」，原因长句不常显', () => {
    render(<DailyPnlPanel position={{ ...basePosition, estimated_daily_pnl: 20,
      pnl_model_confidence: 'low', pnl_model_confidence_reason: '样本误差较大',
      pnl_est_confidence: 'low', pnl_est_reason: '样本误差较大' }} />)
    expect(screen.queryByText(/样本误差较大/)).toBeNull()
    expect(screen.getByTestId('daily-pnl-conclusion').textContent).toContain('模型低可信')
  })
  it('中可信的原因长句都不常显', () => {
    render(<DailyPnlPanel position={{ ...basePosition, estimated_daily_pnl: 20,
      pnl_model_confidence: 'medium', pnl_model_confidence_reason: '近窗误差偏大',
      pnl_est_confidence: 'medium', pnl_est_reason: '累计含盘中在途场次' }} />)
    expect(screen.queryByText('累计含盘中在途场次')).toBeNull()
    expect(screen.queryByText('近窗误差偏大')).toBeNull()
  })
  it('未披露累计估值：状态行保留在途与缺汇率事实，日期行直接可见，原因长句不常显', () => {
    const { container } = render(<DailyPnlPanel position={{ ...basePosition, estimated_daily_pnl: 20,
      estimated_daily_pnl_status: 'echo_estimate', estimated_daily_pnl_time: '2026-10-08',
      pnl_model_confidence: 'low', pnl_model_confidence_reason: '完整模型低可信解释',
      official_nav_date: '2026-09-30', preview_accumulation: {
        session_aware: true, session_count: 2, includes_inflight: true, inflight_count: 1,
        reference: true, fx_unknown_sessions: ['20261001'],
      } } as Position} />)
    expect(screen.getByText('待披露净值日')).toBeTruthy()
    expect(screen.getAllByText(/2026-10-08/)).toHaveLength(1)
    const conclusion = screen.getByTestId('daily-pnl-conclusion')
    expect(conclusion.textContent).toContain('模型低可信 · 含 1 场盘中在途 · 缺汇率，按汇率不变估算')
    expect(container.querySelector('.myret-explain details')).toBeNull()
    expect(screen.queryByText(/其中 1 场盘中/)).toBeNull()
    expect(screen.queryByText(/按汇率不变假设/)).toBeNull()
    expect(screen.queryByText('完整模型低可信解释')).toBeNull()
    expect(screen.queryByText('盘中估值时间')).toBeNull()
  })
  it('金额待补齐时，状态行仍保留在途与缺汇率事实，原因长句不常显', () => {
    render(<DailyPnlPanel position={{ ...basePosition,
      estimated_daily_pnl: null, estimated_daily_pnl_status: 'missing',
      pnl_est_reason: '累计链不完整，尚无法计算金额',
      preview_accumulation: {
        session_aware: true, session_count: 2, includes_inflight: true, inflight_count: 1,
        reference: true, fx_unknown_sessions: ['20261001'], amount_available: false,
      },
    } as Position} />)
    const conclusion = screen.getByTestId('daily-pnl-conclusion')
    expect(conclusion.textContent).toContain('有 1 场盘中在途')
    expect(conclusion.textContent).toContain('缺汇率，金额待补齐')
    expect(screen.queryByText(/累计链不完整/)).toBeNull()
  })

  it('移除专业字段后低可信风险仍可见', () => {
    render(<DailyPnlPanel position={{ ...basePosition, estimated_daily_pnl: 20,
      pnl_model_confidence: 'low', pnl_model_confidence_reason: '样本误差较大' }} />)
    expect(screen.getByText(/模型低可信/)).toBeTruthy()
    expect(screen.queryByText('样本误差较大')).toBeNull()
    expect(screen.queryByText('当日收益时间线')).toBeNull()
  })
})

describe('DailyPnlPanel 入账逐只', () => {
  afterEach(() => { cleanup(); vi.useRealTimers() })

  it('行级 booked_daily_pnl 有值:入账日为北京今日 → 「今日入账 金额（MM-DD 官净）」，多净值日用顿号连接', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-10-08T21:00:00+08:00'))
    render(<DailyPnlPanel position={{
      ...basePosition, booked_daily_pnl: -12.5, booked_nav_dates: ['2026-10-06', '2026-10-07'],
    }} bookedDate="2026-10-08" />)
    expect(screen.getByText('今日入账')).toBeTruthy()
    expect(screen.getByTestId('booked-daily-pnl').textContent).toBe('-12.50')
    expect(screen.getByText('（10-06、10-07 官净）')).toBeTruthy()
  })

  it('入账日不是北京今日(白天停在上一入账日)时如实标该日，不称今日', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-10-09T10:00:00+08:00'))
    render(<DailyPnlPanel position={{
      ...basePosition, booked_daily_pnl: 8, booked_nav_dates: ['2026-10-08'],
    }} bookedDate="2026-10-08" />)
    expect(screen.queryByText('今日入账')).toBeNull()
    expect(screen.getByText('10-08 入账')).toBeTruthy()
    expect(screen.getByTestId('booked-daily-pnl').textContent).toBe('+8.00')
  })

  it('booked_daily_pnl 为 null 或缺字段(老后端)时不显示入账行', () => {
    const { unmount } = render(<DailyPnlPanel position={{ ...basePosition, booked_daily_pnl: null, booked_nav_dates: null }} bookedDate="2026-10-08" />)
    expect(screen.queryByTestId('booked-daily-pnl')).toBeNull()
    expect(screen.queryByText(/入账/)).toBeNull()
    unmount()
    render(<DailyPnlPanel position={basePosition} />)
    expect(screen.queryByTestId('booked-daily-pnl')).toBeNull()
    expect(screen.queryByText(/入账/)).toBeNull()
  })
})

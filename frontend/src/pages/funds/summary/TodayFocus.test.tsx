/** @vitest-environment jsdom */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { PortfolioSummary, Position } from '../../../api/types'
import type { FundsRow, WatchMeta } from '../types'
import TodayFocus from './TodayFocus'
import { marketTabKey } from '../market'

afterEach(() => { cleanup(); vi.useRealTimers() })

const summary = (overrides: Partial<PortfolioSummary> = {}) => ({
  total_market: 12000, total_cost: 10000, total_rate: 20,
  preview_daily_pnl: -2644.59, preview_daily_pnl_pct: -0.96,
  estimated_daily_pnl: 888, booked_daily_pnl: 99, booked_date: '2026-08-28',
  ...overrides,
} as PortfolioSummary)

function setup(value: PortfolioSummary, mask = false) {
  render(<TodayFocus summary={value} rows={[]} posMap={{}} watchMeta={{}} mask={mask} />)
}

describe('Demo2 首页今日焦点', () => {
  it('消费组合 preview 主数，不使用旧估值/昨日入账或曲线增量', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-08-31T14:00:00+08:00'))
    setup(summary())
    expect(screen.getByText('今日预估')).toBeTruthy()
    expect(screen.getByText('-2,644.59')).toBeTruthy()
    // v1.12.40:「占组合总成本」不再常显，只在百分比悬停里
    expect(screen.getByText('-0.96%').getAttribute('title')).toBe('占组合总成本')
    expect(screen.queryByText('占组合总成本')).toBeNull()
    expect(screen.queryByText('+888.00')).toBeNull()
    expect(screen.queryByText('+99.00')).toBeNull()
    expect(screen.queryByRole('button', { name: '月度收益' })).toBeNull()
  })

  it('preview 明确缺失时保持缺失，不把上一入账日当今日收益', () => {
    setup(summary({ preview_daily_pnl: null, preview_daily_pnl_pct: null, preview_missing_count: 2,
      preview_reference_count: 1 }))
    expect(screen.getByText('—')).toBeTruthy()
    // v1.12.40:不再有说明行；缺失只数看来源计数，含参考只数在主数悬停里
    expect(screen.queryByTestId('today-focus-note')).toBeNull()
    const group = screen.getByRole('group', { name: '今日预估来源' })
    expect(group.textContent).toContain('数据缺失2')
    expect(screen.getByText('—').parentElement?.getAttribute('title')).toContain('含参考 1 只')
    expect(screen.queryByText('+99.00')).toBeNull()
  })

  it('北京时间当晚入账后切换主数，预估仅作参考且全部金额脱敏', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-08-31T20:00:00+08:00'))
    setup(summary({ booked_date: '2026-08-31', booked_daily_pnl: 215.33, booked_daily_pnl_pct: 0.5 }), true)
    expect(screen.getByText('今日收益(入账)')).toBeTruthy()
    expect(screen.getByText('+0.50%')).toBeTruthy()
    const card = screen.getByTestId('today-focus')
    expect(card.textContent).toContain('预估参考')
    expect(card.outerHTML).not.toContain('215.33')
    expect(card.outerHTML).not.toContain('2,644.59')
  })

  it('市场拆分只统计当前持仓，主数仍保留后端提供的已售出影响', () => {
    const funds = [{ code: 'A', name: 'A', market_group: 'A股' }, { code: 'B', name: 'B', market_group: 'A股' }] as FundsRow[]
    const positions = {
      A: { code: 'A', shares: 100, market_val: 1000, total_cost: 1000, pnl_rate: 0, preview_daily_pnl: 10, preview_kind: 'live', preview_nav_date: '2026-08-31' },
      B: { code: 'B', cleared_today: true, preview_daily_pnl: 20, preview_kind: 'live', shares: 0 },
    } as unknown as Record<string, Position>
    render(<TodayFocus summary={summary({ preview_daily_pnl: 30 })} rows={funds} posMap={positions}
      watchMeta={{}} mask={false} />)
    expect(screen.getByText('+30.00')).toBeTruthy()
    expect(screen.getByText('+10.00')).toBeTruthy()
    expect(screen.queryByText('+20.00')).toBeNull()
    expect(screen.queryByText(/盈亏与市场仅含当前持仓/)).toBeNull()
    expect(screen.getByTestId('today-focus-split').getAttribute('title')).toContain('仅含当前持仓')
  })

  // 盈亏金额条(v1.12.39)：当前持仓逐只今日金额按正负分两边，0 与缺值不计。
  const live = (code: string, value: number | null, navDate = '2026-08-31') => ({
    code, shares: 100, market_val: 1000, total_cost: 1000, pnl_rate: 0, preview_daily_pnl: value,
    preview_kind: value === null ? 'missing' : 'live', preview_nav_date: value === null ? null : navDate,
  })
  const splitFunds = [
    { code: 'A', name: 'A', market_group: 'A股' }, { code: 'B', name: 'B', market_group: 'A股' },
    { code: 'Z', name: 'Z', market_group: 'A股' }, { code: 'N', name: 'N', market_group: 'A股' },
    { code: 'Q', name: 'Q', market_group: '海外' },
  ] as FundsRow[]
  const splitPositions = {
    A: live('A', 10), B: live('B', 50), Z: live('Z', 0), N: live('N', null), Q: live('Q', -20, '2026-08-28'),
  } as unknown as Record<string, Position>
  const splitLabels = () => Array.from(screen.getByTestId('today-focus-split').querySelectorAll('.tf-split-label'))
    .map((el) => [el.className, el.textContent])
  const splitFills = () => Array.from(screen.getByTestId('today-focus-split').querySelectorAll<HTMLElement>('.tf-split-fill'))
    .map((fill) => [fill.className, fill.style.width])

  it('盈亏金额条：左绿亏、右红赚，两段按金额分整条；0 与缺值不计，市场行只剩金额与净值日', () => {
    render(<TodayFocus summary={summary({ preview_daily_pnl: 40 })} rows={splitFunds} posMap={splitPositions}
      watchMeta={{}} mask={false} />)
    expect(splitLabels()).toEqual([['tf-split-label down', '-20.00 · 1 只'], ['tf-split-label up', '+60.00 · 2 只']])
    expect(splitFills()).toEqual([['tf-split-fill down', '25%'], ['tf-split-fill up', '75%']])
    const card = screen.getByTestId('today-focus')
    expect(card.querySelector('.tf-mkt-bar')).toBeNull()
    expect(card.querySelector('.tone-a')?.textContent).toContain('+60.00')
    expect(card.querySelector('.tone-overseas')?.textContent).toContain('净值日 08-28')
    // v1.12.40:脚注去掉，口径收进盈亏条悬停
    expect(card.querySelector('.today-focus-context')).toBeNull()
    expect(screen.getByTestId('today-focus-split').getAttribute('title')).toBe('盈亏与市场仅含当前持仓；各市场净值日期可能不同')
  })

  it('v1.13.3:分市场行写对组合贡献百分比，传入 onPick 时整行可点跳市场列表', () => {
    const onPick = vi.fn()
    render(<TodayFocus summary={summary({ preview_daily_pnl: 40 })} rows={splitFunds} posMap={splitPositions}
      watchMeta={{}} mask={false} onPick={onPick} />)
    const rows = screen.getAllByRole('button').filter((el) => el.classList.contains('tf-mkt'))
    expect(rows.map((row) => row.querySelector('.tf-mkt-pct')?.textContent)).toEqual(['+0.60%', '-0.20%'])
    expect(rows[0].getAttribute('title')).toContain('对组合贡献')
    expect(rows[1].querySelector('.today-market-date')?.textContent).toBe('净值日 08-28')
    fireEvent.click(rows[1])
    expect(onPick).toHaveBeenCalledWith(marketTabKey('海外'))
  })

  it('v1.13.3 Review R1 P2:头条含今日已清仓收益时，分市场行只含当前持仓、相加不等于头条，ⓘ 说明写明范围', () => {
    const funds = [{ code: 'A', name: 'A', market_group: 'A股' }, { code: 'B', name: 'B', market_group: '海外' }] as FundsRow[]
    const positions = {
      A: { code: 'A', shares: 100, market_val: 1000, total_cost: 1000, pnl_rate: 0, preview_daily_pnl: 10, preview_kind: 'live', preview_nav_date: '2026-08-31' },
      B: { code: 'B', cleared_today: true, preview_daily_pnl: 20, preview_kind: 'live', shares: 0 },
    } as unknown as Record<string, Position>
    render(<TodayFocus summary={summary({ preview_daily_pnl: 30, preview_daily_pnl_pct: 0.3, preview_sell_pnl: 20 })} rows={funds}
      posMap={positions} watchMeta={{}} mask={false} onPick={() => {}} />)
    expect(screen.getByText('+30.00')).toBeTruthy()
    const rows = Array.from(screen.getByTestId('today-focus').querySelectorAll('.tf-mkt'))
    // 海外只有今日清仓的虚拟行 → 不出市场行；A股行只有当前持仓的 +10(对组合贡献 10 ÷ 10000)。
    expect(rows.map((row) => [row.querySelector('.tf-mkt-amt')?.textContent, row.querySelector('.tf-mkt-pct')?.textContent]))
      .toEqual([['+10.00', '+0.10%']])
    expect(rows[0].getAttribute('title')).toContain('只含当前持仓')
    fireEvent.click(screen.getByRole('button', { name: '今日预估说明' }))
    expect(screen.getByRole('tooltip').textContent).toContain('分市场行只含当前持仓，不含今日已清仓或已清仓基金延迟入账的收益')
    expect(screen.getByRole('tooltip').textContent).toContain('相加可能与上方合计不同')
    // Review R2 P3:标签悬停与 ⓘ 是同一段说明。
    expect(screen.getByText('今日预估').getAttribute('title')).toBe(screen.getByRole('tooltip').textContent)
  })

  it('v1.13.3 Review R1 P2:入账口径头条含已清仓基金延迟入账时，分市场行只计当前持仓入账', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-08-31T20:00:00+08:00'))
    const funds = [{ code: 'A', name: 'A', market_group: 'A股' }] as FundsRow[]
    const positions = {
      A: { code: 'A', shares: 100, market_val: 1000, total_cost: 1000, pnl_rate: 0, booked_daily_pnl: 12, booked_nav_dates: ['2026-08-31'] },
    } as unknown as Record<string, Position>
    render(<TodayFocus summary={summary({ booked_date: '2026-08-31', booked_daily_pnl: 15, booked_daily_pnl_pct: 0.15, booked_cleared_pnl: 3 })}
      rows={funds} posMap={positions} watchMeta={{}} mask={false} />)
    expect(screen.getByText('今日收益(入账)')).toBeTruthy()
    expect(screen.getByText('+15.00')).toBeTruthy()
    const row = screen.getByTestId('today-focus').querySelector('.tf-mkt')!
    expect(row.querySelector('.tf-mkt-amt')?.textContent).toBe('+12.00')
    expect(row.querySelector('.tf-mkt-pct')?.textContent).toBe('+0.12%')
  })

  it('v1.13.3:不传 onPick 时分市场行只展示，不出按钮与箭头', () => {
    render(<TodayFocus summary={summary({ preview_daily_pnl: 40 })} rows={splitFunds} posMap={splitPositions}
      watchMeta={{}} mask={false} />)
    expect(screen.getAllByRole('button').filter((button) => !button.classList.contains('info-tip-btn'))).toHaveLength(0)
    expect(Array.from(screen.getByTestId('today-focus').querySelectorAll('.tf-mkt-go')).map((el) => el.textContent)).toEqual(['', ''])
  })

  it('盈亏金额条脱敏时只留只数与比例，不泄露金额', () => {
    render(<TodayFocus summary={summary({ preview_daily_pnl: 40 })} rows={splitFunds} posMap={splitPositions}
      watchMeta={{}} mask />)
    const split = screen.getByTestId('today-focus-split')
    expect(split.textContent).toContain('1 只')
    expect(split.textContent).toContain('2 只')
    expect(splitFills()).toEqual([['tf-split-fill down', '25%'], ['tf-split-fill up', '75%']])
    const html = screen.getByTestId('today-focus').outerHTML
    expect(html).not.toContain('60.00')
    expect(html).not.toContain('20.00')
  })

  it('只有赚没有亏时整条为红，亏的一侧记 0', () => {
    render(<TodayFocus summary={summary({ preview_daily_pnl: 10 })} rows={splitFunds.slice(0, 1)}
      posMap={{ A: live('A', 10) } as unknown as Record<string, Position>} watchMeta={{}} mask={false} />)
    expect(splitLabels()).toEqual([['tf-split-label down', '0.00 · 0 只'], ['tf-split-label up', '+10.00 · 1 只']])
    expect(splitFills()).toEqual([['tf-split-fill up', '100%']])
  })

  it('没有任何今日金额时不画盈亏条，市场行照常显示 —', () => {
    render(<TodayFocus summary={summary({ preview_daily_pnl: null })} rows={splitFunds.slice(3, 4)}
      posMap={{ N: live('N', null) } as unknown as Record<string, Position>} watchMeta={{}} mask={false} />)
    expect(screen.queryByTestId('today-focus-split')).toBeNull()
    expect(screen.getByTestId('today-focus').querySelector('.tf-mkt-amt')?.textContent).toBe('—')
  })

  it('当晚入账后盈亏条与市场行同用入账金额，不用预估', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-08-31T21:00:00+08:00'))
    const booked = (code: string, value: number, previewValue: number) => ({
      ...live(code, previewValue), booked_daily_pnl: value, booked_nav_dates: ['2026-08-31'],
    })
    render(<TodayFocus summary={summary({ booked_date: '2026-08-31', booked_daily_pnl: 20 })}
      rows={[splitFunds[0], splitFunds[4]]}
      posMap={{ A: booked('A', 30, -5), Q: booked('Q', -10, 7) } as unknown as Record<string, Position>}
      watchMeta={{}} mask={false} />)
    expect(splitLabels()).toEqual([['tf-split-label down', '-10.00 · 1 只'], ['tf-split-label up', '+30.00 · 1 只']])
    expect(splitFills()).toEqual([['tf-split-fill down', '25%'], ['tf-split-fill up', '75%']])
  })

  it.each([
    [{}, '+0.90%'],
    [{ daily_cost: null }, '+0.90%'],
    [{ daily_cost: 0 }, ''],
    [{ daily_cost: 90000 }, '+1.00%'],
  ] as const)('互认基金不进入市场待确认数，贡献率按参与成本计算 %j', (cost, expected) => {
    const rows = [{ code: 'A', market_group: '海外' }, { code: '968998', market_group: '海外' }] as FundsRow[]
    const positions = {
      A: { code: 'A', total_cost: 90000, preview_daily_pnl: 900, preview_kind: 'live' },
      '968998': { code: '968998', total_cost: 10000, preview_kind: 'missing' },
    } as unknown as Record<string, Position>
    const meta = { has_position: true, market_group: '海外' } as WatchMeta
    render(<TodayFocus summary={summary({ total_cost: 100000, ...cost, preview_daily_pnl: 900, preview_daily_pnl_pct: 1 })}
      rows={rows} posMap={positions} watchMeta={{ A: meta, '968998': meta }} mask={false} />)
    expect(screen.getByText(/未纳入 1 只互认基金/)).toBeTruthy()
    const market = screen.getByTestId('today-focus').querySelector('.today-focus-markets > *')
    expect(market?.textContent).toContain('海外1 只')
    expect(market?.querySelector('.tf-mkt-pct')?.textContent).toBe(expected)
    expect(market?.textContent).not.toContain('部分')
  })

  it('分市场只数含尚无持仓行的持仓；只有这类持仓的市场不单独出现', () => {
    const funds = [{ code: 'A', name: 'A', market_group: 'A股' }] as FundsRow[]
    const positions = {
      A: { code: 'A', shares: 100, market_val: 1000, total_cost: 1000, pnl_rate: 0, preview_daily_pnl: 10, preview_kind: 'live', preview_nav_date: '2026-08-31' },
    } as unknown as Record<string, Position>
    const meta = (market_group: string) => ({ has_position: true, desc: '', tags: [], group: '', dca: null, market_group }) as WatchMeta
    render(<TodayFocus summary={summary({ preview_daily_pnl: 10 })} rows={funds} posMap={positions}
      watchMeta={{ A: meta('A股'), N: meta('A股'), Q: meta('海外') }} mask={false} />)
    const rows = Array.from(screen.getByTestId('today-focus').querySelectorAll('.tf-mkt-name')).map((el) => el.textContent)
    // v1.15.3:没有持仓行的那只没有今日金额，A股行标「部分」并在悬停说明里写缺几只
    expect(rows).toEqual(['A股2 只 · 部分'])
    const row = screen.getByTestId('today-focus').querySelector('.today-focus-markets > *')
    expect(row?.getAttribute('title')).toContain('1 只持仓今日预估缺失，金额只含其余持仓')
  })

  it('标题行列出非零的今日预估来源档与截至时间(跨日带日期)', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-08-31T14:00:00+08:00'))
    setup(summary({ preview_as_of: '2026-08-31T13:58:12+08:00', preview_official_count: 4, preview_pending_count: 2,
      preview_live_count: 0 }))
    const card = screen.getByTestId('today-focus')
    expect(card.querySelector('.today-focus-asof')?.textContent).toBe('截至 13:58')
    const group = screen.getByRole('group', { name: '今日预估来源' })
    expect(Array.from(group.querySelectorAll('.tf-st')).map((el) => el.textContent)).toEqual(['官方确认4', '净值待披露2'])
    cleanup()
    setup(summary({ preview_as_of: '2026-08-29T15:00:00+08:00' }))
    expect(screen.getByTestId('today-focus').querySelector('.today-focus-asof')?.textContent).toBe('截至 08-29 15:00')
    expect(screen.queryByRole('group', { name: '今日预估来源' })).toBeNull()
  })

  it('入账后只给预估参考并写明不相加，不显示预估截至时间', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-08-31T21:00:00+08:00'))
    setup(summary({ booked_date: '2026-08-31', booked_daily_pnl: 215.33, preview_as_of: '2026-08-31T15:00:00+08:00' }))
    const card = screen.getByTestId('today-focus')
    const ref = card.querySelector('.today-focus-ref')
    expect(ref?.textContent).toBe('预估参考 -2,644.59')
    expect(ref?.getAttribute('title')).toBe('预估与入账口径不同，不相加')
    expect(card.querySelector('.today-focus-asof')).toBeNull()
  })
})

describe('首页头条入账口径不再列逐只说明(v1.12.17)', () => {
  // 12 只有入账(含 1 只后端挂了 booked 的今日已卖零份额行)+ 1 只 null + 1 只缺字段。
  const amounts: Array<[string, number]> = [
    ['01', 5], ['02', -120], ['03', 30], ['04', 0.5], ['05', -7], ['06', 66],
    ['07', 12], ['08', -3], ['09', 250], ['10', 9], ['11', -1], ['12', 44],
  ]
  const posMap = Object.fromEntries([
    ...amounts.map(([k, v]) => [k, {
      code: k, name: `基金${k}`, shares: k === '07' ? 0 : 100, cleared_today: k === '07',
      booked_daily_pnl: v, booked_nav_dates: ['2026-08-31'],
    }]),
    ['NN', { code: 'NN', name: '基金NN', shares: 100, booked_daily_pnl: null, booked_nav_dates: null }],
    ['UU', { code: 'UU', name: '基金UU', shares: 100 }],
  ]) as unknown as Record<string, Position>
  const bookedSummary = summary({ booked_date: '2026-08-31', booked_daily_pnl: 999.99, booked_count: 12,
    booked_missing_count: 3, booked_cleared_pnl: -2.5 })

  it('入账口径:主数取 summary,不再显示「已入账 N 只」说明行、展开控件与逐只列表', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-08-31T21:00:00+08:00'))
    render(<TodayFocus summary={bookedSummary} rows={[]} posMap={posMap} watchMeta={{}} mask={false} />)
    expect(screen.getByText('今日收益(入账)')).toBeTruthy()
    // 主数 = summary.booked_daily_pnl,不是逐只求和(290.50)
    expect(screen.getByText('+999.99')).toBeTruthy()
    expect(screen.queryByText('+290.50')).toBeNull()
    const card = screen.getByTestId('today-focus')
    expect(screen.queryByTestId('today-focus-note')).toBeNull()
    expect(card.textContent).not.toContain('按官方披露日入账')
    // 只有标题旁的 ⓘ 口径说明按钮(v1.13.3)，没有展开逐只列表的控件。
    expect(card.querySelector('[aria-expanded]:not(.info-tip-btn)')).toBeNull()
    expect(screen.queryByRole('list')).toBeNull()
    expect(screen.queryByRole('region', { name: '已入账基金逐只明细' })).toBeNull()
    expect(card.textContent).not.toContain('基金09')
    expect(card.textContent).not.toContain('另含已清仓基金入账')
    // 入账 / 待披露只数仍在主数悬停说明里,但不再逐只列出
    const valueTitle = screen.getByText('+999.99').parentElement?.getAttribute('title') ?? ''
    expect(valueTitle).toBe('2026-08-31 入账 12 只,待披露 3 只')
  })

  it('预估口径不再显示说明行(v1.12.40)，也无展开控件', () => {
    vi.useFakeTimers(); vi.setSystemTime(new Date('2026-09-01T10:00:00+08:00'))
    render(<TodayFocus summary={bookedSummary} rows={[]} posMap={posMap} watchMeta={{}} mask={false} />)
    expect(screen.getByText('今日预估')).toBeTruthy()
    expect(screen.queryByTestId('today-focus-note')).toBeNull()
    expect(screen.getByTestId('today-focus').textContent).not.toContain('预估仅供参考')
    // 只有标题旁的 ⓘ 口径说明按钮(v1.13.3)，没有展开控件。
    expect(screen.getAllByRole('button').map((button) => button.getAttribute('aria-label'))).toEqual(['今日预估说明'])
    expect(screen.getByTestId('today-focus').querySelector('[aria-expanded]:not(.info-tip-btn)')).toBeNull()
  })
})

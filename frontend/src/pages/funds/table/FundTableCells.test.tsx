/** @vitest-environment jsdom */


import { fireEvent, render } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import type { Position } from '../../../api/types'
import type { FundsRow } from '../types'
import { pnlDisplay, renderCell, renderFundIdentity } from './FundTableCells'
import { moneyColumnStyle } from './moneyColumnStyle'

const fund = { code: '998208', name: '示例日本股票(QDII)A', region: 'QDII' } as unknown as FundsRow

const pos = {
  code: '998208',
  official_daily_pnl: -136.24,
  official_daily_pnl_status: 'confirmed_today',
  estimated_daily_pnl: -159.85,
  daily_pnl_error: 23.61,
} as unknown as Position

function renderToday(onOpenDailyPnl?: (f: FundsRow) => void) {
  return render(
    <table><tbody><tr>
      {renderCell('today', fund, pos, {
        watchMeta: {}, mask: false, profitAmt: false,
        riskFilter: null, toggleRisk: () => {}, onOpenDailyPnl,
      })}
    </tr></tbody></table>,
  )
}

describe('today 列误差角标与确认同在标签行', () => {
  it.each([false, true])('互认除息待核当天留空并说明，入账日模式 %s', (auto) => {
    const code = '968998', date = '2026-07-22'
    const p: Position = { ...pos, code, daily_ready: true, official_pending: 'dividend', official_nav_date: date,
      preview_kind: 'missing', preview_daily_pnl: null, preview_nav_date: date, estimated_daily_pnl: null,
      official_daily_pnl: null, daily_pnl_error: null, official_daily_pnl_status: 'missing',
      booking_preview: auto ? { date, target_nav_date: date, nav_dates: [], kind: 'missing', amount: null,
        complete: false, reason: 'official_pending', policy: { status: 'identified', lag: 0, sample_count: 3 } } : null,
    }
    const { container } = render(<table><tbody><tr>
      {renderCell('today', { ...fund, code }, p, { watchMeta: {}, mask: false, profitAmt: false,
        riskFilter: null, toggleRisk: () => {} })}
    </tr></tbody></table>)
    expect(container.querySelector('.cell-number')?.textContent).toBe('—分红待核')
    expect(container.querySelector('.tag-pnl-missing')?.getAttribute('title')).toContain(date)
  })

  it('误差角标与「确认」同在 .cell-pnl-tag-line(状态在前),金额独占首行', () => {
    const { container } = renderToday(() => {})
    const cell = container.querySelector('.cell-number')!
    expect(cell.firstChild?.textContent).toBe('-136.24')
    expect(Array.from(cell.children).map((el) => el.className)).toEqual(['cell-pnl-tag-line'])
    const line = cell.querySelector(':scope > .cell-pnl-tag-line')!
    // DOM 顺序状态在前(读屏先读「确认」);CSS row-reverse 让误差显示在确认左侧。
    expect(Array.from(line.children).map((el) => el.textContent)).toEqual(['确认', '收益误差 +23.61'])
    expect(line.textContent).not.toContain('-136.24')
  })

  it('误差按钮点击仍进「我的收益」(onOpenDailyPnl 透传不受合并影响)', () => {
    const open = vi.fn()
    const { container } = renderToday(open)
    fireEvent.click(container.querySelector('.cell-pnl-tag-line .tag-est-error')!)
    expect(open).toHaveBeenCalledWith(fund)
  })

  it('无 onOpenDailyPnl 时误差降级为 span,仍在标签行', () => {
    const { container } = renderToday(undefined)
    const line = container.querySelector('.cell-pnl-tag-line')!
    expect(line.querySelector('span.tag-est-error')).not.toBeNull()
    expect(line.querySelector('button')).toBeNull()
  })

  it('金额隐藏时误差角标同步脱敏', () => {
    const { container } = render(
      <table><tbody><tr>
        {renderCell('today', fund, pos, { watchMeta: {}, mask: true, profitAmt: false, riskFilter: null, toggleRisk: () => {} })}
      </tr></tbody></table>,
    )
    expect(container.querySelector('.tag-est-error')!.textContent).toBe('收益误差 ••••')
    expect(container.innerHTML).not.toContain('23.61')
  })

  it('列宽预留按同行两枚标签之和与各自内边距，并另给只按状态标签的一组', () => {
    const style = moneyColumnStyle({ [pos.code]: pos }, false, false) as Record<string, string | number>
    // 「确认」2em +「收益误差 +23.61」4 + 7×0.6 = 8.2em + 间距 0.4em；内边距 14px(状态) + 8px(误差)
    expect(style['--number-today-label']).toBe('10.6em')
    expect(style['--number-today-pad']).toBe('22px')
    expect(style['--number-today-label-single']).toBe('2em')
    expect(style['--number-today-pad-single']).toBe('14px')
    // 脱敏「收益误差 ••••」:4 + 0.6 + 4 个 U+2022(按 1em 计) = 8.6em,加「确认」2em 与间距 0.4em
    const masked = moneyColumnStyle({ [pos.code]: pos }, false, true) as Record<string, string | number>
    expect(masked['--number-today-label']).toBe('11em')
  })

  it('非官方确认行有误差字段也不显示误差角标，列宽仍按单枚预留', () => {
    const live = { ...pos, official_daily_pnl: null, official_daily_pnl_status: null } as unknown as Position
    const { container } = render(
      <table><tbody><tr>
        {renderCell('today', fund, live, { watchMeta: {}, mask: false, profitAmt: false, riskFilter: null, toggleRisk: () => {} })}
      </tr></tbody></table>,
    )
    expect(container.querySelector('.tag-est-error')).toBeNull()
    const style = moneyColumnStyle({ [live.code]: live }, false, false) as Record<string, string>
    expect(style['--number-today-label']).toBe('2em')
    expect(style['--number-today-pad']).toBe('14px')
  })
})

describe('持有收益列官方口径', () => {
  it('金额模式读取 pnl_rate × total_cost，不读取盘中估值或 market_val 差', () => {
    const display = pnlDisplay({
      ...pos,
      total_cost: 200,
      pnl_rate: 12.5,
      market_val: 9999,
      estimated_daily_pnl: 888,
      preview_daily_pnl: 777,
    } as Position, true, false)
    expect(display.text).toBe('25.00')
  })

  it('v1.15.3:后端算不出(unavailable，兼容值 0)时两种模式都显示「—」', () => {
    const unavailable = { ...pos, total_cost: 200, pnl_rate: 0, pnl_method: 'unavailable' } as Position
    expect(pnlDisplay(unavailable, true, false)).toEqual({ cls: 'flat', text: '—' })
    expect(pnlDisplay(unavailable, false, false)).toEqual({ cls: 'flat', text: '—' })
    // 真实的 0 照常显示
    expect(pnlDisplay({ ...unavailable, pnl_method: 'cost_based' }, false, false).text).toBe('0.00%')
  })
})

describe('status 列风险语义', () => {
  it('单纯波动使用中性 tag-wave,不复用风险 tag-warn', () => {
    const waveFund = {
      ...fund, region: 'A', anomaly: true, confidence: 'medium', confidence_reason: null,
    } as unknown as FundsRow
    const { container } = render(
      <table><tbody><tr>
        {renderFundIdentity(waveFund, undefined, {
          watchMeta: {}, mask: false, profitAmt: false,
          riskFilter: null, toggleRisk: () => {},
        }, false, true)}
      </tr></tbody></table>,
    )
    expect(container.querySelector('.tag-wave')?.textContent).toBe('波动')
    expect(container.querySelector('.tag-warn')).toBeNull()
  })
})

describe('基金名称下的 QDII 标签', () => {
  it.each([false, true])('保留跨境状态与筛选，关闭状态后仍看到原标签（主动=%s）', (active) => {
    const f = { ...fund, active_qdii: active, confidence: 'low', model_confidence: 'low' } as FundsRow
    const deps = { watchMeta: { [fund.code]: { has_position: true, desc: '', group: '', dca: null, tags: ['QDII', 'QDII科技'] } },
      mask: false, profitAmt: false, riskFilter: null, toggleRisk: vi.fn() }
    const identity = (showStatus: boolean) => <table><tbody><tr>{renderFundIdentity(f, pos, deps, true, showStatus)}</tr></tbody></table>
    const { container, rerender } = render(identity(true))
    expect(container.querySelector('.cell-identity-tags')?.textContent).toBe('QDII科技')
    expect(container.querySelector('.tag-low')?.textContent).toBe('低可信')
    const badge = container.querySelector('.tag-qdii')!
    expect(badge.textContent).toBe(active ? 'QDII ⚠' : 'QDII')
    if (active) {
      fireEvent.click(badge)
      expect(deps.toggleRisk).toHaveBeenCalledWith('qdii')
    }
    rerender(identity(false))
    expect(container.querySelector('.cell-identity-tags')?.textContent).toBe('QDII · QDII科技')
  })
})

describe('持仓类列在未持仓行的占位', () => {
  it('分组混排时未持仓行显示弱化的「不适用」占位，持仓行照常渲染', () => {
    const deps = { watchMeta: {}, mask: false, profitAmt: true, riskFilter: null, toggleRisk: () => {} }
    const { container } = render(
      <table><tbody><tr>
        {renderCell('market_val', fund, undefined, deps)}
        {renderCell('today', fund, undefined, deps)}
        {renderCell('est_rate', fund, undefined, deps)}
      </tr></tbody></table>,
    )
    const [marketVal, today, rate] = Array.from(container.querySelectorAll('td'))
    expect(marketVal.className).toContain('cell-na')
    expect(marketVal.className).toContain('col-market_val')
    expect(marketVal.getAttribute('title')).toBe('未持仓，不适用')
    expect(today.className).toContain('cell-na')
    expect(rate.className).not.toContain('cell-na')
    expect(rate.querySelector('.cell-valuation-date')?.textContent).toContain('净值日')
  })
})

describe('v1.12.16 D02 清仓行补充「计入今日预估」', () => {
  const clearedFund = { code: '160213', name: '国泰纳斯达克100', region: 'QDII' } as unknown as FundsRow
  const clearedPos = (o: Partial<Position> = {}) => ({
    code: '160213', cleared_today: true, shares: 0, market_val: 0, total_cost: 0,
    estimated_daily_pnl: null, official_daily_pnl: null,
    preview_kind: 'cleared', preview_daily_pnl: 16.75, preview_nav_date: '2026-09-11',
    ...o,
  }) as unknown as Position
  const renderClearedToday = (p: Position, mask = false) => render(
    <table><tbody><tr>
      {renderCell('today', clearedFund, p, {
        watchMeta: {}, mask, profitAmt: false, riskFilter: null, toggleRisk: () => {},
      })}
    </tr></tbody></table>,
  )

  it('主值仍为「—」,下方补一行计入今日预估的金额与净值日', () => {
    const { container } = renderClearedToday(clearedPos())
    const td = container.querySelector('td')!
    expect(td.querySelector('.cell-number')?.firstChild?.textContent).toBe('—')
    expect(td.querySelector('.tag-pnl-cleared')?.getAttribute('title')).toContain('计入今日预估')
    const note = td.querySelector('.cell-cleared-preview')!
    expect(note.textContent).toBe('计入今日预估 +16.75 · 净值日 09-11')
    expect(note.getAttribute('title')).toContain('2026-09-11')
    expect(note.getAttribute('title')).not.toContain('16.75')
  })

  it('金额隐藏时补充行同步脱敏，页面不出现金额', () => {
    const { container } = renderClearedToday(clearedPos(), true)
    expect(container.querySelector('.cell-cleared-preview')!.textContent).toBe('计入今日预估 •••• · 净值日 09-11')
    expect(container.innerHTML).not.toContain('16.75')
  })

  it.each([
    { name: '官方主值优先', values: { official_daily_pnl: -12345.67, estimated_daily_pnl: 999 }, mask: false, text: '-12,345.67' },
    { name: '预估主值', values: { estimated_daily_pnl: 12345.67 }, mask: false, text: '+12,345.67' },
    { name: '缺少主值', values: {}, mask: false, text: '—' },
    { name: '金额脱敏', values: { official_daily_pnl: -12345.67 }, mask: true, text: '••••' },
  ])('$name 的金额、标签与列宽预留一致', ({ values, mask, text }) => {
    const p = clearedPos(values)
    const { container } = renderClearedToday(p, mask)
    const cell = container.querySelector('.cell-number')!
    expect(cell.firstChild?.textContent).toBe(text)
    expect(cell.querySelector('.tag-pnl-cleared')?.textContent).toBe('今日已卖')
    const style = moneyColumnStyle({ [p.code]: p }, false, mask) as Record<string, string | number>
    expect(parseFloat(String(style['--number-today']))).toBeGreaterThanOrEqual(text.length)
    expect(style['--number-today-label']).toBe('4em')
  })

  it('行内已有主值或预览缺失时不补', () => {
    const withMain = renderClearedToday(clearedPos({ official_daily_pnl: 12 }))
    expect(withMain.container.querySelector('.cell-cleared-preview')).toBeNull()
    withMain.unmount()
    const missing = renderClearedToday(clearedPos({ preview_daily_pnl: null }))
    expect(missing.container.querySelector('.cell-cleared-preview')).toBeNull()
  })
})

describe('today 列：最近确认 / 待披露带所属净值日', () => {
  it('最近确认的金额在标签里写明所属净值日，今日确认不带日期', () => {
    const echo = {
      code: '998208', official_daily_pnl: null, estimated_daily_pnl: 48.65,
      estimated_daily_pnl_status: 'echo_official', estimated_daily_pnl_time: '2025-04-17',
    } as unknown as Position
    const deps = { watchMeta: {}, mask: false, profitAmt: false, riskFilter: null, toggleRisk: () => {} }
    const { container, rerender } = render(<table><tbody><tr>{renderCell('today', fund, echo, deps)}</tr></tbody></table>)
    expect(container.querySelector('td .tag')!.textContent).toBe('最近确认 04-17')
    rerender(<table><tbody><tr>{renderCell('today', fund, pos, deps)}</tr></tbody></table>)
    expect(container.querySelector('td .tag')!.textContent).toBe('确认')
  })
})

describe('today 列宽预留含最近确认日期', () => {
  it('标签带净值日时预留宽度按实际文字估算', () => {
    const echo = {
      code: '998208', official_daily_pnl: null, estimated_daily_pnl: 48.65,
      estimated_daily_pnl_status: 'echo_official', estimated_daily_pnl_time: '2025-04-17',
    } as unknown as Position
    const style = moneyColumnStyle({ [echo.code]: echo }, false, false) as Record<string, string | number>
    expect(style['--number-today-label']).toBe('7.6em')
  })
})

describe('today 列：状态标签在金额下方另起一行(v1.12.35)', () => {
  const deps = { watchMeta: {}, mask: false, profitAmt: false, riskFilter: null, toggleRisk: () => {} }
  const live = {
    code: '998208', official_daily_pnl: null, estimated_daily_pnl: -127.35,
    estimated_daily_pnl_status: 'live_row', estimated_daily_pnl_time: '2025-04-18 13:30',
  } as unknown as Position
  const renderTodayCell = (p: Position, onOpenDailyPnl?: (f: FundsRow) => void) => render(
    <table><tbody><tr>{renderCell('today', fund, p, { ...deps, onOpenDailyPnl })}</tr></tbody></table>,
  )

  it.each([
    ['按钮标签', () => {}],
    ['纯展示标签', undefined],
  ] as const)('%s:金额独占首行，标签在其后的 .cell-pnl-tag-line 内', (_name, open) => {
    const { container } = renderTodayCell(live, open)
    const cell = container.querySelector('.cell-number')!
    expect(cell.firstChild?.textContent).toBe('-127.35')
    const line = cell.querySelector(':scope > .cell-pnl-tag-line')!
    expect(line.querySelector('.tag')!.textContent).toBe('实时')
    expect(line.textContent).not.toContain('-127.35')
    expect(cell.querySelector(':scope > .tag')).toBeNull()
  })

  it('今日已卖同样在金额下方，清仓说明在标签行之后；误差并入标签行', () => {
    const cleared = {
      code: '160213', cleared_today: true, shares: 0, market_val: 0, total_cost: 0,
      estimated_daily_pnl: null, official_daily_pnl: null,
      preview_kind: 'cleared', preview_daily_pnl: 16.75, preview_nav_date: '2026-09-11',
    } as unknown as Position
    const { container } = renderTodayCell(cleared)
    const cell = container.querySelector('.cell-number')!
    const children = Array.from(cell.children).map((el) => el.className)
    expect(children).toEqual(['cell-pnl-tag-line', 'cell-cleared-preview'])
    expect(cell.querySelector('.cell-pnl-tag-line .tag-pnl-cleared')!.textContent).toBe('今日已卖')

    const confirmed = renderToday(() => {}).container.querySelector('.cell-number')!
    expect(Array.from(confirmed.children).map((el) => el.className)).toEqual(['cell-pnl-tag-line'])
  })

  it('没有状态时不渲染空的标签行', () => {
    const { container } = renderTodayCell({ code: '998208', official_daily_pnl: null, estimated_daily_pnl: null } as unknown as Position)
    expect(container.querySelector('.cell-pnl-tag-line')).toBeNull()
    expect(container.querySelector('.cell-number')?.textContent).toBe('—')
  })
})

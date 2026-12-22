/** @vitest-environment jsdom */
// v1.12.16 #12:分组卡 / 市场上下文条的持有收益 —— 部分缺失标「部分确认」,全部缺失显示「—」,不按 0 合计。
import { cleanup, render } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import type { Position, ValuationFund } from '../api/types'
import MarketSummaryBar from '../pages/funds/MarketSummaryBar'
import type { WatchMeta } from '../pages/funds/types'
import SummaryView from './SummaryView'

afterEach(() => cleanup())

const fund = (code: string): ValuationFund => ({ code, name: code, est_rate: 0.5, market_group: 'A股' } as unknown as ValuationFund)
const meta = (group: string): WatchMeta => ({ has_position: true, desc: '', tags: [], group, dca: null, market_group: 'A股' })
const held = (code: string, o: Partial<Position> = {}): Position => ({
  code, name: code, shares: 100, cost: 1, nav: 1.1, market_val: 110, total_cost: 100,
  pnl_rate: 10, weight_pct: 50, holding_days: 30, ...o,
} as Position)

function renderGroup(posMap: Record<string, Position>, mask = false) {
  return render(
    <SummaryView rows={[fund('A'), fund('B')]} posMap={posMap}
      watchMeta={{ A: meta('观察'), B: meta('观察') }} groups={['观察']} marketGroups={[]}
      mask={mask} onPick={() => {}} />,
  )
}

function pnlCell(container: HTMLElement): HTMLElement {
  const cell = Array.from(container.querySelectorAll('.sum-cell')).find((el) => el.textContent?.startsWith('持有收益'))
  return cell as HTMLElement
}

describe('SummaryView 分组卡持有收益覆盖', () => {
  it('合计收益率显示为 0.00% 时不跟着金额着色', () => {
    const { container } = renderGroup({ A: held('A', { pnl_rate: -0.004, total_cost: 1_000_000, market_val: 1_000_000 }) })
    const pct = pnlCell(container).querySelector('.sum-pct')!
    expect([pct.textContent, pct.classList.contains('flat')]).toEqual(['0.00%', true])
    expect(pct.parentElement!.classList.contains('down')).toBe(true)
  })

  it('部分持仓缺可用持有收益：金额只含有值者，标「部分确认」并说明缺失只数', () => {
    const { container } = renderGroup({ A: held('A'), B: held('B', { pnl_rate: 0, pnl_method: 'unavailable' }) })
    const cell = pnlCell(container)
    expect(cell.textContent).toContain('+10.00')
    expect(cell.textContent).toContain('+10.00%')
    const tag = cell.querySelector('.sum-pnl-partial')!
    expect(tag.textContent).toBe('部分确认')
    expect(tag.getAttribute('title')).toContain('1 只持仓')
  })

  it('持仓全部缺失 → 显示「—」,金额隐藏时也不显示脱敏占位', () => {
    const posMap = { A: held('A', { pnl_rate: null }), B: held('B', { pnl_rate: 0, pnl_method: 'unavailable' }) }
    for (const mask of [false, true]) {
      const { container, unmount } = renderGroup(posMap, mask)
      const cell = pnlCell(container)
      expect(cell.textContent).toBe('持有收益（官方）—')
      expect(cell.querySelector('.sum-pnl-partial')).toBeNull()
      unmount()
    }
  })

  it('全部有效时不标「部分确认」', () => {
    const { container } = renderGroup({ A: held('A'), B: held('B') })
    const cell = pnlCell(container)
    expect(cell.textContent).toContain('+20.00')
    expect(cell.querySelector('.sum-pnl-partial')).toBeNull()
  })
})

describe('MarketSummaryBar 持有收益覆盖', () => {
  const render_ = (posMap: Record<string, Position>) => render(
    <MarketSummaryBar rows={[fund('A'), fund('B')]} posMap={posMap}
      watchMeta={{ A: meta(''), B: meta('') }} market="A股" onClose={() => {}} />,
  )

  it('部分确认与全部缺失同汇总页卡片口径', () => {
    const partial = render_({ A: held('A'), B: held('B', { pnl_rate: null }) })
    expect(partial.container.querySelector('.sum-pnl-partial')?.textContent).toBe('部分确认')
    partial.unmount()
    const missing = render_({ A: held('A', { pnl_rate: null }), B: held('B', { pnl_rate: null }) })
    const kv = Array.from(missing.container.querySelectorAll('.asset-kv')).find((el) => el.textContent?.startsWith('持有收益'))!
    expect(kv.textContent).toBe('持有收益—')
  })
})

describe('Review R1:份额 > 0 却没有持仓行的基金(从未取到官方净值)', () => {
  it('汇总页市场卡与分组卡都标「部分确认」', () => {
    // N 只在 watchlist(has_position)里：没有估值行，也没有持仓行
    const { container } = render(
      <SummaryView rows={[fund('A')]} posMap={{ A: held('A') }}
        watchMeta={{ A: meta('观察'), N: meta('观察') }} groups={['观察']} marketGroups={['A股']}
        onPick={() => {}} />,
    )
    const partials = Array.from(container.querySelectorAll('.sum-pnl-partial'))
    expect(partials.length).toBe(2)
    for (const tag of partials) expect(tag.getAttribute('title')).toContain('1 只持仓')
    // 只数含 N：市场卡与分组卡都是 A + N 两只，与「另有 1 只尚无官方净值」一致
    expect(Array.from(container.querySelectorAll('.sum-n')).map((el) => el.textContent)).toEqual(['2 只', '2 只'])
  })

  it('市场上下文条同样标「部分确认」', () => {
    const { container } = render(
      <MarketSummaryBar rows={[fund('A')]} posMap={{ A: held('A') }}
        watchMeta={{ A: meta(''), N: meta('') }} market="A股" onClose={() => {}} />,
    )
    expect(container.querySelector('.sum-pnl-partial')?.textContent).toBe('部分确认')
  })
})

describe('尚无官方净值的持仓:账户资产标注', () => {
  function assetsCell(container: HTMLElement): HTMLElement {
    return container.querySelector('.sum-assets') as HTMLElement
  }

  it('部分持仓尚无官方净值 → 账户资产标「部分确认」并说明未计入', () => {
    const { container } = renderGroup({ A: held('A') })   // B 在 watchlist(has_position)里，没有持仓行
    const tag = assetsCell(container).querySelector('.asset-partial')!
    expect(tag.textContent).toBe('部分确认')
    expect(tag.getAttribute('title')).toContain('未计入账户资产与持有收益')
  })

  it('本卡持仓都尚无官方净值 → 账户资产与持有收益都显示「—」', () => {
    const { container } = renderGroup({})
    expect(assetsCell(container).textContent).toBe('—')
    expect(pnlCell(container).textContent).toBe('持有收益（官方）—')
  })
})

describe('SummaryView 今日百分比', () => {
  it('v1.13.3:市场卡只写资产与持有收益，今日金额收进今日预估卡；分组卡今日百分比只显示数值，「对组合贡献」收进悬停', () => {
    const posMap = { A: held('A', { preview_daily_pnl: 5, preview_kind: 'live', preview_nav_date: '2026-10-16' } as Partial<Position>) }
    const { container } = render(
      <SummaryView rows={[fund('A')]} posMap={posMap} watchMeta={{ A: meta('观察') }} groups={['观察']}
        marketGroups={['A股']} onPick={() => {}} portfolioTotalCost={1000} />,
    )
    const marketCard = container.querySelector('.sum-card-market')!
    expect(Array.from(marketCard.querySelectorAll('.sum-cell')).map((el) => el.querySelector('.sum-k')?.textContent)).toEqual(['持有收益（官方）'])
    const groupCard = container.querySelector('.sum-card:not(.sum-card-market)')!
    const today = Array.from(groupCard.querySelectorAll('.sum-cell')).find((el) => el.textContent?.startsWith('今日预估'))!
    expect(today.textContent).toContain('+5.00')
    const pct = today.querySelector('.sum-pct')!
    expect(pct.textContent).toBe('+0.50%')
    expect(pct.getAttribute('title')).toContain('对组合贡献')
    // v1.12.40:市场卡不再显示「账户资产」标签
    expect(container.querySelector('.sum-mid .sum-k')).toBeNull()
  })
})

describe('SummaryView 市场卡持仓占比', () => {
  const two = () => {
    const rows = [fund('A'), { ...fund('Q'), market_group: '海外' } as ValuationFund]
    const posMap = { A: held('A', { market_val: 300 }), Q: held('Q', { market_val: 100 }) }
    const watchMeta = { A: meta('观察'), Q: { ...meta('观察'), market_group: '海外' } as WatchMeta }
    return { rows, posMap, watchMeta }
  }

  it('v1.13.3:两个市场时各市场卡写「持仓占比」并画占比条(合计 100%)；分组卡保留占比文字', () => {
    const { rows, posMap, watchMeta } = two()
    const { container } = render(
      <SummaryView rows={rows} posMap={posMap} watchMeta={watchMeta} groups={['观察']} marketGroups={['A股', '海外']} onPick={() => {}} />,
    )
    const lines = Array.from(container.querySelectorAll('.sum-card-market .sum-share-line'))
    expect(lines.map((line) => line.querySelector('.sum-share')!.textContent)).toEqual(['持仓占比 75.0%', '持仓占比 25.0%'])
    expect(lines.map((line) => Number.parseFloat((line.querySelector('.sum-share-bar > span') as HTMLElement).style.width))).toEqual([75, 25])
    expect(container.querySelector('.sum-dist-bar')).toBeNull()
    expect(container.querySelector('.sum-card:not(.sum-card-market) .sum-share')!.textContent).toBe('占 100.0%')
    // 市场卡带识别图标：A股柱状图、海外地球。
    expect(Array.from(container.querySelectorAll('.sum-card-market .sum-icon svg')).map((svg) => svg.getAttribute('data-icon'))).toEqual(['chart', 'globe'])
  })

  it('只有一个市场时不画占比条', () => {
    const { container } = render(
      <SummaryView rows={[fund('A')]} posMap={{ A: held('A') }} watchMeta={{ A: meta('观察') }} groups={[]} marketGroups={['A股']} onPick={() => {}} />,
    )
    expect(container.querySelector('.sum-share-line')).toBeNull()
    expect(container.querySelector('.sum-card-market .sum-share')).toBeNull()
  })
})

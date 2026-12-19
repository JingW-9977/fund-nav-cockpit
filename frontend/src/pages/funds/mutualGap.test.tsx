/** @vitest-environment jsdom */
// 互认份额缺官方涨跌幅或不出估值时，表格、卡片、手机列表与详情各自写明原因：
// 分红待核 / 证据不足 / 只有单位净值 / 参照指数待核。行字段形状与后端 `_mutual_row_fields` 一致。
import { cleanup, render } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'

import type { ValuationFund } from '../../api/types'
import FundCard from '../../components/FundCard'
import { mutualGap, mutualRateMissing } from '../../format'
import { deriveRowStatus } from './rowStatus'
import FundsMobileList from './table/FundsMobileList'
import { renderCell } from './table/FundTableCells'
import type { FundsRow } from './types'

afterEach(() => cleanup())

const DAY = '2025-01-06'

// 后端对涨幅待核的份额：actual 有净值、rate 为 null；行上带 nav_only=false 与 official_pending。
const mutual = (o: Partial<FundsRow> = {}): FundsRow => ({
  code: '968998', name: '示例环球人民币对冲分派', region: 'MRF', market_group: '海外',
  effective_date: '20250106', est_rate: null, est_nav: null, est_source: '官方', est_time: null,
  confidence: null, anomaly: null, candidates: [],
  actual: { date: DAY, nav: 1.21, rate: null, ljjz: null },
  nav_only: false, daily_ready: false, official_pending: null,
  ...o,
} as unknown as FundsRow)

const cell = (f: FundsRow) => render(
  <table><tbody><tr>
    {renderCell('est_rate', f, undefined, { watchMeta: {}, mask: false, profitAmt: false, riskFilter: null, toggleRisk: () => {} })}
  </tr></tbody></table>,
).container.querySelector('td')!

describe('mutualGap 只读后端行字段', () => {
  it('四种原因互相区分，涨幅待核优先于参照指数待核', () => {
    expect(mutualGap(mutual({ official_pending: 'dividend' }))).toBe('dividend')
    expect(mutualGap(mutual({ official_pending: 'coverage', daily_ready: true }))).toBe('coverage')
    expect(mutualGap(mutual({ nav_only: true, actual: { nav_only: true, date: DAY, nav: 1.21 } }))).toBe('nav_only')
    expect(mutualGap(mutual({ est_rate: -0.35, actual: { date: DAY, nav: 1.21, rate: -0.35 } }))).toBe('unanchored')
    expect(mutualGap(mutual({ est_rate: 0.5, daily_ready: true }))).toBeNull()
    // 普通基金不受影响，哪怕带了同名字段。
    expect(mutualGap({ code: '990001', official_pending: 'dividend', nav_only: true })).toBeNull()
    expect(mutualRateMissing({ code: '990001', est_rate: null })).toBe(false)
  })
})

describe('桌面表格涨跌幅列', () => {
  it('分红待核、证据不足、只有单价：横线加净值日与原因，原因说明在悬停里', () => {
    const dividend = cell(mutual({ official_pending: 'dividend' }))
    expect(dividend.textContent).toBe(`—净值日 ${DAY} · 分红待核`)
    expect(dividend.getAttribute('title')).toContain('分红上对不上')
    const coverage = cell(mutual({ official_pending: 'coverage' }))
    expect(coverage.textContent).toBe(`—净值日 ${DAY} · 证据不足`)
    expect(coverage.getAttribute('title')).toContain('还没取全')
    const only = cell(mutual({ nav_only: true, actual: { nav_only: true, date: DAY, nav: 1.21 } }))
    expect(only.textContent).toBe(`—净值日 ${DAY} · 只有单位净值`)
    expect(only.textContent).not.toContain('1.21')
  })

  it('官方记录完整、参照指数待核：照常显示带正负号的官方涨跌幅并标原因', () => {
    const td = cell(mutual({ est_rate: -0.35, actual: { date: DAY, nav: 1.21, rate: -0.35 } }))
    expect(td.textContent).toBe(`-0.35%净值日 ${DAY} · 参照指数待核`)
    expect(td.getAttribute('title')).toContain('参照指数还没核实')
  })

  it('已登记参照指数、正在估值的份额与普通基金一样不挂原因', () => {
    const td = cell(mutual({ est_rate: 0.5, est_source: '拟合(海外)', daily_ready: true, official_pending: 'coverage' }))
    expect(td.textContent).toBe(`+0.50%净值日 ${DAY}`)
    const plain = cell({ code: '990001', name: '示例', est_rate: 1.2, est_source: '拟合', effective_date: '20250106' } as unknown as FundsRow)
    expect(plain.textContent).toBe(`+1.20%净值日 ${DAY}`)
    expect(plain.hasAttribute('title')).toBe(false)
  })
})

describe('卡片与手机列表同口径', () => {
  it('卡片涨跌幅位置放「—」，原因与单位净值写在下方', () => {
    const { container } = render(<FundCard fund={mutual({ official_pending: 'dividend' }) as unknown as ValuationFund} hasPosition={false} onOpenDetail={() => {}} />)
    expect(container.querySelector('.fc-est-rate')!.textContent).toBe('—')
    const meta = container.querySelector('.fc-est-meta')!.textContent
    expect(meta).toContain('分红待核')
    expect(meta).toContain('净值日 01-06')
    expect(meta).toContain('单位净值 1.2100')
  })

  it('只有单价的份额不再把净值写在涨跌幅位置', () => {
    const f = mutual({ nav_only: true, actual: { nav_only: true, date: DAY, nav: 1.2345 } })
    const { container } = render(<FundCard fund={f as unknown as ValuationFund} hasPosition={false} onOpenDetail={() => {}} />)
    expect(container.querySelector('.fc-est-rate')!.textContent).toBe('—')
    expect(container.querySelector('.fc-est-meta')!.textContent).toContain('只有单位净值')
  })

  it('手机列表：涨跌幅位置写「—」、原因、净值日和净值', () => {
    const { container } = render(<FundsMobileList sorted={[mutual({ official_pending: 'coverage' })]} posMap={{}} mask={false}
      onSelect={() => {}} onOpenAction={() => {}} />)
    const estimate = container.querySelector('.mrow-estimate')!
    // 原因单独一段(窄屏下不参与省略)，净值日和单位净值各占一行。
    expect(estimate.querySelector('.mrow-caption-label')!.textContent).toBe('官方涨跌幅')
    expect(estimate.querySelector('.mrow-caption-reason')!.textContent).toBe('证据不足')
    expect(estimate.querySelector('.mrow-rate')!.textContent).toBe('—')
    expect([...estimate.querySelectorAll('.mrow-time')].map((node) => node.textContent)).toEqual(['净值日 01-06', '净值 1.2100'])
  })
})

describe('主动管理的互认份额挂指数近似风险提示', () => {
  it('后端标了 active_qdii 且模型误差大时挂「互认 ⚠」，不挂 QDII 归属标', () => {
    const f = mutual({ est_rate: 0.5, daily_ready: true, active_qdii: true, fit_mae: 0.8, est_source: '拟合(海外)' })
    const all = deriveRowStatus(f, undefined).all
    const badge = all.find((b) => b.kind === 'qdii_alpha')
    expect(badge?.label).toBe('互认 ⚠')
    expect(badge?.riskKey).toBe('qdii')
    expect(all.some((b) => b.kind === 'qdii')).toBe(false)
    expect(deriveRowStatus({ ...f, active_qdii: false }, undefined).all.some((b) => b.kind === 'qdii_alpha')).toBe(false)
  })
})

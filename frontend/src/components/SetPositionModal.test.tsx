/** @vitest-environment jsdom */
import { MaskContext } from './MaskContext'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import SetPositionModal, { convertHoldingValue, convertUnitCost, expandExponent } from './SetPositionModal'
import { ApiError } from '../api/client'
import { bjtDateDaysAgo } from '../businessDate'

const bjtToday = () => bjtDateDaysAgo(0)

const apiGet = vi.fn()
const apiPost = vi.fn()
const apiPut = vi.fn()
// v1.14.2:调整持仓的 PUT 多带一个写入前提 expected(折算所依据的持仓)。既有用例断言的是写入字段本身，
// 这里把 expected 拆到单独的 spy;「折算依据」一组用例专门核对它。
const apiPutBasis = vi.fn()
vi.mock('../api/client', () => ({
  api: {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
    put: (url: string, body?: Record<string, unknown>) => {
      if (body && 'expected' in body) {
        const { expected, ...rest } = body
        apiPutBasis(url, expected)
        return apiPut(url, rest)
      }
      return apiPut(url, body)
    },
  },
  // 构造签名与真实 ApiError 一致:(status, message)
  ApiError: class extends Error {
    status: number
    constructor(status: number, message: string) { super(message); this.status = status }
  },
}))

const NAV_PAYLOAD = {
  code: '000001', date_range: '',
  nav_list: [
    { date: '2026-10-08', nav: 1.2, daily_return_pct: null, return_pct: 0 },
    { date: '2026-10-09', nav: 1.25, daily_return_pct: 4.1667, return_pct: 4.1667 },
  ],
}

// 虚构持仓保留原始成本精度，用于区分显示舍入与提交金额。
const HELD = {
  shares: 1250.75, total_cost: 4323.57884175, nav: 2.8000, holding_days: 37,
  pnl_rate: -18.99997367499144437221942097, pnl_method: 'cost_based',
}
const HELD_NAV = { nav: '2.8000', date: '2026-10-26' }

beforeEach(() => {
  apiGet.mockReset(); apiPost.mockReset(); apiPut.mockReset(); apiPutBasis.mockReset()
  apiGet.mockResolvedValue(NAV_PAYLOAD)
  apiPost.mockResolvedValue({}); apiPut.mockResolvedValue({})
})
afterEach(cleanup)

async function renderModal(onDone: (summary?: string, info?: { groupFailed?: boolean }) => void = () => {}, extra: Record<string, unknown> = {}) {
  render(<SetPositionModal code="000001" name="华夏成长" onClose={() => {}} onDone={onDone} {...extra} />)
  await screen.findByText(/最新净值|暂取不到最新净值/)
}

function renderHeld(position: Record<string, unknown> = HELD, handlers: { onClose?: () => void; onDone?: () => void } = {}, nav = HELD_NAV) {
  render(<SetPositionModal code="000001" name="华夏成长" position={position as never} officialNav={nav}
    onClose={handlers.onClose ?? (() => {})} onDone={handlers.onDone ?? (() => {})} />)
}

// 分红修正样例:100 份、成本 100、官净 1.2、含分红收益率 30% → 持有收益 30,每份价值 1.3(每份分红 0.1)。
const DIV_HELD = { shares: 100, total_cost: 100, nav: 1.2, pnl_rate: 30, pnl_method: 'dividend_adjusted' }
const DIV_NAV = { nav: '1.2', date: '2026-10-26' }

/** 对照表某行的 [当前, 保存后] 文本。 */
function compareRow(label: string): [string, string] {
  const row = within(screen.getByTestId('setpos-compare')).getByText(label).closest('tr') as HTMLElement
  const cells = row.querySelectorAll('td')
  return [cells[0].textContent ?? '', cells[1].textContent ?? '']
}

it('对照表的收益率按显示结果着色，持有收益按金额着色', async () => {
  renderHeld({ shares: 1_000_000, total_cost: 1_000_000, nav: 0.99996, pnl_rate: -0.004 }, {}, { nav: '0.99996', date: '2026-10-26' })
  const cls = (label: string) => within(screen.getByTestId('setpos-compare')).getByText(label).closest('tr')!.querySelector('td')!
  expect([cls('收益率').textContent, cls('收益率').className]).toEqual(['0.00%', 'flat'])
  expect([cls('持有收益').textContent, cls('持有收益').className]).toEqual(['-40.00', 'down'])
  // 改了份额，保存后的收益要由后端重算:「待重算」不带涨跌颜色
  fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '2000000' } })
  for (const label of ['持有收益', '收益率']) {
    const after = cls(label).nextElementSibling!
    expect([after.textContent, after.classList.contains('flat')]).toEqual(['待重算', true])
  }
})

describe('expandExponent 科学计数写法展开成普通十进制文本', () => {
  it.each([
    ['1e-7', '0.0000001'], ['1.5e-7', '0.00000015'], ['2.5E-7', '0.00000025'], ['1e-07', '0.0000001'],
    ['1e+21', '1000000000000000000000'], ['1.5e+21', '1500000000000000000000'], ['1.25e2', '125'],
    ['12.5e-1', '1.25'], ['1.e3', '1000'], ['-3e-3', '-0.003'], ['+4e0', '4'], ['0e-5', '0.00000'],
    ['100', '100'], ['0.01', '0.01'], ['', ''], ['abc', 'abc'], ['1e', '1e'], ['e5', 'e5'], ['Infinity', 'Infinity'],
    ['1e999', '1e999'],
  ])('%s → %s', (input, expected) => {
    expect(expandExponent(input)).toBe(expected)
  })

  it('展开只挪小数点，数值不变(与 JS 自己的解析结果逐个相等)', () => {
    for (const n of [1e-7, 1.5e-7, 9.999999e-7, 1.2345678e-10, 1e21, 1.7976931348623157e22, 5e-324]) {
      const plain = expandExponent(String(n))
      expect(/^[0-9.]+$/.test(plain)).toBe(true)
      expect(Number(plain)).toBe(n)
    }
  })
})

describe('convertHoldingValue 按持有金额折算', () => {
  it('份额 = 金额 ÷ 官方净值(2 位,四舍六入五成双),成本 = 金额 − 收益', () => {
    expect(convertHoldingValue('1000', '-50', '1.25')).toEqual({ shares: '800.00', totalCost: '1050' })
    expect(convertHoldingValue('10000.5', '320.25', '1.2345')).toEqual({ shares: '8100.85', totalCost: '9680.25' })
  })
  it('持有收益留空按 0', () => {
    expect(convertHoldingValue('1000', '', '1.25')).toEqual({ shares: '800.00', totalCost: '1000' })
  })
  it('拒绝非正金额、非法收益与收益不小于金额', () => {
    expect(convertHoldingValue('0', '', '1.25')).toEqual({ error: '持有金额需为大于 0 的数字' })
    expect(convertHoldingValue('1e3', '', '1.25')).toEqual({ error: '持有金额需为大于 0 的数字' })
    expect(convertHoldingValue('1000', 'abc', '1.25')).toEqual({ error: '持有收益需为数字(亏损填负数)' })
    expect(convertHoldingValue('100', '100', '1.25')).toEqual({ error: '持有金额减去持有收益后的成本需大于 0' })
  })
})

describe('已收现金分红参与折算(v1.12.59)', () => {
  it('原始投入 = 摊薄成本 + 分红,摊薄成本可为负,原始投入须为正', () => {
    expect(convertUnitCost('100', '-0.2', '120')).toEqual({ shares: '100.00', totalCost: '100.00000000' })
    expect(convertUnitCost('100', '-0.2', null)).toEqual({ error: '成本价需为大于 0 的数字' })
    expect(convertUnitCost('100', '-1.2', '120')).toEqual({ error: '份额 × 成本价 + 已收现金分红需大于 0' })
    expect(convertHoldingValue('100', '120', '1', '120')).toEqual({ shares: '100.00', totalCost: '100' })
    expect(convertHoldingValue('100', '220', '1', '120')).toEqual({ error: '持有金额 − 持有收益 + 已收现金分红需大于 0' })
  })
})

describe('convertUnitCost 按份额 + 成本价折算', () => {
  it('总成本 = 份额(2 位)× 成本价,十进制定点不引入浮点尾差', () => {
    expect(convertUnitCost('3', '0.1')).toEqual({ shares: '3.00', totalCost: '0.30000000' })
    expect(convertUnitCost('1250.75', '3.62')).toEqual({ shares: '1250.75', totalCost: '4527.71500000' })
  })
  it('份额先按后端精度五成双取 2 位再乘', () => {
    expect(convertUnitCost('100.005', '1')).toEqual({ shares: '100.00', totalCost: '100.00000000' })
    expect(convertUnitCost('100.015', '1')).toEqual({ shares: '100.02', totalCost: '100.02000000' })
  })
  it('拒绝非正份额 / 成本价与科学计数', () => {
    expect(convertUnitCost('0.004', '1')).toEqual({ error: '持仓份额需为大于 0 的数字' })
    expect(convertUnitCost('100', '0')).toEqual({ error: '成本价需为大于 0 的数字' })
    expect(convertUnitCost('100', '1e-308')).toEqual({ error: '成本价需为大于 0 的数字' })
    expect(convertUnitCost('0.01', '0.000000001')).toEqual({ error: '份额乘成本价后的持仓成本过小' })
  })
})

describe('SetPositionModal 录入持仓(金额 + 收益为默认)', () => {
  it('取最新官方净值并按持有金额 + 持有收益保存份额与成本', async () => {
    const onDone = vi.fn()
    await renderModal(onDone)
    expect(apiGet).toHaveBeenCalledWith('/api/funds/000001/nav-history?days=30')
    expect(screen.getByText('录入持仓 · 华夏成长')).toBeTruthy()
    expect(screen.getByText('最新净值 1.2500 · 净值日 10-09')).toBeTruthy()
    expect(screen.queryByTestId('setpos-compare')).toBeNull()
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    fireEvent.change(screen.getByLabelText('持有收益(元)'), { target: { value: '-50' } })
    expect(screen.getByTestId('setpos-preview').textContent).toBe('折合 800.00 份 · 持仓成本 1,050.00 元')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '800.00', total_cost: '1050', created: undefined }))
    expect(onDone).toHaveBeenCalledWith('✓ 已更新持仓 华夏成长')
  })

  it('成本不为正时拦截,不发请求', async () => {
    await renderModal()
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '100' } })
    fireEvent.change(screen.getByLabelText('持有收益(元)'), { target: { value: '120' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(screen.getByText('持有金额减去持有收益后的成本需大于 0')).toBeTruthy()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('取不到净值时提示改用份额填写,份额 + 成本价仍可保存', async () => {
    apiGet.mockRejectedValueOnce(new Error('down'))
    const onDone = vi.fn()
    await renderModal(onDone)
    expect(screen.getByText('暂取不到最新净值，可用份额填写')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(screen.getByText('暂取不到最新净值，可改用份额填写')).toBeTruthy()
    expect(apiPut).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: '份额 + 成本价' }))
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '1.2' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '100.00', total_cost: '120.00000000', created: undefined }))
    expect(onDone).toHaveBeenCalledWith('✓ 已更新持仓 华夏成长')
  })

  it('只有份额 + 成本价、金额 + 收益两种填法', async () => {
    await renderModal()
    const modes = within(screen.getByRole('group', { name: '填写方式' })).getAllByRole('button').map((b) => b.textContent)
    expect(modes).toEqual(['份额 + 成本价', '金额 + 收益'])
  })

  it('份额 + 成本价:提交份额与乘出的总成本', async () => {
    await renderModal()
    fireEvent.click(screen.getByRole('button', { name: '份额 + 成本价' }))
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '3' } })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '0.1' } })
    expect(screen.getByTestId('setpos-preview').textContent).toBe('持仓成本 0.30 元')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '3.00', total_cost: '0.30000000', created: undefined }))
  })

  it('拒绝 Infinity/1e309 成本价，不把字符串 Infinity 发给后端', async () => {
    await renderModal()
    fireEvent.click(screen.getByRole('button', { name: '份额 + 成本价' }))
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '1e309' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(screen.getByText('成本价需为大于 0 的数字')).toBeTruthy()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('没填完点保存提示缺哪项', async () => {
    await renderModal()
    fireEvent.click(screen.getByRole('button', { name: '份额 + 成本价' }))
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(screen.getByText('请填写持仓份额和成本价')).toBeTruthy()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('持有天数只接受非负整数', async () => {
    await renderModal()
    fireEvent.click(screen.getByRole('button', { name: '份额 + 成本价' }))
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '1.2' } })
    expect(screen.getByText('留空沿用原日期')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '按天数' }))
    fireEvent.change(screen.getByPlaceholderText('持有天数,如 30'), { target: { value: '0.5' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(screen.getByText(/≥ 0 的整数/)).toBeTruthy()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('持有天数超出日期范围时提示,不在渲染时抛错', async () => {
    renderHeld()
    fireEvent.click(screen.getByRole('button', { name: '修改' }))
    fireEvent.click(screen.getByRole('button', { name: '按天数' }))
    fireEvent.change(screen.getByPlaceholderText('持有天数,如 30'), { target: { value: '100000000' } })
    expect(screen.getByTestId('setpos-compare')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(screen.getByText('持有天数不能超过 36500')).toBeTruthy()
    expect(apiPut).not.toHaveBeenCalled()
  })
})

describe('SetPositionModal 净值来源', () => {
  it('已知官方净值(搜索结果 / 页面数据自带)时直接折算,不再取净值走势', async () => {
    render(<SetPositionModal code="000001" name="华夏成长" create officialNav={{ nav: '1.25', date: '2026-10-09' }}
      onClose={() => {}} onDone={() => {}} />)
    expect(screen.getByText('最新净值 1.2500 · 净值日 10-09')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    expect(screen.getByTestId('setpos-preview').textContent).toBe('折合 800.00 份 · 持仓成本 1,000.00 元')
    expect(apiGet).not.toHaveBeenCalled()
  })

  it('净值获取中:主按钮显示「获取净值中…」且不可点;切到份额填法即可保存', async () => {
    apiGet.mockReturnValue(new Promise(() => {}))
    render(<SetPositionModal code="000001" name="华夏成长" create onClose={() => {}} onDone={() => {}} />)
    const pendingButton = screen.getByRole('button', { name: '获取净值中…' }) as HTMLButtonElement
    expect(pendingButton.disabled).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: '份额 + 成本价' }))
    expect((screen.getByRole('button', { name: '加入持仓' }) as HTMLButtonElement).disabled).toBe(false)
  })
})

describe('SetPositionModal 调整已有持仓', () => {
  it('默认份额 + 成本价,回填当前值,对照表列出当前持仓', () => {
    renderHeld()
    expect(screen.getByText('调整持仓 · 华夏成长')).toBeTruthy()
    expect(screen.getByRole('button', { name: '份额 + 成本价' }).getAttribute('aria-pressed')).toBe('true')
    expect((screen.getByLabelText('持仓份额') as HTMLInputElement).value).toBe('1250.75')
    expect((screen.getByLabelText('成本价(元/份)') as HTMLInputElement).value).toBe('3.4568')
    expect(compareRow('持仓份额')).toEqual(['1,250.75', '1,250.75'])
    expect(compareRow('成本价')).toEqual(['3.4568', '3.4568'])
    expect(compareRow('持仓成本')).toEqual(['4,323.58', '4,323.58'])
    expect(compareRow('持有金额')).toEqual(['3,502.10', '3,502.10'])
    expect(compareRow('持有收益')).toEqual(['-821.48', '-821.48'])
    // 没改动时保存后一栏整体淡化
    const row = within(screen.getByTestId('setpos-compare')).getByText('持仓成本').closest('tr') as HTMLElement
    expect(row.querySelectorAll('td')[1].className).toContain('same')
  })

  it('什么都没改点保存:直接关闭,不发请求', () => {
    const onClose = vi.fn()
    const onDone = vi.fn()
    renderHeld(HELD, { onClose, onDone })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalled()
    expect(apiPut).not.toHaveBeenCalled()
    expect(onDone).not.toHaveBeenCalled()
  })

  it('只改份额、成本价不动:按原始单位成本(非 4 位显示值)换算总成本', async () => {
    renderHeld()
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '1400' } })
    expect(compareRow('持仓份额')).toEqual(['1,250.75', '1,400.00'])
    expect(compareRow('成本价')).toEqual(['3.4568', '3.4568'])
    // 成本法基金改份额同样可能让后端切到分红修正(覆盖率 / 清仓点变化),收益不预估
    expect(compareRow('持有收益')).toEqual(['-821.48', '待重算'])
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '1400.00', total_cost: '4839.50460000', created: undefined }))
  })

  it('改成本价:总成本 = 份额 × 新成本价,对照表标出变化', async () => {
    renderHeld()
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '3.62' } })
    expect(compareRow('持仓成本')).toEqual(['4,323.58', '4,527.72'])
    expect(compareRow('持有收益')[1]).toBe('-1,025.62')
    const row = within(screen.getByTestId('setpos-compare')).getByText('持仓成本').closest('tr') as HTMLElement
    expect(row.querySelectorAll('td')[1].className).toContain('chg')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '1250.75', total_cost: '4527.71500000', created: undefined }))
  })

  it.each([
    ['1.0301', '0.01', '+0.01'], ['1.0299', '-0.01', '-0.01'], ['1.0300', '0.00', '0.00'],
  ])('金额 + 收益按官净 %s 只在扣除成本后舍入，重新输入相同收益不改成本', (nav, amount, shown) => {
    const onClose = vi.fn()
    renderHeld({
      shares: '50', total_cost: '51.50000000', nav, pnl_method: 'cost_based', holding_pnl_amount: amount,
    }, { onClose }, { nav, date: '2026-10-26' })
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    const input = screen.getByLabelText('持有收益(元)') as HTMLInputElement
    expect(input.value).toBe(amount)
    expect(compareRow('持有收益')).toEqual([shown, shown])
    fireEvent.change(input, { target: { value: amount + '0' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalledOnce()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it.each([
    ['cost_based', '51.50001', null, '0.00'],
    ['cost_based', '51.51', null, '-0.01'],
    ['recorded_dividend', '52.00', '0.50', '0.01'],
    ['dividend_adjusted', '51.50', null, '0.01'],
  ] as const)('金额 + 收益按原始成本回填 %s，不提前舍入市值或重复计入分红', (method, cost, dividend, profit) => {
    const nav = '1.0301'
    renderHeld({
      shares: '50', total_cost: cost, nav, pnl_method: method, cash_dividend: dividend,
      ...(method === 'dividend_adjusted' && { holding_pnl_amount: '1.01', holding_pnl_cash_adjustment: '1' }),
    }, {}, { nav, date: '2026-10-26' })
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect((screen.getByLabelText(/^持有收益/) as HTMLInputElement).value).toBe(profit)
  })

  it('官净不同不沿用上次的持有收益金额', () => {
    renderHeld({
      shares: '50', total_cost: '51.50', nav: '1.0301', pnl_method: 'cost_based', holding_pnl_amount: '0.01',
    }, {}, { nav: '1.0299', date: '2026-10-26' })
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect((screen.getByLabelText('持有收益(元)') as HTMLInputElement).value).toBe('-0.01')
  })

  it('后端明确不可算时不把价差当收益，原样保存保留原成本', () => {
    const onClose = vi.fn()
    renderHeld({ ...HELD, holding_pnl_amount: null }, { onClose })
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect((screen.getByLabelText(/渠道持有收益/) as HTMLInputElement).value).toBe('')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalledOnce()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('金额 + 收益:回填当前持有金额与收益,改动后按官净折算', async () => {
    renderHeld()
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect((screen.getByLabelText('持有金额(元)') as HTMLInputElement).value).toBe('3502.10')
    expect((screen.getByLabelText('持有收益(元)') as HTMLInputElement).value).toBe('-821.48')
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '2800' } })
    fireEvent.change(screen.getByLabelText('持有收益(元)'), { target: { value: '-390' } })
    expect(compareRow('持仓份额')[1]).toBe('1,000.00')
    expect(compareRow('持仓成本')[1]).toBe('3,190.00')
    expect(compareRow('持有收益')[1]).toBe('待重算')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '1000.00', total_cost: '3190', created: undefined }))
  })

  it.each([
    ['1.0001', 0.205, '0.21', '+0.01'], ['0.9999', 0.195, '0.20', '-0.01'], ['1.0000', 0.200, '0.20', '0.00'],
  ] as const)(
    '仅改成本时按官净 %s 和已收分红定点试算', (nav, raw, current, expected) => {
      const date = '2026-10-26'
      renderHeld({
        shares: '50', total_cost: '50.30', nav, cash_dividend: '0.50', cash_dividend_date: date,
        pnl_method: 'recorded_dividend', pnl_rate: raw / 50.30 * 100,
        holding_pnl_amount: current, holding_pnl_cash_adjustment: '0.50',
      }, {}, { nav, date })
      fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '1.0000' } })
      expect(compareRow('原始投入')[1]).toBe('50.50')
      expect(compareRow('持有收益')).toEqual(['+' + current, expected])
    },
  )

  it.each([['1.0001', '+0.01'], ['0.9999', '-0.01']])(
    '新填现金分红时按官净 %s 对齐正负半分', (nav, expected) => {
      renderHeld({ ...HELD, shares: '50', total_cost: '50.00', nav }, {}, { nav, date: '2026-10-26' })
      fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '0.50' } })
      expect(compareRow('持有收益')[1]).toBe(expected)
    },
  )

  it('官净日改变后不沿用旧日分红修正试算', () => {
    renderHeld({ ...DIV_HELD, official_nav_date: '2026-10-23', holding_pnl_cash_adjustment: '10.00' }, {}, DIV_NAV)
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '0.9' } })
    expect(compareRow('持有收益')).toEqual(['+30.00', '待重算'])
  })

  it('旧响应缺少未舍入自动分红时只显示当前值，成本试算待重算', () => {
    renderHeld(DIV_HELD, {}, DIV_NAV)
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '0.9' } })
    expect(compareRow('持有收益')).toEqual(['+30.00', '待重算'])
  })

  it('只改成本时按未舍入分红估算保存后收益，改份额则标待重算', () => {
    renderHeld({ ...DIV_HELD, holding_pnl_cash_adjustment: '10.00' }, {}, DIV_NAV)
    expect(compareRow('持有收益')).toEqual(['+30.00', '+30.00'])
    // 只改成本价:买入基线不随成本变,收益 = 100 × 1.3 − 90
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '0.9' } })
    expect(compareRow('持有收益')[1]).toBe('+40.00')
    // 改份额:后端按新份额重建清仓点 / 覆盖率 / 加权买入净值,前端不预估
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '200' } })
    expect(compareRow('持仓成本')[1]).toBe('180.00')
    expect(compareRow('持有收益')[1]).toBe('待重算')
  })

  it('分红修正基金按金额 + 收益:收益按成本口径(不含分红)回填与反算,不用分红估值落盘', async () => {
    renderHeld(DIV_HELD, {}, DIV_NAV)
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect((screen.getByLabelText('持有金额(元)') as HTMLInputElement).value).toBe('120.00')
    // 回填 = 持有金额 − 持仓成本 = 20(详情的 +30 含持有期分红)
    expect((screen.getByLabelText('持有收益(元,不含分红)') as HTMLInputElement).value).toBe('20.00')
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '240' } })
    expect(compareRow('持仓成本')[1]).toBe('220.00')
    expect(compareRow('持有收益')[1]).toBe('待重算')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '200.00', total_cost: '220.00', created: undefined }))
  })

  it('只改写法不改数值(如 3.4568 → 3.45680)视为未改动,不改写真实成本', () => {
    const onClose = vi.fn()
    renderHeld(HELD, { onClose })
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '1250.750' } })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '3.45680' } })
    expect(compareRow('持仓成本')).toEqual(['4,323.58', '4,323.58'])
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalled()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('金额 + 收益只改写法同样视为未改动', () => {
    const onClose = vi.fn()
    renderHeld(HELD, { onClose })
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '3502.100' } })
    fireEvent.change(screen.getByLabelText('持有收益(元)'), { target: { value: '-821.480' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalled()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('有买入在途 / 卖出待确认时说明份额口径', () => {
    renderHeld({ ...HELD, pending_buy_count: 7, pending_buy_amount: 6300, pending_sell_count: 1 })
    expect(screen.getByTestId('setpos-pending').textContent).toBe('另有 7 笔买入在途 6,300.00 元，确认后自动加进份额，这里不用算上')
    expect(screen.getByText('1 笔卖出待确认，份额已先扣除')).toBeTruthy()
  })

  it('首次买入日期默认收起,显示已持有天数;展开后留空不传', async () => {
    renderHeld()
    expect(screen.getByText('已持有 37 天，不改就沿用')).toBeTruthy()
    expect(screen.queryByLabelText('首次买入日期')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '修改' }))
    expect(screen.getByLabelText('首次买入日期')).toBeTruthy()
    expect(screen.getByText('留空沿用原日期')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '1400' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', expect.objectContaining({ created: undefined })))
  })

  it('只改首次买入日期:份额与成本按原值提交,持有收益标待重算', async () => {
    renderHeld()
    fireEvent.click(screen.getByRole('button', { name: '修改' }))
    fireEvent.change(screen.getByLabelText('首次买入日期'), { target: { value: '2026-03-02' } })
    expect(compareRow('持仓成本')).toEqual(['4,323.58', '4,323.58'])
    expect(compareRow('持有收益')).toEqual(['-821.48', '待重算'])
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '1250.75', total_cost: '4323.57884175', created: '2026-03-02' }))
  })

  it('清仓确认与弹窗关闭使用不同文案，避免同屏两个「取消」', async () => {
    await renderModal(() => {}, { position: { shares: '100', cost: '1' } })
    expect(screen.getByRole('button', { name: '关闭编辑' })).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '清空持仓' }))
    expect(screen.getByRole('button', { name: '取消清空' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: '取消' })).toBeNull()
  })
})

  // 虚构份额、净值和现金分红用于比较两种成本分母。
const DIVIDEND_POSITION = { shares: 1600.75, total_cost: 3201.50, nav: 2.4, pnl_rate: (640.30 / 3201.50) * 100, pnl_method: 'cost_based' }
const DIVIDEND_POSITION_NAV = { nav: '2.4', date: '2026-07-07' }
const RECORDED = { ...DIVIDEND_POSITION, total_cost: 3284, cash_dividend: 82.50, cash_dividend_date: '2026-07-08',
  pnl_rate: (640.30 / 3284) * 100, pnl_method: 'recorded_dividend' }

describe('SetPositionModal 已收现金分红(v1.12.59)', () => {
  it.each([82.5, 0])('互认基金按明示的净值日续接未变的分红 %s', async (amount) => {
    const position = { ...RECORDED, cash_dividend: amount, cash_dividend_date: '2025-01-03', pnl_method: 'unavailable', pnl_rate: 0 }
    render(<SetPositionModal code="968998" name="示例分派" position={position as never}
      officialNav={{ date: '2025-01-06', nav: '2.4' }} onClose={() => {}} onDone={() => {}} />)
    fireEvent.click(screen.getByRole('checkbox', { name: /已核对至 2025-01-06/ }))
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/968998', expect.objectContaining({
      cash_dividend: { amount: String(amount), date: '2025-01-06' },
    })))
  })

  it('互认基金待核对不回填价差当收益，切换填法不改成本', async () => {
    const onClose = vi.fn()
    const position = { shares: 100, total_cost: 100, nav: 1.2345, pnl_method: 'unavailable', pnl_rate: 0 }
    render(<SetPositionModal code="968998" name="示例分派" position={position as never}
      officialNav={{ date: '2025-01-06', nav: '1.2345' }} onClose={onClose} onDone={() => {}} />)
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect((screen.getByLabelText(/渠道持有收益/) as HTMLInputElement).value).toBe('')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalled()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('互认份额单独核对实收，不改持仓原始投入或覆盖并发填写', async () => {
    render(<SetPositionModal code="968998" name="示例分派" position={DIVIDEND_POSITION as never}
      officialNav={{ date: '2025-01-06', nav: '2.4' }} onClose={() => {}} onDone={() => {}} />)
    fireEvent.click(screen.getByRole('checkbox', { name: /只核对分红/ }))
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '10.20' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/968998', {
      cash_dividend: { amount: '10.20', date: '2025-01-06' },
    }))
    expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/968998',
      expect.objectContaining({ cash_dividend: null, cash_dividend_date: null }))
  })

  it.each([0, 82.5])('只核对分红时，未确认实收 %s 不推进核对日', async (amount) => {
    const position = { ...RECORDED, cash_dividend: amount, cash_dividend_date: '2025-01-03',
      mutual_cash: { status: 'receipt_pending', last_ex_date: '2025-01-06' } }
    render(<SetPositionModal code="968998" name="示例分派" position={position as never}
      officialNav={{ date: '2025-01-07', nav: '2.4' }} onClose={() => {}} onDone={() => {}} />)
    fireEvent.click(screen.getByRole('checkbox', { name: /只核对分红/ }))
    expect(screen.getByText(/2025-01-06 已除息，实收待核对/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(apiPut).not.toHaveBeenCalled()
    const confirm = screen.getByRole('checkbox', { name: /已核对至 2025-01-07/ }) as HTMLInputElement
    fireEvent.click(confirm)
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '13' } })
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: String(amount) } })
    expect((screen.getByRole('checkbox', { name: /已核对至 2025-01-07/ }) as HTMLInputElement).checked).toBe(false)
    fireEvent.click(screen.getByRole('checkbox', { name: /已核对至 2025-01-07/ }))
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/968998', {
      cash_dividend: { amount: String(amount), date: '2025-01-07' },
    }))
  })

  it('互认基金主动填写零分红也保留净值日', async () => {
    render(<SetPositionModal code="968998" name="示例分派" position={DIVIDEND_POSITION as never}
      officialNav={{ date: '2025-01-06', nav: '2.4' }} onClose={() => {}} onDone={() => {}} />)
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/968998', expect.objectContaining({
      cash_dividend: { amount: '0', date: '2025-01-06' },
    })))
  })

  it('录入已收现金分红:原始投入 = 份额 × 成本价 + 分红,收益不变、收益率按原始投入', async () => {
    renderHeld(DIVIDEND_POSITION, {}, DIVIDEND_POSITION_NAV)
    expect((screen.getByLabelText('已收现金分红(元)') as HTMLInputElement).value).toBe('')
    expect(compareRow('收益率')).toEqual(['+20.00%', '+20.00%'])
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '82.50' } })
    expect(compareRow('已收分红')).toEqual(['—', '82.50'])
    expect(compareRow('原始投入')).toEqual(['3,201.50', '3,284.00'])
    expect(compareRow('成本价')).toEqual(['2.0000', '2.0000'])
    expect(compareRow('持有收益')).toEqual(['+640.30', '+640.30'])
    expect(compareRow('收益率')).toEqual(['+20.00%', '+19.50%'])
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1600.75', total_cost: '3284.00', created: undefined,
      cash_dividend: { amount: '82.50', date: expect.stringMatching(/^\d{4}-\d{2}-\d{2}$/) },
    }))
  })

  it('已填写的回填摊薄成本价与分红;不改直接关闭,改成本价不重传分红', async () => {
    const onClose = vi.fn()
    renderHeld(RECORDED, { onClose }, DIVIDEND_POSITION_NAV)
    expect((screen.getByLabelText('成本价(元/份)') as HTMLInputElement).value).toBe('2.0000')
    expect((screen.getByLabelText('已收现金分红(元)') as HTMLInputElement).value).toBe('82.50')
    expect(compareRow('收益率')).toEqual(['+19.50%', '+19.50%'])
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalled()
    expect(apiPut).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '2.50' } })
    expect(compareRow('原始投入')[1]).toBe('4,084.38')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1600.75', total_cost: '4084.37500000', created: undefined,
    }))
  })

  it('清空已收现金分红:提交 {} 清除,原始投入回到摊薄成本,收益待重算', async () => {
    renderHeld(RECORDED, {}, DIVIDEND_POSITION_NAV)
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '' } })
    expect(compareRow('已收分红')).toEqual(['82.50', '—'])
    expect(compareRow('原始投入')[1]).toBe('3,201.50')
    expect(compareRow('持有收益')[1]).toBe('待重算')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1600.75', total_cost: '3201.5', created: undefined, cash_dividend: {},
    }))
  })

  it('非法分红值拦截;金额 + 收益不改分红、收益按摊薄成本回填', async () => {
    renderHeld(RECORDED, {}, DIVIDEND_POSITION_NAV)
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '-1' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(await screen.findByText('已收现金分红需为 ≥ 0 的数字,没有可留空')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect(screen.queryByLabelText('已收现金分红(元)')).toBeNull()
    expect((screen.getByLabelText('持有收益(元)') as HTMLInputElement).value).toBe('640.30')
    fireEvent.change(screen.getByLabelText('持有收益(元)'), { target: { value: '2000' } })
    expect(compareRow('原始投入')[1]).toBe('1,924.30')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1600.75', total_cost: '1924.30', created: undefined,
    }))
  })

  // Review R1 P1:填写分红 10 后官方又分红 20(后端计入合计 30,持有收益 30)。回填与保存都按合计 30,
  // 截至今天重存，后端不再把那 20 加一次。
  const AFTER = { shares: 100, total_cost: 100, nav: 1, cash_dividend: 10, cash_dividend_date: '2026-09-01',
    cash_dividend_counted: 30, cash_dividend_counted_date: '2026-10-27', pnl_rate: 30, pnl_method: 'recorded_dividend' }
  const ONE_NAV = { nav: '1', date: '2026-10-27' }

  it('截至日后的官方分红并入回填:不动不发请求;改动时按计入合计截至今天重存', async () => {
    const onClose = vi.fn()
    renderHeld(AFTER, { onClose }, ONE_NAV)
    expect((screen.getByLabelText('已收现金分红(元)') as HTMLInputElement).value).toBe('30.00')
    expect((screen.getByLabelText('成本价(元/份)') as HTMLInputElement).value).toBe('0.7000')
    expect(compareRow('持有收益')).toEqual(['+30.00', '+30.00'])
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalled()
    expect(apiPut).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '0.6' } })
    expect(compareRow('持有收益')[1]).toBe('+40.00')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    // Review R2 P1:自动合并沿用合计覆盖到的官净日(10-27),不写北京今天 —— 之后补公布的分红仍按记录加回
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '100.00', total_cost: '90.00000000', created: undefined,
      cash_dividend: { amount: '30', date: '2026-10-27' },
    }))
  })

  it.each([30, 10])('续接至旧官净日的分红合计 %s 不能试算新日收益，原截至日不变', async (amount) => {
    renderHeld({ ...AFTER, cash_dividend_counted: amount, official_nav_date: ONE_NAV.date },
      {}, { nav: '1.20', date: '2026-10-28' })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: amount === 30 ? '0.90' : '0.80' } })
    expect(compareRow('原始投入')[1]).toBe(amount === 30 ? '120.00' : '90.00')
    expect(compareRow('持有收益')[1]).toBe('待重算')
    expect(compareRow('收益率')[1]).toBe('待重算')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', expect.objectContaining({
      cash_dividend: { amount: String(amount), date: ONE_NAV.date },
    })))
  })

  it('用户改了分红金额才按北京今天截至', async () => {
    renderHeld(AFTER, {}, ONE_NAV)
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '35' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '100', total_cost: '105', created: undefined,     // 份额与成本价没动：按原始精度
      cash_dividend: { amount: '35', date: bjtToday() },
    }))
  })

  it('把回填合计改回已存金额:仍按北京今天重存，截至日后的分红不再加回', async () => {
    renderHeld(AFTER, {}, ONE_NAV)
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '10' } })
    expect(compareRow('持有收益')[1]).toBe('+30.00')        // 100 − 摊薄 70
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '100', total_cost: '80', created: undefined,
      cash_dividend: { amount: '10', date: bjtToday() },
    }))
  })

  it('已存分红为 0、回填合计 20 改回 0:同样重存截至日', async () => {
    renderHeld({ ...AFTER, cash_dividend: 0, cash_dividend_counted: 20 }, {}, ONE_NAV)
    fireEvent.change(screen.getByLabelText('已收现金分红(元)'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '100', total_cost: '80', created: undefined,
      cash_dividend: { amount: '0', date: bjtToday() },
    }))
  })

  it('合计等于已存值但已核到更晚的官净日:不动不发请求', () => {
    const onClose = vi.fn()
    renderHeld({ ...AFTER, cash_dividend_counted: 10 }, { onClose }, ONE_NAV)
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalled()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('负成本价只改写法视为未改动，不重算原始投入', () => {
    const onClose = vi.fn()
    renderHeld({ shares: 10000, total_cost: 10000.01, nav: 1, cash_dividend: 12000.3, cash_dividend_date: '2026-10-28',
      cash_dividend_counted: 12000.3, cash_dividend_counted_date: '2026-10-28', pnl_rate: 120, pnl_method: 'recorded_dividend' },
    { onClose }, ONE_NAV)
    expect((screen.getByLabelText('成本价(元/份)') as HTMLInputElement).value).toBe('-0.2000')
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '-0.20000' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(onClose).toHaveBeenCalled()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('截至日后的官方分红:金额 + 收益按当前收益保存，收益不变', async () => {
    renderHeld(AFTER, {}, ONE_NAV)
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect((screen.getByLabelText('持有收益(元)') as HTMLInputElement).value).toBe('30.00')
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '110' } })
    expect(compareRow('持有收益')[1]).toBe('+30.00')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '110.00', total_cost: '110.00', created: undefined,
      cash_dividend: { amount: '30', date: '2026-10-27' },
    }))
  })

  // Review R1 P2:分红超过投入时摊薄成本为零或负(招商同样显示),原始投入为正即可保存。
  const NEG = { shares: 100, total_cost: 100, nav: 1, cash_dividend: 120, cash_dividend_date: '2026-10-28',
    cash_dividend_counted: 120, pnl_rate: 120, pnl_method: 'recorded_dividend' }

  it('摊薄成本为负:回填负成本价，金额 + 收益与份额 + 成本价都能保存', async () => {
    renderHeld(NEG, {}, ONE_NAV)
    expect((screen.getByLabelText('成本价(元/份)') as HTMLInputElement).value).toBe('-0.2000')
    expect(compareRow('成本价')).toEqual(['-0.2000', '-0.2000'])
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '-0.1' } })
    expect(compareRow('原始投入')[1]).toBe('110.00')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '100.00', total_cost: '110.00000000', created: undefined,
    }))
    apiPut.mockClear()
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    expect((screen.getByLabelText('持有收益(元)') as HTMLInputElement).value).toBe('120.00')
    fireEvent.change(screen.getByLabelText('持有收益(元)'), { target: { value: '130' } })
    expect(compareRow('原始投入')[1]).toBe('90.00')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '100.00', total_cost: '90.00', created: undefined,
    }))
  })

  it('摊薄成本为 0 回填 0;原始投入不为正时拦截', () => {
    renderHeld({ ...NEG, cash_dividend: 100, cash_dividend_counted: 100 }, {}, ONE_NAV)
    expect((screen.getByLabelText('成本价(元/份)') as HTMLInputElement).value).toBe('0.0000')
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '-1.5' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(screen.getByText('份额 × 成本价 + 已收现金分红需大于 0')).toBeTruthy()
    expect(apiPut).not.toHaveBeenCalled()
  })

  it('加入持仓(create)不出现已收现金分红', async () => {
    await renderModal(() => {}, { create: true })
    fireEvent.click(screen.getByRole('button', { name: '份额 + 成本价' }))
    expect(screen.queryByLabelText('已收现金分红(元)')).toBeNull()
  })
})

describe('SetPositionModal 加入持仓(create)', () => {
  it('一次 POST 建行并写份额 / 成本,再设分组;不出现清空持仓', async () => {
    const onDone = vi.fn()
    await renderModal(onDone, { create: true, group: '长期' })
    expect(screen.getByText('加入持仓 · 华夏成长')).toBeTruthy()
    expect(screen.getByText('留空按今天算')).toBeTruthy()
    expect(screen.queryByRole('button', { name: '清空持仓' })).toBeNull()
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '加入持仓' })) })
    await waitFor(() => expect(onDone).toHaveBeenCalledWith('✓ 已加入持仓 华夏成长', { groupFailed: false }))
    expect(apiPost).toHaveBeenCalledWith('/api/funds', { code: '000001', name: '华夏成长', shares: '800.00', total_cost: '1000', created: undefined })
    expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { group: '长期' })
  })

  it('分组设置失败只提示,不回滚已加入的基金', async () => {
    apiPut.mockRejectedValueOnce(new Error('network down'))
    const onDone = vi.fn()
    await renderModal(onDone, { create: true, group: '长期' })
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '加入持仓' })) })
    await waitFor(() => expect(onDone).toHaveBeenCalledWith('⚠ 已加入持仓 华夏成长，但分组设置失败', { groupFailed: true }))
  })

  it('按代码加入且未带名称时可选填名称,留空交给后端自动取名', async () => {
    const onDone = vi.fn()
    render(<SetPositionModal code="000001" name="" create onClose={() => {}} onDone={onDone} />)
    await screen.findByText(/最新净值/)
    expect(screen.getByText('加入持仓 · 000001')).toBeTruthy()
    expect(screen.getByLabelText('名称(可选)')).toBeTruthy()
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    await act(async () => { fireEvent.click(screen.getByRole('button', { name: '加入持仓' })) })
    await waitFor(() => expect(onDone).toHaveBeenCalled())
    expect(apiPost).toHaveBeenCalledWith('/api/funds', expect.objectContaining({ code: '000001', name: undefined }))
  })
})

// v1.14.2:首页重建(202)期间上层把持仓行的份额 / 总成本清成 null(refresh_pending)。此前弹窗跟着丢掉
// 折算依据，已输入的值仍能提交，「金额 + 收益」折出的总成本漏加已收现金分红(1924.30 变成 6896.16)。
describe('SetPositionModal 折算依据(v1.14.2)', () => {
  const rebuilding = (position: Record<string, unknown>) => ({
    ...position, refresh_pending: true,
    shares: null, total_cost: null, nav: null, pnl_rate: null, market_val: null,
  })
  const modal = (position: Record<string, unknown>, nav = HELD_NAV) => (
    <SetPositionModal code="000001" name="华夏成长" position={position as never} officialNav={nav}
      onClose={() => {}} onDone={() => {}} />
  )

  it('保存时带上折算所依据的份额与总成本', async () => {
    renderHeld()
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '1400' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1250.75', total_cost: '4323.57884175',
    }))
    expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '1400.00', total_cost: '4839.50460000', created: undefined })
  })

  it('依据里有已收现金分红时一并带上金额与截至日', async () => {
    renderHeld(RECORDED, {}, DIVIDEND_POSITION_NAV)
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '2000' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1600.75', total_cost: '3284', cash_dividend: '82.5', cash_dividend_date: '2026-07-08',
    }))
  })

  it('编辑途中首页重建:沿用打开时的持仓依据，折算不漏加已收分红', async () => {
    const view = render(modal(RECORDED, DIVIDEND_POSITION_NAV))
    fireEvent.click(screen.getByRole('button', { name: '金额 + 收益' }))
    view.rerender(modal(rebuilding(RECORDED), DIVIDEND_POSITION_NAV))
    expect(screen.queryByTestId('setpos-basis-pending')).toBeNull()
    expect((screen.getByLabelText('持有收益(元)') as HTMLInputElement).value).toBe('640.30')
    fireEvent.change(screen.getByLabelText('持有收益(元)'), { target: { value: '2000' } })
    expect(compareRow('原始投入')[1]).toBe('1,924.30')
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1600.75', total_cost: '1924.30', created: undefined,
    }))
    expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1600.75', total_cost: '3284', cash_dividend: '82.5', cash_dividend_date: '2026-07-08',
    })
  })

  // 别处买卖 / 定投落账后页面轮询会刷新出新持仓。依据若跟着换，expected 永远与盘上一致，按旧持仓敲的值照样覆盖。
  it.each([
    ['页面轮询直接换成新持仓', false],
    ['中间经过一次重建再换成新持仓', true],
  ])('依据固定为打开时的持仓，不随页面刷新更新:%s', async (_label, viaRebuild) => {
    const view = render(modal(HELD))
    if (viaRebuild) view.rerender(modal(rebuilding(HELD)))
    view.rerender(modal({ ...HELD, shares: 1312.25, total_cost: 4620 }))
    await act(async () => {})
    expect((screen.getByLabelText('持仓份额') as HTMLInputElement).value).toBe('1250.75')
    expect(compareRow('持仓份额')[0]).toBe('1,250.75')
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '1325' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    // 送给后端的仍是打开时的持仓:盘上已变，由后端 409 拦下
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '1250.75', total_cost: '4323.57884175',
    }))
  })

  // v1.15.5(Review P1):此前没有持仓的行跟随页面，别处建了持仓后依据换成新持仓，按「没有持仓」敲的值照样通过核对并覆盖。
  it.each([
    ['份额为 0 的持仓数据', { shares: 0, total_cost: 0, nav: 1.25 } as Record<string, unknown> | null],
    ['没有持仓数据', null],
  ])('原来没有持仓(%s):依据固定为「没有持仓」，页面刷新出别处建的持仓也不换', async (_label, empty) => {
    const nav = { nav: '1.25', date: '2026-10-09' }
    const view = render(modal(empty as never, nav))
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    view.rerender(modal({ ...HELD, shares: 2000, total_cost: 2400 }, nav))   // 另一设备建了 2000 份，页面轮询到了
    await act(async () => {})
    expect((screen.getByLabelText('持有金额(元)') as HTMLInputElement).value).toBe('1000')   // 仍是录入持仓
    expect(screen.queryByTestId('setpos-compare')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    // 送给后端的仍是「份额为 0」:盘上已有 2000 份，由后端 409 拦下
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', { shares: '0' }))
    expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '800.00', total_cost: '1000', created: undefined })
  })

  // v1.15.5(Review P2):依据算不出完整持仓不等于没有持仓。
  // 第二轮 Review P1:只带原份额时，另一设备刚补上的成本仍会被这里敲的值覆盖 —— 依据里同时声明「总成本读不出」。
  it('有份额但总成本读不出:依据带原份额并声明总成本读不出，可以在弹窗里补正成本', async () => {
    renderHeld({ shares: 100, total_cost: null, nav: 1.25 }, {}, { nav: '1.25', date: '2026-10-09' })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '1.2' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', { shares: '100', total_cost: null }))
    const body = apiPut.mock.calls[0][1] as { shares: string; total_cost: string }
    expect(body.shares).toBe('100.00')
    expect(Number(body.total_cost)).toBe(120)
  })

  // 第三轮 Review P2:接口把很小的合法数值按 JSON 数字下发，JS 里是科学计数(1e-7);此前被当成读不出，
  // 写入前提变成「总成本读不出」/「没有持仓」，后端认为原值有效，没有任何并发修改也永远 409。
  it('很小的合法总成本(接口下发成 1e-7)照常作依据，不当成读不出', async () => {
    renderHeld({ shares: 0.01, total_cost: 1e-7, nav: 1.25 }, {}, { nav: '1.25', date: '2026-10-09' })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '1' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '0.01', total_cost: '0.0000001',
    }))
  })

  it('很小的合法份额(接口下发成 1e-7)照常作依据，不当成没有持仓', async () => {
    renderHeld({ shares: 1e-7, total_cost: 5, nav: 1.25 }, {}, { nav: '1.25', date: '2026-10-09' })
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '1' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '0.0000001', total_cost: '5',
    }))
  })

  it('份额很小、总成本读不出:依据里的份额同样按普通十进制写法带上', async () => {
    renderHeld({ shares: 2.5e-7, total_cost: null, nav: 1.25 }, {}, { nav: '1.25', date: '2026-10-09' })
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByLabelText('成本价(元/份)'), { target: { value: '1' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', {
      shares: '0.00000025', total_cost: null,
    }))
  })

  it('份额本身读不出:按「没有可用的正份额」带依据(后端对脏值放行，别处已补上份额则 409)', async () => {
    renderHeld({ shares: null, total_cost: 120, nav: 1.25 }, {}, { nav: '1.25', date: '2026-10-09' })
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', { shares: '0' }))
  })

  it('打开时就在重建:没有依据不能保存，依据到位后恢复', async () => {
    const view = render(modal(rebuilding(HELD)))
    expect(screen.getByTestId('setpos-basis-pending').textContent).toContain('持仓数据更新中')
    const pendingButton = screen.getByRole('button', { name: '持仓更新中…' }) as HTMLButtonElement
    expect(pendingButton.disabled).toBe(true)
    fireEvent.click(pendingButton)
    expect(apiPut).not.toHaveBeenCalled()

    view.rerender(modal(HELD))
    await waitFor(() => expect(screen.queryByTestId('setpos-basis-pending')).toBeNull())
    expect((screen.getByRole('button', { name: '保存' }) as HTMLButtonElement).disabled).toBe(false)
    // 默认填法按真实持仓重选:调整已有持仓 = 份额 + 成本价
    expect((screen.getByLabelText('持仓份额') as HTMLInputElement).value).toBe('1250.75')
    expect(screen.getByText('已持有 37 天，不改就沿用')).toBeTruthy()
    // 依据到位后同样固定
    view.rerender(modal({ ...HELD, shares: 1312.25, total_cost: 4620 }))
    await act(async () => {})
    expect((screen.getByLabelText('持仓份额') as HTMLInputElement).value).toBe('1250.75')
  })

  const conflict = (message: string) => new ApiError(409, message)

  it('后端判定依据已过期(409):关闭弹窗并让上层刷新，提示核对后重新调整', async () => {
    apiPut.mockRejectedValue(conflict('持仓已在别处变化(买卖、定投落账或另一设备的修改),请关闭后重新打开再调整'))
    const onDone = vi.fn()
    renderHeld(HELD, { onDone })
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '1400' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(onDone).toHaveBeenCalledWith('⚠ 华夏成长 的持仓已在别处变化，页面已刷新，请核对后重新调整'))
  })

  it('清空遇到异常核对记录时保留输入，提示修复记录，不触发重新加载', async () => {
    const message = '成本核对记录异常，持仓未清空。请先修复核对记录。'
    apiPut.mockRejectedValue(conflict(message))
    const onDone = vi.fn()
    renderHeld(HELD, { onDone })
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '1400' } })
    fireEvent.click(screen.getByRole('button', { name: '清空持仓' }))
    fireEvent.click(screen.getByRole('button', { name: '确认清空' }))
    expect((await screen.findByRole('alert')).textContent).toBe(message)
    expect((screen.getByLabelText('持仓份额') as HTMLInputElement).value).toBe('1400')
    expect(apiPut).toHaveBeenCalledTimes(1)
    expect(onDone).not.toHaveBeenCalled()
  })

  it('其它 409(如持仓资料异常)照旧留在弹窗里显示原因', async () => {
    apiPut.mockRejectedValue(conflict('当前持仓份额缺失,已阻止修改成本'))
    const onDone = vi.fn()
    renderHeld(HELD, { onDone })
    fireEvent.change(screen.getByLabelText('持仓份额'), { target: { value: '1400' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    expect(await screen.findByText('当前持仓份额缺失,已阻止修改成本')).toBeTruthy()
    expect(onDone).not.toHaveBeenCalled()
  })

  // v1.15.5:录入持仓也带依据(盘上仍没有持仓才写)；此前不带，编辑期间别处建了持仓会被按绝对值覆盖。
  it('录入持仓(原来没有持仓)带依据「份额为 0」；清空前核对打开弹窗时的份额、成本和分红', async () => {
    renderHeld({ shares: 0, total_cost: 0, nav: 1.25 }, {}, { nav: '1.25', date: '2026-10-09' })
    fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1000' } })
    fireEvent.click(screen.getByRole('button', { name: '保存' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalled())
    expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', { shares: '0' })
    cleanup()
    apiPut.mockClear()
    apiPutBasis.mockClear()

    renderHeld()
    fireEvent.click(screen.getByRole('button', { name: '清空持仓' }))
    fireEvent.click(screen.getByRole('button', { name: '确认清空' }))
    await waitFor(() => expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { shares: '0', total_cost: '0' }))
    expect(apiPutBasis).toHaveBeenCalledWith(expect.any(String), {
      shares: '1250.75', total_cost: '4323.57884175', cash_dividend: null, cash_dividend_date: null,
    })
  })
})


it('撤回的净值展示成交日期并要求主动核对买卖', async () => {
  const costReview = { deferred: [], late: [], retracted: ['2026-11-08'], revision: 'e'.repeat(64) }
  await renderModal(vi.fn(), { position: HELD, officialNav: HELD_NAV, costReview })
  expect(screen.getByText(/2026-11-08 的成交净值已撤回/)).toBeTruthy()
  const save = screen.getByRole('button', { name: '保存' })
  fireEvent.click(save)
  expect(apiPut).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('checkbox', { name: /已逐日核对买卖流水/ }))
  await act(async () => { fireEvent.click(save) })
  expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { cost_review_revision: costReview.revision })
})

it('定投成本待核对需主动确认，原值未变只提交清单版本和持仓依据', async () => {
  const costReview = { deferred: ['2026-11-10'], late: ['2026-11-09'], revision: 'a'.repeat(64) }
  await renderModal(vi.fn(), { position: HELD, officialNav: HELD_NAV, costReview })
  expect(screen.getByText(/2026-11-10/)).toBeTruthy()
  const save = screen.getByRole('button', { name: '保存' })
  fireEvent.click(save)
  expect(apiPut).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('checkbox', { name: /已逐日核对/ }))
  await act(async () => { fireEvent.click(save) })
  expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { cost_review_revision: costReview.revision })
  expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', expect.objectContaining({ shares: '1250.75' }))
})


it('没有持仓且核对后仍为零时，不造买入也能恢复定投', async () => {
  const costReview = { deferred: ['2026-11-10'], late: [], revision: 'c'.repeat(64) }
  await renderModal(vi.fn(), { officialNav: HELD_NAV, costReview })
  fireEvent.click(screen.getByRole('checkbox', { name: /已逐日核对/ }))
  await act(async () => { fireEvent.click(screen.getByRole('button', { name: /仍为零份额/ })) })
  expect(apiPut).toHaveBeenCalledWith('/api/funds/000001', { cost_review_revision: costReview.revision })
  expect(apiPutBasis).toHaveBeenCalledWith('/api/funds/000001', { shares: '0' })
})

it('脱敏下调整表不渲染金额和编辑输入，单次揭示后可编辑', () => {
  render(<MaskContext.Provider value>
    <SetPositionModal code="990001" name="模拟持仓" onClose={vi.fn()} onDone={vi.fn()}
      position={{ ...HELD, pending_buy_count: 1, pending_buy_amount: 871.25 } as never} officialNav={HELD_NAV} />
  </MaskContext.Provider>)
  expect(screen.queryByTestId('setpos-compare')).toBeNull()
  expect(document.body.textContent).not.toContain('871.25')
  expect(document.querySelector('input')).toBeNull()
  fireEvent.click(screen.getByText('仅在本次编辑显示金额'))
  expect(screen.getByTestId('setpos-compare')).toBeTruthy()
  expect(screen.getByTestId('setpos-pending').textContent).toContain('871.25')
})

it('清空不能跳过定投核对，冲突时提示未清空并触发刷新', async () => {
  const costReview = { deferred: ['2026-11-10'], late: [], revision: 'c'.repeat(64) }
  const done = vi.fn()
  await renderModal(done, { position: HELD, officialNav: HELD_NAV, costReview })
  fireEvent.click(screen.getByRole('button', { name: '清空持仓' }))
  const clear = screen.getByRole('button', { name: '确认清空' })
  fireEvent.click(clear)
  expect(apiPut).not.toHaveBeenCalled()
  fireEvent.click(screen.getByRole('checkbox', { name: /已逐日核对/ }))
  apiPut.mockRejectedValue(new ApiError(409, '持仓已在别处变化'))
  fireEvent.click(clear)
  await waitFor(() => expect(done).toHaveBeenCalledWith(expect.stringContaining('未清空')))
  expect(apiPut).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({ cost_review_revision: costReview.revision }))
})

it('脱敏下新建持仓仅主动显示本次折算结果，并可再次隐藏', () => {
  render(<MaskContext.Provider value>
    <SetPositionModal create code="990001" name="模拟基金" onClose={vi.fn()} onDone={vi.fn()} officialNav={HELD_NAV} />
  </MaskContext.Provider>)
  fireEvent.change(screen.getByLabelText('持有金额(元)'), { target: { value: '1400' } })
  fireEvent.change(screen.getByLabelText('持有收益(元)'), { target: { value: '200' } })
  expect(screen.queryByTestId('setpos-preview')).toBeNull()
  fireEvent.click(screen.getByRole('button', { name: '仅本次显示折算预览' }))
  expect(screen.getByTestId('setpos-preview').textContent).toContain('1,200.00')
  fireEvent.click(screen.getByRole('button', { name: '隐藏折算预览' }))
  expect(screen.queryByTestId('setpos-preview')).toBeNull()
})

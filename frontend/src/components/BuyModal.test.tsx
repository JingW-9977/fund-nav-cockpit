/** @vitest-environment jsdom */
// v1.6.12 P0:BuyModal/SellModal 前端校验。
//   验证非法输入被拦截 → 不发 API 请求 + form-error 显示具体文案。
//   完整的 happy-path 提交 by e2e 覆盖,这里只保护 validation 分支。

import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '../api/client'
import BuyModal from './BuyModal'
import SellModal from './SellModal'
import { planSubmit, rememberSubmit, REPLAYED_NOTE, resetSubmitMemory } from './tradeSubmit'

const apiPost = vi.fn()
const apiPostOpts = vi.fn()
const apiGet = vi.fn()
vi.mock('../api/client', () => ({
  api: {
    // v1.14.3:买卖提交带请求选项(去重标识)。拆到单独的替身，原有断言继续只看路径与请求体。
    post: (path: string, body: unknown, opts?: unknown) => { apiPostOpts(opts); return apiPost(path, body) },
    get: (...args: unknown[]) => apiGet(...args),
  },
  // 构造签名与真实 ApiError 一致:(status, message)
  ApiError: class extends Error {
    status: number
    constructor(status: number, message: string) { super(message); this.status = status }
  },
}))

beforeEach(() => {
  apiPost.mockReset()
  apiPost.mockResolvedValue({})
  apiPostOpts.mockReset()
  localStorage.clear()      // v1.14.3:结果不确定的提交会记在本地，用例之间不串
  // v1.6.36:SellModal mount 时 useEffect 调 /api/calendar/find-workday 算 sell_date。
  // 默认 mock 返今天(non-fallback),不污染 SellModal 提交体 date 期望 — 个别测试
  // 若关心 date 字段值,可在用例内覆盖 apiGet.mockResolvedValueOnce。
  apiGet.mockReset()
  // v1.12.26:BuyModal 打开即取 /api/funds/{code}/buy-fee(招行口径默认申购费率),其余 GET 是成交日。
  apiGet.mockImplementation((url: string) => Promise.resolve(String(url).includes('/buy-fee')
    ? BUY_FEE_CMB
    : { from: '2026-06-08', delta: 0, date: '2026-06-08', fallback: false }))
})
afterEach(() => cleanup())

const BUY_FEE_CMB = { code: '000001', fee_rate: '0.0012', source_rate: '0.012', discount: '0.1', basis: 'cmb_discount' }

// 模拟真实 api.get:成交日请求挂起直到调用方取消，取消即以 AbortError 拒绝(与 fetch 一致)。返回各次成交日请求
// 收到的 signal;默认费率请求照常返回，不计入(它只在弹窗卸载时取消)。
function holdUntilAborted(): AbortSignal[] {
  const signals: AbortSignal[] = []
  apiGet.mockImplementation((url: string, opts: { signal: AbortSignal }) => {
    if (String(url).includes('/buy-fee')) return Promise.resolve(BUY_FEE_CMB)
    return new Promise((_resolve, reject) => {
      signals.push(opts.signal)
      opts.signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true })
    })
  })
  return signals
}

const workdayCalls = () => apiGet.mock.calls.filter(([url]) => String(url).includes('find-workday'))

// 宏任务边界：让已排队的拒绝 / 回调与随之而来的状态更新全部落地。
const flushAsync = () => act(async () => { await new Promise((r) => setTimeout(r, 0)) })

describe('互认买卖记账', () => {
  it('仅以本人确认的渠道费率提交，待结算使用两地交易日', async () => {
    apiGet.mockResolvedValueOnce({ code: '968998', basis: 'previous_trade', fee_rate: '0.003' })
    render(<BuyModal code="968998" name="示例" onClose={vi.fn()} onDone={vi.fn()} />)
    fireEvent.click(screen.getByRole('radio', { name: /待结算/ }))
    await flushAsync()
    expect(workdayCalls()[0][0]).toContain('mutual=true')
    expect(screen.getByRole('radio', { name: '渠道截止前' })).toBeTruthy()
    fireEvent.change(screen.getByLabelText('申购金额'), { target: { value: '25' } })
    fireEvent.click(screen.getByRole('button', { name: '确认买入' }))
    expect(apiPost).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: /采用上次同份额费率/ }))
    fireEvent.click(screen.getByRole('button', { name: '确认买入' }))
    await flushAsync()
    expect(apiPost).toHaveBeenCalledWith('/api/funds/968998/buy', expect.objectContaining({
      amount: '25', date: '2026-06-08', fee_rate: '0.003',
    }))
  })

  it('渠道费率表的天数递增，锁定申购确认周期和每档小数费率', async () => {
    render(<SellModal code="968998" name="示例" shares="100" onClose={vi.fn()} onDone={vi.fn()} />)
    await flushAsync()
    fireEvent.click(screen.getByRole('button', { name: '全部' }))
    fireEvent.click(screen.getByRole('checkbox', { name: /渠道费率表/ }))
    fireEvent.change(screen.getByLabelText('份额确认周期 T+N'), { target: { value: '1' } })
    fireEvent.change(screen.getByLabelText('第 1 档费率'), { target: { value: '0.01' } })
    fireEvent.click(screen.getByRole('button', { name: '添加一档' }))
    fireEvent.change(screen.getByLabelText('第 2 档起始天数'), { target: { value: '0' } })
    fireEvent.change(screen.getByLabelText('第 2 档费率'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: '确认卖出' }))
    expect(apiPost).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('第 2 档起始天数'), { target: { value: '7' } })
    fireEvent.click(screen.getByRole('button', { name: '确认卖出' }))
    await flushAsync()
    expect(apiPost).toHaveBeenCalledWith('/api/funds/968998/sell', expect.objectContaining({
      all: true, mutual_fee_schedule: {
        confirm_days: 1, tiers: [{ start_days: 0, rate: '0.01' }, { start_days: 7, rate: '0' }],
      },
    }))
  })

  it('部分赎回不套用境内阶梯费率，允许确认免手续费', async () => {
    render(<SellModal code="968998" name="示例" shares="100" onClose={vi.fn()} onDone={vi.fn()} />)
    await flushAsync()
    expect(workdayCalls()[0][0]).toContain('mutual=true')
    fireEvent.change(screen.getByLabelText('卖出份额'), { target: { value: '25' } })
    fireEvent.click(screen.getByRole('button', { name: '确认卖出' }))
    expect(apiPost).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('赎回费率'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: '确认卖出' }))
    await flushAsync()
    expect(apiPost).toHaveBeenCalledWith('/api/funds/968998/sell', expect.objectContaining({
      shares: '25', redeem_fee_rate: '0', date: '2026-06-08',
    }))
  })
})

describe('BuyModal 校验', () => {
  function setup() {
    const onClose = vi.fn()
    const onDone = vi.fn()
    render(<BuyModal code="000001" name="华夏成长" onClose={onClose} onDone={onDone} />)
    const sharesInput = screen.getByPlaceholderText('申购确认份额') as HTMLInputElement
    const navInput = screen.getByPlaceholderText('确认净值') as HTMLInputElement
    const submit = screen.getByRole('button', { name: /确认买入/ })
    return { sharesInput, navInput, submit, onClose, onDone }
  }

  it('空表单 → 提示「份额和买入净值必填」+ 不发请求', () => {
    const { submit } = setup()
    fireEvent.click(submit)
    expect(screen.getByText(/份额和买入净值必填/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('份额=0 → 提示「份额需为大于 0 的数字」', () => {
    const { sharesInput, navInput, submit } = setup()
    fireEvent.change(sharesInput, { target: { value: '0' } })
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.click(submit)
    expect(screen.getByText(/份额需为大于 0/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('净值=-1 → 提示「买入净值需为大于 0 的数字」', () => {
    const { sharesInput, navInput, submit } = setup()
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.change(navInput, { target: { value: '-1' } })
    fireEvent.click(submit)
    expect(screen.getByText(/买入净值需为大于 0/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('合法输入(100 份 × 1.5)→ 发 POST 请求', async () => {
    const { sharesInput, navInput, submit, onDone } = setup()
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.click(submit)
    await Promise.resolve()  // 等微任务跑完(api.post)
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalledWith('/api/funds/000001/buy', expect.objectContaining({ shares: '100', nav: '1.5' }))
    expect(onDone).toHaveBeenCalled()
  })
})

// v1.8.5:买入待结算(金额)模式 —— 切到「待结算」只填金额,POST {amount} 不带 shares/nav,
//   summary 用 ⏳ 待结算文案(对称 sell 的 pending 路径)。
describe('BuyModal 待结算模式 (v1.8.5)', () => {
  // v1.12.22:待结算按下单时段向交易日历取成交日，解析完成前提交按钮锁定 —— 先等成交日落到输入框再操作。
  async function setupPending() {
    const onClose = vi.fn()
    const onDone = vi.fn()
    render(<BuyModal code="000001" name="华夏成长" onClose={onClose} onDone={onDone} />)
    // 切到待结算模式
    fireEvent.click(screen.getByRole('radio', { name: /待结算/ }))
    await screen.findByDisplayValue('2026-06-08')
    const amountInput = screen.getByPlaceholderText(/含申购费的扣款总金额/) as HTMLInputElement
    const submit = screen.getByRole('button', { name: /确认买入/ })
    return { amountInput, submit, onClose, onDone }
  }

  it('待结算模式空金额 → 提示并不发请求', async () => {
    const { submit } = await setupPending()
    fireEvent.click(submit)
    expect(screen.getByText(/请填写申购金额/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('待结算金额=0 → 提示「申购金额需为大于 0」', async () => {
    const { amountInput, submit } = await setupPending()
    fireEvent.change(amountInput, { target: { value: '0' } })
    fireEvent.click(submit)
    expect(screen.getByText(/申购金额需为大于 0/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('合法金额 → POST {amount} 不带 shares/nav,summary 用 ⏳', async () => {
    const { amountInput, submit, onDone } = await setupPending()
    fireEvent.change(amountInput, { target: { value: '1000' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalledTimes(1)
    const [path, body] = apiPost.mock.calls[0]
    expect(path).toBe('/api/funds/000001/buy')
    expect((body as { amount?: unknown }).amount).toBe('1000')
    expect((body as { shares?: unknown }).shares).toBeUndefined()
    expect((body as { nav?: unknown }).nav).toBeUndefined()
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^⏳ 已记录待结算买入/), expect.not.stringContaining('¥'))
    // v1.12.22:成交日随下单时段明确带上，toast 说明按哪天净值确认
    expect((body as { date?: unknown }).date).toBe('2026-06-08')
    expect(onDone).toHaveBeenCalledWith(expect.stringContaining('(按 2026-06-08 净值确认)'), expect.stringContaining('(按 2026-06-08 净值确认)'))
  })

  it('切回即时模式 → 仍走份额+净值路径', async () => {
    const { onDone } = await setupPending()
    fireEvent.click(screen.getByRole('radio', { name: /即时/ }))
    fireEvent.change(screen.getByPlaceholderText('申购确认份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByPlaceholderText('确认净值'), { target: { value: '1.5' } })
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    await Promise.resolve()
    await Promise.resolve()
    const [, body] = apiPost.mock.calls[0]
    expect((body as { shares?: unknown }).shares).toBe('100')
    // 切回即时不沿用待结算自动算出的成交日
    expect((body as { date?: unknown }).date).toBeUndefined()
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^✓ 已买入/), expect.not.stringContaining('¥'))
  })
})


//   下一交易日 —— 现在默认按当前时间选时段，可改选，成交日按所选时段向交易日历取并明确带上提交。
describe('BuyModal 待结算下单时段 (v1.12.22)', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  function setBjt(month: number, day: number, hour: number, minute: number) {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(Date.UTC(2026, month - 1, day, hour - 8, minute, 0)))
  }

  function mockWorkdays() {
    apiGet.mockImplementation((url: string) => Promise.resolve(url.includes('/buy-fee')
      ? BUY_FEE_CMB
      : url.includes('delta=1')
        ? { from: '2026-10-13', delta: 1, date: '2026-10-14', fallback: false }
        : { from: '2026-10-13', delta: 0, date: '2026-10-13', fallback: false }))
  }

  async function openPending() {
    const onDone = vi.fn()
    render(<BuyModal code="007466" name="华泰柏瑞中证红利低波ETF联接A" onClose={() => {}} onDone={onDone} />)
    fireEvent.click(screen.getByRole('radio', { name: /待结算/ }))
    return { onDone }
  }

  it('即时模式不取成交日', () => {
    render(<BuyModal code="000001" name="华夏成长" onClose={() => {}} onDone={() => {}} />)
    expect(workdayCalls()).toHaveLength(0)
  })

  it('14:30 录入 → 默认「15:00 前」，按今天取成交日并带时段提交', async () => {
    setBjt(10, 13, 14, 30)
    mockWorkdays()
    await openPending()
    expect(screen.getByRole('radio', { name: /15:00 前/ }).getAttribute('aria-checked')).toBe('true')
    await screen.findByDisplayValue('2026-10-13')
    expect(apiGet.mock.calls.at(-1)![0]).toMatch(/from=2026-10-13&delta=0/)
    expect(screen.getByText('按 2026-10-13 净值确认')).toBeTruthy()
    fireEvent.change(screen.getByPlaceholderText(/含申购费的扣款总金额/), { target: { value: '3000' } })
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost.mock.calls[0][1]).toMatchObject({ amount: '3000', date: '2026-10-13', cutoff_mode: 'before15', fee_rate: '0.0012' })
  })

  it('超时后跨过下午三点重新打开，先展示原日期，再核对第一次的时段和标识', async () => {
    setBjt(10, 13, 14, 30)
    mockWorkdays()
    const send = () => fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    const enter = () => fireEvent.change(screen.getByPlaceholderText(/含申购费的扣款总金额/), { target: { value: '3000' } })
    await openPending()
    await screen.findByDisplayValue('2026-10-13')
    enter()
    apiPost.mockRejectedValueOnce(new ApiError(408, '超时'))
    send()
    await screen.findByText(/没有收到服务器/)
    cleanup()
    setBjt(10, 13, 15, 30)
    const { onDone } = await openPending()
    await screen.findByDisplayValue('2026-10-14')
    enter()
    send()
    expect(screen.getByText(/已恢复原日期/)).toBeTruthy()
    expect(apiPost).toHaveBeenCalledTimes(1)
    apiPost.mockResolvedValueOnce({ replayed: true })
    await act(async () => { send() })
    expect(apiPost.mock.calls[1]).toEqual(apiPost.mock.calls[0])
    expect(apiPostOpts.mock.calls[1][0].idempotencyKey).toBe(apiPostOpts.mock.calls[0][0].idempotencyKey)
    expect(onDone.mock.calls[0][0]).toContain(REPLAYED_NOTE)
  })

  it('15:01 录入、实际 15:00 前已在渠道下单 → 改选「15:00 前」，成交日回到当天', async () => {
    setBjt(10, 13, 15, 1)
    mockWorkdays()
    await openPending()
    expect(screen.getByRole('radio', { name: /15:00 后/ }).getAttribute('aria-checked')).toBe('true')
    await screen.findByDisplayValue('2026-10-14')
    fireEvent.click(screen.getByRole('radio', { name: /15:00 前/ }))
    // 切换后旧日期立即作废，新结果返回前不可提交
    expect((screen.getByRole('button', { name: /计算成交日/ }) as HTMLButtonElement).disabled).toBe(true)
    await screen.findByDisplayValue('2026-10-13')
    fireEvent.change(screen.getByPlaceholderText(/含申购费的扣款总金额/), { target: { value: '3000' } })
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost.mock.calls[0][1]).toMatchObject({ date: '2026-10-13', cutoff_mode: 'before15' })
  })

  it('成交日计算失败 → 提示手动选择；手填日期按补录提交、不附时段', async () => {
    setBjt(10, 13, 14, 30)
    apiGet.mockImplementation((url: string) => (url.includes('/buy-fee')
      ? Promise.resolve(BUY_FEE_CMB) : Promise.reject(new Error('network'))))
    await openPending()
    expect(await screen.findByText('自动计算失败，请手动选择成交日期')).toBeTruthy()
    fireEvent.change(screen.getByPlaceholderText(/含申购费的扣款总金额/), { target: { value: '3000' } })
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    expect(screen.getByText(/请填写成交日期/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('成交日期'), { target: { value: '2026-10-12' } })
    expect(screen.getByText('按 2026-10-12 净值确认（手动）')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    await Promise.resolve()
    await Promise.resolve()
    const body = apiPost.mock.calls[0][1] as Record<string, unknown>
    expect(body.date).toBe('2026-10-12')
    expect(body.cutoff_mode).toBeUndefined()
  })

  it('Review R4：成交日请求在途时手填日期 → 晚到的自动结果不覆盖手填', async () => {
    setBjt(10, 13, 15, 1)
    let release: (v: unknown) => void = () => {}
    apiGet.mockImplementation((url: string) => (url.includes('/buy-fee')
      ? Promise.resolve(BUY_FEE_CMB) : new Promise((resolve) => { release = resolve })))
    await openPending()
    fireEvent.change(screen.getByLabelText('成交日期'), { target: { value: '2026-10-13' } })
    await act(async () => { release({ from: '2026-10-13', delta: 1, date: '2026-10-14', fallback: false }) })
    expect((screen.getByLabelText('成交日期') as HTMLInputElement).value).toBe('2026-10-13')
    expect(screen.getByText('按 2026-10-13 净值确认（手动）')).toBeTruthy()
    fireEvent.change(screen.getByPlaceholderText(/含申购费的扣款总金额/), { target: { value: '3000' } })
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    await Promise.resolve()
    await Promise.resolve()
    const body = apiPost.mock.calls[0][1] as Record<string, unknown>
    expect(body.date).toBe('2026-10-13')
    expect(body.cutoff_mode).toBeUndefined()
  })

  it('Review R4：手填即取消在途请求，取消引起的失败不报「自动计算失败」', async () => {
    setBjt(10, 13, 15, 1)
    const signals = holdUntilAborted()
    await openPending()
    fireEvent.change(screen.getByLabelText('成交日期'), { target: { value: '2026-10-13' } })
    await flushAsync()
    expect(signals.length).toBeGreaterThan(0)
    expect(signals.every((s) => s.aborted)).toBe(true)
    expect(screen.queryByText(/自动计算失败/)).toBeNull()
    expect((screen.getByLabelText('成交日期') as HTMLInputElement).value).toBe('2026-10-13')
    expect(screen.getByText('按 2026-10-13 净值确认（手动）')).toBeTruthy()
  })
})

// v1.12.26:申购费率默认按招行口径(原费率 × 一折，取不到 0.08%)—— 打开即取，用户没动过就预填并说明依据。
describe('BuyModal 默认申购费率 (v1.12.26)', () => {
  function open() {
    render(<BuyModal code="000001" name="华夏成长" onClose={() => {}} onDone={() => {}} />)
    return screen.getByLabelText('申购费率(可选)') as HTMLInputElement
  }

  async function submitImmediate() {
    fireEvent.change(screen.getByPlaceholderText('申购确认份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByPlaceholderText('确认净值'), { target: { value: '1.5' } })
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    await Promise.resolve()
    await Promise.resolve()
    return apiPost.mock.calls[0][1] as Record<string, unknown>
  }

  it('打开即取默认费率、预填并说明依据，提交带上该费率', async () => {
    const fee = open()
    expect(apiGet.mock.calls[0][0]).toBe('/api/funds/000001/buy-fee')
    await screen.findByDisplayValue('0.0012')
    expect(fee.value).toBe('0.0012')
    expect(screen.getByText('招行一折：1.2% × 0.1 = 0.12%')).toBeTruthy()
    expect((await submitImmediate()).fee_rate).toBe('0.0012')
  })

  it('先手动改了费率 → 晚到的默认值不覆盖', async () => {
    let release: (v: unknown) => void = () => {}
    apiGet.mockImplementation(() => new Promise((resolve) => { release = resolve }))
    const fee = open()
    fireEvent.change(fee, { target: { value: '0.0015' } })
    await act(async () => { release(BUY_FEE_CMB) })
    expect(fee.value).toBe('0.0015')
    expect(screen.getByText('招行一折：1.2% × 0.1 = 0.12%')).toBeTruthy()
    expect((await submitImmediate()).fee_rate).toBe('0.0015')
  })

  it('原费率取不到 → 预填默认 0.08% 并说明', async () => {
    apiGet.mockResolvedValue({ ...BUY_FEE_CMB, fee_rate: '0.0008', source_rate: null, basis: 'fallback' })
    open()
    await screen.findByDisplayValue('0.0008')
    expect(screen.getByText('默认 0.08%')).toBeTruthy()
  })

  it.each([
    ['接口失败', () => Promise.reject(new Error('network'))],
    ['响应缺字段', () => Promise.resolve({})],
    ['费率非法', () => Promise.resolve({ ...BUY_FEE_CMB, fee_rate: '1.5' })],
  ])('%s → 不预填，留空提交交给服务端', async (_label, reply) => {
    apiGet.mockImplementation(reply)
    const fee = open()
    expect(await screen.findByText(/默认费率未取到/)).toBeTruthy()
    expect(fee.value).toBe('')
    expect((await submitImmediate()).fee_rate).toBeUndefined()
  })

  it('卸载时取消在途的默认费率请求', () => {
    const signals = [] as AbortSignal[]
    apiGet.mockImplementation((_url: string, opts: { signal: AbortSignal }) => {
      signals.push(opts.signal)
      return new Promise(() => {})
    })
    open()
    cleanup()
    expect(signals).toHaveLength(1)
    expect(signals[0].aborted).toBe(true)
  })
})

describe('SellModal 校验', () => {
  it('弹窗标题统一使用「卖出」而非「减仓」', () => {
    setup(200)
    expect(screen.getByText('卖出 · 华夏成长')).toBeTruthy()
    expect(screen.queryByText(/减仓/)).toBeNull()
  })

  function setup(held: number | undefined = 200) {
    const onClose = vi.fn()
    const onDone = vi.fn()
    render(<SellModal code="000001" name="华夏成长" shares={held} onClose={onClose} onDone={onDone} />)
    // 校验组不关心工作日接口时序，手动确认一个成交日，避免把日期解析状态混进其它字段断言。
    fireEvent.change(screen.getByLabelText('成交日期'), { target: { value: '2026-06-08' } })
    const sharesInput = screen.getByPlaceholderText('输入卖出份额') as HTMLInputElement
    const navInput = screen.getByPlaceholderText('确认净值') as HTMLInputElement
    const submit = screen.getByRole('button', { name: /确认卖出/ })
    return { sharesInput, navInput, submit, onClose, onDone }
  }

  it('卖出份额 > 当前持仓 → 提示并不发请求', () => {
    const { sharesInput, navInput, submit } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '500' } })
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.click(submit)
    expect(screen.getByText(/超过当前持仓/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('全部清仓 → 即使没填 shares 也通过校验', async () => {
    const { navInput, submit, onDone } = setup(200)
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.click(screen.getByRole('button', { name: /全部/ }))
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalledWith('/api/funds/000001/sell', expect.objectContaining({ all: true, nav: '1.5' }))
    expect(onDone).toHaveBeenCalled()
  })

  it('合法部分赎回(100 份 ≤ 200 持仓)→ 发请求', async () => {
    const { sharesInput, navInput, submit, onDone } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalledWith('/api/funds/000001/sell', expect.objectContaining({ shares: '100', nav: '1.5' }))
    expect(onDone).toHaveBeenCalled()
  })

  it('费率 >= 1 → 提示', () => {
    const { sharesInput, navInput, submit } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '50' } })
    fireEvent.change(navInput, { target: { value: '1.5' } })
    const feeRate = screen.getByPlaceholderText('如 0.005') as HTMLInputElement
    fireEvent.change(feeRate, { target: { value: '1.5' } })
    fireEvent.click(submit)
    expect(screen.getByText(/赎回费率需为 0 ~ 1/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  // v1.6.35:卖出净值改可选,留空走后端 pending_sells 路径。下面 5 个用例覆盖
  // 主分支 + 反推 line 52 改动(防止后续误恢复必填校验)+ summary 文案区分 ⏳/✓。
  it('nav 留空 → POST 不带 nav,summary 用 ⏳ 待结算文案', async () => {
    const { sharesInput, submit, onDone } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalledTimes(1)
    const [path, body] = apiPost.mock.calls[0]
    expect(path).toBe('/api/funds/000001/sell')
    expect((body as { nav?: unknown }).nav).toBeUndefined()
    expect((body as { shares?: unknown }).shares).toBe('100')
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^⏳ 已记录待结算赎回/))
    expect(onDone).toHaveBeenCalledWith(expect.stringContaining('等净值自动结算'))
  })

  // v1.6.51:全部清仓 + nav 留空 现与部分卖出同路径 —— POST 带 all 不带 nav,入 pending_sells
  //   (is_clear=true)等净值公布自动结算。原 v1.6.35 前端拦截已删;根因(结算抹 cost 误伤后续
  //   加仓)已在 core/engine/monitor.py _settle_pending_sells 治本(仅当结算时 shares≈0 才抹)。
  it('全部清仓 + nav 留空 → POST 带 all 不带 nav,⏳ 全部赎回 toast', async () => {
    const { submit, onDone } = setup(200)
    fireEvent.click(screen.getByRole('button', { name: /全部/ }))
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, body] = apiPost.mock.calls[0]
    expect((body as { all?: boolean }).all).toBe(true)
    expect((body as { nav?: unknown }).nav).toBeUndefined()
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^⏳ 已记录待结算赎回/))
    expect(onDone).toHaveBeenCalledWith(expect.stringContaining('全部赎回 · 等净值确认'))
  })

  it('手填 shares 等于持仓 + nav 留空 → 同样入待结算(等价 cleared_now 路径)', async () => {
    const { sharesInput, submit, onDone } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '200' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalledTimes(1)
    const [, body] = apiPost.mock.calls[0]
    expect((body as { shares?: unknown }).shares).toBe('200')
    expect((body as { nav?: unknown }).nav).toBeUndefined()
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^⏳ 已记录待结算赎回/))
  })

  it('全部清仓 + nav 填合法值 → 走即时分支 (即时清仓不触发抹零 bug,允许)', async () => {
    const { navInput, submit, onDone } = setup(200)
    fireEvent.click(screen.getByRole('button', { name: /全部/ }))
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    const [, body] = apiPost.mock.calls[0]
    expect((body as { all?: boolean }).all).toBe(true)
    expect((body as { nav?: unknown }).nav).toBe('1.5')
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^✓ 已卖出/))
    expect(onDone).toHaveBeenCalledWith(expect.stringContaining('全部清仓'))
  })

  it.each([
    [100.25, '1/2', '50.12'], [100.27, '1/2', '50.14'],
    [100.02, '1/4', '25.00'], [100.25, '1/3', '33.42'],
  ] as const)('比例预览与服务端十进制舍入一致 %s × %s', (held, fraction, preview) => {
    const { sharesInput } = setup(held)
    fireEvent.click(screen.getByRole('button', { name: fraction }))
    expect(sharesInput.value).toBe(preview)
  })

  it('picked 1/2 + nav 留空 → 仍可走待结算(部分赎回不触发 cleared_now)', async () => {
    const { submit, onDone } = setup(200)
    fireEvent.click(screen.getByRole('button', { name: '1/2' }))
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    const [, body] = apiPost.mock.calls[0]
    expect((body as { percent?: unknown }).percent).toBe(50)
    expect((body as { nav?: unknown }).nav).toBeUndefined()
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^⏳/))
  })

  it('nav 填了非法值 → 报错 + 不发请求(留空才是合法路径,非法值仍拦)', () => {
    const { sharesInput, navInput, submit } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.change(navInput, { target: { value: '-1' } })
    fireEvent.click(submit)
    expect(screen.getByText(/卖出净值需为大于 0/)).toBeTruthy()
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('nav 填了合法值 → 走即时分支 + summary 是 ✓ 不是 ⏳', async () => {
    const { sharesInput, navInput, submit, onDone } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    const [, body] = apiPost.mock.calls[0]
    expect((body as { nav?: unknown }).nav).toBe('1.5')
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^✓ 已卖出/))
    expect(onDone).not.toHaveBeenCalledWith(expect.stringContaining('⏳'))
    expect(onDone).not.toHaveBeenCalledWith(expect.stringContaining('等净值自动结算'))
  })

  it('结果提示带上后端锁定的赎回费率与依据', async () => {
    apiPost.mockResolvedValueOnce({ pending: false, pnl: 12.3, fee_rate: '0.0087566', fee_basis: 'fund_schedule_fifo', fee_note: null })
    const { sharesInput, navInput, submit, onDone } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(onDone).toHaveBeenCalledWith('✓ 已卖出 华夏成长 · 100 份 · 赎回费率 0.876%（依据：本基金费率表·先进先出）')
  })

  it('非精确依据 → 结果提示附说明', async () => {
    apiPost.mockResolvedValueOnce({
      pending: true, pnl: null, fee_rate: '0.0025', fee_basis: 'generic_fifo',
      fee_note: '未取到本基金赎回费率表，按通用费率档估算',
    })
    const { sharesInput, submit, onDone } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(onDone).toHaveBeenCalledWith(expect.stringContaining(
      '赎回费率 0.25%（依据：通用费率档·先进先出；未取到本基金赎回费率表，按通用费率档估算）'))
  })

  // ★ 反推 line 52 必填校验改动:先填 nav 触发非空 → 再清空 → 仍能走 pending,
  //   防止有人把 if(nav.trim()){...} 误改回 if(!nav.trim()){setError;return}。
  it('先填 nav 再清空 → 仍走待结算 + nav undefined(反推必填校验)', async () => {
    const { sharesInput, navInput, submit, onDone } = setup(200)
    fireEvent.change(sharesInput, { target: { value: '100' } })
    fireEvent.change(navInput, { target: { value: '1.5' } })
    fireEvent.change(navInput, { target: { value: '' } })
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalled()
    const [, body] = apiPost.mock.calls[0]
    expect((body as { nav?: unknown }).nav).toBeUndefined()
    expect(onDone).toHaveBeenCalledWith(expect.stringMatching(/^⏳/))
  })
})

// v1.6.36:SellModal 下单时段 (cutoffMode) 测试 — 智能默认 / mode 切换调 endpoint /
//   fallback hint 显示 / date 联动。
//
// Date.now spy 在 V8 下不影响 new Date()(后者直走 native syscall,不经 Date.now),
// 用 vi.useFakeTimers({ toFake: ['Date'] }) 才能控制 new Date() 行为。
// toFake 缩到 ['Date'] 避免 mock 全套 timer(setTimeout/setInterval) 干扰 Toast / waitFor。
describe('SellModal 下单时段 (v1.6.36)', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  // BJT = UTC + 8h。固定 system time 让 bjtHour() / bjtToday() 可断言。
  function setBjtTime(year: number, month: number, day: number, bjtHour: number) {
    vi.useFakeTimers({ toFake: ['Date'] })
    const utcHour = bjtHour - 8
    vi.setSystemTime(new Date(Date.UTC(year, month - 1, day, utcHour, 0, 0)))
  }

  function renderSellModal() {
    return render(<SellModal code="000001" name="华夏成长" shares={200} onClose={() => {}} onDone={() => {}} />)
  }

  it('mount 默认按 BJT 14:00 → 选「15:00 前」', () => {
    setBjtTime(2026, 6, 8, 14)
    renderSellModal()
    const before15 = screen.getByRole('radio', { name: /15:00 前/ })
    const after15 = screen.getByRole('radio', { name: /15:00 后/ })
    expect(before15.getAttribute('aria-checked')).toBe('true')
    expect(after15.getAttribute('aria-checked')).toBe('false')
  })

  it('mount 默认按 BJT 16:00 → 选「15:00 后」', () => {
    setBjtTime(2026, 6, 8, 16)
    renderSellModal()
    const after15 = screen.getByRole('radio', { name: /15:00 后/ })
    expect(after15.getAttribute('aria-checked')).toBe('true')
  })

  it('mount 时 useEffect 调 GET /api/calendar/find-workday delta=0 + from=今天 BJT', async () => {
    setBjtTime(2026, 6, 8, 14)
    renderSellModal()
    await Promise.resolve()
    await Promise.resolve()
    expect(apiGet).toHaveBeenCalled()
    const url = apiGet.mock.calls[0][0] as string
    expect(url).toMatch(/\/api\/calendar\/find-workday/)
    expect(url).toMatch(/from=2026-06-08/)
    expect(url).toMatch(/delta=0/)
  })

  it('切「15:00 后」→ 重调 endpoint delta=1', async () => {
    setBjtTime(2026, 6, 8, 14)
    renderSellModal()
    await Promise.resolve()
    await Promise.resolve()
    apiGet.mockClear()
    fireEvent.click(screen.getByRole('radio', { name: /15:00 后/ }))
    await Promise.resolve()
    await Promise.resolve()
    expect(apiGet).toHaveBeenCalledTimes(1)
    const url = apiGet.mock.calls[0][0] as string
    expect(url).toMatch(/delta=1/)
  })

  it('endpoint 返 fallback=true → 显示「节假日数据未覆盖」hint', async () => {
    setBjtTime(2026, 6, 8, 14)
    apiGet.mockResolvedValueOnce({ from: '2030-06-08', delta: 0, date: '2030-06-09', fallback: true })
    renderSellModal()
    // findByText 内部 polling 等 DOM 更新(setState → rerender),不依赖 Promise.resolve 轮数。
    expect(await screen.findByText(/节假日数据未覆盖/)).toBeTruthy()
  })

  it('endpoint 返 fallback=false → 不显示 hint', async () => {
    setBjtTime(2026, 6, 8, 14)
    apiGet.mockResolvedValueOnce({ from: '2026-06-08', delta: 0, date: '2026-06-08', fallback: false })
    renderSellModal()
    await Promise.resolve()
    await Promise.resolve()
    expect(screen.queryByText(/节假日数据未覆盖/)).toBeNull()
  })

  it('endpoint 失败(reject) → 锁住提交并要求手动确认成交日', async () => {
    setBjtTime(2026, 6, 8, 14)
    apiGet.mockRejectedValueOnce(new Error('network down'))
    renderSellModal()
    expect(await screen.findByText(/自动计算失败，请手动选择成交日期/)).toBeTruthy()
    const submit = screen.getByRole('button', { name: /确认卖出/ }) as HTMLButtonElement
    expect(submit.disabled).toBe(true)

    fireEvent.change(screen.getByLabelText('成交日期'), { target: { value: '2026-06-09' } })
    fireEvent.click(screen.getByRole('button', { name: /全部/ }))
    expect(submit.disabled).toBe(false)
    fireEvent.click(submit)
    await Promise.resolve()
    await Promise.resolve()
    expect(apiPost).toHaveBeenCalledWith('/api/funds/000001/sell', expect.objectContaining({ date: '2026-06-09' }))
  })

  it('手动清空自动日期 → 提示重新选择，不误报自动计算失败', async () => {
    setBjtTime(2026, 6, 8, 14)
    renderSellModal()
    const input = await screen.findByDisplayValue('2026-06-08') as HTMLInputElement

    fireEvent.change(input, { target: { value: '' } })
    expect(screen.getByText('请选择成交日期')).toBeTruthy()
    expect(screen.queryByText(/自动计算失败，请手动选择成交日期/)).toBeNull()
    expect((screen.getByRole('button', { name: /确认卖出/ }) as HTMLButtonElement).disabled).toBe(true)

    fireEvent.change(input, { target: { value: '2026-06-09' } })
    expect(screen.queryByText('请选择成交日期')).toBeNull()
  })

  it('成交日仍在解析时禁用提交，绝不省略 date 回退后端 today', () => {
    setBjtTime(2026, 6, 8, 16)
    apiGet.mockReturnValueOnce(new Promise(() => {}))
    renderSellModal()
    const submit = screen.getByRole('button', { name: /计算成交日/ }) as HTMLButtonElement
    expect(submit.disabled).toBe(true)
    expect((screen.getByLabelText('成交日期') as HTMLInputElement).value).toBe('')
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('切换下单时段立即清掉旧成交日，等待新模式解析完成', async () => {
    setBjtTime(2026, 6, 8, 14)
    renderSellModal()
    const input = screen.getByLabelText('成交日期') as HTMLInputElement
    await screen.findByDisplayValue('2026-06-08')

    apiGet.mockReturnValueOnce(new Promise(() => {}))
    fireEvent.click(screen.getByRole('radio', { name: /15:00 后/ }))
    expect(input.value).toBe('')
    expect((screen.getByRole('button', { name: /计算成交日/ }) as HTMLButtonElement).disabled).toBe(true)
  })
})

// v1.12.40:卖出弹窗不再显示 QDII 结算说明(当前提交口径与下单时段、净值标签重复)。
describe('SellModal 无 QDII 结算说明 (v1.12.40)', () => {
  it('QDII 基金卖出也不渲染结算说明', () => {
    render(<SellModal code="998205" name="示例全球股票(QDII)A" shares={73.25} onClose={() => {}} onDone={() => {}} />)
    expect(screen.queryByTestId('sell-qdii-hint')).toBeNull()
    expect(screen.queryByTestId('sell-qdii-submit-note')).toBeNull()
    expect(screen.queryByText('了解结算规则')).toBeNull()
  })
})

describe('SellModal 成交日竞态 (v1.12.22 Review R4 同类)', () => {
  it('成交日请求在途时手填日期 → 晚到的自动结果不覆盖手填', async () => {
    let release: (v: unknown) => void = () => {}
    apiGet.mockImplementation(() => new Promise((resolve) => { release = resolve }))
    render(<SellModal code="000001" name="华夏成长" shares={200} onClose={() => {}} onDone={() => {}} />)
    // Modal 走 portal 挂到 body，不在 render 返回的 container 里
    const input = document.querySelector('input[type="date"]') as HTMLInputElement
    fireEvent.change(input, { target: { value: '2026-06-05' } })
    await act(async () => { release({ from: '2026-06-08', delta: 0, date: '2026-06-08', fallback: false }) })
    expect(input.value).toBe('2026-06-05')
    expect(screen.queryByText(/自动计算失败/)).toBeNull()
  })

  it('手填即取消在途请求，取消引起的失败不报「自动计算失败」', async () => {
    const signals = holdUntilAborted()
    render(<SellModal code="000001" name="华夏成长" shares={200} onClose={() => {}} onDone={() => {}} />)
    const input = document.querySelector('input[type="date"]') as HTMLInputElement
    fireEvent.change(input, { target: { value: '2026-06-05' } })
    await flushAsync()
    expect(signals.length).toBeGreaterThan(0)
    expect(signals.every((s) => s.aborted)).toBe(true)
    expect(input.value).toBe('2026-06-05')
    expect(screen.queryByText(/自动计算失败/)).toBeNull()
  })
})

describe('SellModal 赎回费近似提示', () => {
  const APPROX = /赎回费为近似估算/
  const open = (props: { code?: string; feeApprox?: boolean }) =>
    render(<SellModal code="000001" name="示例" shares={200} onClose={vi.fn()} onDone={vi.fn()} {...props} />)

  it('批次资料不全时提前说明，填写费率后收起；不拦提交，也不改请求内容', async () => {
    open({ feeApprox: true })
    await screen.findByDisplayValue('2026-06-08')
    expect(screen.getByText(APPROX)).toBeTruthy()
    const fee = screen.getByLabelText('赎回费率(可选)')
    fireEvent.change(fee, { target: { value: '0.005' } })
    expect(screen.queryByText(APPROX)).toBeNull()
    fireEvent.change(fee, { target: { value: '' } })
    expect(screen.getByText(APPROX)).toBeTruthy()
    fireEvent.change(screen.getByLabelText('卖出份额'), { target: { value: '100' } })
    fireEvent.click(screen.getByRole('button', { name: '确认卖出' }))
    await flushAsync()
    expect(apiPost).toHaveBeenCalledTimes(1)
    expect(apiPost.mock.calls[0][1].redeem_fee_rate).toBeUndefined()
    expect(Object.keys(apiPost.mock.calls[0][1])).not.toContain('feeApprox')
  })

  it('批次齐全、旧快照缺字段或互认份额不显示', async () => {
    for (const props of [{ feeApprox: false }, {}, { code: '968998', feeApprox: true }]) {
      open(props)
      await flushAsync()
      expect(screen.queryByText(APPROX)).toBeNull()
      cleanup()
    }
  })
})

describe('SellModal 手改成交日不附带自动时段', () => {
  const nextDay = '2026-06-09'
  const bodyOf = (i: number) => apiPost.mock.calls[i][1] as Record<string, unknown>
  const submit = async () => {
    fireEvent.click(screen.getByRole('button', { name: '确认卖出' }))
    await flushAsync()
  }
  const open = async () => {
    render(<SellModal code="000001" name="华夏成长" shares={200} onClose={vi.fn()} onDone={vi.fn()} />)
    await screen.findByDisplayValue('2026-06-08')
    fireEvent.change(screen.getByLabelText('卖出份额'), { target: { value: '100' } })
  }
  const pickNextDay = () => fireEvent.change(screen.getByLabelText('成交日期'), { target: { value: nextDay } })

  beforeEach(() => { vi.useFakeTimers({ toFake: ['Date'] }); vi.setSystemTime(Date.UTC(2026, 5, 8, 6)) })   // 北京 14:00
  afterEach(() => vi.useRealTimers())

  it('自动日期照旧带时段；手改为下一交易日且净值留空时只带日期', async () => {
    await open()
    await submit()
    expect(bodyOf(0)).toMatchObject({ date: '2026-06-08', cutoff_mode: 'before15' })
    cleanup()
    await open()
    pickNextDay()
    await submit()
    expect(bodyOf(1).date).toBe(nextDay)
    expect(bodyOf(1).cutoff_mode).toBeUndefined()
    expect(bodyOf(1).nav).toBeUndefined()
  })

  it('手改后再切时段会重新算日期并重新带上时段', async () => {
    await open()
    pickNextDay()
    apiGet.mockResolvedValueOnce({ from: '2026-06-08', delta: 1, date: nextDay, fallback: false })
    fireEvent.click(screen.getByRole('radio', { name: /15:00 后/ }))
    await screen.findByDisplayValue(nextDay)
    await submit()
    expect(bodyOf(0)).toMatchObject({ date: nextDay, cutoff_mode: 'after15' })
  })

  it('手改日期的提交超时后重试、重开弹窗再提，沿用原标识与原请求内容', async () => {
    const keyOf = (i: number) => apiPostOpts.mock.calls[i][0] as { idempotencyKey: string; idempotencyRetry: boolean }
    apiPost.mockRejectedValue(new ApiError(408, '请求超时'))
    await open()
    pickNextDay()
    await submit()
    await submit()
    cleanup()
    await open()
    pickNextDay()
    await submit()
    expect(apiPost).toHaveBeenCalledTimes(3)
    expect(new Set([0, 1, 2].map((i) => keyOf(i).idempotencyKey)).size).toBe(1)
    expect([0, 1, 2].map((i) => keyOf(i).idempotencyRetry)).toEqual([false, true, true])
    expect([1, 2].map(bodyOf)).toEqual([bodyOf(0), bodyOf(0)])
  })

  it('升级前已发出、带着时段的手改日期请求，重提仍认得是同一笔', async () => {
    const legacy = { nav: undefined, date: nextDay, cutoff_mode: 'after15', redeem_fee_rate: undefined, shares: '100' }
    rememberSubmit('sell', '000001', planSubmit('sell', '000001', legacy, 'legacy-key-0123456789'))
    await open()
    pickNextDay()
    await submit()
    expect(apiPostOpts.mock.calls[0][0]).toMatchObject({ idempotencyKey: 'legacy-key-0123456789', idempotencyRetry: true })
    expect(bodyOf(0).cutoff_mode).toBe('after15')
  })

  it('升级前那笔日期与时段冲突、服务端明确拒绝时，不再一直沿用，下一次按新内容提交', async () => {
    const legacy = { nav: undefined, date: nextDay, cutoff_mode: 'before15', redeem_fee_rate: undefined, shares: '100' }
    rememberSubmit('sell', '000001', planSubmit('sell', '000001', legacy, 'legacy-key-0123456789'))
    apiPost.mockRejectedValueOnce(new ApiError(400, '待结算成交日须为当前下单时段按交易日历计算的目标日期'))
    await open()
    pickNextDay()
    await submit()
    expect(bodyOf(0).cutoff_mode).toBe('before15')
    await submit()
    expect(bodyOf(1)).toMatchObject({ date: nextDay, shares: '100' })
    expect(bodyOf(1).cutoff_mode).toBeUndefined()
    const second = apiPostOpts.mock.calls[1][0] as { idempotencyKey: string; idempotencyRetry: boolean }
    expect(second.idempotencyKey).not.toBe('legacy-key-0123456789')
    expect(second.idempotencyRetry).toBe(false)
  })
})

describe('买卖提交的去重标识与结果提示(v1.14.3)', () => {
  const KEY_FORMAT = /^[A-Za-z0-9_-]{16,64}$/
  const optsOfCall = (i: number) => apiPostOpts.mock.calls[i][0] as { idempotencyKey?: string; idempotencyRetry?: boolean } | undefined
  const keyOfCall = (i: number) => optsOfCall(i)?.idempotencyKey
  const settle = () => act(async () => { await Promise.resolve(); await Promise.resolve() })
  const UNCERTAIN_BUY = '没有收到服务器的回应，这笔买入可能已经记账。再点一次「确认买入」会先核对，已记过的不会重复记账。'
  const UNCERTAIN_SELL = '没有收到服务器的回应，这笔卖出可能已经记账。再点一次「确认卖出」会先核对，已记过的不会重复记账。'

  function openBuy() {
    const onDone = vi.fn()
    const view = render(<BuyModal code="000001" name="华夏成长" onClose={vi.fn()} onDone={onDone} />)
    fireEvent.change(screen.getByPlaceholderText('申购确认份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByPlaceholderText('确认净值'), { target: { value: '1.5' } })
    const submit = async () => { fireEvent.click(screen.getByRole('button', { name: /确认买入/ })); await settle() }
    return { onDone, view, submit }
  }

  function openSell() {
    const onDone = vi.fn()
    render(<SellModal code="000001" name="华夏成长" shares={200} onClose={vi.fn()} onDone={onDone} />)
    fireEvent.change(screen.getByLabelText('成交日期'), { target: { value: '2026-06-08' } })
    fireEvent.change(screen.getByPlaceholderText('输入卖出份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByPlaceholderText('确认净值'), { target: { value: '1.5' } })
    const submit = async () => { fireEvent.click(screen.getByRole('button', { name: /确认卖出/ })); await settle() }
    return { onDone, submit }
  }

  it('买入:超时后重试沿用同一个标识，命中已记录的那一笔时提示未重复记账', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const { onDone, submit } = openBuy()
    await submit()
    expect(screen.getByText(UNCERTAIN_BUY)).toBeTruthy()
    expect(onDone).not.toHaveBeenCalled()

    apiPost.mockResolvedValueOnce({ ok: true, pending: false, replayed: true })
    await submit()
    expect(apiPost).toHaveBeenCalledTimes(2)
    expect(keyOfCall(0)).toMatch(KEY_FORMAT)
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect(apiPost.mock.calls[1]).toEqual(apiPost.mock.calls[0])       // 同一笔:路径与请求体不变
    expect(onDone).toHaveBeenCalledWith(`✓ 已买入 华夏成长 · ≈¥150.00(100 份 × 1.5)${REPLAYED_NOTE}`, `✓ 已买入 华夏成长${REPLAYED_NOTE}`)
  })

  it('买入:首次就成功时提示不带「未重复记账」', async () => {
    const { onDone, submit } = openBuy()
    await submit()
    expect(onDone).toHaveBeenCalledWith('✓ 已买入 华夏成长 · ≈¥150.00(100 份 × 1.5)', '✓ 已买入 华夏成长')
  })

  it.each([
    ['断网(fetch 抛 TypeError)', new TypeError('Failed to fetch')],
    ['服务端 500', new ApiError(500, '请求失败(500)')],
    ['网关 504', new ApiError(504, '请求失败(504)')],
  ])('买入:%s 按「不确定是否已记账」提示', async (_label, failure) => {
    apiPost.mockRejectedValueOnce(failure)
    const { onDone, submit } = openBuy()
    await submit()
    expect(screen.getByText(UNCERTAIN_BUY)).toBeTruthy()
    expect(onDone).not.toHaveBeenCalled()
  })

  it.each([
    [400, '基金 000001 不存在'],
    [409, '上一次提交已经记账，这次内容不同、没有再提交；请关闭弹窗，刷新后核对流水'],
    [422, '份额：需大于 0'],
    [429, '操作过于频繁'],
  ])('买入:明确失败(%i)照原样显示服务端的话', async (status, message) => {
    apiPost.mockRejectedValueOnce(new ApiError(status, message))
    const { submit } = openBuy()
    await submit()
    expect(screen.getByText(message)).toBeTruthy()
    expect(screen.queryByText(UNCERTAIN_BUY)).toBeNull()
  })

  it('买入:401 不提示(由会话层处理)', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(401, '未登录'))
    const { onDone, submit } = openBuy()
    await submit()
    expect(screen.queryByText('未登录')).toBeNull()
    expect(screen.queryByText(UNCERTAIN_BUY)).toBeNull()
    expect(onDone).not.toHaveBeenCalled()
  })

  it('每次打开弹窗换一个标识', async () => {
    const first = openBuy()
    await first.submit()
    first.view.unmount()
    const second = openBuy()
    await second.submit()
    expect(keyOfCall(0)).toMatch(KEY_FORMAT)
    expect(keyOfCall(1)).toMatch(KEY_FORMAT)
    expect(keyOfCall(1)).not.toBe(keyOfCall(0))
  })

  it('卖出:超时后重试沿用同一个标识，命中已记录的那一笔时提示未重复记账', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const { onDone, submit } = openSell()
    await submit()
    expect(screen.getByText(UNCERTAIN_SELL)).toBeTruthy()
    expect(onDone).not.toHaveBeenCalled()

    apiPost.mockResolvedValueOnce({ pending: false, pnl: 12.3, fee_rate: '0.005', fee_basis: 'explicit', fee_note: null, replayed: true })
    await submit()
    expect(keyOfCall(0)).toMatch(KEY_FORMAT)
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect(apiPost.mock.calls[1]).toEqual(apiPost.mock.calls[0])
    const summary = onDone.mock.calls[0][0] as string
    expect(summary.startsWith('✓ 已卖出 华夏成长 · 100 份')).toBe(true)
    expect(summary.endsWith(REPLAYED_NOTE)).toBe(true)
  })

  // first_full P2:标识只在弹窗内存里时，超时后刷新页面 / 重开弹窗再提交同一笔就是新标识，首次那笔若已落账仍会重复。
  it('买入:超时后重开弹窗原样重提 → 沿用原标识；成功后不再沿用', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const first = openBuy()
    await first.submit()
    first.view.unmount()                                   // 相当于刷新页面 / 关掉弹窗

    apiPost.mockResolvedValueOnce({ ok: true, pending: false, replayed: true })
    const second = openBuy()
    await second.submit()
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect(second.onDone).toHaveBeenCalledWith(expect.stringContaining(REPLAYED_NOTE), expect.stringContaining(REPLAYED_NOTE))
    second.view.unmount()

    const third = openBuy()                                // 那笔已有明确结果:同样内容是新的一笔
    await third.submit()
    expect(keyOfCall(2)).toMatch(KEY_FORMAT)
    expect(keyOfCall(2)).not.toBe(keyOfCall(0))
  })

  it('买入:超时后重开弹窗改了内容 → 新标识(视为另一笔)', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const first = openBuy()
    await first.submit()
    first.view.unmount()

    const second = openBuy()
    fireEvent.change(screen.getByPlaceholderText('申购确认份额'), { target: { value: '200' } })
    await second.submit()
    expect(keyOfCall(1)).not.toBe(keyOfCall(0))
  })

  it.each([
    '上一次提交已经记账，这次内容不同、没有再提交；请关闭弹窗，刷新后核对流水',
    '上一次提交的结果无法确认；请关闭弹窗，刷新后核对流水，确认没有记账再重新提交',
  ])('买入:服务端答复去核对流水(409)后，重开弹窗不再沿用那个标识:%s', async (detail) => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const first = openBuy()
    await first.submit()
    apiPost.mockRejectedValueOnce(new ApiError(409, detail))
    await first.submit()
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect(screen.getByText(detail)).toBeTruthy()
    first.view.unmount()

    const second = openBuy()
    await second.submit()
    expect(keyOfCall(2)).not.toBe(keyOfCall(0))
  })

  it.each([
    [429, '操作过于频繁'],
    [400, '份额不合法'],
  ])('买入:重试得到别的明确失败(%i)时仍记着那笔，之后原样重提继续沿用', async (status, message) => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const first = openBuy()
    await first.submit()
    apiPost.mockRejectedValueOnce(new ApiError(status, message))
    await first.submit()
    first.view.unmount()

    const second = openBuy()
    await second.submit()
    expect(keyOfCall(2)).toBe(keyOfCall(0))
  })

  it('卖出已扣份额导致余量不足也能核对首次提交', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    await openSell().submit()
    cleanup()
    apiPost.mockResolvedValueOnce({ pending: false, replayed: true })
    const onDone = vi.fn()
    render(<SellModal code="000001" name="示例" shares={50} onClose={vi.fn()} onDone={onDone} />)
    fireEvent.change(screen.getByLabelText('成交日期'), { target: { value: '2026-06-08' } })
    fireEvent.change(screen.getByPlaceholderText('输入卖出份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByPlaceholderText('确认净值'), { target: { value: '1.5' } })
    fireEvent.click(screen.getByRole('button', { name: /确认卖出/ }))
    await settle()
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect(onDone.mock.calls[0][0]).toContain(REPLAYED_NOTE)
  })

  it('卖出:超时后重开弹窗原样重提 → 沿用原标识', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const first = openSell()
    await first.submit()
    cleanup()

    apiPost.mockResolvedValueOnce({ pending: false, pnl: 12.3, fee_rate: '0.005', fee_basis: 'explicit', fee_note: null, replayed: true })
    const second = openSell()
    await second.submit()
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect((second.onDone.mock.calls[0][0] as string).endsWith(REPLAYED_NOTE)).toBe(true)
  })

  // fix_incremental P1:首次在默认费率到之前提交并超时；重开后费率已自动预填。请求体若因此不同就成了新标识，
  //   首次那笔若已落账会重复 —— 自动预填的费率不算这笔提交的内容，重发的请求体与首次相同。
  it('买入:重开弹窗后自动预填的费率不让同一笔变成新标识', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const first = openBuy()                                // 默认费率还没到就提交
    await first.submit()
    expect((apiPost.mock.calls[0][1] as Record<string, unknown>).fee_rate).toBeUndefined()
    first.view.unmount()

    const onDone = vi.fn()
    render(<BuyModal code="000001" name="华夏成长" onClose={vi.fn()} onDone={onDone} />)
    await flushAsync()                                     // 这次等默认费率到了、自动预填
    expect((screen.getByLabelText('申购费率(可选)') as HTMLInputElement).value).toBe('0.0012')
    fireEvent.change(screen.getByPlaceholderText('申购确认份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByPlaceholderText('确认净值'), { target: { value: '1.5' } })
    apiPost.mockResolvedValueOnce({ ok: true, pending: false, replayed: true })
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    await settle()
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect(JSON.stringify(apiPost.mock.calls[1])).toBe(JSON.stringify(apiPost.mock.calls[0]))      // 请求体与首次相同
    expect(optsOfCall(1)?.idempotencyRetry).toBe(true)
    expect(onDone).toHaveBeenCalledWith(expect.stringContaining(REPLAYED_NOTE), expect.stringContaining(REPLAYED_NOTE))
  })

  it('买入:首次带着自动预填的费率提交，重开后没等预填就提交 → 仍是同一笔，重发当时的费率', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const onDone = vi.fn()
    const view = render(<BuyModal code="000001" name="华夏成长" onClose={vi.fn()} onDone={onDone} />)
    await flushAsync()
    fireEvent.change(screen.getByPlaceholderText('申购确认份额'), { target: { value: '100' } })
    fireEvent.change(screen.getByPlaceholderText('确认净值'), { target: { value: '1.5' } })
    fireEvent.click(screen.getByRole('button', { name: /确认买入/ }))
    await settle()
    expect((apiPost.mock.calls[0][1] as Record<string, unknown>).fee_rate).toBe('0.0012')
    view.unmount()

    const second = openBuy()                               // 默认费率还没到就提交
    await second.submit()
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect((apiPost.mock.calls[1][1] as Record<string, unknown>).fee_rate).toBe('0.0012')
  })

  it('买入:重开后亲手把费率改成别的值 → 另一笔', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const first = openBuy()
    await first.submit()
    first.view.unmount()

    const second = openBuy()
    fireEvent.change(screen.getByLabelText('申购费率(可选)'), { target: { value: '0.002' } })
    await second.submit()
    expect(keyOfCall(1)).not.toBe(keyOfCall(0))
    expect((apiPost.mock.calls[1][1] as Record<string, unknown>).fee_rate).toBe('0.002')
  })

  // fix_incremental P2:此前只在捕获到错误之后才记下标识，请求还没返回就刷新页面 / 关掉 App，再提交就是新标识
  it.each([
    ['买入', openBuy],
    ['卖出', openSell],
  ])('%s:提交途中页面没了(请求还没返回)，重开后原样重提沿用同一个标识并标明是重试', async (_label, open) => {
    apiPost.mockReturnValueOnce(new Promise(() => {}))     // 首次请求一直没有返回
    const first = open()
    await first.submit()
    cleanup()                                              // 相当于刷新页面 / 关掉 App
    const second = open()
    await second.submit()
    expect(apiPost).toHaveBeenCalledTimes(2)
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect(optsOfCall(0)?.idempotencyRetry).toBe(false)
    expect(optsOfCall(1)?.idempotencyRetry).toBe(true)
    expect(second.onDone).toHaveBeenCalled()
  })

  // fix_incremental 第二轮 P1:会话在请求途中结束时请求层本地抛 401，服务端可能已经记了账
  it('买入:提交时会话结束(本地 401)不清标识，重新进入后原样重提仍沿用', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(401, '未登录'))
    const first = openBuy()
    await first.submit()
    expect(screen.queryByText('未登录')).toBeNull()
    first.view.unmount()

    apiPost.mockResolvedValueOnce({ ok: true, pending: false, replayed: true })
    const second = openBuy()
    await second.submit()
    expect(keyOfCall(1)).toBe(keyOfCall(0))
    expect(optsOfCall(1)?.idempotencyRetry).toBe(true)
    expect(second.onDone).toHaveBeenCalledWith(expect.stringContaining(REPLAYED_NOTE), expect.stringContaining(REPLAYED_NOTE))
  })

  it('同一个弹窗里超时后再点:标明是重试；首次提交不标', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
    const { submit } = openBuy()
    await submit()
    await submit()
    expect([optsOfCall(0)?.idempotencyRetry, optsOfCall(1)?.idempotencyRetry]).toEqual([false, true])
  })

  // 旧版本审查 P2 的余项:浏览器本地存储用不了(隐私模式等)时改记在页面内存里。服务端的去重记录丢了的时候，
  //   只能靠「这个标识发过」的标记分出重提和新的一笔，同一弹窗里再点一次不能漏标。
  it('本地存储不可用:同一个弹窗里超时后再点仍标明是重试，重开弹窗原样重提仍沿用', async () => {
    const denied = () => { throw new DOMException('denied', 'SecurityError') }
    vi.stubGlobal('localStorage', { getItem: denied, setItem: denied, removeItem: denied, clear: () => {} })
    try {
      apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
      apiPost.mockRejectedValueOnce(new ApiError(408, '请求超时，请稍后重试'))
      const first = openBuy()
      await first.submit()
      await first.submit()
      expect([optsOfCall(0)?.idempotencyRetry, optsOfCall(1)?.idempotencyRetry]).toEqual([false, true])
      expect(keyOfCall(1)).toBe(keyOfCall(0))
      first.view.unmount()

      const second = openBuy()                             // 没刷新页面:内存里还记着
      await second.submit()
      expect(keyOfCall(2)).toBe(keyOfCall(0))
      expect(optsOfCall(2)?.idempotencyRetry).toBe(true)
    } finally {
      vi.unstubAllGlobals()
      resetSubmitMemory()
    }
  })

  it('卖出:明确失败照原样显示，首次成功不带「未重复记账」', async () => {
    apiPost.mockRejectedValueOnce(new ApiError(400, '卖出份额超过持仓'))
    const { onDone, submit } = openSell()
    await submit()
    expect(screen.getByText('卖出份额超过持仓')).toBeTruthy()
    expect(screen.queryByText(UNCERTAIN_SELL)).toBeNull()
    await submit()
    expect((onDone.mock.calls[0][0] as string).includes(REPLAYED_NOTE)).toBe(false)
  })
})

/** @vitest-environment jsdom */
// v1.6.37:HistoryList 单测。
//   验证 loading / error+retry / 空 history / buy+sell 渲染 / pending 标 ⏳ /
//   sell pnl 颜色 / nav null(pending)显示 —。

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import HistoryList from './HistoryList'
import { ApiError } from '../../api/client'
import { MaskContext } from '../MaskContext'

const apiGet = vi.fn()
const apiPost = vi.fn()
vi.mock('../../api/client', () => ({
  api: {
    get: (...args: unknown[]) => apiGet(...args),
    post: (...args: unknown[]) => apiPost(...args),
  },
  ApiError: class extends Error {
    status: number
    constructor(status: number, message: string) {
      super(message)
      this.status = status
    }
  },
}))

beforeEach(() => {
  apiGet.mockReset()
  apiPost.mockReset()
})
afterEach(() => cleanup())

async function flush(times = 3) {
  for (let i = 0; i < times; i++) {
    await Promise.resolve()
  }
}

describe('HistoryList', () => {
  it('loading:挂载 → API 未 resolve 时显示「加载交易记录…」', () => {
    apiGet.mockReturnValue(new Promise(() => {})) // 永不 resolve
    render(<HistoryList code="000001" />)
    expect(screen.getByText(/加载交易记录/)).toBeTruthy()
  })

  it('error + 无 data:显示「加载失败 · 重试」按钮', async () => {
    apiGet.mockRejectedValueOnce(new Error('500 server error'))
    render(<HistoryList code="000001" />)
    expect(await screen.findByText(/交易记录加载失败/)).toBeTruthy()
    expect(screen.getByText('重试')).toBeTruthy()
  })

  it('error 后点重试:重新调 API(deps 变化重跑 useEffect)', async () => {
    apiGet.mockRejectedValueOnce(new Error('first fail'))
    render(<HistoryList code="000001" />)
    await screen.findByText('重试')
    expect(apiGet).toHaveBeenCalledTimes(1)
    apiGet.mockResolvedValueOnce({ code: '000001', name: 'X', history: [] })
    fireEvent.click(screen.getByText('重试'))
    await flush()
    expect(apiGet).toHaveBeenCalledTimes(2)
  })

  it('空 history:显示「暂无交易记录」', async () => {
    apiGet.mockResolvedValueOnce({ code: '000001', name: '测试基金', history: [] })
    render(<HistoryList code="000001" />)
    expect(await screen.findByText('暂无交易记录')).toBeTruthy()
  })

  it('buy + sell 混合渲染:展示日期 / 类型 / 份额 / 净值 / 盈亏', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [
        { type: 'sell', date: '2026-06-08', shares: '500.5', nav: '1.2345', pnl: '123.45' },
        { type: 'buy', date: '2026-05-20', shares: '1000.00', nav: '1.1000' },
      ],
    })
    render(<HistoryList code="000001" />)
    await screen.findByText('✓ 卖出')
    expect(screen.getByText('✓ 买入')).toBeTruthy()
    expect(screen.getAllByRole('row').length).toBe(3) // 1 thead + 2 tbody
    expect(screen.getByText('2026-06-08')).toBeTruthy()
    expect(screen.getByText('2026-05-20')).toBeTruthy()
    expect(screen.getByText('500.50')).toBeTruthy()  // fmtNum digits=2
    expect(screen.getByText('1.2345')).toBeTruthy()  // fmtNav digits=4
  })

  it('顺延成交的记录标出原定成交日(v1.14.3)，其余行不带', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [
        { type: 'buy', date: '2026-08-07', applied_date: '2026-08-06', shares: '100.00', nav: '1.2800' },
        { type: 'buy', date: '2026-05-20', shares: '1000.00', nav: '1.1000' },
      ],
    })
    render(<HistoryList code="000001" />)
    await screen.findAllByText('✓ 买入')
    expect(screen.getByText('2026-08-07')).toBeTruthy()
    expect(screen.getByText('原定 2026-08-06，顺延')).toBeTruthy()
    expect(screen.getAllByText(/顺延/)).toHaveLength(1)
    expect(screen.getByText('2026-05-20')).toBeTruthy()
  })

  // final_consistency P2:applied_date 在 funds.json 里按未知键原样保留，恢复了含坏值的备份后可能不是字符串 ——
  //   对象曾触发 "Objects are not valid as a React child"，数字曾触发 "s.slice is not a function"，整张表渲染不出来。
  it.each([
    ['对象', { y: 2026 }, '原定 {"y":2026}，顺延'],
    ['数字', 20260806, '原定 2026-08-06，顺延'],
    ['布尔', false, '原定 false，顺延'],
    ['后端投影成的文字', "{'y': 2026}", "原定 {'y': 2026}，顺延"],
  ])('原定成交日不是日期字符串(%s)时照样渲染，坏值看得见', async (_label, applied, shown) => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [
        { type: 'buy', date: '2026-08-07', applied_date: applied, shares: '100.00', nav: '1.2800' },
        { type: 'buy', date: '2026-05-20', shares: '1000.00', nav: '1.1000' },
      ],
    })
    render(<HistoryList code="000001" />)
    await screen.findAllByText('✓ 买入')
    expect(screen.getByText(shown)).toBeTruthy()
    expect(screen.getByText('2026-08-07')).toBeTruthy()
    expect(screen.getByText('2026-05-20')).toBeTruthy()
  })

  it.each([['null', null], ['空字符串', '']])('原定成交日为 %s 时按没有顺延显示', async (_label, applied) => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [{ type: 'buy', date: '2026-08-07', applied_date: applied, shares: '100.00', nav: '1.2800' }],
    })
    render(<HistoryList code="000001" />)
    await screen.findByText('✓ 买入')
    expect(screen.getByText('2026-08-07')).toBeTruthy()
    expect(screen.queryByText(/顺延/)).toBeNull()
  })

  it('sell pending(nav=null, pnl=null):标 ⏳ 待结算赎回,净值/盈亏 显「—」', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [
        { type: 'sell', date: '2026-06-08', shares: '500.5', nav: null, pnl: null, pending: true },
      ],
    })
    render(<HistoryList code="000001" />)
    expect(await screen.findByText('⏳ 待结算赎回')).toBeTruthy()
    // pending 行 nav / pnl 都显示 — (1 tbody row, 共 2 个 — 单元格)
    const dashes = screen.getAllByRole('cell').filter((td) => td.textContent === '—')
    expect(dashes.length).toBe(2)
  })

  it('buy pending(v1.8.5,shares=null):标 ⏳ 待结算买入 ¥金额,份额/净值/盈亏 显「—」', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [
        { type: 'buy', date: '2026-06-25', shares: null, nav: null, pnl: null, pending: true, amount: '1000.00' },
      ],
    })
    render(<HistoryList code="000001" />)
    // 类型标「待结算买入」而非「待结算赎回」,带金额
    expect(await screen.findByText('⏳ 待结算买入')).toBeTruthy()
    expect(screen.getByText(/申购金额 ¥1,?000\.00/)).toBeTruthy()
    expect(screen.queryByText(/待结算赎回/)).toBeNull()
    // 份额/净值/盈亏 三列都显示 —
    const dashes = screen.getAllByRole('cell').filter((td) => td.textContent === '—')
    expect(dashes.length).toBe(3)
  })

  it('pending 契约展示下单日、预计成交日、阶段、下一步与卖出参考金额', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [{
        type: 'sell', date: '2026-07-23', shares: '100', nav: null, pnl: null, pending: true,
        reference_amount: '123.45', submitted_at: '2026-07-22T15:01:02+08:00',
        order_date: '2026-07-22', expected_trade_date: '2026-07-23',
        stage: 'retrying', stage_label: '等待系统重试', next_action: '系统将在下次刷新时自动重试',
      }],
    })
    render(<HistoryList code="000001" />)
    expect(await screen.findByText('下单 2026-07-22')).toBeTruthy()
    expect(screen.getByText('预计成交 2026-07-23')).toBeTruthy()
    expect(screen.getByText(/参考成本 ¥123\.45/)).toBeTruthy()
    expect(screen.getByText('阶段：等待系统重试')).toBeTruthy()
    expect(screen.getByText('下一步：系统将在下次刷新时自动重试')).toBeTruthy()
  })

  it('sell 已结算 pnl > 0:盈亏单元格带 up 类(涨色)', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [{ type: 'sell', date: '2026-06-08', shares: '100', nav: '1.5', pnl: '500.00' }],
    })
    render(<HistoryList code="000001" />)
    await screen.findByText('✓ 卖出')
    const cells = screen.getAllByRole('cell')
    // 表头 1 行 + 数据 1 行,每行 5 cell:date/type/shares/nav/pnl;pnl 是最后一列
    const pnlCell = cells[cells.length - 1]
    expect(pnlCell.textContent).toBe('+500.00')
    expect(pnlCell.className).toContain('up')
  })

  it('sell 已结算 pnl < 0:盈亏单元格带 down 类(跌色)', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [{ type: 'sell', date: '2026-06-08', shares: '100', nav: '0.9', pnl: '-200.00' }],
    })
    render(<HistoryList code="000001" />)
    await screen.findByText('✓ 卖出')
    const cells = screen.getAllByRole('cell')
    const pnlCell = cells[cells.length - 1]
    expect(pnlCell.textContent).toBe('-200.00')
    expect(pnlCell.className).toContain('down')
  })

  it('buy 行:盈亏单元格显「—」(buy 无 pnl 字段)', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001',
      name: '测试基金',
      history: [{ type: 'buy', date: '2026-05-20', shares: '1000', nav: '1.1' }],
    })
    render(<HistoryList code="000001" />)
    await screen.findByText('✓ 买入')
    const cells = screen.getAllByRole('cell')
    // 最后一列(盈亏)应显 —
    expect(cells[cells.length - 1].textContent).toBe('—')
  })

  it('调 endpoint 用正确 path /api/funds/{code}/history', async () => {
    apiGet.mockResolvedValueOnce({ code: '518880', name: 'X', history: [] })
    render(<HistoryList code="518880" />)
    await screen.findByText('暂无交易记录')
    expect(apiGet).toHaveBeenCalled()
    const path = apiGet.mock.calls[0][0] as string
    expect(path).toBe('/api/funds/518880/history')
  })

  it('折叠无请求；行情版本不影响缓存；交易版本变动只在展开后请求一次', async () => {
    apiGet.mockResolvedValue({ code: '000001', name: 'X', history: [] })
    const { rerender } = render(<HistoryList code="000001" active={false} fundsRevision="a" />)
    expect(apiGet).toHaveBeenCalledTimes(0)
    rerender(<HistoryList code="000001" active fundsRevision="a" />)
    await screen.findByText('暂无交易记录')
    expect(apiGet).toHaveBeenCalledTimes(1)
    rerender(<HistoryList code="000001" active={false} fundsRevision="a" />)
    rerender(<HistoryList code="000001" active fundsRevision="a" />)
    await flush()
    expect(apiGet).toHaveBeenCalledTimes(1)
    rerender(<HistoryList code="000001" active={false} fundsRevision="b" />)
    expect(apiGet).toHaveBeenCalledTimes(1)
    rerender(<HistoryList code="000001" active fundsRevision="b" />)
    await flush()
    expect(apiGet).toHaveBeenCalledTimes(2)
  })

  it('refreshVersion 变化:触发重拉(deps 命中 useEffect)', async () => {
    apiGet.mockResolvedValue({ code: '000001', name: 'X', history: [] })
    const { rerender } = render(<HistoryList code="000001" refreshVersion={1} />)
    await screen.findByText('暂无交易记录')
    expect(apiGet).toHaveBeenCalledTimes(1)
    rerender(<HistoryList code="000001" refreshVersion={2} />)
    await flush()
    expect(apiGet).toHaveBeenCalledTimes(2)
  })

  // v1.6.37 workflow review C1+C2 fold:refreshVersion 触发重拉失败时,
  // 旧表保留 + 顶部 stale 提示「更新失败,显示上次记录 · 重试」(对齐 FundErrorHistory)
  it('stale fallback:首次成功 → 二次重拉失败时表格保留 + stale 提示', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001', name: 'X',
      history: [{ type: 'buy', date: '2026-05-20', shares: '1000', nav: '1.1' }],
    })
    const { rerender } = render(<HistoryList code="000001" refreshVersion={1} />)
    await screen.findByText('✓ 买入')
    // 二次拉失败 → stale 提示 + 旧表保留
    apiGet.mockRejectedValueOnce(new Error('network blip'))
    rerender(<HistoryList code="000001" refreshVersion={2} />)
    expect(await screen.findByText(/交易记录更新失败,显示上次记录/)).toBeTruthy()
    expect(screen.getByText('✓ 买入')).toBeTruthy()  // 旧表仍渲染
    expect(screen.getByText('重试')).toBeTruthy()
  })

  it('stale 提示的重试按钮:点击后重新调 API', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001', name: 'X',
      history: [{ type: 'buy', date: '2026-05-20', shares: '1000', nav: '1.1' }],
    })
    const { rerender } = render(<HistoryList code="000001" refreshVersion={1} />)
    await screen.findByText('✓ 买入')
    apiGet.mockRejectedValueOnce(new Error('blip'))
    rerender(<HistoryList code="000001" refreshVersion={2} />)
    await screen.findByText(/交易记录更新失败/)
    expect(apiGet).toHaveBeenCalledTimes(2)
    apiGet.mockResolvedValueOnce({ code: '000001', name: 'X', history: [] })
    fireEvent.click(screen.getByText('重试'))
    await flush()
    expect(apiGet).toHaveBeenCalledTimes(3)
  })

  // v1.6.37 workflow critic perf #1:DCA 长期累积 → 前端 slice(0,100) 兜底
  it('多页流水每次最多显示 100 笔，旧记录可以翻到', async () => {
    const many = Array.from({ length: 150 }, (_, i) => ({
      type: 'buy' as const,
      date: `2026-${String(((i % 12) + 1)).padStart(2, '0')}-01`,
      shares: '100',
      nav: '1.0',
    }))
    apiGet.mockResolvedValueOnce({ code: '000001', name: 'X', history: many })
    render(<HistoryList code="000001" />)
    await screen.findByText('1–100 / 共 150 笔')
    expect(screen.getAllByRole('row')).toHaveLength(101)
    fireEvent.click(screen.getByRole('button', { name: '下一页' }))
    expect(screen.getByText('101–150 / 共 150 笔')).toBeTruthy()
    expect(screen.getAllByRole('row')).toHaveLength(51)
    fireEvent.click(screen.getByRole('button', { name: '上一页' }))
    expect(screen.getAllByRole('row')).toHaveLength(101)
    expect(apiGet).toHaveBeenCalledTimes(1)
  })

  it('不足一页不显示分页控件', async () => {
    const items = Array.from({ length: 50 }, (_, i) => ({
      type: 'buy' as const,
      date: `2026-${String(((i % 12) + 1)).padStart(2, '0')}-01`,
      shares: '100',
      nav: '1.0',
    }))
    apiGet.mockResolvedValueOnce({ code: '000001', name: 'X', history: items })
    render(<HistoryList code="000001" />)
    await screen.findAllByText('✓ 买入')
    expect(screen.queryByRole('navigation', { name: '交易记录分页' })).toBeNull()
    expect(screen.getAllByRole('row').length).toBe(51)
  })

  // v1.6.37-C5 codex P2:首次拉空 + 二次拉失败,error 与 data(=[])同时存在,
  // 不能落到「暂无交易记录」吞错(掩盖刚买/卖那笔可能没被刷回来的事实)。
  it('stale-on-empty:首次 history=[] + 二次拉失败 → 显示 stale 错误而非「暂无」', async () => {
    apiGet.mockResolvedValueOnce({ code: '000001', name: 'X', history: [] })
    const { rerender } = render(<HistoryList code="000001" refreshVersion={1} />)
    await screen.findByText('暂无交易记录')
    // 二次拉失败 → 早 return 路径不能吞 stale error
    apiGet.mockRejectedValueOnce(new Error('blip after empty'))
    rerender(<HistoryList code="000001" refreshVersion={2} />)
    expect(await screen.findByText(/交易记录更新失败/)).toBeTruthy()
    expect(screen.queryByText('暂无交易记录')).toBeNull()
    expect(screen.getByText('重试')).toBeTruthy()
  })

  it('stale-on-empty:重试按钮可点击触发新请求', async () => {
    apiGet.mockResolvedValueOnce({ code: '000001', name: 'X', history: [] })
    const { rerender } = render(<HistoryList code="000001" refreshVersion={1} />)
    await screen.findByText('暂无交易记录')
    apiGet.mockRejectedValueOnce(new Error('blip'))
    rerender(<HistoryList code="000001" refreshVersion={2} />)
    await screen.findByText(/交易记录更新失败/)
    expect(apiGet).toHaveBeenCalledTimes(2)
    apiGet.mockResolvedValueOnce({ code: '000001', name: 'X', history: [] })
    fireEvent.click(screen.getByText('重试'))
    await flush()
    expect(apiGet).toHaveBeenCalledTimes(3)
  })

  // v1.6.37-C5 codex P2:窄屏 + valid 大份额/大 nav 时,nowrap 5 列表会溢出抽屉。
  // .err-history-wrap 提供 overflow-x:auto 兜底;只需断言 wrapper class 存在 + table 在其内。
  it('表格被 .err-history-wrap 包裹(横向滚动兜底)', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001', name: 'X',
      history: [{ type: 'buy', date: '2026-05-20', shares: '1000', nav: '1.1' }],
    })
    const { container } = render(<HistoryList code="000001" />)
    await screen.findByText('✓ 买入')
    const wrap = container.querySelector('.err-history-wrap')
    expect(wrap).toBeTruthy()
    expect(wrap?.querySelector('table.err-history-table')).toBeTruthy()
  })

  // v1.6.37 workflow critic correctness #4:同 date+type 多笔(DCA 自动补录场景)
  // key 加 shares 降碰撞;断言 render 数量正确不撞 key
  it('React key:同日多笔同类型不同 shares → 各行独立渲染不丢条', async () => {
    apiGet.mockResolvedValueOnce({
      code: '000001', name: 'X',
      history: [
        { type: 'buy', date: '2026-06-08', shares: '100.00', nav: '1.10' },
        { type: 'buy', date: '2026-06-08', shares: '200.00', nav: '1.10' },
        { type: 'buy', date: '2026-06-08', shares: '300.00', nav: '1.10' },
      ],
    })
    render(<HistoryList code="000001" />)
    await screen.findAllByText('✓ 买入')
    expect(screen.getAllByText('✓ 买入').length).toBe(3)
    expect(screen.getByText('100.00')).toBeTruthy()
    expect(screen.getByText('200.00')).toBeTruthy()
    expect(screen.getByText('300.00')).toBeTruthy()
  })
})


it.each(['buy', 'sell'])('互认缺日 %s 按回单恢复原单，卖出需重新确认实际赎回费率', async type => {
  const correction_id = 'e'.repeat(64)
  const entry = {
    date: '2026-07-02', type, stage: 'failed', stage_label: '成交日缺少官方净值', pending: true,
    amount: '125.00', shares: '40', fee_rate: '0.01', correction_id,
  }
  apiGet.mockResolvedValueOnce({ code: '968998', name: '示例', history: [entry] })
    .mockResolvedValue({ code: '968998', name: '示例', history: [
      { type, date: '2026-07-03', mutual_original_date: '2026-07-02', shares: '40', nav: '1.25' },
    ] })
  apiPost.mockResolvedValue({ message: '已按回单核对成交日' })
  const changed = vi.fn()
  render(<HistoryList code="968998" onChanged={changed} />)
  fireEvent.click(await screen.findByRole('button', { name: '核对成交日' }))
  expect(screen.queryByText('重试结算')).toBeNull()
  const submit = screen.getByRole('button', { name: '按回单恢复结算' }) as HTMLButtonElement
  expect(submit.disabled).toBe(true)
  fireEvent.change(screen.getByLabelText('回单成交日'), { target: { value: '2026-07-03' } })
  if (type === 'sell') {
    expect(submit.disabled).toBe(true)
    fireEvent.change(screen.getByLabelText('实际赎回费率（小数）'), { target: { value: '0' } })
  } else expect(screen.queryByLabelText('实际赎回费率（小数）')).toBeNull()
  expect(submit.disabled).toBe(false)
  fireEvent.click(submit)
  await screen.findByText('已按回单核对成交日')
  expect(apiPost).toHaveBeenCalledWith('/api/funds/968998/mutual-pending/correct', {
    correction_id, date: '2026-07-03', ...(type === 'sell' ? { redeem_fee_rate: '0' } : {}),
  })
  expect(changed).toHaveBeenCalledTimes(1)
  await screen.findByText(/回单更正/)
})

describe('互认回单核对', () => {
  const code = '968998'
  const order = {
    date: '2026-07-02', type: 'sell', stage: 'failed', pending: true, shares: '40', fee_rate: '0.01',
    correction_id: 'a'.repeat(64), correction_ref: 'b'.repeat(64),
    correction_min_date: '2026-06-18', correction_max_date: '2026-07-16',
  }
  const page = (history: unknown[]) => ({ name: '示例份额', code, history })
  const input = (name: string) => screen.getByLabelText(name) as HTMLInputElement
  const apply = () => screen.getByRole('button', { name: '按回单恢复结算' }) as HTMLButtonElement
  async function edit() {
    fireEvent.click(await screen.findByRole('button', { name: '核对成交日' }))
    fireEvent.change(input('回单成交日'), { target: { value: '2026-07-03' } })
    fireEvent.change(input('实际赎回费率（小数）'), { target: { value: '0.005' } })
  }

  it.each([400, 422, 409, 503])('提交失败 %s 保持弹窗和输入，表单错误显示服务端文案', async (status) => {
    apiGet.mockResolvedValue(page([order]))
    apiPost.mockRejectedValueOnce(new ApiError(status, '回单成交日需要核对'))
    render(<HistoryList code={code} />)
    await edit()
    fireEvent.click(apply())
    await screen.findByText(status === 503 ? /结果尚未确认/ : /回单成交日需要核对/)
    expect(input('回单成交日').value).toBe('2026-07-03')
    expect(input('实际赎回费率（小数）').value).toBe('0.005')
    expect(apiPost).toHaveBeenCalledTimes(1)
  })

  it('资金版本更新时保留草稿，显式核对同一原单后方可重试', async () => {
    const updated = { ...order, correction_id: 'c'.repeat(64) }
    apiGet.mockResolvedValueOnce(page([order])).mockResolvedValue(page([updated]))
    apiPost.mockResolvedValue({ message: '已恢复原单' })
    const view = render(<HistoryList code={code} fundsRevision="old" />)
    await edit()
    view.rerender(<HistoryList code={code} fundsRevision="new" />)
    const renew = await screen.findByRole('button', { name: '核对原单并沿用输入' })
    expect(apply().disabled).toBe(true)
    fireEvent.click(apply())
    expect(apiPost).not.toHaveBeenCalled()
    fireEvent.click(renew)
    expect(input('回单成交日').value).toBe('2026-07-03')
    fireEvent.click(apply())
    await screen.findByText('已恢复原单')
    expect(apiPost).toHaveBeenCalledWith('/api/funds/968998/mutual-pending/correct', {
      correction_id: updated.correction_id, date: '2026-07-03', redeem_fee_rate: '0.005',
    })
  })

  it.each(['删除', '重复', '换单'])('交易记录%s后，草稿不能自动交给另一笔', async reason => {
    const other = { ...order, correction_id: 'd'.repeat(64) }
    const rows = reason === '删除' ? [] : reason === '换单' ? [{ ...other, correction_ref: 'e'.repeat(64) }]
      : [other, { ...other, correction_id: 'f'.repeat(64) }]
    apiGet.mockResolvedValueOnce(page([order])).mockResolvedValue(page(rows))
    const view = render(<HistoryList code={code} fundsRevision="old" />)
    await edit()
    view.rerender(<HistoryList code={code} fundsRevision="new" />)
    await screen.findByText(/无法确认仍是同一笔/)
    expect(input('实际赎回费率（小数）').value).toBe('0.005')
    expect(screen.queryByRole('button', { name: '核对原单并沿用输入' })).toBeNull()
    expect(apply().disabled).toBe(true)
    expect(apiPost).not.toHaveBeenCalled()
  })

  it('日历范围和赎回费率边界在提交前检查', async () => {
    apiGet.mockResolvedValue(page([{ ...order, stage: 'waiting_nav' }]))
    render(<HistoryList code={code} />)
    await edit()
    const day = input('回单成交日')
    expect([day.min, day.max]).toEqual(['2026-06-18', '2026-07-16'])
    fireEvent.change(day, { target: { value: '2026-06-17' } })
    expect(apply().disabled).toBe(true)
    fireEvent.change(day, { target: { value: '2026-07-03' } })
    fireEvent.change(input('实际赎回费率（小数）'), { target: { value: '1' } })
    expect(apply().disabled).toBe(true)
    expect(screen.getByText(/应大于等于 0 且小于 1/).textContent).not.toMatch(/^，/)
  })

  it.each(['remove', 'restore', 'confirm_holding'])('撤销手工原单 %s 核对后才提交，不发送客户端金额', async mode => {
    const entry = {
      ...order, ...mode === 'remove' && { type: 'buy', shares: null, amount: '125' },
      void_id: 'c'.repeat(64), void_mode: mode,
      void_holding: { shares: '100.00', total_cost: '123.45', cash_dividend: '2.50', cash_dividend_date: '2026-06-30' },
    }
    apiGet.mockResolvedValueOnce(page([entry])).mockResolvedValue(page([]))
    apiPost.mockResolvedValue({ message: '已撤销测试记录' })
    const onChanged = vi.fn()
    render(<MaskContext.Provider value><HistoryList code={code} onChanged={onChanged} /></MaskContext.Provider>)
    fireEvent.click(await screen.findByRole('button', { name: '撤销未成交记录' }))
    const submit = screen.getByRole('button', { name: '确认撤销记录' }) as HTMLButtonElement
    expect(submit.disabled).toBe(true)
    expect(apiPost).not.toHaveBeenCalled()
    if (mode === 'confirm_holding') {
      expect(screen.queryByText(/123.45 元/)).toBeNull()
      expect((screen.getByRole('checkbox') as HTMLInputElement).disabled).toBe(true)
      fireEvent.click(screen.getByText('仅在本次核对中显示金额'))
      expect(screen.getByText(/123.45 元/).textContent).toContain('2.50 元')
    }
    fireEvent.click(screen.getByRole('checkbox', { name: /已核实渠道未成交/ }))
    fireEvent.click(submit)
    await screen.findByText('已撤销测试记录')
    expect(apiPost).toHaveBeenCalledWith('/api/funds/968998/mutual-pending/void', { void_id: entry.void_id, mode })
    expect(onChanged).toHaveBeenCalledTimes(1)
  })

  it('已核定投不使用手工撤销，旧版本手工单不再可提交', async () => {
    const manual = { ...order, void_id: 'd'.repeat(64), void_mode: 'restore' }
    apiGet.mockResolvedValueOnce(page([manual, { ...manual, type: 'buy', dca_status: 'checked' }]))
      .mockResolvedValue(page([{ ...manual, void_id: 'e'.repeat(64) }]))
    const view = render(<HistoryList code={code} fundsRevision="old" />)
    fireEvent.click(await screen.findByRole('button', { name: '撤销未成交记录' }))
    fireEvent.click(screen.getByRole('checkbox'))
    view.rerender(<HistoryList code={code} fundsRevision="new" />)
    await screen.findByText(/资金记录已更新/)
    expect((screen.getByRole('button', { name: '确认撤销记录' }) as HTMLButtonElement).disabled).toBe(true)
    expect(apiPost).not.toHaveBeenCalled()
  })
})

it('两笔定投同日成交时，按原排期定位更正过的那一笔', async () => {
  const row = { date: '2026-07-03', type: 'buy', pending: true, amount: '125.00', dca_status: 'unchecked' }
  apiGet.mockResolvedValueOnce({ code: '968998', name: '示例', history: [
    { ...row, mutual_original_date: '2026-07-02' }, row,
  ] }).mockResolvedValue({ code: '968998', name: '示例', history: [] })
  apiPost.mockResolvedValue({ message: '核对完成' })
  render(<HistoryList code="968998" />)
  fireEvent.click((await screen.findAllByRole('button', { name: '核对无误' }))[0])
  await screen.findByText('核对完成')
  expect(apiPost).toHaveBeenCalledWith('/api/funds/968998/dca-records/check', { date: '2026-07-02' })
})

it('仅手工失败申购有重试入口，确认后只交回原记录标识并刷新', async () => {
  const entry = { date: '2024-03-12', type: 'buy', stage: 'failed', pending: true, amount: '125.00' }
  apiGet.mockResolvedValueOnce({ code: '990885', name: '示例', history: [
    { ...entry, retry_id: 'a'.repeat(64) }, { ...entry, dca_status: 'unchecked' }, entry,
  ] }).mockResolvedValue({ code: '990885', name: '示例', history: [] })
  apiPost.mockResolvedValue({ message: '已放回待结算队列' })
  const changed = vi.fn()
  render(<HistoryList code="990885" onChanged={changed} />)
  fireEvent.click(await screen.findByRole('button', { name: '重试结算' }))
  expect(apiPost).not.toHaveBeenCalled()
  fireEvent.click(await screen.findByRole('button', { name: '已核对，重试结算' }))
  await screen.findByText('已放回待结算队列')
  expect(apiPost).toHaveBeenCalledWith('/api/funds/990885/failed-buys/retry', { retry_id: 'a'.repeat(64) })
  expect(changed).toHaveBeenCalledTimes(1)
  expect(apiGet).toHaveBeenCalledTimes(2)
})

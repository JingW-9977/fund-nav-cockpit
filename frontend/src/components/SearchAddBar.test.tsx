/** @vitest-environment jsdom */
// v1.6.12 P1:SearchAddBar combobox 键盘导航 + AddFundModal initialKeyword 解析。
//   验证用户直接键盘可用(ArrowDown/Up/Enter),不再依赖鼠标;
//   结果行直接「加自选 / 加持仓」,回车按当前页的默认方式加入。

import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { parseInitialKeyword } from './AddFundModal'
import { AuthProvider } from './AuthContext'
import SearchAddBar from './SearchAddBar'

// 屏蔽 api/client 网络调用,返回固定 mock 结果
// v1.9.4 codex R1-P2:read_only 短路外呼用例需要真实 role —— AuthProvider 经 authRole 拉取
const authStatus = vi.fn()
vi.mock('../api/authRole', () => ({ fetchAuthStatus: () => authStatus() }))

vi.mock('../api/client', () => ({
  api: {
    get: vi.fn(async (_url: string) => ({
      results: [
        { code: '000001', name: '华夏成长', category: '混合型' },
        { code: '000002', name: '招商白酒', category: '股票型' },
      ],
    })),
  },
  ApiError: class ApiError extends Error { status = 500 },
}))

describe('parseInitialKeyword', () => {
  it('纯 6 位代码 → code 填充,name 为空', () => {
    expect(parseInitialKeyword('000001')).toEqual({ code: '000001', name: '' })
  })
  it('"代码 名称" 格式 → 同时填 code/name', () => {
    expect(parseInitialKeyword('000001 华夏成长')).toEqual({ code: '000001', name: '华夏成长' })
  })
  it('"代码  多空格  名称" → name trim 后填', () => {
    expect(parseInitialKeyword('000001  华夏成长  ')).toEqual({ code: '000001', name: '华夏成长' })
  })
  it('纯名称(无 6 位代码)→ 两个都空,继续走搜索流程', () => {
    expect(parseInitialKeyword('华夏成长')).toEqual({ code: '', name: '' })
  })
  it('5 位 / 7 位数字不算基金代码', () => {
    expect(parseInitialKeyword('00001')).toEqual({ code: '', name: '' })
    expect(parseInitialKeyword('0000012')).toEqual({ code: '', name: '' })
  })
  it('空串 → 两个都空', () => {
    expect(parseInitialKeyword('')).toEqual({ code: '', name: '' })
  })
})

describe('SearchAddBar 键盘 combobox', () => {
  afterEach(() => cleanup())
  beforeEach(() => vi.clearAllMocks())

  function setup(query = '00', extra: Partial<React.ComponentProps<typeof SearchAddBar>> = {}) {
    const onQuery = vi.fn()
    const onAddWatch = vi.fn()
    const onAddHold = vi.fn()
    const onAddManual = vi.fn()
    const status = vi.fn(() => null) as (c: string) => null
    render(<SearchAddBar query={query} onQuery={onQuery} status={status} defaultAddKind="watch"
      onAddWatch={onAddWatch} onAddHold={onAddHold} onAddManual={onAddManual} {...extra} />)
    const input = screen.getByRole('combobox') as HTMLInputElement
    input.focus()
    fireEvent.focus(input)
    return { input, onQuery, onAddWatch, onAddHold, onAddManual }
  }

  async function waitFirstActive() {
    await waitFor(() => {
      const opts = screen.getAllByRole('option')
      expect(opts.length).toBe(2)
      expect(opts[0].getAttribute('aria-selected')).toBe('true')
    }, { timeout: 1500 })
  }

  it('搜索失败仍能按代码添加或用同一关键词重试', async () => {
    const { api } = await import('../api/client')
    const get = vi.mocked(api.get)
    get.mockRejectedValueOnce(new Error('离线')).mockResolvedValueOnce({ results: [] })
    const { input } = setup('测试搜索')
    const retry = await screen.findByRole('button', { name: '重试搜索' })
    expect(screen.queryByText('没有找到可场外申购的基金')).toBeNull()
    expect(screen.getByRole('button', { name: '按代码添加' })).toBeTruthy()
    fireEvent.click(retry)
    await screen.findByText('没有找到可场外申购的基金')
    expect(input.value).toBe('测试搜索')
    expect(get.mock.calls[1][0]).toBe(get.mock.calls[0][0])
  })

  it('input 是 combobox + 初始 aria-expanded=false', () => {
    const { input } = setup('')
    expect(input.getAttribute('role')).toBe('combobox')
    expect(input.getAttribute('aria-expanded')).toBe('false')
  })

  it('搜索结果到达后 aria-expanded=true + 首项激活', async () => {
    const { input } = setup('00')
    // useEffect[results] 在 results 状态更新后一个 tick 设 activeIdx,
    // 需要 waitFor 等到 aria-selected 也就位(而非只等 aria-expanded)
    await waitFor(() => {
      const opts = screen.getAllByRole('option')
      expect(opts.length).toBe(2)
      expect(opts[0].getAttribute('aria-selected')).toBe('true')
    }, { timeout: 1500 })
    expect(input.getAttribute('aria-expanded')).toBe('true')
    expect(screen.getAllByRole('option')[1].getAttribute('aria-selected')).toBe('false')
  })

  // v1.6.48 deploy verify 踩 flaky:useEffect[results] 要在 results 更新后一个 tick 才设
  // activeIdx=0(同上一测试注释)。只等「2 个选项出现」就按键,负载慢时按键先于激活 tick,
  // ArrowDown 从未激活态出发选中项错位 → 下面三条 waitFor 一并等「首项已激活」再按键。
  it('ArrowDown 移到下一项;末项 ArrowDown 回到首项', async () => {
    const { input } = setup('00')
    await waitFor(() => {
      const opts = screen.getAllByRole('option')
      expect(opts.length).toBe(2)
      expect(opts[0].getAttribute('aria-selected')).toBe('true')
    }, { timeout: 1500 })
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    let opts = screen.getAllByRole('option')
    expect(opts[1].getAttribute('aria-selected')).toBe('true')
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    opts = screen.getAllByRole('option')
    expect(opts[0].getAttribute('aria-selected')).toBe('true')  // wrap to first
  })

  it('ArrowUp 在首项时跳到末项(wrap)', async () => {
    const { input } = setup('00')
    await waitFor(() => {
      const opts = screen.getAllByRole('option')
      expect(opts.length).toBe(2)
      expect(opts[0].getAttribute('aria-selected')).toBe('true')
    }, { timeout: 1500 })
    fireEvent.keyDown(input, { key: 'ArrowUp' })
    const opts = screen.getAllByRole('option')
    expect(opts[1].getAttribute('aria-selected')).toBe('true')
  })

  it('Enter 在激活项上按默认方式加自选(不弹窗),下拉保持打开可连续添加', async () => {
    const { input, onAddWatch, onAddHold } = setup('00')
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'ArrowDown' })  // 移到第二项
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onAddWatch).toHaveBeenCalledTimes(1)
    expect(onAddWatch.mock.calls[0][0].code).toBe('000002')
    expect(onAddHold).not.toHaveBeenCalled()
    expect(input.getAttribute('aria-expanded')).toBe('true')
  })

  it('回车加入后高亮跟着该基金移到「已在列表」,再按回车不会误加下一只', async () => {
    const onAddWatch = vi.fn()
    const base = { query: '00', onQuery: () => {}, defaultAddKind: 'watch' as const, onAddWatch, onAddHold: () => {}, onAddManual: () => {} }
    const { rerender } = render(<SearchAddBar {...base} status={() => null} />)
    const input = screen.getByRole('combobox')
    input.focus()
    fireEvent.focus(input)
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onAddWatch).toHaveBeenCalledTimes(1)
    expect(onAddWatch.mock.calls[0][0].code).toBe('000002')
    // 父级标记刚加入:000002 移到「已在列表」(排到最前),高亮跟着它
    const status = (c: string) => (c === '000002' ? 'watch' as const : null)
    rerender(<SearchAddBar {...base} status={status} pendingCodes={new Set(['000002'])} />)
    const active = screen.getAllByRole('option').find((o) => o.getAttribute('aria-selected') === 'true')
    expect(active?.textContent).toContain('招商白酒')
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onAddWatch).toHaveBeenCalledTimes(1)
  })

  it('改关键字时高亮回到首项;结果到达不重置用户已移动的高亮', async () => {
    const { input } = setup('00')
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    const selected = () => screen.getAllByRole('option').map((o) => o.getAttribute('aria-selected'))
    expect(selected()).toEqual(['false', 'true'])
    await act(async () => { await Promise.resolve() })        // 让结果到达后的所有 effect 冲刷完
    expect(selected()).toEqual(['false', 'true'])              // 高亮仍在用户移动到的那只
    fireEvent.change(input, { target: { value: '000' } })
    expect(selected()).toEqual(['true', 'false'])              // 改关键字:回到首项
  })

  it('仅当前候选进入 Tab 顺序，从行内按钮按 Esc 返回搜索框', async () => {
    const { input, onAddWatch } = setup()
    await waitFirstActive()
    const watch = screen.getAllByRole('button', { name: /^加自选 / })
    expect(watch.map(b => b.tabIndex)).toEqual([0, -1])
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    expect(watch.map(b => b.tabIndex)).toEqual([-1, 0])
    watch[1].focus()
    fireEvent.keyDown(watch[1], { key: 'Escape' })
    expect(document.activeElement).toBe(input)
    expect(screen.queryByRole('listbox')).toBeNull()
    expect(onAddWatch).not.toHaveBeenCalled()
  })

  it('点行内加自选后焦点留在输入框，不随结果行移走', async () => {
    const { input, onAddWatch } = setup()
    await waitFirstActive()
    const watch = screen.getAllByRole('button', { name: /^加自选 / })[0]
    watch.focus()
    fireEvent.click(watch)
    expect(onAddWatch).toHaveBeenCalledOnce()
    expect(document.activeElement).toBe(input)
  })

  it('默认加自选时仍可用 Shift + 回车加持仓，两种操作均可聚焦', async () => {
    const { input, onAddHold, onAddWatch } = setup()
    await waitFirstActive()
    for (const label of [/^加持仓 /, /^加自选 /]) {
      expect(screen.getAllByRole('button', { name: label })[0].tabIndex).toBe(0)
    }
    fireEvent.keyDown(input, { key: 'Enter', shiftKey: true })
    expect(onAddHold).toHaveBeenCalledOnce()
    expect(onAddWatch).not.toHaveBeenCalled()
  })

  it('持仓页默认加持仓:Enter 交给持仓表单并收起下拉', async () => {
    const { input, onAddHold } = setup('00', { defaultAddKind: 'hold' })
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onAddHold).toHaveBeenCalledWith(expect.objectContaining({ code: '000001' }))
    expect(input.getAttribute('aria-expanded')).toBe('false')
  })

  it('结果行直接给「加自选 / 加持仓」,默认方式高亮;正在加入的禁用', async () => {
    const { onAddWatch } = setup('00', { busyCodes: new Set(['000002']) })
    await waitFirstActive()
    expect(screen.getByText('000001 · 混合型')).toBeTruthy()
    const watch = screen.getByRole('button', { name: '加自选 华夏成长' })
    expect(watch.className).toContain('btn-primary')
    expect(screen.getByRole('button', { name: '加持仓 华夏成长' }).className).not.toContain('btn-primary')
    fireEvent.click(watch)
    expect(onAddWatch).toHaveBeenCalledWith(expect.objectContaining({ code: '000001' }))
    expect((screen.getByRole('button', { name: '加自选 招商白酒' }) as HTMLButtonElement).disabled).toBe(true)
  })

  it('刚加入的结果移到「已在列表」并标「刚加入」,不再给加入按钮', async () => {
    const status = (code: string) => (code === '000001' ? 'watch' as const : null)
    setup('00', { status, pendingCodes: new Set(['000001']) })
    await waitFor(() => expect(screen.getByText('可添加 · 1')).toBeTruthy(), { timeout: 1500 })
    expect(screen.getByText('已在列表 · 1')).toBeTruthy()
    expect(screen.getByRole('option', { name: /华夏成长/ }).textContent).toContain('已自选 · 刚加入')
    expect(screen.queryByRole('button', { name: '加自选 华夏成长' })).toBeNull()
  })

  it('有可添加结果时「已在列表」最多 3 行,刚加入的排最前,其余折成「另有 N 只」', async () => {
    const tracked = ['111111', '222222', '333333', '444444', '555555']
    const status = (code: string) => (tracked.includes(code) ? 'watch' as const : null)
    const trackedResults = tracked.map((code) => ({ code, name: `已有${code}` }))
    setup('00', { status, trackedResults, pendingCodes: new Set(['555555']) })
    await waitFor(() => expect(screen.getByText('可添加 · 2')).toBeTruthy(), { timeout: 1500 })
    expect(screen.getByText('已在列表 · 5')).toBeTruthy()
    const options = screen.getAllByRole('option')
    expect(options.map((o) => o.querySelector('.search-name')?.textContent)).toEqual(['已有555555', '已有111111', '已有222222', '华夏成长', '招商白酒'])
    expect(screen.getByText('另有 2 只已在列表')).toBeTruthy()
  })

  it('没有可添加结果时给出按代码添加入口', async () => {
    const { api } = await import('../api/client')
    vi.mocked(api.get).mockResolvedValueOnce({ results: [] })
    const { onAddManual } = setup('999999')
    const button = await screen.findByRole('button', { name: '按代码添加' }, { timeout: 1500 })
    expect(screen.getByText('没有找到可场外申购的基金')).toBeTruthy()
    fireEvent.click(button)
    expect(onAddManual).toHaveBeenCalledWith('999999')
  })

  it('「＋ 添加」聚焦搜索框，空关键词不展开下拉', () => {
    render(<SearchAddBar query="" onQuery={() => {}} status={() => null} defaultAddKind="watch"
      onAddWatch={() => {}} onAddHold={() => {}} onAddManual={() => {}} />)
    fireEvent.click(screen.getByRole('button', { name: '添加基金' }))
    expect(document.activeElement).toBe(screen.getByRole('combobox'))
    expect(screen.queryByRole('listbox')).toBeNull()
  })

  it('无激活项时 Enter 走 onAddManual(关键词上抛弹窗)', () => {
    const { input, onAddManual } = setup('666666')
    // 不等 debounce,无 results → 无激活项
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onAddManual).toHaveBeenCalledWith('666666')
  })

  it('已持仓结果可用键盘查看，选择后关闭下拉', async () => {
    const onShowTracked = vi.fn()
    const status = (code: string) => code === '018229' ? 'held' as const : null
    const trackedResults = [{ code: '018229', name: '海外基金', category: 'QDII' }]
    render(<SearchAddBar query="018229" onQuery={() => {}} status={status} trackedResults={trackedResults}
      onShowTracked={onShowTracked} defaultAddKind="watch" onAddWatch={() => {}} onAddHold={() => {}} onAddManual={() => {}} />)
    const input = screen.getByRole('combobox')
    fireEvent.focus(input)
    const option = screen.getByRole('option', { name: /海外基金/ })
    expect(option.textContent).toContain('已持仓 · 查看')
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onShowTracked).toHaveBeenCalledWith('held', '018229')
    expect(input.getAttribute('aria-expanded')).toBe('false')
  })

  it('Escape 清空查询', () => {
    const { input, onQuery } = setup('00')
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(onQuery).toHaveBeenCalledWith('')
  })

  // 2026-10-12 本机真实浏览器复现:Esc 只收起下拉、输入框仍保有焦点 —— 继续输入、再点输入框
  // 下拉都不再出现，此时回车却按看不见的首项直接加了自选。query 与页面一样由父级持有。
  function Controlled({ initial = '', ...rest }: Partial<React.ComponentProps<typeof SearchAddBar>> & { initial?: string }) {
    const [query, setQuery] = useState(initial)
    return <SearchAddBar query={query} onQuery={setQuery} status={() => null} defaultAddKind="watch"
      onAddWatch={() => {}} onAddHold={() => {}} onAddManual={() => {}} {...rest} />
  }

  it('Esc 收起并清空后继续输入，下拉重新展开，回车只加看得见的首项', async () => {
    const onAddWatch = vi.fn()
    render(<Controlled initial="00" onAddWatch={onAddWatch} />)
    const input = screen.getByRole('combobox') as HTMLInputElement
    input.focus()
    fireEvent.focus(input)
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(input.value).toBe('')
    expect(input.getAttribute('aria-expanded')).toBe('false')
    expect(document.activeElement).toBe(input)
    fireEvent.change(input, { target: { value: '00' } })
    expect(input.getAttribute('aria-expanded')).toBe('true')
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(onAddWatch).toHaveBeenCalledTimes(1)
    expect(onAddWatch.mock.calls[0][0].code).toBe('000001')
  })

  it('下拉收起时回车只重新展开，不按看不见的候选再次加入', async () => {
    const { input, onAddHold, onAddWatch, onAddManual } = setup('00', { defaultAddKind: 'hold' })
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'Enter' })               // 交给持仓表单，下拉收起
    expect(onAddHold).toHaveBeenCalledTimes(1)
    expect(input.getAttribute('aria-expanded')).toBe('false')
    fireEvent.keyDown(input, { key: 'Enter' })               // 看不见候选:只展开
    expect(input.getAttribute('aria-expanded')).toBe('true')
    expect(onAddHold).toHaveBeenCalledTimes(1)
    expect(onAddWatch).not.toHaveBeenCalled()
    expect(onAddManual).not.toHaveBeenCalled()
  })

  it('点击已聚焦但下拉已收起的输入框会重新展开', async () => {
    const { input } = setup('00', { defaultAddKind: 'hold' })
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(input.getAttribute('aria-expanded')).toBe('false')
    fireEvent.click(input)
    expect(input.getAttribute('aria-expanded')).toBe('true')
  })

  it('下拉收起时 ArrowDown 只展开，不移动高亮', async () => {
    const { input } = setup('00', { defaultAddKind: 'hold' })
    await waitFirstActive()
    fireEvent.keyDown(input, { key: 'Enter' })
    fireEvent.keyDown(input, { key: 'ArrowDown' })
    expect(input.getAttribute('aria-expanded')).toBe('true')
    expect(screen.getAllByRole('option').map((o) => o.getAttribute('aria-selected'))).toEqual(['true', 'false'])
  })
})

describe('SearchAddBar 防串号(codex P2)', () => {
  afterEach(() => { cleanup(); vi.useRealTimers() })

  it('旧 query 的响应晚到不覆盖新结果', async () => {
    vi.useFakeTimers()
    const { api } = await import('../api/client')
    const get = api.get as ReturnType<typeof vi.fn>
    let resolveOld!: (v: unknown) => void
    let resolveNew!: (v: unknown) => void
    get.mockReset()
    get
      .mockImplementationOnce(() => new Promise((r) => { resolveOld = r }))
      .mockImplementationOnce(() => new Promise((r) => { resolveNew = r }))

    const status = (() => null) as (c: string) => null
    const props = { onQuery: () => {}, status, defaultAddKind: 'watch' as const, onAddWatch: () => {}, onAddHold: () => {}, onAddManual: () => {} }
    const { rerender } = render(<SearchAddBar query="00" {...props} />)
    const input = screen.getByRole('combobox')
    fireEvent.focus(input)

    await vi.advanceTimersByTimeAsync(300)   // query="00" debounce → get 第 1 次(慢)
    rerender(<SearchAddBar query="000" {...props} />)
    fireEvent.focus(input)
    await vi.advanceTimersByTimeAsync(300)   // query="000" debounce → get 第 2 次(快)

    // 先返回新(seq=2),再返回旧(seq=1)—— 旧的应被 seqRef 丢弃
    resolveNew({ results: [{ code: '222222', name: '新基金', category: '' }] })
    await vi.advanceTimersByTimeAsync(0)
    resolveOld({ results: [{ code: '111111', name: '旧基金', category: '' }] })
    await vi.advanceTimersByTimeAsync(0)

    expect(get).toHaveBeenCalledTimes(2)
    expect(screen.queryByText('旧基金')).toBeNull()       // 旧响应被丢弃
    expect(screen.queryByText('新基金')).not.toBeNull()   // 新响应保留
  })

  it('清空 query 后,在途旧请求的响应不回写(P2-a 漏口)', async () => {
    vi.useFakeTimers()
    const { api } = await import('../api/client')
    const get = api.get as ReturnType<typeof vi.fn>
    let resolveOld!: (v: unknown) => void
    get.mockReset()
    // 第 1 次("00")拿到可手动 resolve 的 promise;之后("33")的调用返回 pending(不 resolve)
    get.mockImplementationOnce(() => new Promise((r) => { resolveOld = r }))
    get.mockImplementation(() => new Promise(() => {}))

    const status = (() => null) as (c: string) => null
    const props = { onQuery: () => {}, status, defaultAddKind: 'watch' as const, onAddWatch: () => {}, onAddHold: () => {}, onAddManual: () => {} }
    const { rerender } = render(<SearchAddBar query="00" {...props} />)
    const input = screen.getByRole('combobox')
    fireEvent.focus(input)

    await vi.advanceTimersByTimeAsync(300)         // "00" debounce → 旧请求发出(在途)
    rerender(<SearchAddBar query="" {...props} />) // 清空 query → seq 必须递增
    await vi.advanceTimersByTimeAsync(0)
    // 旧请求此刻才返回:清空已递增 seq → 这条 stale 响应必须被丢弃
    resolveOld({ results: [{ code: '111111', name: '旧基金', category: '' }] })
    await vi.advanceTimersByTimeAsync(0)

    // 关键:用户再输入新 query "33",进入 debounce 窗口(未到 300ms,新请求未发)。
    // buggy 版会在此窗口里把上面回写的「旧基金」显示在下拉里;fix 版 results 已被
    // 清空 query 的 seq 守门丢弃 + 新 query 立即清 results → 下拉无旧命中。
    rerender(<SearchAddBar query="33" {...props} />)
    fireEvent.focus(input)
    await vi.advanceTimersByTimeAsync(0)

    expect(screen.queryByText('旧基金')).toBeNull()
  })
})

describe('read_only 不发 fund-search 外呼(codex R1-P2,v1.9.4)', () => {
  afterEach(() => cleanup())

  const bar = (query: string) => (
    <AuthProvider>
      <SearchAddBar query={query} onQuery={() => {}} status={() => null} defaultAddKind="watch"
        onAddWatch={() => {}} onAddHold={() => {}} onAddManual={() => {}} />
    </AuthProvider>
  )

  it('read_only:稳态输入 debounce 后不调 /api/fund-search(东财外呼在只读态纯浪费)', async () => {
    authStatus.mockResolvedValue({ logged_in: true, user: 'u', role: 'read_only' })
    const { api } = await import('../api/client')
    const get = vi.mocked(api.get)
    get.mockClear()
    const r = render(bar(''))
    // role 落地信号:fail-open 期渲染的「＋ 添加」按钮随 canWrite=false 消失
    await waitFor(() => expect(screen.queryByLabelText('添加基金')).toBeNull())
    r.rerender(bar('纳指'))
    await new Promise((res) => setTimeout(res, 380))   // 覆过 300ms debounce 真时等待
    expect(get).not.toHaveBeenCalled()
  })

  it('read_only:下拉不展开，回车不按看不见的已在列表首项打开详情', async () => {
    authStatus.mockResolvedValue({ logged_in: true, user: 'u', role: 'read_only' })
    const onShowTracked = vi.fn()
    const status = (code: string) => (code === '018229' ? 'held' as const : null)
    render(
      <AuthProvider>
        <SearchAddBar query="018229" onQuery={() => {}} status={status}
          trackedResults={[{ code: '018229', name: '海外基金', category: 'QDII' }]} onShowTracked={onShowTracked}
          defaultAddKind="watch" onAddWatch={() => {}} onAddHold={() => {}} onAddManual={() => {}} />
      </AuthProvider>,
    )
    await waitFor(() => expect(screen.queryByLabelText('添加基金')).toBeNull())
    const input = screen.getByRole('combobox')
    input.focus()
    fireEvent.focus(input)
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(input.getAttribute('aria-expanded')).toBe('false')
    expect(onShowTracked).not.toHaveBeenCalled()
  })

  it('可写角色:同流程照常外呼(对照,防短路误伤)', async () => {
    authStatus.mockResolvedValue({ logged_in: true, user: 'u', role: 'admin' })
    const { api } = await import('../api/client')
    const get = vi.mocked(api.get)
    get.mockClear()
    const r = render(bar(''))
    await waitFor(() => expect(authStatus).toHaveBeenCalled())
    r.rerender(bar('纳指'))
    await waitFor(() => expect(get).toHaveBeenCalled())
  })
})

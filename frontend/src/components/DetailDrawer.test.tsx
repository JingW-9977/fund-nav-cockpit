/** @vitest-environment jsdom */
// v1.6.14 P0 #5:tabs(我的收益/业绩走势/前十重仓)提到顶 + 估值解释默认折叠 + 默认 tab 按持仓。
import { StrictMode } from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { Position, ValuationFund } from '../api/types'
import DetailDrawer from './DetailDrawer'

vi.mock('./NavChart', () => ({ default: () => <div data-testid="navchart" /> }))
vi.mock('./HoldingsPanel', () => ({ default: () => <div data-testid="holdings" /> }))
vi.mock('./detail-drawer/EstimateDecisionSection', () => ({ default: () => <div data-testid="estimate" /> }))
vi.mock('./detail-drawer/DailyPnlPanel', () => ({ default: () => <div data-testid="mine" /> }))
// v1.6.37-C5:HistoryList 在 details 折叠面板里;mock 捕获 refreshVersion 验证
// DetailDrawer 把 (refreshVersion + historyVersion) 合并后下发(mutation-specific
// 信号不依赖外层 dashboard reload 成功)。
const historyListProps: { code?: string; refreshVersion?: number; fundsRevision?: string | null; active?: boolean } = {}
vi.mock('./detail-drawer/HistoryList', () => ({
  default: (p: { code: string; refreshVersion?: number; fundsRevision?: string | null; active?: boolean }) => {
    Object.assign(historyListProps, p)
    return <div data-testid="historylist" />
  },
}))
// v1.6.18 #10:捕获 DetailDrawer 传给 DrawerActions 的 onChanged / onDeleted,
//   验证两者作为独立回调透传(买卖原地刷新 vs 删除关闭抽屉,不共用同一回调)。
const actionsProps: { onChanged?: () => void; onDeleted?: () => void } = {}
vi.mock('./detail-drawer/DrawerActions', () => ({
  default: (p: { onChanged?: () => void; onDeleted?: () => void }) => {
    actionsProps.onChanged = p.onChanged
    actionsProps.onDeleted = p.onDeleted
    return <div data-testid="actions" />
  },
}))

const fund = {
  code: '001', name: '基金A', est_rate: 0.5, est_nav: 1.5, est_rate_low: 0.1, est_rate_high: 0.9,
  region: 'A', effective_date: '20260527', is_today_real: true, anomaly: false,
  fx_adjustment_pp: 0, fx_pair: null,
} as unknown as ValuationFund

describe('DetailDrawer 重排 + 折叠', () => {
  afterEach(cleanup)

  it.each(['官方', '官方·海外'])('来源 %s 的 hero 显示官方名称及数据日期', (est_source) => {
    render(<DetailDrawer fund={{ ...fund, est_source }} position={null} onClose={() => {}} />)
    expect(screen.getByText('官方涨跌幅 · 2026-05-27')).toBeTruthy()
    expect(screen.getByText(/官方净值/)).toBeTruthy()
    expect(screen.queryByText(/估值净值/)).toBeNull()
  })

  it('tabs 顺序:我的收益 在最前', () => {
    render(<DetailDrawer fund={fund} position={null} onClose={() => {}} />)
    const tabs = Array.from(document.querySelectorAll('.dt-tab')).map((t) => t.textContent)
    expect(tabs).toEqual(['我的收益', '业绩走势', '前十重仓'])
  })

  it('持仓默认选「我的收益」', () => {
    render(<DetailDrawer fund={fund} position={{} as Position} onClose={() => {}} />)
    expect(document.querySelector('.dt-tab.on')?.textContent).toBe('我的收益')
  })

  // StrictMode 双跑 effect 会触发"默认 tab 被覆盖回 initialTab"的回归(真实 app 用 StrictMode);
  // 这里包一层 StrictMode 守住:持仓仍默认我的收益。
  it('StrictMode 下持仓仍默认我的收益(防 effect 双跑覆盖)', () => {
    render(<StrictMode><DetailDrawer fund={fund} position={{} as Position} onClose={() => {}} /></StrictMode>)
    expect(document.querySelector('.dt-tab.on')?.textContent).toBe('我的收益')
  })

  it('自选(无持仓)默认选「业绩走势」', () => {
    render(<DetailDrawer fund={fund} position={null} onClose={() => {}} />)
    expect(document.querySelector('.dt-tab.on')?.textContent).toBe('业绩走势')
  })

  it('收益 tag 进入(initialTab=mine)→ 我的收益', () => {
    render(<DetailDrawer fund={fund} position={null} initialTab="mine" onClose={() => {}} />)
    expect(document.querySelector('.dt-tab.on')?.textContent).toBe('我的收益')
  })

  // codex P0 #1:卡片「走势」入口显式传 'chart' —— 即便持仓也直达业绩走势,不被 'auto' 改写成我的收益。
  it('走势入口(initialTab=chart)+ 持仓 → 业绩走势(不被 auto 改写)', () => {
    render(<DetailDrawer fund={fund} position={{} as Position} initialTab="chart" onClose={() => {}} />)
    expect(document.querySelector('.dt-tab.on')?.textContent).toBe('业绩走势')
  })

  // 卡片「重仓」入口显式传 'hold' —— 即便持仓也直达前十重仓。
  it('重仓入口(initialTab=hold)+ 持仓 → 前十重仓', () => {
    render(<DetailDrawer fund={fund} position={{} as Position} initialTab="hold" onClose={() => {}} />)
    expect(document.querySelector('.dt-tab.on')?.textContent).toBe('前十重仓')
  })

  it('估值解释默认不挂载，展开后才出现内容', async () => {
    render(<DetailDrawer fund={fund} position={null} onClose={() => {}} />)
    const detailsList = Array.from(document.querySelectorAll('details.dt-explain')) as HTMLDetailsElement[]
    expect(detailsList).toHaveLength(2)
    expect(screen.queryByText('行情与元信息')).toBeNull()
    detailsList.forEach((d) => expect(d.open).toBe(false))
    expect(screen.queryByTestId('estimate')).toBeNull()
    fireEvent.click(screen.getByText('估值误差'))
    await waitFor(() => expect(screen.getByTestId('estimate')).toBeTruthy())
    fireEvent.click(screen.getByText('估值误差'))
    await waitFor(() => expect(screen.queryByTestId('estimate')).toBeNull())
  })

  it('净值与区间缺失时不渲染无效 hero 占位', () => {
    const noMeta = { ...fund, est_nav: null, est_rate_low: null, est_rate_high: null } as unknown as ValuationFund
    render(<DetailDrawer fund={noMeta} position={null} onClose={() => {}} />)
    expect(document.querySelector('.hero-meta')).toBeNull()
  })

  it('hero 仅显示有效净值，不展示技术区间', () => {
    const onlyNav = { ...fund, est_rate_low: null, est_rate_high: null } as unknown as ValuationFund
    const { unmount } = render(<DetailDrawer fund={onlyNav} position={null} onClose={() => {}} />)
    expect(screen.getByText(/估值净值/)).toBeTruthy()
    expect(screen.queryByText(/区间 —/)).toBeNull()
    unmount()
    const onlyBand = { ...fund, est_nav: null } as unknown as ValuationFund
    render(<DetailDrawer fund={onlyBand} position={null} onClose={() => {}} />)
    expect(screen.queryByText(/区间/)).toBeNull()
    expect(document.querySelector('.hero-meta')).toBeNull()
    expect(screen.queryByText(/估值净值 —/)).toBeNull()
  })

  it('误差与交易记录互斥展开，打开后一项会收起前一项', async () => {
    render(<DetailDrawer fund={fund} position={null} onClose={() => {}} />)
    const estimate = screen.getByText('估值误差')
    const history = screen.getByText('交易记录')
    fireEvent.click(estimate)
    const detailsList = Array.from(document.querySelectorAll('details.dt-explain')) as HTMLDetailsElement[]
    await waitFor(() => expect(detailsList[0].open).toBe(true))
    fireEvent.click(history)
    await waitFor(() => {
      expect(detailsList[0].open).toBe(false)
      expect(detailsList[1].open).toBe(true)
    })
  })

  // v1.6.18 #10:买/卖/调整/编辑 → onChanged(父组件原地刷新,抽屉保持打开);
  //   删除 → onDeleted(父组件关闭抽屉)。两者必须是独立回调,不能共用一个
  //   (旧实现 buy/sell/delete 全走 onChanged → 任何写操作都关抽屉,看不到刷新后的数据)。
  // v1.6.37-C5:onChanged 现在被 handleChanged 包装(同步抬 historyVersion + 调外层
  // onChanged),不再是身份相等,改断言「调用包装回调会触发外层 onChanged」。
  it('DrawerActions onChanged 触发后调用外层 onChanged 且 onDeleted 仍是独立回调', () => {
    const onChanged = vi.fn()
    const onDeleted = vi.fn()
    render(<DetailDrawer fund={fund} position={null} onClose={() => {}} onChanged={onChanged} onDeleted={onDeleted} />)
    expect(actionsProps.onChanged).not.toBe(actionsProps.onDeleted)
    actionsProps.onChanged?.()
    expect(onChanged).toHaveBeenCalledTimes(1)
    expect(onDeleted).not.toHaveBeenCalled()
    expect(actionsProps.onDeleted).toBe(onDeleted)  // delete 仍是直透,不被包装
  })

  it('交易记录展开前不挂载；行情快照变化不失效，交易版本变化才下发', async () => {
    const { rerender } = render(<DetailDrawer fund={fund} position={null} onClose={() => {}} refreshVersion={100} fundsRevision="a" />)
    expect(screen.queryByTestId('historylist')).toBeNull()
    fireEvent.click(screen.getByText('交易记录'))
    await waitFor(() => expect(historyListProps.active).toBe(true))
    expect(historyListProps.refreshVersion).toBe(0)
    expect(historyListProps.fundsRevision).toBe('a')
    rerender(<DetailDrawer fund={fund} position={null} onClose={() => {}} refreshVersion={101} fundsRevision="a" />)
    expect(historyListProps.refreshVersion).toBe(0)
    expect(historyListProps.fundsRevision).toBe('a')
    fireEvent.click(screen.getByText('交易记录'))
    await waitFor(() => expect(historyListProps.active).toBe(false))
    rerender(<DetailDrawer fund={fund} position={null} onClose={() => {}} refreshVersion={102} fundsRevision="b" />)
    expect(historyListProps.active).toBe(false)
    fireEvent.click(screen.getByText('交易记录'))
    await waitFor(() => expect(historyListProps.active).toBe(true))
    expect(historyListProps.fundsRevision).toBe('b')
  })

  it('买卖变动无需等待 dashboard 返回就抬升交易版本', async () => {
    render(<DetailDrawer fund={fund} position={null} onClose={() => {}} refreshVersion={100} />)
    fireEvent.click(screen.getByText('交易记录'))
    await waitFor(() => expect(historyListProps.active).toBe(true))
    act(() => { actionsProps.onChanged?.() })
    act(() => { actionsProps.onChanged?.() })
    expect(historyListProps.refreshVersion).toBe(2)
  })

  // v1.6.37-C4:lazy mount + 保留 —— 修「业绩走势」每次切换都闪的回归。
  // 原方案 ErrorBoundary key={dtab} + 三元 render 让切 tab 触发 NavChart unmount/remount,
  // useEffect 入口 setPayload(null) 把图清掉再发请求,体感闪一下。改 lazy mount 后:
  // (a) 未点过的 tab 不渲染(省首屏请求)
  // (b) 点过的 tab 保留 DOM(切回 instant + useEffect 不重跑 = 不闪、不重发请求)
  it('lazy mount:默认 tab 之外的子组件首挂载时不渲染', () => {
    // 持仓默认我的收益,业绩走势/前十重仓未点过 → 这两个 testid 不应出现
    render(<DetailDrawer fund={fund} position={{} as Position} onClose={() => {}} />)
    expect(screen.getByTestId('mine')).toBeTruthy()
    expect(screen.queryByTestId('navchart')).toBeNull()
    expect(screen.queryByTestId('holdings')).toBeNull()
  })

  it('lazy mount:点过的 tab 保留 DOM,切回时不重 mount(DOM 节点引用不变)', () => {
    render(<DetailDrawer fund={fund} position={{} as Position} onClose={() => {}} />)
    // 点业绩走势 → navchart 挂载
    fireEvent.click(screen.getByText('业绩走势'))
    const navchartFirst = screen.getByTestId('navchart')
    expect(navchartFirst).toBeTruthy()
    // 点回我的收益 → navchart 不卸载(display:none),mine 仍在
    fireEvent.click(screen.getByText('我的收益'))
    expect(screen.getByTestId('mine')).toBeTruthy()
    // 关键断言:同一 DOM 节点引用,证明 React 没 unmount/remount
    const navchartSecond = screen.getByTestId('navchart')
    expect(navchartSecond).toBe(navchartFirst)
    // 业绩走势 wrapper 应被 display:none 隐藏
    expect((navchartSecond.parentElement as HTMLElement).style.display).toBe('none')
    // 我的收益 wrapper 应可见(style.display 为空字符串,即 React undefined 不写 attr)
    const mineEl = screen.getByTestId('mine')
    expect((mineEl.parentElement as HTMLElement).style.display).toBe('')
  })

  it('lazy mount:从 chart 切到 hold,前 2 tab 都保留挂载', () => {
    render(<DetailDrawer fund={fund} position={null} onClose={() => {}} />)
    // 自选默认业绩走势 → navchart 挂载
    expect(screen.getByTestId('navchart')).toBeTruthy()
    // 点前十重仓 → holdings 挂载,navchart 还在
    fireEvent.click(screen.getByText('前十重仓'))
    expect(screen.getByTestId('holdings')).toBeTruthy()
    expect(screen.getByTestId('navchart')).toBeTruthy() // 没卸载
    // 我的收益仍未点过,不应挂载
    expect(screen.queryByTestId('mine')).toBeNull()
  })
})

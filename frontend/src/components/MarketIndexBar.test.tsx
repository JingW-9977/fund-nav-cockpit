/** @vitest-environment jsdom */
// v1.12.22:行情条整体重做为「按市场分组」—— 每个市场一组(组名 + 交易状态点 + 状态 + 非当天报价日),
// 组内放指数简称、点位(v1.13.3 起常显，按报价原精度)、涨跌幅与涨跌三角;不再跑马灯,横向滑动、不换行;交易中的市场排前面。
// 状态契约沿用 v1.6.45:后端发中文「交易中/已休市/午休」,gold 槽常驻「实时」并跟随 cn 时段判交易中。
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { MarketTimes } from '../api/types'
import MarketIndexBar, { groupIndices, shortIndexName } from './MarketIndexBar'
import type { TickerIndex } from '../pages/funds/useMarketIndexPrefs'

// cn/hk 交易中,us 已休市;gold 槽常驻「实时」(跟随 cn 时段判交易中)
const MT: MarketTimes = {
  cn: { status: '交易中', text: 'A股交易中', indices: [{ name: '上证指数', price: 3024.1, change_pct: -0.8 }] },
  hk: { status: '交易中', text: '港股交易中', indices: [{ name: '恒生指数', price: 17021, change_pct: 0.3 }] },
  us: { status: '已休市', text: '美股休市', indices: [{ name: '纳斯达克', price: 15990, change_pct: 1.1 }] },
  gold: { status: '实时', text: '黄金行情', indices: [{ name: '黄金', price: 2032.5, change_pct: -0.2 }] },
}

const MT_ALL_CLOSED: MarketTimes = {
  cn: { status: '已休市', text: '已休市', indices: [{ name: '上证指数', price: 3024.1, change_pct: -0.8 }] },
  hk: { status: '已休市', text: '已休市', indices: [{ name: '恒生指数', price: 17021, change_pct: 0.3 }] },
  us: { status: '已休市', text: '已休市', indices: [{ name: '纳斯达克', price: 15990, change_pct: 1.1 }] },
  gold: { status: '实时', text: '黄金行情', indices: [{ name: '黄金', price: 2032.5, change_pct: -0.2 }] },
}

const groupLabels = (container: HTMLElement) =>
  Array.from(container.querySelectorAll('.mkt-group-label')).map((el) => el.textContent)
const groupByLabel = (container: HTMLElement, label: string) =>
  Array.from(container.querySelectorAll('.mkt-group')).find((g) => g.querySelector('.mkt-group-label')?.textContent === label)

describe('MarketIndexBar 按市场分组', () => {
  beforeEach(() => { localStorage.clear() })
  afterEach(cleanup)

  it('v1.13.3 Review final P2:黄金 ETF 三位小数报价在点位、悬停与读屏里都不丢精度', () => {
    const mt: MarketTimes = { ...MT, gold: { status: '实时', text: '黄金行情', indices: [{ name: '黄金ETF', price: 8.127, change_pct: -1.33 }] } }
    const { container } = render(<MarketIndexBar marketTimes={mt} />)
    const item = groupByLabel(container, '黄金')!.querySelector('.mkt-item')!
    expect(item.querySelector('.mkt-item-price')!.textContent).toBe('8.127')
    expect(item.getAttribute('aria-label')).toBe('黄金ETF 8.127，-1.33%')
    // 涨跌额由舍入后的涨跌幅反推，只是约数：悬停写「约」、保留 2 位(8.127 − 8.127 ÷ 0.9867 ≈ −0.1095 → 约 −0.11)。
    expect(item.getAttribute('title')).toMatch(/^黄金ETF 8\.127（约 -0\.11，-1\.33%）/)
  })

  it('v1.13.3 Review final R2 P2:反推涨跌额不冒充第 3 位精度(现价 9.015、涨跌幅 -5.22% → 约 -0.50)', () => {
    const mt: MarketTimes = { ...MT, gold: { status: '实时', text: '黄金行情', indices: [{ name: '黄金ETF', price: 9.015, change_pct: -5.22 }] } }
    const { container } = render(<MarketIndexBar marketTimes={mt} />)
    const item = groupByLabel(container, '黄金')!.querySelector('.mkt-item')!
    expect(item.querySelector('.mkt-item-price')!.textContent).toBe('9.015')
    expect(item.getAttribute('title')).toMatch(/^黄金ETF 9\.015（约 -0\.50，-5\.22%）/)
  })

  it('每个市场一组，交易中的市场排前面，组内按勾选顺序', () => {
    const { container } = render(<MarketIndexBar marketTimes={MT} />)
    // 默认每市场首只:上证(cn) 恒生(hk) 纳斯达克(us) 黄金(gold);交易中 cn/hk/gold 在前,休市 us 在后
    expect(groupLabels(container)).toEqual(['A股', '港股', '黄金', '美股'])
    expect(container.querySelectorAll('.mkt-item')).toHaveLength(4)
    // 不再跑马灯:无轨道 / 无第二份
    expect(container.querySelector('.mkt-ticker-track')).toBeNull()
    expect(container.querySelector('[aria-hidden="true"].mkt-item')).toBeNull()
  })

  it.each([[0.004, 'flat', 0], [-0.004, 'flat', 0], [0.005, 'up', 1]])('涨跌幅 %s 显示为 0.00%% 时不带方向颜色与箭头', (change, dir, arrows) => {
    const cnTimes = { ...MT.cn!, indices: [{ ...MT.cn!.indices![0], change_pct: change }] }
    const { container } = render(<MarketIndexBar marketTimes={{ ...MT, cn: cnTimes }} />)
    const item = groupByLabel(container, 'A股')!.querySelector('.mkt-item')!
    expect(item.querySelector('.mkt-item-chg')!.classList.contains(dir)).toBe(true)
    expect(item.querySelector('.mkt-item-price')!.classList.contains(dir)).toBe(true)
    expect(item.querySelectorAll('.mkt-item-arrow')).toHaveLength(arrows)
  })

  it('组头:状态与状态点每组一次；组内放简称、点位、涨跌幅与方向箭头(v1.13.3)，涨跌点数进提示', () => {
    const { container } = render(<MarketIndexBar marketTimes={MT} />)
    const cn = groupByLabel(container, 'A股')!
    expect(cn.querySelector('.mkt-group-dot')!.classList.contains('live')).toBe(true)
    expect(cn.querySelector('.mkt-group-status')!.textContent).toBe('交易中')
    const item = cn.querySelector('.mkt-item')!
    expect(item.querySelector('.mkt-item-name')!.textContent).toBe('上证')
    expect(item.querySelector('.mkt-item-chg')!.textContent).toBe('-0.80%')
    expect(item.querySelector('.mkt-item-chg')!.classList.contains('down')).toBe(true)
    expect(item.querySelector('.mkt-item-price')!.textContent).toBe('3,024.10')
    expect(item.querySelector('.mkt-item-arrow')!.textContent).toBe('▼')
    // 夹具不带报价日期：整组无日期时组头标一次，读屏也说明日期未提供；黄金本就不带日期，不标。
    expect(cn.querySelector('.mkt-group-date')!.textContent).toBe('日期未提供')
    // 手机把这条提示挪到「截至」所在的下一行（桌面由样式隐藏这一份）。
    expect(container.querySelector('.mkt-meta .mkt-date-missing')!.textContent).toBe('A股、港股、美股日期未提供')
    expect(item.getAttribute('aria-label')).toBe('上证指数 3,024.10，-0.80%，报价日期未提供')
    expect(item.getAttribute('title')).toMatch(/^上证指数 3,024\.10（/)
    expect(groupByLabel(container, '黄金')!.querySelector('.mkt-group-date')).toBeNull()
    const us = groupByLabel(container, '美股')!
    expect(us.querySelector('.mkt-group-dot')!.classList.contains('live')).toBe(false)
    expect(us.querySelector('.mkt-group-status')!.textContent).toBe('休市')
  })

  it('全部休市:没有脉冲点，状态统一为休市；午休单独标出', () => {
    const closed = render(<MarketIndexBar marketTimes={MT_ALL_CLOSED} />)
    expect(closed.container.querySelectorAll('.mkt-group-dot.live')).toHaveLength(0)
    cleanup()
    const lunch = render(<MarketIndexBar marketTimes={{ ...MT_ALL_CLOSED, cn: { ...MT_ALL_CLOSED.cn!, status: '午休' } }} />)
    expect(groupByLabel(lunch.container, 'A股')!.querySelector('.mkt-group-status')!.textContent).toBe('午休')
  })

  it('gold 槽常驻「实时」无开闭语义 → 跟随 cn:cn 休市则黄金不算交易中', () => {
    const mt: MarketTimes = {
      cn: { status: '已休市', text: '已休市', indices: [{ name: '上证指数', price: 3024.1, change_pct: -0.8 }] },
      us: { status: '交易中', text: '美股交易中', indices: [{ name: '纳斯达克', price: 15990, change_pct: 1.1 }] },
      gold: { status: '实时', text: '黄金行情', indices: [{ name: '黄金', price: 2032.5, change_pct: -0.2 }] },
    }
    const { container } = render(<MarketIndexBar marketTimes={mt} />)
    expect(groupLabels(container)[0]).toBe('美股')
    expect(groupByLabel(container, '黄金')!.querySelector('.mkt-group-dot')!.classList.contains('live')).toBe(false)
  })

  it('同组行情刷新不重建监听，分组换序后重新观察，卸载时释放', () => {
    const disconnect = vi.fn()
    const observe = vi.fn()
    vi.stubGlobal('ResizeObserver', class {
      observe = observe
      disconnect = disconnect
    })
    try {
      const { rerender, unmount } = render(<MarketIndexBar marketTimes={MT} />)
      const region = screen.getByRole('region', { name: '市场行情，可横向滚动' })
      const observed = () => observe.mock.calls.filter(([el]) => el === region).length
      const initial = observed()
      expect(initial).toBeGreaterThan(0)
      const remove = vi.spyOn(region, 'removeEventListener')
      const refreshed = structuredClone(MT)
      refreshed.cn!.indices![0].price += 1
      rerender(<MarketIndexBar marketTimes={refreshed} />)
      expect(observed()).toBe(initial)
      expect(remove.mock.calls.some(([event]) => event === 'scroll')).toBe(false)
      rerender(<MarketIndexBar marketTimes={MT_ALL_CLOSED} />)
      expect(observed()).toBe(initial + 1)
      expect(remove.mock.calls.filter(([event]) => event === 'scroll')).toHaveLength(1)
      unmount()
      expect(remove.mock.calls.filter(([event]) => event === 'scroll')).toHaveLength(2)
      expect(disconnect).toHaveBeenCalled()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('分组区可键盘横滚(一行放不下时左右滑动)', () => {
    render(<MarketIndexBar marketTimes={MT} />)
    const region = screen.getByRole('region', { name: '市场行情，可横向滚动' })
    expect(region.getAttribute('tabindex')).toBe('0')
    region.focus()
    expect(document.activeElement).toBe(region)
  })

  it('齿轮打开指数设置抽屉(休市指数仍在抽屉可见)', () => {
    render(<MarketIndexBar marketTimes={MT} />)
    fireEvent.click(screen.getByRole('button', { name: '指数设置' }))
    expect(screen.getByRole('dialog', { name: '指数设置' })).toBeTruthy()
    expect(screen.getAllByText('纳斯达克').length).toBeGreaterThan(0)
    expect(screen.getByText('已选指数')).toBeTruthy()
  })

  it('#6 无行情条自带刷新按钮(主刷新在顶栏);非当天截至时间带月日', () => {
    render(<MarketIndexBar marketTimes={MT} lastFetched={new Date(2026, 4, 28, 14, 30, 5)} />)
    expect(screen.queryByRole('button', { name: '刷新行情' })).toBeNull()
    expect(screen.getByText('截至 05-28 14:30:05')).toBeTruthy()
    expect(screen.queryByText(/页面截至|行情 \d/)).toBeNull()
  })

  it('当天截至时间只给时分秒，异常提示排在截至之前', () => {
    const now = new Date()
    const today = new Date(now.getFullYear(), now.getMonth(), now.getDate(), 9, 5, 7)
    const { container } = render(<MarketIndexBar marketTimes={MT} lastFetched={today}
      alert={{ text: '行情延迟 2 分钟', title: '交易时段行情超过 1 分钟未更新' }} />)
    expect(container.querySelector('.mkt-updated')!.textContent).toBe('截至 09:05:07')
    expect(container.querySelector('.mkt-meta')!.firstElementChild!.classList.contains('mkt-alert')).toBe(true)
    expect(screen.getByRole('status').textContent).toBe('行情延迟 2 分钟')
    expect(screen.getByRole('status').getAttribute('title')).toBe('交易时段行情超过 1 分钟未更新')
  })

  it('窄屏点按被截断的提示行展开全文；内容变化或提示消失后再出现都回到收起', () => {
    // jsdom 不排版：把告警收起时的内容宽度设成超出可见宽度，模拟窄屏截断。
    const scroll = vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(function (this: HTMLElement) {
      return this.classList.contains('mkt-alert') && !this.closest('.is-open') ? 200 : 0
    })
    const client = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(100)
    try {
      const alert = { text: '行情延迟 2 分钟', title: '交易时段行情超过 1 分钟未更新' }
      const { container, rerender } = render(<MarketIndexBar marketTimes={MT} lastFetched={new Date()} alert={alert} />)
      const meta = () => container.querySelector('.mkt-meta')!
      const toggle = screen.getByRole('button', { name: '展开行情提示全文' })
      expect(toggle.getAttribute('aria-expanded')).toBe('false')
      fireEvent.click(toggle)
      expect(meta().classList.contains('is-open')).toBe(true)
      // 展开后提示不再截断，按钮仍在，用来收起。
      fireEvent.click(screen.getByRole('button', { name: '收起行情提示' }))
      expect(meta().classList.contains('is-open')).toBe(false)
      fireEvent.click(screen.getByRole('button', { name: '展开行情提示全文' }))
      rerender(<MarketIndexBar marketTimes={MT} lastFetched={new Date()} alert={{ ...alert, text: '行情延迟 3 分钟' }} />)
      expect(meta().classList.contains('is-open')).toBe(false)
      // 展开后提示消失，再出现同样内容时保持收起。
      fireEvent.click(screen.getByRole('button', { name: '展开行情提示全文' }))
      const dated: MarketTimes = {
        cn: { status: '交易中', text: 'A股交易中', indices: [{ name: '上证指数', price: 3024.1, change_pct: -0.8, date: '2026-10-12' }] },
        gold: { status: '实时', text: '黄金行情', indices: [{ name: '黄金', price: 2032.5, change_pct: -0.2 }] },
      }
      rerender(<MarketIndexBar marketTimes={dated} lastFetched={new Date()} />)
      expect(container.querySelector('.mkt-meta-toggle')).toBeNull()
      rerender(<MarketIndexBar marketTimes={dated} lastFetched={new Date()} alert={{ ...alert, text: '行情延迟 3 分钟' }} />)
      expect(meta().classList.contains('is-open')).toBe(false)
      expect(screen.getByRole('button', { name: '展开行情提示全文' }).getAttribute('aria-expanded')).toBe('false')
    } finally {
      scroll.mockRestore()
      client.mockRestore()
    }
  })

  it('用键盘收起提示后焦点仍在按钮上；只超出 1 像素也算截断', () => {
    const scroll = vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockImplementation(function (this: HTMLElement) {
      return this.classList.contains('mkt-alert') && !this.closest('.is-open') ? 101 : 0
    })
    const client = vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(100)
    try {
      render(<MarketIndexBar marketTimes={MT} lastFetched={new Date()}
        alert={{ text: '行情延迟 2 分钟', title: '交易时段行情超过 1 分钟未更新' }} />)
      const toggle = screen.getByRole('button', { name: '展开行情提示全文' })
      toggle.focus()
      fireEvent.click(toggle)
      expect(document.activeElement).toBe(toggle)
      fireEvent.click(toggle)
      expect(toggle.isConnected).toBe(true)
      expect(document.activeElement).toBe(toggle)
      expect(toggle.getAttribute('aria-expanded')).toBe('false')
    } finally {
      scroll.mockRestore()
      client.mockRestore()
    }
  })

  it('提示放得下时不放展开按钮', () => {
    render(<MarketIndexBar marketTimes={MT} lastFetched={new Date()}
      alert={{ text: '行情延迟 2 分钟', title: '交易时段行情超过 1 分钟未更新' }} />)
    expect(screen.getByRole('status').textContent).toBe('行情延迟 2 分钟')
    expect(screen.queryByRole('button', { name: /行情提示/ })).toBeNull()
  })

  it('组内报价日不一致时，旧报价那只单独标日期(读屏标签也带上)', () => {
    const now = new Date()
    const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`
    localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '科创50']))
    const { container } = render(<MarketIndexBar marketTimes={{
      ...MT,
      cn: { ...MT.cn!, indices: [{ name: '上证指数', price: 3024.1, change_pct: -0.8, date: today },
        { name: '科创50', price: 1436.4, change_pct: 0.68, date: '2026-01-05' }] },
    }} />)
    const items = container.querySelectorAll('.mkt-item')
    expect(items).toHaveLength(2)
    expect(items[0].querySelector('.mkt-item-date')).toBeNull()
    expect(items[1].querySelector('.mkt-item-date')!.textContent).toBe('01-05')
    expect(items[1].getAttribute('aria-label')).toMatch(/报价日 01-05$/)
    expect(container.querySelector('.mkt-group-date')).toBeNull()
  })

  it('缺报价日期的指数不沿用同组其它指数的日期', () => {
    localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '科创50']))
    const { container } = render(<MarketIndexBar marketTimes={{
      cn: { status: '已休市', text: '', indices: [
        { name: '上证指数', price: 3000, change_pct: 0, date: '2025-01-06' },
        { name: '科创50', price: 1000, change_pct: 0 },
      ] },
    }} />)
    expect(container.querySelector('.mkt-group-date')).toBeNull()
    expect(container.querySelectorAll('.mkt-item-date')[0].textContent).toBe('01-06')
    expect(container.querySelectorAll('.mkt-item')[1].getAttribute('aria-label')).toContain('报价日期未提供')
  })

  it('没有异常时不渲染提示', () => {
    const { container } = render(<MarketIndexBar marketTimes={MT} lastFetched={new Date()} alert={null} />)
    expect(container.querySelector('.mkt-alert')).toBeNull()
  })

  it('无展开大行情网格(已废)', () => {
    const { container } = render(<MarketIndexBar marketTimes={MT} />)
    expect(container.querySelector('.mkt-grid-wrap')).toBeNull()
    expect(container.querySelector('.mkt-card')).toBeNull()
  })
})

describe('分组与简称纯函数', () => {
  const ix = (name: string, marketKey: TickerIndex['marketKey'], marketLabel: string, date?: string): TickerIndex => ({
    name, marketKey, marketLabel, price: 1, change_pct: 0, date,
  })

  it('组内报价日一致：不是当天才在组头标一次，兼容紧凑与 ISO 日期', () => {
    const now = new Date(2026, 9, 13, 13, 45)
    const groups = groupIndices([
      ix('上证指数', 'cn', 'A股', '2026-10-13'), ix('深证成指', 'cn', 'A股', '20261013'),
      ix('纳斯达克', 'us', '美股', '20261012'), ix('标普500', 'us', '美股', '2026-10-12'),
    ], MT_ALL_CLOSED, now)
    expect(groups.map((g) => [g.label, g.date])).toEqual([['A股', null], ['美股', '20261012']])
    expect(groups[0].items.map((i) => i.ix.name)).toEqual(['上证指数', '深证成指'])
    expect(groups.flatMap((g) => g.items.map((i) => i.date))).toEqual([null, null, null, null])
  })

  it('Review P2：组内报价日不一致时不取最新一只掩盖旧报价，改为逐只标出非当天日期', () => {
    const now = new Date(2026, 9, 13, 13, 45)
    const [cn, us] = groupIndices([
      ix('上证指数', 'cn', 'A股', '2026-10-13'), ix('科创50', 'cn', 'A股', '2026-10-12'),
      ix('纳斯达克', 'us', '美股', '20261012'), ix('标普500', 'us', '美股', '2026-10-09'),
    ], MT_ALL_CLOSED, now)
    expect([cn.date, us.date]).toEqual([null, null])
    expect(cn.items.map((i) => [i.ix.name, i.date])).toEqual([['上证指数', null], ['科创50', '20261012']])
    expect(us.items.map((i) => [i.ix.name, i.date])).toEqual([['纳斯达克', '20261012'], ['标普500', '20261009']])
  })

  it('整组都没有报价日期时在组头标一次；黄金行情本身不带日期，不标', () => {
    const now = new Date(2026, 9, 13, 13, 45)
    const [cn, us, gold] = groupIndices([
      ix('上证指数', 'cn', 'A股'), ix('深证成指', 'cn', 'A股'),
      ix('纳斯达克', 'us', '美股'),
      ix('伦敦金', 'gold', '黄金'),
    ], MT_ALL_CLOSED, now)
    expect([cn.dateMissing, us.dateMissing, gold.dateMissing]).toEqual([true, true, false])
    expect([cn.date, us.date, gold.date]).toEqual([null, null, null])
    expect(cn.items.every((i) => !i.dateMissing && i.date === null)).toBe(true)
  })

  it('常见指数用简称，未登记的保留原名', () => {
    expect(shortIndexName('深证成指')).toBe('深成')
    expect(shortIndexName('纳斯达克')).toBe('纳指')
    expect(shortIndexName('科创50')).toBe('科创50')
    expect(shortIndexName('黄金ETF')).toBe('黄金ETF')
  })
})

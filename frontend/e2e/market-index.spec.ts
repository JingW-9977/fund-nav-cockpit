import { expect, test, type Page } from '@playwright/test'
import { dashboardPayload, portfolioHistoryPayload, portfolioReturnsPayload } from './fixtures/funds'
import { desktopOnly, mobileOnly } from './fixtures/project'
import { expectMinTouchTarget } from './fixtures/touch'
import { expectNoHorizontalOverflow } from './fixtures/overflow'

// v1.12.22:行情条整体重做为「按市场分组」—— 每个市场一组(组名 + 交易状态点 + 状态 + 非当天报价日),
// 组内只放指数简称与涨跌幅;不再跑马灯,一行放不下时横向滑动、不换行;刷新按钮在顶栏,行情条无自带刷新。
// 共享 fixture 的 market_times.indices 是空的(MarketIndexBar 会返回 null),所以这里用
// 本地 mock 注入有指数的 market_times —— 不动共享 fixture,零快照影响。
const MARKET_TIMES = {
  cn: { status: '交易中', text: 'A股交易中', indices: [
    { date: '2026-09-04', name: '上证指数', price: 3024.1, change_pct: -0.8 },
    { date: '2026-09-04', name: '深证成指', price: 9800.0, change_pct: 0.3 },
  ] },
  hk: { status: '交易中', text: '港股交易中', indices: [{ date: '2026-09-04', name: '恒生指数', price: 17021.0, change_pct: 0.3 }] },
  us: { status: '已休市', text: '美股休市', indices: [{ date: '2026-09-04', name: '纳斯达克', price: 15990.0, change_pct: 1.1 }] },
  gold: { status: '实时', text: '现货', indices: [{ date: '2026-09-04', name: '黄金', price: 2032.5, change_pct: -0.2 }] },
}

const withIndices = {
  ...dashboardPayload,
  valuation: { ...dashboardPayload.valuation, market_times: MARKET_TIMES },
}

async function mockMarket(page: Page, dashboardDelayMs = 0) {
  await page.route('**/*', async (route) => {
    const path = new URL(route.request().url()).pathname
    if (path === '/healthz') return route.fulfill({ json: { status: 'ok', version: 'e2e' } })
    if (path === '/api/auth/status') return route.fulfill({ json: { authenticated: true, user: 'admin' } })
    if (path === '/api/dashboard') {
      if (dashboardDelayMs) await new Promise((r) => setTimeout(r, dashboardDelayMs))
      return route.fulfill({ json: withIndices })
    }
    if (path === '/api/portfolio/history') return route.fulfill({ json: portfolioHistoryPayload })
    if (path === '/api/portfolio/returns') return route.fulfill({ json: portfolioReturnsPayload })
    if (path.startsWith('/api/')) return route.fulfill({ json: {} })
    return route.continue()
  })
}

test.describe('市场行情条:按市场分组', () => {
  test.beforeEach(async ({ page }) => { await mockMarket(page) })

  test('按市场分组展示选中指数 + 交易状态，无自带刷新 / 无展开大行情网格', async ({ page }) => {
    await page.goto('/')
    const bar = page.locator('.mkt-bar')
    await expect(bar).toBeVisible()
    // 默认每个相关市场一只代表指数(持仓 A + QDII→us):A股组在前(交易中),美股组在后(休市)
    await expect(bar.locator('.mkt-group-label')).toHaveText(['A股', '美股'])
    await expect(bar.locator('.mkt-item-name').first()).toHaveText('上证')
    await expect(bar.locator('.mkt-group-dot.live')).toHaveCount(1)
    await expect(bar.locator('.mkt-ticker-track')).toHaveCount(0)
    await expect(page.getByRole('button', { name: '刷新行情' })).toHaveCount(0)
    // 行情条轻量(≤56px),常规刷新态不在行情条里重复
    const h = await bar.evaluate((el) => (el as HTMLElement).offsetHeight)
    expect(h).toBeLessThanOrEqual(56)
    await expect(bar).not.toContainText('后台更新中')
    await expect(page.locator('.page-refresh-status')).toHaveCount(0)
    await expect(page.locator('.mkt-grid-wrap')).toHaveCount(0)
    await expect(page.locator('.mkt-card')).toHaveCount(0)
  })

  test('放不下时分组单行横向滑动，可用键盘横滚，不换行', async ({ page }, info) => {
    desktopOnly(info, '桌面键盘横滚')
    await page.setViewportSize({ width: 760, height: 800 })
    await page.addInitScript(() => localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '深证成指', '恒生指数', '纳斯达克', '黄金'])))
    await page.goto('/')
    const region = page.getByRole('region', { name: '市场行情，可横向滚动' })
    await expect(region.locator('.mkt-group')).toHaveCount(4)
    await expect(region).toHaveCSS('overflow-x', 'auto')
    const tops = await region.locator('.mkt-group').evaluateAll((els) => els.map((el) => Math.round(el.getBoundingClientRect().top)))
    expect(new Set(tops).size).toBe(1)
    const left = page.getByRole('button', { name: '向左查看行情' })
    const right = page.getByRole('button', { name: '向右查看行情' })
    await expect(left).toHaveCount(0)
    await right.click()
    await expect(left).toBeVisible()
    await left.click()
    await expect(left).toHaveCount(0)
    await region.focus()
    await expect(region).toBeFocused()
    await page.keyboard.press('ArrowRight')
    await expect.poll(() => region.evaluate((el) => el.scrollLeft)).toBeGreaterThan(0)
    // 宽屏版心有上限，五个指数也可能超宽，根据实测滚动余量核对两个方向。
    await page.setViewportSize({ width: 1920, height: 800 })
    await expect.poll(() => region.evaluate((el) => {
      const wrap = el.parentElement!
      return !!wrap.querySelector('.is-left') === (el.scrollLeft > 1)
        && !!wrap.querySelector('.is-right') === (el.scrollWidth - el.clientWidth - el.scrollLeft > 1)
    })).toBe(true)
  })

  test('指数设置抽屉打开后不改变主页面布局高度', async ({ page }) => {
    await page.goto('/')
    await expect(page.locator('.mkt-bar')).toBeVisible()
    const h0 = await page.evaluate(() => document.documentElement.scrollHeight)
    await page.getByRole('button', { name: '指数设置' }).click()
    await expect(page.getByRole('dialog', { name: '指数设置' })).toBeVisible()
    const h1 = await page.evaluate(() => document.documentElement.scrollHeight)
    expect(h1).toBe(h0)
    // 抽屉里能切换轮播勾选(指数级粒度)
    await expect(page.getByRole('checkbox', { name: /上证指数/ })).toBeChecked()
  })

  test('抽屉:已选预览 + 取消实时反映 + 禁取消最后一个 + 恢复默认', async ({ page }) => {
    await page.goto('/')
    await page.getByRole('button', { name: '指数设置' }).click()
    const dialog = page.getByRole('dialog', { name: '指数设置' })
    await expect(dialog).toBeVisible()
    // 默认(持仓 A + QDII→us)→ 每个相关市场 1 只代表指数:上证 + 纳斯达克 = 2 chip
    await expect(dialog.locator('.mkt-set-chip')).toHaveCount(2)
    // 显式加入「深证成指」后预览实时增加,用户自定义不受默认收窄影响
    await dialog.locator('.mkt-set-row', { hasText: '深证成指' }).locator('.mkt-set-name').click()
    await expect(dialog.locator('.mkt-set-chip')).toHaveCount(3)
    // 再取消「深证成指」(点行内名称 = label,等价切换 checkbox)→ 预览实时少一个(无需刷新)
    await dialog.locator('.mkt-set-row', { hasText: '深证成指' }).locator('.mkt-set-name').click()
    await expect(dialog.locator('.mkt-set-chip')).toHaveCount(2)
    // 取消到只剩 1 个 → 最后一个 checkbox 禁用(不允许全取消)
    await dialog.locator('.mkt-set-row', { hasText: '纳斯达克' }).locator('.mkt-set-name').click()
    await expect(dialog.getByRole('checkbox', { name: /上证指数/ })).toBeDisabled()
    // 恢复默认 → 回到每个相关市场 1 只代表指数,共 2 个
    await dialog.getByRole('button', { name: '恢复默认' }).click()
    await expect(dialog.locator('.mkt-set-chip')).toHaveCount(2)
  })

  test('移动端:齿轮设置热区 ≥34px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    await expectMinTouchTarget(page.getByRole('button', { name: '指数设置' }), { w: 34, h: 34, label: '指数设置齿轮' })
  })

  test('移动端:分组横滑，组头只留状态点(状态文字给读屏)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    const region = page.getByRole('region', { name: '市场行情，可横向滚动' })
    await expect(region.locator('.mkt-group')).toHaveCount(2)
    await expect(region).toHaveCSS('overflow-x', 'auto')
    const status = region.locator('.mkt-group-status').first()
    await expect(status).toHaveText('交易中')
    const box = await status.boundingBox()
    expect(box!.width).toBeLessThanOrEqual(1)
  })

  test('触屏行情可横滑，保留边缘提示且不叠加小按钮', async ({ page }, info) => {
    mobileOnly(info, '触屏专属')
    await page.setViewportSize({ width: 320, height: 844 })
    await page.addInitScript(() => localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '深证成指', '恒生指数', '纳斯达克', '黄金'])))
    await page.goto('/')
    const region = page.getByRole('region', { name: '市场行情，可横向滚动' })
    await expect(region).toHaveCSS('overflow-x', 'auto')
    await expect(page.locator('.mkt-scroll.is-right')).toHaveCount(1)
    await expect(page.locator('.mkt-scroll.is-right')).toBeHidden()
    await expect.poll(() => region.evaluate((el) => getComputedStyle(el).maskImage)).toContain('gradient')
    await region.evaluate((el) => { el.scrollLeft = el.scrollWidth })
    await expect(page.locator('.mkt-scroll.is-left')).toHaveCount(1)
    await expect(page.locator('.mkt-scroll.is-left')).toBeHidden()
    await expect(page.locator('.mkt-scroll.is-right')).toHaveCount(0)
    await expect(page.getByRole('button', { name: '指数设置' })).toBeVisible()
  })

  test('混合报价日期时窄屏保留第二只指数点位和缺日期提示', async ({ page }, info) => {
    const mobile = info.project.name === 'mobile-chrome'
    await page.addInitScript(() => localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '深证成指'])))
    const dashboard = structuredClone(withIndices)
    Object.assign(dashboard.valuation.market_times.cn.indices[1], { date: '', price: 13285.492 })
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: dashboard }))
    await page.goto('/')
    const region = page.getByRole('region', { name: '市场行情，可横向滚动' })
    const index = region.locator('.mkt-item').nth(1)
    await expect(index).toHaveAttribute('aria-label', /深证成指.*报价日期未提供/)
    await expect(index.locator('.mkt-item-date')).toHaveText('日期未提供')
    for (const width of mobile ? [320, 390] : [1280]) {
      await page.setViewportSize({ width, height: 844 })
      const price = (await index.locator('.mkt-item-price').boundingBox())!
      const date = (await index.locator('.mkt-item-date').boundingBox())!
      const bar = (await region.boundingBox())!
      expect(price.x + price.width).toBeLessThanOrEqual(bar.x + bar.width - 20)
      if (mobile) {
        expect(date.y).toBeGreaterThanOrEqual(price.y + price.height - 1)
        const heading = page.locator('.cockpit-page-head h1')
        const top = (await heading.boundingBox())!.y
        for (const quoteDate of ['2026-09-04', '2026-09-03', '']) {
          dashboard.valuation.market_times.cn.indices[1].date = quoteDate
          await page.evaluate(() => window.dispatchEvent(new Event('fc:data-restored')))
          if (quoteDate === '2026-09-04') await expect(region.locator('.mkt-group-date')).toHaveText('09-04')
          else await expect(index.locator('.mkt-item-date')).toHaveText(quoteDate ? '09-03' : '日期未提供')
          expect((await page.locator('.mkt-bar').boundingBox())!.height).toBeLessThanOrEqual(56)
          expect((await region.boundingBox())!.height).toBeCloseTo(bar.height, 1)
          expect((await heading.boundingBox())!.y).toBeCloseTo(top, 1)
        }
      }
    }
  })

  test('整组缺报价日期：桌面标在组名旁，手机挪到截至行且不挤掉第二只指数点位', async ({ page }, info) => {
    const mobile = info.project.name === 'mobile-chrome'
    await page.addInitScript(() => localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '深证成指'])))
    const dashboard = structuredClone(withIndices)
    for (const index of dashboard.valuation.market_times.cn.indices) index.date = ''
    dashboard.valuation.market_times.cn.indices[1].price = 13285.492
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: dashboard }))
    await page.goto('/')
    const region = page.getByRole('region', { name: '市场行情，可横向滚动' })
    const index = region.locator('.mkt-item').nth(1)
    await expect(index).toHaveAttribute('aria-label', /深证成指.*报价日期未提供/)
    const headNote = region.locator('.mkt-group-date.is-missing')
    const metaNote = page.locator('.mkt-meta .mkt-date-missing')
    for (const width of mobile ? [320, 390] : [1280, 768]) {
      await page.setViewportSize({ width, height: 844 })
      if (mobile) {
        await expect(headNote).toBeHidden()
        await expect(metaNote).toHaveText('A股日期未提供')
        const price = (await index.locator('.mkt-item-price').boundingBox())!
        const bar = (await region.boundingBox())!
        expect(price.x + price.width).toBeLessThanOrEqual(bar.x + bar.width - 20)
        expect((await page.locator('.mkt-bar').boundingBox())!.height).toBeLessThanOrEqual(56)
      } else {
        await expect(headNote).toHaveText('日期未提供')
        await expect(metaNote).toBeHidden()
        // 宽屏有悬停提示；641～900 宽缺日期提示只在组名旁、截至行不截断，都不放点按展开的按钮。
        await expect(page.locator('.mkt-meta-toggle')).toHaveCount(0)
      }
    }
  })

  test('手机：行情告警与多组缺日期同时出现时，截至时间仍完整显示', async ({ page }, info) => {
    mobileOnly(info, '截至行只在窄屏与告警、缺日期提示同排')
    await page.addInitScript(() => localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '纳斯达克'])))
    const dashboard = structuredClone(withIndices)
    for (const index of [...dashboard.valuation.market_times.cn.indices, ...dashboard.valuation.market_times.us.indices]) index.date = ''
    const valuation = { ...dashboard.valuation, snapshot: { as_of: null, age_ms: 0, seq: null, source: null, stale: false, degraded: true } }
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: { ...dashboard, valuation } }))
    await page.goto('/')
    const meta = page.locator('.mkt-meta')
    await expect(meta.locator('.mkt-alert')).toHaveText('行情覆盖不完整')
    await expect(meta.locator('.mkt-date-missing')).toHaveAttribute('title', 'A股、美股日期未提供')
    for (const width of [320, 390]) {
      await page.setViewportSize({ width, height: 844 })
      const updated = meta.locator('.mkt-updated')
      await expect(updated).toContainText(/截至 \d{2}:\d{2}:\d{2}/)
      const fit = await updated.evaluate((el) => {
        const box = el.getBoundingClientRect(), parent = el.parentElement!.getBoundingClientRect()
        return { clipped: el.scrollWidth > el.clientWidth + 1, overflowRight: box.right - parent.right }
      })
      expect(fit.clipped).toBe(false)
      expect(fit.overflowRight).toBeLessThanOrEqual(1)
    }
    // 手机没有悬停：点按这一行展开被截断的提示全文，再点收起。
    await page.setViewportSize({ width: 320, height: 844 })
    const clipped = () => meta.locator('.mkt-alert, .mkt-date-missing').evaluateAll((els) => els.map((el) => el.scrollWidth > el.clientWidth + 1))
    expect(await clipped()).toContain(true)
    const toggle = meta.getByRole('button', { name: '展开行情提示全文' })
    await toggle.tap()
    await expect(meta.getByRole('button', { name: '收起行情提示' })).toHaveAttribute('aria-expanded', 'true')
    expect(await clipped()).toEqual([false, false])
    await expect(meta.locator('.mkt-updated')).toBeVisible()
    await meta.getByRole('button', { name: '收起行情提示' }).tap()
    await expect(meta.getByRole('button', { name: '展开行情提示全文' })).toHaveAttribute('aria-expanded', 'false')
    expect((await page.locator('.mkt-bar').boundingBox())!.height).toBeLessThanOrEqual(56)
    // 键盘从行情区 Tab 到展开按钮：焦点框画在按钮里面，不被这一行裁掉。
    await page.locator('.mkt-groups').focus()
    await page.keyboard.press('Tab')
    const ring = await meta.locator('.mkt-meta-toggle').evaluate((el) => ({
      focused: el === document.activeElement, visible: el.matches(':focus-visible'),
      style: getComputedStyle(el).outlineStyle, offset: getComputedStyle(el).outlineOffset,
    }))
    expect(ring).toEqual({ focused: true, visible: true, style: 'solid', offset: '-2px' })
    // 键盘收起后焦点仍在按钮上。
    await page.keyboard.press('Enter')
    await expect(meta.getByRole('button', { name: '收起行情提示' })).toBeFocused()
    await page.keyboard.press('Enter')
    await expect(meta.getByRole('button', { name: '展开行情提示全文' })).toBeFocused()
    // 展开后转成横屏：一行放得下就自动收起，不留空按钮。
    await meta.getByRole('button', { name: '展开行情提示全文' }).tap()
    await expect(meta).toHaveClass(/is-open/)
    await page.setViewportSize({ width: 844, height: 390 })
    await expect(meta).not.toHaveClass(/is-open/)
    await expect(meta.locator('.mkt-meta-toggle')).toHaveCount(0)
  })

  test('768px:分组单行不换行，首组完整可见', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:768px 紧凑行情验收')
    await page.setViewportSize({ width: 768, height: 768 })
    await page.addInitScript(() => {
      localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '恒生指数', '黄金']))
    })
    await page.goto('/')
    const region = page.locator('.mkt-groups')
    const groups = region.locator('.mkt-group')
    await expect(groups).toHaveCount(3)
    const tops = await groups.evaluateAll((els) => els.map((el) => Math.round(el.getBoundingClientRect().top)))
    expect(new Set(tops).size).toBe(1)
    const regionBox = await region.boundingBox()
    const firstBox = await groups.first().boundingBox()
    expect(firstBox!.x).toBeGreaterThanOrEqual(regionBox!.x)
    expect(firstBox!.x + firstBox!.width).toBeLessThanOrEqual(regionBox!.x + regionBox!.width + 1)
  })
})

test.describe('刷新进度环 / loading(v1.6.45:按钮在顶栏,自动刷新常开)', () => {
  test('盘中(cn 交易中)→ 顶栏刷新按钮有倒计时进度环', async ({ page }) => {
    await mockMarket(page)
    await page.goto('/')
    // v1.6.45:RefreshButton 移顶栏(#fc-header-refresh 插槽);自动刷新常开(盘中 5s)→ 环常驻
    await expect(page.locator('.app-header .fc-refresh')).toBeVisible()
    await expect(page.locator('.fc-refresh-ring')).toHaveCount(1)
  })

  test('手动点击刷新中 → 按钮 aria-busy=true(后台自动刷新不置 busy)', async ({ page }) => {
    await mockMarket(page, 700)   // dashboard 慢 700ms,留出窗口观测 loading
    await page.goto('/')
    await expect(page.locator('.mkt-bar')).toBeVisible()
    const refresh = page.locator('.app-header .fc-refresh')
    await refresh.click()
    await expect(refresh).toHaveAttribute('aria-busy', 'true')
  })
})

test.describe('市场行情条:多选指数不撑宽页面', () => {
  test.beforeEach(async ({ page }) => { await mockMarket(page) })

  // 手机组头的交易状态是视觉隐藏的绝对定位文字；行情多选、组数一多，它们落在屏幕外几百像素，
  // 若定位参照是 body 而不是行情滚动区，就会把整页撑宽(真机可左右拖、可缩小出界)。
  test('手机:全选指数时行情只在自身区域横滑，页面不横向溢出', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:手机组头状态视觉隐藏')
    await page.addInitScript(() => {
      localStorage.setItem('fc-mkt-ticker', JSON.stringify(['上证指数', '深证成指', '恒生指数', '纳斯达克', '黄金']))
    })
    for (const width of [390, 320]) {
      await page.setViewportSize({ width, height: 844 })
      await page.goto('/')
      await expect(page.locator('.mkt-group')).toHaveCount(4)
      await expectNoHorizontalOverflow(page, `行情全选 ${width}px`)
    }
  })
})

import { expect, test, type Page, type TestInfo } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'
import { gotoSummary, gotoTab, isMobileProject } from './fixtures/nav'
import { contrastAgainstThemeBase } from './fixtures/contrast'

async function capture(page: Page, info: TestInfo, name: string, fullPage = false) {
  await info.attach(name, { body: await page.screenshot({ fullPage }), contentType: 'image/png' })
}

// 用完整真实组件和本地夹具验收 Demo2，不依赖生产账户或改写真实资产。
for (const theme of ['dark', 'light']) {
  test(`Demo2 ${theme}：首页/日历/详情统一布局与截图`, async ({ page }, testInfo) => {
    await mockApi(page)
    // 共享夹具没有指数；本场景补一只，以验收导航相对行情条的位置。
    const layoutPayload = structuredClone(dashboardPayload)
    layoutPayload.valuation.market_times!.cn!.indices = [{ name: '上证指数', price: 3986.3, change_pct: 0.86 }]
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: layoutPayload }))
    // 正常日历截图使用共享夹具里已校准的月度收益(mockApi 已接管 /api/portfolio/earnings/monthly)；
    // 校准中 / 失败 / 部分确认等状态由组件单测覆盖。
    await page.addInitScript((value) => localStorage.setItem('fc-theme', value), theme)
    await page.clock.setFixedTime(new Date('2026-05-27T14:30:00+08:00'))
    await page.goto('/')
    await gotoSummary(page, testInfo)
    await expect(page.locator('.cockpit-page-head p')).toHaveCount(0)
    await expect(page.locator('.app-header [role="tab"]')).toHaveCount(0)
    if (isMobileProject(testInfo)) {
      await expect(page.getByRole('tablist', { name: '基金视图' })).toHaveCount(0)
    } else {
      const navigation = page.getByRole('tablist', { name: '基金视图' })
      await expect(navigation).toHaveCount(1)
      const selectedTab = navigation.getByRole('tab', { selected: true })
      const unselectedTab = navigation.getByRole('tab', { selected: false }).first()
      // v1.13.3 下划线标签：选中项文字色与未选中不同、底边 3px 主色下划线；未选中下划线透明。
      const plainTabColor = await unselectedTab.evaluate((el) => getComputedStyle(el).color)
      await expect.poll(() => selectedTab.evaluate((el) => getComputedStyle(el).color)).not.toBe(plainTabColor)
      await expect(selectedTab).toHaveCSS('border-bottom-width', '3px')
      await expect(selectedTab).not.toHaveCSS('border-bottom-color', 'rgba(0, 0, 0, 0)')
      await expect(unselectedTab).toHaveCSS('border-bottom-color', 'rgba(0, 0, 0, 0)')
      expect(await contrastAgainstThemeBase(selectedTab)).toBeGreaterThanOrEqual(4.5)

      // 同帧核对导航在行情条与标题之间，并与正文左侧对齐。
      const layout = await navigation.evaluate((el) => {
        const nav = el.getBoundingClientRect()
        const ticker = document.querySelector('.mkt-bar')!.getBoundingClientRect()
        const heading = document.querySelector('.cockpit-page-head')!.getBoundingClientRect()
        return { leftGap: Math.abs(nav.left - ticker.left), afterTicker: nav.top >= ticker.bottom, beforeHeading: nav.bottom <= heading.top }
      })
      expect(layout).toEqual({ leftGap: 0, afterTicker: true, beforeHeading: true })
    }
    const today = page.getByTestId('today-focus')
    await expect(today).toContainText('今日预估')
    await expect(page.locator('.official-holding-summary')).toContainText('持有收益')
    await expect(page.locator('.official-holding-summary')).toHaveAttribute('title', /最新官方净值/)
    await page.locator('.returns-overview-line.is-official').waitFor()
    await capture(page, testInfo, `demo2-${theme}-summary`, true)
    // 去掉卡片辉光后，键盘焦点仍要明确可见；hover 不应移动卡片。
    const marketCard = page.locator('.sum-card-market').first()
    await marketCard.scrollIntoViewIfNeeded()
    const beforeHover = await marketCard.boundingBox()
    await marketCard.hover()
    expect(await marketCard.boundingBox()).toEqual(beforeHover)
    await page.keyboard.press('Tab')
    await marketCard.focus()
    await expect(marketCard).toBeFocused()
    await expect(marketCard).toHaveCSS('outline-width', '2px')
    await expect(marketCard).toHaveCSS('outline-style', 'solid')

    await page.getByRole('button', { name: '收益明细', exact: true }).click()
    const returnsDialog = page.getByRole('dialog', { name: '收益明细' })
    await returnsDialog.getByRole('button', { name: '月度收益', exact: true }).click()
    await expect(returnsDialog.getByTestId('earnings-year-total')).toContainText('合计（截至 05-26）')
    await capture(page, testInfo, `demo2-${theme}-calendar`)
    await returnsDialog.locator('.drawer-close').click()
    await gotoTab(page, testInfo, '持仓')
    // 排序生效后，触发按钮要有可辨识的选中底色，不能只靠文字变化。
    const sortButton = page.locator('.sortchip')
    const plainSortBackground = await sortButton.evaluate((el) => getComputedStyle(el).backgroundColor)
    await sortButton.click()
    await page.getByRole(isMobileProject(testInfo) ? 'dialog' : 'group', { name: '排序方式', exact: true }).getByRole('button', { name: '涨跌幅', exact: true }).click()
    await expect(sortButton).toHaveClass(/on/)
    await expect.poll(() => sortButton.evaluate((el) => getComputedStyle(el).backgroundColor)).not.toBe(plainSortBackground)
    await expect(sortButton).not.toHaveCSS('border-top-color', 'rgba(0, 0, 0, 0)')
    expect(await contrastAgainstThemeBase(sortButton)).toBeGreaterThanOrEqual(4.5)
    await sortButton.click()
    await page.getByRole(isMobileProject(testInfo) ? 'dialog' : 'group', { name: '排序方式', exact: true }).getByRole('button', { name: '默认', exact: true }).click()
    if (!isMobileProject(testInfo)) await page.getByLabel('列表视图').click()
    await expect(page.getByRole('button', { name: '收益明细', exact: true })).toHaveCount(0)
    await capture(page, testInfo, `demo2-${theme}-holding`)
    const row = isMobileProject(testInfo) ? page.locator('.mrow').first() : page.locator('.fund-row').first()
    await row.click()
    await expect(page.getByRole('dialog', { name: '基金估值详情' })).toBeVisible()
    await expect(page.locator('.drawer-hero')).toContainText('估值涨跌幅')
    await capture(page, testInfo, `demo2-${theme}-detail`)
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1)
  })
}

test('Demo2：20 只基金在窄屏保留比例、密度和可操作热区', async ({ page }, testInfo) => {
  test.skip(!isMobileProject(testInfo), '手机密度验收')
  await mockApi(page)
  const payload = structuredClone(dashboardPayload)
  const names = ['嘉实全球产业升级股票发起式(QDII)A', '易方达中证银行ETF联接(LOF)C', '南方中证机器人ETF发起联接A']
  payload.valuation.funds = Array.from({ length: 20 }, (_, i) => fund(String(100000 + i), names[i % 3], { est_rate: -3.78 }))
  payload.watchlist.funds = payload.valuation.funds.map((f) => ({
    ...dashboardPayload.watchlist.funds[0], code: f.code, name: f.name,
  }))
  payload.portfolio.positions = payload.valuation.funds.map((f, i) => position(f.code, f.name, {
    estimated_daily_pnl: i === 19 ? -1234567.89 : -197.75, estimated_daily_pnl_status: 'live_row',
    official_daily_pnl: null, pnl_rate: 13.6,
  }))
  await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
  for (const width of [320, 390]) {
    await page.setViewportSize({ width, height: 844 })
    await page.goto('/')
    const rows = page.locator('.cockpit-mrow')
    await expect(rows).toHaveCount(20)
    await expect(rows.first().locator('.mrow-rate')).toHaveText('估值 -3.78%')
    await expect(rows.first().locator('.mrow-holding')).toContainText('+13.60%')
    const bounds = await rows.evaluateAll((elements) => elements.map((el) => {
      const { top, bottom, height } = el.getBoundingClientRect()
      return { top, bottom, height }
    }))
    expect(Math.max(...bounds.map((rect) => rect.height))).toBeLessThanOrEqual(100)
    // 密度同时覆盖行间留白，避免单行合格而 20 只基金仍被额外间距撑长。
    expect(Math.max(...bounds.slice(1).map((rect, i) => rect.top - bounds[i].bottom))).toBeLessThanOrEqual(1)
    expect((await rows.first().locator('.mrow-estimate').boundingBox())!.height).toBeGreaterThanOrEqual(34)
    const overflow = await rows.evaluateAll((elements) => elements.some((el) => el.scrollWidth > el.clientWidth + 1))
    expect(overflow).toBe(false)
    expect(await rows.last().locator('.mrow-today').evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
    expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1)
    await capture(page, testInfo, `demo2-${width}-20-funds`)
    await page.locator('.mobilebar').getByLabel('更多').click()
    const settingsDialog = page.getByRole('dialog', { name: '更多 / 设置', exact: true })
    await expect(settingsDialog.locator('.settings-help')).toBeVisible()
    const settings = (await settingsDialog.boundingBox())!
    expect(settings.x).toBeGreaterThanOrEqual(0)
    expect(settings.x + settings.width).toBeLessThanOrEqual(width)
    await settingsDialog.locator('.drawer-close').click()
  }
})

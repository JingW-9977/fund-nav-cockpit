import { expect, test } from '@playwright/test'
import { contrastAgainstThemeBase } from './fixtures/contrast'
import { dashboardPayload, deriveDataStatus, deriveModelConfidence, mockApi, portfolioReturnsBootstrapPayload, portfolioReturnsPayload } from './fixtures/funds'
import { gotoTab, openReturnsDetails } from './fixtures/nav'
import { expectNoHorizontalOverflow } from './fixtures/overflow'
import { linuxOnly, mobileOnly } from './fixtures/project'
import { withLongNames, zeroHoldings } from './fixtures/scenarios'
import { expectMinTouchTarget } from './fixtures/touch'

// v1.6.11 P1:funds-ui.spec.ts 拆 — 移动端 6 个 test(action sheet / mrow /
// 设置 / 删除 confirm / 首屏可见性 / mrow snapshot)。

test.describe('Funds mobile', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('mobile compact 正常态保留实时刷新时分秒且不横向溢出', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    const healthy = structuredClone(dashboardPayload)
    for (const row of healthy.valuation.funds) {
      row.confidence = 'high'
      row.model_confidence = deriveModelConfidence(row)
    }
    for (const pos of healthy.portfolio.positions) {
      pos.estimated_daily_pnl_status = 'live_row'
      pos.official_daily_pnl_status = 'confirmed_today'
      pos.data_status = deriveDataStatus(pos.estimated_daily_pnl_status, pos.official_daily_pnl_status, pos.market_closed_today)
    }
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: healthy })
    })
    await page.goto('/')
    await expect(page.locator('.asset-compact-fresh')).toHaveText(/^实时 \d{2}:\d{2}:\d{2}$/)
    await expect(page.locator('.asset-compact-status')).toHaveCount(0)
    await expectNoHorizontalOverflow(page)
  })

  test('mobile:亮色主导航激活态使用高对比青色', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:亮色底栏前景色契约')
    await page.addInitScript(() => localStorage.setItem('fc-theme', 'light'))
    await page.goto('/')
    const activeNav = page.locator('.mobilebar-btn.on')
    await expect(activeNav).toHaveCSS('color', 'rgb(11, 107, 131)')
    expect(await contrastAgainstThemeBase(activeNav)).toBeGreaterThanOrEqual(4.5)
  })

  test('mobile: column settings hidden and mrow action sheet works', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    await page.locator('.mobilebar').getByLabel('更多').click()   // v1.9.4 M5:底栏「设置」改「更多」
    await expect(page.getByText('设置').first()).toBeVisible()
    await expect(page.getByRole('button', { name: /显示列/ })).toHaveCount(0)
    // v1.9.4 M2:设置面底部「关闭」footer 已删(与右上 × 重复),改点 dialog 内 ×
    await page.getByRole('dialog', { name: '设置' }).locator('.drawer-close').click()

    await page.locator('.mrow-more').first().click()
    // v1.6.12 P2:RowActionSheet 去 emoji 前缀
    const actionHead = page.locator('.sortsheet .sortsheet-head')
    await expect(actionHead).toHaveCSS('display', 'block')
    await expect(actionHead).toHaveCSS('padding', '12px 12px 8px')
    await expect(page.getByRole('button', { name: /^买入/ })).toBeVisible()
    await expect(page.getByRole('button', { name: /^卖出/ })).toBeEnabled()
    await expect(page.getByRole('button', { name: /^详情/ })).toBeVisible()
    await expect(page.getByRole('button', { name: /^删除$/ })).toHaveClass(/sortsheet-row-danger/)
    // v1.6.25:去掉成功路径的无条件 page.screenshot() —— playwright.config 已设 screenshot:'only-on-failure',
    // 失败自动留全页截图;成功只留测试结果,不再每次写盘堆 test-results/。断言才是本 test 的本体。
  })

  test('mobile settings sheet does NOT contain 显示列 entry', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    await page.locator('.mobilebar').getByLabel('更多').click()   // v1.9.4 M5
    // 移动端列控制不生效 → 入口必须不存在
    await expect(page.getByRole('button', { name: /显示列/ })).toHaveCount(0)
    // 但其他设置项(脱敏/收益显示)仍可见(v1.6.45:「自动刷新」档位已删,间隔自动定)
    await expect(page.getByText(/金额脱敏|脱敏/).first()).toBeVisible()
  })

  test('mobile mrow delete shows confirm modal before deletion', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    // 点首行 "…" → action sheet → 删除
    await page.locator('.mrow-more').first().click()
    await page.getByRole('button', { name: /^删除$/ }).click()
    // v1.6.4:删除前必须有 confirm Modal,不能直删
    await expect(page.getByRole('button', { name: /确认删除/ })).toBeVisible()
    await expect(page.getByText(/不可撤销/)).toBeVisible()
    // 点取消应关闭 Modal,不调 DELETE API
    await page.getByRole('button', { name: '取消' }).click()
    await expect(page.getByRole('button', { name: /确认删除/ })).toHaveCount(0)
  })

  test('mobile:未持仓行菜单给「录入持仓」,不放灰掉的卖出', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    // 覆盖 dashboard payload:加一个非持仓基金(只在 funds[]/watchlist[],不在 positions[])
    // v1.6.27:非持仓 override 抽到 scenarios.zeroHoldings()(复刻 300033 新基金未持仓 valuation+watchlist 两处)。
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: zeroHoldings() })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    // v1.8.3:移动端默认「持仓」tab,未持仓基金被过滤 → 切「自选」(非持仓关注)才看得到该新基金行
    //   (「全部」已不再占导航 tab;此处只需一条非持仓行,自选即覆盖)
    // v1.9.40 UI-RESP:手机系统 tab 只在底栏,切 tab 统一走 gotoTab
    await gotoTab(page, testInfo, '自选')
    // 点新基金对应 mrow 的 "…"
    const nonHeldRow = page.locator('.mrow').filter({ hasText: '新基金未持仓' })
    await expect(nonHeldRow).toHaveCount(1)
    await nonHeldRow.locator('.mrow-more').click()
    // 没有可卖份额:不放灰掉的「卖出 · 未持仓」,换成「录入持仓」;买入仍可点
    await expect(page.getByRole('button', { name: /^卖出/ })).toHaveCount(0)
    await expect(page.getByRole('button', { name: /^买入/ })).toBeEnabled()
    await page.getByRole('button', { name: '录入持仓' }).click()
    // 持仓表单默认按持有金额录入(用户手里最常见的两个数)
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('录入持仓 · 新基金未持仓')
    await expect(modal.getByLabel('持有金额(元)')).toBeVisible()
    await expect(modal.getByLabel('持有收益(元)')).toBeVisible()
  })

  test('移动端首页缩小收益图，完整分析交互在收益明细', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.setViewportSize({ width: 390, height: 844 })
    await page.route('**/api/portfolio/returns**', async (route) => {
      const requestUrl = new URL(route.request().url())
      if (requestUrl.pathname === '/api/portfolio/returns/cache-token') {
        await route.fallback()
        return
      }
      const makeLargePayload = (scope: 'all' | 'a_share' | 'overseas', period: 'days' | 'ytd' | 'holding', days: number | null) => {
        const next = structuredClone(portfolioReturnsPayload)
        next.points = next.points.map((point, index) => index === 0 ? point : {
          ...point,
          daily_pnl: 123_456.78,
          cumulative_pnl: 1_234_567.89,
        })
        if (next.preview) {
          next.preview.daily_pnl = -123_456.78
          next.preview.cumulative_pnl = 1_234_567.89
        }
        next.comparison_domain.cumulative_pnl = { min: -150_000, max: 1_300_000 }
        return {
          ...next,
          scope,
          range: { ...next.range, period, days },
        }
      }
      if (requestUrl.pathname === '/api/portfolio/returns/bootstrap') {
        await route.fulfill({ json: portfolioReturnsBootstrapPayload((next) => {
          next.points = next.points.map((point, index) => index === 0 ? point : {
            ...point,
            daily_pnl: 123_456.78,
            cumulative_pnl: 1_234_567.89,
          })
          if (next.preview) {
            next.preview.daily_pnl = -123_456.78
            next.preview.cumulative_pnl = 1_234_567.89
          }
          next.comparison_domain.cumulative_pnl = { min: -150_000, max: 1_300_000 }
          return next
        }) })
        return
      }
      const period = requestUrl.searchParams.get('period') as 'days' | 'ytd' | 'holding' ?? 'days'
      const days = period === 'days' ? Number(requestUrl.searchParams.get('days') ?? 30) : null
      await route.fulfill({ json: makeLargePayload(
        (requestUrl.searchParams.get('scope') as 'all' | 'a_share' | 'overseas' | null) ?? 'all', period, days,
      ) })
    })
    await page.goto('/')
    await page.locator('.mobilebar').getByRole('button', { name: '汇总' }).click()
    const overview = page.getByTestId('portfolio-returns-chart')
    await expect(overview).toBeVisible()
    // 官方线段可能是水平线(包围盒高 0，Playwright 判为不可见)，只等挂载。
    await overview.locator('.returns-overview-line.is-official').first().waitFor({ state: 'attached' })
    // v1.13.3:总资产与持有收益并排、迷你图加纵横轴，手机卡高上限 330px，绘图区 92px。
    expect((await page.locator('.asset-bar-full').boundingBox())?.height).toBeLessThanOrEqual(330)
    expect((await overview.locator('.returns-overview-plot svg').boundingBox())?.height).toBe(92)
    await expect(overview).toContainText('总资产')
    await expect(overview).toContainText('近30日收益')
    await expect(overview).toContainText('含预估')
    await expect(overview.getByRole('button', { name: '收益率' })).toHaveCount(0)
    await expect(overview.getByRole('button', { name: '月度收益' })).toHaveCount(0)
    await expect(overview.getByRole('button', { name: /数据说明/ })).toHaveCount(0)
    const overviewDates = overview.locator('.returns-overview-dates span')
    // v1.13.3:手机横轴首尾必出，中间按等距补到最多 4 个日期。
    expect(await overviewDates.count()).toBeGreaterThanOrEqual(2)
    expect(await overviewDates.count()).toBeLessThanOrEqual(4)
    await expect(overviewDates.first()).toHaveCSS('font-size', '11px')
    await expect(overviewDates.first()).toHaveCSS('color', 'rgb(154, 166, 186)')
    await expectMinTouchTarget(overview.getByRole('button', { name: '收益明细' }), { h: 34, label: '收益明细' })

    const chart = await openReturnsDetails(page, testInfo)
    const detailSheetBox = await page.locator('.modal.returns-detail-dialog').boundingBox()
    expect(detailSheetBox).not.toBeNull()
    expect(detailSheetBox!.x).toBe(0)
    expect(detailSheetBox!.width).toBe(390)
    const ranges = chart.getByLabel('收益图时间范围')
    const rangeOverflow = await ranges.evaluate((element) => element.scrollWidth - element.clientWidth)
    expect(rangeOverflow).toBeLessThanOrEqual(1)
    await expect(chart.getByRole('button', { name: '收益率' })).toHaveAttribute('aria-pressed', 'true')
    const plot = chart.locator('.returns-plot-wrap svg')
    const height = await plot.evaluate((element) => element.getBoundingClientRect().height)
    expect(height).toBeGreaterThanOrEqual(135)
    expect(height).toBeLessThanOrEqual(145)
    const footer = chart.locator('.returns-footer')
    // 明细面板可滚动，多个 locator.boundingBox() 会各自 scrollIntoView，得到不同滚动帧的坐标。
    // 在浏览器同一帧一次性量四层，才能验证真实 DOM 视觉顺序。
    const layout = await chart.evaluate((element) => {
      const rect = (selector: string) => {
        const box = element.querySelector(selector)?.getBoundingClientRect()
        return box ? { y: box.y, height: box.height } : null
      }
      return {
        primary: rect('.returns-control-primary'),
        period: rect('.returns-control-period'),
        plot: rect('.returns-plot-wrap svg'),
        footer: rect('.returns-footer'),
      }
    })
    expect(layout.primary).not.toBeNull()
    expect(layout.period).not.toBeNull()
    expect(layout.plot).not.toBeNull()
    expect(layout.footer).not.toBeNull()
    expect(layout.period!.y).toBeGreaterThan(layout.primary!.y + layout.primary!.height)
    expect(layout.plot!.y).toBeGreaterThan(layout.period!.y + layout.period!.height)
    expect(layout.footer!.y).toBeGreaterThan(layout.plot!.y + layout.plot!.height)
    await expect(footer.locator(':scope > button')).toHaveCount(1)
    const xLabels = chart.locator('.returns-x-label')
    await expect(xLabels).toHaveCount(3)
    await expect(xLabels.first()).toHaveCSS('font-size', '11px')
    await expect(xLabels.first()).toHaveCSS('color', 'rgb(154, 166, 186)')
    await expect(chart.locator('.returns-axis-label').first()).toBeVisible()
    const box = await plot.boundingBox()
    expect(box).not.toBeNull()
    const [firstDateBox, lastDateBox] = await Promise.all([xLabels.first().boundingBox(), xLabels.last().boundingBox()])
    expect(firstDateBox).not.toBeNull()
    expect(lastDateBox).not.toBeNull()
    expect(firstDateBox!.x).toBeGreaterThanOrEqual(box!.x)
    expect(lastDateBox!.x + lastDateBox!.width).toBeLessThanOrEqual(box!.x + box!.width)
    const tooltip = chart.locator('.returns-tooltip')
    for (const ratio of [0.02, 0.25, 0.5, 0.75, 0.98]) {
      await plot.tap({ position: { x: Math.max(1, Math.min(box!.width - 1, box!.width * ratio)), y: Math.min(80, box!.height - 2) } })
      await expect(tooltip).toContainText(/当日收益率|预估增量收益率/)
      const tooltipBox = await tooltip.boundingBox()
      expect(tooltipBox).not.toBeNull()
      expect(tooltipBox!.x).toBeGreaterThanOrEqual(0)
      expect(tooltipBox!.x + tooltipBox!.width).toBeLessThanOrEqual(390)
      const dateBox = await xLabels.first().boundingBox()
      expect(dateBox).not.toBeNull()
      expect(tooltipBox!.y + tooltipBox!.height).toBeLessThanOrEqual(dateBox!.y)
    }
    await page.setViewportSize({ width: 320, height: 800 })
    const narrowPlotBox = await plot.boundingBox()
    expect(narrowPlotBox).not.toBeNull()
    for (const ratio of [0.02, 0.5, 0.98]) {
      await plot.tap({ position: { x: Math.max(1, Math.min(narrowPlotBox!.width - 1, narrowPlotBox!.width * ratio)), y: 70 } })
      const tooltipBox = await tooltip.boundingBox()
      expect(tooltipBox).not.toBeNull()
      expect(tooltipBox!.x).toBeGreaterThanOrEqual(0)
      expect(tooltipBox!.x + tooltipBox!.width).toBeLessThanOrEqual(320)
      const dateBox = await xLabels.first().boundingBox()
      expect(dateBox).not.toBeNull()
      expect(tooltipBox!.y + tooltipBox!.height).toBeLessThanOrEqual(dateBox!.y)
    }
    const minTouchHeight = await chart.locator('.returns-controls button, .returns-footer button').evaluateAll((elements) => (
      Math.min(...elements.map((element) => element.getBoundingClientRect().height))
    ))
    expect(minTouchHeight).toBeGreaterThanOrEqual(34)
    await chart.getByRole('button', { name: '收益金额' }).click()
    await expect(chart.getByRole('button', { name: '收益金额' })).toHaveAttribute('aria-pressed', 'true')
    await chart.getByRole('button', { name: '90日' }).click()
    await expect(chart.getByRole('button', { name: '90日' })).toHaveAttribute('aria-pressed', 'true')
    await chart.getByRole('button', { name: '海外' }).click()
    await expect(chart.getByRole('button', { name: '海外' })).toHaveAttribute('aria-pressed', 'true')
    await expect(chart.getByRole('button', { name: /展开详情|收起详情/ })).toHaveCount(0)
    const finalPlotBox = await plot.boundingBox()
    expect(finalPlotBox).not.toBeNull()
    await plot.tap({ position: { x: finalPlotBox!.width / 2, y: Math.min(70, finalPlotBox!.height - 2) } })
    await expect(tooltip).toBeVisible()
    const clippedMetric = await tooltip.locator('dd').evaluateAll((elements) => elements.some((element) => (
      element.scrollWidth > element.clientWidth + 1
    )))
    expect(clippedMetric).toBe(false)
    await expect(tooltip).toContainText('+1,234,567.89')
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await expect(page.getByTestId('asset-spark')).toHaveCount(0)
  })

  test('移动端部分市场收益失败仍显示可点击重试入口', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.setViewportSize({ width: 320, height: 800 })
    let aShareCalls = 0
    await page.route('**/api/portfolio/returns**', async (route) => {
      const requestUrl = new URL(route.request().url())
      if (requestUrl.pathname === '/api/portfolio/returns/cache-token') {
        await route.fallback()
        return
      }
      if (requestUrl.pathname === '/api/portfolio/returns/bootstrap') {
        await route.fulfill({ status: 500, json: { detail: '测试收益全集故障' } })
        return
      }
      const scope = requestUrl.searchParams.get('scope')
      if (scope === 'a_share') {
        aShareCalls += 1
        await route.fulfill({ status: 500, json: { detail: '测试市场收益故障' } })
        return
      }
      await route.fallback()
    })
    await page.goto('/')
    await page.locator('.mobilebar').getByRole('button', { name: '汇总' }).click()

    const chart = await openReturnsDetails(page, testInfo)
    const retry = chart.getByRole('button', { name: /收益曲线更新失败，重试收益/ })
    await expect(retry).toBeVisible()
    expect(aShareCalls).toBeGreaterThan(0)
    await expectMinTouchTarget(retry, { h: 34, label: '重试收益' })
    const footer = chart.locator('.returns-footer')
    const plot = chart.locator('.returns-plot-wrap')
    const [footerBox, plotBox] = await Promise.all([footer.boundingBox(), plot.boundingBox()])
    expect(footerBox).not.toBeNull()
    expect(plotBox).not.toBeNull()
    expect(footerBox!.y).toBeGreaterThan(plotBox!.y + plotBox!.height)
    const retryBox = await retry.boundingBox()
    expect(retryBox).not.toBeNull()
    expect(Math.abs(retryBox!.width - footerBox!.width)).toBeLessThanOrEqual(2)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  })

  test('移动端概览刷新失败显示不遮挡曲线的可触控重试入口', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.setViewportSize({ width: 320, height: 800 })
    const largeDashboard = structuredClone(dashboardPayload)
    largeDashboard.portfolio.summary.total_market = 333_605.78
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: largeDashboard })
    })
    let failNextOverview = false
    let holdNextOverview = false
    let releaseOverviewRetry: (() => void) | undefined
    await page.route('**/api/portfolio/returns**', async (route) => {
      const requestUrl = new URL(route.request().url())
      const isOverview = requestUrl.searchParams.get('scope') === 'all'
        && requestUrl.searchParams.get('period') === 'days'
        && requestUrl.searchParams.get('days') === '30'
      if (isOverview && failNextOverview) {
        failNextOverview = false
        await route.fulfill({ status: 500, json: { detail: '测试概览刷新故障' } })
        return
      }
      if (isOverview && holdNextOverview) {
        holdNextOverview = false
        await new Promise<void>((resolve) => { releaseOverviewRetry = resolve })
      }
      await route.fallback()
    })
    await page.goto('/')
    await page.locator('.mobilebar').getByRole('button', { name: '汇总' }).click()

    const overview = page.getByTestId('portfolio-returns-chart')
    await overview.locator('.returns-overview-line.is-official').waitFor()
    failNextOverview = true
    await page.locator('.app-header .fc-refresh').click()

    const retry = overview.locator('.returns-overview-retry')
    await expect(overview.getByRole('button', { name: '收益概览更新失败 · 重试' })).toBeVisible()
    await expectMinTouchTarget(retry, { h: 34, label: '收益概览重试' })
    await expect(overview.locator('.returns-live-status')).toHaveText('收益概览更新失败，可重试')
    await expect(overview.locator('.returns-overview-total strong')).toHaveText('333,605.78')
    const [totalBox, retryBox, plotBox] = await Promise.all([
      overview.locator('.returns-overview-total strong').boundingBox(),
      retry.boundingBox(),
      overview.locator('.returns-overview-plot').boundingBox(),
    ])
    expect(totalBox).not.toBeNull()
    expect(retryBox).not.toBeNull()
    expect(plotBox).not.toBeNull()
    expect(totalBox!.x + totalBox!.width).toBeLessThanOrEqual(retryBox!.x + 0.5)
    expect(await overview.locator('.returns-overview-total strong').evaluate(
      (element) => element.scrollWidth <= element.clientWidth,
    )).toBe(true)
    expect(retryBox!.y + retryBox!.height).toBeLessThanOrEqual(plotBox!.y + 0.5)
    // v1.13.3:320px 下近30日与含预估的收益率、金额各自换到标签下一行，卡高上限 370px。
    expect((await page.locator('.asset-bar-full').boundingBox())?.height).toBeLessThanOrEqual(370)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)

    holdNextOverview = true
    await retry.click()
    await expect(retry).toBeDisabled()
    await expect(retry).toHaveAttribute('aria-busy', 'true')
    await expect(overview.locator('.returns-live-status')).toHaveText('收益概览更新中')
    await expect.poll(() => Boolean(releaseOverviewRetry)).toBe(true)
    releaseOverviewRetry?.()
    await expect(retry).toHaveCount(0)
    await expect(overview.locator('.returns-live-status')).toHaveText('收益概览已更新')
    await expect(overview.getByRole('button', { name: '收益明细' })).toBeFocused()
  })

  test('mobile: first mrow snapshot', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
     
    // 非 linux 平台 Playwright 会去找不存在的 *-win32.png 报「基线缺失」→ 限定 linux 才跑,跨平台不再误红。
    linuxOnly('像素快照基线仅 linux/WSL 维护')
    // v1.6.46:estStampShort 同日只显时分/跨日只显日期 —— 固定时钟到 fixture est_time
    // (2026-05-27 14:30)的同日,快照恒走「盘中 HH:MM」常态分支,不随跑测当天日期漂移。
    // codex fold:同日判定已改北京时间口径 → 改用显式 +08:00 时刻(绝对时间点),
    // 北京日恒为 05-27,与宿主时区彻底无关。
    await page.clock.setFixedTime(new Date('2026-05-27T20:00:00+08:00'))
    await page.goto('/')
    // v1.8.3:移动默认「持仓」即全部持仓基金列表(「全部」已无导航 tab / 卡);快照只验首条 mrow 渲染。
    const mrow = page.locator('.mrow').first()
    await mrow.waitFor()
    await expect(mrow).toHaveScreenshot('mobile-mrow.png', { maxDiffPixelRatio: 0.05 })
  })

  test('mobile: mrow 行高 ≤92px(v1.6.46 行密度验收固化)', async ({ page }, testInfo) => {
    // v1.6.46:单行 ~111px 压到 ≤92px(padding/行距/⋯ 34px/区间移抽屉)。
    // 全部行都查 —— 多标签行(确认+误差+QDII)wrap 撑高也会被这里抓住。
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    // v1.8.3:移动默认「持仓」即全部持仓基金列表(「全部」已无导航 tab / 卡)
    const rows = page.locator('.mrow')
    await rows.first().waitFor()
    const count = await rows.count()
    expect(count, '列表应至少渲染 1 条 mrow').toBeGreaterThan(0)
    for (let i = 0; i < count; i++) {
      const box = await rows.nth(i).boundingBox()
      expect(box, `.mrow[${i}] 应可见(有 boundingBox)`).not.toBeNull()
      expect(box!.height, `.mrow[${i}] 行高 ${box!.height}px 超过 92px 密度线`).toBeLessThanOrEqual(92)
    }
    // codex fold(P2):⋯ 横向也锁住 —— 原 padding 0 8px + 20px 字形把宽撑到 38px,
    // 去 padding 后由 min-width 定准 34;留 1px 取整余量。下限由 touch-targets.spec 守。
    const more = await rows.first().locator('.mrow-more').boundingBox()
    expect(more, '.mrow-more 应可见').not.toBeNull()
    expect(more!.width, `⋯ 宽 ${more!.width}px 应为 34(横向密度)`).toBeLessThanOrEqual(35)
  })

  test('mobile: 当日收益列点按 / 悬停不出现描边框(整行可点)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    const estimate = page.locator('.mrow .mrow-estimate.tag-btn').first()
    await estimate.waitFor()
    await estimate.hover()
    await expect(estimate).toHaveCSS('outline-style', 'none')
  })

  test('mobile: 新用户默认「持仓」tab(v1.6.21 持仓优先)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    // 无 fc-tab 存储偏好 + 移动视口(Pixel 5)→ 默认激活「持仓」而非「全部」
    // v1.9.40 UI-RESP:手机系统 tab 已收进底栏,激活态断在 .mobilebar-btn.on
    await expect(page.locator('.mobilebar-btn.on')).toHaveText('持仓')
  })

  test('mobile: first mrow visible in initial viewport (no scroll)', async ({ page }, testInfo) => {
    // v1.6.6:首屏可见性硬断言 —— mrow snapshot 会自动滚到元素,等价不到"首屏可见"。
    // 当资产区/工具区/筛选区累积变高,第一条 mrow 被挤到 viewport 之外时,
    // snapshot 还能过(滚动后截图),但用户上来要先滚一屏才看到第一只基金 → 体验回归。
    // 本断言:不滚动,第一条 mrow 的 bottom (y + height) 必须 ≤ window.innerHeight。
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    const mrow = page.locator('.mrow').first()
    await mrow.waitFor()
    const box = await mrow.boundingBox()
    expect(box, '.mrow 应可见(有 boundingBox)').not.toBeNull()
    const vh = await page.evaluate(() => window.innerHeight)
    expect(
      box!.y + box!.height,
      `首屏第一条 mrow 必须完整可见(y+h=${box!.y + box!.height}, vh=${vh}) — 资产/工具/筛选区变高会触发回归`,
    ).toBeLessThanOrEqual(vh)
  })

  test('mobile: 汇总页今日动向长基金名不致横向溢出(v1.6.22 回归)', async ({ page }, testInfo) => {
    await page.clock.setFixedTime(new Date('2026-05-27T14:30:00+08:00'))
    // v1.6.22:「今日动向」原两列 1fr 1fr,窄屏放长基金名横向溢出(实测 215px)——
    // grid/flex 子项 min-width:auto 不收缩,ellipsis 失效顶破网格。修复 = 移动单列 + min-width:0。
    mobileOnly(testInfo, 'mobile-only')
    // beforeEach 已 mockApi;再注册更具体的 /api/dashboard route(Playwright 后注册者优先)注入长基金名,
    // 让 .today-movers 复现溢出场景(短名两列也塞得下,测不出回归)。
    // v1.6.27:长名 override 抽到 scenarios.withLongNames()(复刻原 270042/161725 by-code 改名),收敛重复。
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: withLongNames() })
    })
    await page.goto('/')
    // 移动默认「持仓」tab → 切「汇总」让 TodayMovers 渲染(v1.9.4 M5:底栏/vtabs 同名,限定底栏)
    await page.locator('.mobilebar').getByRole('button', { name: '汇总', exact: true }).click()
    await expect(page.locator('.today-movers')).toBeVisible()
    await expect(page.locator('.tm-name').first()).toContainText('广发纳斯达克')  // 确认长名 fixture 生效
    // v1.6.25:文档级溢出断言抽到 fixtures/overflow.ts(走 scrollingElement 规避 ticker 误报),
    // 与 mobile-overflow.spec.ts 共用一处实现。
    await expectNoHorizontalOverflow(page, '汇总页')
  })
})

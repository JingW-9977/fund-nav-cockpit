import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi, portfolioReturnsBootstrapPayload, portfolioReturnsPayload } from './fixtures/funds'
import { contrastAgainstThemeBase } from './fixtures/contrast'
import { backToHolding, fundListScope, gotoSummary, gotoTab, isMobileProject, openReturnsDetails, useUnambiguousList } from './fixtures/nav'
import { expectNoHorizontalOverflow } from './fixtures/overflow'
import { desktopOnly, linuxOnly, mobileOnly } from './fixtures/project'

// v1.6.11 P1:funds-ui.spec.ts 1112 行拆 5,本文件聚焦 SummaryBar / asset-bar /
// 收益质量筛选精确定位(原 affordances + interactions + visual regression 中跟
// "汇总区"相关的 test 集中收口)。

test.describe('Funds summary affordances', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('持有收益半分边界在首页和市场合计逐分对齐', async ({ page }, info) => {
    const payload = structuredClone(dashboardPayload)
    const amounts = ['-0.01', '0.01', '0.01']
    payload.portfolio.positions.forEach((position, i) => {
      const sign = i === 0 ? -1 : 1
      Object.assign(position, {
        shares: '50', total_cost: '51.50', nav: i === 0 ? '1.0299' : '1.0301',
        pnl_rate: sign * (0.5 / 51.5), holding_pnl_amount: amounts[i],
      })
    })
    Object.assign(payload.portfolio.summary, {
      total_cost: '154.50', total_rate: 0.5 / 154.5, holding_pnl_amount: '0.01',
    })
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
    await page.addInitScript(() => localStorage.setItem('fc-profit', 'amt'))
    await page.goto('/')
    await useUnambiguousList(page, info)
    const list = fundListScope(page, info)
    await expect(list.getByText('-0.01', { exact: true })).toBeVisible()
    await expect(list.getByText('+0.01', { exact: true })).toHaveCount(2)
    if (!isMobileProject(info)) {
      await page.getByLabel('列表视图').click()
      const table = page.locator('.fund-table')
      await expect(table.getByText('-0.01', { exact: true })).toBeVisible()
      await expect(table.getByText('0.01', { exact: true })).toHaveCount(2)
    }
    await gotoSummary(page, info)
    await expect(page.locator('.official-holding-value > strong')).toHaveText('+0.01')
    const market = (name: string) => page.locator('.sum-card-market').filter({ hasText: name })
      .locator('.sum-cell').filter({ hasText: '持有收益' })
    await expect(market('A股')).toContainText('+0.02')
    await expect(market('海外')).toContainText('-0.01')
  })

  test('同日历史和预估都能点选，键盘移出图表后收起读数', async ({ page }, info) => {
    await page.addInitScript(() => localStorage.setItem('fc-mask', '1'))
    const sameDay = (p: typeof portfolioReturnsPayload) => {
      p.preview = { ...p.preview, date: p.as_of, base_date: p.as_of, cumulative_return: -0.4 }
      return p
    }
    await page.route('**/api/portfolio/returns/bootstrap', (route) => route.fulfill({
      json: portfolioReturnsBootstrapPayload(sameDay),
    }))
    await page.route('**/api/portfolio/returns?*', (route) => route.fulfill({
      json: sameDay(structuredClone(portfolioReturnsPayload)),
    }))
    await page.goto('/')
    const chart = await openReturnsDetails(page, info)
    const plot = chart.getByRole('img')
    const preview = chart.locator('.returns-line.is-preview')
    await expect(chart.locator('.returns-preview-dot')).toBeVisible()
    const tooltip = chart.locator('.returns-tooltip')
    // 在同一横坐标先点起点、再点预估端点，分别读取历史金额与预估增量。
    for (const [endpoint, label] of [['1', '当日收益金额'], ['2', '曲线预估增量']]) {
      const pos = await preview.evaluate((line, suffix) => {
        const svg = line.closest('svg')!
        const r = svg.getBoundingClientRect(), v = svg.viewBox.baseVal
        return { x: r.width * Number(line.getAttribute('x' + suffix)) / v.width,
          y: r.height * Number(line.getAttribute('y' + suffix)) / v.height }
      }, endpoint)
      if (isMobileProject(info)) await plot.tap({ position: pos })
      else await plot.click({ position: pos })
      await expect(tooltip.locator('dt', { hasText: label })).toBeVisible()
      await expect(tooltip.locator('dt', { hasText: label }).locator('+ dd')).toHaveText('••••')
    }
    await plot.press('ArrowLeft')
    await expect(tooltip.locator('dt', { hasText: '当日收益金额' })).toBeVisible()
    await plot.press('Tab')
    await expect(tooltip).toHaveCount(0)
  })

  for (const [label, domain, ticks] of [
    ['负收益接近零上界', { min: -11.63, max: 0 }, [-10, -5, 0]],
    ['正收益接近零下界', { min: 0, max: 11.63 }, [0, 5, 10]],
    ['原来只有两个刻度', { min: 0, max: 8.2 }, [0, 2, 4, 6, 8]],
    ['金额跨过正负一万', { min: -120, max: 90 }, [-100, -50, 0, 50, 100]],
    ['零点居中', { min: -6, max: 6 }, [-5, 0, 5]],
    ['小幅负收益到正收益', { min: -0.5, max: 3.2 }, [0, 1, 2, 3]],
  ] as const) {
    test(`收益明细纵轴刻度不重叠：${label}`, async ({ page }, testInfo) => {
      const mobile = testInfo.project.name === 'mobile-chrome'
      await page.setViewportSize({ width: mobile ? 320 : 1280, height: 800 })
      await page.route('**/api/portfolio/returns/bootstrap', async (route) => {
        await route.fulfill({ json: portfolioReturnsBootstrapPayload((payload) => ({
          ...payload,
          points: payload.points.map((point, index) => {
            const value = index === 0 ? 0 : index === 1 ? domain.min : domain.max
            return { ...point, cumulative_return: value, cumulative_pnl: value * 100 }
          }),
          preview: { ...payload.preview, missing_count: 0,
            cumulative_return: Math.max(domain.min, Math.min(domain.max, payload.preview.cumulative_return)),
            cumulative_pnl: Math.max(domain.min * 100, Math.min(domain.max * 100, payload.preview.cumulative_pnl)),
          },
          comparison_domain: {
            cumulative_return: domain,
            cumulative_pnl: { min: domain.min * 100, max: domain.max * 100 },
          },
        })) })
      })
      await page.goto('/')
      const details = await openReturnsDetails(page, testInfo)
      const increment = details.locator('.returns-kpi > span').filter({ hasText: '曲线预估增量' })
      await expect(increment).toHaveText('曲线预估增量 计入 2 只')
      for (const mode of ['收益率', '收益金额']) {
        await details.getByRole('button', { name: mode, exact: true }).click()
        const labels = details.locator('.returns-axis-label:visible')
        const moneyLabels = label === '金额跨过正负一万' ? ['-1.0万', '-0.5万', '0', '0.5万', '1.0万']
          : ticks.map((value) => (value * 100).toLocaleString('zh-CN'))
        await expect(labels).toHaveText(mode === '收益率' ? ticks.map((value) => `${value}%`) : moneyLabels)
        await details.getByRole('img').focus()
        const fill = await details.locator('.returns-plot-wrap svg').evaluate((svg) => {
          const ys = Array.from(svg.querySelectorAll('.returns-line'), (line) =>
            ['y1', 'y2'].map((key) => Number(line.getAttribute(key)))).flat()
          const crosshair = svg.querySelector('.returns-crosshair')!
          const top = Number(crosshair.getAttribute('y1')), bottom = Number(crosshair.getAttribute('y2'))
          return { top, bottom, min: Math.min(...ys), max: Math.max(...ys) }
        })
        expect(fill.min).toBeGreaterThanOrEqual(fill.top - 0.001)
        expect(fill.max).toBeLessThanOrEqual(fill.bottom + 0.001)
        expect((fill.max - fill.min) / (fill.bottom - fill.top)).toBeGreaterThan(0.9)
        const boxes = await labels.evaluateAll((elements) => elements.map((element) => {
          const rect = element.getBoundingClientRect()
          return { top: rect.top, bottom: rect.bottom }
        }).sort((a, b) => a.top - b.top))
        for (let i = 1; i < boxes.length; i += 1) {
          expect(boxes[i].top).toBeGreaterThanOrEqual(boxes[i - 1].bottom)
        }
      }
    })
  }

  test('汇总页首载显示骨架,不再在 dashboard 返回前留空白画布', async ({ page }, testInfo) => {
    let releaseDashboard: (() => void) | undefined
    const dashboardGate = new Promise<void>((resolve) => { releaseDashboard = resolve })
    await page.route('**/api/dashboard', async (route) => {
      await dashboardGate
      await route.fulfill({ json: dashboardPayload })
    })

    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    const loadingSummary = page.getByRole('status', { name: '正在加载汇总' })
    try {
      await expect(loadingSummary).toBeVisible()
      await expect(loadingSummary.locator('.asset-bar')).toBeVisible()
      await expect(loadingSummary.locator('.summary-skel-card')).toHaveCount(2)
      const [topBox, metricsBox, plotBox] = await Promise.all([
        loadingSummary.locator('.summary-skel-top').boundingBox(),
        loadingSummary.locator('.summary-skel-overview-metrics').boundingBox(),
        loadingSummary.locator('.summary-skel-plot').boundingBox(),
      ])
      expect(topBox).not.toBeNull()
      expect(metricsBox).not.toBeNull()
      expect(plotBox).not.toBeNull()
      expect(metricsBox!.y).toBeGreaterThan(topBox!.y)
      expect(plotBox!.y).toBeGreaterThan(metricsBox!.y + metricsBox!.height)
    } finally {
      releaseDashboard?.()
    }
    await expect(page.locator('.returns-overview-total strong')).toBeVisible()
    await expect(loadingSummary).toHaveCount(0)
  })

  test('汇总页 dashboard 失败显示原因与重试,重试成功后恢复资产卡', async ({ page }, testInfo) => {
    let allowSuccess = false
    let failedCalls = 0
    let successCalls = 0
    await page.route('**/api/dashboard', async (route) => {
      if (!allowSuccess) {
        failedCalls += 1
        await route.fulfill({ status: 500, json: { detail: '测试故障' } })
        return
      }
      successCalls += 1
      await route.fulfill({ json: dashboardPayload })
    })

    await page.goto('/')
    await expect(page.getByText('加载失败', { exact: true })).toBeVisible()
    await gotoTab(page, testInfo, '汇总')
    const failed = page.locator('.empty-state').filter({ hasText: '加载失败' })
    await expect(failed).toContainText('测试故障')
    allowSuccess = true
    await failed.getByRole('button', { name: '重试', exact: true }).click()
    await expect(page.locator('.returns-overview-total strong')).toBeVisible()
    await expect(failed).toHaveCount(0)
    expect(failedCalls).toBeGreaterThanOrEqual(1)
    expect(successCalls).toBe(1)
  })

  test('desktop:持仓与自选只显示精简资产摘要，完整收益图仅留在汇总页', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    await page.goto('/')
    await gotoSummary(page, testInfo)
    await expect(page.getByTestId('portfolio-returns-chart')).toBeVisible()

    await page.getByRole('tab', { name: '持仓', exact: true }).click()
    await expect(page.locator('.asset-bar-compact')).toBeVisible()
    await expect(page.getByTestId('portfolio-returns-chart')).toHaveCount(0)

    await page.getByRole('tab', { name: '自选', exact: true }).click()
    await expect(page.locator('.asset-bar-compact')).toBeVisible()
    await expect(page.getByTestId('portfolio-returns-chart')).toHaveCount(0)

    await page.getByRole('tab', { name: '汇总', exact: true }).click()
    await expect(page.getByTestId('portfolio-returns-chart')).toBeVisible()
  })

  test('desktop: refresh time, column reset and essential lock', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    await page.goto('/')
    await gotoSummary(page, testInfo)
    const details = await openReturnsDetails(page, testInfo)
    await details.getByRole('button', { name: /数据说明/ }).click()
    await expect(page.locator('.returns-data-status .asset-refresh-live, .returns-data-status .asset-refresh-cache')).toHaveText(/\d{2}:\d{2}:\d{2}/)
    // v1.12.60:误差诊断已删除，数据状态只读显示、不再是入口按钮
    await expect(details.getByRole('button', { name: /数据状态/ })).toHaveCount(0)
    await page.getByRole('dialog', { name: '收益明细' }).getByRole('button', { name: '关闭' }).click()
    await backToHolding(page, testInfo)

    await page.getByLabel('列表视图').click()
    // v1.6.40 #4:桌面排序收成单一下拉 — 先打开下拉再点字段
    await page.locator('.sortchips button').filter({ hasText: '排序' }).click()
    await page.locator('.sortmore-row').filter({ hasText: '涨跌幅' }).click()
    // v1.12.40:拖拽受阻不再出说明条，非默认排序下行不可拖拽
    await expect(page.locator('.fund-row').first()).toHaveAttribute('draggable', 'false')
    await page.getByLabel('显示设置').click()
    await page.getByRole('button', { name: /显示列/ }).click()
    await expect(page.getByRole('button', { name: /恢复默认/ })).toBeVisible()
    await expect(page.locator('.sort-cfg').getByRole('checkbox', { name: '涨跌幅' })).toHaveCount(0)
    // v1.6.25:去掉成功路径的无条件 page.screenshot()(理由同 funds-mobile.spec.ts) —— 失败才留截图。
  })

  test('亮色主题:日期与实时/缓存、自选状态与加入按钮使用可读前景色', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:完整资产状态与添加弹窗语义色契约')
    await page.addInitScript(() => localStorage.setItem('fc-theme', 'light'))
    const payload = structuredClone(dashboardPayload)
    const watchOnly = structuredClone(payload.watchlist.funds[0])
    Object.assign(watchOnly, { code: '300033', name: '测试自选基金', has_position: false })
    payload.watchlist.funds.push(watchOnly)
    let cached = false
    await page.route('**/api/dashboard', async (route) => {
      const response = structuredClone(payload)
      response.valuation.cached = cached
      await route.fulfill({ json: response })
    })
    await page.route(/\/api\/fund-search/, async (route) => {
      await route.fulfill({
        json: {
          keyword: '测试',
          results: [
            { code: '300033', name: '测试自选基金', category: '混合型' },
            { code: '519772', name: '测试可添加基金', category: '混合型' },
          ],
        },
      })
    })

    await page.goto('/')
    await gotoSummary(page, testInfo)
    const returnDate = page.getByTestId('portfolio-returns-chart').locator('.returns-overview-dates span').first()
    await expect(returnDate).toHaveCSS('color', 'rgb(95, 110, 133)')
    expect(await contrastAgainstThemeBase(returnDate)).toBeGreaterThanOrEqual(4.5)
    let details = await openReturnsDetails(page, testInfo)
    await details.getByRole('button', { name: /数据说明/ }).click()
    const live = page.locator('.returns-data-status .asset-refresh-live')
    await expect(live).toHaveCSS('color', 'rgb(11, 107, 131)')
    expect(await contrastAgainstThemeBase(live)).toBeGreaterThanOrEqual(4.5)
    const liveColor = await live.evaluate((element) => getComputedStyle(element).color)

    cached = true
    await page.reload()
    details = await openReturnsDetails(page, testInfo)
    await details.getByRole('button', { name: /数据说明/ }).click()
    const cache = page.locator('.returns-data-status .asset-refresh-cache')
    await expect(cache).toHaveCSS('color', 'rgb(71, 85, 105)')
    expect(await cache.evaluate((element) => getComputedStyle(element).color)).not.toBe(liveColor)

    await page.getByRole('dialog', { name: '收益明细' }).getByRole('button', { name: '关闭' }).click()
    await backToHolding(page, testInfo)
    await page.getByLabel('列表视图').click()
    const semanticTags = [
      [page.locator('.tag-pnl-official').first(), 'rgb(68, 93, 132)'],
      // 盘中实时估值是正常状态，走主色蓝而非等待黄(橙黄留给低可信 / 缺失 / 异常)。
      [page.locator('.tag-pnl-estimated.tag-pnl-is-live').first(), 'rgb(29, 78, 216)'],
      [page.locator('.tag-missing').first(), 'rgb(155, 68, 15)'],
    ] as const
    for (const [tag, color] of semanticTags) {
      await expect(tag).toHaveCSS('color', color)
      expect(await contrastAgainstThemeBase(tag)).toBeGreaterThanOrEqual(4.5)
    }
    await page.getByRole('button', { name: /^筛选.*▾$/ }).click()
    await page.getByRole('group', { name: '筛选', exact: true }).getByRole('button', { name: '低可信', exact: true }).click()
    const activeFilter = page.locator('.filter-active').first()
    const filterBackground = await activeFilter.evaluate((element) => getComputedStyle(element).backgroundColor)
    await activeFilter.hover()
    expect(await activeFilter.evaluate((element) => getComputedStyle(element).backgroundColor))
      .not.toBe(filterBackground)
    expect(await contrastAgainstThemeBase(activeFilter)).toBeGreaterThanOrEqual(4.5)
    await activeFilter.click()

    // 搜索下拉:已自选的结果标状态色,可添加的结果直接给「加自选 / 加持仓」按钮(持仓页默认加持仓)。
    const search = page.getByRole('combobox')
    await search.click()
    await search.fill('测试')
    const dd = page.locator('.searchadd-dd')
    const watchTag = dd.locator('.addbar-tag-watch')
    await expect(watchTag).toHaveCSS('color', 'rgb(58, 111, 224)')
    for (const name of ['加自选 测试可添加基金', '加持仓 测试可添加基金']) {
      const button = dd.getByRole('button', { name })
      await expect(button).toBeVisible()
      expect(await contrastAgainstThemeBase(button)).toBeGreaterThanOrEqual(4.5)
    }
    await expect(dd.getByRole('button', { name: '加持仓 测试可添加基金' })).toHaveClass(/btn-primary/)
  })

  test('收益质量筛选:工具栏清除入口恢复全部', async ({ page }, testInfo) => {
    await page.goto('/')
    await useUnambiguousList(page, testInfo)   // v1.6.14 / v1.9.40:桌面切卡片,手机原地单渲染
    await expect(page.locator('.toolbar-info b')).toHaveText('3')
    // v1.12.60:误差诊断(含今日收益覆盖筛选)已删除，收益质量筛选只在工具栏「筛选」里
    await page.locator('.filter-btn').click()
    await page.locator('.fpchip').filter({ hasText: '等待官方更新' }).click()
    await page.locator('.filter-btn').click()
    await expect(page.locator('.toolbar-info b')).toHaveText('1')
    // 点 toolbar「收益质量 · 等待官方更新 ✕」清除
    await page.getByRole('button', { name: /收益质量 · 等待官方更新/ }).click()
    await expect(page.locator('.toolbar-info b')).toHaveText('3')
    await expect(page.getByRole('button', { name: /收益质量 ·/ })).toHaveCount(0)
  })

  test('收益质量「等待官方更新」精确定位 stale 但仍有盘中预估的基金', async ({ page }, testInfo) => {
    // v1.6.10 review fix:等待官方更新不能复用 missing 粗筛选;招商白酒有盘中预估,
    // 但 official_daily_pnl_status=stale,点击「等待官方更新」必须能定位到它。
    desktopOnly(testInfo, 'desktop-only')
    await page.goto('/')
    // v1.12.60:收益质量筛选只在工具栏「筛选」里(误差诊断已删除)
    await page.locator('.filter-btn').click()
    await page.locator('.fpchip').filter({ hasText: '等待官方更新' }).click()
    await page.locator('.filter-btn').click()
    await expect(page.getByRole('button', { name: /收益质量 · 等待官方更新/ })).toBeVisible()
    await expect(page.locator('.fund-card')).toHaveCount(1)
    await expect(page.getByText('招商白酒')).toBeVisible()
    await expect(page.getByText('广发纳指')).toHaveCount(0)
    await expect(page.getByText('华夏成长')).toHaveCount(0)
  })
})

test.describe('Funds summary visual regression', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('desktop: 正式收益图快照', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    // v1.6.26:像素快照基线仅 linux/WSL 维护,非 linux skip(见 funds-mobile.spec.ts 注)
    linuxOnly('像素快照基线仅 linux/WSL 维护')
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    await page.locator('.asset-bar').waitFor()
    // 首页概览异步取数，等官方简线挂载后再截图，避免加载骨架造成时序差异。
    await page.getByTestId('portfolio-returns-chart').locator('.returns-overview-line.is-official').waitFor()
    await expect(page.locator('.returns-overview-metrics .metric-asof')).toHaveText(['截至 05-27', '估算于 05-28 14:30'])
    await expect(page.locator('.asset-bar')).toHaveScreenshot('desktop-portfolio-returns.png', { maxDiffPixelRatio: 0.05 })
  })

  test('mobile: 正式收益图与数据入口快照', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    linuxOnly('像素快照基线仅 linux/WSL 维护')
    await page.goto('/')
    await gotoSummary(page, testInfo)
    const assetBar = page.locator('.asset-bar')
    await assetBar.locator('.returns-overview-line.is-official').waitFor()
    await expect(assetBar.getByRole('button', { name: '收益明细' })).toBeVisible()
    await expect(assetBar.locator('.returns-footer')).toHaveCount(0)
    await expect(assetBar.locator('.returns-overview-metrics .metric-asof')).toHaveText(['截至 05-27', '估算于 05-28 14:30'])
    // 将卡片移到视口中间，避免底栏覆盖曲线和日期，截图比对完整卡片。
    await assetBar.evaluate((el) => el.scrollIntoView({ block: 'center' }))
    await expect(assetBar).toHaveScreenshot('mobile-portfolio-returns.png', { maxDiffPixelRatio: 0.03 })
  })

  test('首页迷你收益卡固定组合30日，完整TWR分析统一进入收益明细', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only；移动端另锁 214px 卡高和明细底部面板')
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    const overview = page.getByTestId('portfolio-returns-chart')
    await expect(overview).toContainText('总资产')
    await expect(overview).toContainText('近30日收益')
    await expect(overview).toContainText('含预估')
    await expect(overview.getByRole('button', { name: '收益率' })).toHaveCount(0)
    await expect(overview.getByRole('button', { name: '30日', exact: true })).toHaveCount(0)
    await expect(overview.getByRole('button', { name: '月度收益' })).toHaveCount(0)
    await expect(overview.getByRole('button', { name: /数据说明/ })).toHaveCount(0)
    await expect(overview.locator('.returns-overview-zero')).toBeAttached()
    await expect(overview.locator('.returns-overview-line.is-official')).toBeVisible()
    await expect(overview.locator('.returns-overview-line.is-preview')).toBeVisible()

    const chart = await openReturnsDetails(page, testInfo)
    await expect(chart.getByRole('button', { name: '收益率' })).toHaveAttribute('aria-pressed', 'true')
    await expect(chart.getByRole('button', { name: '30日' })).toHaveAttribute('aria-pressed', 'true')
    await expect(chart.getByRole('button', { name: '资产' })).toHaveCount(0)
    await expect(chart.locator('.returns-line.is-official')).toBeVisible()
    await expect(chart.locator('.returns-line.is-partial')).toBeVisible()
    await expect(chart.locator('.returns-line.is-preview')).toBeVisible()
    await expect(chart.locator('.returns-event')).toHaveCount(2)
    await expect(chart.getByRole('button', { name: /数据说明/ })).toBeVisible()
    // 公式版本号等计算口径收进默认收起的「计算说明」,主阅读路径不出现内部标识。
    const advanced = chart.locator('details.returns-advanced')
    await expect(advanced.locator('summary')).toHaveText('计算说明')
    await expect(advanced).not.toHaveAttribute('open', '')
    await expect(chart).not.toContainText('portfolio_twr_official_v1')
    const [plotBox, qualityBox] = await Promise.all([
      chart.locator('.returns-plot-wrap').boundingBox(),
      chart.getByLabel('完整收益数据质量').boundingBox(),
    ])
    expect(plotBox).not.toBeNull()
    expect(qualityBox).not.toBeNull()
    expect(qualityBox!.y - (plotBox!.y + plotBox!.height)).toBeGreaterThanOrEqual(10)
    await expect(page.getByTestId('asset-spark')).toHaveCount(0)
  })

  test('首页分开展示今日预估和官方持有收益，质量信息留在明细', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    const overview = page.getByTestId('portfolio-returns-chart')
    await expect(overview).toContainText('近30日收益')
    await expect(overview).toContainText('含预估')
    await expect(overview).not.toContainText('今日预估')
    await expect(overview).toContainText('持有收益')
    await expect(page.getByTestId('today-focus')).toContainText('今日预估')
    await expect(page.getByTestId('today-focus').getByRole('button', { name: '月度收益' })).toHaveCount(0)
    await expect(overview).not.toContainText('官方累计收益')
    await expect(overview).not.toContainText('数据说明')
    const details = await openReturnsDetails(page, testInfo)
    await expect(page.getByRole('dialog', { name: '收益明细' })).toContainText('持有收益')
    await expect(details).toContainText('官方累计收益')
    await expect(details).toContainText('曲线预估增量')
    await expect(page.getByRole('dialog', { name: '收益明细' }).getByRole('button', { name: '月度收益' })).toBeVisible()

    await page.getByRole('button', { name: '关闭' }).click()
    const marketCards = page.locator('.sum-card-market')
    const aShareCard = marketCards.filter({ hasText: 'A股' })
    const overseasCard = marketCards.filter({ hasText: '海外' })
    // v1.13.3:市场卡只写资产与持有收益；各市场今日金额、对组合贡献与净值日收进今日预估卡分市场行。
    await expect(aShareCard).not.toContainText('今日预估')
    await expect(overseasCard).not.toContainText('今日预估')
    await expect(aShareCard).toContainText('持有收益')
    await expect(aShareCard).not.toContainText('净值')
    await expect(overseasCard).not.toContainText('净值')
    const focusRows = page.getByTestId('today-focus').locator('.tf-mkt')
    await expect(focusRows).toHaveCount(2)
    await expect(focusRows.first()).toContainText('净值日')
    await expect(focusRows.first().locator('.tf-mkt-pct')).toHaveText(/%$/)
    await expect(marketCards.filter({ hasText: '估值后约' })).toHaveCount(0)
  })

  test('desktop:官方资产卡与今日焦点并排，打开明细不改变首页卡高', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:桌面汇总信息密度契约')
    await page.setViewportSize({ width: 1280, height: 900 })
    await page.route('**/api/portfolio/returns**', async (route) => {
      const requestUrl = new URL(route.request().url())
      if (requestUrl.pathname === '/api/portfolio/returns/cache-token') {
        await route.fallback()
        return
      }
      const makeLargePayload = (next: typeof portfolioReturnsPayload) => {
        next.summary.period_pnl = 1_234_567.89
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
      }
      if (requestUrl.pathname === '/api/portfolio/returns/bootstrap') {
        await route.fulfill({ json: portfolioReturnsBootstrapPayload((next) => makeLargePayload(next)) })
        return
      }
      const period = requestUrl.searchParams.get('period') ?? 'days'
      const next = makeLargePayload(structuredClone(portfolioReturnsPayload))
      await route.fulfill({
        json: {
          ...next,
          scope: requestUrl.searchParams.get('scope') ?? 'all',
          range: {
            ...next.range,
            period,
            days: period === 'days' ? Number(requestUrl.searchParams.get('days') ?? 30) : null,
          },
        },
      })
    })
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    const overview = page.getByTestId('portfolio-returns-chart')
    // 官方线段可能是水平线(包围盒高 0，Playwright 判为不可见)，只等挂载。
    await overview.locator('.returns-overview-line.is-official').first().waitFor({ state: 'attached' })
    const [topBox, metricsBox, plotBox] = await Promise.all([
      overview.locator('.returns-overview-top').boundingBox(),
      overview.locator('.returns-overview-metrics').boundingBox(),
      overview.locator('.returns-overview-chart').boundingBox(),
    ])
    expect(topBox).not.toBeNull()
    expect(metricsBox).not.toBeNull()
    expect(plotBox).not.toBeNull()
    expect(metricsBox!.y).toBeGreaterThan(topBox!.y)
    expect(plotBox!.y).toBeGreaterThan(metricsBox!.y + metricsBox!.height)
    const assetBarBox = await page.locator('.asset-bar-full').boundingBox()
    expect(assetBarBox).not.toBeNull()
    expect(assetBarBox!.height).toBeLessThanOrEqual(360)
    const focusBox = await page.getByTestId('today-focus').boundingBox()
    expect(focusBox).not.toBeNull()
    expect(focusBox!.y).toBe(assetBarBox!.y)
    expect(focusBox!.x + focusBox!.width).toBeLessThan(assetBarBox!.x)
    // v1.13.3:迷你图加纵轴金额与横轴日期，绘图区固定 116px 高；按设计稿第 1 张卡片变高，宽屏卡高上限 360px。
    expect((await overview.locator('.returns-overview-plot svg').boundingBox())?.height).toBe(116)
    const details = await openReturnsDetails(page, testInfo)
    expect((await page.locator('.asset-bar-full').boundingBox())?.height).toBe(assetBarBox!.height)
    const expandedPlot = details.locator('.returns-plot-wrap svg')
    const expandedPlotBox = await expandedPlot.boundingBox()
    expect(expandedPlotBox).not.toBeNull()
    await expandedPlot.hover({ position: { x: expandedPlotBox!.width / 2, y: expandedPlotBox!.height / 2 } })
    const [expandedTooltipBox, expandedDateBox] = await Promise.all([
      details.locator('.returns-tooltip').boundingBox(),
      details.locator('.returns-x-label').first().boundingBox(),
    ])
    expect(expandedTooltipBox).not.toBeNull()
    expect(expandedDateBox).not.toBeNull()
    expect(expandedTooltipBox!.y).toBeGreaterThanOrEqual(expandedPlotBox!.y)
    expect(expandedTooltipBox!.y + expandedTooltipBox!.height).toBeLessThanOrEqual(expandedDateBox!.y)
    const tooltipMetrics = details.locator('.returns-tooltip dl')
    const clippedMetric = await tooltipMetrics.locator('dd').evaluateAll((elements) => elements.some((element) => (
      element.scrollWidth > element.clientWidth + 1
    )))
    expect(clippedMetric).toBe(false)
    await expect(tooltipMetrics).toContainText('+1,234,567.89')
    await page.getByRole('button', { name: '关闭' }).click()
    const grid = page.locator('.sum-grid-markets')
    const cards = grid.locator('.sum-card-market')
    await expect(cards).toHaveCount(2)
    const [gridBox, firstCard, secondCard] = await Promise.all([
      grid.boundingBox(), cards.nth(0).boundingBox(), cards.nth(1).boundingBox(),
    ])
    expect(gridBox).not.toBeNull()
    expect(firstCard).not.toBeNull()
    expect(secondCard).not.toBeNull()
    expect(Math.abs(firstCard!.width - secondCard!.width)).toBeLessThanOrEqual(2)
    expect(Math.abs((secondCard!.x + secondCard!.width) - (gridBox!.x + gridBox!.width))).toBeLessThanOrEqual(2)
  })

  test('desktop 1024×768:紧凑收益图让市场分布与市场卡进入首屏', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:1024×768 首屏密度验收')
    await page.setViewportSize({ width: 1024, height: 768 })
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    await page.getByTestId('portfolio-returns-chart').locator('.returns-overview-line.is-official').waitFor()

    const assetBar = page.locator('.asset-bar-full')
    const marketTitle = page.getByText('市场分布', { exact: true })
    const firstMarketCard = page.locator('.sum-card-market').first()
    await expect(marketTitle).toBeVisible()
    await expect(firstMarketCard).toBeVisible()
    const [assetBox, titleBox, mainContentBox] = await Promise.all([
      assetBar.boundingBox(),
      marketTitle.boundingBox(),
      firstMarketCard.locator('.sum-mid').boundingBox(),
    ])
    expect(assetBox).not.toBeNull()
    expect(titleBox).not.toBeNull()
    expect(mainContentBox).not.toBeNull()
    expect(assetBox!.height).toBeLessThanOrEqual(360)
    const chart = page.getByTestId('portfolio-returns-chart')
    const xLabels = chart.locator('.returns-overview-dates span')
    // v1.13.3:横轴首尾必出，中间按等距补到最多 5 个日期。
    expect(await xLabels.count()).toBeGreaterThanOrEqual(2)
    expect(await xLabels.count()).toBeLessThanOrEqual(5)
    await expect(xLabels.first()).toHaveCSS('font-size', '12px')
    await expect(xLabels.first()).toHaveCSS('color', 'rgb(154, 166, 186)')
    const plotBox = await chart.locator('.returns-overview-plot svg').boundingBox()
    const [firstDateBox, lastDateBox] = await Promise.all([
      xLabels.first().boundingBox(), xLabels.last().boundingBox(),
    ])
    expect(plotBox).not.toBeNull()
    expect(firstDateBox).not.toBeNull()
    expect(lastDateBox).not.toBeNull()
    expect(firstDateBox!.x).toBeGreaterThanOrEqual(plotBox!.x)
    expect(lastDateBox!.x + lastDateBox!.width).toBeLessThanOrEqual(plotBox!.x + plotBox!.width)
    await expect(chart.locator('.returns-tooltip')).toHaveCount(0)
    expect(titleBox!.y + titleBox!.height).toBeLessThanOrEqual(768)
    expect(mainContentBox!.y + mainContentBox!.height).toBeLessThanOrEqual(768)
  })

  test('desktop:收益明细在760px切为2×2，筛选仍保持两层', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:收益明细弹层的 760px 断点契约')
    await page.setViewportSize({ width: 761, height: 900 })
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    const chart = await openReturnsDetails(page, testInfo)
    await chart.locator('.returns-line.is-official').waitFor()
    const kpis = chart.locator('.returns-kpis')
    await expect.poll(() => kpis.evaluate((element) => getComputedStyle(element).gridTemplateColumns.split(' ').length)).toBe(4)

    await page.setViewportSize({ width: 760, height: 900 })
    await expect.poll(() => kpis.evaluate((element) => getComputedStyle(element).gridTemplateColumns.split(' ').length)).toBe(2)
    const primary = chart.locator('.returns-control-primary')
    // 同一帧读取三个区域，避免弹窗入场动画中分次取框产生假间距；保留原有 9.5px 下限。
    await expect.poll(() => chart.evaluate((element) => {
      const [primaryRect, periodRect, plotRect] = [
        '.returns-control-primary', '.returns-control-period', '.returns-plot-wrap',
      ].map((selector) => element.querySelector(selector)!.getBoundingClientRect())
      return Math.min(periodRect.top - primaryRect.bottom, plotRect.top - periodRect.bottom)
    })).toBeGreaterThanOrEqual(9.5)
    const [modeBox, scopeBox] = await Promise.all([
      primary.getByLabel('收益图指标').boundingBox(), primary.getByLabel('收益图市场范围').boundingBox(),
    ])
    expect(modeBox).not.toBeNull()
    expect(scopeBox).not.toBeNull()
    expect(scopeBox!.x).toBeGreaterThan(modeBox!.x + modeBox!.width)
    await expect(chart.locator('.returns-quality')).toBeVisible()
  })

  test('desktop:收益接口失败明确报错且不回退资产图', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:正式收益图失败降级契约')
    await page.setViewportSize({ width: 1280, height: 900 })
    let allowSuccess = false
    await page.route('**/api/portfolio/returns**', async (route) => {
      if (!allowSuccess) {
        await route.fulfill({ status: 500, json: { detail: '收益测试故障' } })
        return
      }
      await route.fallback()
    })
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')

    await expect(page.getByTestId('asset-spark')).toHaveCount(0)
    const overview = page.getByTestId('portfolio-returns-chart')
    await expect(overview.getByRole('alert')).toContainText('收益概览加载失败')
    await expect(overview).not.toContainText('资产走势')
    allowSuccess = true
    await overview.getByRole('button', { name: '重试' }).click()
    await overview.locator('.returns-overview-line.is-official').waitFor()
    const details = await openReturnsDetails(page, testInfo)
    await expect(details).not.toContainText('收益曲线加载失败')
  })

  test('desktop 700px:并排卡片和紧凑收益图内容不溢出', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:641~768px 迷你卡断点门禁')
    await page.setViewportSize({ width: 700, height: 900 })
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    const overview = page.getByTestId('portfolio-returns-chart')
    await overview.locator('.returns-overview-line.is-official').waitFor()

    const layout = await overview.evaluate((element) => {
      const card = element.closest('.asset-bar-full') as HTMLElement | null
      const total = element.querySelector('.returns-overview-total') as HTMLElement | null
      const plot = element.querySelector('.returns-overview-plot') as HTMLElement | null
      const dates = element.querySelector('.returns-overview-dates') as HTMLElement | null
      const rect = (target: HTMLElement | null) => target?.getBoundingClientRect() ?? null
      return {
        card: rect(card),
        totalDirection: total ? getComputedStyle(total).flexDirection : null,
        overviewClientHeight: (element as HTMLElement).clientHeight,
        overviewScrollHeight: (element as HTMLElement).scrollHeight,
        plot: rect(plot),
        dates: rect(dates),
      }
    })
    // v1.13.3:按设计稿第 1 张卡片变高、迷你图加纵横轴，窄卡内近30日收益率与金额换行后上限 390px。
    expect(layout.card?.height).toBeLessThanOrEqual(390)
    expect(layout.totalDirection).toBe('column')
    expect(layout.overviewScrollHeight).toBeLessThanOrEqual(layout.overviewClientHeight + 1)
    expect(layout.plot).not.toBeNull()
    expect(layout.dates).not.toBeNull()
    expect(layout.plot!.bottom).toBeLessThanOrEqual(layout.card!.bottom)
    expect(layout.dates!.bottom).toBeLessThanOrEqual(layout.card!.bottom)
    await expectNoHorizontalOverflow(page, '700px 迷你收益卡')
  })

  test('desktop 910×500:正式收益图与矮宽窗布局不横向溢出', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:收益图与矮宽窗交叉断点契约')
    await page.setViewportSize({ width: 910, height: 500 })
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')

    const overview = page.getByTestId('portfolio-returns-chart')
    await expect(overview).toBeVisible()
    await expect(overview.getByRole('button', { name: '收益明细' })).toBeVisible()
    expect((await page.locator('.asset-bar-full').boundingBox())?.height).toBeLessThanOrEqual(360)
    await expectNoHorizontalOverflow(page, '910×500 无走势资产区')
  })

  test('desktop:单市场卡保持可扫读宽度，不横跨整行', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:单市场汇总卡宽度契约')
    const singleMarket = structuredClone(dashboardPayload)
    const heldCodes = new Set(
      singleMarket.valuation.funds.filter((fund) => fund.market_group === 'A股').map((fund) => fund.code),
    )
    singleMarket.valuation.funds = singleMarket.valuation.funds.filter((fund) => heldCodes.has(fund.code))
    singleMarket.watchlist.funds = singleMarket.watchlist.funds.filter((fund) => heldCodes.has(fund.code))
    singleMarket.portfolio.positions = singleMarket.portfolio.positions.filter((position) => heldCodes.has(position.code))
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: singleMarket })
    })
    await page.setViewportSize({ width: 1280, height: 900 })
    await page.goto('/')
    await page.getByRole('tab', { name: '汇总', exact: true }).click()

    const grid = page.locator('.sum-grid-markets')
    const card = grid.locator('.sum-card-market')
    await expect(card).toHaveCount(1)
    const [gridBox, cardBox] = await Promise.all([grid.boundingBox(), card.boundingBox()])
    expect(gridBox).not.toBeNull()
    expect(cardBox).not.toBeNull()
    expect(cardBox!.width).toBeLessThanOrEqual(562)
    expect(gridBox!.width - cardBox!.width).toBeGreaterThan(100)
  })

  test('desktop:市场卡够宽时资产与收益并排，今日预估卡多出的高度平分到主数上下', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:v1.12.40 汇总页留白')
    await page.setViewportSize({ width: 1280, height: 900 })
    await page.goto('/')
    await gotoTab(page, testInfo, '汇总')
    await page.getByTestId('portfolio-returns-chart').locator('.returns-overview-line.is-official').waitFor()

    const card = page.locator('.sum-card-market').first()
    const cardParts = () => Promise.all([
      card.locator('.sum-mid').boundingBox(), card.locator('.sum-foot').boundingBox(), card.locator('.sum-share-line').boundingBox(),
    ])
    const [mid, foot, share] = await cardParts()
    expect(mid).not.toBeNull()
    expect(foot).not.toBeNull()
    expect(share).not.toBeNull()
    // v1.13.3 卡够宽：左栏资产在上、持仓占比条在下；右栏持有收益竖跨两行，与左栏顶底对齐
    expect(foot!.x).toBeGreaterThanOrEqual(mid!.x + mid!.width - 1)
    expect(share!.y).toBeGreaterThanOrEqual(mid!.y + mid!.height - 1)
    expect(share!.x + share!.width).toBeLessThanOrEqual(foot!.x + 1)
    expect(Math.abs(foot!.y - mid!.y)).toBeLessThanOrEqual(2)
    expect(Math.abs((foot!.y + foot!.height) - (share!.y + share!.height))).toBeLessThanOrEqual(2)

    // 右侧资产卡更高时(真实数据常见：申购在途、后台更新行)，多出的高度平分到主数上下，不全堆在主数下方
    await page.addStyleTag({ content: '.asset-bar-full { min-height: 460px; }' })
    const focus = page.getByTestId('today-focus')
    const [head, value, breakdown] = await Promise.all([
      focus.locator('.today-focus-head').boundingBox(),
      focus.locator('.today-focus-value').boundingBox(),
      focus.locator('.today-focus-breakdown').boundingBox(),
    ])
    const above = value!.y - (head!.y + head!.height)
    const below = breakdown!.y - (value!.y + value!.height)
    expect(above).toBeGreaterThan(20)
    expect(Math.abs(above - below)).toBeLessThanOrEqual(4)

    // 窄卡(910 宽两列各约 420px)：资产左、持有收益右同一行，占比条整行在下
    await page.setViewportSize({ width: 910, height: 900 })
    const [narrowMid, narrowFoot, narrowShare] = await cardParts()
    expect(narrowFoot!.x).toBeGreaterThanOrEqual(narrowMid!.x + narrowMid!.width - 1)
    expect(narrowShare!.y).toBeGreaterThanOrEqual(Math.max(narrowMid!.y + narrowMid!.height, narrowFoot!.y + narrowFoot!.height) - 1)
  })

  test('desktop:并排布局下分组卡大金额、部分确认与占比不越过分隔线', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:v1.12.40 Review R2 P2')
    const big = structuredClone(dashboardPayload)
    // 两张分组卡；「海外」组一只大额持仓 + 一只有份额却没有持仓行(资产与持有收益都标「部分确认」)
    big.watchlist.funds = big.watchlist.funds.map((item) => item.code === '161725' ? { ...item, group: '核心' } : item)
    big.watchlist.funds.push({
      code: '000002', name: '未定价持仓', region: 'A', market_group: 'A股', has_position: true,
      algo_id: null, desc: '', tags: [], group: '海外', dca: null,
    })
    big.portfolio.positions = big.portfolio.positions.map((item) => item.code === '270042'
      ? { ...item, market_val: 1_234_567.89, total_cost: 1_100_000 } : item)
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: big })
    })
    for (const width of [1140, 1280]) {
      await page.setViewportSize({ width, height: 900 })
      await page.goto('/')
      await gotoTab(page, testInfo, '汇总')
      const cards = page.locator('.sum-grid .sum-card:not(.sum-card-market)')
      await expect(cards).toHaveCount(2)
      await expect(cards.filter({ hasText: '海外' }).locator('.asset-partial')).toBeVisible()
      const layout = await cards.evaluateAll((elements) => elements.map((card) => {
        const rect = (selector: string) => card.querySelector(selector)?.getBoundingClientRect() ?? null
        const assets = card.querySelector('.sum-assets') as HTMLElement
        return {
          foot: rect('.sum-foot')!, mid: rect('.sum-mid')!, share: rect('.sum-share'), tag: rect('.sum-assets .asset-partial'),
          assetsOverflow: assets.scrollWidth - assets.clientWidth, cardOverflow: card.scrollWidth - card.clientWidth,
        }
      }))
      for (const card of layout) {
        // 仍是并排(持有收益 | 今日在资产右侧)，资产栏的金额、部分确认与占比都在分隔线左侧，不重叠、不溢出
        expect(card.foot.top).toBeLessThan(card.mid.bottom)
        expect(card.assetsOverflow).toBeLessThanOrEqual(1)
        expect(card.cardOverflow).toBeLessThanOrEqual(1)
        for (const part of [card.share, card.tag]) {
          if (part) expect(part.right).toBeLessThanOrEqual(card.foot.left + 1)
        }
      }
    }
  })

  test('v1.13.3 Review R2 / R3:窄卡金额与标签不在中间折行，两栏放不下(含「部分确认」)时总资产与持有收益上下排', async ({ page }, testInfo) => {
    const widths = testInfo.project.name.startsWith('mobile') ? [320, 390] : [700, 1024]
    let payload = structuredClone(dashboardPayload)
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
    const scenarios = [
      { total: 333_605.78, partial: false }, { total: 12_344_445, partial: false },
      // 份额 > 0 却没有持仓行的基金 → 总资产旁出「部分确认」标签(与金额同一行)。
      { total: 333_605.78, partial: true }, { total: 12_344_445, partial: true },
    ]
    for (const { total, partial } of scenarios) {
      payload = structuredClone(dashboardPayload)
      payload.portfolio.summary.total_market = total
      payload.portfolio.summary.preview_daily_pnl = total > 1e7 ? 1_234_567.89 : 0.6
      if (partial) {
        payload.watchlist.funds.push({
          code: '000002', name: '未定价持仓', region: 'A', market_group: 'A股', has_position: true,
          algo_id: null, desc: '', tags: [], group: '', dca: null,
        })
      }
      for (const width of widths) {
        const label = `${width}px ${total}${partial ? ' 部分确认' : ''}`
        await page.setViewportSize({ width, height: 900 })
        await page.goto('/')
        await gotoSummary(page, testInfo)
        const overview = page.getByTestId('portfolio-returns-chart')
        await overview.locator('.returns-overview-line').first().waitFor({ state: 'attached' })
        const layout = await page.evaluate(() => {
          const line = (selector: string) => {
            const element = document.querySelector(selector) as HTMLElement
            return { text: element.textContent, height: element.getBoundingClientRect().height, lineHeight: Number.parseFloat(getComputedStyle(element).lineHeight) }
          }
          const top = document.querySelector('.returns-overview-top') as HTMLElement
          const totalCell = document.querySelector('.returns-overview-total') as HTMLElement
          const holding = document.querySelector('.official-holding-summary') as HTMLElement
          const amount = totalCell.querySelector('strong') as HTMLElement
          const tag = totalCell.querySelector('.asset-partial') as HTMLElement | null
          const amountRight = amount.getBoundingClientRect().left + amount.scrollWidth
          const totalRight = tag ? tag.getBoundingClientRect().right : amountRight
          return {
            values: [line('.returns-overview-total strong'), line('.official-holding-value > strong'), line('.today-focus-value > strong')],
            labels: [line('.official-holding-summary .returns-overview-label > span'), line('.returns-overview-metric-label > span')],
            stacked: top.classList.contains('is-stacked'),
            hasTag: tag !== null,
            // 金额右缘不越过「部分确认」标签左缘；两栏并排时持有收益栏在总资产栏内容右侧，不互相压住。
            amountOverTag: tag !== null && amountRight > tag.getBoundingClientRect().left + 0.5,
            overlap: !top.classList.contains('is-stacked') && holding.getBoundingClientRect().left < totalRight,
          }
        })
        for (const value of [...layout.values, ...layout.labels]) {
          expect(value.height, `${label}「${value.text}」单行`).toBeLessThanOrEqual(value.lineHeight + 1)
        }
        expect(layout.hasTag, `${label} 部分确认标签`).toBe(partial)
        expect(layout.amountOverTag, `${label} 金额不压标签`).toBe(false)
        expect(layout.overlap, `${label} 总资产与持有收益不重叠`).toBe(false)
        // 320 / 700 的窄卡：千万级或带「部分确认」时两栏放不下 → 上下排；390 / 1024 视金额而定，只守不重叠。
        if ((total > 1e7 || partial) && (width === 320 || width === 700)) expect(layout.stacked, `${label} 上下排`).toBe(true)
        if (width === 1024 && !partial) expect(layout.stacked, `${label} 并排`).toBe(false)
        await expectNoHorizontalOverflow(page, `${label} 汇总金额`)
      }
    }
  })

  test('v1.13.3 Review R4:「（官方）」后缀只在窄总资产卡里省略，市场卡与多分组卡照常显示且标签单行', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:桌面窄窗与三分组并排')
    const payload = structuredClone(dashboardPayload)
    // 三只基金各属一组 → 「我的分组」三张卡并排。
    const groupOf: Record<string, string> = { '270042': '海外', '161725': '核心', '000001': '卫星' }
    payload.watchlist.funds = payload.watchlist.funds.map((item) => ({ ...item, group: groupOf[item.code] ?? item.group }))
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
    for (const width of [700, 1100, 1440]) {
      await page.setViewportSize({ width, height: 900 })
      await page.goto('/')
      await gotoTab(page, testInfo, '汇总')
      await page.getByTestId('portfolio-returns-chart').locator('.returns-overview-line').first().waitFor({ state: 'attached' })
      await expect(page.locator('.sum-card.tone-group')).toHaveCount(3)
      const suffixes = await page.evaluate(() => {
        const read = (scope: string) => Array.from(document.querySelectorAll<HTMLElement>(`${scope} .official-suffix`)).map((suffix) => {
          const label = suffix.parentElement as HTMLElement
          return {
            shown: getComputedStyle(suffix).display !== 'none',
            singleLine: label.getBoundingClientRect().height <= Number.parseFloat(getComputedStyle(label).lineHeight) + 1,
          }
        })
        return {
          market: read('.sum-card-market'),
          group: read('.sum-card.tone-group'),
          holding: read('.asset-bar-full .official-holding-summary'),
        }
      })
      expect(suffixes.market, `${width}px 市场卡后缀`).toEqual([{ shown: true, singleLine: true }, { shown: true, singleLine: true }])
      expect(suffixes.group, `${width}px 分组卡后缀`).toEqual(Array(3).fill({ shown: true, singleLine: true }))
      // 700px 两卡并排时总资产卡内宽 < 340px → 省掉后缀；更宽时显示，且都单行。
      expect(suffixes.holding, `${width}px 总资产卡后缀`).toEqual([{ shown: width !== 700, singleLine: true }])
    }
  })

  test('mobile 320px:迷你收益卡完整可读且不横向溢出', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:320px 迷你收益卡契约')
    await page.setViewportSize({ width: 320, height: 800 })
    await page.goto('/')
    await gotoSummary(page, testInfo)

    const overview = page.getByTestId('portfolio-returns-chart')
    await expect(overview).toBeVisible()
    const labels = overview.locator('.returns-overview-metrics > div > span')
    await expect(labels).toHaveCount(2)
    const labelLayouts = await labels.evaluateAll((elements) => elements.map((element) => {
      const style = getComputedStyle(element)
      return {
        height: element.getBoundingClientRect().height,
        lineHeight: Number.parseFloat(style.lineHeight),
        clientWidth: element.clientWidth,
        scrollWidth: element.scrollWidth,
      }
    }))
    for (const label of labelLayouts) {
      expect(label.height).toBeLessThanOrEqual(label.lineHeight + 1)
      expect(label.scrollWidth).toBeLessThanOrEqual(label.clientWidth + 1)
    }
    await expect(overview.getByRole('button', { name: '收益率' })).toHaveCount(0)
    await expect(overview.getByRole('button', { name: '收益明细' })).toBeVisible()
    // v1.13.3:总资产与持有收益并排、迷你图加纵横轴；320px 下近30日与含预估的金额、收益率各自换到
    // 标签下一行，卡高上限 370px(390px 宽 ≤330px，见移动端概览用例)，绘图区 92px。
    expect((await page.locator('.asset-bar-full').boundingBox())?.height).toBeLessThanOrEqual(370)
    expect((await overview.locator('.returns-overview-plot svg').boundingBox())?.height).toBe(92)
    await expectNoHorizontalOverflow(page, '320px 汇总迷你收益卡')
  })
})

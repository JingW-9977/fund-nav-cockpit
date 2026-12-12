import { expect, test } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'
import { gotoSummary, gotoTab, isMobileProject } from './fixtures/nav'

// 只量文字行盒，避免把按钮外框的 padding 错判为另一行文字。
function readTableLayout(table: Element) {
  const wrapped: string[] = []
  const overflow: string[] = []
  for (const header of table.querySelectorAll<HTMLElement>('th')) {
    if (!header.getClientRects().length) continue
    const walker = document.createTreeWalker(header, NodeFilter.SHOW_TEXT)
    const rects: DOMRect[] = []
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!node.textContent?.trim()) continue
      const range = document.createRange()
      range.selectNodeContents(node)
      rects.push(...Array.from(range.getClientRects()).filter((rect) => rect.width > 0))
    }
    if (rects.length && Math.max(...rects.map((r) => r.top)) - Math.min(...rects.map((r) => r.top)) > 8) wrapped.push(header.textContent ?? '')
    if (header.scrollWidth > header.clientWidth + 1) overflow.push(header.textContent ?? '')
  }
  const wrap = table.parentElement!
  const clipped = table.scrollWidth > wrap.clientWidth + 1 && !['auto', 'scroll'].includes(getComputedStyle(wrap).overflowX)
  // 同一帧的表宽、可用宽度与各可见列宽，只供失败诊断。
  const sizes = {
    table: table.scrollWidth, available: wrap.clientWidth,
    columns: Array.from(table.querySelectorAll<HTMLElement>('th')).filter((th) => th.offsetParent !== null)
      .map((th) => [th.className, Math.round(th.getBoundingClientRect().width)]),
  }
  return { clipped, wrapped, overflow, sizes }
}

test('手机摘要：长状态与大额收益同时完整显示', async ({ page }, testInfo) => {
  test.skip(!isMobileProject(testInfo), '手机摘要验收')
  await mockApi(page)
  // v1.12.44 起入账头条只在北京时间闸后显示(v1.12.45 起 19:30),本用例验的是当晚入账态的手机摘要排版。
  await page.clock.setFixedTime(new Date('2026-05-27T20:30:00+08:00'))
  const payload = structuredClone(dashboardPayload)
  payload.valuation.funds = Array.from({ length: 20 }, (_, i) => fund(String(100000 + i), `布局测试基金${i}`, {
    confidence: i < 3 ? 'low' : 'high', confidence_reason: i < 3 ? '近窗实测误差偏大' : '有效盘中估值',
  }))
  payload.watchlist.funds = payload.valuation.funds.map((f) => ({
    ...dashboardPayload.watchlist.funds[0], code: f.code, name: f.name,
  }))
  payload.portfolio.positions = payload.valuation.funds.map((f) => position(f.code, f.name, {
    official_daily_pnl_status: 'stale', official_nav_date: '2026-05-26',
  }))
  Object.assign(payload.portfolio.summary, { total_market: 286123.45, booked_date: '2026-05-27', booked_count: 1 })
  await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
  for (const width of [320, 390]) {
    await page.setViewportSize({ width, height: 844 })
    for (const [amount, expected] of [[-334.97, '-334.97'], [-1234567.89, '-1,234,567.89'], [1234567.89, '+1,234,567.89']] as const) {
      payload.portfolio.summary.booked_daily_pnl = amount
      await page.goto('/')
      const summary = page.getByRole('button', { name: '资产摘要(精简),点击进入汇总' })
      await expect(summary).toContainText('286,123.45')
      await expect(summary.locator('.asset-compact-status')).toContainText('全账户持仓待更新20其中低可信3')
      await expect(summary.locator('.asset-attention')).toHaveText('其中低可信3')
      await expect(summary.locator('.asset-compact-today')).toContainText('今日收益(入账)')
      await expect(summary.locator('.asset-compact-today > span').last()).toHaveText(expected)
      // 整页没有横向滚动不等于内容完整：逐个检查摘要中的金额、标签与状态自身及其父级边界。
      const clipped = await summary.evaluate((el) => {
        const outer = el.getBoundingClientRect()
        return Array.from(el.querySelectorAll('span')).filter((item) => {
          const box = item.getBoundingClientRect()
          const parent = item.parentElement!.getBoundingClientRect()
          return item.scrollWidth > item.clientWidth + 1
            || box.left < Math.max(outer.left, parent.left) - 1
            || box.right > Math.min(outer.right, parent.right) + 1
            || box.bottom > Math.min(outer.bottom, parent.bottom) + 1
        }).map((item) => item.className)
      })
      expect(clipped).toEqual([])
      expect((await summary.boundingBox())!.height).toBeLessThanOrEqual(100)
      await testInfo.attach(`summary-${width}-${Math.round(amount)}.png`, { body: await page.screenshot(), contentType: 'image/png' })
    }
  }
  // 给状态、在途和行情都留位置，未选筛选条件时，计数与操作仍共用一行。
  payload.valuation.market_times!.cn!.indices = [{ name: '上证指数', price: 3234.56, change_pct: 0.12 }]
  Object.assign(payload.portfolio.summary, { pending_buy_market: 325.78, pending_buy_count: 1 })
  await page.goto('/')
  await expect(page.locator('.mkt-bar')).toBeVisible()
  await expect(page.getByTestId('asset-pending-summary')).toBeVisible()
  await expect(page.locator('.mrow').nth(4)).toBeVisible()
  const bottom = (await page.locator('.mobilebar').boundingBox())!.y
  const fifth = (await page.locator('.mrow').nth(4).boundingBox())!
  expect(fifth.y + fifth.height).toBeLessThanOrEqual(bottom)
  await testInfo.attach('mobile-held-compact', { body: await page.screenshot(), contentType: 'image/png' })
  await gotoTab(page, testInfo, '自选')
  await expect(page.locator('.asset-compact-status')).toContainText('全账户持仓')
})

test('入账日标题、说明按钮和长来源标签互不遮挡', async ({ page }, info) => {
  await mockApi(page)
  await page.clock.setFixedTime(new Date('2026-04-14T14:30:00+08:00'))
  const payload = structuredClone(dashboardPayload)
  Object.assign(payload.portfolio.summary, { booking_preview: {
    amount: 7, pct: 0.1, date: '2026-04-14', as_of: '2026-04-14T14:30:00+08:00',
    missing_count: 0, learning_count: 0, complete: true, counts: { official: 1, closed: 23 },
  } })
  await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
  await page.goto('/')
  await gotoSummary(page, info)
  const focus = page.getByTestId('today-focus')
  const help = focus.getByRole('button', { name: '今日预估（按入账日）说明' })
  await expect(focus.locator('.tf-st-closed')).toContainText('无待确认收益')
  for (const width of isMobileProject(info) ? [320, 360, 375, 390, 412] : [700, 1100, 1366]) {
    await page.setViewportSize({ width, height: 844 })
    await expect.poll(() => focus.evaluate((el) => {
      const bounds = el.getBoundingClientRect()
      const occupied = Array.from(el.querySelectorAll('.today-focus-label, .info-tip-btn, .today-focus-asof'))
        .map((item) => item.getBoundingClientRect())
      return Array.from(el.querySelectorAll('.tf-st')).every((item) => {
        const rect = item.getBoundingClientRect()
        return rect.left >= bounds.left && rect.right <= bounds.right && occupied.every((box) =>
          rect.left >= box.right || rect.right <= box.left || rect.top >= box.bottom || rect.bottom <= box.top)
      })
    }), { message: `卡片标题与状态不重叠 ${width}px` }).toBe(true)
    await help.click()
    await expect(help).toHaveAttribute('aria-expanded', 'true')
    await help.click()
  }
})

test('桌面同时开启来源和成本，金额完整显示且保留用户勾选', async ({ page }, info) => {
  test.skip(isMobileProject(info), '桌面表格')
  await mockApi(page)
  const columns = ['est_rate', 'today', 'pnl', 'market_val', 'tags', 'est_source', 'total_cost']
  await page.addInitScript((value) => {
    localStorage.setItem('fc-view-d', 'list')
    localStorage.setItem('fc-listcols3', JSON.stringify(value))
  }, columns)
  const payload = structuredClone(dashboardPayload)
  const name = '布局测试长名称全球成长主题联接基金人民币份额'
  payload.valuation.funds[0] = fund('991806', name, { est_source: '拟合(海外)' })
  payload.portfolio.positions[0] = position('991806', name, {
    total_cost: 34782.56, market_val: 33987.34,
    booking_preview: {
      amount: 15.68, kind: 'official', date: '2026-05-27', nav_dates: ['2026-05-26'], target_nav_date: '2026-05-26',
      complete: true, reason: null, policy: { lag: 1, status: 'identified', sample_count: 20 },
    },
  })
  payload.watchlist.funds[0] = { ...payload.watchlist.funds[0], code: '991806', name }
  await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
  await page.goto('/')
  const row = page.locator('tr.fund-row').filter({ hasText: '991806' })
  await expect(row.locator('.col-total_cost')).toHaveText('34,782.56')
  await expect(row.locator('.cell-pnl-secondary')).toHaveCSS('font-size', '13px')
  for (const width of [940, 820, 769, 1024, 1366]) {
    await page.setViewportSize({ width, height: 820 })
    await expect(row.locator(width > 1050 ? '.cell-src' : '.cell-inline-source')).toBeVisible()
    await expect.poll(() => row.evaluate((el) => {
      const right = el.querySelector('.col-act')!.getBoundingClientRect().left
      const amounts = el.querySelectorAll('.col-market_val .cell-number, .col-total_cost .cell-number')
      return amounts.length === 2 && Array.from(amounts).every((cell) => cell.clientWidth > 0
        && cell.getBoundingClientRect().right <= right && cell.scrollWidth <= cell.clientWidth + 1)
    }), { message: `成本与持仓金额完整 ${width}px` }).toBe(true)
  }
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('fc-listcols3')!))).toEqual(columns)
})

test('桌面排序：矮屏及缩放后菜单末项可达，菜单内部滚动', async ({ page }, testInfo) => {
  test.skip(isMobileProject(testInfo), '桌面浮层验收')
  await mockApi(page)
  await page.setViewportSize({ width: 1280, height: 720 })
  await page.goto('/')
  const trigger = page.getByRole('button', { name: /^排序 ·/ })
  const menu = page.getByRole('group', { name: '排序方式' })
  await trigger.click()
  await expect.poll(async () => {
    const anchor = (await trigger.boundingBox())!
    const popup = (await menu.boundingBox())!
    return Math.abs(popup.x - anchor.x) <= 1 && popup.y - anchor.y - anchor.height >= 4
      && popup.y - anchor.y - anchor.height <= 8
  }).toBe(true)
  for (const height of [720, 480]) {
    await page.setViewportSize({ width: 1280, height })
    await expect.poll(async () => {
      const box = (await menu.boundingBox())!
      return box.y >= 0 && box.y + box.height <= height - 10
    }).toBe(true)
    if (await menu.evaluate((el) => el.scrollHeight > el.clientHeight)) await expect(menu).toHaveCSS('overflow-y', 'auto')
  }
  const scrollBefore = await page.evaluate(() => scrollY)
  await menu.getByRole('button', { name: '名称', exact: true }).click()
  await expect(trigger).toContainText('名称 ▼')
  expect(await page.evaluate(() => scrollY)).toBe(scrollBefore)
  await trigger.click()
  await menu.getByRole('button', { name: /^名称/ }).click()
  await expect(trigger).toContainText('名称 ▲')
  await trigger.click()
  await testInfo.attach('sort-short-viewport', { body: await page.screenshot(), contentType: 'image/png' })
})

test('850px 默认持仓表能完整显示金额，表头保持跟随页面', async ({ page }, info) => {
  test.skip(isMobileProject(info), '桌面窄窗口')
  await mockApi(page)
  await page.setViewportSize({ width: 850, height: 780 })
  await page.goto('/')
  await page.getByLabel('列表视图').click()
  const wrap = page.locator('.table-wrap')
  const amount = wrap.locator('th.col-market_val')
  await expect(amount).toBeVisible()
  await expect.poll(() => wrap.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
  await expect(wrap).not.toHaveClass(/is-overflowing/)
  await expect(amount).toHaveCSS('position', 'sticky')
})

test('桌面表格：开启诊断列后表头单行且整表未被裁剪', async ({ page }, testInfo) => {
  test.skip(isMobileProject(testInfo), '桌面表格验收')
  await mockApi(page)
  const payload = structuredClone(dashboardPayload)
  // 长名称、长来源、双状态徽标和五位数持仓，覆盖实际使用中比默认短夹具更拥挤的列宽。
  payload.valuation.funds[0] = fund('998209', '布局测试全球优质企业混合(QDII)A(人民币份额)', {
    region: 'QDII', market_group: '海外', confidence: 'low', confidence_reason: 'QDII Alpha 风险',
    est_source: '拟合·校准(海外)',
  })
  payload.portfolio.positions[0] = position('998209', payload.valuation.funds[0].name, {
    market_val: 48125.75, pnl_rate: 12.40, estimated_daily_pnl: -145.80,
    official_daily_pnl_status: 'stale',
  })
  await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
  await page.goto('/')
  await page.getByLabel('列表视图').click()
  await page.getByLabel('显示设置').click()
  await page.getByRole('button', { name: '显示列 设置…' }).click()
  await page.locator('.sort-cfg-more summary').click()
  for (const label of ['误差区间', '最新净值', '数据来源', '模型可信度']) {
    await page.locator('.sort-cfg').getByLabel(label, { exact: true }).check()
  }
  await page.keyboard.press('Escape')
  for (const width of [1280, 1440, 940, 769]) {
    await page.setViewportSize({ width, height: 720 })
    // 超宽时由 ResizeObserver 异步切到横滚(is-overflowing),改视口后等布局稳定再判,不量切换前那一帧
    // (macOS 字体更宽,940 宽时就已超宽,立刻量会把切换中的一帧误判为裁剪)。超时报的是最后一次采样,
    // 报错里带同一帧的表宽、可用宽度与列宽。
    const table = page.locator('.fund-table')
    await expect(async () => {
      const { sizes, ...layout } = await table.evaluate(readTableLayout)
      expect(layout, `宽度 ${width}: ${JSON.stringify(sizes)}`).toEqual({ clipped: false, wrapped: [], overflow: [] })
    }).toPass({ timeout: 5_000 })
    await expect(page.locator('.fund-table .cell-valuation-date').first()).toContainText('净值日 2026-05-27')
    if (width === 1280) {
      const source = page.locator('.cell-src').filter({ hasText: '海外走势模型（校准）' })
      await expect(source).toBeVisible()
      expect(await source.evaluate((el) => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
      const padding = await page.locator('.fund-table .sortable-btn').first().evaluate((element) => ({
        actual: parseFloat(getComputedStyle(element).paddingLeft),
        header: parseFloat(getComputedStyle(element.closest('th')!).paddingLeft),
        normal: parseFloat(getComputedStyle(document.documentElement).getPropertyValue('--space-4')),
      }))
      expect(padding.actual).toBeLessThan(padding.normal)
      expect(padding.header).toBe(0)
      await testInfo.attach('table-diagnostics', { body: await page.screenshot(), contentType: 'image/png' })
    }
  }
})

test('市场表：标题只出现一次；旧勾选合入基金名和金额，占比可单独显示', async ({ page }, testInfo) => {
  test.skip(isMobileProject(testInfo), '桌面列偏好')
  await mockApi(page)
  await page.addInitScript(() => {
    localStorage.setItem('fc-view-d', 'list')
    localStorage.setItem('fc-listcols3', JSON.stringify([
      'est_rate', 'market_val', 'weight', 'tags', 'total_cost',
      'est_error', 'est_nav', 'latest', 'est_time', 'hold_days', 'cost_nav',
    ]))
  })
  await page.goto('/?market=cn')
  const market = page.locator('.mkt-sumbar')
  await expect(market.getByRole('heading', { name: 'A股账户', level: 1 })).toBeVisible()
  await expect(page.getByText('A股账户', { exact: true })).toHaveCount(1)
  const row = page.locator('.fund-row').filter({ hasText: '161725' })
  await expect(row.locator('.col-name')).toContainText('消费')
  await expect(row.locator('.col-market_val')).toContainText('占比 33.3%')
  await expect(row.locator('.col-total_cost')).toBeVisible()
  await expect(page.locator('th.col-weight, th.col-tags')).toHaveCount(0)
  await expect(page.locator('th.col-est_error, th.col-est_nav, th.col-latest, th.col-est_time, th.col-hold_days, th.col-cost_nav')).toHaveCount(0)
  await page.getByLabel('显示设置').click()
  await page.getByRole('button', { name: '显示列 设置…' }).click()
  const cfg = page.locator('.sort-cfg')
  await cfg.getByLabel('持仓金额', { exact: true }).uncheck()
  await expect(row.locator('.col-weight')).toHaveText('33.3%')
  await cfg.getByLabel('标签', { exact: true }).uncheck()
  await expect(row.locator('.col-name')).not.toContainText('消费')
  await page.keyboard.press('Escape')
  await market.getByRole('button', { name: '关闭A股账户视图' }).click()
  await expect(page.getByRole('heading', { name: '资产总览' })).toBeVisible()
})

test('桌面全列：窄窗口超宽内容可以滚动到最右列', async ({ page }, testInfo) => {
  test.skip(isMobileProject(testInfo), '桌面全列验收')
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  await mockApi(page)
  await page.goto('/')
  await page.getByLabel('列表视图').click()
  await page.getByLabel('显示设置').click()
  await page.getByRole('button', { name: '显示列 设置…' }).click()
  await page.locator('.sort-cfg-more summary').click()
  for (const checkbox of await page.locator('.sort-cfg input:enabled').all()) await checkbox.check()
  await page.keyboard.press('Escape')
  for (const width of [769, 820]) {
    await page.setViewportSize({ width, height: 720 })
    const wrap = page.locator('.table-wrap')
    await expect.poll(async () => wrap.evaluate((el) => ({
      overflow: el.scrollWidth > el.clientWidth + 1,
      accessible: ['auto', 'scroll'].includes(getComputedStyle(el).overflowX),
    }))).toEqual({ overflow: true, accessible: true })
    await wrap.focus()
    await wrap.press('ArrowRight')
    await expect.poll(async () => wrap.evaluate((el) => el.scrollLeft)).toBeGreaterThan(0)
    await wrap.evaluate((el) => { el.scrollLeft = el.scrollWidth })
    await expect.poll(async () => wrap.evaluate((el) => {
      const bounds = el.getBoundingClientRect()
      const last = el.querySelector('th.col-total_cost')!.getBoundingClientRect()
      const action = el.querySelector('th.col-act')!.getBoundingClientRect()
      return el.scrollLeft > 0 && last.left >= bounds.left && last.right <= action.left + 1
    })).toBe(true)
    const layout = await wrap.locator('table').evaluate(readTableLayout)
    expect(layout.wrapped).toEqual([])
    expect(layout.overflow).toEqual([])
    if (width === 769) await testInfo.attach('all-columns-right-edge', { body: await page.screenshot(), contentType: 'image/png' })
  }
  await page.setViewportSize({ width: 1920, height: 720 })
  await expect(page.locator('.table-wrap')).not.toHaveClass(/is-overflowing/)
  await page.setViewportSize({ width: 820, height: 720 })
  await expect(page.locator('.table-wrap')).toHaveClass(/is-overflowing/)
  // 收回明细列后，常用视图恢复页面级 sticky 表头，不永久留在横滚模式。
  await page.getByLabel('显示设置').click()
  await page.getByRole('button', { name: '显示列 设置…' }).click()
  await page.getByRole('button', { name: '↺ 恢复默认', exact: true }).click()
  await page.keyboard.press('Escape')
  await expect(page.locator('.table-wrap')).not.toHaveClass(/is-overflowing/)
  expect(errors).toEqual([])
})

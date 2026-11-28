import { expect, test } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'
import { gotoSummary, gotoTab, isMobileProject } from './fixtures/nav'
import { desktopOnly } from './fixtures/project'

const payload = {
  ...dashboardPayload,
  valuation: {
    ...dashboardPayload.valuation,
    market_times: { cn: { status: '已休市', text: '休市', indices: [
      { name: '上证指数', price: 4000.12, change_pct: 1.23, date: '2026-09-04' },
      { name: '深证成指', price: 15800.32, change_pct: -1.23, date: '2026-09-04' },
    ] } },
    funds: [
      fund('007280', '周五锁定基金', { effective_date: '20260904' }),
      fund('163816', '自选官方基金', { region: 'QDII', est_source: '官方', effective_date: '20260904', model_confidence: null, adapt_status: 'verifying', error_history_n: 0,
        accuracy: { sample_count: 29, last_error: 0.1, mae_recent_5: 0.2, bias_recent_5: 0, worst_recent: 0 } }),
      fund('000001', '境内自选基金'),
    ],
  },
  portfolio: {
    ...dashboardPayload.portfolio,
    positions: [position('007280', '周五锁定基金', { estimated_daily_pnl: 126.9, estimated_daily_pnl_status: 'locked_intraday', estimated_daily_pnl_time: '2026-09-04 16:14', preview_kind: 'closed', preview_daily_pnl: 0 })],
    summary: { ...dashboardPayload.portfolio.summary, pending_buy_market: 400, pending_buy_count: 3 },
  },
  watchlist: { funds: [
    { ...dashboardPayload.watchlist.funds[0], code: '007280', name: '周五锁定基金', has_position: true },
    { ...dashboardPayload.watchlist.funds[0], code: '163816', name: '自选官方基金', has_position: false },
    { ...dashboardPayload.watchlist.funds[1], code: '000001', name: '境内自选基金', has_position: false },
  ] },
}

test.beforeEach(async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/dashboard', (route) => route.fulfill({ json: payload }))
  await page.clock.setFixedTime(new Date('2026-09-06T12:00:00+08:00'))
  await page.addInitScript(() => localStorage.setItem('fc-view-d', 'list'))
})

test('周末榜单、可见在途、自选筛选与官方详情', async ({ page }, info) => {
  await page.goto('/')
  await gotoSummary(page, info)
  await expect(page.locator('.today-movers')).toHaveCount(0)
  await expect(page.getByTestId('asset-pending-summary')).toContainText('申购在途 400.00（3 笔）')
  await page.getByRole('button', { name: '收益明细', exact: true }).click()
  const returnsDialog = page.getByRole('dialog', { name: '收益明细' })
  await returnsDialog.getByRole('button', { name: '月度收益', exact: true }).click()
  await expect(returnsDialog).toContainText('月度收益')
  await returnsDialog.getByRole('button', { name: '关闭', exact: true }).click()
  await gotoTab(page, info, '自选')
  if (!isMobileProject(info)) {
    await expect(page.locator('.fund-table th.col-today')).toHaveCount(0)
    await expect(page.locator('.fund-table th.col-market_val')).toHaveCount(0)
    // 净值日只跟在涨跌幅下出现一次，不再另设重复的「数据日期」列。
    await expect(page.locator('.fund-table th.col-quote_date')).toHaveCount(0)
    await expect(page.locator('.fund-table tbody tr').first().locator('.cell-valuation-date')).toContainText('净值日')
  }
  await page.getByRole('button', { name: /^筛选.*▾$/ }).click()
  await page.getByRole('group', { name: '筛选', exact: true }).getByRole('button', { name: '主动QDII风险', exact: true }).click()
  const rows = page.locator(isMobileProject(info) ? '.fund-mlist .mrow' : '.fund-table tbody tr')
  // 官方自选基金仅为 QDII 归属，不在主动风险筛选中。
  await expect(rows).toHaveCount(0)
  await page.getByRole('button', { name: /^筛选.*▾$/ }).click()
  await page.getByRole('button', { name: /筛选 · 主动QDII风险/ }).click()
  await expect(rows).toHaveCount(2)
  await rows.filter({ hasText: '自选官方基金' }).locator(isMobileProject(info) ? '.mrow-name' : '.cell-name-tx').click()
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await expect(drawer.locator('.hero-label')).toHaveText('官方涨跌幅 · 2026-09-04')
  await expect(drawer.locator('.hero-meta')).toContainText('官方净值')
  await drawer.getByText('估值误差', { exact: true }).click()
  await expect(drawer.getByText('历史有效误差记录', { exact: true })).toBeVisible()
  await expect(drawer.getByText('最新一次误差', { exact: true })).toBeVisible()
  await expect(drawer.getByText('当前公式可用记录', { exact: true })).toHaveCount(0)
})

test('桌面在途摘要独立换行，自选恢复默认保留持仓列偏好', async ({ page }, info) => {
  desktopOnly(info, '桌面列表列设置与在途换行')
  await page.setViewportSize({ width: 1024, height: 800 })
  await page.addInitScript(() => localStorage.setItem('fc-listcols3', JSON.stringify(['est_rate', 'total_cost'])))
  await page.goto('/')
  await gotoTab(page, info, '自选')
  const compact = page.locator('.asset-bar-compact')
  const amount = await compact.locator('.asset-val-sm').boundingBox()
  const pending = await compact.getByTestId('asset-pending-summary').boundingBox()
  expect(amount).not.toBeNull()
  expect(pending).not.toBeNull()
  expect(pending!.y).toBeGreaterThanOrEqual(amount!.y + amount!.height)
  expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1)
  await page.getByRole('button', { name: '显示设置', exact: true }).click()
  await page.getByRole('button', { name: /^显示列/ }).click()
  const more = page.locator('.sort-cfg-more')
  await expect(more).toHaveAttribute('open', '')
  await more.locator('summary').click()
  await expect(page.getByLabel('数据来源', { exact: true })).toBeHidden()
  await page.keyboard.press('Escape')
  await page.getByLabel('显示设置').click()
  await page.getByRole('button', { name: /^显示列/ }).click()
  await expect(more).toHaveAttribute('open', '')
  await page.getByLabel('数据来源', { exact: true }).uncheck()
  await expect(page.locator('.fund-table th.col-est_source')).toHaveCount(0)
  await page.getByTitle('恢复当前列表默认列', { exact: true }).click()
  await expect(page.locator('.fund-table th.col-est_source')).toBeVisible()
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('fc-listcols3')!))).toEqual(['est_rate', 'total_cost'])
})

test('自选页收起持仓类列：本地保存过也不显示，显示列面板不列出且偏好原样保留', async ({ page }, info) => {
  desktopOnly(info, '桌面表格列')
  await page.addInitScript(() => localStorage.setItem('fc-watchcols1', JSON.stringify(['est_rate', 'today', 'pnl', 'market_val', 'status', 'nav'])))
  await page.goto('/')
  await gotoTab(page, info, '自选')
  for (const key of ['today', 'pnl', 'market_val']) {
    await expect(page.locator(`.fund-table th.col-${key}`)).toHaveCount(0)
  }
  await expect(page.locator('.fund-table th.col-nav')).toBeVisible()
  await page.getByRole('button', { name: '显示设置', exact: true }).click()
  await page.getByRole('button', { name: /^显示列/ }).click()
  await expect(page.getByLabel('当日收益', { exact: true })).toHaveCount(0)
  await expect(page.getByLabel('持仓金额', { exact: true })).toHaveCount(0)
  await expect(page.getByText('当前列表没有持仓，持仓类列已收起。')).toBeVisible()
  expect(await page.evaluate(() => JSON.parse(localStorage.getItem('fc-watchcols1')!))).toContain('today')
})

for (const width of [320, 360, 390]) {
  test(`${width}px 完整行情、指数名称及在途遮罩`, async ({ page }, info) => {
    desktopOnly(info, '固定视口尺寸，不重复设备项目')
    await page.setViewportSize({ width, height: 844 })
    await page.addInitScript(() => localStorage.setItem('fc-mask', '1'))
    await page.goto('/')
    await expect(page.getByTestId('asset-pending-summary')).toContainText('••••（3 笔）')
    await expect(page.getByTestId('asset-pending-summary')).not.toContainText('400')
    const vp = page.locator('.mkt-groups')
    await expect(vp.locator('.mkt-item-chg')).toHaveText('+1.23%')
    const bounds = await vp.evaluate((el) => {
      const viewport = el.getBoundingClientRect()
      const quote = el.querySelector('.mkt-item-chg')!.getBoundingClientRect()
      return { right: quote.right, limit: viewport.right, overflow: document.documentElement.scrollWidth - innerWidth }
    })
    expect(bounds.right).toBeLessThanOrEqual(bounds.limit + 1)
    expect(bounds.overflow).toBeLessThanOrEqual(1)
    await page.getByRole('button', { name: '指数设置', exact: true }).click()
    const resetBox = await page.getByRole('button', { name: '恢复默认', exact: true }).boundingBox()
    expect(resetBox).not.toBeNull()
    expect(resetBox!.height).toBeGreaterThanOrEqual(34)
    expect(resetBox!.height).toBeLessThanOrEqual(44)
    for (const name of await page.locator('.mkt-set-name').all()) {
      expect(await name.evaluate((el) => el.scrollWidth <= el.clientWidth + 1 && el.scrollHeight <= el.clientHeight + 1)).toBe(true)
    }
    await info.attach(`index-settings-${width}`, { body: await page.screenshot({ animations: 'disabled' }), contentType: 'image/png' })
  })
}


for (const role of ['user', 'missing', 'admin']) {
  test(`精简详情与权限：${role}`, async ({ page }, info) => {
    await page.route('**/api/auth/status', (route) => route.fulfill({ json: {
      logged_in: true, user: 'viewer', ...(role === 'missing' ? {} : { role }), expires_at: 4102444800,
    } }))
    const detailPayload = {
      ...payload,
      valuation: { ...payload.valuation, funds: payload.valuation.funds.map((item) => item.code === '007280'
        ? { ...item, est_time: '2026-09-04T16:14:30', adapt_status: 'verifying', anchor_code: 'sh000300', anchor_label: '沪深300',
          model_confidence: 'low', model_confidence_reason: '样本误差较大' }
        : item) },
    }
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: detailPayload }))
    let historyRequests = 0
    await page.route('**/api/error-history*', (route) => {
      historyRequests += 1
      return route.fulfill({ json: { items: [] } })
    })
    await page.goto('/')
    await gotoTab(page, info, '持仓')
    await page.locator(isMobileProject(info) ? '.fund-mlist .mrow-name' : '.fund-table .cell-name-tx')
      .filter({ hasText: '周五锁定基金' }).click()
    const drawer = page.getByRole('dialog', { name: '基金估值详情' })
    await expect(drawer.getByText('持仓金额', { exact: true })).toBeVisible()
    await expect(drawer.getByText('持仓份额', { exact: true })).toBeVisible()
    const holdingDetails = drawer.getByRole('button', { name: '持仓明细', exact: true })
    await holdingDetails.click()
    const detailRows = drawer.getByRole('region', { name: '持仓明细' })
    await expect(detailRows.getByText('365 天')).toBeVisible()
    await expect(detailRows.getByText('1.4000')).toBeVisible()
    await holdingDetails.click()
    await expect(drawer.getByText('持仓成本', { exact: true })).toHaveCount(0)
    await drawer.getByRole('button', { name: '更多', exact: true }).click()
    const maintenance = drawer.getByRole('menuitem', { name: '维护跟踪基准', exact: true })
    await expect(maintenance).toHaveCount(role === 'admin' ? 1 : 0)
    if (role === 'admin') {
      await maintenance.click()
      const dialog = page.getByRole('dialog', { name: '维护跟踪基准', exact: true })
      await dialog.getByRole('button', { name: '改锚', exact: true }).click()
      await expect(dialog.getByRole('textbox', { name: '手动锚代码', exact: true })).toHaveValue('sh000300')
      await expect(dialog.getByText(/操作会影响所有账户/)).toBeVisible()
      await dialog.getByRole('button', { name: '关闭', exact: true }).click()
      await expect(dialog).toHaveCount(0)
    } else {
      await drawer.getByRole('button', { name: '更多', exact: true }).click()
    }
    await expect(drawer.getByText('行情与元信息', { exact: true })).toHaveCount(0)
    await expect(drawer.getByText('交易记录', { exact: true })).toBeVisible()
    await expect(drawer.getByRole('button', { name: '业绩走势', exact: true })).toBeVisible()
    await expect(drawer.getByRole('button', { name: '前十重仓', exact: true })).toBeVisible()
    expect(historyRequests).toBe(0)
    const explanation = drawer.getByText('估值误差', { exact: true })
    await explanation.focus()
    await page.keyboard.press('Enter')
    await expect(drawer.getByText('样本误差较大', { exact: true })).toBeVisible()
    const stamp = drawer.getByText('2026-09-04 16:14', { exact: true }).filter({ visible: true })
    await expect(stamp).toHaveCount(1)
    await expect(drawer.getByText('盘中估值时间', { exact: true })).toBeVisible()
    await expect(drawer.getByText('估值时间', { exact: true })).toHaveCount(0)
    await drawer.getByRole('button', { name: '前十重仓', exact: true }).click()
    await expect(drawer.getByText('估值时间', { exact: true })).toBeVisible()
    await expect(stamp).toHaveCount(1)
    await drawer.getByRole('button', { name: '我的收益', exact: true }).click()
    await expect(drawer.getByRole('button', { name: '改锚', exact: true })).toHaveCount(0)
    await expect(drawer.getByText('当前公式可用记录', { exact: true })).toHaveCount(0)
    await expect(drawer.getByRole('button', { name: '模型明细 · 候选与校准' })).toHaveCount(0)
    await expect.poll(() => historyRequests).toBe(1)
    await expect(drawer.getByText('历史有效误差记录', { exact: true })).toBeVisible()
    expect(await drawer.evaluate((el) => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    if (role === 'user') {
      await info.attach('fund-detail-essential', { body: await page.screenshot({ animations: 'disabled' }), contentType: 'image/png' })
      await page.screenshot({ path: `/tmp/fund-essential-${info.project.name}.png`, animations: 'disabled' })
    }
    await explanation.click()
    await expect(drawer.getByText('样本误差较大', { exact: true })).toHaveCount(0)
    await explanation.click()
    await expect(drawer.getByText('历史有效误差记录', { exact: true })).toBeVisible()
  })
}

// 展示账本独立于模型训练样本；原始零样本也能查看已配对的展示误差。
test('原始样本为零时仍显示展示误差记录', async ({ page }, info) => {
  await page.route('**/api/dashboard', (route) => route.fulfill({ json: {
    ...payload,
    valuation: { ...payload.valuation, funds: payload.valuation.funds.map((item) => item.code === '007280'
      ? { ...item, error_history_n: 0, accuracy: {
        sample_count: 0, last_error: null, mae_recent_5: null, bias_recent_5: null, worst_recent: 0,
      } }
      : item) },
  } }))
  await page.route('**/api/error-history*', (route) => route.fulfill({ json: { items: [{
    code: '007280', display: { history_preview: [{
      date: '2026-09-04', est_raw: 0.42, official: 0.3, diff: 0.12, source: '实时拟合',
    }] }, history_preview: [],
  }] } }))
  await page.goto('/')
  await gotoTab(page, info, '持仓')
  await page.locator(isMobileProject(info) ? '.fund-mlist .mrow-name' : '.fund-table .cell-name-tx')
    .filter({ hasText: '周五锁定基金' }).click()
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await drawer.getByText('估值误差', { exact: true }).click()
  await expect(drawer.getByText('最近 1 次展示误差', { exact: true })).toBeVisible()
  await expect(drawer.locator('.err-history-table')).toContainText('+0.12 pp')
  await expect(drawer.getByText(/暂无有效误差记录/)).toHaveCount(0)
})

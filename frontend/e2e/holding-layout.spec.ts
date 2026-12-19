import { expect, test } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'
import { gotoTab, isMobileProject } from './fixtures/nav'

test('互认资料保持展开时，滚到刚打开的误差或交易记录', async ({ page }, info) => {
  const code = '968998', name = '示例分派份额'
  await mockApi(page)
  await page.route('**/api/dashboard*', route => route.fulfill({ json: {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, funds: [fund(code, name, { region: 'MRF', daily_ready: true })] },
    portfolio: { ...dashboardPayload.portfolio, positions: [position(code, name, { daily_ready: true })] },
    watchlist: { funds: [{ code, name, has_position: true, market_group: '海外', region: 'MRF', daily_ready: true }] },
  } }))
  await page.route('**/api/funds/*/history', route => route.fulfill({ json: { code, history: [] } }))
  await page.goto('/')
  if (isMobileProject(info)) await page.locator('.mrow-name').tap()
  else await page.getByRole('button', { name: name + ' 详情' }).click()
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  const facts = drawer.getByText('份额资料与估值依据')
  await facts.click()
  for (const [section, body] of [['估值误差', '误差概览'], ['交易记录', '暂无交易记录']]) {
    await drawer.getByText(section, { exact: true }).click()
    await expect(drawer.getByText(body, { exact: true })).toBeInViewport()
    await expect(facts.locator('..')).toHaveAttribute('open', '')
    await expect(facts).not.toBeInViewport()
  }
})

test('紧凑列表可悬停查看标签和持有收益，点击这些区域仍进详情', async ({ page }, info) => {
  test.skip(isMobileProject(info), '带鼠标的窄桌面')
  await mockApi(page)
  const payload = structuredClone(dashboardPayload)
  Object.assign(payload.valuation.funds[0], { model_confidence: 'low', model_confidence_reason: '示例偏差' })
  await page.route('**/api/dashboard*', route => route.fulfill({ json: payload }))
  await page.setViewportSize({ width: 720, height: 820 })
  await page.goto('/')
  await page.getByLabel('列表视图').click()
  const row = page.locator('.mrow').filter({ has: page.locator('.tag-low') }).first()
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  for (const [selector, hint] of [['.tag-low', '示例偏差'], ['.mrow-holding', '仅使用官方净值']]) {
    const target = row.locator(selector)
    await target.scrollIntoViewIfNeeded()
    const hit = await target.evaluate(el => {
      const r = el.getBoundingClientRect()
      return document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2)?.closest('[title]')?.getAttribute('title')
    })
    expect(hit).toContain(hint)
    await target.hover()
    await target.click()
    await expect(drawer).toBeVisible()
    await drawer.locator('.drawer-close').click()
    await expect(drawer).toBeHidden()
  }
})

test('长名称、五位金额和分红缺口在持仓与市场卡内完整可读', async ({ page }, info) => {
  const mobile = isMobileProject(info)
  const name = '示例全球成长精选产业升级优质企业股票型发起式证券投资基金'
  const rows = [
    fund('990001', name, { market_group: '海外', confidence: 'low', est_source: '拟合(海外)' }),
    fund('990002', '示例指数', { market_group: 'A股' }),
    fund('968999', '示例互认', { market_group: '海外', daily_ready: true }),
  ]
  const payload = {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, funds: rows },
    watchlist: { funds: rows.map(({ code, name }) => ({ code, name, market_group: code === '990002' ? 'A股' : '海外', has_position: true })) },
    portfolio: { ...dashboardPayload.portfolio, positions: rows.map(({ code, name }) => position(code, name, {
      market_val: 20000, total_cost: 21500, shares: 12345.67, pnl_rate: -6.98,
      ...(code === '968999' ? { daily_ready: true, pnl_method: 'unavailable', pnl_fallback_reason: 'dividend_records_missing' } : {}),
    })) },
  }
  await mockApi(page)
  await page.route('**/api/dashboard', route => route.fulfill({ json: payload }))
  await page.goto('/')
  for (const [width, height] of mobile ? [[390, 844]] : [[1280, 800], [796, 627], [769, 627]]) {
    await page.setViewportSize({ width, height })
    await gotoTab(page, info, '持仓')
    if (!mobile) {
      await page.getByLabel('列表视图').click()
      const row = page.locator('.fund-row').filter({ hasText: name })
      const amount = row.locator('.col-market_val .cell-number')
      await expect(amount).toContainText('20,000.00')
      await expect.poll(() => row.evaluate(el => {
        const right = el.querySelector('.col-market_val .cell-number')!.getBoundingClientRect().right
        return el.querySelector('.col-act')!.getBoundingClientRect().left - right
      }), { message: '操作列不能挡住金额' }).toBeGreaterThanOrEqual(0)
      await expect(page.locator('.col-sel input').first()).toHaveCSS('color-scheme', 'dark')
    }
    await gotoTab(page, info, '汇总')
    const tag = page.locator('.sum-card-market .sum-pnl-partial').filter({ hasText: '分红待核对' })
    await expect(tag).toBeVisible()
    const gap = await tag.evaluate(el => el.closest('.sum-card-market')!.getBoundingClientRect().right - el.getBoundingClientRect().right)
    expect(gap).toBeGreaterThanOrEqual(4)
  }
  await page.locator('.user-trigger').click()
  await expect(page.getByRole('menu')).toContainText('当前版本 e2e')
  await page.keyboard.press('Escape')
  await gotoTab(page, info, '持仓')
  if (mobile) {
    await page.locator('.mobilebar').getByLabel('更多').tap()
    const settings = page.getByRole('dialog', { name: '设置' })
    await expect(settings).toBeVisible()
    await settings.locator('.drawer-close').tap()
    const row = page.locator('.mrow').filter({ hasText: name })
    await expect(row.locator('button button, [role="button"] button')).toHaveCount(0)
    await row.locator('.mrow-name').press('Space')
  } else {
    await page.locator('.cell-name-tx').filter({ hasText: name }).click()
  }
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await expect(drawer.locator('.drawer-hero')).toContainText('模型低可信')
  await expect(drawer.locator('.drawer-hero')).toContainText('海外走势模型')
  await expect(drawer).toContainText('12,345.67')
  await drawer.getByText('估值误差', { exact: true }).click()
  await expect(drawer.getByText('误差概览')).toBeInViewport()
  await expect(drawer.locator('.dt-tabs')).toBeInViewport()
})

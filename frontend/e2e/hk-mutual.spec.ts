import { expect, test } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'

for (const action of ['加自选', '加持仓']) {
  test('互认基金搜索后' + action, async ({ page }) => {
    const code = '968998'
    const name = '示例海外成长分派'
    const posts: unknown[] = []
    await mockApi(page)
    await page.route('**/api/fund-search*', route => route.fulfill({ json: { keyword: code, results: [
      { code, name, category: '香港互认基金 · 人民币', nav: '1.1000', nav_date: '2025-01-03' },
    ] } }))
    await page.route('**/api/funds/*/nav-history*', route => route.fulfill({ json: {
      code, nav_only: true, nav_list: [{ date: '2025-01-06', nav: 1.2345 }], summary: null, benchmark: null,
    } }))
    await page.route('**/api/funds', route => {
      if (route.request().method() !== 'POST') return route.fallback()
      posts.push(route.request().postDataJSON())
      return route.fulfill({ json: { ok: true } })
    })
    await page.goto('/')
    const search = page.getByRole('combobox')
    await search.click()
    await search.fill(code)
    const dd = page.locator('.searchadd-dd')
    await expect(dd).toContainText('香港互认基金 · 人民币')
    await dd.getByRole('button', { name: action + ' ' + name }).click()
    if (action === '加自选') {
      await expect(dd).toContainText('已自选')
      expect(posts).toEqual([{ code, name }])
    } else {
      const modal = page.locator('.modal')
      await expect(modal.getByTestId('setpos-nav')).toContainText('1.2345')
      await modal.getByLabel('持有金额(元)').fill('12345')
      await expect(modal.getByTestId('setpos-preview')).toContainText('10,000.00 份')
      await modal.getByRole('button', { name: '加入持仓' }).click()
      await expect(modal).toHaveCount(0)
      expect(posts).toEqual([expect.objectContaining({ code, name, shares: '10000.00' })])
    }
  })
}

test('人民币互认基金显示官方单价、持仓与未复权走势', async ({ page }, info) => {
  const code = '968998'
  const name = '示例海外成长分派'
  const day = '2025-01-06'
  await mockApi(page)
  const row = fund(code, name, {
    market_group: '海外', region: 'MRF', is_today_real: false, effective_date: '20250106',
    actual: { nav_only: true, date: day, nav: 1.2345, rate: null, ljjz: null },
    est_rate: null, est_nav: null, est_source: '官方', est_time: null,
    est_rate_high: null, est_rate_low: null, est_rate_band: null, candidates: [],
  })
  const holding = position(code, name, {
    shares: 100, nav: 1.2345, market_val: 123.45, total_cost: 100, cost: 1,
    pnl_rate: 0, pnl_method: 'unavailable', pnl_fallback_reason: 'dividend_records_missing',
    estimated_daily_pnl: null, estimated_daily_pnl_status: 'missing',
    official_nav_date: day, official_daily_pnl: null, official_daily_pnl_status: 'stale',
  })
  await page.route('**/api/dashboard*', (route) => route.fulfill({ json: {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, funds: [row] },
    watchlist: { funds: [{ code, name, has_position: true, market_group: '海外', region: 'MRF', tags: [] }] },
    portfolio: { ...dashboardPayload.portfolio, positions: [holding] },
  } }))
  await page.route('**/api/funds/*/nav-history*', (route) => route.fulfill({ json: {
    code, nav_only: true, date_range: '2025-01-03 ~ 2025-01-06',
    nav_list: [{ date: '2025-01-03', nav: 1.26 }, { date: day, nav: 1.2345 }],
    summary: null, benchmark: null,
  } }))
  await page.goto('/')
  if (info.project.name === 'mobile-chrome') {
    await page.locator('.mrow').filter({ hasText: name }).click()
  } else {
    await page.getByRole('button', { name: '示例海外成长分派 详情' }).click()
  }
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await expect(drawer.getByText('人民币单位净值 · 2025-01-06')).toBeVisible()
  await expect(drawer.getByText(/实收分红待核对/)).toBeVisible()
  await expect(drawer.getByText('暂不计算今日收益')).toBeVisible()
  await expect(drawer.getByRole('button', { name: '调整', exact: true })).toBeVisible()
  await expect(drawer.getByRole('button', { name: '买入' })).toHaveCount(0)
  await drawer.getByRole('button', { name: '净值走势' }).click()
  await expect(drawer.getByRole('img', { name: '单位净值走势' })).toBeVisible()
  const slider = drawer.getByRole('slider', { name: '逐日查看单位净值' })
  await expect(slider).toHaveAttribute('aria-valuetext', /1.2345 元/)
  await slider.press('Home')
  await expect(slider).toHaveAttribute('aria-valuetext', /1.2600 元/)
  await expect(drawer.locator('.navtable').getByText('日收益')).toHaveCount(0)
  await expect(drawer.locator('.navtable').getByText('1.2345')).toBeVisible()
  expect(await drawer.locator('.navchart').evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
})

test('互认目录可继续加载并选择下一页份额', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/fund-search*', (route) => {
    const offset = new URL(route.request().url()).searchParams.get('offset')
    const results = offset === '1' ? [{ code: '968997', name: '示例第二页' }] : [{ code: '968998', name: '示例第一页' }]
    return route.fulfill({ json: { keyword: '香港互认', results, total: 2 } })
  })
  await page.goto('/')
  const search = page.getByRole('combobox')
  await search.fill('香港互认')
  const dd = page.locator('.searchadd-dd')
  await dd.getByRole('button', { name: /加载更多互认基金/ }).click()
  await expect(dd.getByRole('button', { name: '加自选 示例第二页' })).toBeVisible()
  await expect(dd.getByText('示例第一页')).toBeVisible()
  await expect(dd.getByRole('button', { name: /加载更多互认基金/ })).toHaveCount(0)
})

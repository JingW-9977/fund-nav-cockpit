import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'

test('净值落后时展示实际取价日和账本日期', async ({ page }) => {
  await mockApi(page)
  const dashboard = structuredClone(dashboardPayload)
  Object.assign(dashboard.valuation.funds[0], {
    nav_lag_ledger_date: '2026-05-29', est_rate: null, est_nav: null, is_today_real: false,
  })
  await page.route('**/api/dashboard', route => route.fulfill({ json: dashboard }))
  await page.goto('/')
  const notice = page.getByRole('status').filter({ hasText: '净值日期落后' })
  await expect(notice).toBeVisible()
  await expect(notice).toContainText('账本已到 2026-05-29，市值暂按 2026-05-27 的净值 1.5 显示')
})

for (const [status, label] of [
  ['expired', '净值已过期'], ['withdrawn', '净值待核实'], ['missing', '暂无可用净值'],
] as const) {
  test(`${label}时保留持仓，区分参考市值和未计价`, async ({ page }) => {
    await mockApi(page)
    const dashboard = structuredClone(dashboardPayload)
    dashboard.valuation.funds.length = dashboard.watchlist.funds.length = dashboard.portfolio.positions.length = 1
    const priced = status !== 'missing'
    const fund = dashboard.valuation.funds[0]
    Object.assign(fund, {
      nav_reference_status: status, actual: priced ? { date: '2026-05-27', nav: 2 } : null,
      est_rate: null, est_nav: null, est_source: null, is_today_real: false,
    })
    Object.assign(dashboard.portfolio.positions[0], {
      nav: priced ? 2 : null, market_val: priced ? 200 : null, shares: 100, total_cost: 100,
      holding_pnl_amount: null, pnl_method: 'unavailable', est_rate: null, is_today_real: false,
    })
    Object.assign(dashboard.portfolio.summary, { total_market: priced ? 200 : 0, total_cost: priced ? 100 : 0 })
    await page.route('**/api/dashboard', route => route.fulfill({ json: dashboard }))
    await page.goto('/')
    const notice = page.getByRole('status').filter({ hasText: label })
    await expect(notice).toContainText(priced ? '市值暂按 2026-05-27 的净值 2 显示' : '份额已保留')
    if (status === 'withdrawn') await expect(notice).toContainText('暂不计持有收益')
    await expect(page.locator('.mrow-name:visible,.fc-name:visible,.cell-name-tx:visible').filter({ hasText: fund.name }).first()).toBeVisible()
    await expect(page.locator('.returns-overview-total strong:visible,.asset-val-sm:visible').first()).toHaveText(priced ? '200.00' : '—')
  })
}

test('多只持仓的净值提示合为一条，展开可核对明细，不计纯自选', async ({ page }) => {
  await mockApi(page)
  const dashboard = structuredClone(dashboardPayload)
  const [withdrawn, expired, watch] = dashboard.valuation.funds
  Object.assign(withdrawn, { nav_reference_status: 'withdrawn' })
  Object.assign(expired, { nav_reference_status: 'expired' })
  Object.assign(watch, { nav_lag_ledger_date: '2026-05-29' })
  dashboard.portfolio.positions.length = 2
  dashboard.watchlist.funds[2].has_position = false
  await page.route('**/api/dashboard', route => route.fulfill({ json: dashboard }))
  await page.goto('/')
  const notice = page.getByRole('status').filter({ hasText: /净值待核实|净值已过期|净值日期落后/ })
  await expect(notice).toHaveCount(1)
  const summary = notice.locator('summary')
  await expect(summary).toContainText('2 只持仓')
  await expect(summary).toContainText('1 只净值待核实')
  const first = notice.getByText(`${withdrawn.name} · 净值待核实`)
  await expect(first).toBeHidden()
  await summary.click()
  await expect(first).toBeVisible()
  await expect(notice.getByText(`${expired.name} · 净值已过期`)).toBeVisible()
  await expect(notice).toContainText('市值暂按 2026-05-27 的净值')
  await expect(notice).not.toContainText(watch.name)
  await summary.press('Enter')
  await expect(first).toBeHidden()
})

test('撤回净值在持仓页提示成交日，核对前不自动确认', async ({ page }) => {
  await mockApi(page)
  const dashboard = structuredClone(dashboardPayload)
  Object.assign(dashboard.watchlist.funds[0], {
    cost_review: { deferred: [], late: [], retracted: ['2026-08-04'], revision: 'd'.repeat(64) },
  })
  await page.route('**/api/dashboard', route => route.fulfill({ json: dashboard }))
  await page.goto('/')
  await expect(page.getByText(/2026-08-04 的成交净值已撤回/)).toBeVisible()
  await page.getByRole('button', { name: '核对持仓' }).click()
  await expect(page.getByText(/对照渠道流水核实成交日/)).toBeVisible()
  await expect(page.getByRole('checkbox', { name: /已逐日核对买卖流水/ })).not.toBeChecked()
})

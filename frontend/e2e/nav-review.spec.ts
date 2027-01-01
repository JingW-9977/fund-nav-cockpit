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

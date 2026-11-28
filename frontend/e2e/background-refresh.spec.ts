import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi, portfolioReturnsPayload } from './fixtures/funds'
import { gotoSummary } from './fixtures/nav'
import { expectNoHorizontalOverflow } from './fixtures/overflow'

test('后台冷启动自动恢复，旧快照显示更新时间且页面仍可操作', async ({ page }, testInfo) => {
  await mockApi(page)
  let ready = false
  let returnsReady = false
  let fresh = false
  let dashboardCalls = 0
  const returnsPhases = { loading: 0, refreshing: 0, fresh: 0 }
  const refresh = { state: 'refreshing', computed_at: '2026-09-09T09:00:00Z', age_ms: 15000, retry_after_ms: 2000 }
  const errors: string[] = []
  page.on('pageerror', (error) => errors.push(error.message))
  await page.route('**/api/dashboard', async (route) => {
    dashboardCalls += 1
    if (!ready) {
      await route.fulfill({ status: 202, json: { status: 'refreshing', retry_after_ms: 2000 } })
      return
    }
    await route.fulfill({ json: { ...dashboardPayload, refresh: { ...refresh, state: fresh ? 'fresh' : 'refreshing' } } })
  })
  await page.route('**/api/portfolio/returns?*', async (route) => {
    if (!returnsReady) {
      returnsPhases.loading += 1
      await route.fulfill({ status: 202, json: { status: 'refreshing', retry_after_ms: 2000 } })
      return
    }
    returnsPhases[fresh ? 'fresh' : 'refreshing'] += 1
    const scope = new URL(route.request().url()).searchParams.get('scope') ?? 'all'
    await route.fulfill({ json: { ...portfolioReturnsPayload, scope, refresh: { ...refresh, state: fresh ? 'fresh' : 'refreshing' } } })
  })
  await page.goto('/')
  await gotoSummary(page, testInfo)
  await expect(page.getByRole('status', { name: '正在加载汇总' })).toBeVisible()
  await expect(page.locator('.fc-refresh-status')).toHaveText('后台更新中')
  await page.locator('.fc-refresh').click()
  await expect(page.locator('.fc-refresh')).toBeEnabled()
  // v1.12.41:两次 202 轮询之间骨架与行情条占位常驻，不换成「暂无汇总数据」
  await expect(page.getByRole('status', { name: '正在加载汇总' })).toBeVisible()
  await expect(page.locator('.mkt-bar-placeholder')).toBeVisible()
  await expect(page.getByText('暂无汇总数据')).toHaveCount(0)
  ready = true
  await expect(page.getByTestId('portfolio-returns-chart')).toBeVisible({ timeout: 7000 })
  await expect(page.locator('.returns-overview-empty-plot')).toContainText('加载中')
  returnsReady = true
  await expect(page.locator('.returns-page-status')).toBeVisible({ timeout: 7000 })
  await expect(page.locator('.returns-page-status')).toContainText('数据时间')
  // v1.12.22:行情条下的常驻状态行已取消，刷新进度只在顶栏刷新钮显示
  await expect(page.locator('.page-refresh-status')).toHaveCount(0)
  await expect(page.locator('.fc-refresh-status')).toHaveText('后台更新中')
  await expectNoHorizontalOverflow(page)
  await page.getByRole('button', { name: '收益明细', exact: true }).click()
  await expect(page.getByTestId('portfolio-returns-detail')).toBeVisible()
  const detailStatus = page.getByTestId('portfolio-returns-detail').locator('.returns-page-status')
  await expect(detailStatus).toContainText('数据时间')
  // 使用布局高度，避免弹层入场缩放动画影响屏幕矩形的小数值。
  const statusHeight = await detailStatus.evaluate((element) => (element as HTMLElement).offsetHeight)
  expect(statusHeight).toBeGreaterThan(0)
  fresh = true
  // D11(v1.12.21):冷启动期间点过刷新，本轮重算发布后补一句结论，3 秒后消失
  await expect(page.locator('.fc-refresh-status')).toHaveText(/^已更新/, { timeout: 7000 })
  await expect(page.locator('.fc-refresh-status')).toBeEmpty({ timeout: 7000 })
  await expect(page.getByTestId('portfolio-returns-chart').locator('.returns-page-status')).toBeEmpty({ timeout: 7000 })
  await expect(detailStatus).toBeEmpty({ timeout: 7000 })
  expect(await detailStatus.evaluate((element) => (element as HTMLElement).offsetHeight)).toBe(statusHeight)
  expect(dashboardCalls).toBeGreaterThanOrEqual(3)
  // 轮询次数随调度与缓存复用变化；核验三种响应均被消费，而非固定请求数。
  expect(returnsPhases.loading).toBeGreaterThan(0)
  expect(returnsPhases.refreshing).toBeGreaterThan(0)
  expect(returnsPhases.fresh).toBeGreaterThan(0)
  expect(errors).toEqual([])
})

test('持仓失效时清除金额但保留收益明细和筛选，后台完成后恢复', async ({ page }, testInfo) => {
  await mockApi(page)
  let pending = false
  let pendingCalls = 0
  await page.route('**/api/dashboard', async (route) => {
    if (pending) {
      pendingCalls += 1
      await route.fulfill({ status: 202, json: { status: 'refreshing' } })
    } else await route.fulfill({ json: dashboardPayload })
  })
  await page.goto('/')
  await gotoSummary(page, testInfo)
  await page.getByRole('button', { name: '收益明细', exact: true }).click()
  const detail = page.getByTestId('portfolio-returns-detail')
  await detail.getByRole('button', { name: '7日', exact: true }).click()
  pending = true
  // 模拟持仓写入后的主刷新；保持现有弹层，避免请求成功之前就丢掉筛选。
  await page.evaluate(() => document.querySelector<HTMLButtonElement>('.fc-refresh')?.click())
  await expect(detail).toBeVisible()
  await expect(detail.getByRole('button', { name: '7日', exact: true })).toHaveAttribute('aria-pressed', 'true')
  await expect(page.locator('.returns-overview-total strong')).toHaveText('—')
  await expect(page.getByRole('status', { name: '正在加载汇总' })).toHaveCount(0)
  await expect(page.locator('.toolbar')).toHaveCount(0)
  await expect(page.locator('.skel-table, .skel-card')).toHaveCount(0)
  // v1.12.41:重算期间汇总区持续「更新中」(跨过下一轮 2s 轮询),不出「暂无汇总数据 + 重试」
  const updating = page.locator('[role="status"][aria-label="汇总数据更新中"]')
  await expect(updating).toContainText('汇总更新中')
  const callsBefore = pendingCalls
  await expect.poll(() => pendingCalls, { timeout: 7000 }).toBeGreaterThan(callsBefore)
  await expect(page.locator('.fc-refresh')).toBeEnabled()
  await expect(updating).toContainText('汇总更新中')
  await expect(page.getByText('暂无汇总数据')).toHaveCount(0)
  pending = false
  await expect(page.locator('.returns-overview-total strong')).not.toHaveText('—', { timeout: 7000 })
  await expect(detail).toBeVisible()
  await expect(detail.getByRole('button', { name: '7日', exact: true })).toHaveAttribute('aria-pressed', 'true')
})

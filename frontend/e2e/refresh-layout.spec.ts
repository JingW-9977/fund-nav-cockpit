import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'

// v1.12.10:状态文字悬浮在按钮左侧(不占布局)。除按钮各状态不位移外,再守住三件事:
//   ① 按钮始终紧贴右侧第一个可见工具(桌面主题切换 / 手机用户菜单,顶栏 gap 8px);
//   ② 状态文字不盖到左侧品牌;③ 手机(320px)也能看到「已更新 / 数据未变」结果(不再 visibility:hidden)。
test('刷新各状态顶栏按钮不位移、紧贴右侧工具、文字不盖品牌、页面不横向溢出', async ({ page }, testInfo) => {
  await mockApi(page)
  await page.goto('/')
  await expect(page.locator('.header-refresh-slot .fc-refresh')).toHaveAttribute('aria-label', /页面数据截至/)
  let count = 0
  let finishRefresh: (() => void) | undefined
  await page.route('**/api/dashboard', async (route) => {
    count += 1
    if (count === 1) await new Promise<void>((resolve) => { finishRefresh = resolve })
    if (count === 2) {
      await route.fulfill({ status: 500, json: { detail: 'simulated failure' } })
      return
    }
    await route.fulfill({ json: dashboardPayload })
  })
  const refresh = page.locator('.header-refresh-slot .fc-refresh')
  await expect(refresh).toBeVisible()
  const coords = () => page.evaluate(() => {
    const btn = document.querySelector('.header-refresh-slot .fc-refresh')!.getBoundingClientRect()
    let next = document.querySelector('.header-refresh-slot')!.nextElementSibling
    while (next && next.getBoundingClientRect().width === 0) next = next.nextElementSibling
    const status = document.querySelector('.fc-refresh-status')
    return {
      buttonX: btn.x,
      gapToNextTool: next ? next.getBoundingClientRect().left - btn.right : null,
      statusLeft: status?.textContent ? status.getBoundingClientRect().left : null,
      brandRight: document.querySelector('.brand')!.getBoundingClientRect().right,
      scrollWidth: document.documentElement.scrollWidth,
      viewportWidth: document.documentElement.clientWidth,
    }
  })
  const expectTight = (c: Awaited<ReturnType<typeof coords>>) => {
    expect(c.gapToNextTool).not.toBeNull()
    expect(c.gapToNextTool!).toBeLessThanOrEqual(8.5)
    if (c.statusLeft != null) expect(c.statusLeft).toBeGreaterThanOrEqual(c.brandRight)
  }
  const idle = await coords()
  expectTight(idle)
  await refresh.click()
  await expect(refresh).toHaveAttribute('aria-busy', 'true')
  const busy = await coords()
  expectTight(busy)
  expect(busy.buttonX).toBe(idle.buttonX)
  expect(busy.scrollWidth).toBeLessThanOrEqual(busy.viewportWidth)
  finishRefresh?.()
  await expect(refresh).toHaveAttribute('aria-busy', 'false')
  await expect(page.locator('.fc-refresh-status')).toContainText(/已更新|数据未变/)
  await expect(page.locator('.fc-refresh-status')).toBeVisible()
  const updated = await coords()
  expectTight(updated)
  expect(updated.buttonX).toBe(idle.buttonX)
  expect(updated.scrollWidth).toBeLessThanOrEqual(updated.viewportWidth)
  await refresh.click()
  await expect(page.locator('.fc-refresh-status')).toHaveText('失败')
  const failed = await coords()
  expectTight(failed)
  expect(failed.buttonX).toBe(idle.buttonX)
  expect(failed.scrollWidth).toBeLessThanOrEqual(failed.viewportWidth)
  if (testInfo.project.name === 'mobile-chrome') {
    await page.setViewportSize({ width: 320, height: 844 })
    const narrowFailed = await coords()
    expectTight(narrowFailed)
    expect(narrowFailed.scrollWidth).toBeLessThanOrEqual(narrowFailed.viewportWidth)
    await refresh.click()
    await expect(page.locator('.fc-refresh-status')).toHaveText(/^(已更新|数据未变)$/)
    await expect(page.locator('.fc-refresh-status')).toBeVisible()
    const narrowRecovered = await coords()
    expectTight(narrowRecovered)
    expect(narrowRecovered.buttonX).toBe(narrowFailed.buttonX)
    expect(narrowRecovered.scrollWidth).toBeLessThanOrEqual(narrowRecovered.viewportWidth)
  }
})

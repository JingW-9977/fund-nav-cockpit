import { expect, test, type Locator, type Page } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { desktopOnly, mobileOnly } from './fixtures/project'

const NAV_HISTORY = {
  code: '000001',
  nav_list: [
    { date: '2026-05-01', nav: 2.0234, daily_return_pct: null, return_pct: 0 },
    { date: '2026-05-15', nav: 1.9532, daily_return_pct: 0.830286, return_pct: 0.830286 },
    { date: '2026-06-01', nav: 2.1042, daily_return_pct: 7.730903, return_pct: 8.625377 },
  ],
  date_range: '2026-05-01 ~ 2026-06-01',
  count: 3,
  period_complete: false,
  target_date: '2026-03-01',
  summary: {
    start_date: '2026-05-01',
    end_date: '2026-06-01',
    fund_return_pct: 8.625377,
    benchmark_return_pct: 5.25,
    excess_return_pp: 3.375377,
    total_return: true,
    period_complete: false,
  },
  benchmark: {
    code: 'H00852',
    name: '中证1000全收益指数',
    total_return: true,
    points: [
      { date: '2026-05-01', close: 8000, return_pct: 0 },
      { date: '2026-05-18', close: 8176, return_pct: 2.2 },
      { date: '2026-06-01', close: 8420, return_pct: 5.25 },
    ],
  },
}

async function openChart(page: Page, mobile: boolean) {
  await page.goto('/')
  if (mobile) {
    await page.locator('.mrow').filter({ hasText: '华夏成长' }).click()
  } else {
    await page.getByRole('button', { name: '华夏成长 详情' }).click()
  }
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await drawer.getByRole('button', { name: '业绩走势' }).click()
  await expect(drawer.locator('.navchart-plot')).toBeVisible()
  return drawer
}

async function expectTotalReturnContract(drawer: Locator) {
  await expect(drawer.getByText('中证1000全收益指数').first()).toBeVisible()
  await expect(drawer.getByText('+3.38个百分点')).toBeVisible()
  await expect(drawer.getByText('历史不足，按可用共同区间展示')).toBeVisible()
  await expect(drawer.locator('.navtable').getByText('日收益')).toBeVisible()
  await expect(drawer.getByText('+0.83%').first()).toBeVisible()
  const fits = await drawer.locator('.navchart').evaluate(
    (element) => element.scrollWidth <= element.clientWidth + 1,
  )
  expect(fits).toBe(true)
}

test.describe('业绩走势复权总收益浏览器契约', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
    await page.route('**/api/funds/*/nav-history*', async (route) => {
      await route.fulfill({ json: NAV_HISTORY })
    })
  })

  test('desktop: 动态全收益基准、超额与区间提示完整显示', async ({ page }, testInfo) => {
    desktopOnly(testInfo)
    const drawer = await openChart(page, false)
    await expectTotalReturnContract(drawer)

    const periods = drawer.locator('.navchart-head .seg button')
    await expect(periods).toHaveCount(6)
    const boxes = await periods.evaluateAll((buttons) => buttons.map((button) => {
      const box = button.getBoundingClientRect()
      return { top: Math.round(box.top), bottom: Math.round(box.bottom), whiteSpace: getComputedStyle(button).whiteSpace }
    }))
    expect(new Set(boxes.map((box) => box.top)).size).toBe(2)
    expect(boxes.slice(0, 3).every((box) => box.top === boxes[0].top)).toBe(true)
    expect(boxes.slice(3).every((box) => box.top === boxes[3].top)).toBe(true)
    expect(boxes.every((box) => box.whiteSpace === 'nowrap')).toBe(true)
    const stateTop = await drawer.locator('.navchart-head-state').evaluate((element) => Math.round(element.getBoundingClientRect().top))
    expect(stateTop).toBeGreaterThanOrEqual(Math.max(...boxes.map((box) => box.bottom)))
  })

  test('mobile: 390px 抽屉内不横向溢出', async ({ page }, testInfo) => {
    mobileOnly(testInfo)
    const drawer = await openChart(page, true)
    await expectTotalReturnContract(drawer)
  })
})

import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi, portfolioReturnsPayload } from './fixtures/funds'
import { desktopOnly } from './fixtures/project'

// 业务时间统一按北京时间:换浏览器时区后，指数条、行情延迟、刷新按钮、汇总栏与收益走势的时间文字逐字相同。
// 各时区用固定时钟:北京 2026-12-25 00:05:09，纽约仍是 24 日 11:05。
const LOCAL_HOUR: Record<string, number> = { 'Asia/Shanghai': 0, 'America/New_York': 11, UTC: 16 }
const COMPUTED_AT = '2026-12-24T16:05:09Z'
const dashboard = {
  ...dashboardPayload,
  refresh: { state: 'fresh', computed_at: COMPUTED_AT, rebuilt_at: COMPUTED_AT, age_ms: 0, retry_after_ms: 0, layer: 'cycle' },
  valuation: {
    ...dashboardPayload.valuation,
    snapshot: { as_of: '2026-12-24T16:00:09+00:00', age_ms: 300_000, seq: 1, source: 'stream', stale: true, degraded: false },
    market_times: {
      cn: { status: '交易中', text: '', indices: [{ name: '上证指数', price: 3024.1, change_pct: -0.8, date: '2026-12-25' }] },
      us: { status: '交易中', text: '', indices: [{ name: '纳斯达克', price: 15990, change_pct: 1.1, date: '2026-12-24' }] },
      as_of: '2026-12-25T00:05:09+08:00',
    },
  },
}

test('上海、纽约、UTC 三种浏览器时区显示同一北京时间', async ({ browser }, testInfo) => {
  desktopOnly(testInfo, '时间文字与视口无关，桌面跑一遍即可')
  const seen: Record<string, (string | null)[]> = {}
  for (const [timezoneId, hour] of Object.entries(LOCAL_HOUR)) {
    const context = await browser.newContext({ timezoneId, locale: 'zh-CN' })
    const page = await context.newPage()
    await page.clock.setFixedTime(new Date(COMPUTED_AT))
    await mockApi(page)
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: dashboard }))
    await page.route('**/api/portfolio/returns?*', (route) => route.fulfill({ json: {
      ...portfolioReturnsPayload, refresh: { state: 'refreshing', computed_at: COMPUTED_AT, age_ms: 0, retry_after_ms: 30_000 },
    } }))
    await page.goto('/')
    expect(await page.evaluate(() => new Date().getHours())).toBe(hour)
    const updated = page.locator('.mkt-updated')
    await expect(updated).toHaveText('截至 00:05:09')
    await expect(updated).toHaveAttribute('title', /页面数据计算时间 12-25 00:05:09/)
    const refresh = page.locator('.fc-refresh')
    await expect(refresh).toHaveAttribute('aria-label', '刷新 · 页面数据截至 00:05:09')
    await expect(page.locator('.mkt-alert')).toHaveAttribute('title', /（00:05:09）.*行情快照 00:00:09/)
    // 报价日是市场当地日期，原样显示；只有「是不是今天」按北京日期判断
    await expect(page.locator('.mkt-group-date')).toHaveText(['12-24'])
    await page.getByRole('button', { name: '汇总' }).first().click()
    const overview = page.getByTestId('portfolio-returns-chart')
    await expect(overview).toContainText('数据时间 00:05:09')
    seen[timezoneId] = await Promise.all([
      page.locator('.mkt-bar').innerText(), page.locator('.mkt-alert').getAttribute('title'), overview.innerText(),
    ])
    await context.close()
  }
  expect(seen['America/New_York']).toEqual(seen['Asia/Shanghai'])
  expect(seen.UTC).toEqual(seen['Asia/Shanghai'])
})

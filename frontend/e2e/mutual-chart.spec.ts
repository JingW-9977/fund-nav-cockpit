import { expect, test } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'
import { isMobileProject } from './fixtures/nav'

test('互认六档使用完整日期轴，断点、单位净值、同日参照和触控互不串用', async ({ page }, info) => {
  const code = '968998', name = '示例人民币分派'
  const ranges = [
    ['近1月', 30, '2026-05-01'], ['近3月', 90, '2026-03-01'], ['近6月', 180, '2025-12-01'],
    ['近1年', 365, '2025-06-01'], ['近3年', 1095, '2023-06-01'], ['成立来', 0, '2020-04-01'],
  ] as const
  await mockApi(page)
  await page.route('**/api/dashboard*', route => route.fulfill({ json: {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, funds: [fund(code, name, { region: 'MRF', daily_ready: true })] },
    portfolio: { ...dashboardPayload.portfolio, positions: [position(code, name, { daily_ready: true })] },
    watchlist: { funds: [{ code, name, has_position: true, market_group: '海外', daily_ready: true }] },
  } }))
  await page.route('**/api/funds/*/nav-history*', route => {
    const days = Number(new URL(route.request().url()).searchParams.get('days'))
    const start = ranges.find(r => r[1] === days)![2], end = '2026-06-01'
    const split = days === 0
    const points = [
      { date: start, nav: 1, daily_return_pct: null, return_pct: 0, segment_start: start },
      { date: '2026-05-07', nav: 1.1, daily_return_pct: 10, return_pct: 10, segment_start: start },
      { date: '2026-05-14', nav: 1.2, daily_return_pct: split ? null : 9.09, return_pct: split ? 0 : 20,
        segment_start: split ? '2026-05-14' : start },
      { date: end, nav: 1.32, daily_return_pct: 10, return_pct: split ? 10 : 32,
        segment_start: split ? '2026-05-14' : start },
    ]
    return route.fulfill({ json: {
      code, date_range: start + ' ~ ' + end, nav_list: points, raw_nav_list: points,
      period_complete: !split, unverified_count: split ? 1 : 0,
      summary: split ? null : { start_date: start, end_date: end, fund_return_pct: 32,
        period_complete: true, benchmark_return_pct: 30, reference_difference_pp: 2 },
      benchmark: split ? null : { kind: 'price_reference', name: '示例参照',
        points: [{ date: start, return_pct: 0, close: 100 }, { date: end, return_pct: 30, close: 130 }] },
    } })
  })
  await page.goto('/')
  if (isMobileProject(info)) await page.locator('.mrow-name').tap()
  else await page.getByRole('button', { name: name + ' 详情' }).click()
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await drawer.getByRole('button', { name: '净值走势' }).click()
  const chart = drawer.locator('.navchart')
  for (const [label, days, start] of ranges) {
    const button = chart.getByRole('button', { name: label, exact: true })
    await button.click()
    await expect(button).toHaveAttribute('aria-pressed', 'true')
    await expect(chart.locator('.navchart-foot')).toContainText(start + ' ~ 2026-06-01')
    await expect(chart.locator('polygon')).toHaveCount(days ? 1 : 2)
    if (days) await expect(chart.locator('.navchart-summary')).toContainText('与参照相差 +2.00个百分点')
    else {
      await expect(chart).toContainText('缺口处断开')
      await expect(chart.locator('.navchart-summary')).toHaveCount(0)
      await expect(chart.locator('polyline')).toHaveCount(2)
    }
    await chart.getByRole('button', { name: '单位净值' }).click()
    await expect(chart.locator('polyline')).toHaveCount(1)
    const slider = chart.getByRole('slider')
    await slider.press('Home')
    await expect(slider).toHaveAttribute('aria-valuetext', new RegExp(start + '，单位净值'))
    if (isMobileProject(info)) await slider.tap({ position: { x: 10, y: 50 } })
    await expect(chart.locator('.navchart-summary')).toHaveCount(0)
    expect(await chart.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1)
    await chart.getByRole('button', { name: '含分红收益' }).click()
  }
})

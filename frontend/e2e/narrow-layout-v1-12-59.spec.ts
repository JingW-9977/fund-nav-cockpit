import { expect, test, type Page } from '@playwright/test'
import { dashboardPayload, fund, mockApi } from './fixtures/funds'
import { gotoSummary, gotoTab } from './fixtures/nav'
import { mobileOnly } from './fixtures/project'

 
// (诊断抽屉窄屏两项随 v1.12.60 删除误差诊断一并移除。)

async function routeDashboard(page: Page, patch: Record<string, unknown>) {
  await page.route('**/api/dashboard', (route) => route.fulfill({ json: { ...dashboardPayload, ...patch } }))
}

function watchFunds(n: number) {
  return Array.from({ length: n }, (_, i) => {
    const code = String(600000 + i)
    return { code, name: `自选基金${i + 1}` }
  })
}

test.describe('自选列表', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
    const extra = watchFunds(27)
    await routeDashboard(page, {
      valuation: { ...dashboardPayload.valuation, funds: [
        ...dashboardPayload.valuation.funds,
        ...extra.map((f, i) => fund(f.code, f.name, { est_rate: (i % 7) - 3, region: 'A', market_group: 'A股' })),
      ] },
      watchlist: { funds: [
        ...dashboardPayload.watchlist.funds,
        ...extra.map((f) => ({ code: f.code, name: f.name, region: 'A', market_group: 'A股', has_position: false,
          algo_id: null, desc: '', tags: [], group: '', dca: null })),
      ] },
    })
  })

  test('加载全部后切到汇总再回来，仍显示全部', async ({ page }, info) => {
    mobileOnly(info)
    await page.goto('/')
    await gotoTab(page, info, '自选')
    const rows = page.locator('.fund-mlist .mrow')
    await expect(rows).toHaveCount(20)
    await page.locator('.load-more-btn').click()
    await expect(rows).toHaveCount(27)
    await expect(page.locator('.load-more-btn')).toHaveCount(0)
    await gotoSummary(page, info)
    await gotoTab(page, info, '自选')
    await expect(rows).toHaveCount(27)
    const names = await rows.locator('.mrow-name').allTextContents()
    expect(new Set(names).size).toBe(27)
  })

  test('零份额自选:持仓类排序项置灰并写明原因', async ({ page }, info) => {
    mobileOnly(info)
    await page.goto('/')
    await gotoTab(page, info, '自选')
    await page.locator('.sortchip').first().click()
    const sheet = page.locator('.sortsheet')
    for (const label of ['持有收益', '持仓金额', '持仓占比', '收益误差']) {
      const row = sheet.getByRole('button', { name: new RegExp(`^${label}`) })
      await expect(row).toBeDisabled()
      await expect(row.locator('.sortsheet-note')).toContainText('暂无可比较数据')
    }
    await expect(sheet.getByRole('button', { name: /^涨跌幅/ })).toBeEnabled()
  })

  test('行末 ⋯ 视觉 34px,四个方向外扩 4px 仍命中(持仓 / 自选行)', async ({ page }, info) => {
    mobileOnly(info)
    for (const width of [320, 390]) {
      await page.setViewportSize({ width, height: 800 })
      await page.goto('/')
      for (const tab of ['持仓', '自选'] as const) {
        await gotoTab(page, info, tab)
        const more = page.locator('.fund-mlist .mrow-more').first()
        const box = (await more.boundingBox())!
        expect(box.width).toBeLessThanOrEqual(35)
        const hits = await page.evaluate((b) => [
          [b.x - 4, b.y + b.height / 2],
          [b.x + b.width + 4, b.y + b.height / 2],
          [b.x + b.width / 2, b.y - 4],
          [b.x + b.width / 2, b.y + b.height + 4],
        ].map(([x, y]) => !!document.elementFromPoint(x, y)?.closest('.mrow-more')), box)
        expect(hits, `${width}px ${tab}`).toEqual([true, true, true, true])
      }
    }
  })
})

import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { isMobileProject } from './fixtures/nav'

// 删除请求没收到回应时:提示正在核对 → 只读核对实际列表 → 按真实结果说明；全程只发一次删除请求。
const CODES = dashboardPayload.portfolio.positions.map((p: { code: string }) => p.code)
const TARGET = { code: '000001', name: '华夏成长' }

for (const removed of [true, false]) {
  test(`详情页删除断网：核对后${removed ? '确认已删除' : '说明仍在列表'}，不重发删除`, async ({ page }, testInfo) => {
    await mockApi(page)
    let deletes = 0
    let release = () => {}
    const listed = new Promise<void>((resolve) => { release = resolve })
    await page.route(`**/api/funds/${TARGET.code}`, async (route) => {
      if (route.request().method() !== 'DELETE') return route.fallback()
      deletes += 1
      await route.abort('connectionreset')
    })
    await page.route('**/api/funds', async (route) => {
      await listed
      await route.fulfill({ json: { funds: CODES.filter((code: string) => !removed || code !== TARGET.code).map((code: string) => ({ code })) } })
    })
    await page.goto('/')
    if (isMobileProject(testInfo)) await page.locator('.mrow', { hasText: TARGET.name }).first().click()
    else await page.getByRole('button', { name: `${TARGET.name} 详情` }).click()
    await page.locator('.drawer-more-wrap > button').click()
    await page.getByRole('menuitem', { name: '删除基金' }).click()
    const modal = page.getByRole('dialog', { name: '删除基金' })
    await modal.getByRole('button', { name: '确认删除' }).click()
    await expect(modal.getByText('删除结果尚未确认，正在重新核对')).toBeVisible()
    await expect(modal.getByRole('button', { name: '删除中…' })).toBeDisabled()
    release()
    if (removed) {
      await expect(modal).toHaveCount(0)
      await expect(page.locator('.drawer')).toHaveCount(0)
    } else {
      await expect(modal.getByText(`核对时「${TARGET.name}」仍在列表中，请稍后刷新再看，确认未删除再重试`)).toBeVisible()
      await expect(modal.getByRole('button', { name: '确认删除' })).toBeEnabled()
    }
    await expect(page.getByText('删除失败')).toHaveCount(0)
    expect(deletes).toBe(1)
  })
}

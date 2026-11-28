import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { desktopOnly } from './fixtures/project'
import { isMobileProject } from './fixtures/nav'

// v1.8.5:BuyModal 「待结算(只填金额)」模式 —— 申购下单当天还没出净值时也能录,
// 后端 buy_fund_entry 按 amount 分流入 pending_buys 队列,等官净公布由 monitor 自动算份额落账
// (对称 sell 的 pending_sells「留空净值 → 等净值自动结算」路径)。
// 本 spec 守门完整用户行 + 文案 + toast:
//   1) 行菜单 → 买入 → 切到「待结算」模式 → 只填金额 → 提交
//   2) POST /api/funds/{code}/buy 请求体含 amount、不含 shares/nav(走后端 pending 分支)
//   3) toast 用 ⏳ 已记录待结算买入 文案而非 ✓ 已买入
//   4) modal 提交后关闭
// v1.12.22:待结算补「下单时段」—— 切到待结算即按时段向 /api/calendar/find-workday 取成交日，提交明确带 date。

test.describe('BuyModal 待结算路径(只填金额 → 等净值公布自动结算)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('自动聚焦的买入表单关闭后回到详情里的买入按钮', async ({ page }, info) => {
    await page.route('**/api/funds/000001/buy', (route) => route.fulfill({ json: { ok: true } }))
    await page.goto('/')
    if (isMobileProject(info)) await page.locator('.mrow').filter({ hasText: '华夏成长' }).click()
    else await page.getByRole('button', { name: '华夏成长 详情' }).click()
    const drawer = page.getByRole('dialog', { name: '基金估值详情' })
    const buy = drawer.getByRole('button', { name: '买入', exact: true })
    await buy.press('Enter')
    const form = page.getByRole('dialog', { name: /买入 ·/ })
    await expect(form.getByLabel('份额', { exact: true })).toBeFocused()
    await form.getByLabel('份额', { exact: true }).fill('100')
    await form.getByLabel('买入净值').fill('1.2')
    await form.getByLabel('买入净值').press('Enter')
    await expect(form).toHaveCount(0)
    await expect(drawer.getByRole('status').filter({ hasText: '已买入' })).toBeVisible()
    await expect(buy).toBeFocused()
  })

  test('desktop:切待结算 + 只填金额 → POST 带 amount 不带 shares/nav + ⏳ toast + modal 关闭', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:行菜单走 .rowpop popover')

    await page.route('**/api/calendar/find-workday*', async (route) => {
      await route.fulfill({ json: { from: '2026-06-08', delta: 0, date: '2026-06-08', fallback: false } })
    })

    let buyBody: Record<string, unknown> | null = null
    await page.route('**/api/funds/000001/buy', async (route) => {
      buyBody = (route.request().postDataJSON() ?? {}) as Record<string, unknown>
      await route.fulfill({
        json: {
          ok: true,
          fund: { code: '000001', name: '华夏成长', shares: 100, cost: 1.4, pending: true },
          pending: true,
          message: '已记录待结算买入',
        },
      })
    })

    await page.goto('/')
    await page.getByLabel('列表视图').click()

    const row = page.locator('.fund-row', { hasText: '华夏成长' })
    await expect(row).toBeVisible()
    await row.locator('.row-more').click()
    await expect(page.locator('.rowpop')).toBeVisible()
    await page.getByRole('button', { name: /^买入/ }).click()

    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('买入')

    // v1.12.26:申购费率默认按招行口径预填并给出算式
    await expect(modal.getByRole('spinbutton', { name: '申购费率(可选)' })).toHaveValue('0.0012')
    await expect(modal.getByText('招行一折：1.2% × 0.1 = 0.12%')).toBeVisible()

    // 切到「待结算(只填金额)」模式
    await modal.getByRole('radio', { name: /待结算/ }).click()
    // 下单时段 + 成交日守门
    await expect(modal.getByRole('radiogroup', { name: '下单时段' })).toBeVisible()
    await expect(modal.getByText('按 2026-06-08 净值确认')).toBeVisible()
    await modal.getByRole('spinbutton', { name: '申购金额' }).fill('1000')

    await modal.getByRole('button', { name: /确认买入/ }).click()

    await expect.poll(() => buyBody, { timeout: 5_000 }).not.toBeNull()
    expect((buyBody as Record<string, unknown>).amount).toBe('1000')
    expect((buyBody as Record<string, unknown>).shares).toBeUndefined()
    expect((buyBody as Record<string, unknown>).nav).toBeUndefined()
    expect((buyBody as Record<string, unknown>).date).toBe('2026-06-08')
    expect((buyBody as Record<string, unknown>).fee_rate).toBe('0.0012')
    expect(['before15', 'after15']).toContain((buyBody as Record<string, unknown>).cutoff_mode)

    const toast = page.getByRole('status').filter({ hasText: '已记录待结算买入' })
    // v1.10.17(T58):前缀 ⏳ 由 Toast 渲染成 SVG(data-icon=clock),正文不再含字符
    await expect(toast).toContainText('已记录待结算买入')
    await expect(toast.locator('svg[data-icon="clock"]')).toHaveCount(1)
    await expect(toast).toContainText('(按 2026-06-08 净值确认)')

    await expect(modal).toHaveCount(0)
    await expect(row.locator('.row-more')).toBeFocused()
  })
})

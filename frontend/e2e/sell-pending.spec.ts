import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { desktopOnly } from './fixtures/project'

// v1.6.35:SellModal 「卖出净值」改可选 — 留空走后端 pending_sells 路径(等净值公布自动结算)。
// 后端 sell_fund 早就分两路径(web/fund_ops.py:414,nav 为 None → pending_sells 入队),
// 前端原 line 52 `if (!nav.trim()) { setError('卖出净值必填'); return }` 把这条路堵死;
// 本 spec 守门解锁后的完整用户行 + 文案 + toast:
//   1) 行菜单 → 卖出 → 输入份额、不填 nav → 提交
//   2) POST /api/funds/{code}/sell 请求体不含 nav 字段(走后端 pending 分支)
//   3) form-hint 提示文案存在(显式告知等净值公布路径,避免用户误以为漏填净值)
//   4) toast 用 ⏳ 待结算赎回文案而非 ✓ 已卖出
//   5) modal 提交后关闭
//
// v1.6.36:SellModal mount 时 useEffect 调 /api/calendar/find-workday 算 sell_date。
// mockApi 兜底回 {} 会让 SellModal effect 静默失败(无 date),不影响本 spec 主路径
// (sell_date 留空时后端 sell_fund 兜底 today_bjt())。下方 route 覆盖给个合理 payload。

test.describe('SellModal 待结算路径(nav 留空 → 等净值公布自动结算)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('desktop:不填 nav 提交 → POST 不带 nav + ⏳ toast + modal 关闭', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:行菜单走 .rowpop popover')

    // v1.6.36:截获 calendar find-workday(SellModal mount 时 useEffect 调用)
    await page.route('**/api/calendar/find-workday*', async (route) => {
      await route.fulfill({
        json: { from: '2026-06-08', delta: 0, date: '2026-06-08', fallback: false },
      })
    })

    // 截获 sell POST,验请求体 nav 缺失,回 pending 响应。
    // mockApi 用 page.route('**/*',...) 兜底 /api/* 回 {};本 route 后注册 → playwright 后注册优先生效。
    let sellBody: Record<string, unknown> | null = null
    await page.route('**/api/funds/000001/sell', async (route) => {
      sellBody = (route.request().postDataJSON() ?? {}) as Record<string, unknown>
      await route.fulfill({
        json: {
          ok: true,
          fund: { code: '000001', name: '华夏成长', shares: 100, cost: 1.4, pending: true },
          pending: true,
          pnl: null,
          message: '已记录待结算卖出',
        },
      })
    })

    await page.goto('/')
    await page.getByLabel('列表视图').click()

    // 锁 000001 那一行打开行菜单(dashboardPayload 三只持仓里 000001 = 华夏成长)
    const row = page.locator('.fund-row', { hasText: '华夏成长' })
    await expect(row).toBeVisible()
    await row.locator('.row-more').click()
    await expect(page.locator('.rowpop')).toBeVisible()
    await page.getByRole('button', { name: /^卖出/ }).click()

    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('卖出')

    // v1.6.36:label「卖出净值(留空则 T+1 结算)」→「卖出净值(留空则待结算)」去 T+1 歧义
    await expect(modal.getByText(/卖出净值\(留空则待结算\)/)).toBeVisible()
    // v1.6.36:新加「下单时段」segmented control + 智能默认
    await expect(modal.getByRole('radio', { name: /15:00 前/ })).toBeVisible()
    await expect(modal.getByRole('radio', { name: /15:00 后/ })).toBeVisible()

    // 填份额,不填 nav
    await modal.getByRole('spinbutton', { name: '卖出份额' }).fill('50')

    // 提交
    await modal.getByRole('button', { name: /确认卖出/ }).click()

    // 等接口跑完
    await expect.poll(() => sellBody, { timeout: 5_000 }).not.toBeNull()
    expect((sellBody as Record<string, unknown>).nav).toBeUndefined()
    expect((sellBody as Record<string, unknown>).shares).toBe('50')

    // toast 用待结算文案(role=status by Toast component)
    const toast = page.getByRole('status').filter({ hasText: '已记录待结算赎回' })
    await expect(toast).toContainText('已记录待结算赎回')   // T58:⏳ 前缀已渲染成 SVG
    await expect(toast.locator('svg[data-icon="clock"]')).toHaveCount(1)
    // v1.6.36:tail 从「T+1 算金额」改为「等净值自动结算」去 T+1 歧义
    await expect(toast).toContainText('等净值自动结算')

    // modal 关闭(SellModal onDone 触发 setSellFund(null) → unmount)
    await expect(modal).toHaveCount(0)
  })

  // v1.6.51:全部清仓 + 留空 nav 现与部分卖出同路径(原 v1.6.35 三层守门已拆,根因治本)。
  //   点「全部」→ 不填 nav → POST 带 all:true 不带 nav → ⏳「全部赎回 · 等净值确认」toast。
  test('desktop:点「全部」+ 留空 nav → POST 带 all 不带 nav + ⏳ 全部赎回 toast', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:行菜单走 .rowpop popover')

    await page.route('**/api/calendar/find-workday*', async (route) => {
      await route.fulfill({
        json: { from: '2026-06-08', delta: 0, date: '2026-06-08', fallback: false },
      })
    })

    let sellBody: Record<string, unknown> | null = null
    await page.route('**/api/funds/000001/sell', async (route) => {
      sellBody = (route.request().postDataJSON() ?? {}) as Record<string, unknown>
      await route.fulfill({
        json: {
          ok: true,
          fund: { code: '000001', name: '华夏成长', shares: 0, cost: 1.4, pending: true },
          pending: true,
          pnl: null,
          message: '已记录待结算卖出',
        },
      })
    })

    await page.goto('/')
    await page.getByLabel('列表视图').click()

    const row = page.locator('.fund-row', { hasText: '华夏成长' })
    await expect(row).toBeVisible()
    await row.locator('.row-more').click()
    await expect(page.locator('.rowpop')).toBeVisible()
    await page.getByRole('button', { name: /^卖出/ }).click()

    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('卖出')

    // 点「全部」,不填 nav(原 v1.6.35 这里会被「全部清仓需填净值」拦下)
    await modal.getByRole('button', { name: '全部' }).click()
    await modal.getByRole('button', { name: /确认卖出/ }).click()

    await expect.poll(() => sellBody, { timeout: 5_000 }).not.toBeNull()
    expect((sellBody as Record<string, unknown>).nav).toBeUndefined()
    expect((sellBody as Record<string, unknown>).all).toBe(true)

    // 全清 pending toast:⏳ 已记录待结算赎回 · 全部赎回 · 等净值确认
    const toast = page.getByRole('status').filter({ hasText: '已记录待结算赎回' })
    await expect(toast).toContainText('已记录待结算赎回')   // T58:⏳ 前缀已渲染成 SVG
    await expect(toast.locator('svg[data-icon="clock"]')).toHaveCount(1)
    await expect(toast).toContainText('全部赎回 · 等净值确认')
    await expect(toast).toContainText('等净值自动结算')

    await expect(modal).toHaveCount(0)
  })

  test('desktop:日历返回未来成交日时锁定即时净值并按 pending 请求', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:行菜单走 .rowpop popover')

    // 模拟周末/节假日顺延后的目标交易日，确认 UI 不把未来日期送进即时(nav)路径。
    await page.route('**/api/calendar/find-workday*', async (route) => {
      await route.fulfill({
        json: { from: '2099-01-01', delta: 0, date: '2099-01-02', fallback: false },
      })
    })

    let sellBody: Record<string, unknown> | null = null
    await page.route('**/api/funds/000001/sell', async (route) => {
      sellBody = (route.request().postDataJSON() ?? {}) as Record<string, unknown>
      await route.fulfill({
        json: {
          ok: true,
          fund: { code: '000001', name: '华夏成长', shares: 100, cost: 1.4, pending: true },
          pending: true,
          pnl: null,
          message: '已记录待结算卖出',
        },
      })
    })

    await page.goto('/')
    await page.getByLabel('列表视图').click()
    const row = page.locator('.fund-row', { hasText: '华夏成长' })
    await row.locator('.row-more').click()
    await page.getByRole('button', { name: /^卖出/ }).click()

    const modal = page.locator('.modal')
    await expect(modal.locator('input[type="date"]')).toHaveValue('2099-01-02')
    const nav = modal.getByRole('spinbutton', { name: /卖出净值/ })
    await expect(nav).toBeDisabled()
    await expect(modal.getByText('未来成交日只能待结算')).toBeVisible()
    await modal.getByRole('spinbutton', { name: '卖出份额' }).fill('50')
    await modal.getByRole('button', { name: /确认卖出/ }).click()

    await expect.poll(() => sellBody, { timeout: 5_000 }).not.toBeNull()
    expect((sellBody as Record<string, unknown>).date).toBe('2099-01-02')
    expect((sellBody as Record<string, unknown>).cutoff_mode).toMatch(/^(before15|after15)$/)
    expect((sellBody as Record<string, unknown>).nav).toBeUndefined()
  })

  test('desktop:手改为下一交易日、净值留空 → 按待结算提交，不附带自动时段', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:行菜单走 .rowpop popover')
    await page.clock.setFixedTime(new Date('2026-06-08T06:00:00Z'))   // 北京 14:00
    await page.route('**/api/calendar/find-workday*', (route) => route.fulfill({
      json: { from: '2026-06-08', delta: 0, date: '2026-06-08', fallback: false },
    }))
    let sellBody: Record<string, unknown> | null = null
    await page.route('**/api/funds/000001/sell', async (route) => {
      sellBody = (route.request().postDataJSON() ?? {}) as Record<string, unknown>
      await route.fulfill({ json: { ok: true, pending: true, pnl: null, message: '已记录待结算卖出' } })
    })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    await page.locator('.fund-row', { hasText: '华夏成长' }).locator('.row-more').click()
    await page.getByRole('button', { name: /^卖出/ }).click()
    const modal = page.locator('.modal')
    const date = modal.locator('input[type="date"]')
    await expect(date).toHaveValue('2026-06-08')
    await date.fill('2026-06-09')
    await expect(modal.getByText('未来成交日只能待结算')).toBeVisible()
    await modal.getByRole('spinbutton', { name: '卖出份额' }).fill('50')
    await modal.getByRole('button', { name: /确认卖出/ }).click()
    await expect.poll(() => sellBody).toMatchObject({ date: '2026-06-09', shares: '50' })
    expect(Object.keys(sellBody!)).not.toContain('cutoff_mode')
    expect(Object.keys(sellBody!)).not.toContain('nav')
    await expect(modal).toHaveCount(0)
  })
})

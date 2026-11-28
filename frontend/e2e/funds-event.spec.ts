import { expect, test, type Locator, type Page, type TestInfo } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { isMobileProject } from './fixtures/nav'

// 阶段 B3「首页永不重建」:买入 / 卖出成功后，写路由等后端发布「写后资金 + 当前行情」整页再返回，
// 前端写后立即 reload 拿到的是 200 + 写后数字(refresh.layer='funds_event')，持仓行与汇总头条原地换数，
// 不经过 202「清空金额 + 2 秒短轮询」。202 兜底仍由 background-refresh.spec「持仓失效时清除金额…」守门。
// 桌面(列表视图行菜单 .rowpop)与手机(紧凑列表 ⋯ 底部操作面)两端都跑；不新增像素快照。

const CODE = '161725'
const NAME = '招商白酒'

type Dashboard = typeof dashboardPayload

interface AfterWrite {
  shares: number
  market_val: number
  total_cost: number
  estimated_daily_pnl: number
  total_market: number
  preview_daily_pnl: number
}

/** 写前整页：夹具原样 + 完整周期发布层。 */
function beforeWrite(): Dashboard & { refresh: Record<string, unknown> } {
  return {
    ...structuredClone(dashboardPayload),
    refresh: { state: 'fresh', computed_at: '2026-05-27T06:30:00Z', age_ms: 0, retry_after_ms: 0, layer: 'cycle' },
  }
}

/** 写后整页：只改本基金的份额 / 市值 / 今日预估与组合汇总，发布层为资金事件。 */
function afterWrite(change: AfterWrite): Dashboard & { refresh: Record<string, unknown> } {
  const next = beforeWrite()
  next.portfolio.positions = next.portfolio.positions.map((pos) => pos.code !== CODE ? pos : {
    ...pos,
    shares: change.shares,
    market_val: change.market_val,
    total_cost: change.total_cost,
    estimated_daily_pnl: change.estimated_daily_pnl,
    preview_daily_pnl: change.estimated_daily_pnl,
  })
  next.portfolio.summary = {
    ...next.portfolio.summary,
    total_market: change.total_market,
    total_cost: next.portfolio.summary.total_cost - 1400 + change.total_cost,
    preview_daily_pnl: change.preview_daily_pnl,
  }
  next.refresh = { state: 'fresh', computed_at: '2026-05-27T06:30:03Z', age_ms: 0, retry_after_ms: 0, layer: 'funds_event' }
  return next
}

/** 首页 mock：写成功前回写前整页，之后回写后整页；全程不回 202。 */
async function mockDashboard(page: Page, after: Dashboard) {
  const state = { written: false, afterServed: 0 }
  await page.route('**/api/dashboard', async (route) => {
    if (state.written) state.afterServed += 1
    await route.fulfill({ json: state.written ? after : beforeWrite() })
  })
  await page.route('**/api/calendar/find-workday*', async (route) => {
    await route.fulfill({ json: { from: '2026-06-08', delta: 0, date: '2026-06-08', fallback: false } })
  })
  return state
}

/** 当前端真正可见的那一行(桌面列表视图表格行 / 手机紧凑列表行)。 */
function fundRow(page: Page, testInfo: TestInfo): Locator {
  return isMobileProject(testInfo)
    ? page.locator('.fund-mlist .mrow', { hasText: NAME })
    : page.locator('.fund-row', { hasText: NAME })
}

/** 打开该行操作菜单(桌面 .rowpop 锚定浮层 / 手机 .sortsheet 底部面)，返回菜单容器。 */
async function openRowActions(page: Page, testInfo: TestInfo): Promise<Locator> {
  const mobile = isMobileProject(testInfo)
  await fundRow(page, testInfo).locator(mobile ? '.mrow-more' : '.row-more').click()
  const menu = page.locator(mobile ? '.sortsheet' : '.rowpop')
  await expect(menu).toBeVisible()
  await expect(menu).toContainText(NAME)
  return menu
}

async function gotoHolding(page: Page, testInfo: TestInfo) {
  await page.goto('/')
  if (!isMobileProject(testInfo)) await page.getByLabel('列表视图').click()
  await expect(fundRow(page, testInfo)).toBeVisible()
}

/** 行金额：桌面在表格行内，手机在 .mrow-money / .mrow-today。 */
async function expectRowAmounts(page: Page, testInfo: TestInfo, marketVal: string, today: string) {
  const row = fundRow(page, testInfo)
  if (isMobileProject(testInfo)) {
    await expect(row.locator('.mrow-money')).toHaveText(marketVal)
    await expect(row.locator('.mrow-today')).toHaveText(today)
  } else {
    await expect(row).toContainText(marketVal)
    await expect(row).toContainText(today)
  }
}

/** 写入前装观察器：202 清空态会撤掉列表页汇总条、顶栏显示「后台更新中」，任一出现即记下。 */
async function watchClearedState(page: Page) {
  await page.evaluate(() => {
    const w = window as unknown as { __fcCleared: string[] }
    w.__fcCleared = []
    const check = () => {
      if (!document.querySelector('.asset-bar-compact')) w.__fcCleared.push('summary-gone')
      if (document.querySelector('.fc-refresh-status')?.textContent === '后台更新中') w.__fcCleared.push('refreshing')
    }
    new MutationObserver(check).observe(document.body, { childList: true, subtree: true, characterData: true })
  })
}

async function expectNeverCleared(page: Page) {
  expect(await page.evaluate(() => (window as unknown as { __fcCleared: string[] }).__fcCleared)).toEqual([])
}

/** 写后断言：行与汇总头条换成写后数字，发布层透出 funds_event，持仓仍可卖(无 refresh_pending)。 */
async function expectFundsEventApplied(page: Page, testInfo: TestInfo, state: { afterServed: number }, marketVal: string, today: string, totalMarket: string, headline: string) {
  const wrap = page.locator('.fc-refresh-wrap')
  await expect(wrap).toHaveAttribute('data-refresh-layer', 'funds_event')
  await expectRowAmounts(page, testInfo, marketVal, today)
  const bar = page.locator('.asset-bar-compact')
  await expect(bar).toContainText(totalMarket)
  await expect(bar.locator('.asset-compact-today')).toContainText(headline)
  await expect(page.locator('.fc-refresh-status')).not.toHaveText('后台更新中')
  await expectNeverCleared(page)
  // 夹具是盘后 5 分钟档：写后整页只能来自弹窗 onDone 的立即 reload，不是后台轮询追上的。
  expect(state.afterServed).toBeGreaterThanOrEqual(1)
  // refresh_pending 行会把卖出置灰为「卖出 · 数据更新中」；资金事件直达后仍是可点的「卖出」。
  const menu = await openRowActions(page, testInfo)
  await expect(menu.getByRole('button', { name: '卖出', exact: true })).toBeEnabled()
}

test.describe('资金事件直达:买卖后首页不清空(refresh.layer=funds_event)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('买入成功后首页直接换成写后份额 / 市值 / 今日预估，不出现 202 清空态', async ({ page }, testInfo) => {
    const state = await mockDashboard(page, afterWrite({
      shares: 1100, market_val: 1650, total_cost: 1550, estimated_daily_pnl: -5.39,
      total_market: 4650, preview_daily_pnl: 0.11,
    }))
    let buyBody: Record<string, unknown> | null = null
    await page.route(`**/api/funds/${CODE}/buy`, async (route) => {
      buyBody = (route.request().postDataJSON() ?? {}) as Record<string, unknown>
      state.written = true
      await route.fulfill({ json: { ok: true, fund: { code: CODE, name: NAME, shares: 1100, cost: 1.409 } } })
    })

    await gotoHolding(page, testInfo)
    await expect(page.locator('.fc-refresh-wrap')).toHaveAttribute('data-refresh-layer', 'cycle')
    await expectRowAmounts(page, testInfo, '1,500.00', '-4.90')
    await expect(page.locator('.asset-bar-compact')).toContainText('4,500.00')

    await (await openRowActions(page, testInfo)).getByRole('button', { name: /^买入/ }).click()
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('买入')
    await modal.getByRole('spinbutton', { name: '份额' }).fill('100')
    await modal.getByRole('spinbutton', { name: '买入净值' }).fill('1.5')
    await watchClearedState(page)
    await modal.getByRole('button', { name: /确认买入/ }).click()

    await expect.poll(() => buyBody, { timeout: 5_000 }).not.toBeNull()
    expect(buyBody).toMatchObject({ shares: '100', nav: '1.5' })
    await expect(modal).toHaveCount(0)
    await expect(page.getByRole('status').filter({ hasText: `已买入 ${NAME}` })).toBeVisible()
    await expectFundsEventApplied(page, testInfo, state, '1,650.00', '-5.39', '4,650.00', '+0.11')
  })

  test('卖出成功后首页直接换成写后份额 / 市值 / 今日预估，不出现 202 清空态', async ({ page }, testInfo) => {
    const state = await mockDashboard(page, afterWrite({
      shares: 950, market_val: 1425, total_cost: 1330, estimated_daily_pnl: -4.66,
      total_market: 4425, preview_daily_pnl: 0.84,
    }))
    let sellBody: Record<string, unknown> | null = null
    await page.route(`**/api/funds/${CODE}/sell`, async (route) => {
      sellBody = (route.request().postDataJSON() ?? {}) as Record<string, unknown>
      state.written = true
      await route.fulfill({
        json: { ok: true, fund: { code: CODE, name: NAME, shares: 950, cost: 1.4 }, pending: false, pnl: 5 },
      })
    })

    await gotoHolding(page, testInfo)
    await expect(page.locator('.fc-refresh-wrap')).toHaveAttribute('data-refresh-layer', 'cycle')
    await expectRowAmounts(page, testInfo, '1,500.00', '-4.90')

    await (await openRowActions(page, testInfo)).getByRole('button', { name: '卖出', exact: true }).click()
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('卖出')
    await expect(modal.locator('input[type="date"]')).toHaveValue('2026-06-08')
    await modal.getByRole('spinbutton', { name: '卖出份额' }).fill('50')
    await modal.getByRole('spinbutton', { name: /卖出净值/ }).fill('1.5')
    await watchClearedState(page)
    await modal.getByRole('button', { name: /确认卖出/ }).click()

    await expect.poll(() => sellBody, { timeout: 5_000 }).not.toBeNull()
    expect(sellBody).toMatchObject({ shares: '50', nav: '1.5', date: '2026-06-08' })
    await expect(modal).toHaveCount(0)
    await expect(page.getByRole('status').filter({ hasText: `已卖出 ${NAME}` })).toBeVisible()
    await expectFundsEventApplied(page, testInfo, state, '1,425.00', '-4.66', '4,425.00', '+0.84')
  })
})

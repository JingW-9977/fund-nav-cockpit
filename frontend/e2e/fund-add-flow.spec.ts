import { expect, test, type Page } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { gotoTab } from './fixtures/nav'
import { zeroHoldings } from './fixtures/scenarios'

// 搜索添加基金的主路径:结果行一键「加自选」不弹窗、「加持仓」直达持仓表单(按持有金额 + 持有收益录入);
// 加入后列表顶部立即出现「刚加入」占位行,搜索结果随即标「已自选 / 已持仓 · 刚加入」,不能重复添加。
// mockApi 的 dashboard 不含新基金,正好模拟后台重建期间仍返回旧页面数据的那段时间。

// 搜索结果自带最新官方单位净值与净值日(fundsuggest DWJZ / FSRQ),加持仓表单直接折算。
const FUND = { code: '519772', name: '交银新成长', category: '混合型-偏股', nav: '1.25', nav_date: '2026-10-09' }

async function mockAddApi(page: Page) {
  const posts: unknown[] = []
  const navHistory: string[] = []
  await page.route(/\/api\/fund-search/, (route) => route.fulfill({ json: { keyword: FUND.code, results: [FUND] } }))
  await page.route(/\/api\/funds\/519772\/nav-history/, (route) => { navHistory.push(route.request().url()); return route.fulfill({
    json: {
      code: FUND.code, date_range: '2026-10-08 ~ 2026-10-09',
      nav_list: [
        { date: '2026-10-08', nav: 1.2, daily_return_pct: null, return_pct: 0 },
        { date: '2026-10-09', nav: 1.25, daily_return_pct: 4.1667, return_pct: 4.1667 },
      ],
    },
  }) })
  await page.route(/\/api\/funds$/, async (route) => {
    if (route.request().method() !== 'POST') { await route.fallback(); return }
    posts.push(route.request().postDataJSON())
    await route.fulfill({ json: { ok: true } })
  })
  return { posts, navHistory }
}

test.describe('搜索添加基金', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('键盘从候选按钮退出或加自选，焦点都回到搜索框', async ({ page }, info) => {
    const { posts } = await mockAddApi(page)
    await page.goto('/')
    await gotoTab(page, info, '自选')
    const search = page.getByRole('combobox')
    await search.fill(FUND.name)
    const add = page.getByRole('button', { name: '加自选 ' + FUND.name })
    await add.focus()
    await page.keyboard.press('Escape')
    await expect(search).toBeFocused()
    await expect(page.locator('.searchadd-dd')).toBeHidden()
    await search.press('ArrowDown')
    await add.focus()
    await page.keyboard.press('Enter')
    await expect(page.locator('.searchadd-dd')).toContainText('已自选 · 刚加入')
    await expect(search).toBeFocused()
    expect(posts).toHaveLength(1)
  })

  test('结果行一键加自选:不弹窗,列表顶部出现「刚加入」占位,结果标已自选', async ({ page }, testInfo) => {
    const { posts } = await mockAddApi(page)
    // 自选页原有一只零份额基金(300033);新基金加入后按存储顺序会排在它后面
    const before = zeroHoldings()
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: before }))
    await page.goto('/')
    await gotoTab(page, testInfo, '自选')
    const search = page.getByRole('combobox')
    await search.click()
    await search.fill('交银')
    const dd = page.locator('.searchadd-dd')
    const row = dd.getByRole('option', { name: /交银新成长/ })
    await expect(row).toContainText('519772 · 混合型-偏股')

    // 下拉与整条搜索控件同宽(手机即整行),名称单行显示
    const [ddBox, barBox] = await Promise.all([dd.boundingBox(), page.locator('.searchadd').boundingBox()])
    expect(Math.abs(ddBox!.width - barBox!.width)).toBeLessThanOrEqual(2)
    const nameBox = await row.locator('.search-name').boundingBox()
    expect(nameBox!.height).toBeLessThanOrEqual(24)

    await dd.getByRole('button', { name: '加自选 交银新成长' }).click()
    await expect(page.locator('.toast-text')).toHaveText('已加自选 交银新成长')
    expect(posts).toEqual([{ code: '519772', name: '交银新成长' }])
    await expect(page.locator('.modal')).toHaveCount(0)
    // 下拉保持打开:该结果移到「已在列表」并标「刚加入」,加入按钮消失
    await expect(dd.getByRole('option', { name: /交银新成长/ })).toContainText('已自选 · 刚加入')
    await expect(dd.getByRole('button', { name: '加自选 交银新成长' })).toHaveCount(0)

    const placeholder = page.locator('.is-pending-add:visible')
    await expect(placeholder).toHaveCount(1)
    await expect(placeholder).toContainText('交银新成长')
    await expect(placeholder).toContainText('刚加入')
    await expect(page.locator('.search-context')).toHaveText('列表中匹配「交银」 · 1 只')

    // 后台重建完成:页面数据带上新基金 → 占位换成正式行,默认排序下停在最前(不跳到原有自选之后)
    const after = zeroHoldings(before, { code: FUND.code, name: FUND.name })
    await page.route('**/api/dashboard', route => route.fulfill({ json: { ...after, funds_revision: 'fixture-rev2' } }))
    await search.press('Escape')
    await page.locator('.fc-refresh').click()
    await expect(page.locator('.is-pending-add:visible')).toHaveCount(0)
    const rows = page.locator('.fund-grid .fund-card:visible, .fund-mlist .mrow:visible')
    await expect(rows).toHaveCount(2)
    await expect(rows.first()).toContainText('交银新成长')
    await expect(rows.nth(1)).toContainText('新基金未持仓')
  })

  test('结果行加持仓:直达持仓表单,按持有金额 + 持有收益一次建好持仓', async ({ page }) => {
    const { posts, navHistory } = await mockAddApi(page)
    await page.goto('/')
    const search = page.getByRole('combobox')
    await search.click()
    await search.fill('交银')
    const dd = page.locator('.searchadd-dd')
    // 持仓页默认加持仓:主按钮高亮
    const addHold = dd.getByRole('button', { name: '加持仓 交银新成长' })
    await expect(addHold).toHaveClass(/btn-primary/)
    await addHold.click()

    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toHaveText('加入持仓 · 交银新成长')
    await expect(modal.getByTestId('setpos-nav')).toHaveText('最新净值 1.2500 · 净值日 10-09')
    await modal.getByLabel('持有金额(元)').fill('10000')
    await modal.getByLabel('持有收益(元)').fill('-250.5')
    await expect(modal.getByTestId('setpos-preview')).toHaveText('折合 8,000.00 份 · 持仓成本 10,250.50 元')
    await modal.getByRole('button', { name: '加入持仓' }).click()

    await expect(page.locator('.toast-text')).toHaveText('已加入持仓 交银新成长')
    await expect(modal).toHaveCount(0)
    expect(posts).toEqual([{ code: '519772', name: '交银新成长', shares: '8000.00', total_cost: '10250.5' }])
    // 净值直接取自搜索结果,不再单独请求净值走势(新基金首次取可能要几十秒)
    expect(navHistory).toEqual([])
    const placeholder = page.locator('.is-pending-add:visible')
    await expect(placeholder).toHaveCount(1)
    await expect(placeholder).toContainText('交银新成长')

    // 再次聚焦搜索:已是「已持仓 · 刚加入」,不再给加入按钮
    await search.click()
    await expect(dd.getByRole('option', { name: /交银新成长/ })).toContainText('已持仓 · 刚加入')
    await expect(dd.getByRole('button', { name: '加持仓 交银新成长' })).toHaveCount(0)
  })

  test('输入法选词不操作基金，方向键把当前候选滚进下拉可见区', async ({ page }, info) => {
    const { posts } = await mockAddApi(page)
    const funds = Array.from({ length: 8 }, (_, index) => ({
      ...FUND, code: String(880001 + index), name: `模拟基金 ${index + 1}`,
    }))
    await page.route('**/api/fund-search?*', (route) => route.fulfill({ json: { results: funds } }))
    await page.goto('/')
    await gotoTab(page, info, '自选')
    const search = page.getByRole('combobox')
    await search.fill('模拟')
    const list = page.getByRole('listbox', { name: '基金搜索结果' })
    const options = list.getByRole('option')
    await expect(options).toHaveCount(8)
    for (const key of ['ArrowDown', 'Enter', 'Escape']) {
      await search.dispatchEvent('keydown', { key, isComposing: true, keyCode: 229 })
    }
    await expect(search).toHaveValue('模拟')
    await expect(options.first()).toHaveAttribute('aria-selected', 'true')
    for (let i = 1; i < funds.length; i++) await search.press('ArrowDown')
    await expect(options.last()).toHaveAttribute('aria-selected', 'true')
    const last = await options.last().boundingBox()
    const box = await list.boundingBox()
    expect(last!.y + last!.height).toBeLessThanOrEqual(box!.y + box!.height)
    await search.press('ArrowDown')
    await expect(options.first()).toHaveAttribute('aria-selected', 'true')
    const heading = await list.locator('.searchadd-dd-hint').first().boundingBox()
    expect((await options.first().boundingBox())!.y).toBeGreaterThanOrEqual(heading!.y + heading!.height - 1)
    expect(posts).toEqual([])
  })

  test('Esc 清空后继续键盘输入:下拉重新弹出，回车只加看得见的结果', async ({ page }, testInfo) => {
    // 2026-10-12 本机真实浏览器复现:Esc 后输入框仍聚焦，继续输入下拉不再出现，回车却直接加了自选。
    const { posts } = await mockAddApi(page)
    await page.goto('/')
    await gotoTab(page, testInfo, '自选')
    const search = page.getByRole('combobox')
    const dd = page.locator('.searchadd-dd')
    await search.click()
    await page.keyboard.type('交银')
    await expect(dd.getByRole('option', { name: /交银新成长/ })).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(dd).toHaveCount(0)
    await expect(search).toHaveValue('')
    await expect(search).toBeFocused()
    await page.keyboard.type('519772')
    await expect(dd.getByRole('option', { name: /交银新成长/ })).toBeVisible()
    await page.keyboard.press('Enter')
    await expect(page.locator('.toast-text')).toHaveText('已加自选 交银新成长')
    expect(posts).toEqual([{ code: '519772', name: '交银新成长' }])
  })
})

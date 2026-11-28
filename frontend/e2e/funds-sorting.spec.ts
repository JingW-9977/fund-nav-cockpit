import { expect, test } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'
import { desktopOnly, mobileOnly } from './fixtures/project'

type SortCase = {
  code: string
  name: string
  today: number | null
  status: 'live_row' | 'echo_official' | 'missing'
  latestRate: number
}

const SORT_CASES: SortCase[] = [
  { code: '100001', name: '正收益基金', today: 2, status: 'live_row', latestRate: 0.8 },
  { code: '100002', name: '负收益基金', today: -3, status: 'live_row', latestRate: -0.4 },
  { code: '100003', name: '零收益基金', today: 0, status: 'live_row', latestRate: 0 },
  { code: '100004', name: '最近确认基金', today: 99, status: 'echo_official', latestRate: 9 },
  { code: '100005', name: '无当日值基金', today: null, status: 'missing', latestRate: 1 },
]

function sortingPayload() {
  const payload = structuredClone(dashboardPayload)
  payload.valuation.funds = SORT_CASES.map((item) => fund(item.code, item.name, {
    est_rate: item.latestRate,
    actual: { nav: 1.5, rate: item.latestRate, date: '2026-05-27' },
    market_group: 'A股',
  }))
  payload.watchlist.funds = SORT_CASES.map((item) => ({
    code: item.code, name: item.name, region: 'A', market_group: 'A股' as const,
    has_position: true, algo_id: null, desc: '', tags: [], group: '', dca: null,
  }))
  payload.portfolio.positions = SORT_CASES.map((item) => position(item.code, item.name, {
    estimated_daily_pnl: item.today,
    estimated_daily_pnl_pct: item.today,
    estimated_daily_pnl_status: item.status,
    preview_daily_pnl: item.today,
    preview_kind: item.status === 'live_row' ? 'live' : item.status === 'echo_official' ? 'official' : 'missing',
    official_daily_pnl: null,
    official_daily_pnl_date: null,
    total_cost: item.code === '100001' ? 100 : 1000,
    pnl_rate: item.code === '100001' ? 10 : 5,
  }))
  return payload
}

async function installSortingFixture(page: Parameters<typeof mockApi>[0]) {
  await mockApi(page)
  const payload = sortingPayload()
  await page.route('**/api/dashboard', async (route) => {
    await route.fulfill({ json: payload })
  })
}

async function openTodaySort(page: Parameters<typeof mockApi>[0]) {
  await page.locator('.sortchip').click()
  const menu = page.locator('.sortmore-pop, .sortsheet')
  await expect(menu.getByRole('button', { name: '当日收益', exact: true })).toBeEnabled()
  await menu.getByRole('button', { name: '当日收益', exact: true }).click()
}

test.describe('估值台排序端到端契约(v1.9.33)', () => {
  test('desktop:菜单字段与表头/卡片列表都按真实行序排序', async ({ page }, testInfo) => {
    desktopOnly(testInfo)
    await installSortingFixture(page)
    await page.goto('/')
    await page.getByLabel('列表视图').click()

    const trigger = page.locator('.sortchip')
    await trigger.click()
    await expect(trigger).not.toHaveAttribute('aria-haspopup', /.+/)
    await expect(trigger).toHaveAttribute('aria-controls', 'funds-sort-popover')
    const menu = page.getByRole('group', { name: '排序方式' })
    for (const name of ['最新涨幅', '持有天数', '展示净值']) {
      await expect(menu.getByRole('button', { name, exact: true })).toHaveCount(0)
    }
    await expect(menu.getByRole('button', { name: '当日收益', exact: true })).toBeVisible()
    await expect(menu.getByText('today_amt', { exact: true })).toHaveCount(0)
    await menu.getByRole('button', { name: '当日收益', exact: true }).click()

    // 默认第一次选择是降序，最近确认按显示金额参与比较，仅缺失值沉底。
    await expect.poll(async () => page.locator('.fund-row .cell-code').allTextContents()).toEqual([
      '100004', '100001', '100003', '100002', '100005',
    ])

    // 同一菜单项再次点击切升序,不是只亮表头箭头。
    await page.locator('.sortchip').click()
    await menu.getByRole('button', { name: /当日收益/ }).click()
    await expect.poll(async () => page.locator('.fund-row .cell-code').allTextContents()).toEqual([
      '100002', '100003', '100001', '100004', '100005',
    ])

    // 真实卡片 DOM 也消费同一 sorted,切视图后顺序保持。
    await page.getByLabel('卡片视图').click()
    await expect.poll(async () => page.locator('.fund-card .fc-code').allTextContents()).toEqual([
      '100002', '100003', '100001', '100004', '100005',
    ])
  })

  test('mobile:排序 sheet 同源且升降序都改变移动列表行序', async ({ page }, testInfo) => {
    mobileOnly(testInfo)
    await installSortingFixture(page)
    await page.goto('/')

    await page.locator('.sortchip').click()
    const sheet = page.getByRole('dialog', { name: '排序方式' })
    await expect(sheet).toBeVisible()
    await expect(sheet.locator('.sortsheet-group-label')).toHaveText(['收益', '持仓', '基金信息'])
    // sheet 有 180ms 入场位移；同一帧批量取坐标，避免两次 boundingBox 调用跨动画帧产生假行差。
    const firstRowBoxes = await sheet.locator('.sortsheet-group').first()
      .locator('.sortsheet-group-items > button').evaluateAll((buttons) => buttons.slice(0, 2).map((button) => {
        const box = button.getBoundingClientRect()
        return { x: box.x, y: box.y, width: box.width }
      }))
    expect(firstRowBoxes).toHaveLength(2)
    expect(Math.abs(firstRowBoxes[0].y - firstRowBoxes[1].y)).toBeLessThanOrEqual(1)
    expect(firstRowBoxes[1].x).toBeGreaterThan(firstRowBoxes[0].x + firstRowBoxes[0].width)
    await sheet.getByRole('button', { name: '关闭排序' }).click()
    await expect(sheet).toHaveCount(0)

    await openTodaySort(page)
    await expect.poll(async () => page.locator('.mrow .mrow-name').allTextContents()).toEqual([
      '最近确认基金', '正收益基金', '零收益基金', '负收益基金', '无当日值基金',
    ])

    await page.locator('.sortchip').click()
    await page.getByRole('dialog', { name: '排序方式' }).getByRole('button', { name: /当日收益/ }).click()
    await expect.poll(async () => page.locator('.mrow .mrow-name').allTextContents()).toEqual([
      '负收益基金', '零收益基金', '正收益基金', '最近确认基金', '无当日值基金',
    ])
    // 不必反复打开 sheet；方向按钮可直接往返，最近确认按金额排序，缺失值始终在末尾。
    await page.getByRole('button', { name: '当前升序，切换为降序' }).click()
    await expect.poll(async () => page.locator('.mrow .mrow-name').allTextContents()).toEqual([
      '最近确认基金', '正收益基金', '零收益基金', '负收益基金', '无当日值基金',
    ])
    await page.getByRole('button', { name: '当前降序，切换为升序' }).click()
    await expect.poll(async () => page.locator('.mrow .mrow-name').allTextContents()).toEqual([
      '负收益基金', '零收益基金', '正收益基金', '最近确认基金', '无当日值基金',
    ])
  })
})

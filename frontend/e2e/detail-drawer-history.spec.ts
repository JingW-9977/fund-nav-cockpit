import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { isMobileProject } from './fixtures/nav'
import { desktopOnly, mobileOnly } from './fixtures/project'

// v1.6.37:DetailDrawer 加「交易记录」details 折叠面板,内部 HistoryList 调
// /api/funds/{code}/history 渲染本基金 buy/sell/⏳ 待结算赎回 流水。
//
// 本 spec 守门 details 在浏览器真实点开行为(vitest 只验组件,不验 <details> 浏览器
// 交互 + DOM mount 是否正确触发 fetch),以及 desktop/mobile 双端的折叠+表格不溢出:
//   1) 打开 drawer(任一持仓基金)
//   2) click <summary>交易记录</summary> 展开 details
//   3) 表格 .err-history-table 可见 + 包含 ✓ 买入 / ✓ 卖出 / ⏳ 待结算赎回 三种行
//   4) 重试按钮(error 路径)可点
//
// fixture 注一笔混合 history(2 buy + 1 settled sell + 1 pending sell),后端契约
// 与 web/services/fund_service.py:get_fund_history_payload 一致(已 sort desc,
// pending_sells 注入 type=sell + pending=true + nav=null + pnl=null)。

const HISTORY_FIXTURE = {
  code: '000001',
  name: '华夏成长',
  history: [
    // 后端 sort by date desc 已完成:最新在最上
    { type: 'sell', date: '2026-06-08', shares: '500.00', nav: null, pnl: null, pending: true },
    { type: 'sell', date: '2026-06-05', shares: '300.00', nav: '1.5000', pnl: '120.00' },
    { type: 'buy', date: '2026-05-20', shares: '1000.00', nav: '1.1000' },
    { type: 'buy', date: '2026-05-10', shares: '800.00', nav: '1.0500' },
  ],
}

test.describe('DetailDrawer 交易记录 details(v1.6.37)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
    // 用 wildcard 适配任意 code(mobile 默认 list 视图 sort 顺序与 fixture 顺序不同,
    // 第一行点开的不一定是 000001)
    await page.route('**/api/funds/*/history', async (route) => {
      await route.fulfill({ json: HISTORY_FIXTURE })
    })
  })

  test('损坏的核对记录显示异常原因并保留其他基金页面', async ({ page }) => {
    const payload = structuredClone(dashboardPayload)
    Object.assign(payload.watchlist.funds[0], { cost_review_invalid: true })
    await page.route('**/api/dashboard*', route => route.fulfill({ json: payload }))
    await page.goto('/')
    await expect(page.getByText(/成本核对记录异常/)).toBeVisible()
    await expect(page.getByRole('button', { name: '核对持仓' })).toHaveCount(0)
  })

  test('延迟定投显示已记账，只有相关的卖出带核对提示', async ({ page }, info) => {
    const payload = structuredClone(dashboardPayload)
    const watch = payload.watchlist.funds.find(row => row.code === '000001')!
    Object.assign(watch, { cost_review: { deferred: [], late: ['2026-06-04'], revision: 'a'.repeat(64) } })
    await page.route('**/api/dashboard*', route => route.fulfill({ json: payload }))
    const history = structuredClone(HISTORY_FIXTURE)
    Object.assign(history.history[1], { cost_review_pending: true })
    await page.route('**/api/funds/000001/history', route => route.fulfill({ json: history }))
    await page.goto('/')
    await expect(page.getByText(/买入份额已入账，相关卖出收益和剩余持仓成本待核对/)).toBeVisible()
    await expect(page.getByText(/暂缓自动记账/)).toHaveCount(0)
    if (isMobileProject(info)) await page.locator('.mrow').filter({ hasText: '华夏成长' }).click()
    else await page.getByRole('button', { name: '华夏成长 详情' }).click()
    const drawer = page.getByRole('dialog', { name: '基金估值详情' })
    await drawer.locator('summary').filter({ hasText: '交易记录' }).click()
    await expect(drawer.getByText('卖出收益待核对')).toHaveCount(1)
    await expect(drawer.locator('tr').filter({ hasText: '卖出收益待核对' })).toContainText('✓ 卖出')
  })

  test('定投补记冲突在持仓页持续可见，打开核对仍需明确确认', async ({ page }) => {
    const payload = structuredClone(dashboardPayload)
    const watch = payload.watchlist.funds.find(row => row.code === '000001')!
    Object.assign(watch, { cost_review: { deferred: ['2026-10-13'], late: [], revision: 'b'.repeat(64) } })
    await page.route('**/api/dashboard*', route => route.fulfill({ json: payload }))
    await page.goto('/')
    await expect(page.getByText(/从 2026-10-13 起定投补记/)).toBeVisible()
    await page.getByRole('button', { name: '核对持仓' }).click()
    const checkbox = page.getByRole('checkbox', { name: /已逐日核对/ })
    await expect(checkbox).toBeVisible()
    await expect(checkbox).not.toBeChecked()
    await page.getByRole('button', { name: '保存', exact: true }).click()
    await expect(page.getByText(/核对实际扣款、份额和成本后/)).toBeVisible()
    await page.reload()
    await expect(page.getByRole('button', { name: '核对持仓' })).toBeVisible()
  })

  test('撤销最后一笔定投后保留回执，金额脱敏也覆盖回执', async ({ page }, info) => {
    await page.addInitScript(() => localStorage.setItem('fc-mask', '1'))
    let removed = false
    await page.route('**/api/funds/000001/history', (route) => route.fulfill({ json: {
      code: '000001', history: removed ? [] : [
        { type: 'buy', date: '2026-11-10', shares: 100, nav: 1.25, src: 'dca', dca_status: 'unchecked' },
      ],
    } }))
    await page.route('**/api/funds/000001/dca-records/void', (route) => {
      expect(route.request().postDataJSON()).toEqual({ date: '2026-11-10' })
      removed = true
      return route.fulfill({ json: { ok: true, message: '已撤销定投买入，成本减回约 1234.56 元' } })
    })
    await page.goto('/')
    if (isMobileProject(info)) await page.locator('.mrow').filter({ hasText: '华夏成长' }).click()
    else await page.getByRole('button', { name: '华夏成长 详情' }).click()
    const drawer = page.getByRole('dialog', { name: '基金估值详情' })
    await drawer.locator('summary').filter({ hasText: '交易记录' }).click()
    await drawer.getByRole('button', { name: '撤销这笔' }).click()
    const confirmation = page.getByRole('dialog', { name: '撤销这笔定投记录' })
    await confirmation.getByRole('button', { name: '取消' }).click()
    expect(removed).toBe(false)
    await drawer.getByRole('button', { name: '撤销这笔' }).click()
    await confirmation.getByRole('button', { name: '撤销', exact: true }).click()
    await expect(drawer).toContainText('暂无交易记录')
    await expect(drawer.getByRole('status').filter({ hasText: '2026-11-10 的定投记录已撤销' })).toBeVisible()
    await expect(drawer).not.toContainText('1234.56')
  })

  test('desktop: 展开交易记录 details → 表格渲染 buy/sell/⏳ 三态行', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop:走 FundCard「详情」按钮入口;mobile 走 mrow 路径单独测')
    await page.goto('/')
    // dashboard payload 里 000001 是华夏成长持仓,走「详情」按钮入口
    await page.getByRole('button', { name: '华夏成长 详情' }).click()
    // details 默认折叠,需先 click summary 展开
    await page.getByText('交易记录', { exact: true }).click()
    // 表格可见
    const table = page.locator('table.err-history-table')
    await expect(table).toBeVisible()
    // thead 5 列
    await expect(table.locator('thead th')).toHaveCount(5)
    // 4 条数据行
    await expect(table.locator('tbody tr')).toHaveCount(4)
    // 三种类型文本同时出现
    await expect(table.getByText('⏳ 待结算赎回')).toBeVisible()
    await expect(table.getByText('✓ 卖出')).toBeVisible()
    // playwright getByText 默认返多匹配 locator,toHaveCount 断言数量
    await expect(table.getByText('✓ 买入')).toHaveCount(2)
    // pending 行的盈亏/净值都显示「—」(共 2 个 — 单元格)
    await expect(table.locator('tbody tr').first().locator('td').nth(3)).toHaveText('—') // nav
    await expect(table.locator('tbody tr').first().locator('td').nth(4)).toHaveText('—') // pnl
  })

  test('desktop: error 冷启动 → 显示「加载失败 · 重试」', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop:走 FundCard「详情」按钮入口')
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: dashboardPayload })
        return
      }
      if (/\/api\/funds\/[^/]+\/history/.test(path)) {
        await route.fulfill({ status: 500, json: { detail: 'history down' } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    await page.getByRole('button', { name: '华夏成长 详情' }).click()
    await page.getByText('交易记录', { exact: true }).click()
    await expect(page.getByText(/交易记录加载失败/)).toBeVisible()
    await expect(page.getByRole('button', { name: '重试' })).toBeVisible()
  })

  test('desktop: 空 history → 显示「暂无交易记录」', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop:走 FundCard「详情」按钮入口')
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: dashboardPayload })
        return
      }
      if (/\/api\/funds\/[^/]+\/history/.test(path)) {
        await route.fulfill({ json: { code: '000001', name: '华夏成长', history: [] } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    await page.getByRole('button', { name: '华夏成长 详情' }).click()
    await page.getByText('交易记录', { exact: true }).click()
    await expect(page.getByText('暂无交易记录')).toBeVisible()
  })

  test('mobile: 逐日不可比诊断长原因与缺值在抽屉内可横向阅读', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.route('**/api/error-history', async (route) => {
      await route.fulfill({ json: { items: [{
        code: '000001',
        history_preview: [],
        display: { history_preview: [] },
        display_unpaired: [{
          date: '2026-10-09', estimate: null, official: null,
          estimate_kind: 'diagnostic_slot', reason: 'multi_session_incomparable',
          block: 'fx_missing_for_multiple_overseas_sessions_with_a_long_explanation',
        }],
      }] } })
    })
    await page.goto('/')
    await page.locator('.mrow').filter({ hasText: '000001' }).locator('.mrow-more').click()
    await page.getByRole('button', { name: /^详情/ }).click()
    await page.getByText('估值误差', { exact: true }).click()
    const wrap = page.locator('.err-history-wrap').filter({ has: page.getByText('可比性与原因') })
    await expect(wrap).toBeVisible()
    await expect(wrap.getByText('未取得/未保留')).toHaveCount(2)
    await expect(wrap.locator('.err-history-reason')).toContainText('多场累计口径不可比')
    const sizes = await wrap.evaluate((element) => {
      const rect = element.getBoundingClientRect()
      const drawer = element.closest('.drawer')?.getBoundingClientRect()
      return {
        left: rect.left, right: rect.right, drawerLeft: drawer?.left ?? 0,
        drawerRight: drawer?.right ?? 0, canScroll: element.scrollWidth > element.clientWidth,
      }
    })
    expect(sizes.left).toBeGreaterThanOrEqual(sizes.drawerLeft - 1)
    expect(sizes.right).toBeLessThanOrEqual(sizes.drawerRight + 1)
    expect(sizes.canScroll).toBe(true)
    await wrap.evaluate((element) => { element.scrollLeft = element.scrollWidth })
    const visibleReason = await wrap.locator('.err-history-reason').evaluate((element) => {
      const cell = element.getBoundingClientRect()
      const viewport = element.parentElement?.closest('.err-history-wrap')?.getBoundingClientRect()
      return !!viewport && cell.left < viewport.right && cell.right > viewport.left
    })
    expect(visibleReason).toBe(true)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  })

  // mobile 默认 list 视图(useFundsPreferences.ts:21)无 FundCard,改走行操作 mrow → 详情。
  // smoke 验:折叠面板可展开 + 表格在窄屏可见(workflow review critic 提的 mobile 视觉基线兜底)。
  test('mobile: list 视图行操作 → 详情 → 展开交易记录 → 表格可见', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile:走 .mrow-more 行菜单 → 详情入口')
    await page.goto('/')
    // dashboard fixture 第一个 fund 是 000001 华夏成长(funds.ts:93),mrow first 即此行
    await page.locator('.mrow-more').first().click()
    await page.getByRole('button', { name: /^详情/ }).click()
    await page.getByText('交易记录', { exact: true }).click()
    const table = page.locator('table.err-history-table')
    await expect(table).toBeVisible()
    await expect(table.getByText('⏳ 待结算赎回')).toBeVisible()
    await expect(table.getByText('✓ 卖出')).toBeVisible()
    // v1.6.37-C5:.err-history-wrap 提供横向滚动兜底,wrap 是用户实际可视边界,
    // 不应超出抽屉(table 自身可能因大份额/大 nav 而宽于 wrap,但被 overflow-x 内部滚动)
    const wrap = page.locator('.err-history-wrap')
    const wrapBox = await wrap.boundingBox()
    const drawer = page.locator('.drawer')
    const drawerBox = await drawer.boundingBox()
    expect(wrapBox).not.toBeNull()
    expect(drawerBox).not.toBeNull()
    if (wrapBox && drawerBox) {
      expect(wrapBox.x + wrapBox.width).toBeLessThanOrEqual(drawerBox.x + drawerBox.width + 1)
    }
  })
})

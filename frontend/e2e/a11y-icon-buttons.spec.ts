import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { desktopOnly, mobileOnly } from './fixtures/project'

// v1.6.25:icon-only / 符号按钮可访问名回归 —— 锁住 ×/⚙/↻/清除/视图切换 等纯图标按钮的
// aria-label / title。审计当前全齐(无缺失),此处反向守卫:防后续新增/改动图标按钮漏标可访问名。
//
// getByRole('button', { name }) 仅当按钮有可访问名且命中该名时才解析到元素 —— 一旦 aria-label
// 被删,role+name 查询查不到 → toBeVisible() 超时失败。市场条按钮 scope 到 .mkt-bar,避开与全局
// RefreshButton 等同义按钮的 strict-mode 冲突。

test.describe('icon-only 按钮可访问名(v1.6.25 a11y 回归)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
    // MarketIndexBar 在无指数(ordered.length===0)时返回 null;给 market_times 注入指数让行情条渲染,
    // 这样 ↻刷新 / ⚙指数设置 / 抽屉关闭× 才有元素可断言(buildAllIndices 读 name/price/change_pct)。
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({
        json: {
          ...dashboardPayload,
          valuation: {
            ...dashboardPayload.valuation,
            market_times: {
              cn: { status: '交易中', text: 'A股交易中', indices: [{ name: '上证指数', price: 3200.5, change_pct: 0.42 }] },
              us: { status: '已休市', text: '美股休市', indices: [{ name: '纳斯达克', price: 18000.1, change_pct: -0.3 }] },
            },
          },
        },
      })
    })
    await page.goto('/')
  })

  test('行情条 ⚙ + 搜索清除 × + 指数设置抽屉关闭 × 均有可访问名', async ({ page }) => {
    const mkt = page.locator('.mkt-bar')
    // v1.6.40 #6:行情条自带刷新 ↻ 已删(与工具栏主刷新重复),只剩设置 ⚙
    await expect(mkt.getByRole('button', { name: '刷新行情' })).toHaveCount(0)
    const gear = mkt.getByRole('button', { name: '指数设置' })
    await expect(gear).toBeVisible()

    // 搜索清除 ×(输入后渲染)
    await page.locator('.searchadd input').first().fill('纳指')
    await expect(page.locator('.searchadd').getByRole('button', { name: '清除' })).toBeVisible()

    // 打开指数设置抽屉 → 关闭 × 有可访问名
    await gear.click()
    const drawer = page.locator('.drawer')
    await expect(drawer).toBeVisible()
    await expect(drawer.getByRole('button', { name: '关闭' })).toBeVisible()
  })

  test('桌面工具栏 视图切换 ▦/☰ + 显示设置 ⚙ 有可访问名', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:移动端工具栏视图切换收进底栏')
    await expect(page.getByRole('button', { name: '卡片视图' })).toBeVisible()
    await expect(page.getByRole('button', { name: '列表视图' })).toBeVisible()
    await expect(page.getByRole('button', { name: '显示设置' })).toBeVisible()
  })

  test('桌面鼠标点击不留焦点框，键盘 Tab 仍显示清晰焦点环', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:锁住 focus-visible 输入方式语义')
    const cardButton = page.getByRole('button', { name: '卡片视图' })
    await cardButton.click()
    expect(await cardButton.evaluate((element) => element.matches(':focus-visible'))).toBe(false)
    expect(await cardButton.evaluate((element) => getComputedStyle(element).outlineStyle)).toBe('none')

    await page.keyboard.press('Tab')
    const focused = page.locator(':focus')
    await expect(focused).toBeVisible()
    expect(await focused.evaluate((element) => element.matches(':focus-visible'))).toBe(true)
    // 按钮有样式过渡，等待焦点环达到设计宽度，避免读到过渡中的浏览器默认值。
    await expect.poll(() => focused.evaluate((element) => getComputedStyle(element).outlineWidth)).toBe('2px')
  })

  test('移动底栏主导航 汇总/持仓/自选/更多 有可访问名 + 激活态(v1.9.4 M5)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:底栏仅移动端渲染')
    const bar = page.locator('.mobilebar')
    for (const name of ['汇总', '持仓', '自选', '更多']) {
      await expect(bar.getByRole('button', { name })).toBeVisible()
    }
    // 默认落地 tab 对应格有 aria-current=page;点「汇总」切视图后激活态跟随
    await bar.getByRole('button', { name: '汇总' }).click()
    await expect(bar.getByRole('button', { name: '汇总' })).toHaveAttribute('aria-current', 'page')
  })
})

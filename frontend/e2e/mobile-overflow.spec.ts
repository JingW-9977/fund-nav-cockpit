import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { expectNoHorizontalOverflow } from './fixtures/overflow'
import { mobileOnly } from './fixtures/project'
import { withAllLongNames } from './fixtures/scenarios'

// v1.6.25:把「移动端无横向溢出」从 v1.6.22 单点(汇总·今日动向)推广到主要视图的通用守卫。
// 每只基金名都替换成超长名压测 390px 布局 —— 短名两列/卡片也塞得下,测不出回归。
// 覆盖:汇总(TodayMovers/资产条)与持仓紧凑列表。
// 任何新组件日后撑破 390px,会在对应视图被这条断言抓住(失败信息带视图 label)。
// v1.6.27:全量长名构造抽到 scenarios.withAllLongNames()(改全部三只三处),消除本地同名 withLongNames。
// v1.9.40 UI-RESP:手机固定紧凑列表,卡片视图在 ≤640 已不可达(切换按钮不渲染、
//   任何 card 请求都收敛回 list)—— 原「持仓·卡片」一段换成 320px 最窄档的列表压测,
//   继续守住"最容易溢出"的那一端。

test.describe('移动端主要视图无横向溢出(v1.6.25 通用守卫)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
    // 后注册更具体的 dashboard route(Playwright 后注册者优先)注入超长基金名
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: withAllLongNames() })
    })
  })

  test('持仓列表(390 / 320)与汇总均不横向溢出', async ({ page }, testInfo) => {
    await page.clock.setFixedTime(new Date('2026-05-27T14:30:00+08:00'))
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')

    // 默认「持仓」tab + 移动默认 list 视图(useFundsPreferences:移动默认 list,首屏早现列表)
    await expect(page.locator('.mrow').first()).toBeVisible()
    await expectNoHorizontalOverflow(page, '持仓·列表')

    // 最窄档 320px:同一份超长名列表在小屏上再压一次(手机上没有卡片态可切)
    await page.setViewportSize({ width: 320, height: 800 })
    await expect(page.locator('.mrow').first()).toBeVisible()
    await expectNoHorizontalOverflow(page, '持仓·列表 320px')
    await page.setViewportSize({ width: 390, height: 844 })

    // v1.8.3:「全部」视图已无导航 tab / 卡;持仓 = 全部持仓基金,上面两档宽度已覆盖长名溢出。
    // 「汇总」tab —— 市场分布卡 + TodayMovers 长名场景(v1.6.22 原始溢出点)
    await page.locator('.mobilebar').getByRole('button', { name: '汇总', exact: true }).click()   // v1.9.4 M5:限定底栏免 strict 双命中
    await expect(page.locator('.today-movers')).toBeVisible()
    await expectNoHorizontalOverflow(page, '汇总')
  })
})

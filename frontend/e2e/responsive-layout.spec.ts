import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { gotoTab } from './fixtures/nav'
import { expectNoHorizontalOverflow } from './fixtures/overflow'
import { desktopOnly, mobileOnly } from './fixtures/project'

// v1.9.40 UI-RESP:三个断点带的响应式契约一次锁住,避免各 spec 只覆盖自己那一档。
//   ≤640  手机壳:顶部只留自定义分组 tab(系统三格交给底栏)、固定紧凑列表(无卡片入口)
//   641~768 紧凑 mrow:桌面壳但表格换 mrow → 桌面列配置不生效,「显示列」入口必须消失
//   ≥769  桌面表格:视图切换 + 「显示列」三组分组齐全,且不横向溢出
// 分组数据用默认 dashboard 夹具即可:270042 广发纳指 group='海外',派生出唯一分组 tab「海外」。

test.describe('响应式布局契约(v1.9.40 UI-RESP)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  for (const width of [320, 390, 640]) {
    test(`mobile ${width}px:顶部只剩分组 tab,系统导航走底栏`, async ({ page }, testInfo) => {
      mobileOnly(testInfo, 'mobile-only:手机壳层 ≤640')
      await page.setViewportSize({ width, height: 800 })
      await page.goto('/')
      await expect(page.locator('.mrow').first()).toBeVisible()

      // 顶部页签行只剩自定义分组:三个系统 tab 不在 DOM 里(不是隐藏,是不渲染)
      const tabs = page.getByRole('tablist', { name: '基金分组' })
      await expect(tabs).toBeVisible()
      for (const name of ['汇总', '持仓', '自选']) {
        await expect(tabs.getByRole('tab', { name, exact: true })).toHaveCount(0)
      }
      await expect(tabs.getByRole('tab', { name: '海外', exact: true })).toBeVisible()

      // 底栏是系统三格的唯一入口,切换后激活态跟随
      await gotoTab(page, testInfo, '自选')
      await expect(page.locator('.mobilebar-btn.on')).toHaveText('自选')
      await gotoTab(page, testInfo, '持仓')
      await expect(page.locator('.mobilebar-btn.on')).toHaveText('持仓')

      // 顶部分组 tab 可用:点「海外」只剩该分组的一只基金
      await tabs.getByRole('tab', { name: '海外', exact: true }).click()
      await expect(page.locator('.mrow')).toHaveCount(1)
      await expect(page.locator('.mrow-name')).toContainText('广发纳指')
      await expectNoHorizontalOverflow(page, `分组视图 ${width}px`)
    })
  }

  test('mobile:「更多」设置面里也能进分组(第二条可达路径)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:更多面板仅手机渲染')
    await page.goto('/')
    await expect(page.locator('.mrow').first()).toBeVisible()

    await page.locator('.mobilebar').getByLabel('更多').click()
    const sheet = page.getByRole('dialog', { name: '设置' })
    await expect(sheet.getByText('我的分组')).toBeVisible()
    await sheet.locator('.mset-group-chip').filter({ hasText: '海外' }).click()

    // 选完自动关面板并切到该分组
    await expect(sheet).toHaveCount(0)
    await expect(page.locator('.mrow')).toHaveCount(1)
    await expect(page.locator('.mrow-name')).toContainText('广发纳指')
    await expect(page.getByRole('tab', { name: '海外', exact: true })).toHaveAttribute('aria-selected', 'true')
  })

  test('mobile:顶部账户菜单与底栏「更多」职责不重复', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:手机才拆分账户与更多入口')
    await page.goto('/')

    await page.locator('.user-trigger').click()
    const accountMenu = page.getByRole('menu', { name: '账户操作' })
    await expect(accountMenu).toBeVisible()
    await expect(accountMenu.locator('.user-pop-email')).toHaveText('admin')
    await expect(accountMenu.locator('.user-pop-sub')).toHaveText(/账户$/)
    await expect(accountMenu.getByRole('menuitem')).toHaveCount(1)
    await expect(accountMenu.getByRole('menuitem', { name: '登出', exact: true })).toBeVisible()
    await expect(accountMenu).not.toContainText('数据与设置')
    await expect(accountMenu).not.toContainText('安全与日志')
    await page.keyboard.press('Escape')

    await page.locator('.mobilebar').getByLabel('更多').click()
    const moreSheet = page.getByRole('dialog', { name: '更多 / 设置' })
    await expect(moreSheet).toBeVisible()
    await expect(moreSheet.locator('.mset-section-title')).toHaveText(['显示', '数据与安全', '帮助'])
    await expect(moreSheet).not.toContainText('退出登录')
    await expect(moreSheet).not.toContainText('登出')
  })

  test('mobile:存量 fc-view-m=card 偏好迁移为 list,不再出现卡片', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:fc-view-m 仅手机消费')
    // 旧版本(或另一台设备)写下的移动卡片偏好
    await page.addInitScript(() => window.localStorage.setItem('fc-view-m', 'card'))
    await page.goto('/')

    await expect(page.locator('.mrow').first()).toBeVisible()
    await expect(page.locator('.fund-card')).toHaveCount(0)
    // 视图切换入口在手机上整组不渲染(留一个必被收敛回 list 的按钮只会像坏了)
    await expect(page.getByLabel('卡片视图')).toHaveCount(0)
    await expect(page.getByLabel('列表视图')).toHaveCount(0)
    // 一次性迁移:存量值被写回 list,不是每次读时静默忽略
    await expect.poll(async () => page.evaluate(() => window.localStorage.getItem('fc-view-m'))).toBe('list')
  })

  for (const width of [720, 768]) {
    test(`desktop ${width}px:紧凑 mrow 接管,不给无效的「显示列」入口`, async ({ page }, testInfo) => {
      desktopOnly(testInfo, 'desktop-only:641~768 是桌面壳层的窄窗口')
      await page.setViewportSize({ width, height: 900 })
      await page.goto('/')

      // 该区间仍有视图切换(卡片在窄窗口依然可用),切到列表
      await page.getByLabel('列表视图').click()
      await expect(page.locator('.mrow').first()).toBeVisible()
      await expect(page.locator('.table-wrap')).toBeHidden()

      // 列表由 mrow 渲染 → 桌面表格列配置不生效,入口必须不存在
      await page.getByLabel('显示设置').click()
      await expect(page.locator('.settings-pop')).toBeVisible()
      await expect(page.getByRole('button', { name: /显示列/ })).toHaveCount(0)
      await expectNoHorizontalOverflow(page, `紧凑 mrow ${width}px`)
    })
  }

  for (const width of [820, 1024, 1280]) {
    test(`desktop ${width}px:表格 +「显示列」三组分组齐全`, async ({ page }, testInfo) => {
      desktopOnly(testInfo, 'desktop-only:≥769 才走桌面表格')
      await page.setViewportSize({ width, height: 900 })
      await page.goto('/')

      await page.getByLabel('列表视图').click()
      await expect(page.locator('.table-wrap')).toBeVisible()
      await expect(page.locator('.fund-row').first()).toBeVisible()

      await page.getByLabel('显示设置').click()
      await page.getByRole('button', { name: /显示列/ }).click()
      const cfg = page.locator('.sort-cfg')
      await expect(cfg).toBeVisible()
      await expect(cfg.getByRole('checkbox', { name: '模型可信度' })).toBeHidden()
      await cfg.locator('summary').click()
      await expect(cfg.getByRole('checkbox', { name: '模型可信度' })).toBeVisible()
      await expect(cfg.locator('.sort-cfg-group legend')).toHaveText(['常用', '估值诊断', '持仓明细'])
      // 净值日固定跟在涨跌幅下，不再另设重复的「数据日期」列；三组仍完整提供其余全部列。
      await expect(cfg.getByRole('checkbox')).toHaveCount(11)
      for (const name of ['收益误差', '展示净值', '最新涨幅', '估值时间', '持有天数', '成本净值']) {
        await expect(cfg.getByRole('checkbox', { name, exact: true })).toHaveCount(0)
      }
      await expect(cfg.getByLabel('数据日期', { exact: true })).toHaveCount(0)
      await expect(cfg.getByText(/窄窗口会自动收起/)).toHaveCount(0)
      await expect(cfg.getByRole('checkbox', { name: '涨跌幅' })).toHaveCount(0)
      await expectNoHorizontalOverflow(page, `桌面表格 ${width}px`)
    })
  }

  test('desktop 1280×720:列设置完整留在视口内且重置操作可见', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:复现评审报告中的 1280×720 短视口')
    await page.setViewportSize({ width: 1280, height: 720 })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    await page.getByLabel('显示设置').click()
    await page.getByRole('button', { name: /显示列/ }).click()

    const cfg = page.locator('.sort-cfg')
    await expect(cfg).toBeVisible()
    await expect(cfg.getByRole('button', { name: /恢复默认/ })).toBeVisible()
    const box = await cfg.boundingBox()
    expect(box, '列设置弹层应可测量').not.toBeNull()
    expect(box!.y).toBeGreaterThanOrEqual(8)
    expect(box!.y + box!.height).toBeLessThanOrEqual(712)
  })
})

import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { mobileOnly } from './fixtures/project'

// v1.6.27:浮层(overlay)通用行为 e2e —— 守护 src/components/useDialog.ts 共享 hook
// 给 Modal / DetailDrawer / MarketIndexSettingsDrawer / RowActionSheet
// 提供的三项契约:
//   1. Esc 关闭(useEscapeStack —— 只栈顶响应,嵌套不一起关);
//   2. 点遮罩(scrim)关闭、点弹层内部不关(onClick stopPropagation);
//   3. 关闭后焦点 restore 回触发元素(useDialogA11y)。
//
// 本轮只测「现有行为」,不改任何组件。这些浮层全部在移动端可达(底栏「设置」、列表 mrow、
// 行级 ⋯),故统一跑在 mobile-chrome project;每个 test 用 test.skip 守门。
// (v1.12.60 误差诊断抽屉删除，原第 3 项用例随之移除。)
//
// ★ RowActionSheet scrim 平台差异(已读 RowActionSheet.tsx 核实):移动端走底部 sheet 分支,
//   遮罩类名是 .sortsheet-scrim(可点关闭,onClick={onClose});.rowpop-scrim 是桌面 portal
//   分支(锚定 ⋯ 下方 popover)才有的类,移动端不渲染。故本文件 RowActionSheet 用 .sortsheet-scrim。

test.describe('Overlay behavior (useDialog hook contract)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
    await page.goto('/')
  })

  // 1. Settings Modal —— Esc / scrim / 内部点不关 / 焦点 restore
  test('Settings Modal: Esc / scrim-click 关闭、内部点不关、关闭后焦点 restore', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    const trigger = page.locator('.mobilebar').getByLabel('更多')   // v1.9.4 M5:底栏「设置」改「更多」
    const dialog = page.getByRole('dialog', { name: '设置' })

    // open + 确认
    await trigger.click()
    await expect(dialog).toBeVisible()

    // Esc 关闭
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)

    // scrim-click 关闭:点角落(8,8)命中 backdrop 而非居中卡片
    await trigger.click()
    await expect(dialog).toBeVisible()
    await page.locator('.modal-scrim').click({ position: { x: 8, y: 8 } })
    await expect(dialog).toHaveCount(0)

    // 内部点不关:点 .modal-title(弹层内部,stopPropagation)
    await trigger.click()
    await expect(dialog).toBeVisible()
    await dialog.locator('.modal-title').click()
    await expect(dialog).toBeVisible()
    // 收尾关闭(Esc),为下一段焦点断言留干净状态
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)

    // 焦点 restore:open 后 Esc 关闭 → 触发按钮重新获焦
    await trigger.click()
    await expect(dialog).toBeVisible()
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)
    await expect(trigger).toBeFocused()
  })

  // 2. DetailDrawer —— Esc / scrim
  test('DetailDrawer: Esc / scrim-click 关闭', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    // 移动端默认「列表视图」+「持仓」tab(3 只持仓),.mrow 首屏即存在
    const dialog = page.getByRole('dialog', { name: '基金估值详情' })

    // open + 确认
    await page.locator('.mrow').first().click()
    await expect(dialog).toBeVisible()

    // 原生折叠标题在 Tab 顺序内，已经访问过但隐藏的面板不应留下焦点。
    await dialog.getByRole('button', { name: '业绩走势' }).click()
    await dialog.getByRole('button', { name: '我的收益' }).click()
    const last = dialog.locator('summary').filter({ hasText: '交易记录' })
    await last.focus()
    await page.keyboard.press('Tab')
    await expect(dialog.getByRole('button', { name: '关闭', exact: true })).toBeFocused()
    await page.keyboard.press('Shift+Tab')
    await expect(last).toBeFocused()

    // Esc 关闭
    await page.keyboard.press('Escape')
    await expect(dialog).toHaveCount(0)

    // scrim-click 关闭:.drawer-scrim 角落
    await page.locator('.mrow').first().click()
    await expect(dialog).toBeVisible()
    await page.locator('.drawer-scrim').click({ position: { x: 8, y: 8 } })
    await expect(dialog).toHaveCount(0)
  })

  // 4. RowActionSheet —— Esc / scrim(移动端遮罩类名 .sortsheet-scrim)
  test('RowActionSheet: Esc / scrim-click 关闭', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    // 移动端底部 sheet:role="dialog",动作项是 .sortsheet-row;「详情 / 走势」匹配 /^详情/
    const detailBtn = page.getByRole('button', { name: /^详情/ })

    // open + 确认
    await page.locator('.mrow-more').first().click()
    await expect(detailBtn).toBeVisible()

    // Esc 关闭(详情按钮消失)
    await page.keyboard.press('Escape')
    await expect(detailBtn).toHaveCount(0)

    // scrim-click 关闭:移动端 .sortsheet-scrim 角落(非 .rowpop-scrim,后者是桌面 portal 分支)
    await page.locator('.mrow-more').first().click()
    await expect(detailBtn).toBeVisible()
    await page.locator('.sortsheet-scrim').click({ position: { x: 8, y: 8 } })
    await expect(detailBtn).toHaveCount(0)
  })
})

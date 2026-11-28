import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { expectNoHorizontalOverflow } from './fixtures/overflow'
import { mobileOnly } from './fixtures/project'

// v1.10.17(T59):移动端边缘视口专项 —— 320px 主路径已有覆盖(mobile-overflow / responsive-layout),
// 这里补四档:360px(安卓最常见窄机)、字体放大(以 125% 页面缩放近似安卓「字体大小」放大:
// 文字与盒子同比放大、有效布局宽度 312px)、软键盘(视口高度骤降到 ~460px)、iPhone 安全区
// (CDP Emulation.setSafeAreaInsetsOverride 注入 env(safe-area-inset-*),不支持时显式 skip)。
// 全部用默认 dashboard 夹具,不依赖真机。

test.describe('移动端边缘视口(v1.10.17 T59)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('360px:列表 / 详情抽屉 / 汇总均不横向溢出,底栏完整可点', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:手机壳层')
    // 今日榜单只纳入「今天」的真实持仓,夹具日期固定 2026-05-27(与 mobile-overflow 同)
    await page.clock.setFixedTime(new Date('2026-05-27T14:30:00+08:00'))
    await page.setViewportSize({ width: 360, height: 780 })
    await page.goto('/')
    const first = page.locator('.mrow').first()
    await expect(first).toBeVisible()
    await expectNoHorizontalOverflow(page, '持仓·列表 360px')

    // 底栏三格都在视口内、各自 ≥ 44px 高(触摸下限)
    const bar = page.locator('.mobilebar')
    await expect(bar).toBeVisible()
    for (const name of ['汇总', '持仓', '自选']) {
      const box = await bar.getByRole('button', { name, exact: true }).boundingBox()
      expect(box, `底栏「${name}」应可见`).not.toBeNull()
      expect(box!.x + box!.width, `底栏「${name}」不应越出 360px`).toBeLessThanOrEqual(360 + 1)
      expect(box!.height).toBeGreaterThanOrEqual(44)
    }

    // 详情抽屉(底部 sheet)在 360 宽下同样不溢出,且关闭按钮可达
    await first.click()
    const drawer = page.locator('.drawer')
    await expect(drawer).toBeVisible()
    await expectNoHorizontalOverflow(page, '详情抽屉 360px')
    const drawerBox = await drawer.boundingBox()
    expect(drawerBox!.width).toBeLessThanOrEqual(360 + 1)
    await drawer.locator('.drawer-close').click()
    await expect(drawer).toBeHidden()

    await bar.getByRole('button', { name: '汇总', exact: true }).click()
    await expect(page.locator('.today-movers')).toBeVisible()
    await expectNoHorizontalOverflow(page, '汇总 360px')
  })

  test('字体放大(125% 缩放近似):390px 下不横向溢出,首行与底栏仍在首屏', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:手机壳层')
    await page.goto('/')
    await expect(page.locator('.mrow').first()).toBeVisible()
    // 安卓「字体大小」会同时放大 px 文字;Chromium 无法直接模拟该设置,用根元素 zoom 1.25
    // 做同比放大(文字 + 盒子),有效布局宽度 390 / 1.25 = 312px,比 320 档还窄一截。
    await page.addStyleTag({ content: 'html { zoom: 1.25; }' })
    await expect(page.locator('.mrow').first()).toBeVisible()
    await expectNoHorizontalOverflow(page, '持仓·列表 125% 缩放')
    const viewportH = page.viewportSize()!.height
    const firstBox = await page.locator('.mrow').first().boundingBox()
    expect(firstBox, '首行应有布局').not.toBeNull()
    expect(firstBox!.y + firstBox!.height, '放大后首行仍在首屏内').toBeLessThanOrEqual(viewportH)
    const barBox = await page.locator('.mobilebar').boundingBox()
    expect(barBox!.y + barBox!.height, '底栏贴底不越界').toBeLessThanOrEqual(viewportH + 1)
    // 放大后名称仍单行省略而不是撑破行(行高上限 92 × 1.25)
    const rowHeights = await page.locator('.mrow').evaluateAll((els) => els.map((e) => e.getBoundingClientRect().height))
    for (const h of rowHeights) expect(h).toBeLessThanOrEqual(92 * 1.25 + 1)
  })

  test('软键盘:视口高度骤降时搜索框仍在可视区、不被底栏盖住、无横向溢出', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:手机壳层')
    await page.goto('/')
    const input = page.locator('.searchadd input').first()
    await expect(input).toBeVisible()
    await input.click()
    await expect(input).toBeFocused()
    // 安卓 Chrome 弹出软键盘 = layout viewport 高度缩到 ~460px(844 − 键盘 ~384)
    await page.setViewportSize({ width: 390, height: 460 })
    await expect(input).toBeFocused()
    await input.fill('纳指')
    const inputBox = await input.boundingBox()
    expect(inputBox, '搜索框应有布局').not.toBeNull()
    expect(inputBox!.y).toBeGreaterThanOrEqual(0)
    expect(inputBox!.y + inputBox!.height, '搜索框应仍在缩小后的视口内').toBeLessThanOrEqual(460)
    const barBox = await page.locator('.mobilebar').boundingBox()
    if (barBox) {
      expect(inputBox!.y + inputBox!.height, '底栏不得盖住正在输入的搜索框').toBeLessThanOrEqual(barBox.y + 1)
    }
    await expectNoHorizontalOverflow(page, '软键盘态 390×460')
    // 清除按钮(输入后渲染)也在视口内可点
    const clear = page.locator('.searchadd').getByRole('button', { name: '清除' })
    await expect(clear).toBeVisible()
    await page.setViewportSize({ width: 390, height: 844 })
    await expect(input).toBeVisible()
  })

  test('iPhone 安全区:注入 env(safe-area-inset-*) 后顶栏 / 底栏 / 抽屉按 inset 加厚', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only:手机壳层')
    await page.goto('/')
    await expect(page.locator('.mrow').first()).toBeVisible()
    const cdp = await page.context().newCDPSession(page)
    try {
      await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: 47, bottom: 34, left: 0, right: 0 } })
    } catch (e) {
      test.skip(true, `本 Chromium 不支持 Emulation.setSafeAreaInsetsOverride:${String(e)}`)
    }
    await page.reload()
    await expect(page.locator('.mrow').first()).toBeVisible()
    const header = page.locator('.app-header')
    const pads = await header.evaluate((el) => {
      const cs = getComputedStyle(el)
      return { top: parseFloat(cs.paddingTop), height: el.getBoundingClientRect().height }
    })
    expect(pads.top, '顶栏 padding-top 应等于刘海 inset').toBeCloseTo(47, 0)
    const barPad = await page.locator('.mobilebar').evaluate((el) => parseFloat(getComputedStyle(el).paddingBottom))
    expect(barPad, '底栏 padding-bottom = 6 + 手势条 34').toBeCloseTo(40, 0)
    await page.locator('.mrow').first().click()
    const drawerPad = await page.locator('.drawer').evaluate((el) => parseFloat(getComputedStyle(el).paddingBottom))
    expect(drawerPad, '抽屉 padding-bottom = 20 + 34').toBeCloseTo(54, 0)
    await expectNoHorizontalOverflow(page, '安全区态')
    await cdp.send('Emulation.setSafeAreaInsetsOverride', { insets: { top: 0, bottom: 0, left: 0, right: 0 } }).catch(() => undefined)
  })
})

import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { gotoSummary, openReturnsDetails } from './fixtures/nav'
import { mobileOnly } from './fixtures/project'
import { expectMinTouchTarget } from './fixtures/touch'

// v1.6.24:固化移动端交互控件触控热区,防后续 CSS 改动悄悄把尺寸改回去。
// 尺寸断言用 boundingBox(参照 market-index.spec.ts「移动端:齿轮设置热区 ≥34px」范式)。
// 风险 / 收益质量 / 标签筛选在「筛选」popover；button.acc-chip 只剩详情抽屉里的「重试」(v1.12.60 删除误差诊断)。
test.describe('移动端触控热区(v1.6.23 固化)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('筛选 fpchip 高 ≥34px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    // v1.6.40 #4:风险/质量/标签筛选 chip 在「筛选(N)」popover
    await page.locator('.filter-btn').click()
    await expectMinTouchTarget(page.locator('.fpchip').first(), { h: 34, label: 'fpchip' })
  })

  test('详情抽屉「重试」button.acc-chip ≥34px + drawer-close ≥44px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    // 误差记录接口失败 → 详情抽屉「估值误差」段出「暂不可用 · 重试」
    await page.route('**/api/error-history*', (route) => route.fulfill({ status: 500, json: { detail: 'error history down' } }))
    await page.goto('/')
    await page.locator('.fund-mlist .mrow-name').filter({ hasText: '广发纳指' }).click()
    const drawer = page.getByRole('dialog', { name: '基金估值详情' })
    await drawer.getByText('估值误差').click()
    await expect(drawer.getByText(/误差记录暂不可用/)).toBeVisible()
    await expectMinTouchTarget(drawer.locator('button.acc-chip').first(), { h: 34, label: 'button.acc-chip' })
    await expectMinTouchTarget(drawer.locator('.drawer-close').first(), { w: 44, h: 44, label: 'drawer-close' })
  })

  test('searchadd-clear ≥30px(搜索清除 ×)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    // 清除 × 仅在搜索框有内容时渲染
    await page.locator('.searchadd input').first().fill('纳指')
    await expectMinTouchTarget(page.locator('.searchadd-clear'), { w: 30, h: 30, label: 'searchadd-clear' })
  })

  test('mrow-more ⋯ ≥34px(v1.6.46 行密度 40→34 后的下限,codex fold 补覆盖)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    // v1.9.40 UI-RESP:手机固定紧凑列表,视图切换按钮已不渲染 —— mrow 首屏直接在
    await expectMinTouchTarget(page.locator('.mrow-more').first(), { w: 34, h: 34, label: 'mrow-more' })
  })

  test('行内 ⋯ 视觉保持 34px,透明扩展区把实际可点范围扩到 44px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    const more = page.locator('.mrow-more').first()
    const box = (await more.boundingBox())!
    expect(box.width).toBeLessThanOrEqual(35)
    // 伪元素不计入 boundingBox:用 elementFromPoint 取按钮外 4px 处,应仍命中 ⋯(左侧与下方)。
    const hits = await page.evaluate((b) => [
      [b.x - 4, b.y + b.height / 2],
      [b.x + b.width / 2, b.y + b.height + 4],
    ].map(([x, y]) => !!document.elementFromPoint(x, y)?.closest('.mrow-more')), box)
    expect(hits).toEqual([true, true])
  })

  test('v1.9.4 M1/M6:设置行(更多面板)+ compact 资产条 ≥40px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    // 列表页(非汇总)资产摘要压成一行 compact 条,整条为按钮
    await expectMinTouchTarget(page.locator('.asset-bar-compact'), { h: 40, label: 'asset-bar-compact' })
    // 设置面走底栏「更多」(v1.9.4 M5 主导航)
    await page.locator('.mobilebar').getByRole('button', { name: '更多' }).click()
    await expectMinTouchTarget(page.locator('.settings-row').first(), { h: 40, label: 'settings-row' })
  })

  test('v1.9.4 M1:详情抽屉 dt-tab ≥40px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    await page.locator('.mrow').first().click()
    await expectMinTouchTarget(page.locator('.dt-tab').first(), { h: 40, label: 'dt-tab' })
  })

  test('v1.9.16:详情抽屉四个主操作热区均 ≥44px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    await page.locator('.mrow').first().click()

    const drawer = page.getByRole('dialog', { name: '基金估值详情' })
    const actions = drawer.locator('.drawer-actions > button, .drawer-actions > .drawer-more-wrap > button')
    await expect(actions).toHaveCount(4)
    for (let i = 0; i < await actions.count(); i += 1) {
      await expectMinTouchTarget(actions.nth(i), { h: 44, label: `drawer-action[${i}]` })
    }
  })

  test('v1.9.4 M1:市场上下文条关闭 × ≥40px(汇总 → 市场卡进入)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    await page.locator('.mobilebar').getByRole('button', { name: '汇总' }).click()
    await page.locator('.sum-card-market').first().click()
    await expectMinTouchTarget(page.locator('.mkt-sumbar-close'), { w: 40, h: 40, label: 'mkt-sumbar-close' })
  })

  test('数据入口收敛:首页只留收益明细，完整操作在底部面板且热区≥34px', async ({ page }, testInfo) => {
    await page.clock.setFixedTime(new Date('2026-05-27T14:30:00+08:00'))
    mobileOnly(testInfo, 'mobile-only')
    await page.setViewportSize({ width: 320, height: 800 })

    await page.goto('/')
    await page.locator('.mobilebar').getByRole('button', { name: '汇总', exact: true }).click()
    const overview = page.getByTestId('portfolio-returns-chart')
    await expectMinTouchTarget(overview.getByRole('button', { name: '收益明细' }), { h: 34, label: '收益明细' })
    await expect(overview.locator('.returns-footer')).toHaveCount(0)
    const details = await openReturnsDetails(page, testInfo)
    const ranges = details.getByLabel('收益图时间范围')
    const rangeOverflow = await ranges.evaluate((element) => element.scrollWidth - element.clientWidth)
    expect(rangeOverflow).toBeLessThanOrEqual(1)
    const actions = details.locator('.returns-footer > button:visible')
    await expect(actions).toHaveCount(1)
    for (let i = 0; i < await actions.count(); i += 1) {
      await expectMinTouchTarget(actions.nth(i), { h: 34, label: `returns-footer button[${i}]` })
    }

    const rowCounts = await actions.evaluateAll((elements) => {
      const counts = new Map<number, number>()
      for (const element of elements) {
        const top = Math.round(element.getBoundingClientRect().top)
        counts.set(top, (counts.get(top) ?? 0) + 1)
      }
      return Array.from(counts.values())
    })
    expect(rowCounts).toEqual([1])
    // 明细面板可滚动，分开读取 boundingBox 会触发两次 scrollIntoView，坐标不属于同一滚动帧。
    const layout = await details.evaluate((element) => {
      const rect = (selector: string) => {
        const box = element.querySelector(selector)?.getBoundingClientRect()
        return box ? { y: box.y, height: box.height } : null
      }
      return {
        plot: rect('.returns-plot-wrap'),
        actions: rect('.returns-footer'),
      }
    })
    expect(layout.plot).not.toBeNull()
    expect(layout.actions).not.toBeNull()
    expect(layout.actions!.y).toBeGreaterThan(layout.plot!.y + layout.plot!.height)
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)
    expect(overflow).toBe(0)
    await page.getByRole('button', { name: '关闭' }).click()
    await expectMinTouchTarget(page.locator('.tm-row').first(), { h: 34, label: 'tm-row' })
  })

  test('prod UI 复验:移动排序与可点收益状态标签热区 ≥34px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    await expectMinTouchTarget(page.locator('.sortchip').first(), { h: 34, label: 'sortchip' })
    // 桌面表格/卡片节点仍在 DOM 但被移动样式隐藏;限定真实可见的移动列表行,避免抓到隐藏副本。
    await expectMinTouchTarget(page.locator('.mrow button.tag-btn').first(), { h: 34, label: 'mrow button.tag-btn' })
  })

  test('v1.13.3 Review R1 P3:今日预估分市场行 ≥44px 且行间留空，标题 ⓘ 说明按钮 ≥32px', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    await page.goto('/')
    await gotoSummary(page, testInfo)
    const rows = page.getByTestId('today-focus').locator('button.tf-mkt')
    await expect(rows).toHaveCount(2)
    await expectMinTouchTarget(rows.nth(0), { h: 44, label: 'tf-mkt[0]' })
    await expectMinTouchTarget(rows.nth(1), { h: 44, label: 'tf-mkt[1]' })
    const [first, second] = await Promise.all([rows.nth(0).boundingBox(), rows.nth(1).boundingBox()])
    expect(second!.y - (first!.y + first!.height), '相邻市场行间距').toBeGreaterThanOrEqual(4)
    await page.getByTestId('portfolio-returns-chart').locator('.returns-overview-line').first().waitFor({ state: 'attached' })
    for (const name of ['今日预估说明', '总资产说明', '持有收益说明', '近30日收益说明', '市场分布说明']) {
      await expectMinTouchTarget(page.getByRole('button', { name }), { w: 32, h: 32, label: name })
    }
  })
})

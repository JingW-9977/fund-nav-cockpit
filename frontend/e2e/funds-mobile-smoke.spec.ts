import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { mobileOnly } from './fixtures/project'

// v1.6.27:移动端主路径轻量 smoke —— 不做像素/数值断言,只验"元素出现 / 交互可用 /
// 不白屏"。一条 test 串起新用户从开页到关弹窗的完整主路径,任一环节渲染崩了(白屏)
// 都会在这里红出来,比逐个细测更早暴露集成层回归。
// 仅 mobile-chrome(Pixel 5)跑:这些是移动专属布局/底栏/抽屉,桌面无意义。

test.describe('Funds mobile smoke', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('mobile: 主路径 smoke(开页→切 tab→搜索→详情→设置→收益明细→关闭)', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')

    // /api/fund-search 是搜索框下拉的数据源。mockApi 对未匹配的 /api/* 一律回 {}(无 results
    // 字段)→ SearchAddBar 的 results.filter 会在空 payload 上炸(白屏)。这不是产品 bug(生产
    // 必带 results),是 mock 缺字段;补一条返回合法空结果的 route,让下拉走"未找到匹配"分支。
    await page.route('**/api/fund-search**', async (route) => {
      await route.fulfill({ json: { keyword: '', results: [] } })
    })

    await page.goto('/')

    // 0. 开页:搜索框 input + 第一条 mrow 都已渲染(列表非空、不白屏)。
    //    移动默认 list 视图(useFundsPreferences fc-view-m),mrow 首屏直接现,无需切「列表视图」。
    await expect(page.locator('.searchadd-field input')).toBeVisible()
    await expect(page.locator('.mrow').first()).toBeVisible()
    // 新用户默认激活「持仓」tab(v1.6.21 持仓优先)。
    // v1.9.40 UI-RESP:手机顶部不再渲染系统 tab,激活态唯一真源是底栏。
    await expect(page.locator('.mobilebar-btn.on')).toHaveText('持仓')

    // 1. 切 tab:点「自选」→ 激活态跟手切过去,再回「持仓」(默认)继续。
    //    v1.8.3:「全部」已无导航 tab / 卡;持仓含全部持仓基金(招商白酒在持仓里),搜索照旧。
    // v1.9.4 M5:底栏成为主导航;v1.9.40 UI-RESP 后它是手机上三大主视图的唯一入口。
    await page.locator('.mobilebar').getByRole('button', { name: '自选', exact: true }).click()
    await expect(page.locator('.mobilebar-btn.on')).toHaveText('自选')
    await page.locator('.mobilebar').getByRole('button', { name: '持仓', exact: true }).click()
    await expect(page.locator('.mobilebar-btn.on')).toHaveText('持仓')

    // 2. 搜索:输入「白酒」→ 下拉展开 + 列表过滤到唯一命中(招商白酒)。
    await page.getByRole('combobox').fill('白酒')
    await expect(page.locator('.searchadd-dd')).toBeVisible()
    await expect(page.locator('.mrow')).toHaveCount(1)
    await expect(page.locator('.mrow-name').first()).toContainText('白酒')
    // 清空 query → 列表回到全量,后续步骤不被搜索过滤影响。
    await page.locator('.searchadd-clear').click()
    await expect(page.locator('.mrow').first()).toBeVisible()

    // 3. 详情抽屉:点首行 → 估值详情抽屉打开 → × 关闭 → 抽屉消失。
    await page.locator('.mrow').first().click()
    const detail = page.getByRole('dialog', { name: '基金估值详情' })
    await expect(detail).toBeVisible()
    await page.locator('.drawer-close').click()
    await expect(detail).toHaveCount(0)

    // 4. 设置面:底栏「更多」(v1.9.4 M5)→ 设置弹窗打开 → 右上 ×(M2 删了底部 footer)→ 消失。
    await page.locator('.mobilebar').getByLabel('更多').click()
    const settings = page.getByRole('dialog', { name: '设置' })
    await expect(settings).toBeVisible()
    await settings.locator('.drawer-close').click()
    await expect(settings).toHaveCount(0)

    // 5. 收益明细:底栏切汇总 → 收益明细 → 数据说明里只读显示持仓数据状态
    //    (v1.12.60 删除误差诊断，不再是入口按钮)→ × 关闭。
    await page.locator('.mobilebar').getByRole('button', { name: '汇总', exact: true }).click()
    await page.getByRole('button', { name: '收益明细' }).click()
    const returnsDetails = page.getByTestId('portfolio-returns-detail')
    await returnsDetails.getByRole('button', { name: /数据说明/ }).click()
    await expect(returnsDetails.locator('.returns-data-status')).toContainText('数据状态')
    await expect(returnsDetails.getByRole('button', { name: /数据状态/ })).toHaveCount(0)
    await page.getByRole('dialog', { name: '收益明细' }).locator('.drawer-close').click()
    await expect(returnsDetails).toHaveCount(0)

    // 6. 收尾:所有遮罩归零,回持仓主列表仍在(不白屏;v1.9.4 M6 汇总页无 mrow,先切回)。
    await expect(page.locator('.modal-scrim')).toHaveCount(0)
    await expect(page.locator('.drawer-scrim')).toHaveCount(0)
    await page.locator('.mobilebar').getByRole('button', { name: '持仓', exact: true }).click()
    await expect(page.locator('.mrow').first()).toBeVisible()
  })

  test('mobile: 搜索无命中显示空态与「按代码添加」入口(v1.6.28 极端态)', async ({ page }, testInfo) => {
    // v1.6.28 建议 7:补极端态 e2e —— 搜索 0 命中时下拉应给空态文案,不静默消失。
    // 读 SearchAddBar.tsx:showDD = focused && kw.length>0(有输入即展开下拉);
    //   results=[] 且非 searching → .searchadd-dd-empty「没有找到可场外申购的基金」+「按代码添加」按钮
    //   (无 role=option 候选项)。
    mobileOnly(testInfo, 'mobile-only')
    // /api/fund-search 对任意关键词返回合法空结果(results:[]),驱动下拉走「未找到匹配」分支。
    await page.route('**/api/fund-search**', async (route) => {
      await route.fulfill({ json: { keyword: '不存在的基金', results: [] } })
    })
    await page.goto('/')
    // focus 搜索框 + 输入一个生产里也不会命中的关键词。
    const input = page.getByRole('combobox')
    await input.click()
    await input.fill('不存在的基金')
    // 下拉展开(有输入即 showDD),但无 role=option 候选项。
    const dd = page.locator('.searchadd-dd')
    await expect(dd).toBeVisible()
    await expect(dd.locator('[role="option"]')).toHaveCount(0)
    await expect(dd.locator('.searchadd-dd-empty')).toContainText('没有找到可场外申购的基金')
    // 兜底入口:打开添加面板,按代码添加(预填当前关键字)。
    await dd.getByRole('button', { name: '按代码添加' }).click()
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('添加基金')
    await expect(modal.getByLabel('搜索基金')).toHaveValue('不存在的基金')
  })

  test('mobile:详情收益状态标签保持单行,长说明只压缩值区', async ({ page }, testInfo) => {
    mobileOnly(testInfo, 'mobile-only')
    const echoPosition = {
      ...dashboardPayload.portfolio.positions[0],
      estimated_daily_pnl: 168.97,
      estimated_daily_pnl_time: '2026-07-10',
      estimated_daily_pnl_status: 'echo_official',
      estimated_daily_pnl_source: '官方',
      official_daily_pnl: null,
      official_daily_pnl_status: 'stale',
      official_nav_date: '2026-07-10',
    }
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({
        json: {
          ...dashboardPayload,
          portfolio: {
            ...dashboardPayload.portfolio,
            positions: [echoPosition, ...dashboardPayload.portfolio.positions.slice(1)],
          },
        },
      })
    })

    await page.goto('/')
    await page.locator('.mrow').filter({ hasText: '广发纳指' }).click()
    const detail = page.getByRole('dialog', { name: '基金估值详情' })
    const echoHeading = detail.locator('.myret-k').filter({ hasText: '最近确认收益' })
    await expect(echoHeading).toBeVisible()

    const statusLabel = detail.locator('.myret-explain .drawer-row-label').first()
    const statusMetrics = await statusLabel.evaluate((element) => {
      const rect = element.getBoundingClientRect()
      const style = getComputedStyle(element)
      const range = document.createRange()
      range.selectNodeContents(element)
      const textLines = new Set(Array.from(range.getClientRects()).map((line) => Math.round(line.top))).size
      return {
        width: rect.width,
        flexShrink: style.flexShrink,
        whiteSpace: style.whiteSpace,
        textLines,
      }
    })
    expect(statusMetrics.flexShrink).toBe('0')
    expect(statusMetrics.whiteSpace).toBe('nowrap')
    expect(statusMetrics.width).toBeGreaterThan(20)
    expect(statusMetrics.textLines).toBe(1)

    const echoTag = echoHeading.locator('.tag')
    const tagMetrics = await echoTag.evaluate((element) => {
      const rect = element.getBoundingClientRect()
      const style = getComputedStyle(element)
      return {
        height: rect.height,
        lineHeight: Number.parseFloat(style.lineHeight),
        whiteSpace: style.whiteSpace,
      }
    })
    expect(tagMetrics.whiteSpace).toBe('nowrap')
    expect(tagMetrics.height).toBeLessThan(tagMetrics.lineHeight * 1.25)
  })
})

import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { expectNoHorizontalOverflow } from './fixtures/overflow'
import { desktopOnly } from './fixtures/project'

// v1.12.60:10-29 Windows Chrome 实测 —— 320 px 窗口展开收益明细「数据说明」后出现经典滚动条(约 16 px),
// 摘要列被挤窄,「官方累计收益 / 累计收益金额」后的截至日期被省略号截掉。headless Chrome 隐藏滚动条,
// 这里用 304 px 视口等效复现内容宽度:截至日期放不下时整体换到第二行,同一行两格的数值仍底部对齐。
test('收益明细摘要 304px:截至日期不被截断，同行数值底部对齐', async ({ page }, testInfo) => {
  desktopOnly(testInfo, 'desktop-only:窄窗口桌面浏览器(经典滚动条)场景')
  await mockApi(page)
  await page.setViewportSize({ width: 304, height: 700 })
  await page.goto('/')
  await page.locator('.mobilebar').getByRole('button', { name: '汇总', exact: true }).click()
  await page.getByTestId('portfolio-returns-chart').getByRole('button', { name: '收益明细' }).click()
  const details = page.getByTestId('portfolio-returns-detail')
  await details.getByRole('button', { name: /数据说明/ }).click()
  const kpis = details.locator('.returns-kpi')
  await expect(kpis).toHaveCount(4)
  await expect(kpis.first().locator('em')).toContainText('截至')
  await expect(kpis.nth(1).locator('em')).toHaveText('估算于 05-28 14:30')

  const layout = await kpis.evaluateAll((elements) => elements.map((kpi) => {
    const label = kpi.querySelector(':scope > span') as HTMLElement
    const date = label.querySelector('em')
    const labelRect = label.getBoundingClientRect()
    const dateRect = date?.getBoundingClientRect() ?? null
    return {
      text: label.textContent,
      clipped: label.scrollWidth > label.clientWidth + 1
        || (dateRect != null && (dateRect.right > labelRect.right + 1 || dateRect.bottom > labelRect.bottom + 1)),
      valueTop: Math.round(kpi.querySelector('strong')!.getBoundingClientRect().top),
      valueBottom: Math.round(kpi.querySelector('strong')!.getBoundingClientRect().bottom),
    }
  }))
  for (const kpi of layout) expect(kpi.clipped, `${kpi.text} 被截断`).toBe(false)
  // 两列网格:第 1/2 格同行、第 3/4 格同行，数值底边对齐。
  expect(Math.abs(layout[0].valueBottom - layout[1].valueBottom)).toBeLessThanOrEqual(1)
  expect(Math.abs(layout[2].valueBottom - layout[3].valueBottom)).toBeLessThanOrEqual(1)
  await expectNoHorizontalOverflow(page, '304px 收益明细')
})

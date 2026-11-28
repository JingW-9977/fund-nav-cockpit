import type { Page, TestInfo } from '@playwright/test'

/** v1.9.4 M5/M6 spec 导航适配单点。
 *  - M5:底栏成为移动主导航(汇总/持仓/自选/更多),与页内 vtabs 同名 —— 裸
 *    getByRole({ name: '汇总' }) 在 mobile 会 strict 撞双元素,切 tab 统一走这里
 *    (mobile 用底栏,desktop 用页内 vtabs)。
 *  - v1.9.47:完整收益图只在汇总页，桌面/移动列表页都是 compact 一行条 ——
 *    看收益明细前两端都先切汇总。 */
export const isMobileProject = (t: TestInfo) => t.project.name.startsWith('mobile')

/** v1.9.40 UI-RESP:手机顶部已不再渲染系统 tab(汇总/持仓/自选),三格只在底栏 ——
 *  mobile 必须走 .mobilebar,desktop 仍走页内 .vtabs。所有切 tab 统一经此。
 *
 *  ★ 两端 role 不同:底栏是 <nav> 里的普通 button,页内 tabs 显式 role="tab"(显式 role
 *  覆盖隐式 button,getByRole('button') 取不到)—— 分支各用各的 role,别合并成一句。 */
export async function gotoTab(page: Page, testInfo: TestInfo, label: '汇总' | '持仓' | '自选') {
  if (isMobileProject(testInfo)) {
    await page.locator('.mobilebar').getByRole('button', { name: label, exact: true }).click()
    return
  }
  await page.locator('.vtabs').getByRole('tab', { name: label, exact: true }).click()
}

/** v1.9.40 UI-RESP:手机固定紧凑列表(卡片入口已移除) —— 桌面仍切卡片视图消除
 *  「桌面表格 + 移动 mrow 双渲染」造成的 getByText 歧义;手机本就单渲染,无需切也切不了。 */
export async function useUnambiguousList(page: Page, testInfo: TestInfo) {
  if (!isMobileProject(testInfo)) await page.getByLabel('卡片视图').click()
}

/** 与 useUnambiguousList 配套:当前端真正可见的基金列表容器
 *  (桌面卡片网格 .fund-grid / 手机紧凑列表 .fund-mlist),按名断言限定在此范围内取。 */
export function fundListScope(page: Page, testInfo: TestInfo) {
  return page.locator(isMobileProject(testInfo) ? '.fund-mlist' : '.fund-grid')
}

/** v1.9.47:完整收益图只在汇总页；任何设备需要完整摘要时都显式进入汇总。 */
export async function gotoSummary(page: Page, testInfo: TestInfo) {
  await gotoTab(page, testInfo, '汇总')
}

/** 在汇总页应用筛选后回持仓列表断言；桌面和移动端都不在汇总页混放列表。 */
export async function backToHolding(page: Page, testInfo: TestInfo) {
  await gotoTab(page, testInfo, '持仓')
}

/** 首页仅保留固定 30 日概览；筛选、质量说明与日历统一从「收益明细」进入。 */
export async function openReturnsDetails(page: Page, testInfo: TestInfo) {
  await gotoSummary(page, testInfo)
  const details = page.getByTestId('portfolio-returns-detail')
  if (await details.count() === 0) {
    await page.getByTestId('portfolio-returns-chart').getByRole('button', { name: '收益明细' }).click()
  }
  await details.waitFor()
  return details
}

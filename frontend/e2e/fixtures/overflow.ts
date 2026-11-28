import { expect, type Page } from '@playwright/test'

/**
 * 文档级横向溢出断言:document.scrollingElement 的 scrollWidth - clientWidth ≤ 1(亚像素容差)。
 *
 * 为何走文档级而非测内部元素:行情条分组区(.mkt-groups,v1.12.22 前为 marquee 轨道)在自身 overflow-x 滚动容器 /
 * .mkt-bar 的 overflow:hidden 内滚动,不污染文档 scrollWidth —— scrollingElement 天然不被宽内容误报,
 * 只有真正撑破视口宽度(移动 390px)的布局才触发(v1.6.22 经验沉淀)。
 *
 * 用法:移动视口下导航到目标视图、等内容渲染后调用;label 用于失败时定位是哪个视图溢出。
 */
export async function expectNoHorizontalOverflow(page: Page, label = '页面') {
  const overflow = await page.evaluate(() => {
    const el = document.scrollingElement
    if (!el) return 0
    return el.scrollWidth - el.clientWidth
  })
  expect(overflow, `${label}不应横向溢出(scrollWidth-clientWidth=${overflow}px)`).toBeLessThanOrEqual(1)
}

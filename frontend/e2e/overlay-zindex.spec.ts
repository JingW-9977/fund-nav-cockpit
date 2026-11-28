import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { mobileOnly } from './fixtures/project'

// v1.6.25:overlay 层级(z-index)回归 —— 注入带各浮层 class 的探针元素,读浏览器 computed
// z-index,锁住浮层的相对叠放契约,防后续改 z-index 把 Modal / 抽屉 / 行操作菜单 / 底栏 的
// 上下压盖关系改错,或让浮层掉到顶栏(.app-header)之下被裁切(延续 v1.6.22 Modal portal 修复意图)。
//
// 为何读 computed style 而非解析 CSS 源:验证的是真实 cascade 结果(含 @media 覆盖、被更具体规则
// 顶掉等),比正则解析源码更强;vitest 又默认把 .css 导入处理成空串,无法在单测里读 CSS 文本。
// 跑在 mobile-chrome:此视口下 base + @media(≤640px)规则全部生效(mobilebar / sortsheet-scrim
// 仅移动端定义),一次拿全阶梯;桌面相关子集(modal>rowpop>drawer>header、toast 封顶)亦被覆盖。
//
// 断言走「相对关系」而非绑死绝对数值:整体等比重排 z 阶梯是合法重构,不该误报;但任一处倒置叠放
// 顺序、或浮层掉到 header 之下,都会被不等式抓住。

const OVERLAYS = [
  'modal-scrim', 'rowpop', 'rowpop-scrim', 'sortsheet-scrim',
  'drawer', 'drawer-scrim', 'mobilebar', 'app-header', 'toast',
]

test.describe('overlay z-index 层级回归(v1.6.25)', () => {
  test('浮层叠放关系正确 + 全部高于顶栏不被裁切', async ({ page }, testInfo) => {
    mobileOnly(testInfo, '移动视口下 base+移动规则全生效,一次拿全阶梯')
    await mockApi(page)
    await page.goto('/')

    // 每个 class 临时挂一个空 div,读其 computed z-index(这些 class 都自带 position,z-index 生效)
    const z = await page.evaluate((classes: string[]) => {
      const out: Record<string, number> = {}
      for (const cls of classes) {
        const el = document.createElement('div')
        el.className = cls
        document.body.appendChild(el)
        out[cls] = parseInt(getComputedStyle(el).zIndex, 10)
        el.remove()
      }
      return out
    }, OVERLAYS)

    // 所有探针都拿到数值(class 改名 / z-index 被删 → NaN)
    for (const cls of OVERLAYS) {
      expect(Number.isFinite(z[cls]), `${cls} 应有数值 z-index(实际 ${z[cls]})`).toBe(true)
    }

    // Toast 封顶
    expect(z.toast).toBeGreaterThan(z['modal-scrim'])
    // Modal 盖过抽屉 / 行操作菜单 / 移动排序 sheet
    expect(z['modal-scrim']).toBeGreaterThan(z.drawer)
    expect(z['modal-scrim']).toBeGreaterThan(z['drawer-scrim'])
    expect(z['modal-scrim']).toBeGreaterThan(z.rowpop)
    expect(z['modal-scrim']).toBeGreaterThan(z['sortsheet-scrim'])
    // 行菜单(RowActionSheet)盖过抽屉,本体在自身 scrim 之上
    expect(z.rowpop).toBeGreaterThan(z['rowpop-scrim'])
    expect(z.rowpop).toBeGreaterThan(z.drawer)
    expect(z['rowpop-scrim']).toBeGreaterThan(z.drawer)
    // 抽屉(DetailDrawer / MarketIndexSettingsDrawer 共用 .drawer)本体在自身 scrim 之上
    expect(z.drawer).toBeGreaterThan(z['drawer-scrim'])
    // 移动排序 sheet 高于底栏、低于 Modal;底栏低于抽屉(被 sheet 覆盖不挡手势)
    expect(z['sortsheet-scrim']).toBeGreaterThan(z.mobilebar)
    expect(z['sortsheet-scrim']).toBeLessThan(z['modal-scrim'])
    expect(z.mobilebar).toBeLessThan(z.drawer)

    // 每个浮层都高于顶栏 —— 不被 header 裁切/压住
    const layers = ['modal-scrim', 'rowpop', 'rowpop-scrim', 'sortsheet-scrim', 'drawer', 'drawer-scrim', 'mobilebar']
    for (const cls of layers) {
      expect(z[cls], `${cls}(z=${z[cls]}) 应高于 app-header(z=${z['app-header']})`).toBeGreaterThan(z['app-header'])
    }
  })
})

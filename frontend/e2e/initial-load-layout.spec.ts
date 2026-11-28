import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { isMobileProject } from './fixtures/nav'

// v1.12.10:首载几何稳定 —— 骨架阶段与正文到位后,顶栏右侧工具 x、导航 / 标题 y 都不变。守两件事:
//   ① html { scrollbar-gutter: stable }:正文比骨架高、经典滚动条出现时版心不再变窄、顶栏右侧不横移;
//   ② 行情条首载占位(.mkt-bar-placeholder)与真条同盒模型、同条下间距:行情条随首个 payload 出现时导航 / 标题不下移
//      (v1.12.22 取消条下常驻状态行,间距改由行情条 margin-bottom 提供)。
// headless 默认 --hide-scrollbars 会让 ① 不可见,这里还原经典滚动条。
test.use({ launchOptions: { ignoreDefaultArgs: ['--hide-scrollbars'] } })

const marketTimes = {
  cn: { status: '已休市', text: '已休市', indices: [{ date: '2026-09-04', name: '上证指数', price: 3024.1, change_pct: -0.8 }] },
  us: { status: '已休市', text: '美股休市', indices: [] },
}

type Row = Record<string, unknown> & { code: string; name: string }

/** 把共享 fixture 的 3 只基金复制 12 份(36 只),让正文明显高于视口。 */
function tallPayload() {
  const funds: Row[] = []
  const watch: Row[] = []
  const positions: Row[] = []
  for (let i = 0; i < 12; i++) {
    dashboardPayload.valuation.funds.forEach((f, k) => {
      const code = String(100000 + i * 10 + k)
      funds.push({ ...(f as Row), code, name: `${f.name}${i}` })
      const w = dashboardPayload.watchlist.funds[k] as Row
      watch.push({ ...w, code, name: `${w.name}${i}` })
      const p = dashboardPayload.portfolio.positions[k] as Row
      positions.push({ ...p, code, name: `${p.name}${i}` })
    })
  }
  return {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, market_times: marketTimes, funds },
    watchlist: { funds: watch },
    portfolio: { ...dashboardPayload.portfolio, positions },
  }
}

test('首载骨架到正文:顶栏工具不横移、导航与标题不下移', async ({ page }, testInfo) => {
  await mockApi(page)
  // 冷启动 202 轮询直到 ready(与生产部署后首次访问同形;dev StrictMode 会发两次首请求,
  // 「只扣住第一次」会被第二次直接放行,所以按状态而非次数控制)。
  let ready = false
  await page.route('**/api/dashboard', async (route) => {
    if (!ready) await route.fulfill({ status: 202, json: { status: 'refreshing', retry_after_ms: 2000 } })
    else await route.fulfill({ json: tallPayload() })
  })
  await page.goto('/')
  await expect(page.locator('.mkt-bar-placeholder')).toBeVisible()
  await expect(page.locator('.page-refresh-status')).toHaveCount(0)
  const measure = () => page.evaluate(() => ({
    clientWidth: document.documentElement.clientWidth,
    toolsX: document.querySelector('.header-tools')!.getBoundingClientRect().x,
    headingY: document.querySelector('.cockpit-page-head')!.getBoundingClientRect().y,
    navY: document.querySelector('.vtabs')?.getBoundingClientRect().y ?? null,
  }))
  const skeleton = await measure()
  ready = true
  await expect(page.locator('.mkt-bar')).toBeVisible({ timeout: 7000 })
  await expect(page.locator('.mkt-bar-placeholder')).toHaveCount(0)
  await expect(page.locator('.page-refresh-status')).toHaveCount(0)
  // 正文已高于视口:经典滚动条出现,是 ① 的前提
  expect(await page.evaluate(() => document.documentElement.scrollHeight > document.documentElement.clientHeight)).toBe(true)
  const loaded = await measure()
  expect(loaded.toolsX).toBe(skeleton.toolsX)
  expect(loaded.headingY).toBe(skeleton.headingY)
  // 桌面系统导航在行情条与标题之间,位置不得变;手机 .vtabs 只是随数据出现的自定义分组页签(标题之下),不比。
  if (!isMobileProject(testInfo)) expect(loaded.navY).toBe(skeleton.navY)
})

test('市场列表首载只在收到数据后显示基金数量，真实空列表显示零只', async ({ page }) => {
  await mockApi(page)
  let ready = false
  await page.route('**/api/dashboard', (route) => ready
    ? route.fulfill({ json: {
      ...dashboardPayload,
      valuation: { ...dashboardPayload.valuation, funds: [] },
      watchlist: { funds: [] },
      portfolio: { ...dashboardPayload.portfolio, positions: [] },
    } })
    : route.fulfill({ status: 202, json: { status: 'refreshing', retry_after_ms: 2000 } }))
  await page.goto('/?market=cn')
  const toolbar = page.locator('.toolbar-info')
  await expect(page.locator('.toolbar')).toBeVisible()
  await expect(toolbar).not.toContainText('共 0 只')
  ready = true
  await expect(toolbar).toHaveText('共 0 只', { timeout: 7000 })
})

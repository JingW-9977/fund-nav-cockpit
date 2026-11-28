import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { desktopOnly } from './fixtures/project'
import { gotoTab } from './fixtures/nav'
import { emptyPortfolio } from './fixtures/scenarios'

// v1.6.11 P1:funds-ui.spec.ts 拆 — 回归用例(dashboard 失败不回退旧端点 / 防竞态 /
// watchMeta 派生 / SettingsModal / DetailDrawer 误差记录 / drawer timeline)。

test.describe('Funds regression', () => {
  test('dashboard 500 不回退旧三连端点', async ({ page }, testInfo) => {
    // v1.6.7 P1-2:之前任意错都 fallback /api/valuation + /watchlist + /portfolio,
    // 后端 500 / 422 / 字段异常都被掩盖。2026-10 起「老后端 404/405 回退」也已删除。
    desktopOnly(testInfo, 'no need to dup on mobile')
    const hits: Record<string, number> = {}
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      hits[path] = (hits[path] ?? 0) + 1
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ status: 500, json: { detail: 'simulated server error' } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    // 给前端 500ms 反应(若仍有回退,这段时间够发三连)
    await page.waitForTimeout(500)
    // /api/dashboard 一定被调过
    expect(hits['/api/dashboard'] ?? 0).toBeGreaterThanOrEqual(1)
    // 三个 fallback 端点都不应被调过(500 直接报错,不掩盖)
    expect(hits['/api/valuation'] ?? 0).toBe(0)
    expect(hits['/api/watchlist'] ?? 0).toBe(0)
    expect(hits['/api/portfolio'] ?? 0).toBe(0)
  })

  test('refresh 防竞态:慢请求被快请求取代,最终只保留快请求结果', async ({ page }, testInfo) => {
    // v1.6.7 P1-3:useFundsData 加 AbortController + seq guard,自动刷新和手动
    // 刷新并发时慢请求不能覆盖快请求结果。
    //
    // v1.6.45:自动刷新间隔不再可配(localStorage 'fc-refresh' 旋钮已删)—— 改用「盘中 5s」:
    // payload 的 market_times.cn 置「交易中」→ 首载后 refreshSec=5,interval 自然驱动。
    //
    // 时间线:
    //   T=0  mount → idx=1 → INITIAL 立即返回(market_times 盘中 → 启 5s interval)
    //   T=5s tick → idx=2 → SLOW 慢 7s 才返回(7s > 5s 间隔,确保跨过下一个 tick)
    //   T=10s tick → idx=3 → FAST 立即返回(AbortController 应取消 idx=2,seq guard 应丢 idx=2 setState)
    //   T=12s SLOW 终于到达,但 seq 已老 → 不 setData
    // 期望:最终展示 FAST 的基金名,SLOW 不应出现
    desktopOnly(testInfo, 'no need to dup on mobile')
    test.setTimeout(60000)   // v1.6.45:5s 自动间隔下时间线拉长到 ~14s,放宽兜底超时
    let dashCount = 0
    // 盘中标记:cn 交易中 → useFundsData 推导 refreshSec=5
    const trading = {
      ...dashboardPayload.valuation.market_times,
      cn: { status: '交易中', text: 'A股交易中', indices: [] },
    }
    const initial = {
      ...dashboardPayload,
      valuation: { ...dashboardPayload.valuation, market_times: trading },
    }
    const slow = {
      ...dashboardPayload,
      valuation: {
        ...dashboardPayload.valuation,
        market_times: trading,
        funds: [{ ...dashboardPayload.valuation.funds[0], code: 'SLOW001', name: '慢请求基金' }],
      },
    }
    const fast = {
      ...dashboardPayload,
      valuation: {
        ...dashboardPayload.valuation,
        market_times: trading,
        funds: [{ ...dashboardPayload.valuation.funds[0], code: 'FAST001', name: '快请求基金' }],
      },
    }
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        const idx = ++dashCount
        if (idx === 1) {
          await route.fulfill({ json: initial })
        } else if (idx === 2) {
          await page.waitForTimeout(7000)
          await route.fulfill({ json: slow })
        } else {
          await route.fulfill({ json: fast })
        }
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    // 首屏 INITIAL 渲染就绪
    await expect(page.locator('.fund-card').first()).toBeVisible()
    // 等 14s — 5s/10s 两轮 tick 把 idx=2(慢)和 idx=3(快)都打出去 + slow 12s 到达被丢弃
    await page.waitForTimeout(14000)
    // 至少 3 次 dashboard 请求被触发(首屏 + ≥2 次 tick)
    expect(dashCount).toBeGreaterThanOrEqual(3)
    // v1.8.12:默认 tab 改 'holding' 后,FAST001(无持仓)在持仓 tab 不可见 —— 本用例
    // 意图是防竞态非 tab 语义,切到「自选」(无持仓基金归属地)再断言。
    await page.locator('.vtab').filter({ hasText: '自选' }).click()
    // FAST 应显示;SLOW 应被 abort + seq guard 双重过滤掉,永不出现
    await expect(page.getByText('快请求基金')).toBeVisible()
    await expect(page.getByText('慢请求基金')).not.toBeVisible()
  })

  test('分组/标签即便估值 row 缺失也展示(watchMeta 派生)', async ({ page }, testInfo) => {
    // v1.6.7 P1-4:groups / allTags 旧实现 for funds (valuation) ... watchMeta[code],
    // 估值 row 缺失时分组 tab 和标签从 UI 消失。改成直接从 watchMeta 派生,
    // 不依赖估值结果是否完整。
    desktopOnly(testInfo, 'no need to dup on mobile')
    // 构造 dashboard:valuation.funds 为空,但 watchlist.funds 有一只带 group/tags
    // v1.6.27:空仓构造抽到 scenarios.emptyPortfolio()(positions=[]/valuation.funds=[]/summary 保留),
    // 带 group/tags 的 watchlist 行经 watchlistFunds 覆盖,复刻原 inline payload。
    const payload = emptyPortfolio({
      watchlistFunds: [
        { code: '999001', name: '估值缺失基金', region: 'A',
          has_position: false, algo_id: null, desc: '', tags: ['指数', '长期'],
          group: '核心仓', dca: null },
      ],
    })
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: payload })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    // 即便 valuation.funds 空,分组 tab 和标签都应可见 — watchMeta 派生
    await expect(page.locator('.vtab').filter({ hasText: '核心仓' })).toBeVisible()
    await page.locator('.vtab').filter({ hasText: '核心仓' }).click()
    // v1.6.40 #4:标签 chip 移入「筛选(N)」popover — 打开后断言标签可见(fpchip)
    await page.locator('.filter-btn').click()
    await expect(page.locator('.fpchip').filter({ hasText: '指数' })).toBeVisible()
    await expect(page.locator('.fpchip').filter({ hasText: '长期' })).toBeVisible()
  })

  test('dashboard 404 也不再回退旧三连(老后端兼容分支已删)', async ({ page }, testInfo) => {
    // 前后端同仓同发版,不存在「后端没有 /api/dashboard」的组合;回退分支删除后 404 也直接报错。
    desktopOnly(testInfo, 'no need to dup on mobile')
    const hits: Record<string, number> = {}
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      hits[path] = (hits[path] ?? 0) + 1
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ status: 404, json: { detail: 'no such endpoint' } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    await page.waitForTimeout(500)
    // dashboard 404 → 不再打任何旧三连端点
    expect(hits['/api/dashboard'] ?? 0).toBeGreaterThanOrEqual(1)
    expect(hits['/api/valuation'] ?? 0).toBe(0)
    expect(hits['/api/watchlist'] ?? 0).toBe(0)
    expect(hits['/api/portfolio'] ?? 0).toBe(0)
  })

  test('SettingsModal 备份恢复走项目 Modal 不走 window.confirm', async ({ page }, testInfo) => {
    // v1.6.8 P1-3:SettingsModal 选 .zip / .json 后,二次确认必须出现项目内
    // .modal-scrim,而不是浏览器原生 confirm。取消 → /api/backup/upload 不被请求。
    desktopOnly(testInfo, 'desktop-only')
    let nativeDialogTriggered = false
    page.on('dialog', async (dialog) => {
      nativeDialogTriggered = true
      await dialog.dismiss()
    })
    let uploadCalled = 0
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { logged_in: true, authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: dashboardPayload })
        return
      }
      if (path === '/api/backup/upload') {
        uploadCalled++
        await route.fulfill({ json: { fund_count: 99 } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    // 走 UserMenu → 数据与设置 → SettingsModal
    await page.locator('.user-trigger').click()
    await page.getByRole('menuitem', { name: /数据与设置/ }).click()
    await expect(page.locator('.modal-title')).toContainText('数据与设置')
    // 选 backup 文件 — 直接 setInputFiles 到 hidden input(SettingsModal 用 click() 间接打开 picker)
    await page.locator('input[type="file"]').setInputFiles({
      name: 'backup-test.zip',
      mimeType: 'application/zip',
      buffer: Buffer.from('PK\x03\x04mock-zip-data'),
    })
    // 二次确认 Modal 必须是项目内 .modal-scrim,标题"从备份恢复"
    await expect(page.locator('.modal-title').filter({ hasText: '从备份恢复' })).toBeVisible()
    const warning = page.getByText('恢复将用「backup-test.zip」覆盖')
    await expect(warning).toContainText('组合历史和收益日历账本仅供归档')
    await expect(warning).toContainText('网页内无法撤销此次覆盖')
    // 点取消 → upload 不被调用
    await page.locator('.modal-foot button').filter({ hasText: '取消' }).first().click()
    await page.waitForTimeout(300)
    expect(uploadCalled).toBe(0)
    expect(nativeDialogTriggered).toBe(false)
  })

  test('估值缺失的零份额自选仍能跨列表搜索并打开详情', async ({ page }, testInfo) => {
    await mockApi(page)
    const payload = structuredClone(dashboardPayload)
    payload.watchlist.funds.push({
      ...payload.watchlist.funds[0], code: '999997', name: '未估值自选回归',
      has_position: false, pending_buy_count: 1,
    })
    await page.route('**/api/dashboard', async (route) => route.fulfill({ json: payload }))
    await page.goto('/')
    await gotoTab(page, testInfo, '持仓')
    const search = page.getByRole('combobox', { name: '搜索基金' })
    await search.fill('999997')
    const result = page.getByRole('option', { name: /未估值自选回归.*已自选/ })
    await expect(result).toBeVisible()
    await result.click()
    const drawer = page.getByRole('dialog', { name: '基金估值详情' })
    await expect(drawer).toBeVisible()
    await expect(drawer).toContainText('未估值自选回归')
  })

  test('误差诊断已删除:汇总 / 持仓 / 自选页头都不再有入口按钮(v1.12.60)', async ({ page }, testInfo) => {
    await mockApi(page)
    await page.goto('/')
    for (const tab of ['汇总', '持仓', '自选'] as const) {
      await gotoTab(page, testInfo, tab)
      await expect(page.locator('.cockpit-page-head h1')).toBeVisible()
      await expect(page.getByRole('button', { name: '误差诊断' })).toHaveCount(0)
    }
    await expect(page.getByRole('dialog', { name: /诊断/ })).toHaveCount(0)
  })

  test('DetailDrawer 误差记录失败显示轻量错误和重试', async ({ page }, testInfo) => {
    // v1.6.7 P2-6:DetailDrawer 过去对 /api/error-history 失败静默隐藏,
    // 用户会误以为没有误差记录。现在显示"暂不可用 · 重试"。
    desktopOnly(testInfo, 'desktop-only')
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: dashboardPayload })
        return
      }
      if (path === '/api/error-history') {
        await route.fulfill({ status: 500, json: { detail: 'error history down' } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    await page.getByRole('button', { name: '广发纳指 详情' }).click()   // v1.6.14:整卡非按钮,走显式「详情」入口
    await page.getByText('估值误差').click()          // 误差记录按需加载，展开一次即可查看
    await expect(page.getByText(/误差记录暂不可用/)).toBeVisible()
    await expect(page.getByRole('button', { name: '重试' })).toBeVisible()
  })

  test('desktop: 精简收益保留金额份额与日期，官净未出不冒充确认', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    await mockApi(page)
    await page.goto('/')
    await page.getByRole('button', { name: '招商白酒 详情' }).click()
    const drawer = page.getByRole('dialog', { name: '基金估值详情' })
    await expect(drawer.getByText('持仓金额', { exact: true })).toBeVisible()
    await expect(drawer.getByText('持仓份额', { exact: true })).toBeVisible()
    await expect(drawer.getByText('官方净值日期', { exact: true })).toBeVisible()
    await expect(drawer.locator('.pnl-timeline')).toHaveCount(0)
    await expect(drawer.getByText('今日确认', { exact: true })).toHaveCount(0)
    await expect(drawer.getByText('交易记录', { exact: true })).toBeVisible()
  })

  test('SettingsModal portal 到 body 且不被顶栏裁切(v1.6.22 回归)', async ({ page }, testInfo) => {
    // v1.6.22:.app-header 的 backdrop-filter 给 position:fixed 后代建新 containing block,
    // SettingsModal 从 header 内 UserMenu 弹出时 .modal-scrim 以 56px 顶栏为参照被裁(实测 top=-139)。
    // 修复 = Modal createPortal 到 document.body。两条断言锁住该修复,防回潮。
    desktopOnly(testInfo, 'desktop-only')
    await mockApi(page)
    await page.goto('/')
    await page.locator('.user-trigger').click()
    await page.getByRole('menuitem', { name: /数据与设置/ }).click()
    await expect(page.locator('.modal-title')).toContainText('数据与设置')
    // ① 防裁切:卡片顶边不应被顶栏挤到视口上方(原 bug y=-139)
    const box = await page.locator('.modal').boundingBox()
    expect(box, '.modal 应有 boundingBox').not.toBeNull()
    expect(box!.y, `.modal 顶部不应在视口上方(y=${box!.y})`).toBeGreaterThanOrEqual(0)
    // ② 锁 portal:scrim 必须是 document.body 直接子节点(脱离任何 backdrop-filter 祖先)
    const parentIsBody = await page.locator('.modal-scrim').evaluate((el) => el.parentElement === document.body)
    expect(parentIsBody, '.modal-scrim 应 createPortal 到 body').toBe(true)
  })

  test('亮色主题次级按钮 hover 保持可见，不回退成白字', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    await page.addInitScript(() => localStorage.setItem('fc-theme', 'light'))
    await mockApi(page)
    await page.goto('/')
    const button = page.getByRole('button', { name: '添加基金' })
    await button.hover()
    await expect(button).toHaveCSS('color', 'rgb(37, 99, 235)')
  })
})

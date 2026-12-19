import { expect, test, type Page } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'
import { desktopOnly } from './fixtures/project'
import { qdiiFund, withValuationException } from './fixtures/scenarios'

// v1.6.11 P1:funds-ui.spec.ts 拆 — 桌面表格 / 行操作 / 拖拽 / 批量 4 个 test。
async function enableDiagnosticColumns(page: Page, labels: string[]) {
  await page.getByLabel('显示设置').click()
  await page.getByRole('button', { name: '显示列 设置…' }).click()
  const more = page.locator('.sort-cfg-more')
  if (!await more.evaluate((el) => (el as HTMLDetailsElement).open)) await more.locator('summary').click()
  for (const label of labels) await page.locator('.sort-cfg').getByLabel(label, { exact: true }).check()
  await page.getByLabel('显示设置').click()
  await page.keyboard.press('Escape')
}

test.describe('Funds table (desktop) actions', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('desktop FundsTable 行操作降噪:⋯ 按钮 → 锚定 popover 4 项 + 删除走 Modal', async ({ page }, testInfo) => {
    // v1.6.10 P1:桌面行操作 3 文本按钮(买入/卖出/删除)收口为 1 个 ⋯ 按钮 + 菜单。
    // codex P0 #4:桌面菜单从居中遮罩 sheet 改为锚定 ⋯ 下方的小 popover(.rowpop)。验证:
    //   - 桌面列表视图首行有 .row-more 按钮(不再是 .row-ops 3 button)
    //   - 点 ⋯ 弹 .rowpop,内含 买/卖/详情/删 4 项
    //   - 点删除走 useConfirmDialog Modal(不直删,不走 window.confirm)
    desktopOnly(testInfo, 'desktop-only')
    let nativeDialogTriggered = false
    page.on('dialog', async (dialog) => {
      nativeDialogTriggered = true
      await dialog.dismiss()
    })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    // v1.6.2 row-ops 3 按钮在桌面已不存在
    await expect(page.locator('.row-ops')).toHaveCount(0)
    // v1.6.10 ⋯ 按钮存在 + 可点
    const firstMore = page.locator('.row-more').first()
    await expect(firstMore).toBeVisible()
    await firstMore.click()
    // codex P0 #4:桌面弹锚定 popover(.rowpop),4 项可见
    await expect(page.locator('.rowpop')).toBeVisible()
    // popover 与 scrim 必须是固定浮层(不能退化成普通文档流 block)
    await expect(page.locator('.rowpop')).toHaveCSS('position', 'fixed')
    await expect(page.locator('.rowpop-scrim')).toHaveCSS('position', 'fixed')
    // 行操作头不继承移动排序头的 flex/关闭键布局。
    await expect(page.locator('.rowpop .sortsheet-head')).toHaveCSS('display', 'block')
    await expect(page.locator('.rowpop .sortsheet-head')).toHaveCSS('padding', '4px 12px')
    // v1.6.12 P2:RowActionSheet 去 emoji 前缀 — 工具台风格统一文本按钮
    await expect(page.getByRole('button', { name: /^买入/ })).toBeVisible()
    await expect(page.getByRole('button', { name: /^卖出/ })).toBeVisible()
    await expect(page.getByRole('button', { name: /^详情/ })).toBeVisible()
    const delBtn = page.getByRole('button', { name: /^删除$/ })
    await expect(delBtn).toBeVisible()
    await expect(delBtn).toHaveClass(/sortsheet-row-danger/)
    // 点删除 → confirm Modal,不走原生 dialog
    await delBtn.click()
    await expect(page.getByRole('button', { name: /确认删除/ })).toBeVisible()
    await page.getByRole('button', { name: '取消' }).click()
    expect(nativeDialogTriggered).toBe(false)
  })

  test('重排保存失败显示 toast', async ({ page }, testInfo) => {
    // v1.6.7 P2-7:拖拽重排失败不能静默;用户需要知道顺序没保存。
    desktopOnly(testInfo, 'desktop-only')
    let reorderCalled = 0
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      const method = route.request().method()
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: dashboardPayload })
        return
      }
      if (path === '/api/funds/reorder' && method === 'POST') {
        reorderCalled++
        await route.fulfill({ status: 500, json: { detail: 'reorder failed' } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    const rows = page.locator('.fund-row')
    await expect(rows).toHaveCount(3)
    const dt = await page.evaluateHandle(() => new DataTransfer())
    await rows.nth(0).dispatchEvent('dragstart', { dataTransfer: dt })
    await page.waitForTimeout(50)
    await rows.nth(1).dispatchEvent('dragover', { dataTransfer: dt })
    await rows.nth(1).dispatchEvent('drop', { dataTransfer: dt })
    await expect(page.getByText('排序保存失败,刷新后会回到原顺序')).toBeVisible()
    expect(reorderCalled).toBe(1)
  })

  test('拖拽排序保存后行停在拖放位置，直到页面数据带上新顺序', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    const before = { ...structuredClone(dashboardPayload), funds_revision: 'r1' }
    const codes = before.valuation.funds.map((f) => f.code)
    let current = before
    let reorderBody: unknown = null
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      const method = route.request().method()
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: current })
        return
      }
      if (path === '/api/funds/reorder' && method === 'POST') {
        reorderBody = route.request().postDataJSON()
        await route.fulfill({ json: { ok: true, count: codes.length } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    const rows = page.locator('.fund-row')
    await expect(rows).toHaveCount(3)
    const rowCodes = () => rows.locator('.cell-code').allTextContents()
    expect(await rowCodes()).toEqual(codes)
    const dt = await page.evaluateHandle(() => new DataTransfer())
    await rows.nth(0).dispatchEvent('dragstart', { dataTransfer: dt })
    await page.waitForTimeout(50)
    await rows.nth(1).dispatchEvent('dragover', { dataTransfer: dt })
    await rows.nth(1).dispatchEvent('drop', { dataTransfer: dt })
    const dropped = [codes[1], codes[0], codes[2]]
    await expect.poll(rowCodes).toEqual(dropped)
    expect(reorderBody).toEqual({ codes: dropped })
    // 保存后刷新拿到的仍是同版本旧数据(后台重建中):行不弹回原位
    await page.locator('.fc-refresh').click()
    await page.waitForTimeout(300)
    expect(await rowCodes()).toEqual(dropped)
    // 重建带上新顺序(资金文件版本变了):以页面数据为准
    current = { ...structuredClone(before), funds_revision: 'r2' }
    current.valuation.funds = [...current.valuation.funds].reverse()
    await page.locator('.fc-refresh').click()
    await expect.poll(rowCodes).toEqual([...codes].reverse())
  })

  test('风险筛选生效时禁用拖拽，避免只提交可见子集改乱全局顺序', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    const activeQdii = structuredClone(dashboardPayload)
    // 主动风险须后端判为主动管理型跨境基金(active_qdii)且有实际证据；仅有 QDII 归属的基线基金不会命中此筛选。
    const target = activeQdii.valuation.funds.find((f) => f.code === '270042')!
    target.fit_mae = 0.9
    target.active_qdii = true
    await page.route('**/api/dashboard', (route) => route.fulfill({ json: activeQdii }))
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    await page.locator('.filter-btn').click()
    await page.locator('.fpchip').filter({ hasText: '主动QDII风险' }).click()
    const rows = page.locator('.fund-row')
    await expect(rows).toHaveCount(1)
    await expect(rows.first()).toContainText('广发纳指')
    await expect(rows.first()).toHaveAttribute('draggable', 'false')
  })

  test('批量删除/移动走 Modal 不走 window.confirm/window.prompt', async ({ page }, testInfo) => {
    // v1.6.7 P2-7:批量删 + 行内删 + 批量移动 + 重排失败,全部从 window.* 原生弹窗
    // 改成项目内 Modal/Toast。本测试断言:批量删点击后弹的是 .modal-scrim,而非
    // 浏览器原生 dialog;关闭/确认按钮通过 .btn 类正常工作。
    desktopOnly(testInfo, 'no need to dup on mobile')
    // 监听原生 dialog 触发 — 若触发说明回退到 window.* 了,fail-fast
    let nativeDialogTriggered = false
    page.on('dialog', async (dialog) => {
      nativeDialogTriggered = true
      await dialog.dismiss()
    })
    let deleteCalled = 0
    let moveCalled = 0
    // v1.6.8 P1-5:批量删/移动从逐条 DELETE/PUT 改为单次 POST batch-{delete,update}
    // mock 同步切到匹配新端点,返回 partial 报告结构(succeeded_count / failed_count)。
    // 单条 DELETE/PUT 仍要 mock 兜底(rowDelete / 其它非批量场景)。
    const batchDeleteOk = (codes: string[]) => ({
      ok: true, succeeded: codes, failed: [],
      total: codes.length, succeeded_count: codes.length, failed_count: 0,
      message: `已删除 ${codes.length} 只基金`,
    })
    const batchUpdateOk = (codes: string[]) => ({
      ok: true, succeeded: codes, failed: [],
      total: codes.length, succeeded_count: codes.length, failed_count: 0,
      message: `已更新 ${codes.length} 只基金`,
    })
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      const method = route.request().method()
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: { ...dashboardPayload, funds_revision: 'r1' } })
        return
      }
      if (path === '/api/funds/batch-delete' && method === 'POST') {
        deleteCalled++
        const body = JSON.parse(route.request().postData() || '{}') as { codes?: string[] }
        await route.fulfill({ json: batchDeleteOk(body.codes ?? []) })
        return
      }
      if (path === '/api/funds/batch-update' && method === 'POST') {
        moveCalled++
        const body = JSON.parse(route.request().postData() || '{}') as { codes?: string[] }
        await route.fulfill({ json: batchUpdateOk(body.codes ?? []) })
        return
      }
      if (path.startsWith('/api/funds/') && method === 'DELETE') {
        await route.fulfill({ json: { ok: true } })
        return
      }
      if (path.startsWith('/api/funds/') && method === 'PUT') {
        await route.fulfill({ json: { ok: true } })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    await expect(page.locator('.fund-card').first()).toBeVisible()
    // 切到列表视图(批量复选框只在 list view)
    await page.getByLabel('列表视图').click()
    // 勾全选(同时 toggle 至少 1 只)
    await page.locator('th input[type="checkbox"]').first().click()
    // 点击批量删除按钮
    await page.locator('.bulk-bar').getByRole('button', { name: /删除/ }).click()
    // 项目 Modal 出现(.modal-scrim)
    await expect(page.locator('.modal-scrim')).toBeVisible()
    await expect(page.locator('.modal-title')).toContainText('批量删除')
    // 点击 cancel 按钮
    await page.locator('.modal-foot button').filter({ hasText: '取消' }).click()
    await expect(page.locator('.modal-scrim')).not.toBeVisible()
    // 浏览器原生 dialog 未被触发
    expect(nativeDialogTriggered).toBe(false)
    // DELETE 未被调用(用户取消了)
    expect(deleteCalled).toBe(0)
    // 批量移动也必须走项目 Modal prompt,不触发原生 prompt
    await page.locator('.bulk-bar').getByRole('button', { name: /移动分组/ }).click()
    await expect(page.locator('.modal-scrim')).toBeVisible()
    await expect(page.locator('.modal-title')).toContainText('批量移动分组')
    await page.locator('.modal input[type="text"]').fill('测试组')
    await page.locator('.modal-foot button').filter({ hasText: '移动' }).click()
    await page.waitForTimeout(500)
    expect(moveCalled).toBeGreaterThanOrEqual(1)
    expect(nativeDialogTriggered).toBe(false)
    // 移动成功后会清空选择,重新勾选再测确认删除路径
    await page.locator('th input[type="checkbox"]').first().click()
    // 重新走一遍 — 这次点确认
    await page.locator('.bulk-bar').getByRole('button', { name: /删除/ }).click()
    await expect(page.locator('.modal-scrim')).toBeVisible()
    await page.locator('.modal-foot button.btn-danger').click()
    // 等 DELETE 触发 + reload
    await page.waitForTimeout(500)
    expect(deleteCalled).toBeGreaterThanOrEqual(1)
    // 仍未触发原生 dialog
    expect(nativeDialogTriggered).toBe(false)
  })

  test('批量删除 partial 失败时失败 code 保留选中 + toast「成功N失败M」', async ({ page }, testInfo) => {
    // v1.6.8 P1-5:batch-delete 返回 partial(成功 2 失败 1),前端应:
    //   1. toast 含「成功 2 只,失败 1 只」字样
    //   2. 失败 code 保留在 selection,成功的从 selection 移除
    desktopOnly(testInfo, 'desktop-only')
    let batchDeleteCalled = 0
    let batchDeleteBody: { codes?: string[] } = {}
    await page.unrouteAll({ behavior: 'ignoreErrors' })
    await page.route('**/*', async (route) => {
      const path = new URL(route.request().url()).pathname
      const method = route.request().method()
      if (path === '/api/auth/status') {
        await route.fulfill({ json: { authenticated: true, user: 'admin' } })
        return
      }
      if (path === '/api/dashboard') {
        await route.fulfill({ json: { ...dashboardPayload, funds_revision: 'r1' } })
        return
      }
      if (path === '/api/funds/batch-delete' && method === 'POST') {
        batchDeleteCalled++
        batchDeleteBody = JSON.parse(route.request().postData() || '{}') as { codes?: string[] }
        const codes = batchDeleteBody.codes ?? []
        // 模拟 partial:头 2 只成功,剩余进 failed
        const succeeded = codes.slice(0, 2)
        const failed = codes.slice(2).map((c) => ({ code: c, error: '未找到基金 ' + c }))
        await route.fulfill({
          json: {
            ok: failed.length === 0,
            succeeded, failed,
            total: codes.length,
            succeeded_count: succeeded.length,
            failed_count: failed.length,
            message: `已删除 ${succeeded.length} 只,失败 ${failed.length} 只`,
          },
        })
        return
      }
      if (path.startsWith('/api/')) {
        await route.fulfill({ json: {} })
        return
      }
      await route.continue()
    })
    await page.goto('/')
    await expect(page.locator('.fund-card').first()).toBeVisible()
    await page.getByLabel('列表视图').click()
    // 全选 3 只
    await page.locator('th input[type="checkbox"]').first().click()
    await page.locator('.bulk-bar').getByRole('button', { name: /删除/ }).click()
    await page.locator('.modal-foot button.btn-danger').click()
    // toast 含部分确认文案
    await expect(page.getByText(/成功 2 只.*失败 1 只.*失败项已保留选中/)).toBeVisible()
    expect(batchDeleteCalled).toBe(1)
    expect(batchDeleteBody.codes?.length).toBe(3)
    expect(batchDeleteBody).toMatchObject({ expected_revision: 'r1' })
    // 失败 code 仍勾选(失败的 1 只),其它 2 只已 unchecked
    // 实际计数选中复选框:通过 .fund-row.fc-sel 或 input:checked
    const selectedCount = await page.locator('.fund-row input[type="checkbox"]:checked').count()
    expect(selectedCount).toBe(1)
  })

  test('桌面窗口缩窄时保留已选字段，横滚只在表格内', async ({ page }, testInfo) => {
    desktopOnly(testInfo, '桌面表格')
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    await enableDiagnosticColumns(page, ['误差区间', '最新净值', '数据来源', '模型可信度'])
    for (const width of [1280, 1100, 940, 800, 769]) {
      await page.setViewportSize({ width, height: 900 })
      for (const key of ['est_band', 'nav', 'est_source', 'confidence', 'market_val']) {
        await expect(page.locator(`th.col-${key}`)).toBeVisible()
      }
      await expect(page.locator('.fund-mlist')).toBeHidden()
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
    }
    const wrap = page.locator('.table-wrap')
    await expect(wrap).toHaveClass(/is-overflowing/)
    await expect(wrap).toHaveAttribute('data-more-right', '')
    await wrap.evaluate(el => { el.scrollLeft = el.scrollWidth })
    await expect(wrap).not.toHaveAttribute('data-more-right', '')
  })

  test('v1.6.47 codex fold #1:≤768 切紧凑列表(壳层仍按 640)+ 720 无横向溢出 + ⋯ 弹锚定 popover', async ({ page }, testInfo) => {
    // 反馈:200% 缩放(1440×900 → 等效 720px)仍显示桌面表格,挤;Google 同宽已是窄布局。
    // 修法:表格↔紧凑列表切换断点 640→768 单独成块(mobile.css),底部导航/触控放大等
    // 手机壳层保持 ≤640 —— 两者解耦。641~768 的 ⋯ 走桌面锚定 popover(mlist 传 anchor rect)。
    desktopOnly(testInfo, 'viewport resize 桌面专属')
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    // 768:紧凑列表替代表格;但手机壳层(底部导航)不出现,桌面 ⚙ 设置仍在
    await page.setViewportSize({ width: 768, height: 900 })
    await expect(page.locator('.fund-mlist')).toBeVisible()
    await expect(page.locator('.table-wrap')).toBeHidden()
    await expect(page.locator('.mobilebar')).toBeHidden()
    await expect(page.locator('.settings-wrap')).toBeVisible()
    // 720(200% 等效):整页无横向溢出(对照组 Google 在 390 反而溢 ~10px)
    await page.setViewportSize({ width: 720, height: 900 })
    const noHScroll = await page.evaluate(() =>
      document.documentElement.scrollWidth <= document.documentElement.clientWidth)
    expect(noHScroll).toBe(true)
    // 二轮 review(中):⋯ 样式原只在 ≤640 块,641~768 是 27×22 原生白按钮 —— 已随
    // 切换断点上移到 ≤768 块;断言触控热区 34×34 生效
    const more = page.locator('.mrow-more').first()
    const mbox = (await more.boundingBox())!
    expect(mbox.width).toBeGreaterThanOrEqual(34)
    expect(mbox.height).toBeGreaterThanOrEqual(34)
    // 641~768 区间点 ⋯ → 锚定 popover(.rowpop),不是无样式的底部 sheet 退化
    await more.click()
    await expect(page.locator('.rowpop')).toBeVisible()
    await expect(page.locator('.rowpop')).toHaveCSS('position', 'fixed')
    await page.keyboard.press('Escape')
  })

  test('200%缩放时汇总保留迷你收益卡，明细与持仓操作均可达', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'viewport resize 桌面专属')
    await page.setViewportSize({ width: 720, height: 450 })
    let releaseDashboard: (() => void) | undefined
    const dashboardGate = new Promise<void>((resolve) => { releaseDashboard = resolve })
    await page.route('**/api/dashboard', async (route) => {
      await dashboardGate
      await route.fulfill({ json: dashboardPayload })
    })
    await page.goto('/')
    await page.getByRole('tab', { name: '汇总', exact: true }).click()
    const skeletonPlot = page.locator('.summary-skel-plot')
    try {
      await expect(skeletonPlot).toBeVisible()
      expect((await page.locator('.asset-bar-full').boundingBox())!.height).toBeLessThanOrEqual(300)
    } finally {
      releaseDashboard?.()
    }
    const returnsChart = page.getByTestId('portfolio-returns-chart')
    await expect(returnsChart).toBeVisible()
    await expect(returnsChart.locator('.returns-overview-zero')).toHaveCount(1)
    const returnsPlot = (await returnsChart.getByRole('img').boundingBox())!
    expect(returnsPlot.height).toBeGreaterThanOrEqual(50)

    await page.getByRole('tab', { name: '持仓', exact: true }).click()
    await page.getByLabel('列表视图').click()
    await expect(page.getByTestId('portfolio-returns-chart')).toHaveCount(0)
    await expect(page.locator('.asset-bar-compact')).toBeVisible()
    const first = page.locator('.mrow').first()
    await expect(first).toBeVisible()
    const initialBox = (await first.boundingBox())!
    expect(initialBox.y).toBeGreaterThanOrEqual(0)
    expect(initialBox.y + initialBox.height).toBeLessThanOrEqual(450)

    // 旧展开偏好已废弃，不能让持仓页重新挂载完整收益图或让汇总页自动开明细。
    await page.evaluate(() => localStorage.setItem('fc-returns-expanded', '1'))
    await page.reload()
    await page.getByRole('tab', { name: '持仓', exact: true }).click()
    await page.getByLabel('列表视图').click()
    await expect(page.getByTestId('portfolio-returns-chart')).toHaveCount(0)
    await expect(page.locator('.asset-bar-compact')).toBeVisible()

    await page.getByRole('tab', { name: '汇总', exact: true }).click()
    await expect(page.getByTestId('portfolio-returns-detail')).toHaveCount(0)
    await page.getByTestId('portfolio-returns-chart').getByRole('button', { name: '收益明细' }).click()
    const expandedChart = page.getByTestId('portfolio-returns-detail')
    await expect(expandedChart).toBeVisible()
    const expandedPlot = expandedChart.getByRole('img')
    // 高缩放下收益明细本身可滚动；先滚到图表再量坐标，避免 hover 自动滚动后
    // 继续拿弹层滚动前的 stale bounding box 比较 Tooltip。
    await expandedPlot.scrollIntoViewIfNeeded()
    const expandedPlotBox = (await expandedPlot.boundingBox())!
    expect(expandedPlotBox.height).toBeGreaterThanOrEqual(122.5)
    expect(expandedPlotBox.height).toBeLessThanOrEqual(125)
    await expandedPlot.hover({ position: { x: expandedPlotBox.width / 2, y: expandedPlotBox.height / 2 } })
    const [settledPlotBox, expandedTooltipBox, expandedDateBox] = await Promise.all([
      expandedPlot.boundingBox(),
      expandedChart.locator('.returns-tooltip').boundingBox(),
      expandedChart.locator('.returns-x-label').first().boundingBox(),
    ])
    expect(settledPlotBox).not.toBeNull()
    expect(expandedTooltipBox).not.toBeNull()
    expect(expandedDateBox).not.toBeNull()
    expect(expandedTooltipBox!.y).toBeGreaterThanOrEqual(settledPlotBox!.y)
    expect(expandedTooltipBox!.y + expandedTooltipBox!.height).toBeLessThanOrEqual(expandedDateBox!.y)

    await page.getByRole('button', { name: '关闭' }).click()
    await page.getByRole('tab', { name: '持仓', exact: true }).click()
    await page.getByLabel('列表视图').click()
    const expandedFirst = page.locator('.mrow').first()
    await expandedFirst.scrollIntoViewIfNeeded()
    const box = (await expandedFirst.boundingBox())!
    expect(box.y).toBeGreaterThanOrEqual(0)
    expect(box.y + box.height).toBeLessThanOrEqual(450)
    // 二轮 review(高):菜单原固定向下展开,720×450 下出视口且滚动即关闭 →
    // 卖出/详情/删除不可用。现下方放不下时向上翻;断言菜单完整在视口内。
    // 取首行 ⋯:scrollIntoView 已稳定；RowActionSheet 会忽略坐标未变化的延迟 scroll，
    // 真正滚动时仍关闭旧锚点。首行贴底时菜单应向上翻并完整留在视口内。
    await expandedFirst.locator('.mrow-more').click()
    const pop = page.locator('.rowpop')
    await expect(pop).toBeVisible()
    const pbox = (await pop.boundingBox())!
    expect(pbox.y).toBeGreaterThanOrEqual(0)
    expect(pbox.y + pbox.height).toBeLessThanOrEqual(450)
    await page.keyboard.press('Escape')
  })

  test('desktop 表格 QDII 行渲染 region 徽标 + 中置信度(v1.6.28 极端态)', async ({ page }, testInfo) => {
    // v1.6.28 建议 7:补极端态 e2e —— 消化 scenarios.qdiiFund() 零 consumer builder。
    // qdiiFund() 默认把 270042 标成 region:'QDII' + confidence:'medium' + reason'QDII Alpha 风险'。
    // 读 FundTableCells.tsx case 'status':普通 QDII 渲染只读 span.tag.tag-qdii,文案「QDII」。
    // 读 isQdiiAlphaRisk(format.ts):confidence='medium'/anomaly=false + baseline fit_mae=0.22/band=0.45/单候选
    //   → 五条 alpha 触发条件全不命中 → 普通 QDII,文案纯「QDII」(无 ⚠),class 无 tag-qdii-alpha。
    // 读 case 'confidence':col-conf 渲染 badge.conf-medium,文案 confidenceLabel('medium')='中'。
    desktopOnly(testInfo, 'desktop-only')
    // beforeEach 已 mockApi;再注册更具体的 /api/dashboard route(Playwright 后注册者优先)注入 QDII 行。
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: qdiiFund() })
    })
    await page.goto('/')
    // 切列表视图,col-status 默认在 DEFAULT_COLS(constants.ts)→ QDII 徽标随表格渲染。
    await page.getByLabel('列表视图').click()
    await enableDiagnosticColumns(page, ['模型可信度'])
    // 定位 270042 那一行(.cell-code 含基金代码),断言锁这一行内的真实渲染,避免别行干扰。
    const qdiiRow = page.locator('.fund-row').filter({ has: page.locator('.cell-code', { hasText: '270042' }) })
    await expect(qdiiRow).toHaveCount(1)
    // ① region 徽标:col-status 内只读 .tag-qdii,文案严格「QDII」(普通 QDII 无 ⚠),且不带 alpha 类。
    const qdiiBadge = qdiiRow.locator('.col-status .tag-qdii')
    await expect(qdiiBadge).toHaveText('QDII')
    await expect(qdiiBadge).not.toHaveClass(/tag-qdii-alpha/)
    // ② 置信度:col-conf 的 badge 文案「中」(confidenceLabel('medium')),class 含 conf-medium。
    const confBadge = qdiiRow.locator('.col-conf .badge')
    await expect(confBadge).toHaveText('中')
    await expect(confBadge).toHaveClass(/conf-medium/)
  })

  test('desktop 表格低可信行徽标:质量优先于波动(v1.9.6 P2-3 拆义)', async ({ page }, testInfo) => {
    // withValuationException(code 161725):anomaly:true + confidence:'low'。v1.9.6 起 status
    // 徽标低可信(质量)优先 → tag-low「低可信」,tag-wave 不再出现(旧「异常」优先已反转);
    // title 仍走 confidence_reason(fixture 默认'近窗实测误差偏大')。
    // ★ v1.9.40:改用 161725(有估值链)而非 000001 —— 后者 fixture 两条 status 都是
    // missing,新优先级「缺数 > 模型低可信」会让它先挂「缺数」,不适合验这条关系。
    desktopOnly(testInfo, 'desktop-only')
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: withValuationException(undefined, { code: '161725' }) })
    })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    const anomalyRow = page.locator('.fund-row').filter({ has: page.locator('.cell-code', { hasText: '161725' }) })
    await enableDiagnosticColumns(page, ['模型可信度'])
    await expect(anomalyRow).toHaveCount(1)
    const lowBadge = anomalyRow.locator('.col-status .tag-low')
    await expect(lowBadge).toHaveText('低可信')
    await expect(lowBadge).toHaveAttribute('title', '近窗实测误差偏大 · 点击筛选同类基金')
    await expect(anomalyRow.locator('.col-status .tag-wave')).toHaveCount(0)
    const confBadge = anomalyRow.locator('.col-conf .badge')
    await expect(confBadge).toHaveText('低')
    await expect(confBadge).toHaveClass(/conf-low/)
  })

  test('desktop 缺数行徽标优先于模型低可信(v1.9.40 UI-SEMANTICS)', async ({ page }, testInfo) => {
    // 000001 fixture 两条 status 都是 missing —— 两端都读不到真实情况,比「读得到但
    // 模型不够准」更该先处理,所以 status 列主徽标是「缺数」而不是「低可信」。
    desktopOnly(testInfo, 'desktop-only')
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: withValuationException() })
    })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    const row = page.locator('.fund-row').filter({ has: page.locator('.cell-code', { hasText: '000001' }) })
    await expect(row).toHaveCount(1)
    await expect(row.locator('.col-status .tag-missing')).toHaveText('缺数')
    await expect(row.locator('.col-status .tag-low')).toHaveCount(0)
    await expect(row.locator('.col-status .tag-wave')).toHaveCount(0)
  })

  test('desktop 表格仅波动行(anomaly-only)渲染「波动」徽标,不再定性异常(v1.9.6 P2-3)', async ({ page }, testInfo) => {
    // anomaly=true 但 confidence=medium(拆义后二者独立)→ 徽标「波动」(tag-wave 琥珀),
    // 无 tag-low;波动是跨日行情提示,不影响置信度列。
    // v1.9.40:同上改用 161725(有估值链),避免被「缺数」抢占主徽标。
    desktopOnly(testInfo, 'desktop-only')
    await page.route('**/api/dashboard', async (route) => {
      const p = withValuationException(undefined, { code: '161725' })
      for (const f of p.valuation.funds) {
        if (f.code === '161725') {
          f.confidence = 'medium'; f.confidence_reason = null
          f.model_confidence = 'medium'; f.model_confidence_reason = null
        }
      }
      await route.fulfill({ json: p })
    })
    await page.goto('/')
    // 默认卡片视图同样使用琥珀 tag-wave,锁 FundCard 消费点。
    const waveCard = page.locator('.fund-card').filter({ has: page.locator('.fc-name', { hasText: '招商白酒' }) })
    await expect(waveCard.locator('.tag-wave')).toHaveText('波动')
    await expect(waveCard.locator('.tag-warn')).toHaveCount(0)
    await page.getByLabel('列表视图').click()
    const row = page.locator('.fund-row').filter({ has: page.locator('.cell-code', { hasText: '161725' }) })
    await expect(row).toHaveCount(1)
    const waveBadge = row.locator('.col-status .tag-wave')
    await expect(waveBadge).toHaveText('波动')
    await expect(row.locator('.col-status .tag-warn')).toHaveCount(0)
    await expect(row.locator('.col-status .tag-low')).toHaveCount(0)
  })

  test('清仓行大额官方与预估收益完整单行，不挤入持有收益列', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only')
    const payload = structuredClone(dashboardPayload)
    payload.portfolio.positions = [
      position('270042', '广发纳指', {
        cleared_today: true, shares: 0, market_val: 0, total_cost: 0,
        estimated_daily_pnl: -12000, estimated_daily_pnl_status: 'cleared_today',
        official_daily_pnl: -12345.67, official_daily_pnl_status: 'confirmed_today',
        daily_pnl_error: null, preview_kind: 'cleared', preview_daily_pnl: -12345.67,
      }),
      position('161725', '招商白酒', {
        cleared_today: true, shares: 0, market_val: 0, total_cost: 0,
        estimated_daily_pnl: 12345.67, estimated_daily_pnl_status: 'cleared_today',
        official_daily_pnl: null, preview_kind: 'cleared', preview_daily_pnl: 12345.67,
      }),
      position('000001', '华夏成长', { official_daily_pnl: 0.5 }),
    ]
    await page.route('**/api/dashboard', async (route) => { await route.fulfill({ json: payload }) })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    await enableDiagnosticColumns(page, ['数据来源', '模型可信度', '误差区间'])
    const clearedCells = page.locator('td.col-today').filter({ has: page.locator('.tag-pnl-cleared') })
    await expect(clearedCells).toHaveCount(2)
    await expect(clearedCells.filter({ hasText: '-12,345.67' })).toHaveCount(1)
    await expect(clearedCells.filter({ hasText: '+12,345.67' })).toHaveCount(1)
    for (const width of [1600, 1280, 1100, 940]) {
      await page.setViewportSize({ width, height: 900 })
      const problems = await clearedCells.evaluateAll((cells) => cells.flatMap((cell) => {
        const box = cell.querySelector('.cell-number')!
        const tag = box.querySelector('.tag-pnl-cleared')!
        const range = document.createRange()
        range.selectNodeContents(box.firstChild!)
        const rects = Array.from(range.getClientRects()).filter((r) => r.width > 0)
        const amount = range.getBoundingClientRect(), badge = tag.getBoundingClientRect()
        const bounds = box.getBoundingClientRect(), td = cell.getBoundingClientRect()
        const next = cell.nextElementSibling!.getBoundingClientRect()
        const style = getComputedStyle(cell)
        const contentLeft = td.left + parseFloat(style.paddingLeft)
        const contentRight = td.right - parseFloat(style.paddingRight)
        const errors: string[] = []
        if (new Set(rects.map((r) => Math.round(r.top))).size !== 1) errors.push('金额折行')
        if (badge.top < amount.bottom - 1) errors.push('今日已卖未换到金额下方')
        if (Math.abs(badge.right - amount.right) > 1) errors.push('今日已卖与金额右缘不齐')
        if (box.scrollWidth > box.clientWidth + 1) errors.push('内容盒越界')
        if (Math.min(amount.left, badge.left) < Math.max(bounds.left, contentLeft) - 1
          || Math.max(amount.right, badge.right) > Math.min(bounds.right, contentRight, next.left) + 1) {
          errors.push('金额或标签挤出当日收益列')
        }
        return errors.map((error) => `${box.textContent}: ${error}`)
      }))
      expect(problems, `宽度 ${width} 清仓金额布局`).toEqual([])
    }
  })

  test('v1.12.35 当日收益各行金额右缘对齐，状态标签在金额下方', async ({ page }, testInfo) => {

    desktopOnly(testInfo, 'desktop-only')
    const payload = structuredClone(dashboardPayload)
    const rows = [
      { code: '300001', name: '测试实时', over: { estimated_daily_pnl: -127.35 } },
      { code: '300002', name: '测试锁定', over: { estimated_daily_pnl: 20.14, estimated_daily_pnl_status: 'locked_intraday', preview_kind: 'locked' } },
      { code: '300003', name: '测试待披露', over: {
        estimated_daily_pnl: -253.17, estimated_daily_pnl_status: 'echo_estimate', estimated_daily_pnl_time: '2026-10-16',
        preview_kind: 'pending', preview_nav_date: '2026-10-16',
      } },
      { code: '300004', name: '测试最近确认', over: {
        estimated_daily_pnl: 24.75, estimated_daily_pnl_status: 'echo_official', estimated_daily_pnl_time: '2026-10-16',
        official_daily_pnl_status: 'stale', official_nav_date: '2026-10-16', preview_kind: 'missing', preview_daily_pnl: null,
      } },
      { code: '300005', name: '测试确认', over: {
        official_daily_pnl: 1234.56, official_daily_pnl_status: 'confirmed_today', daily_pnl_error: -12.34, preview_kind: 'official',
      } },
      { code: '300006', name: '测试缺失', over: {
        estimated_daily_pnl: null, estimated_daily_pnl_status: 'missing', preview_kind: 'missing', preview_daily_pnl: null,
      } },
    ]
    payload.valuation.funds = rows.map((r) => fund(r.code, r.name, { market_group: 'A股' }))
    payload.watchlist.funds = rows.map((r) => ({
      code: r.code, name: r.name, region: 'A', market_group: 'A股',
      has_position: true, algo_id: null, desc: '', tags: [], group: '', dca: null,
    }))
    payload.portfolio.positions = rows.map((r) => position(r.code, r.name, r.over))
    await page.route('**/api/dashboard', async (route) => { await route.fulfill({ json: payload }) })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    const cells = page.locator('td.col-today .cell-number')
    await expect(cells).toHaveCount(rows.length)
    await expect(page.locator('td.col-today .cell-pnl-tag-line')).toHaveCount(rows.length - 1)
    for (const width of [1600, 1280, 1100, 940]) {
      await page.setViewportSize({ width, height: 900 })
      const layout = await cells.evaluateAll((boxes) => boxes.map((box) => {
        const range = document.createRange()
        range.selectNodeContents(box.firstChild!)
        const amount = range.getBoundingClientRect()
        const badge = box.querySelector(':scope > .cell-pnl-tag-line > .tag')?.getBoundingClientRect() ?? null
        return {
          text: box.firstChild!.textContent, right: amount.right, bottom: amount.bottom,
          tagTop: badge ? badge.top : null, tagRight: badge ? badge.right : null,
          overflow: box.scrollWidth > box.clientWidth + 1,
        }
      }))
      const rights = layout.map((item) => item.right)
      expect(Math.max(...rights) - Math.min(...rights), `宽度 ${width} 各行金额右缘`).toBeLessThanOrEqual(1)
      for (const item of layout) {
        expect(item.overflow, `宽度 ${width} ${item.text} 内容越界`).toBe(false)
        if (item.tagTop === null || item.tagRight === null) continue
        expect(item.tagTop, `宽度 ${width} ${item.text} 标签在金额下方`).toBeGreaterThanOrEqual(item.bottom - 1)
        expect(Math.abs(item.tagRight - item.right), `宽度 ${width} ${item.text} 标签与金额同右缘`).toBeLessThanOrEqual(1)
      }
    }
  })

  test('v1.12.66 收益误差与确认同行、各行等高；≤1100px 回退折行且默认列不出横滚', async ({ page }, testInfo) => {

    // 列宽按两枚之和预留；≤1100px 只按状态标签预留、误差折到下一行(独立 Review P2:1024 断点在 1025～1063 仍横滚)。
    desktopOnly(testInfo, 'desktop-only')
    const payload = structuredClone(dashboardPayload)
    const confirmed = (official: number, err: number | null) => ({
      official_daily_pnl: official, official_daily_pnl_status: 'confirmed_today', official_nav_date: '2026-10-29',
      daily_pnl_error: err, preview_kind: 'official',
    })
    const rows = [
      { code: '300011', name: '测试确认有误差', over: { market_val: 20917.99, ...confirmed(-754.13, 97.46) } },
      { code: '300012', name: '测试确认无误差', over: { market_val: 7010.31, ...confirmed(-11.52, null) } },
      { code: '300013', name: '测试最近确认', over: {
        estimated_daily_pnl: 515.87, estimated_daily_pnl_status: 'echo_official', estimated_daily_pnl_time: '2026-10-28',
        official_daily_pnl_status: 'stale', official_nav_date: '2026-10-28', preview_kind: 'missing', preview_daily_pnl: null,
      } },
      { code: '300014', name: '测试实时', over: { estimated_daily_pnl: -127.35 } },
      { code: '300015', name: '测试确认负误差', over: { market_val: 26559.49, ...confirmed(388.38, -45.54) } },
    ]
    payload.valuation.funds = rows.map((r) => fund(r.code, r.name, { market_group: 'A股' }))
    payload.watchlist.funds = rows.map((r) => ({
      code: r.code, name: r.name, region: 'A', market_group: 'A股',
      has_position: true, algo_id: null, desc: '', tags: [], group: '', dca: null,
    }))
    payload.portfolio.positions = rows.map((r) => position(r.code, r.name, r.over))
    await page.route('**/api/dashboard', async (route) => { await route.fulfill({ json: payload }) })
    await page.goto('/')
    await page.getByLabel('列表视图').click()
    await expect(page.locator('tr.fund-row')).toHaveCount(rows.length)
    const measure = () => page.locator('tr.fund-row').evaluateAll((trs) => trs.map((tr) => {
      const cell = tr.querySelector<HTMLElement>('td.col-today .cell-number')!
      const tags = Array.from(cell.querySelectorAll(':scope > .cell-pnl-tag-line > .tag')).map((el) => {
        const b = el.getBoundingClientRect()
        return { text: el.textContent ?? '', top: b.top, left: b.left, right: b.right }
      })
      const wrap = tr.closest('.table-wrap')!
      return {
        code: tr.querySelector('.cell-code')!.textContent, height: tr.getBoundingClientRect().height,
        overflow: cell.scrollWidth > cell.clientWidth + 1, tags, wrapOverflow: wrap.scrollWidth > wrap.clientWidth + 1,
      }
    }))
    for (const width of [1600, 1280, 1101, 1100, 1025, 940]) {
      await page.setViewportSize({ width, height: 900 })
      const layout = await measure()
      const byCode = Object.fromEntries(layout.map((item) => [item.code, item]))
      for (const item of layout) expect(item.overflow, `宽度 ${width} ${item.code} 当日收益内容越界`).toBe(false)
      // 改前 1024 以上默认列不横滚(940 改前也横滚,不在此列);改后同样不得新增横滚
      if (width >= 1025) expect(layout[0].wrapOverflow, `宽度 ${width} 表格横滚`).toBe(false)
      for (const code of ['300011', '300015']) {
        const [status, err] = byCode[code].tags
        expect(status.text).toBe('确认')
        expect(err.text).toContain('收益误差')
        if (width > 1100) {
          // 同行:误差在确认左侧、同顶;有误差的行与无误差 / 最近确认 / 实时行等高
          expect(Math.abs(err.top - status.top), `宽度 ${width} ${code} 误差与确认同行`).toBeLessThanOrEqual(1)
          expect(err.right, `宽度 ${width} ${code} 误差在确认左侧`).toBeLessThanOrEqual(status.left)
          for (const other of ['300012', '300013', '300014']) {
            expect(Math.abs(byCode[code].height - byCode[other].height), `宽度 ${width} ${code} 与 ${other} 行高`).toBeLessThanOrEqual(1)
          }
        } else {
          // 窄窗回退:误差折到确认下方、与确认同右缘(改前的两行式)
          expect(err.top, `宽度 ${width} ${code} 误差在确认下方`).toBeGreaterThan(status.top + 4)
          expect(Math.abs(err.right - status.right), `宽度 ${width} ${code} 误差与确认同右缘`).toBeLessThanOrEqual(1)
        }
      }
    }
  })

  for (const [view, profitMode] of [['持仓', 'pct'], ['持仓', 'amt'], ['自选', 'pct']] as const) {
    test(`v1.12.28 ${view}表 ${profitMode} 按涨跌幅切换升降序时列宽不跳(首屏只渲染 PAGE_SIZE 行)`, async ({ page }, testInfo) => {

      // 表格是自动列宽，首屏只渲染 20 行;升序时 QDII「低可信 / QDII」双徽标、「海外走势模型」长来源
      // 行在前，把状态 / 来源列撑宽。造 32 只(超过一页):26 只境内正涨幅无徽标、6 只 QDII 负涨幅双徽标。
      desktopOnly(testInfo, 'desktop-only')
      const watch = view === '自选'
      await page.addInitScript((mode) => localStorage.setItem('fc-profit', mode), profitMode)
      const payload = structuredClone(dashboardPayload)
      const rows = Array.from({ length: 32 }, (_, i) => {
        const qdii = i >= 26
        const code = String(200000 + i)
        const name = qdii ? `测试海外基金${i}` : `测试境内基金${i}`
        return { code, name, qdii, rate: qdii ? -3 + (i - 26) * 0.1 : 0.5 + i * 0.05 }
      })
      payload.valuation.funds = rows.map((r) => fund(r.code, r.name, r.qdii
        ? { est_rate: r.rate, est_source: '拟合(海外)', region: 'QDII', market_group: '海外', confidence: 'low', confidence_reason: '近窗实测误差偏大', est_rate_low: -12.34, est_rate_high: 3.45 }
        : { est_rate: r.rate, est_source: '拟合', market_group: 'A股' }))
      payload.watchlist.funds = rows.map((r) => ({
        code: r.code, name: r.name, region: r.qdii ? 'QDII' : 'A', market_group: r.qdii ? '海外' : 'A股',
        has_position: !watch, algo_id: null, desc: '', tags: [], group: '', dca: null,
      }))
      payload.portfolio.positions = watch ? [] : rows.map((r) => position(r.code, r.name, {
        market_val: r.qdii ? 1234567.89 : 950.12, total_cost: r.qdii ? 1200000 : 1400,
        pnl_rate: r.qdii ? 1.0288 : 0.1,
        official_daily_pnl: r.qdii ? 1234.56 : 0.5, daily_pnl_error: r.qdii ? 1234567.89 : 0.1,
      }))
      await mockApi(page)
      await page.route('**/api/dashboard', async (route) => { await route.fulfill({ json: payload }) })
      await page.goto('/')
      if (watch) await page.locator('.vtab').filter({ hasText: '自选' }).click()
      await page.getByLabel('列表视图').click()
      await enableDiagnosticColumns(page, ['数据来源', '模型可信度', '误差区间', ...watch ? [] : ['持仓成本']])
      await expect(page.locator('th.col-est_band')).toBeVisible()
      const sortBtn = page.locator('th.col-est_rate .sortable-btn')
      // 全部可见列头(含 ⋯ 操作列)的左缘与宽度;隐藏列 offsetParent 为 null 不计。
      const headerBoxes = () => page.evaluate(() => Array.from(document.querySelectorAll<HTMLElement>('.fund-table thead th'))
        .filter((th) => th.offsetParent !== null)
        .map((th) => { const r = th.getBoundingClientRect(); return { cls: th.className, x: r.x, w: r.width } }))
      for (const width of [1600, 1280, 1100, 940]) {
        await page.setViewportSize({ width, height: 900 })
        await sortBtn.click()
        const firstSort = await page.locator('th.col-est_rate').getAttribute('aria-sort')
        expect(firstSort).toMatch(/ascending|descending/)
        const first = await headerBoxes()
        await sortBtn.click()
        await expect(page.locator('th.col-est_rate')).not.toHaveAttribute('aria-sort', firstSort!)
        // 复现前提:升序首行是 QDII 双徽标行，降序首行是境内无徽标行
        const topTags = await page.locator('.fund-row').first().locator('.col-status .tag').count()
        expect(topTags).toBe(firstSort === 'ascending' ? 0 : 2)
        const second = await headerBoxes()
        const overflowingValues = await page.locator('.cell-number').evaluateAll((cells) => cells
          .filter((cell) => (cell as HTMLElement).offsetParent !== null && cell.scrollWidth > cell.clientWidth + 1)
          .map((cell) => cell.parentElement?.className))
        expect(overflowingValues, `宽度 ${width} 数值内容越界`).toEqual([])
        const brokenNumbers = await page.locator('.cell-number').evaluateAll((cells) => {
          const broken: string[] = []
          for (const cell of cells) {
            if ((cell as HTMLElement).offsetParent === null) continue
            const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT)
            for (let node = walker.nextNode(); node; node = walker.nextNode()) {
              // 允许误差角标、清仓说明折行，主金额、百分比、日期和确认标签各自保持单行。
              if (node.parentElement?.closest('.tag-est-error, .cell-cleared-preview')) continue
              if (!node.textContent?.trim()) continue
              const range = document.createRange()
              range.selectNodeContents(node)
              const lines = new Set(Array.from(range.getClientRects()).filter((r) => r.width > 0).map((r) => Math.round(r.top)))
              if (lines.size > 1) broken.push(node.textContent)
            }
            // v1.12.35:状态标签在金额下方另起一行，与金额同右缘。
            const tag = cell.querySelector(':scope > .cell-pnl-tag-line > .tag')
            if (tag && cell.firstChild) {
              const range = document.createRange()
              range.selectNodeContents(cell.firstChild)
              const amount = range.getBoundingClientRect(), badge = tag.getBoundingClientRect()
              if (badge.top < amount.bottom - 1) broken.push('状态标签未换到金额下方')
              if (Math.abs(badge.right - amount.right) > 1) broken.push('状态标签与金额右缘不齐')
            }
          }
          return broken
        })
        expect(brokenNumbers, `宽度 ${width} 金额或标签折行`).toEqual([])
        expect(second.map((b) => b.cls), `宽度 ${width}`).toEqual(first.map((b) => b.cls))
        for (const [a, b] of first.map((box, i) => [box, second[i]] as const)) {
          expect(Math.abs(a.x - b.x), `${width} ${a.cls} x`).toBeLessThanOrEqual(1)
          expect(Math.abs(a.w - b.w), `${width} ${a.cls} w`).toBeLessThanOrEqual(1)
        }
      }
    })
  }
})

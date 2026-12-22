import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { desktopOnly } from './fixtures/project'

test.beforeEach(async ({ page }) => {
  await mockApi(page)
  await page.addInitScript(() => {
    localStorage.setItem('fc-tab', 'holding')
    localStorage.setItem('fc-view-d', 'list')
  })
})

test('详情后台更新失败后停止显示持仓结论，重试恢复操作', async ({ page }) => {
  let fail = false
  await page.route('**/api/dashboard*', route => route.fulfill(fail
    ? { status: 503, json: { detail: '暂不可用' } } : { json: dashboardPayload }))
  await page.goto('/')
  await page.locator('.mrow-name:visible, .cell-name-tx:visible').first().click()
  const drawer = page.locator('.drawer')
  await expect(drawer.getByText('卖出', { exact: true })).toBeVisible()
  fail = true
  await page.evaluate(() => document.querySelector<HTMLButtonElement>('.fc-refresh')?.click())
  const retry = drawer.getByRole('button', { name: '重新加载持仓' })
  await expect(retry).toBeVisible()
  await expect(drawer).not.toContainText(/未持仓|录入持仓|卖出/)
  fail = false
  await retry.click()
  await expect(drawer.getByText('卖出', { exact: true })).toBeVisible()
})

test('矮屏可滚到详情正文，Esc 从更多菜单返回按钮', async ({ page }) => {
  await page.setViewportSize({ width: 568, height: 320 })
  await page.goto('/')
  await page.locator('.mrow-name:visible').first().click()
  const content = page.locator('.drawer-content')
  await expect(content).toBeVisible()
  expect(await content.evaluate(el => el.clientHeight)).toBeGreaterThan(125)
  const more = content.locator('.drawer-more-wrap > button')
  await more.click()
  const edit = content.getByRole('menuitem', { name: '编辑基金' })
  await expect(edit).toBeInViewport({ ratio: 0.95 })
  await edit.focus()
  await page.keyboard.press('Escape')
  await expect(more).toBeFocused()
  await expect(edit).toBeHidden()
  await content.evaluate(el => { el.scrollTop = el.scrollHeight })
  await expect.poll(() => content.evaluate(el => el.scrollTop)).toBeGreaterThan(0)
  await expect(content.locator('.drawer-scroll')).toBeInViewport()
})

test('横屏能滚到账户菜单最后一项', async ({ page }) => {
  await page.setViewportSize({ width: 844, height: 320 })
  await page.goto('/')
  await page.locator('.user-trigger').click()
  const logout = page.locator('.user-pop .danger')
  await logout.scrollIntoViewIfNeeded()
  await expect(logout).toBeInViewport({ ratio: 0.95 })
  await logout.click({ trial: true })
})

test('键盘离开显示设置打开详情时收起旧浮层', async ({ page }, info) => {
  desktopOnly(info)
  await page.goto('/')
  await page.getByRole('button', { name: '显示设置', exact: true }).click()
  await expect(page.locator('.settings-pop')).toBeVisible()
  await page.locator('.fund-table .fund-row').first().focus()
  await page.keyboard.press('Enter')
  await expect(page.locator('.drawer')).toBeVisible()
  await expect(page.locator('.settings-pop')).toBeHidden()
})

test('多日金额与单日行情显示各自日期，中宽屏更多按钮可点到边缘', async ({ page }) => {
  const data = structuredClone(dashboardPayload)
  Object.assign(data.portfolio.positions[0], {
    booking_preview: {
      amount: 30, kind: 'official', complete: true, date: '2026-12-11', nav_dates: ['2026-12-09', '2026-12-10'],
      target_nav_date: '2026-12-10', policy: { lag: 1, status: 'identified', sample_count: 12 },
    },
  })
  Object.assign(data.valuation.funds[0], { effective_date: '20261211' })
  await page.route('**/api/dashboard*', route => route.fulfill({ json: data }))
  await page.setViewportSize({ width: 375, height: 800 })
  await page.goto('/')
  const row = page.locator('.mrow:visible').filter({ has: page.locator('.mrow-multiday') })
  await expect(row.locator('.mrow-multiday')).toContainText('2 日合计')
  await expect(row.locator('.mrow-multiday')).toContainText('12-09～12-10')
  await expect(row.locator('.mrow-rate')).toContainText('12-11')
  await expect(row.locator('.mrow-rate')).not.toContainText('%')
  for (const width of [641, 768]) {
    await page.setViewportSize({ width, height: 900 })
    const more = row.locator('.mrow-more')
    await more.scrollIntoViewIfNeeded()
    expect(await more.evaluate(el => {
      const r = el.getBoundingClientRect()
      return [-19, 19].every(dx => [-19, 19].every(dy =>
        el.contains(document.elementFromPoint(r.x + r.width / 2 + dx, r.y + r.height / 2 + dy))))
    })).toBe(true)
  }
})

test('刷新移出分组后只删除仍在组内的基金，隐藏申购金额但保留笔数', async ({ page }, info) => {
  desktopOnly(info)
  const data = { ...structuredClone(dashboardPayload), funds_revision: 'rev1' }
  const [first, second] = data.watchlist.funds
  first.group = second.group = '模拟组合'
  Object.assign(data.portfolio.positions[1], { pending_buy_count: 2, pending_buy_amount: 871.25 })
  await page.addInitScript(() => localStorage.setItem('fc-mask', '1'))
  await page.route('**/api/dashboard*', route => route.fulfill({ json: data }))
  const requests: unknown[] = []
  await page.route('**/api/funds/batch-delete', route => {
    requests.push(route.request().postDataJSON())
    return route.fulfill({ status: 409, json: { detail: '记录有变' } })
  })
  await page.goto('/')
  await page.getByRole('tab', { name: /模拟组合/ }).click()
  const rows = page.locator('.fund-table .fund-row')
  await expect(rows).toHaveCount(2)
  await rows.filter({ hasText: first.name }).locator('input[type=checkbox]').check()
  first.group = ''
  data.funds_revision = 'rev2'
  await page.locator('.fc-refresh').click()
  await expect(rows).toHaveCount(1)
  await expect(page.locator('.bulk-bar')).toBeHidden()
  await rows.locator('input[type=checkbox]').check()
  await page.locator('.bulk-bar').getByRole('button', { name: /删除/ }).click()
  const dialog = page.locator('.modal')
  await expect(dialog.locator('.confirm-msg')).toHaveCSS('white-space', 'pre-line')
  await expect(dialog).toContainText(second.name)
  await expect(dialog).toContainText('在途申购 2 笔')
  await expect(dialog).not.toContainText(first.name)
  await expect(dialog).not.toContainText('871.25')
  await dialog.locator('.modal-foot').getByRole('button', { name: '删除' }).click()
  await expect(page.locator('.bulk-bar')).toBeHidden()
  expect(requests).toEqual([{ codes: [second.code], expected_revision: 'rev2' }])
})

for (const [action, label] of [
  ['买入', '份额'], ['卖出', '卖出份额'], ['调整', '持仓份额'], ['编辑基金', '分组(留空 = 不分组)'],
]) {
  test(`详情${action}中遇 503 保留草稿，恢复后继续核对`, async ({ page }) => {
    let fail = false
    await page.route('**/api/dashboard*', route => route.fulfill(fail
      ? { status: 503, json: { detail: '暂不可用' } } : { json: dashboardPayload }))
    await page.route('**/api/funds/*', route => route.fulfill({ json: { fund: { group: '' } } }))
    await page.goto('/')
    await page.locator('.mrow-name:visible, .cell-name-tx:visible').first().click()
    const drawer = page.locator('.fund-detail-drawer')
    if (action === '编辑基金') await drawer.getByText('更多', { exact: true }).click()
    await drawer.getByText(action, { exact: true }).click()
    const modal = page.locator('.modal')
    const input = modal.getByLabel(label, { exact: true })
    await input.fill('357')
    fail = true
    await page.evaluate(() => document.querySelector<HTMLButtonElement>('.fc-refresh')?.click())
    await expect(modal.getByRole('alert')).toContainText('已保留当前表单')
    await expect(input).toBeHidden()
    await expect(input).toBeDisabled()
    await expect(modal.locator('button[type=submit]')).toHaveCount(0)
    fail = false
    await modal.getByRole('button', { name: '重新加载持仓' }).click()
    await expect(input).toBeVisible()
    await expect(input).toHaveValue('357')
  })
}

test('提交中的详情调整遇 503，成功回执仍可见且只写一次', async ({ page }) => {
  let fail = false
  let saves = 0
  let finish!: () => void
  const waiting = new Promise<void>(resolve => { finish = resolve })
  await page.route('**/api/dashboard*', route => route.fulfill(fail
    ? { status: 503, json: { detail: '暂不可用' } } : { json: dashboardPayload }))
  await page.route('**/api/funds/*', async route => {
    if (route.request().method() !== 'PUT') return route.fallback()
    saves++
    await waiting
    await route.fulfill({ json: { ok: true } })
  })
  await page.goto('/')
  await page.locator('.mrow-name:visible, .cell-name-tx:visible').first().click()
  await page.locator('.drawer').getByText('调整', { exact: true }).click()
  await page.getByLabel('持仓份额', { exact: true }).fill('357')
  await page.locator('.modal').getByRole('button', { name: '保存' }).click()
  try {
    await expect.poll(() => saves).toBe(1)
    fail = true
    await page.evaluate(() => document.querySelector<HTMLButtonElement>('.fc-refresh')?.click())
    await expect(page.locator('.modal [role=alert]')).toBeVisible()
  } finally { finish() }
  await expect(page.locator('.modal')).toBeHidden()
  await expect(page.getByText(/已更新持仓/)).toBeVisible()
  expect(saves).toBe(1)
})

test('清空时核对记录异常，保留弹窗和输入，不误报并发变动', async ({ page }) => {
  const message = '成本核对记录异常，持仓未清空。请先修复核对记录。'
  let attempts = 0
  await page.route('**/api/funds/*', route => {
    if (route.request().method() !== 'PUT') return route.fallback()
    attempts++
    return route.fulfill({ status: 409, json: { detail: message } })
  })
  await page.goto('/')
  await page.locator('.mrow-name:visible, .cell-name-tx:visible').first().click()
  await page.locator('.drawer').getByText('调整', { exact: true }).click()
  const modal = page.locator('.modal')
  const shares = modal.getByLabel('持仓份额', { exact: true })
  await shares.fill('357')
  await modal.getByRole('button', { name: '清空持仓' }).click()
  await modal.getByRole('button', { name: '确认清空' }).click()
  await expect(modal.getByRole('alert')).toHaveText(message)
  await expect(shares).toHaveValue('357')
  await expect(page.getByText(/持仓已在别处变化/)).toHaveCount(0)
  expect(attempts).toBe(1)
})

for (const changed of [false, true]) {
  test(`批量移动在弹窗前后遇到轮询，${changed ? '版本变化中止' : '同版本只提交一次'}`, async ({ page }, info) => {
    desktopOnly(info)
    const requests: unknown[] = []
    let release!: () => void
    let pause: Promise<void> | undefined
    const data = structuredClone(dashboardPayload)
    data.valuation.market_times.cn.status = '交易中'
    const target = data.watchlist.funds[0]
    await page.clock.install()
    let revision = 'r1'
    await page.route('**/api/dashboard*', async route => {
      await pause
      await route.fulfill({ json: { ...data, funds_revision: revision } })
    })
    await page.route('**/api/funds/batch-update', route => {
      const body = route.request().postDataJSON()
      requests.push(body)
      return route.fulfill({ json: { ok: true, succeeded: body.codes, failed: [], total: body.codes.length, succeeded_count: body.codes.length, failed_count: 0 } })
    })
    const startRefresh = async () => {
      pause = new Promise<void>(resolve => { release = resolve })
      // 推进到下一个盘中轮询点，响应先挂起，分别覆盖弹窗前、确认后的等待。
      const sent = page.waitForRequest('**/api/dashboard*')
      await page.clock.fastForward(5000)
      await sent
    }
    await page.goto('/')
    const check = page.locator('.fund-row').filter({ hasText: target.name }).locator('input[type=checkbox]')
    await check.check()
    const bar = page.locator('.bulk-bar')
    const modal = page.locator('.modal')
    await startRefresh()
    try {
      await bar.getByRole('button', { name: '移动分组' }).click()
      await expect(bar).toContainText('正在核对')
      await expect(modal).toBeHidden()
    } finally { release() }
    await expect(modal.locator('.modal-title')).toHaveText('批量移动分组')
    await modal.locator('input').fill('样例组')
    await startRefresh()
    try {
      await modal.getByRole('button', { name: '移动', exact: true }).click()
      await expect(bar).toContainText('正在核对')
      expect(requests).toHaveLength(0)
      if (changed) revision = 'r2'
    } finally { release() }
    if (changed) {
      await expect(page.getByText(/记录已变化，本次未执行/)).toBeVisible()
      await expect(check).toBeChecked()
      expect(requests).toHaveLength(0)
    } else {
      await expect(bar).toBeHidden()
      expect(requests).toEqual([{ codes: [target.code], group: '样例组', expected_revision: 'r1' }])
    }
    await expect(modal).toBeHidden()
  })
}

test('批量整理等待后台刷新，不清除选择，恢复后重新确认', async ({ page }, info) => {
  desktopOnly(info)
  let waiting = true
  await page.route('**/api/dashboard*', route => route.fulfill({ json: {
    ...dashboardPayload, funds_revision: waiting ? 'r1' : 'r2',
    refresh: { state: waiting ? 'refreshing' : 'fresh', retry_after_ms: 30000, computed_at: new Date().toISOString() },
  } }))
  await page.goto('/')
  const check = page.locator('.fund-row input[type=checkbox]').first()
  await check.check()
  const move = page.locator('.bulk-bar').getByRole('button', { name: /移动分组/ })
  await move.click()
  await expect(page.getByText(/基金记录正在更新/)).toBeVisible()
  await expect(page.locator('.modal')).toBeHidden()
  await expect(check).toBeChecked()
  waiting = false
  await page.locator('.fc-refresh').click()
  await expect(page.locator('.fc-refresh')).toBeEnabled()
  await expect(page.locator('.fc-refresh-status')).not.toHaveText('后台更新中')
  await move.click()
  await expect(page.locator('.modal-title')).toContainText('批量移动分组')
})

test('矮屏详情标题间距不影响指数设置', async ({ page }) => {
  const data = structuredClone(dashboardPayload)
  Object.assign(data.valuation.market_times.cn, { indices: [
    { date: '2026-12-11', name: '上证指数', price: 3000, change_pct: 0.25 },
  ] })
  await page.route('**/api/dashboard*', route => route.fulfill({ json: data }))
  await page.setViewportSize({ width: 844, height: 320 })
  await page.goto('/')
  await page.getByRole('button', { name: '指数设置', exact: true }).click()
  await expect(page.getByRole('dialog', { name: '指数设置' }).locator('.drawer-head')).toHaveCSS('margin-bottom', '16px')
})

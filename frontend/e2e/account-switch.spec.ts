import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { isMobileProject } from './fixtures/nav'

// v1.12.41:同一浏览器的标签页共用一份登录 cookie。别的标签页换了账户后，本页后续请求拿到的已是新账户的数据，
// 而顶栏身份只在加载时取一次 —— 后端在响应头标注会话账户，前端发现与本页账户不同就收起页面并整页重载。
test('另一标签页切换账户后，本页收起旧数据并整页重载为新账户', async ({ page }) => {
  await mockApi(page)
  let account = 'admin'
  let documentRequests = 0
  let noticeSeen = false
  let amountsGoneAtNotice = false
  await page.exposeFunction('recordAccountSwitch', (amountsGone: boolean) => {
    noticeSeen = true
    amountsGoneAtNotice = amountsGone
  })
  await page.addInitScript(() => {
    new MutationObserver(() => {
      if (!document.querySelector('[role="status"]')?.textContent?.includes('账户已在其他页面切换')) return
      void (window as unknown as { recordAccountSwitch: (gone: boolean) => Promise<void> })
        .recordAccountSwitch(!document.querySelector('.asset-bar'))
    }).observe(document, { childList: true, subtree: true })
  })
  await page.route((url) => url.pathname === '/', async (route) => {
    documentRequests += 1
    // 重载的文档请求放慢，旧文档在导航完成前的提示状态才能稳定观测
    if (documentRequests > 1) await new Promise((resolve) => setTimeout(resolve, 1500))
    await route.continue()
  })
  await page.route('**/api/auth/status', async (route) => {
    await route.fulfill({
      json: { logged_in: true, user: account, role: account === 'admin' ? 'admin' : 'user', expires_at: 4102444800 },
    })
  })
  await page.route('**/api/dashboard', async (route) => {
    await route.fulfill({ json: dashboardPayload, headers: { 'X-FC-Account': account } })
  })

  await page.goto('/')
  await expect(page.getByRole('button', { name: 'admin 账户菜单' })).toBeVisible()
  await expect(page.locator('.asset-bar')).toBeVisible()
  expect(documentRequests).toBe(1)


  account = 'demo_user'
  await page.getByRole('button', { name: /^刷新/ }).click({ noWaitAfter: true })
  await expect.poll(() => noticeSeen).toBe(true)
  expect(amountsGoneAtNotice).toBe(true)

  await expect(page.getByRole('button', { name: 'demo_user 账户菜单' })).toBeVisible({ timeout: 15_000 })
  await expect(page.locator('.asset-bar')).toBeVisible()
  await expect(page.getByRole('button', { name: 'admin 账户菜单' })).toHaveCount(0)
  expect(documentRequests).toBe(2)
})


test('旧页面确认恢复时仍提交原账户，切换后拒绝恢复且不提示成功', async ({ page, context }, testInfo) => {
  await mockApi(page)
  let account = 'demo_a'
  let writes = 0
  await page.route('**/api/auth/status', route => route.fulfill({
    json: { logged_in: true, role: 'user', user: account },
  }))
  await page.route('**/api/backup/upload', async route => {
    if (route.request().headers()['x-fc-account'] === account) writes++
    await route.fulfill({
      status: 409, headers: { 'X-FC-Account': account }, json: { detail: '账户已切换' },
    })
  })
  await page.goto('/')
  await expect(page.getByRole('button', { name: 'demo_a 账户菜单' })).toBeVisible()
  if (isMobileProject(testInfo)) {
    await page.locator('.mobilebar').getByLabel('更多').click()
    await page.getByRole('button', { name: /数据与备份/ }).click()
  } else {
    await page.getByRole('button', { name: 'demo_a 账户菜单' }).click()
    await page.getByRole('menuitem', { name: /数据与设置/ }).click()
  }
  await page.locator('input[type=file]').setInputFiles({
    name: 'sample.json', mimeType: 'application/json', buffer: Buffer.from('{"funds":[]}'),
  })
  const other = await context.newPage()
  await mockApi(other)
  account = 'demo_b'
  await other.route('**/api/auth/status', route => route.fulfill({
    json: { logged_in: true, role: 'user', user: account },
  }))
  await other.goto('/')
  await expect(other.getByRole('button', { name: 'demo_b 账户菜单' })).toBeVisible()
  await page.bringToFront()
  const submitted = page.waitForRequest('**/api/backup/upload')
  await page.getByRole('button', { name: '恢复', exact: true }).click({ noWaitAfter: true })
  expect((await submitted).headers()['x-fc-account']).toBe('demo_a')
  await expect(page.getByRole('button', { name: 'demo_b 账户菜单' })).toBeVisible()
  expect(writes).toBe(0)
  await expect(page.getByText(/恢复成功/)).toHaveCount(0)
})

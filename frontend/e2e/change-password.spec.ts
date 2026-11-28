import { expect, test, type Route } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'
import { desktopOnly, mobileOnly } from './fixtures/project'
import { isMobileProject } from './fixtures/nav'

// v1.6.41:修改密码入口 + 弹窗主路径 e2e。
// 桌面:顶栏 UserMenu →「修改密码」menu-item;移动:底栏「设置」sheet →「修改密码」row。
// API 经 mockApi 全量 mock;change-password 在本文件后注册 route 覆盖(后注册优先)。
 
// 跳转行为由 api/client.ts 401 兜底 + 人工验证守护)。

test.describe('Change password modal', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  test('桌面:UserMenu 入口 → 客户端校验拦截 → 提交成功提示', async ({ page }, testInfo) => {
    desktopOnly(testInfo)
    let captured: unknown = null
    await page.route('**/api/auth/change-password', async (route) => {
      captured = route.request().postDataJSON()
      await route.fulfill({ json: { ok: true, message: '密码已修改，请重新登录' } })
    })
    await page.goto('/')
    await page.locator('.user-trigger').click()
    await page.getByRole('menuitem', { name: /修改密码/ }).click()
    const dialog = page.getByRole('dialog', { name: '修改密码' })
    await expect(dialog).toBeVisible()

    // 客户端校验:两次新密码不一致 → 不发请求,form-error 展示
    await dialog.getByLabel('原密码').fill('old-pass-1')
    await dialog.getByLabel('新密码', { exact: true }).fill('new-pass-22')
    await dialog.getByLabel('确认新密码').fill('new-pass-XX')
    await dialog.getByRole('button', { name: '确认修改' }).click()
    await expect(dialog.locator('.form-error')).toHaveText(/两次输入的新密码不一致/)
    expect(captured).toBeNull()

    // 修正后提交:请求体契约 + 成功提示 + 提交按钮锁定
    await dialog.getByLabel('确认新密码').fill('new-pass-22')
    await dialog.getByRole('button', { name: '确认修改' }).click()
    await expect(dialog.locator('.form-hint')).toHaveText(/密码已修改/)
    expect(captured).toEqual({ old_password: 'old-pass-1', new_password: 'new-pass-22' })
    await expect(dialog.getByRole('button', { name: '已修改' })).toBeDisabled()
  })

  test('表单提交中焦点留在弹窗，失败后回到刚编辑的输入框', async ({ page }, info) => {
    let pending: Route | undefined
    await page.route('**/api/auth/change-password', (route) => { pending = route })
    await page.goto('/')
    if (isMobileProject(info)) {
      await page.locator('.mobilebar').getByLabel('更多').click()
      await page.getByRole('button', { name: /修改密码/ }).click()
    } else {
      await page.locator('.user-trigger').click()
      await page.getByRole('menuitem', { name: '修改密码' }).click()
    }
    const dialog = page.getByRole('dialog', { name: '修改密码' })
    const field = dialog.getByLabel('确认新密码')
    await dialog.getByLabel('原密码').fill('old-pass-1')
    await dialog.getByLabel('新密码', { exact: true }).fill('new-pass-22')
    await field.fill('new-pass-22')
    for (const method of ['回车', '按钮']) {
      if (method === '回车') await field.press('Enter')
      else await dialog.getByRole('button', { name: '确认修改' }).click()
      await expect(field).toBeDisabled()
      await expect(dialog).toHaveAttribute('aria-busy', 'true')
      await expect(dialog).toBeFocused()
      await expect(dialog).toHaveCSS('outline-style', 'none')
      if (method === '回车') await expect(dialog.locator('.modal-title')).toHaveCSS('text-decoration-line', 'underline')
      for (const key of ['Tab', 'Shift+Tab']) {
        await page.keyboard.press(key)
        await expect(dialog).toBeFocused()
      }
      // 提交中点弹窗外：弹窗不关，焦点也不能落到背后的页面，否则 Tab + 回车会点到「刷新」等按钮。
      await page.mouse.click(4, 4)
      await expect(dialog).toBeVisible()
      await expect(dialog).toBeFocused()
      for (const key of ['Tab', 'Enter']) {
        await page.keyboard.press(key)
        await expect(dialog).toBeFocused()
      }
      await expect.poll(() => Boolean(pending)).toBe(true)
      await pending!.fulfill({ status: 400, json: { detail: '原密码错误' } })
      pending = undefined
      await expect(dialog.getByText('原密码错误')).toBeVisible()
      await expect(field).toBeFocused()
    }
  })

  test('改密成功后后台 401 先到，登录页仍保留改密原因', async ({ page }, testInfo) => {
    let changed = false
    await page.route('**/api/dashboard', (route) => route.fulfill(changed
      ? { status: 401, json: { detail: '未登录' } }
      : { json: dashboardPayload }))
    await page.route('**/api/auth/change-password', async (route) => {
      changed = true
      await route.fulfill({ json: { ok: true } })
    })
    await page.route('**/login?reason=password_changed', (route) => route.fulfill({
      contentType: 'text/html',
      body: '<!doctype html><meta charset="utf-8"><h1>密码已修改</h1>',
    }))
    await page.goto('/')
    if (isMobileProject(testInfo)) {
      await page.locator('.mobilebar').getByLabel('更多').click()
      await page.getByRole('button', { name: /修改密码/ }).click()
    } else {
      await page.getByRole('button', { name: 'admin 账户菜单' }).click()
      await page.getByRole('menuitem', { name: '修改密码' }).click()
    }
    const dialog = page.getByRole('dialog', { name: '修改密码' })
    await dialog.getByLabel('原密码').fill('old-pass-1')
    await dialog.getByLabel('新密码', { exact: true }).fill('new-pass-22')
    await dialog.getByLabel('确认新密码').fill('new-pass-22')
    await dialog.getByRole('button', { name: '确认修改' }).click()
    await expect(dialog.locator('.form-hint')).toContainText('密码已修改')
    // 走真实首页监听器触发后台请求，401 会卸载弹窗并清理其 1.5s 定时器。
    await page.evaluate(() => window.dispatchEvent(new Event('fc:data-restored')))
    await expect(page).toHaveURL(/\/login\?reason=password_changed$/)
    await expect(page.getByRole('heading', { name: '密码已修改' })).toBeVisible()
  })

  test('移动:设置 sheet 入口可达,弹窗打开', async ({ page }, testInfo) => {
    mobileOnly(testInfo)
    await page.goto('/')
    await page.locator('.mobilebar').getByLabel('更多').click()   // v1.9.4 M5:底栏「设置」改「更多」
    await page.getByRole('button', { name: /修改密码/ }).click()
    await expect(page.getByRole('dialog', { name: '修改密码' })).toBeVisible()
  })
})

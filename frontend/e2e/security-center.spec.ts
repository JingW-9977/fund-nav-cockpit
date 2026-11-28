import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { desktopOnly, mobileOnly } from './fixtures/project'

// v1.6.44:安全与日志(活跃会话 + 审计日志)入口与主路径。
// sessions / audit 在 beforeEach 里 mockApi 之后注册 route 覆盖 catch-all(后注册优先)。

const SESSIONS = {
  sessions: [
    { id: 'a'.repeat(64), current: true, created: 1765000000, expires: 1765604800, ip: '1.1.1.1', ua: 'Chrome/130' },
    { id: 'b'.repeat(64), current: false, created: 1764000000, expires: 1765604800, ip: '2.2.2.2', ua: 'Mobile Safari' },
  ],
}
const AUDIT = {
  entries: [
    { ts: '2026-06-10T12:01:02+08:00', user: 'admin', action: 'login', ok: true, ip: '1.1.1.1', details: {} },
    {
      ts: '2026-06-10T11:00:00+08:00', user: 'admin', action: 'sell', ok: false, ip: '1.1.*.*',
      details: { code: '000001', shares: 21.88, amount: 5000, pnl: -45.6, error: 'raw stack', secret: 'must-not-render' },
    },
  ],
  offset: 0,
  limit: 20,
  has_more: false,
}

test.describe('Security center', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
    await page.route('**/api/auth/sessions', (r) => r.fulfill({ json: SESSIONS }))
    await page.route('**/api/audit/log*', (r) => r.fulfill({ json: AUDIT }))
  })

  test('桌面:UserMenu 入口 → 会话列表 + 审计行 + 注销请求契约', async ({ page }, testInfo) => {
    desktopOnly(testInfo)
    let revoked: unknown = null
    await page.route('**/api/auth/sessions/revoke', async (r) => {
      revoked = r.request().postDataJSON()
      await r.fulfill({ json: { ok: true } })
    })
    await page.goto('/')
    await page.locator('.user-trigger').click()
    await page.getByRole('menuitem', { name: /安全与日志/ }).click()
    const dialog = page.getByRole('dialog', { name: '安全与日志' })
    await expect(dialog).toBeVisible()
    await expect(dialog.getByText('本机')).toBeVisible()
    await expect(dialog.getByText('登录', { exact: true })).toBeVisible()
    await expect(dialog.getByText('卖出 ✗', { exact: true })).toBeVisible()
    await expect(dialog.getByText('基金', { exact: true })).toBeVisible()
    await expect(dialog.getByText('000001', { exact: true })).toBeVisible()
    await expect(dialog.getByText('份额', { exact: true })).toBeVisible()
    await expect(dialog.getByText('失败详情', { exact: true })).toBeVisible()
    await expect(dialog).not.toContainText('21.88')
    await expect(dialog).not.toContainText('5000')
    await expect(dialog).not.toContainText('raw stack')
    await expect(dialog).not.toContainText('must-not-render')
    await expect(dialog).not.toContainText('{')
    await dialog.getByRole('button', { name: '注销', exact: true }).click()
    await expect.poll(() => revoked).toEqual({ id: 'b'.repeat(64) })
  })

  test('桌面:从账户菜单打开的弹窗关闭后焦点回到头像按钮', async ({ page }, testInfo) => {
    desktopOnly(testInfo)
    await page.goto('/')
    const trigger = page.locator('.user-trigger')
    for (const [item, title, close] of [
      ['数据与设置', '数据与设置', 'Escape'],
      ['安全与日志', '安全与日志', 'button'],
      ['修改密码', '修改密码', 'Escape'],
    ] as const) {
      await trigger.click()
      await page.getByRole('menuitem', { name: item }).click()
      const dialog = page.getByRole('dialog', { name: title })
      await expect(dialog).toBeVisible()
      if (close === 'Escape') await page.keyboard.press('Escape')
      else await dialog.getByRole('button', { name: '关闭' }).first().click()
      await expect(dialog).toHaveCount(0)
      await expect(trigger).toBeFocused()
    }
  })

  test('桌面:只读账户用键盘打开账户菜单弹窗，Esc 关闭后焦点回到头像按钮', async ({ page }, testInfo) => {
    desktopOnly(testInfo)
    await page.route('**/api/auth/status', (r) => r.fulfill({
      json: { logged_in: true, user: 'viewer', role: 'read_only', expires_at: 4102444800 },
    }))
    await page.goto('/')
    const trigger = page.getByRole('button', { name: 'viewer 账户菜单' })
    // 只读账户菜单依次为「数据与设置、安全与日志…」，没有「修改密码」。
    for (const [item, downs, key] of [['数据与设置', 0, 'Enter'], ['安全与日志', 1, 'Space']] as const) {
      await trigger.focus()
      await page.keyboard.press('ArrowDown')
      const menu = page.getByRole('menu', { name: '账户操作' })
      await expect(menu.getByRole('menuitem', { name: '数据与设置' })).toBeFocused()
      await expect(menu.getByRole('menuitem', { name: '修改密码' })).toHaveCount(0)
      for (let i = 0; i < downs; i++) await page.keyboard.press('ArrowDown')
      await expect(menu.getByRole('menuitem', { name: item })).toBeFocused()
      await page.keyboard.press(key)
      const dialog = page.getByRole('dialog', { name: item })
      await expect(dialog).toBeVisible()
      await page.keyboard.press('Escape')
      await expect(dialog).toHaveCount(0)
      await expect(trigger).toBeFocused()
    }
  })

  test('移动:设置 sheet 入口可达,弹窗打开', async ({ page }, testInfo) => {
    mobileOnly(testInfo)
    await page.goto('/')
    await page.locator('.mobilebar').getByLabel('更多').click()   // v1.9.4 M5:底栏「设置」改「更多」
    await page.getByRole('button', { name: /安全与日志/ }).click()
    const dialog = page.getByRole('dialog', { name: '安全与日志' })
    await expect(dialog).toBeVisible()
    await expect(dialog.getByText('卖出 ✗', { exact: true })).toBeVisible()
    await expect(dialog.getByText('失败详情', { exact: true })).toBeVisible()
    const auditOverflow = await dialog.locator('.audit-list').evaluate((element) => element.scrollWidth - element.clientWidth)
    expect(auditOverflow).toBeLessThanOrEqual(1)
    expect(await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth)).toBe(0)
  })
})

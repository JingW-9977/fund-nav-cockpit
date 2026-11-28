import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { expect, test } from '@playwright/test'
import { contrastAgainstThemeBase } from './fixtures/contrast'

// v1.10.17(T58):登录页密码可见性切换的 Playwright 回归 —— v1.9.5 把 emoji 眼睛换成按钮内两个
// 内联 SVG 用 hidden 切换,并修过一次自埋 bug(svg 没有 HTMLElement 的 .hidden IDL 属性,赋值不落
// html 属性 → 图标不切换)。这里把 type / aria-pressed / aria-label / 两个 svg[hidden] 的三态往返
// 与 40×40 热区钉死。登录页是后端静态页(vite 只做代理),e2e 没有后端 → 用 route 直接回放
// web/static 的真实文件,跑的是生产同一份 HTML + JS。
// package.json 是 ESM(type: module),没有 __dirname → 从 import.meta.url 推
const STATIC_DIR = join(dirname(fileURLToPath(import.meta.url)), '..', '..', 'web', 'static')

test.describe('登录页密码可见性切换(SVG 眼睛)', () => {
  test.beforeEach(async ({ page }) => {
    await page.route('**/login', (route) => route.fulfill({
      contentType: 'text/html; charset=utf-8',
      body: readFileSync(join(STATIC_DIR, 'login.html'), 'utf-8'),
    }))
    await page.route('**/static/*', (route) => {
      const name = new URL(route.request().url()).pathname.split('/').pop() ?? ''
      try {
        return route.fulfill({
          contentType: name.endsWith('.js') ? 'text/javascript; charset=utf-8' : 'text/plain; charset=utf-8',
          body: readFileSync(join(STATIC_DIR, name), 'utf-8'),
        })
      } catch {
        return route.fulfill({ status: 404, body: '' })
      }
    })
    await page.goto('/login')
  })

  for (const theme of ['dark', 'light']) {
    test(`登录页 ${theme}：按钮文字对比度与窄屏可读性`, async ({ page }, testInfo) => {
      await page.addInitScript((value) => localStorage.setItem('fc-theme', value), theme)
      await page.goto('/login')
      await expect(page.locator('html')).toHaveAttribute('data-theme', theme)
      expect(await contrastAgainstThemeBase(page.locator('.submit-btn'))).toBeGreaterThanOrEqual(4.5)
      expect(await page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(1)
      await testInfo.attach(`login-${theme}`, { body: await page.screenshot(), contentType: 'image/png' })
    })
  }

  test('点击眼睛:type / aria-pressed / aria-label / 两个 SVG hidden 三态往返', async ({ page }) => {
    const input = page.locator('#password')
    const btn = page.locator('#pwd-toggle')
    const eye = page.locator('#pwd-eye')
    const eyeOff = page.locator('#pwd-eye-off')

    await expect(input).toHaveAttribute('type', 'password')
    await expect(btn).toHaveAttribute('aria-pressed', 'false')
    await expect(btn).toHaveAccessibleName('显示密码')
    await expect(eye).toBeVisible()
    await expect(eyeOff).toBeHidden()
    await expect(eyeOff).toHaveAttribute('hidden', '')

    await btn.click()
    await expect(input).toHaveAttribute('type', 'text')
    await expect(btn).toHaveAttribute('aria-pressed', 'true')
    await expect(btn).toHaveAccessibleName('隐藏密码')
    await expect(eye).toBeHidden()
    await expect(eye).toHaveAttribute('hidden', '')      // 必须落 html 属性,不是 JS expando
    await expect(eyeOff).toBeVisible()
    await expect(input).toBeFocused()                    // 切换后焦点回输入框,边输边看

    await btn.click()
    await expect(input).toHaveAttribute('type', 'password')
    await expect(btn).toHaveAttribute('aria-pressed', 'false')
    await expect(btn).toHaveAccessibleName('显示密码')
    await expect(eye).toBeVisible()
    await expect(eyeOff).toBeHidden()
  })

  test('眼睛按钮热区 ≥ 40×40,且键盘可达(Tab 到按钮后 Space 切换)', async ({ page }) => {
    const btn = page.locator('#pwd-toggle')
    const box = await btn.boundingBox()
    expect(box).not.toBeNull()
    expect(box!.width).toBeGreaterThanOrEqual(40)
    expect(box!.height).toBeGreaterThanOrEqual(40)

    await page.locator('#password').focus()
    await page.keyboard.press('Tab')
    await expect(btn).toBeFocused()
    await page.keyboard.press('Space')
    await expect(page.locator('#password')).toHaveAttribute('type', 'text')
    await expect(btn).toHaveAttribute('aria-pressed', 'true')
  })
})

import { expect, test } from '@playwright/test'
import { dashboardPayload, mockApi } from './fixtures/funds'

test.describe('登出与 401 终止业务页面', () => {
  for (const mode of ['logout', 'expired', 'logout-failed', 'logout-timeout'] as const) {
    test(`${mode}: 慢登录页期间停轮询、收起旧金额，登录页只请求一次`, async ({ page }) => {
      test.setTimeout(45_000)
      await mockApi(page)
      let dashboardCalls = 0
      let expired = false
      let loginCalls = 0
      let logoutCalls = 0
      let sawEnding = false
      let oldAmountsGone = false
      await page.exposeFunction('recordSessionEnd', (cleared: boolean) => {
        sawEnding = true
        oldAmountsGone = cleared
      })
      await page.addInitScript(() => {
        // 慢导航期间 Playwright 会等待导航完成；由旧文档记录退出 UI 和模拟唤醒事件。
        const report = () => {
          if (!document.querySelector('[role="status"]')?.textContent?.includes('正在离开账户')) return
          void (window as unknown as { recordSessionEnd: (cleared: boolean) => Promise<void> })
            .recordSessionEnd(!document.querySelector('.asset-bar'))
        }
        new MutationObserver(report).observe(document, { childList: true, subtree: true })
        window.setInterval(() => {
          if (!document.querySelector('[role="status"]')?.textContent?.includes('正在离开账户')) return
          report()
          document.dispatchEvent(new Event('visibilitychange'))
          window.dispatchEvent(new PageTransitionEvent('pageshow', { persisted: true }))
          window.dispatchEvent(new Event('fc:data-restored'))
        }, 1000)
      })
      const payload = {
        ...structuredClone(dashboardPayload),
        refresh: { state: 'refreshing', computed_at: new Date().toISOString(), age_ms: 0, retry_after_ms: 2000 },
      }
      payload.valuation.market_times.cn.status = '交易中'
      await page.route('**/api/dashboard', async (route) => {
        dashboardCalls++
        await route.fulfill(expired
          ? { status: 401, json: { detail: '未登录' } }
          : { json: payload })
      })
      await page.route('**/api/logout', async (route) => {
        logoutCalls++
        // 覆盖真实默认 20s 超时；退出等待期间不能重新启动 2s 短轮询。
        if (mode === 'logout-timeout') await new Promise((resolve) => setTimeout(resolve, 21_000))
        await route.fulfill(mode === 'logout-failed'
          ? { status: 500, json: { detail: '暂时失败' } }
          : { json: { ok: true } }).catch(() => { /* 超时中断已关闭请求 */ })
      })
      await page.route('**/login', async (route) => {
        loginCalls++
        // 真实等待覆盖多个 2s 轮询周期；挂起导航时不能再通过 page.clock 驱动旧文档。
        await new Promise((resolve) => setTimeout(resolve, 6500))
        await route.fulfill({
          contentType: 'text/html',
          body: '<!doctype html><meta charset="utf-8"><title>登录</title><h1>登录</h1><label>用户名<input></label>',
        })
      })
      await page.goto('/')
      await expect(page.locator('.user-trigger')).toBeVisible()
      await expect(page.locator('.asset-bar')).toBeVisible()
      if (mode === 'expired') {
        expired = true
        await page.getByRole('button', { name: /^刷新/ }).click({ noWaitAfter: true })
      } else {
        await page.getByRole('button', { name: 'admin 账户菜单' }).click()
        await page.getByRole('menuitem', { name: '登出', exact: true }).click({ noWaitAfter: true })
      }
      await expect.poll(() => sawEnding).toBe(true)
      expect(oldAmountsGone).toBe(true)
      const stoppedAt = dashboardCalls
      await expect(page).toHaveURL(/\/login$/, { timeout: 35_000 })
      await expect(page.getByRole('heading', { name: '登录' })).toBeVisible()
      expect(dashboardCalls).toBe(stoppedAt)
      expect(logoutCalls).toBe(mode === 'expired' ? 0 : 1)
      expect(loginCalls).toBe(1)
    })
  }
})

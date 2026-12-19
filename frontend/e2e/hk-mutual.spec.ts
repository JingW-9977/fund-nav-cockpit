import { expect, test } from '@playwright/test'
import { dashboardPayload, fund, mockApi, position } from './fixtures/funds'

for (const action of ['加自选', '加持仓']) {
  test('互认基金搜索后' + action, async ({ page }) => {
    const code = '968998'
    const name = '示例海外成长分派'
    const posts: unknown[] = []
    await mockApi(page)
    await page.route('**/api/fund-search*', route => route.fulfill({ json: { keyword: code, results: [
      { code, name, category: '香港互认基金 · 人民币', nav: '1.1000', nav_date: '2025-01-03' },
    ] } }))
    await page.route('**/api/funds/*/nav-history*', route => route.fulfill({ json: {
      code, nav_only: true, nav_list: [{ date: '2025-01-06', nav: 1.2345 }], summary: null, benchmark: null,
    } }))
    await page.route('**/api/funds', route => {
      if (route.request().method() !== 'POST') return route.fallback()
      posts.push(route.request().postDataJSON())
      return route.fulfill({ json: { ok: true } })
    })
    await page.goto('/')
    const search = page.getByRole('combobox')
    await search.click()
    await search.fill(code)
    const dd = page.locator('.searchadd-dd')
    await expect(dd).toContainText('香港互认基金 · 人民币')
    await dd.getByRole('button', { name: action + ' ' + name }).click()
    if (action === '加自选') {
      await expect(dd).toContainText('已自选')
      expect(posts).toEqual([{ code, name }])
    } else {
      const modal = page.locator('.modal')
      await expect(modal.getByTestId('setpos-nav')).toContainText('1.2345')
      await modal.getByLabel('持有金额(元)').fill('12345')
      await expect(modal.getByTestId('setpos-preview')).toContainText('10,000.00 份')
      await modal.getByRole('button', { name: '加入持仓' }).click()
      await expect(modal).toHaveCount(0)
      expect(posts).toEqual([expect.objectContaining({ code, name, shares: '10000.00' })])
    }
  })
}

test('人民币互认基金显示官方单价、持仓与未复权走势', async ({ page }, info) => {
  const code = '968998'
  const name = '示例海外成长分派'
  const day = '2025-01-06'
  await mockApi(page)
  const row = fund(code, name, {
    market_group: '海外', region: 'MRF', is_today_real: false, effective_date: '20250106',
    actual: { nav_only: true, date: day, nav: 1.2345, rate: null, ljjz: null },
    est_rate: null, est_nav: null, est_source: '官方', est_time: null,
    est_rate_high: null, est_rate_low: null, est_rate_band: null, candidates: [],
    nav_only: true, daily_ready: false,
    mutual_profile: { hk_code: '1000000001', currency: 'CNY', payout: 'distribution', hedge: 'hedged' },
  })
  // 与后端对只有单位净值的份额的真实返回一致：今日收益各状态都是「不适用」，不是缺数或等待。
  const holding = position(code, name, {
    shares: 100, nav: 1.2345, market_val: 123.45, total_cost: 100, cost: 1,
    pnl_rate: 0, pnl_method: 'unavailable', pnl_fallback_reason: 'dividend_records_missing',
    estimated_daily_pnl: null, estimated_daily_pnl_status: 'not_applicable',
    official_nav_date: day, official_daily_pnl: null, official_daily_pnl_status: 'not_applicable',
    data_status: 'not_applicable', nav_only: true, daily_ready: false,
  })
  await page.route('**/api/dashboard*', (route) => route.fulfill({ json: {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, funds: [row] },
    watchlist: { funds: [{ code, name, has_position: true, market_group: '海外', region: 'MRF', tags: [],
      nav_only: true, daily_ready: false }] },
    portfolio: { ...dashboardPayload.portfolio, positions: [holding] },
  } }))
  await page.route('**/api/funds/*/nav-history*', (route) => route.fulfill({ json: {
    code, nav_only: true, date_range: '2025-01-03 ~ 2025-01-06',
    nav_list: [{ date: '2025-01-03', nav: 1.26 }, { date: day, nav: 1.2345 }],
    summary: null, benchmark: null,
  } }))
  await page.goto('/')
  if (info.project.name === 'mobile-chrome') {
    await page.locator('.mrow').filter({ hasText: name }).click()
  } else {
    await page.getByRole('button', { name: '示例海外成长分派 详情' }).click()
  }
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await expect(drawer.getByText('人民币单位净值 · 2025-01-06')).toBeVisible()
  await drawer.getByText('份额资料与估值依据').click()
  await expect(drawer.getByText('1000000001')).toBeVisible()
  await expect(drawer.getByText('人民币对冲', { exact: true })).toBeVisible()
  await drawer.getByText('份额资料与估值依据').click()
  await page.route('**/api/funds/*/holdings', route => route.fulfill({ json: {
    code, report_date: '2024-12-31', source_count: 1, parsed_count: 1, fetch_status: 'ok',
    stocks: [{ code: '', name: '样例证券公司', industry: '', position_pct: 3.21, change: null, change_type: '' }],
  } }))
  await drawer.getByRole('button', { name: '前十重仓' }).click()
  await expect(drawer.getByText('样例证券公司')).toBeVisible()
  await expect(drawer.getByText(/2024-12-31/)).toBeVisible()
  await expect(drawer.getByText('3.21%')).toBeVisible()
  await drawer.getByRole('button', { name: '我的收益' }).click()
  await expect(drawer.getByText(/实收分红待核对/)).toBeVisible()
  await expect(drawer.getByText('暂未纳入今日收益')).toBeVisible()
  await expect(drawer.getByRole('button', { name: '调整', exact: true })).toBeVisible()
  await expect(drawer.getByRole('button', { name: '买入' })).toBeVisible()
  await expect(drawer.getByRole('button', { name: '卖出' })).toBeVisible()
  await drawer.getByRole('button', { name: '净值走势' }).click()
  await expect(drawer.getByRole('img', { name: '单位净值走势' })).toBeVisible()
  const slider = drawer.getByRole('slider', { name: '逐日查看单位净值' })
  await expect(slider).toHaveAttribute('aria-valuetext', /1.2345 元/)
  await slider.press('Home')
  await expect(slider).toHaveAttribute('aria-valuetext', /1.2600 元/)
  await expect(drawer.locator('.navtable').getByText('日收益')).toHaveCount(0)
  await expect(drawer.locator('.navtable').getByText('1.2345')).toBeVisible()
  expect(await drawer.locator('.navchart').evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
})

test('有完整官方记录的互认份额：涨跌幅列是带正负号的百分比，不重复显示净值', async ({ page }, info) => {
  test.skip(info.project.name === 'mobile-chrome', '表格列只在桌面布局出现')
  const day = '2025-01-06'
  await mockApi(page)
  const shares = [
    { code: '968998', name: '示例环球对冲分派', rate: 1.2, ready: true },
    { code: '968997', name: '示例亚洲债券累算', rate: -0.35, ready: false },
  ]
  const rows = shares.map(({ code, name, rate, ready }) => fund(code, name, {
    market_group: '海外', region: 'MRF', effective_date: '20250106',
    actual: { date: day, nav: 1.2345, rate, ljjz: null },
    est_rate: rate, est_nav: ready ? 1.2493 : 1.2345, est_source: ready ? '拟合(海外)' : '官方',
    is_today_real: ready, nav_only: false, daily_ready: ready,
  }))
  const holdings = shares.map(({ code, name, ready }) => position(code, name, {
    shares: 10000, nav: 1.2345, market_val: 12345, total_cost: 10000, cost: 1, official_nav_date: day,
    nav_only: false, daily_ready: ready,
    ...(ready ? {} : { estimated_daily_pnl: null, estimated_daily_pnl_status: 'not_applicable',
      official_daily_pnl: null, official_daily_pnl_status: 'not_applicable', data_status: 'not_applicable' }),
  }))
  await page.route('**/api/dashboard*', (route) => route.fulfill({ json: {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, funds: rows },
    watchlist: { funds: shares.map(({ code, name, ready }) => ({
      code, name, has_position: true, market_group: '海外', region: 'MRF', tags: [], nav_only: false, daily_ready: ready })) },
    portfolio: { ...dashboardPayload.portfolio, positions: holdings },
  } }))
  await page.goto('/')
  // 卡片视图：主数字是涨跌幅，不再把单位净值写在涨跌幅的位置。
  const card = (name: string) => page.locator('.fund-card').filter({ hasText: name }).locator('.fc-est-rate')
  await expect(card('示例环球对冲分派')).toHaveText('+1.20%')
  await expect(card('示例亚洲债券累算')).toHaveText('-0.35%')
  await page.getByLabel('列表视图').click()
  const cell = (name: string) => page.locator('tr').filter({ hasText: name }).locator('td.cell-rate')
  await expect(cell('示例环球对冲分派')).toContainText('+1.20%')
  await expect(cell('示例环球对冲分派')).toContainText('净值日')
  await expect(cell('示例环球对冲分派')).not.toContainText('元')
  // 参照指数未核实的份额同样显示官方涨跌幅，只是不出估值、不进今日汇总。
  await expect(cell('示例亚洲债券累算')).toContainText('-0.35%')
  await expect(cell('示例亚洲债券累算')).not.toContainText('1.2345')
})

test('互认份额官方涨跌幅缺失时写明原因：分红待核、证据不足、参照指数待核', async ({ page }, info) => {
  const day = '2025-01-06'
  await mockApi(page)
  // 与后端真实返回同形：涨幅待核时 actual.rate 为 null、行上 nav_only=false 并带 official_pending；
  // 官方记录完整但没登记参照指数时 official_pending 为 null、daily_ready=false，回显官方涨跌幅。
  const shares = [
    { code: '968998', name: '示例环球对冲分派', pending: 'dividend', rate: null },
    { code: '968997', name: '示例亚洲债券累算', pending: 'coverage', rate: null },
    { code: '968996', name: '示例欧洲股票累算', pending: null, rate: -0.35 },
  ] as const
  const rows = shares.map(({ code, name, pending, rate }) => fund(code, name, {
    market_group: '海外', region: 'MRF', effective_date: '20250106', is_today_real: false,
    actual: { date: day, nav: 1.21, rate, ljjz: null, official_source: 'hk_mutual', ...(pending ? { rate_pending: pending } : {}) },
    est_rate: rate, est_nav: null, est_source: '官方', est_time: null,
    est_rate_high: null, est_rate_low: null, est_rate_band: null, candidates: [],
    nav_only: false, daily_ready: false, official_pending: pending, active_qdii: false,
  }))
  const holdings = shares.map(({ code, name, pending }) => position(code, name, {
    shares: 10000, nav: 1.21, market_val: 12100, total_cost: 10000, cost: 1, official_nav_date: day,
    estimated_daily_pnl: null, estimated_daily_pnl_status: 'not_applicable',
    official_daily_pnl: null, official_daily_pnl_status: 'not_applicable', data_status: 'not_applicable',
    nav_only: false, daily_ready: false, official_pending: pending,
  }))
  await page.route('**/api/dashboard*', (route) => route.fulfill({ json: {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, funds: rows },
    watchlist: { funds: shares.map(({ code, name, pending }) => ({
      code, name, has_position: true, market_group: '海外', region: 'MRF', tags: [],
      nav_only: false, daily_ready: false, official_pending: pending })) },
    portfolio: { ...dashboardPayload.portfolio, positions: holdings },
  } }))
  await page.goto('/')
  if (info.project.name === 'mobile-chrome') {
    const estimate = (name: string) => page.locator('.mrow').filter({ hasText: name }).locator('.mrow-estimate')
    await expect(estimate('示例环球对冲分派').locator('.mrow-caption-reason')).toHaveText('分红待核')
    await expect(estimate('示例环球对冲分派').locator('.mrow-rate')).toHaveText('—')
    await expect(estimate('示例环球对冲分派').locator('.mrow-time')).toHaveText(['净值日 01-06', '净值 1.2100'])
    await expect(estimate('示例亚洲债券累算').locator('.mrow-caption-reason')).toHaveText('证据不足')
    // 这一栏只有三分之一屏宽：原因、净值日和单位净值都要完整落在栏内，不被截断，也不压到右边的持有收益上。
    for (const width of [390, 320]) {
      await page.setViewportSize({ width, height: 844 })
      for (const name of ['示例环球对冲分派', '示例亚洲债券累算']) {
        const fits = await estimate(name).evaluate((column) => {
          const outer = column.getBoundingClientRect()
          return [...column.querySelectorAll('.mrow-caption-reason, .mrow-time')].every((node) => {
            const box = node.getBoundingClientRect()
            return box.width > 0 && box.left >= outer.left - 0.5 && box.right <= outer.right + 0.5
          })
        })
        expect(fits, `${width}px ${name}`).toBe(true)
      }
    }
    await page.locator('.mrow').filter({ hasText: '示例环球对冲分派' }).click()
  } else {
    // 卡片：涨跌幅位置是「—」，原因与单位净值写在下方；官方记录完整的照常显示涨跌幅。
    const card = (name: string) => page.locator('.fund-card').filter({ hasText: name })
    await expect(card('示例环球对冲分派').locator('.fc-est-rate')).toHaveText('—')
    await expect(card('示例环球对冲分派').locator('.fc-est-meta')).toContainText('分红待核')
    await expect(card('示例环球对冲分派').locator('.fc-est-meta')).toContainText('单位净值 1.2100')
    await expect(card('示例亚洲债券累算').locator('.fc-est-meta')).toContainText('证据不足')
    await expect(card('示例欧洲股票累算').locator('.fc-est-rate')).toHaveText('-0.35%')
    await expect(card('示例欧洲股票累算').locator('.fc-est-meta')).toContainText('参照指数待核')
    await page.getByLabel('列表视图').click()
    const cell = (name: string) => page.locator('tr').filter({ hasText: name }).locator('td.cell-rate')
    await expect(cell('示例环球对冲分派')).toHaveText(`—净值日 ${day} · 分红待核`)
    await expect(cell('示例亚洲债券累算')).toHaveText(`—净值日 ${day} · 证据不足`)
    await expect(cell('示例欧洲股票累算')).toHaveText(`-0.35%净值日 ${day} · 参照指数待核`)
    await cell('示例环球对冲分派').click()
  }
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await expect(drawer.getByText(/香港互认基金 · 分红待核：两处官方来源在分红上对不上/)).toBeVisible()
})

async function openPendingSale(page: import('@playwright/test').Page, mobile: boolean) {
  const code = '968998'
  const name = '示例互认分派'
  const correctionId = 'b'.repeat(64)
  const sent: unknown[] = []
  const renewed = 'c'.repeat(64)
  let voided = false
  await mockApi(page)
  const row = fund(code, name, {
    region: 'MRF', market_group: '海外', daily_ready: true, nav_only: false,
    actual: { date: '2026-07-03', nav: 1.23, rate: 1, ljjz: null, official_source: 'hk_mutual' },
  })
  const holding = position(code, name, { shares: 60, total_cost: 60, failed_pending_count: 1 })
  await page.route('**/api/dashboard*', route => route.fulfill({ json: {
    ...dashboardPayload,
    valuation: { ...dashboardPayload.valuation, funds: [row] },
    watchlist: { funds: [{ code, name, has_position: true, market_group: '海外', tags: [] }] },
    portfolio: { ...dashboardPayload.portfolio, positions: [holding] },
  } }))
  await page.route('**/api/funds/*/history', route => route.fulfill({ json: {
    code, name, history: voided ? [] : [sent.length >= 3
      ? { date: '2026-07-03', type: 'sell', shares: '40', nav: '1.23', mutual_original_date: '2026-07-02' }
      : { date: '2026-07-02', type: 'sell', shares: '40', pending: true, stage: 'failed',
          stage_label: '成交日缺少官方净值', correction_id: sent.length >= 2 ? renewed : correctionId,
          correction_ref: 'd'.repeat(64), correction_min_date: '2026-06-18', correction_max_date: '2026-07-16',
          void_id: 'e'.repeat(64), void_mode: 'restore' }],
  } }))
  await page.route('**/api/funds/*/mutual-pending/correct', route => {
    sent.push(route.request().postDataJSON())
    if (sent.length === 1) return route.fulfill({ status: 422, json: {
      detail: [{ loc: ['body', 'redeem_fee_rate'], msg: '回单费率需要核对' }],
    } })
    if (sent.length === 2) return route.fulfill({ status: 409, json: { detail: '原单版本变化' } })
    return route.fulfill({ json: { ok: true, message: '已按回单核对成交日' } })
  })
  await page.route('**/api/funds/*/mutual-pending/void', route => {
    sent.push(route.request().postDataJSON())
    voided = true
    return route.fulfill({ json: { ok: true, message: '已撤销未成交卖出，份额、成本及已收分红已恢复' } })
  })
  await page.goto('/')
  if (mobile) {
    await page.locator('.mrow').filter({ hasText: name }).click()
  } else {
    await page.getByRole('button', { name: '示例互认分派 详情' }).click()
  }
  const drawer = page.getByRole('dialog', { name: '基金估值详情' })
  await drawer.locator('summary').filter({ hasText: '交易记录' }).click()
  return { drawer, sent, correctionId, renewed }
}

test('互认卖出缺净值按回单更正，失败保留草稿，核对原单后才能继续', async ({ page }, info) => {
  const { drawer, sent, correctionId, renewed } = await openPendingSale(page, info.project.name === 'mobile-chrome')
  await drawer.getByRole('button', { name: '核对成交日' }).click()
  const dialog = page.getByRole('dialog', { name: '核对实际成交日' })
  await expect(dialog.getByText(/不会重复扣减/)).toBeVisible()
  const submit = dialog.getByRole('button', { name: '按回单恢复结算' })
  await dialog.getByLabel('回单成交日').fill('2026-07-03')
  await expect(submit).toBeDisabled()
  await dialog.getByLabel('实际赎回费率（小数）').fill('0')
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
  await submit.click()
  await expect(dialog.getByText(/回单费率需要核对/)).toBeVisible()
  await expect(dialog.getByLabel('回单成交日')).toHaveValue('2026-07-03')
  await dialog.getByLabel('实际赎回费率（小数）').fill('0.005')
  await submit.click()
  await expect(dialog.getByText(/资金记录已更新/)).toBeVisible()
  await expect(submit).toBeDisabled()
  await dialog.getByRole('button', { name: '核对原单并沿用输入' }).click()
  await expect(dialog.getByLabel('实际赎回费率（小数）')).toHaveValue('0.005')
  await submit.click()
  await expect(dialog).toBeHidden()
  await expect(drawer.getByText(/回单更正/)).toBeVisible()
  expect(sent).toEqual([
    { correction_id: correctionId, date: '2026-07-03', redeem_fee_rate: '0' },
    { correction_id: correctionId, date: '2026-07-03', redeem_fee_rate: '0.005' },
    { correction_id: renewed, date: '2026-07-03', redeem_fee_rate: '0.005' },
  ])
})

test('互认手工未成交卖出按原单撤销，取消不提交', async ({ page }, info) => {
  const { drawer, sent } = await openPendingSale(page, info.project.name === 'mobile-chrome')
  const open = drawer.getByRole('button', { name: '撤销未成交记录' })
  await open.click()
  const dialog = page.getByRole('dialog', { name: '撤销未成交记录' })
  const submit = dialog.getByRole('button', { name: '确认撤销记录' })
  await expect(submit).toBeDisabled()
  await dialog.getByRole('checkbox').check()
  await dialog.getByRole('button', { name: '取消' }).click()
  expect(sent).toEqual([])
  await open.click()
  await expect(submit).toBeDisabled()
  await dialog.getByRole('checkbox').check()
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth + 1)).toBe(true)
  await submit.click()
  await expect(drawer.getByText(/已撤销未成交卖出/)).toBeVisible()
  await expect(open).toHaveCount(0)
  expect(sent).toEqual([{ void_id: 'e'.repeat(64), mode: 'restore' }])
})

test('互认目录可继续加载并选择下一页份额', async ({ page }) => {
  await mockApi(page)
  await page.route('**/api/fund-search*', (route) => {
    const offset = new URL(route.request().url()).searchParams.get('offset')
    const results = offset === '1' ? [{ code: '968997', name: '示例第二页' }] : [{ code: '968998', name: '示例第一页' }]
    return route.fulfill({ json: { keyword: '香港互认', results, total: 2 } })
  })
  await page.goto('/')
  const search = page.getByRole('combobox')
  await search.fill('香港互认')
  const dd = page.locator('.searchadd-dd')
  await dd.getByRole('button', { name: /加载更多互认基金/ }).click()
  await expect(dd.getByRole('button', { name: '加自选 示例第二页' })).toBeVisible()
  await expect(dd.getByText('示例第一页')).toBeVisible()
  await expect(dd.getByRole('button', { name: /加载更多互认基金/ })).toHaveCount(0)
})

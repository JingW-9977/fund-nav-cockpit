import { expect, test } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { fundListScope, gotoTab, isMobileProject, openReturnsDetails, useUnambiguousList } from './fixtures/nav'
import { desktopOnly } from './fixtures/project'
import {
  allOfficialLag,
  allQdii,
  emptyPortfolio,
  emptyWatchlist,
  withOfficialLag,
  withValuationException,
} from './fixtures/scenarios'

// v1.6.29 建议 3 + 12:业务极端态 e2e + 消化 withOfficialLag() 零 consumer。
//
// 套路与 funds-table.spec.ts / funds-regression.spec.ts 一致:
//   - beforeEach 先 mockApi(page)(/api/auth、/api/dashboard、/api/portfolio/returns 等全 mock)
//   - 单 test 内再 page.route('**/api/dashboard', …) 注册更具体 route 注入极端 payload
//     —— Playwright 后注册者优先(later route wins),无需 unrouteAll。
//   - test.skip 端守门:跨端无差异的诊断/桌面态守 desktop-chrome;不守的两端都跑。
//
// 断言纪律:每条都先读真实组件确认渲染(文案/class/role),只锁读到的东西。
// 锁的选择器来源见各 test 内注释(组件路径 + 渲染分支)。

test.describe('Funds 极端态', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
  })

  // —— #3:消化 withOfficialLag() —— 等待官方更新但仍有盘中实时估值 ——
  //
  // 读 scenarios.withOfficialLag():把 161725 标 official_daily_pnl_status='stale'
  //   + official_nav_date,estimated_daily_pnl 维持 baseline(-4.9,非 null)。
  // 读 utils.displayDailyPnl():official_daily_pnl==null && estimated_daily_pnl!=null
  //   → kind='estimated' / label='实时'(等待官方更新但有盘中估值,UI 仍出「实时」标签,不是空 '—')。
  // 读 FundsSummaryBar.tsx:official_daily_pnl_status==='stale' 归入中性「待更新」。
  // v1.9.47:状态收进收益卡「数据说明」;v1.12.60 误差诊断删除后只读显示，收益质量筛选走工具栏「筛选」。
  // 注:baseline 161725 本就 stale(funds.ts),withOfficialLag() 默认即作用其上是幂等强化,
  //   显式消费该 builder 锁住「stale + live_row 仍出实时」这条契约,builder 改了这里会红。
  test('withOfficialLag:等待官方更新时仍出「实时」标签 + 对应收益质量筛选', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:卡片视图 + 收益质量筛选桌面态')
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: withOfficialLag() })
    })
    await page.goto('/')
    // ① 卡片视图:招商白酒(161725,stale 官方 + 有盘中实时估值)挂「实时」标签 tag-pnl-estimated。
    //    读 FundCard.tsx「当日收益」三联:td.kind==='estimated' + live_row → tag.tag-pnl-estimated,文案「实时」。
    await page.getByLabel('卡片视图').click()
    const staleCard = page.locator('.fund-card').filter({ hasText: '招商白酒' })
    await expect(staleCard).toHaveCount(1)
    // 等待官方更新但仍有盘中估值 → 标「实时」而非空 '—'。锁 tag-pnl-estimated 本体。
    await expect(staleCard.locator('.tag-pnl-estimated')).toHaveText('实时')
    // 严禁退化成「确认」(官方仍待更新,不应展示官方确认标签)。
    await expect(staleCard.locator('.tag-pnl-official')).toHaveCount(0)

    // ② 数据说明:等待官方更新降为「待更新」而非笼统风险；低可信/两端缺另归「需留意」。
    const returnsDetails = await openReturnsDetails(page, testInfo)
    await returnsDetails.getByRole('button', { name: /数据说明/ }).click()
    const status = page.locator('.returns-data-status')
    await expect(status).toBeVisible()
    await expect(status).toContainText('数据状态')
    await expect(status).toContainText('待更')

    // ③ 回持仓列表，工具栏「筛选」选「等待官方更新」精确定位。
    await page.getByRole('dialog', { name: '收益明细' }).getByRole('button', { name: '关闭' }).click()
    await gotoTab(page, testInfo, '持仓')
    await page.locator('.filter-btn').click()
    await page.locator('.fpchip').filter({ hasText: '等待官方更新' }).click()
    await page.locator('.filter-btn').click()
    // 应用 qualityFilter='stale' → toolbar 出清除入口「收益质量 · 等待官方更新」。
    await expect(page.getByRole('button', { name: /收益质量 · 等待官方更新/ })).toBeVisible()
    // 筛后仅招商白酒(stale 那只)在,另两只(confirmed / missing)隐藏。
    await expect(page.getByText('招商白酒')).toBeVisible()
    await expect(page.getByText('广发纳指')).toHaveCount(0)
    await expect(page.getByText('华夏成长')).toHaveCount(0)
  })

  // —— #12 极端态 a:全 QDII —— 列表/卡片每一行都挂 QDII 徽标不崩 ——
  //
  // 读 scenarios.allQdii():valuation.funds + watchlist.funds 全行 region='QDII'(置信度不动),估值行另标 active_qdii。
  // 读 isQdiiAlphaRisk(format.ts):active_qdii 时 confidence='low' 才升 alpha(v1.9.6 R3-#4:anomaly 已移除)。
  //   baseline 三只:270042(medium)/161725(high 默认)→ 普通 QDII;000001(confidence='low')→ alpha。
  // 读 FundCard.tsx 头部:跨境区域(QDII / US)→ span.tag.tag-qdii;alpha 额外加 tag-qdii-alpha + 「QDII ⚠」。
  // 普通 QDII 是品类归属；popover 的「主动QDII风险」只筛 alpha，不进入首页数据状态计数。
  // v1.9.40 UI-RESP:卡片视图收敛为桌面/平板专属(手机固定紧凑列表,无卡片入口),故本条守 desktop。
  //   手机 mrow 按 v1.9.4 M4 有意不给「普通 QDII」占位徽标(静态属性不是警示),不是同一断言目标 ——
  //   移动端行徽标口径由 rowStatus 单测 + funds-mobile.spec 守,不在这里镜像。
  test('allQdii:卡片每行都挂 QDII 徽标,低可信那只升 alpha,汇总 QDII 计数 3', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:卡片视图手机已不可达')
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: allQdii() })
    })
    await page.goto('/')
    await page.getByLabel('卡片视图').click()
    // ① 三张卡都渲染 + 每张都挂 .tag-qdii(全 QDII 不崩,徽标逐卡出)。
    await expect(page.locator('.fund-card')).toHaveCount(3)
    await expect(page.locator('.fund-card .tag-qdii')).toHaveCount(3)
    // ② 普通 QDII(广发纳指 medium):纯「QDII」文案,无 alpha 类。
    const plain = page.locator('.fund-card').filter({ hasText: '广发纳指' }).locator('.tag-qdii')
    await expect(plain).toHaveText('QDII')
    await expect(plain).not.toHaveClass(/tag-qdii-alpha/)
    // ③ 低可信 QDII(华夏成长 confidence='low')升 alpha:文案「QDII ⚠」+ tag-qdii-alpha 类。
    const alpha = page.locator('.fund-card').filter({ hasText: '华夏成长' }).locator('.tag-qdii')
    await expect(alpha).toHaveClass(/tag-qdii-alpha/)
    await expect(alpha).toContainText('⚠')
  })

  test('allQdii:主动风险筛选只保留 alpha，普通 QDII 徽标仍可见', async ({ page }, testInfo) => {
    // 三只均保留 QDII 归属，主动风险筛选仅命中 alpha 一只。
    desktopOnly(testInfo, 'desktop-only:筛选桌面验证一端即可')
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: allQdii() })
    })
    await page.goto('/')
    await page.getByLabel('卡片视图').click()
    // 普通 QDII 徽标保留品类归属；主动风险筛选只收 alpha 那只。
    await page.locator('.filter-btn').click()
    await page.locator('.fpchip').filter({ hasText: '主动QDII风险' }).click()
    await page.locator('.filter-btn').click()
    await expect(page.locator('.fund-card')).toHaveCount(1)
    await expect(page.locator('.fund-card')).toContainText('华夏成长')
    await expect(page.getByRole('button', { name: /筛选 · 主动QDII风险/ })).toBeVisible()
  })

  // —— #12 极端态 b:全官方待更新 —— 汇总「等待官方更新」态 ——
  //
  // 读 scenarios.allOfficialLag():全部持仓 official_daily_pnl_status='stale' +
  //   official_daily_pnl=null(清官方金额),estimated_daily_pnl 维持 baseline。
  // 等待官方更新和模型质量分开统计，首页明说两者有重叠。
  test('allOfficialLag:等待官方更新与筛选都是 3 只，其中 1 只低可信', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:收益明细弹层桌面态')
    // 161725 设为模型低可信(有估值源);000001 无估值源 → model_confidence=null,不算低可信。
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: allOfficialLag(withValuationException(undefined, { code: '161725' })) })
    })
    await page.goto('/')
    // ① 低可信持仓也在等待官方更新。
    const returnsDetails = await openReturnsDetails(page, testInfo)
    await returnsDetails.getByRole('button', { name: /数据说明/ }).click()
    const status = page.locator('.returns-data-status')
    await expect(status).toContainText('待更新3 · 其中低可信1')
    // ② 收益质量「等待官方更新」按原始维度筛选,3 只都在。
    await page.getByRole('dialog', { name: '收益明细' }).getByRole('button', { name: '关闭' }).click()
    await gotoTab(page, testInfo, '持仓')
    await page.locator('.filter-btn').click()
    await page.locator('.fpchip').filter({ hasText: '等待官方更新' }).click()
    await page.locator('.filter-btn').click()
    await expect(page.getByRole('button', { name: /收益质量 · 等待官方更新/ })).toBeVisible()
    await expect(page.locator('.toolbar-info b')).toHaveText('3')
  })

  // —— #12 极端态 c:空自选 + 空持仓 —— tab 空态不崩 ——
  //
  // 读 scenarios.emptyWatchlist():watchlist.funds=[](positions/valuation 保留)。
  // 读 FundsEmptyState.tsx:tab==='watch' 且无匹配 → EmptyState「暂无自选」(v1.12.40 起不带 hint)。
  //   注:三只 baseline 全持仓 → watch tab(排除 posMap)本就空,emptyWatchlist 再清自选元数据强化空态。
  // 读 FundsTabs.tsx:桌面「自选」vtab onClick setTab('watch');v1.9.40 UI-RESP 起手机同名
  //   系统 tab 只在底栏 —— 两端统一走 gotoTab。
  test('emptyWatchlist:切「自选」tab 出「暂无自选」空态不崩', async ({ page }, testInfo) => {
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: emptyWatchlist() })
    })
    await page.goto('/')
    // 桌面强制卡片视图:列表视图下桌面表格 + 移动 mrow 双渲染(FundsTable.tsx 两子组件都在 DOM,
    // 仅 CSS media 隐藏),后面 getByText 基金名会双命中歧义。手机本就单渲染(helper 内 no-op)。
    await useUnambiguousList(page, testInfo)
    await gotoTab(page, testInfo, '自选')
    // 空态:EmptyState「暂无自选」(FundsEmptyState.tsx tab==='watch' 分支)。
    await expect(page.getByText('暂无自选')).toBeVisible()
    // 仍能切「持仓」看到 3 只(空自选不影响持仓/估值渲染);断言限定在当前端可见的列表容器内。
    //   v1.8.3:「全部」已无导航 tab / 卡,持仓含全部持仓基金(3 只全持仓)。
    await gotoTab(page, testInfo, '持仓')
    await expect(fundListScope(page, testInfo).getByText('广发纳指')).toHaveCount(1)
  })

  // 缺首笔净值时，持仓表和估值表都可能是空的，仍需识别自选清单里的持仓标志。
  test('已有持仓但还没有净值：保留详情，不能重新录入或按空数据调整', async ({ page }, testInfo) => {
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: emptyPortfolio() })
    })
    await page.goto('/')
    await useUnambiguousList(page, testInfo)
    const list = fundListScope(page, testInfo)
    await expect(list.getByText('广发纳指')).toBeVisible()
    if (isMobileProject(testInfo)) {
      await list.locator('.mrow-name').filter({ hasText: '广发纳指' }).click()
    } else {
      await list.getByRole('button', { name: '广发纳指 详情' }).click()
    }
    await expect(page.getByRole('button', { name: '录入持仓' })).toHaveCount(0)
    await expect(page.getByText(/暂缺净值，卖出或调整/)).toBeVisible()
    const actions = page.locator('.drawer-actions')
    let mismatched = true
    await page.route('**/api/funds/270042', async route => {
      expect(route.request().method()).toBe('GET')
      const code = mismatched ? 'wrong' : '270042'
      await route.fulfill({ json: { fund: { code, shares: '100.25', total_cost: '200.50', nav: null } } })
    })
    await actions.getByRole('button', { name: '调整', exact: true }).click()
    await expect(page.getByText(/暂时无法核对持仓份额和成本/)).toBeVisible()
    await expect(page.getByLabel('持仓份额')).toHaveCount(0)
    mismatched = false
    await page.getByRole('button', { name: '重新核对' }).click()
    await expect(page.getByLabel('持仓份额')).toHaveValue('100.25')
    await expect(page.getByLabel('成本价(元/份)')).toHaveValue('2.0000')
    await page.keyboard.press('Escape')
    await actions.getByRole('button', { name: '卖出', exact: true }).click()
    await page.getByRole('button', { name: '1/2', exact: true }).click()
    await expect(page.getByLabel('卖出份额')).toHaveValue('50.12')
    await page.keyboard.press('Escape')
    await actions.getByRole('button', { name: '更多' }).click()
    await page.getByRole('menuitem', { name: '删除基金' }).click()
    await expect(page.getByRole('button', { name: '确认删除' })).toBeVisible()
    await page.getByRole('button', { name: '取消', exact: true }).click()
  })

  test('核对持仓入口也只按真实账面份额调整', async ({ page }) => {
    const payload = emptyPortfolio()
    Object.assign(payload.watchlist.funds[0], { cost_review: { deferred: [], late: ['2026-06-04'], revision: 'a'.repeat(64) } })
    const code = payload.watchlist.funds[0].code
    await page.route('**/api/dashboard', route => route.fulfill({ json: payload }))
    await page.route('**/api/funds/' + code, route => route.fulfill({ json: { fund: { code, shares: '30', total_cost: '45' } } }))
    await page.goto('/')
    await page.getByRole('button', { name: '核对持仓', exact: true }).click()
    await expect(page.getByLabel('持仓份额')).toHaveValue('30.00')
    await expect(page.getByLabel('成本价(元/份)')).toHaveValue('1.5000')
    await expect(page.getByRole('checkbox', { name: /已逐日核对/ })).not.toBeChecked()
  })

  // 三张表都空，没有任何持仓身份。
  // 读 FundsEmptyState.tsx:fundsLen===0 优先命中 → EmptyState「还没有基金」(估值+持仓双空,
  //   列表整体无基金,先于 tab 空态)。故空持仓 + 空估值的「持仓」tab 落「还没有基金」总空态。
  test('emptyPortfolio:持仓+估值全空 → 「还没有基金」总空态不崩', async ({ page }) => {
    await page.route('**/api/dashboard', async (route) => {
      await route.fulfill({ json: emptyPortfolio({ watchlistFunds: [] }) })
    })
    await page.goto('/')
    // fundsLen===0(valuation.funds 空 + 无持仓兜底行)→ 总空态「还没有基金」。
    await expect(page.getByText('还没有基金')).toBeVisible()
    // 空态有「添加基金」CTA(FundsEmptyState.tsx onAddFund 分支),证明渲染完整未崩。
    // 用 exact 名锁空态 CTA「+ 添加基金」,避开搜索栏常驻的「添加基金」按钮(否则 strict 双命中)。
    await expect(page.getByRole('button', { name: '+ 添加基金', exact: true })).toBeVisible()
  })
})

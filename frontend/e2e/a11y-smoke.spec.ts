import { expect, test, type Locator, type Page } from '@playwright/test'
import { mockApi } from './fixtures/funds'
import { desktopOnly } from './fixtures/project'

// v1.6.28 #10:表单 label↔input a11y 回归 —— 各 modal 里 `<label class="form-label">` 此前与
// input 仅为兄弟节点、未关联(全库 htmlFor 命中 0 处),读屏点 label 不聚焦输入框。修法:每个 modal
// 用 React useId() 取基,给每对 label/input 配 htmlFor/id。本 spec 反向守卫:
//   1) 配对断言 —— 打开 Buy/Sell/AddFund 三个主 modal,每个可见表单控件都能被 label[htmlFor] 命中
//      且 label 文本非空(等价于"有可访问名");
//   2) dup-id 防御 —— 打开 modal 后全页 [id] 必须唯一(守未来静态 id 误写 / useId 退化)。
//
// 桌面 desktop-chrome:Buy/Sell 走列表视图行菜单(.row-more → .rowpop);添加基金面板由搜索框回车
// (没有可选结果时)打开,预填关键字。
//
// v1.6.29:补 SetPositionModal / FundMetaModal 等(v1.6.28 已修它们的 htmlFor)。
// 触发链(均 desktop-chrome,依赖 .fund-row 行点击 / 搜索下拉,mobile 行为不同故 skip):
//   - SetPositionModal(标题「调整持仓 · …」):列表视图点 .fund-row → 详情抽屉 → .drawer-actions「调整」按钮。
//   - FundMetaModal(标题「编辑信息 · …」):同抽屉 →「更多 → 编辑基金」;打开时 GET /api/funds/{code} 回填,
//     本 spec 内 route 覆盖回一个带 dca 的 fund,让定投「频率」select.input 也进可见控件集一并守。
//   - 加入持仓(SetPositionModal create,标题「加入持仓 · …」):搜索框输入未跟踪的代码 → GET /api/fund-search
//     命中可添加项 → 点结果行「加持仓」按钮 → 持仓表单(持有金额 / 持有收益 / 首次买入日期受守)。
// 这三个入口的 mock 不在 fixtures/funds.ts(默认 mockApi 对 /api/fund-search、/api/funds/{code} GET 只回
// 空对象,不足以走到入口),故在各 test 内追加 page.route 覆盖 —— 后注册者优先,fulfill 即截断默认 catch-all。

test.describe('表单 label↔input a11y(v1.6.28 #10 回归)', () => {
  test.beforeEach(async ({ page }) => {
    await mockApi(page)
    await page.goto('/')
  })

  // 断言 modal 内每个真实表单控件(input.input / select.input / textarea.input)都有
  // 关联的非空 label:input 的 id 能在同 modal 内匹配到 label[for=id] 且 label 文本非空。
  // type=date 的原生控件 getByRole 不稳定,故统一用 id↔label[for] 这条更底层的链验证。
  async function assertLabeledControls(modal: Locator) {
    const controls = modal.locator('input.input, select.input, textarea.input')
    const n = await controls.count()
    expect(n, 'modal 内应至少有一个表单控件').toBeGreaterThan(0)
    for (let i = 0; i < n; i++) {
      const ctl = controls.nth(i)
      if (!(await ctl.isVisible())) continue
      const id = await ctl.getAttribute('id')
      expect(id, `第 ${i} 个表单控件缺 id,label 无法关联`).toBeTruthy()
      const label = modal.locator(`label[for="${id}"]`)
      await expect(label, `id=${id} 应有对应 label[for]`).toHaveCount(1)
      const text = (await label.textContent())?.trim() ?? ''
      expect(text.length, `label[for=${id}] 文本不应为空`).toBeGreaterThan(0)
    }
  }

  // dup-id 防御:整页 [id] 去重数 == 总数。useId 退化或未来误写静态 id 会触发重复。
  async function assertUniqueIds(page: Page) {
    const ids = await page.locator('[id]').evaluateAll((els) =>
      els.map((e) => e.id).filter((s) => s.length > 0),
    )
    const unique = new Set(ids)
    expect(unique.size, `页面存在重复 id:${ids.filter((v, i) => ids.indexOf(v) !== i).join(', ')}`).toBe(ids.length)
  }

  // 桌面列表视图行菜单 → 弹 .rowpop → 点菜单项,打开对应 modal。
  async function openRowMenu(page: Page) {
    await page.getByLabel('列表视图').click()
    const firstMore = page.locator('.row-more').first()
    await expect(firstMore).toBeVisible()
    await firstMore.click()
    await expect(page.locator('.rowpop')).toBeVisible()
  }

  // 桌面列表视图点首行 .fund-row → 打开右侧详情抽屉(role=dialog, aria-label「基金估值详情」)。
  // 抽屉底部 .drawer-actions 有 买入/卖出/调整/更多 四个主按钮 —— SetPositionModal(调整)、
  // FundMetaModal(更多 → 编辑基金)由此进。返回 drawer 的 .drawer-actions Locator 供点按钮。
  async function openDrawer(page: Page): Promise<Locator> {
    await page.getByLabel('列表视图').click()
    const firstRow = page.locator('.fund-row').first()
    await expect(firstRow).toBeVisible()
    // 点名称列单元格(非 .col-sel/.col-act,后两者 stopPropagation 不触发 onSelect);
    // 直接点 <tr> 中心有落到末列操作格的风险,显式点 .cell-name 更稳。
    await firstRow.locator('.cell-name').click()
    const drawer = page.locator('.drawer[role="dialog"]')
    await expect(drawer).toBeVisible()
    return drawer.locator('.drawer-actions')
  }

  test('买入 modal — 份额/净值/日期/费率 label 均关联输入框', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:行菜单走 .rowpop popover')
    await openRowMenu(page)
    await page.getByRole('button', { name: /^买入/ }).click()
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('买入')
    // 可访问名验证:份额 / 买入净值 两个 number 输入框能用 role+name 取到
    await expect(modal.getByRole('spinbutton', { name: '份额' })).toBeVisible()
    await expect(modal.getByRole('spinbutton', { name: '买入净值' })).toBeVisible()
    await assertLabeledControls(modal)
    await assertUniqueIds(page)
  })

  test('卖出 modal — 卖出份额/净值/日期/费率 label 均关联输入框', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:行菜单走 .rowpop popover')
    await openRowMenu(page)
    // mock 三只均 has_position:true → 卖出可点
    await page.getByRole('button', { name: /^卖出/ }).click()
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('卖出')
    await expect(modal.getByRole('spinbutton', { name: '卖出净值' })).toBeVisible()
    await assertLabeledControls(modal)
    await assertUniqueIds(page)
  })

  test('添加基金 modal — 搜索 / 按代码添加的代码与名称 label 均关联输入框', async ({ page }) => {
    // 默认 fund-search 回空结果:回车没有可选项 → 打开添加面板并预填代码(兜底区自动展开)。
    const search = page.getByRole('combobox')
    await search.click()
    await search.fill('519772')
    await search.press('Enter')
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('添加基金')
    // 文本框可访问名(代码 / 名称),证明 htmlFor 关联生效
    await expect(modal.getByRole('textbox', { name: '搜索基金' })).toBeVisible()
    await expect(modal.getByRole('textbox', { name: '代码' })).toBeVisible()
    await assertLabeledControls(modal)
    await assertUniqueIds(page)
  })

  test('调整持仓 modal — 份额/成本价/金额/收益/首次买入日 label 均关联输入框', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:抽屉走 .fund-row 行点击')
    const actions = await openDrawer(page)
    await actions.getByRole('button', { name: '调整' }).click()
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('调整持仓')
    await assertLabeledControls(modal)
    await assertUniqueIds(page)
    // 两种填法切换后,新出现的输入框同样有关联 label
    for (const mode of ['金额 + 收益', '份额 + 成本价']) {
      await modal.getByRole('button', { name: mode, exact: true }).click()
      await assertLabeledControls(modal)
    }
    // 首次买入日期调整时默认收起,展开后的日期框同样有关联 label
    await modal.getByRole('button', { name: '修改', exact: true }).click()
    await expect(modal.getByLabel('首次买入日期')).toBeVisible()
    await assertLabeledControls(modal)
    await assertUniqueIds(page)
  })

  test('编辑信息 modal — 标签/分组/定投(金额/频率/执行日) label 均关联输入框', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:抽屉走 .fund-row 行点击')
    // FundMetaModal 打开即 GET /api/funds/{code} 回填。默认 mockApi 对该 GET 只回 {}(destructure
    // fund=undefined → 读取报错 → 表单仍渲染但 dca 段隐藏)。这里覆盖回一个带 dca 的 fund,让定投
    // 「金额 / 频率(select) / 每月几号」三个控件也进可见集一并守(频率是本 spec 唯一的 select.input)。
    // 仅匹配裸路径 /api/funds/{code}(无后续段),不碰 /holdings、/nav-history 等子路径。
    await page.route(/\/api\/funds\/[^/]+$/, async (route) => {
      if (route.request().method() !== 'GET') { await route.fulfill({ json: {} }); return }
      await route.fulfill({
        json: { fund: { user_tags: ['核心'], group: '核心仓', dca: { amount: 500, freq: 'monthly', day: 5 }, dca_last: '2026-05-20' } },
      })
    })
    const actions = await openDrawer(page)
    await actions.getByRole('button', { name: '更多' }).click()
    await actions.getByRole('menuitem', { name: '编辑基金' }).click()
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('编辑信息')
    // 等回填完成(loading→false):定投「频率」select 出现,证明 dca 段已渲染。
    // v1.8.12 #11:modal 新增「市场归属」select 后 select.input 不再唯一,按 label 定位。
    await expect(modal.getByLabel('频率')).toBeVisible()
    await assertLabeledControls(modal)
    await assertUniqueIds(page)
  })

  test('加入持仓 modal — 持有金额 / 持有收益 / 首次买入日期 label 均关联输入框', async ({ page }, testInfo) => {
    desktopOnly(testInfo, 'desktop-only:搜索下拉走 .searchadd-dd')
    // 搜索框输入会 debounce 触发 GET /api/fund-search;命中且未在关注列表(status===null)的项才进
    // 「可添加」区。覆盖回一个 watchlist(270042/161725/000001)之外的代码,确保它可添加。
    await page.route(/\/api\/fund-search/, async (route) => {
      await route.fulfill({ json: { keyword: '519772', results: [{ code: '519772', name: '交银新成长', category: '混合型' }] } })
    })
    const search = page.getByRole('combobox')
    await search.click()
    await search.fill('519772')
    const addHold = page.locator('.searchadd-dd').getByRole('button', { name: '加持仓 交银新成长' })
    await expect(addHold).toBeVisible()
    await addHold.click()
    const modal = page.locator('.modal')
    await expect(modal.locator('.modal-title')).toContainText('加入持仓')
    await assertLabeledControls(modal)
    await assertUniqueIds(page)
  })
})

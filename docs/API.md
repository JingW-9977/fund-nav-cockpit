# HTTP 接口

业务请求使用登录会话，写请求还需通过 CSRF 校验。字段定义见相应路由和 web/schemas.py。

已登录的写请求（含退出登录、恢复备份）、CSV 导出和备份下载还需发送 `X-FC-Account`。
值为页面初始确认的登录用户名（UTF-8 百分号编码）。只读用户传登录名，不传数据属主。
缺失、重复或与当前会话不符返回 409，不执行操作。收到不同的响应账户时重新载入页面，不自动重放写入。

- `GET /`
- `GET /api/audit/log`
- `POST /api/auth/change-password`
- `GET /api/auth/sessions`
- `POST /api/auth/sessions/revoke`
- `POST /api/auth/sessions/revoke-others`
- `GET /api/auth/status`
- `GET /api/backup/download`
- `POST /api/backup/upload`
- `GET /api/calendar/find-workday`
- `GET /api/dashboard`
- `GET /api/error-history`
- `GET /api/export/funds.csv`
- `GET /api/export/portfolio-history.csv` 的「收益率对应成本」只含能计算持有收益的持仓。历史未记录时留空，不能用整笔持仓成本替代。
- `GET /api/export/positions.csv`
- `GET /api/export/transactions.csv`
- `GET /api/fund-search` 可按代码、名称或「香港互认基金」搜人民币互认份额。互认目录关键词及 `968` 代码前缀支持从零开始的 `offset`，每次 `limit` 为 1 至 20，`total` 是匹配总数。添加时按目录核对币种和份额身份，手填名称不能覆盖目录。搜索结果带 `share_class`：`hk_code` 香港编号、`currency`、`hedge`（`hedged` / `unhedged` / `unknown`）和 `payout`（`distribution` / `accumulation` / `unknown`），只按目录名称里的明确字样判断，没写明的是 `unknown`。支持自选、录入和调整持仓；买卖、自动结算和定投暂未接入。
- `PUT /api/funds/{code}` 的 `anchor` 对互认份额同样是管理员专用的系统级设置：互认份额不按名称、注册地或 F10 推断参照指数，只认登记值。参照指数是美股、港股这类外币口径时，对冲份额估值不叠加汇率、非对冲份额叠加；目录名称没写明对冲方式的须同时传 `anchor_fx_hedge`（`hedged` / `unhedged`），否则返回 400。传空串撤销登记，之后只显示官方净值。
- `GET /api/funds`
- `POST /api/funds`
- `POST /api/funds/batch-delete`
- `POST /api/funds/batch-update`

  批量删除和批量移动均需提交 `expected_revision`，取自选择基金时的 `GET /api/dashboard` 响应 `funds_revision`。缺失或版本已变返回 409，整批不写入，刷新后重新核对。

- `POST /api/funds/reorder`
- `DELETE /api/funds/{code}`
- `GET /api/funds/{code}`
- `PUT /api/funds/{code}` 修改定投时要附原计划 `expected_dca`，原来无计划传 `{}`，明确关闭传 `dca: {}`。清空持仓时 `expected` 要带原始 `shares`、`total_cost`、`cash_dividend` 和 `cash_dividend_date`，未填写分红的两项传 `null`。有待核对定投时还要提交已确认的 `cost_review_revision`。缺少依据或原值已变返回 409。
- `POST /api/funds/{code}/buy`
- `GET /api/funds/{code}/buy-fee`
- `POST /api/funds/{code}/dca-records/check`
- `POST /api/funds/{code}/dca-records/void`
- `GET /api/funds/{code}/history` 可重试的手工失败申购带 `retry_id`，只对应本次读取的那一笔。
- `POST /api/funds/{code}/failed-buys/retry` 只接收 `retry_id`。确认已扣款且没有另行补录后，将原单放回待结算队列，不下单、不立即增加份额。定投预判、损坏或已变更的记录不能重试。重复操作返回 409，刷新后核对。
- `GET /api/funds/{code}/holdings`
- `GET /api/funds/{code}/nav-history` 人民币互认份额返回 `nav_only=true`，`nav_list` 每点仅有 `date` 和 `nav`，`summary` 与 `benchmark` 为空。仅在实收现金分红截至日与官净日一致时计算持有收益，未核对时 `pnl_method=unavailable`。已除息但未收到款项时，等到账再确认，提前确认会少计尚未收到的分红。
  - 互认份额的官方记录有两种形态。完整记录与普通基金同形：`actual` 带 `rate`（含息涨幅，除息日把当日每份分红加回）、`base_nav`、`base_date`，累计净值 `ljjz` 恒为空，没有 `nav_only`。含息涨幅只在主源分红表与副源累计净值都说得通时给出；最新一天有没有分红还没核实时，`actual` 只有 `date` 和 `nav`，没有 `rate` 与 `base_nav`，另带 `rate_pending` 说明原因（`dividend` 两处来源在分红上对不上，`coverage` 核对材料还没取全，`boundary` 只是被取数窗口的边界挡住），这一天不入账、不出官方日收益，核实后补上。最新一天已核实时 `actual.dividend` 是这一天每份现金分红的字符串，没有分红为 `"0"`；官方单份日收益按「净值 − 前值 + 每份分红」计算，不从涨幅反推。只有一个净值日或完整记录取不到时仍是 `actual.nav_only=true`，只有单价。
  - 估值行、持仓行、基金行和自选清单行对互认份额带两个标记（普通基金没有）：`nav_only` 为真表示此刻只有单位净值、没有官方涨跌幅；`daily_ready` 为真表示参与今日预估与入账汇总，条件是有完整官方记录且已登记核实过的参照指数。`daily_ready` 为假的份额有官方涨跌幅时照常展示在涨跌幅列，但不出盘中估值。这些行另带 `official_pending`（`"dividend"` / `"coverage"` / `null`）：最新净值日的官方涨跌幅为什么还空着，`dividend` 是两处来源在分红上对不上，`coverage` 是净值已出、核对材料还没取全（窗口边界同样归这里）；涨跌幅已核实或只有单位净值时为 `null`。页面据此分别显示「分红待核」「证据不足」，与参照指数没核实的「参照指数待核」分开。`official_pending` 说的只是最新净值日的官方涨跌幅：已登记参照指数的份额在待核期间，估值行的 `est_rate` / `est_source` / `effective_date` 照常给出之后那一场已收盘或在途的估值；没有可展示的估值时 `est_rate` 才为 `null`。
  - 估值行的 `active_qdii` 对在用参照指数估值（`daily_ready` 为真）的主动管理型互认份额也为真：它和主动 QDII 一样用一个外盘指数近似估值。只有单位净值、或参照指数没核实不出估值的份额为假。持仓收益的可信度说明对这类份额写「指数近似估值风险」，不借用 QDII 的说法。
  - `GET /api/error-history` 里互认份额的展示误差按学习样本里现行的官方涨跌幅读出：某天的含息涨幅后来被分红证据更正时按更正后的值重算，存疑未决的那一天不计。
  - 市值和总成本包含有核验净值的互认持仓。仅已核对分红的份额计入持有收益及对应成本。`daily_ready` 为真的互认份额与普通基金同一口径参与今日预估、收盘锁定、待披露、官方确认和按披露日入账；其余互认份额不计入这些金额、只数和缺数统计，行级 `data_status` 及估算和官方日收益状态为 `not_applicable`，无 `preview_kind`。更新节奏学习暂未接入互认份额，入账日预览里按学习中处理。今日各收益率和分组贡献率的分母 `daily_cost` 是参与今日计算的持仓成本合计，为零时百分比为空。
  - 收益曲线与日历不使用单价推算复权收益。互认份额不进入敞口、覆盖率、缺失名单或固化完整性判断。曲线按范围、日历按账户在结果中返回 `nav_only_excluded_count`。已固化的历史不回写。
  - 目录失效时仅可回读同份额已核实的历史，标记 `history_refresh_failed=true`。历史末日回退或新旧历史没有交集时拒绝替换。上游窗口缩短时保留窗口以前的历史，窗口内部撤日需间隔至少 60 秒的两次完整响应一致才接受。请求中的官净版本只用于本次匹配，未匹配的响应不能用于金额折算，其他请求仍可使用经来源校验的完整历史。
  净值主源为天天基金香港专区，新浪可用时核对最新同日单价。目录和各份额的完整历史保存在 `data/hk_mutual/`，加锁原子更新。刷新失败保留旧快照，历史图用 `history_refresh_failed` 标记。
- `POST /api/funds/{code}/sell`
- `POST /api/login`
- `POST /api/logout`
- `GET /api/portfolio`
- `GET /api/portfolio/earnings/monthly`
- `GET /api/portfolio/history` 历史残缺点沿用当前持仓反推口径。互认份额按现有份额与已核实的历史单价补市值、资产成本、市场分桶和持仓只数，不参与回算的 `pnl_rate` 和 `holding_pnl_cost`。只有互认持仓时回算收益率为空。缺少可靠单价时保留残缺标记，不降低应覆盖只数。
- `GET /api/portfolio/returns`
- `GET /api/portfolio/returns/bootstrap`
- `GET /api/portfolio/returns/cache-token`
- `GET /api/valuation`
- `GET /apple-touch-icon-precomposed.png`
- `GET /apple-touch-icon.png`
- `GET /favicon.ico`
- `GET /healthz`
- `GET /icon-192.png`
- `GET /icon-512.png`
- `GET /icon-maskable.svg`
- `GET /icon.svg`
- `GET /internal/refresh`
- `GET /login`
- `POST /login`
- `GET /manifest.webmanifest`
- `GET /readyz`
- `GET /sw.js`
- `GET /{full_path:path}`

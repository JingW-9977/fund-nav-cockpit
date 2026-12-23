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
- `GET /api/dashboard` 的 `portfolio` 与下文 `GET /api/portfolio` 采用同一持有收益契约。
- `GET /api/error-history`
- `GET /api/export/funds.csv` 与 `positions.csv` 单列「互认定投待核扣款笔数」，未核对的计划不计入申购在途。零份额的待核计划看 `funds.csv`。
- `GET /api/export/portfolio-history.csv` 的「收益率对应成本」只含能计算持有收益的持仓。历史未记录时留空，不能用整笔持仓成本替代。
- `GET /api/export/positions.csv` 互认估值沿用页面相同场次的涨跌幅，休市回显行的“今日真实”为否，无法计算的持有收益率留空。
- `GET /api/export/transactions.csv` 只列已入账流水。互认成交净值保留原精度，「申购金额」取实际记录的 `amount`。「原定日期」取互认更正记录的 `mutual_original_date` 或普通基金顺延记录的 `applied_date`，缺失或无法解析时留空。
- `GET /api/fund-search` 可按代码、名称或「香港互认基金」搜人民币互认份额。互认目录关键词及 `968` 代码前缀支持从零开始的 `offset`，每次 `limit` 为 1 至 20，`total` 是匹配总数。添加时按目录核对币种和份额身份，手填名称不能覆盖目录。搜索结果带 `share_class`：`hk_code` 香港编号、`currency`、`hedge`（`hedged` / `unhedged` / `unknown`）和 `payout`（`distribution` / `accumulation` / `unknown`），只按目录名称里的明确字样判断，没写明的是 `unknown`。支持自选、调整持仓、按渠道回单记买卖与定投核对。估值行和自选行的 `mutual_profile` 只投影核过的香港编号、币种、目录类别和实际生效的 `anchor`、`fx_hedged`、`family`。资料缺失时不从同名基金推断。
- `PUT /api/funds/{code}` 的 `anchor` 对互认份额同样是管理员专用的系统级设置：互认份额不按名称、注册地或 F10 推断参照指数，只认登记值。参照指数是美股、港股这类外币口径时，对冲份额估值不叠加汇率、非对冲份额叠加；目录名称没写明对冲方式的须同时传 `anchor_fx_hedge`（`hedged` / `unhedged`），否则返回 400。传空串撤销登记，之后只显示官方净值。境内人民币参照或 `mutual_mean`（最近五期已核实含息涨跌的均值）无需对冲选项。两者只接受带共同开市日标记的新登记。可通过 `anchor_family` 指定核实过的跟踪型 `tracking`、组合型 `combination` 或固收型 `fixed_income`，类别不明时不晋升模型。重复登记未传 `anchor_family` 时保留与新估值方法兼容的原类别，显式传 `null` 清空。管理员仍在页面逐只登记，全账户共用。
  - `GET /api/funds/{code}` 的 `fund.mutual_benchmark` 是独立的业绩比较基准登记，含 `hk_code`、`price_anchor`、`total_code`、`effective_from`、`revision`。初始各字段为空串，读坏返回 `null`，禁止据此覆盖。
  - 管理员核对产品文件后，单独提交 `mutual_benchmark` 对象。包含价格指数代码 `price_anchor`、对应中证全收益指数 `total_code`、生效日 `effective_from`、旧版本 `expected` 和布尔值 `confirmed=true`。撤销时前三项均给空串。衍生关系由服务端复核，版本冲突不写。记录在 `data/hk_mutual/<code>.benchmark.json`，撤销也保留版本。
  - `GET /api/funds/{code}/holdings` 对互认份额取月度报告，按香港编号和报告期核对名称及权重。只有名称时 `code` 为空，不按同名证券推算涨跌。缺少报告期或份额冲突按不可用处理。
  - `GET /api/calendar/find-workday` 带 `mutual=true` 时，只使用内地与香港共同交易日。任一日历无法核实时返回 400，不降级到 `fallback=true`。买卖接口仍只记录事实。互认申购填写渠道成交日和 `fee_rate`，赎回填写 `redeem_fee_rate` 或 `mutual_fee_schedule`，两者互斥。费率使用小数，免费明确给 0。阶梯含 `confirm_days` 和按 `start_days` 递增、带 `rate` 的 `tiers`，按确认日与先进先出拆批，渠道阶梯费率的 `fee_basis` 为 `channel_schedule_fifo`。缺少对应净值不借相邻日结算。
  - 互认定投填写 `dca.fee_rate`，服务端绑定该份额的 `mutual_hk`。计划到期先待核扣款，单期核对仍用 `dca-records/check`，实际未扣可用 `dca-records/void`。待核笔数大于零时才返回 `mutual_unchecked_count`，不算已扣在途。旧计划或旧在途缺身份、费率等依据时保留待核，不自动重放，也不阻塞日历固化。已具备结算依据但缺成交日净值的申购仍等核对。
- `GET /api/funds`
  - `funds[]`、单只基金详情的 `fund` 和组合的 `positions[]` 使用相同的持有收益字段。`holding_pnl_amount` 单位为元，有值时是固定两位小数的字符串。零收益为 `"0.00"`，无法计算时为 `null`。不能用兼容字段 `pnl_rate` 的零值替代缺失金额。
  - `pnl_method` 为 `dividend_adjusted` 或 `recorded_dividend` 时还返回 `holding_pnl_cash_adjustment`，即本次计入收益的未舍入分红修正额（元，十进制字符串）。调整持仓时可用于试算，展示收益时无需再加一次。
- `POST /api/funds`
- `POST /api/funds/batch-delete`
- `POST /api/funds/batch-update`

  批量删除和批量移动均需提交 `expected_revision`，取自选择基金时的 `GET /api/dashboard` 响应 `funds_revision`。缺失或版本已变返回 409，整批不写入，刷新后重新核对。

- `POST /api/funds/reorder`
- `DELETE /api/funds/{code}`
- `GET /api/funds/{code}`
- `PUT /api/funds/{code}` 修改定投时要附原计划 `expected_dca`，原来无计划传 `{}`，明确关闭传 `dca: {}`。清空持仓时 `expected` 要带原始 `shares`、`total_cost`、`cash_dividend` 和 `cash_dividend_date`，未填写分红的两项传 `null`。有待核对定投时还要提交已确认的 `cost_review_revision`。缺少依据或原值已变返回 409。
- `POST /api/funds/{code}/buy`
- `GET /api/funds/{code}/buy-fee` 互认份额只参考同一香港编号的上次有效买入，返回 `basis=previous_trade` 和当时的 `fee_rate`。没有记录时为 `basis=channel`、`fee_rate=null`。两种情况下 `source_rate`、`discount` 都为 `null`。
- `POST /api/funds/{code}/dca-records/check`
- `POST /api/funds/{code}/dca-records/void`
- `GET /api/funds/{code}/history` 可重试的手工失败申购带 `retry_id`，只对应本次读取的那一笔。
  - 互认成交日在完整历史首末两日之间、缺少该日净值，且历史末日与本轮官方净值日期和单价都吻合时，转为待人工核对。取数失败、历史不新鲜或成交日超出覆盖范围时保留在途。
  - 可更正记录带 `correction_id`、`correction_min_date`、`correction_max_date` 和 `correction_ref`。资金版本改变后，旧提交凭证失效。仅在新旧记录里同一 `correction_ref` 都唯一时，才可由用户重新核对后沿用草稿。该字段不能替代提交凭证。
  - 未成交手工记录可撤销时带 `void_id` 和 `void_mode`，需要先调整持仓时可能带 `void_blocked_reason`。定投核对与撤销沿用定投接口。
- `POST /api/funds/{code}/mutual-pending/correct` 按回单更正互认手工在途、已核对扣款的定投在途或已归档的缺日记录。提交 `correction_id` 和 `date`。卖出同时传实际赎回费率 `redeem_fee_rate`，以小数表示，范围为 0 ≤ 费率 < 1。买入不传赎回费率。
  - 成交日须在最初原定成交日前后 14 个自然日内，最晚到北京时间今天。只接受内地和香港共同开市、同份额已有确切官净的日期。再次更正仍以最初日期为准。
  - 成交日不能早于建仓日。申购不得早于已分摊成本的卖出。赎回不得早于已计入该笔卖出成本的买入。若改到后记买入之后，标记相关卖出收益待核。
  - 非互认份额、无法核实人民币份额身份、非共同开市日、超过更正窗口、缺失卖出费率或买入携带卖出费率返回 400。日期格式错误、早于 2000 年或晚于今天、费率越界、凭证格式错误或出现额外字段返回 422。原单变化、持仓成本顺序冲突、同份额净值未核实或重复提交返回 409。
  - 成功返回 `ok`、`original_date`（此次操作前日期）、`date`、`message`。原单等待结算，不重复扣份额或成本。流水的 `mutual_original_date` 保留最初日期。定投核对、撤销和去重按原定扣款日，结算和成本计算按回单成交日。
- `POST /api/funds/{code}/mutual-pending/void` 仅在渠道确认未成交时移除手工在途或失败记录。提交 `void_id` 与原样取自 `void_mode` 的 `mode`，不接受客户端提供的金额或份额。成功返回 `ok`、`date`、`type`、`mode`、`message`。版本、原单或处理方式不符返回 409，字段校验失败返回 422。
  - `remove` 撤销未成交的申购，不增减持仓。`restore` 仅在记录保留扣减前原值、扣减后状态和成本顺序仍吻合时，恢复卖出前的份额、成本和实收分红。
  - 带幂等键的新互认手工买卖重试时逐笔核对原单。原单已撤销，即使有同日同金额的新单，重试旧请求也返回 409。旧在途没有可核实的逐笔编号时，重试先返回 409，避免重复记账。
  - `confirm_holding` 用于无法安全自动恢复的卖出。先在调整持仓中按渠道核对或修正，再确认 `void_holding` 中的份额、总成本、实收分红和截至日。该操作只移除原单，不再加回份额或金额。
- `POST /api/funds/{code}/failed-buys/retry` 只接收 `retry_id`。确认已扣款且没有另行补录后，将原单放回待结算队列，不下单、不立即增加份额。定投预判、损坏或已变更的记录不能重试。重复操作返回 409，刷新后核对。
- `GET /api/funds/{code}/holdings`
- `GET /api/funds/{code}/nav-history` 互认人民币份额支持 `days=30/90/180/365/1095/0`，依次对应近 1、3、6 个月、近 1、3 年和成立来，默认近 3 个月。以最新净值日按自然月回推，取不晚于目标日的最近一笔作为起点。历史较短时从首笔起算，`date_range` 与 `count` 给出实际范围及记录数。
  - `nav_list` 保留整个窗口的日期和单位净值。无法形成任何连续含息收益段时 `nav_only=true`，仅提供单价。能形成收益段时，`raw_nav_list` 保留全窗口单价和可核日收益，`nav_list` 另带每段的起点 `segment_start` 和相对该起点的含分红收益率 `return_pct`。待核日不与前段相连，可作为下一段基数，孤立点的收益率为 `null`。`unverified_count` 统计窗口首点之后缺少日收益依据的净值日。`target_date` 为目标日，成立来为 `null`。新增持仓折算使用原始单价末点。
  - 仅有单价、历史不足或收益不连续时，`period_complete=false`，`summary` 与 `benchmark` 均为 `null`。完整区间的正式业绩基准须在基金起点当天或之前生效。`benchmark.total_return=true` 时才有 `summary.excess_return_pp`。未登记正式基准时可显示原币价格参照，`benchmark.kind=price_reference`、`total_return=false`，只给 `reference_difference_pp`。两类指数都须与基金起止日期完全一致，端点缺失或日期重复时隐藏指数和比较指标，保留基金全段。失核和撤销估值参照均不能生成正式基准。
  - `pending_batches` 是受本轮取数额度或时限影响、留待后续核对的月份和年报总数，其中 `pending_months` 是待补月份数。月份减少时即使新增年报使总数上升，仍可继续补证。两者均为零只说明没有排队的分片，证据是否完整以 `period_complete` 为准。
  - 持仓的 `mutual_cash` 区分资料不足、待核到账、已确认和连续核实无新增分红。剩余批次对应的公告合计 `gross` 和实收减公告的差额 `difference` 只供对账。公告发放日不能代替渠道到账，税后实收以账户核对的累计值为准。核实无新增分红可以自动续算，原手填截至日不变。未核实则 `pnl_method=unavailable`。只核对分红可单独提交 `cash_dividend` 与原持仓 `expected`，不改投入、份额和建仓日。实收合计不变时，页面需明确勾选才会推进核对日。
  - 互认份额的官方记录有两种形态。完整记录与普通基金同形：`actual` 带 `rate`（含息涨幅，除息日把当日每份分红加回）、`base_nav`、`base_date`，累计净值 `ljjz` 恒为空，没有 `nav_only`。含息涨幅只在主源分红表与副源累计净值都说得通时给出；最新一天有没有分红还没核实时，`actual` 只有 `date` 和 `nav`，没有 `rate` 与 `base_nav`，另带 `rate_pending` 说明原因（`dividend` 两处来源在分红上对不上，`coverage` 核对材料还没取全，`boundary` 只是被取数窗口的边界挡住），这一天不入账、不出官方日收益，核实后补上。最新一天已核实时 `actual.dividend` 是这一天每份现金分红的字符串，没有分红为 `"0"`；官方单份日收益按「净值 − 前值 + 每份分红」计算，不从涨幅反推。只有一个净值日或完整记录取不到时仍是 `actual.nav_only=true`，只有单价。
  - 估值行、持仓行、基金行和自选清单行对互认份额带两个标记（普通基金没有）：`nav_only` 为真表示此刻只有单位净值、没有官方涨跌幅；`daily_ready` 为真表示参与今日预估与入账汇总，条件是有完整官方记录且已登记核实过的参照指数。`daily_ready` 为假的份额有官方涨跌幅时照常展示在涨跌幅列，但不出盘中估值。这些行另带 `official_pending`（`"dividend"` / `"coverage"` / `null`）：最新净值日的官方涨跌幅为什么还空着，`dividend` 是两处来源在分红上对不上，`coverage` 是净值已出、核对材料还没取全（窗口边界同样归这里）；涨跌幅已核实或只有单位净值时为 `null`。页面据此分别显示「分红待核」「证据不足」，与参照指数没核实的「参照指数待核」分开。`official_pending` 说的只是最新净值日的官方涨跌幅：已登记参照指数的份额在待核期间，估值行的 `est_rate` / `est_source` / `effective_date` 照常给出之后那一场已收盘或在途的估值；没有可展示的估值时 `est_rate` 才为 `null`。
  - 白天估值跨日后，尚无新估值和对应官净时，可回显上个共同开市日已存的收盘估值或均值。`effective_date` 保留对应日期，`is_today_real=false`，不计入当天收益。缺少直接前值时不推算 `est_nav`。
  - 估值行的 `active_qdii` 对在用参照指数估值（`daily_ready` 为真）的主动管理型互认份额也为真：它和主动 QDII 一样用一个外盘指数近似估值。只有单位净值、或参照指数没核实不出估值的份额为假。持仓收益的可信度说明对这类份额写「指数近似估值风险」，不借用 QDII 的说法。
  - `GET /api/error-history` 里互认份额的展示误差按学习样本里现行的官方涨跌幅读出：某天的含息涨幅后来被分红证据更正时按更正后的值重算，存疑未决的那一天不计。
  - 市值和总成本包含有核验净值的互认持仓。仅已核对分红的份额计入持有收益及对应成本。`daily_ready` 为真的互认份额与普通基金同一口径参与今日预估、收盘锁定、待披露、官方确认和按披露日入账；其余互认份额不计入这些金额、只数和缺数统计，行级 `data_status` 及估算和官方日收益状态为 `not_applicable`，无 `preview_kind`。披露节奏按共同开市日学习，排除更正、冲销和跨日补记。不确定时保持缺数，目标净值日仍待核时预览可给 `reason=official_pending`。若当日单价已发布但含息涨幅待核，持仓和已卖出部分都不沿用同日盘中预估。后续净值日的估值按各自条件独立判断。今日各收益率和分组贡献率的分母 `daily_cost` 是参与今日计算的持仓成本合计，为零时百分比为空。
  - 收益曲线与日历按份额、交易和已核含息历史纳入互认基金。单价不足以证明总收益时记缺口，覆盖率与固化完整性均考虑这部分。互认含息走势跨段时，缺口当天不计该份额贡献，分母仍含其期初市值，按覆盖率标记部分或缺数，后续从可核实区间续算。低于部分披露门槛时，当天收益与当天累计均留空。`quality.mutual_gap_dates`、`quality.mutual_gap_codes` 分别列出缺口日期与受影响份额，`degraded_reasons` 保留已有的现金流净值缺失原因。`range.period_complete` 只说明起点是否覆盖。旧字段 `nav_only_excluded_count` 保留为 0。已固化历史不回写。
  - 目录失效时仅可回读同份额已核实的历史，标记 `history_refresh_failed=true`。历史末日回退或新旧历史没有交集时拒绝替换。上游窗口缩短时保留窗口以前的历史，窗口内部撤日需间隔至少 60 秒的两次完整响应一致才接受。请求中的官净版本只用于本次匹配，未匹配的响应不能用于金额折算，其他请求仍可使用经来源校验的完整历史。
  净值主源为天天基金香港专区，新浪可用时核对最新同日单价。目录和各份额的完整历史保存在 `data/hk_mutual/`，加锁原子更新。刷新失败保留旧快照，历史图用 `history_refresh_failed` 标记。
- `POST /api/funds/{code}/sell` 净值留空时按待结算处理，成交日可为过去、今天或下一交易日。`cutoff_mode` 只随系统算出的成交日提交，手动改过日期时不传。返回的 `fee_note` 说明赎回费率的非精确依据，买入批次对不上当前份额时注明「赎回费为近似估算」，不阻断记账。
- `POST /api/login`
- `POST /api/logout`
- `GET /api/portfolio`
  - `positions[].holding_pnl_amount` 按[持有收益规则](LOGIC.md#持有收益)逐只舍入到分。今日清仓的虚拟行返回 `null`。
  - `summary.holding_pnl_amount` 为可确认持仓的逐行金额之和，格式与明细相同。没有可确认持仓时返回 `null`，盈亏相抵时返回 `"0.00"`。`holding_pnl_count` 与 `holding_pnl_cost` 分别为同一批持仓的只数和总成本。`total_rate` 按原收益率和成本加权，不能用它反推新接口的金额。
  - 仅旧响应缺少金额字段时，前端才按收益率与对应成本估算。组合优先取 `holding_pnl_cost`，旧响应连该字段也缺少时才取 `total_cost`。
  - `holding_days` 是本轮持仓的自然日天数，买入当天为 0，全部卖出后重新买入从重买日算，当前没有份额时为 `null`。同一天先加仓再卖出一部分不算全部卖出。`holding_days_approx` 为真表示流水与份额没能完全对上，或旧流水分不清同一天的买卖先后，天数按现有记录估算。`redeem_fee_approx` 为真表示不填费率时赎回费只能近似估算。这几个字段只用于展示，不参与计费和收益。
  - 目标净值日对应的场次全部由交易日历证实休市时，已核实只跟踪单一美股市场的基金预估为 0，`preview_kind=closed`，入账日预览为 `reason=market_closed`。其余基金保持缺失或待确认。港股开市但指数行情停在更早的日期时按缺失处理，只保留带当天收盘报价的锁定值；某只基金这一轮没算出估值时，按它跟踪的指数同样判断。
  - 当天清仓的行 `preview_kind` 固定为 `cleared`，金额取自哪一档见 `preview_source`。选中的净值日早于今天时，金额按那一天的适用份额计算。
- `GET /api/portfolio/earnings/monthly`
- `GET /api/portfolio/history` 历史残缺点沿用当前持仓反推口径。互认份额按当日可还原份额与已核实历史单价补市值、资产成本、市场分桶和持仓只数。仅在成本、现金流和分红依据可核对时，纳入回算收益率与对应成本。缺少可靠单价时保留残缺标记，不降低应覆盖只数。
- `GET /api/portfolio/returns` `preview` 只计目标净值日在请求区间内的预估。起点以前那份官方净值只作计算起点，它当天的收益不计入本区间，也不算缺失。目标净值日确定休市的持仓按 0 处理，不计入 `contribution_count`，也不算缺失。
- `GET /api/portfolio/returns/bootstrap`
- `GET /api/portfolio/returns/cache-token`
- `GET /api/valuation` `market_times` 按交易日历给出各市场状态，含全日休市和提前收盘。`quote_stale=true` 表示当天正常开市、但指数行情仍停在更早的日期。港股另带 `quote_dates`，列出各指数这一轮取到的行情日，没取到的不列。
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

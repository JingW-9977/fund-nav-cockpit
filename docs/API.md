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
- `GET /api/fund-search` 可按代码、名称或「香港互认基金」搜人民币互认份额。添加时按目录核对币种和份额身份，手填名称不能覆盖目录。仅支持自选、录入和调整持仓，买卖、自动结算、定投和跟踪基准暂未接入。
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
- `GET /api/funds/{code}/nav-history` 人民币互认份额返回 `nav_only=true`，`nav_list` 每点仅有 `date` 和 `nav`，`summary` 与 `benchmark` 为空。估值行的 `actual.nav_only` 同步标识，估值与日收益为空。仅在实收现金分红截至日与官净日一致时计算持有收益，未核对时 `pnl_method=unavailable`。
  净值主源为天天基金香港专区，新浪可用时核对最新同日单价。目录和各份额的完整历史保存在 `data/hk_mutual/`，加锁原子更新。刷新失败保留旧快照，历史图用 `history_refresh_failed` 标记。
- `POST /api/funds/{code}/sell`
- `POST /api/login`
- `POST /api/logout`
- `GET /api/portfolio`
- `GET /api/portfolio/earnings/monthly`
- `GET /api/portfolio/history`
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

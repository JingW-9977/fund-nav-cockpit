"""在途(pending)买卖的**权威投影与金额原语**(v1.9.44 第三批)。

本模块只 import `core.*`(sanitizer / money / timeutil),不 import `web.*`,
依赖方向仍是单向的 `web → core`。

## 为什么要有这一层

在途买卖的口径此前散在三处,每处各写一份:

    web/fund_ops.py                    `_compute_pending_market` / `_compute_pending_count`
                                       `_compute_pending_buy_market` / `_compute_pending_buy_count`
    web/services/fund_service.py       `get_fund_history_payload` 里的 `pending_meta`
                                       (stage / 下一步动作 / order_date 推断)
    web/services/snapshot_service.py   `_iter_pending_sells` / `_iter_pending_buys`
                                       (active + failed 混流,消费方用 `id()` 反推来源)

为避免同一个「在途」再长出第四份语义,把**队列归属**、**金额算式**与**阶段文案**收口到
本模块。当前复用方是 `web/fund_ops.py` 与 `web/services/fund_service.py`,各取所需;
`web/services/snapshot_service.py` 仍保留自己的 `_iter_pending_*` 迭代器,尚未 import 本模块。

## 四条互斥的队列(口径**不许**再各写一份)

    active sell   `pending_sells` 里的 dict 条目 **+** legacy 单值 `pending_sell`(若为 dict)
    failed sell   `failed_pending`(结算重试超限归档;份额已扣,不会写入 funds.json 的
                  已结算 history,但单基金 history API 投影会返回 failed pending 行)
    active buy    `pending_buys`
    failed buy    `failed_pending_buys`

★ **买卖两组是平行集合,不是子集关系** —— 一只基金可以同时有 active sell 与 active buy,
`/api/portfolio` 的 `pending_count` / `pending_market` 只统计 active **sell**,
`pending_buy_count` / `pending_buy_market` 只统计 active **buy**,两组互不包含。

★ **failed 永不进 active summary**。它是「已下单 / 已扣份额但自动结算失败、等人工介入」的
归档,金额必须单列;混进 active 会让用户以为那笔钱还在正常在途。

★ 本项目**没有撤单 / 取消交易模型**:funds.json 里不存在「已取消」状态,取消记录既不保留
也不计数。任何消费方都不得凭空造出 cancelled 态。

## 金额口径(合法数据上与历史 `_compute_pending_*` 逐字对齐)

    sell   `sell_shares × 当前官方 actual.nav`;拿不到 NAV 才退 `sell_shares × old_cost`
           (保守口径:不计未实现 PnL,避免空缓存时整体漏报)
    buy    `buy_amount` —— **含申购费的扣款总额**(gross debit)。份额此刻未知(要等官净
           结算才算得出),没有 NAV 可乘,扣款总额就是「钱已离开账户」的真实口径。

`project_sell_amount` / `project_buy_amount` 是这两条算式的**唯一**实现,
`web.fund_ops` 的 summary 走它,不再各写一份。

## 脏数据姿态:fail-closed,且**绝不把无效值伪装成有效 0**

`funds.json` 与 `quant_engine_cache.json` 都是纯文件存储、没有加载期 schema 校验,
队列容器可以是任意 JSON 类型、条目可以不是 dict、金额字段可以是任意值。处置:

- 容器非 list / 条目非 dict → 由 `core.fund_sanitizer.rows_of` 静默跳过(读取链既定语义);
- 金额字段**缺失 / DirtyDecimal(洗数兜出来的 0)/ 不可严格解析 / 非有限 / 越出业务范围**
  → 该笔 `amount=None`,**不计入金额合计**,但仍计入笔数;字段名进 `invalid_fields`;
- **合法的显式 0**(`0` / `"0"` / `Decimal("0")`)是真实业务值(清仓行、零成本行),
  照常算出 `amount=0` 并计入合计,`invalid_fields` 为空 —— 「合法 0」与「脏 0」必须可分辨。

判据统一走 `core.money.usable_decimal`(Dirty / 解析不出 / 非有限 / 越界四条一次收拢),
业务范围取 `core.money` 的交易金额契约:份额 `[0, MAX_SHARES]`、成本 `[0, MAX_COST]`、
买入扣款 `[0, MAX_AMOUNT]`、官净 `(0, MAX_NAV]`。

★ 与历史 `web.fund_ops._compute_pending_*` 的差异**只在脏数据路径上**,正常合法数据的
`/api/portfolio` 数值逐字不变 —— 历史实现拿 `D()` 当校验用,坏值一律兜 0:

1. `official_nav_of`:历史 `D(act["nav"])` 让 `nav="坏值"` 变成 **official 0**,
   在途市值被算成 0 元并当作「官净口径」展示;现在严格拒绝 → 退 `old_cost` 兜底口径。
   `cache[code]["actual"]` 非 dict 的情形也返回 None(历史 `c.get("actual") or {}`
   遇到 list 会 `AttributeError` → 500)。
2. `sell_shares` / `old_cost` / `buy_amount`:历史坏值兜 0 后仍参与求和(贡献 0),
   现在整笔 `amount=None` 跳过 —— **合计数值同为 0 贡献,故 summary 不变**,
   区别是明细不再把「算不出来」谎报成「0 元」。负数 / 超界值历史会被真的加进合计
   (例如 `buy_amount=-5` 让在途扣款总额变小),现在按越界拒绝。
3. `shares × nav` 的乘法进 try(历史只包住 `D()`);两个乘数都已被上界夹住,
   现实中不可能溢出,这层只是 fail-closed 兜底,不留 500 面。
"""
import re
from decimal import Decimal

from core.fund_sanitizer import (
    FIELD_FAILED_PENDING,
    FIELD_FAILED_PENDING_BUYS,
    FIELD_LEGACY_PENDING_SELL,
    FIELD_PENDING_BUYS,
    FIELD_PENDING_SELLS,
    legacy_pending_sell_row,
    rows_of,
)
from core.money import MAX_AMOUNT, MAX_COST, MAX_NAV, MAX_SHARES, usable_decimal
from core.timeutil import parse_ymd

# 自动定投对账按 A 股交易日预判海外扣款日；这个来源必须随 pending → failed/history
# 全链保留，便于三方对账识别“系统预判”而不是误当成用户已确认的手工申购。
BUY_ORIGIN_DCA_PREDICTION = "dca_prediction"

# 金额口径标签(`amount_basis`)。三者互斥,`None` 表示这笔金额算不出来。
BASIS_OFFICIAL_NAV = "official_nav"              # sell:sell_shares × 官方 actual.nav
BASIS_OLD_COST_FALLBACK = "old_cost_fallback"    # sell:缺 NAV 时退 sell_shares × old_cost
BASIS_GROSS_DEBIT = "gross_debit_including_fee"  # buy:buy_amount = 含申购费的扣款总额

# 结算阶段(`stage`)。与 `/api/funds/{code}/history` 的既有取值**完全一致**。
# v1.14.3:在途条目等官方净值超过这么多自然日(从成交日起算)即提示「等得比平常久」,仍继续自动结算。
# QDII 净值滞后两个交易日、叠加长假时正常也要等 9 天左右。
PENDING_OVERDUE_DAYS = 10

STAGE_WAITING_NAV = "waiting_nav"
STAGE_RETRYING = "retrying"
STAGE_FAILED = "failed"

# `invalid_fields` 里表示「金额整条算不出来」的哨兵(其余取值是原始字段名)。
INVALID_AMOUNT = "amount"

# 金额字段的业务下界:份额 / 成本 / 扣款额都不允许为负,但**允许合法的 0**。
_ZERO = Decimal("0")

# `submitted_at` 是否带得出下单日:只认 `YYYY-MM-DD` 前缀,其余一律按业务日期回退推断。
_SUBMITTED_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


# ══════════════════════════════════════════════════════════════════════════════
# 队列归属:四条互斥队列 + 来源字段名
# ══════════════════════════════════════════════════════════════════════════════

def active_sell_entries(item) -> list:
    """active 待结算**卖出**:`[(条目, 来源字段名), ...]`。

    集合口径与 `core.fund_sanitizer.pending_sell_rows` **逐条等价**(同序、同对象引用),
    只是额外带上来源字段名 —— 消费方要区分 legacy 单值时不必再自己拆一遍。
    等价性有回归钉住(`tests/test_pending_projection.py`)。
    """
    entries = [(row, FIELD_PENDING_SELLS) for row in rows_of(item, FIELD_PENDING_SELLS)]
    legacy = legacy_pending_sell_row(item)
    if legacy is not None:
        entries.append((legacy, FIELD_LEGACY_PENDING_SELL))
    return entries


def active_buy_entries(item) -> list:
    """active 待结算**买入**(`pending_buys`)。买入侧没有 legacy 单值形态。"""
    return [(row, FIELD_PENDING_BUYS) for row in rows_of(item, FIELD_PENDING_BUYS)]


def failed_sell_entries(item) -> list:
    """failed 卖出(`failed_pending`,结算重试超限归档;份额已扣、等人工处理)。v1.15.3 起单列汇总。"""
    return [(row, FIELD_FAILED_PENDING) for row in rows_of(item, FIELD_FAILED_PENDING)]


def failed_buy_entries(item) -> list:
    """failed 买入(`failed_pending_buys`,钱已扣、份额没结算出来、等人工处理)。v1.15.3 起单列汇总。"""
    return [(row, FIELD_FAILED_PENDING_BUYS) for row in rows_of(item, FIELD_FAILED_PENDING_BUYS)]


def buy_origin(entry) -> str | None:
    """待结算买入的受约束来源；未知/脏值不透传到 API 或已结算 history。"""
    return BUY_ORIGIN_DCA_PREDICTION \
        if entry.get("src") == BUY_ORIGIN_DCA_PREDICTION else None


# ══════════════════════════════════════════════════════════════════════════════
# 金额原语
# ══════════════════════════════════════════════════════════════════════════════

def official_nav_of(cache, code):
    """`cache[code]["actual"]["nav"]` → **严格可用**的官方净值 Decimal;否则 None。

    None 的语义是「这只基金现在拿不到可用官净」,调用方据此退 `old_cost` 兜底口径 ——
    **绝不是「官净是 0」**。所以判据必须严格:DirtyDecimal(洗数兜出来的 0)、解析不出、
    非有限(NaN / ±Inf)、`<= 0`、超出 `MAX_NAV` 一律 None。

    ☠ 历史写法 `D(act["nav"])` 把 `nav="坏值"` 变成 `Decimal("0")`,于是这只基金的
    在途卖出市值被算成 0 元,而明细还标着 `amount_basis="official_nav"` —— 「算不出来」
    被谎报成「官方口径下就是 0」。`<= 0` 同样不是合法官净(基金净值恒为正),
    历史 truthy 判据本就把 `0` / `"0"` 排除,这里把 `"0.0"` / `Decimal("0")` /
    负值一并收进同一条判据。
    """
    if not isinstance(code, str) or not code:
        return None
    try:
        entry = cache.get(code)
    except AttributeError:
        return None
    if not isinstance(entry, dict):
        return None
    from core.hk_mutual import verified_actual
    act = verified_actual(code, entry.get("actual"))
    if not isinstance(act, dict):
        return None
    return usable_decimal(act.get("nav"), positive=True, hi=MAX_NAV)


def _usable_amount(entry, field, hi, invalid):
    """`entry[field]` → 业务范围 `[0, hi]` 内的 Decimal;不可用 → None 且把字段名记进 `invalid`。

    「不可用」= `usable_decimal` 的四条判据(Dirty / 解析不出 / 非有限 / 越界)加上「字段缺失」
    (`strict_decimal(None)` 本就是 None)。**合法的显式 0 会原样返回**,不进 `invalid` ——
    清仓行的 `old_cost=0`、零金额占位都是真实业务值,与脏 0 必须分开。
    """
    value = usable_decimal(entry.get(field), lo=_ZERO, hi=hi)
    if value is None:
        invalid.append(field)
    return value


def project_sell_amount(entry, nav_d):
    """单笔待结算卖出 → `(shares, amount, basis, invalid_fields)`。

    算式:有官净就 `sell_shares × nav`(basis=`official_nav`),否则 `sell_shares × old_cost`
    (basis=`old_cost_fallback`)。任一乘数不可用 → `amount=None`、`basis=None`,
    调用方**跳过金额、仍计笔数**;`invalid_fields` 点名坏在哪个字段,并带上
    `INVALID_AMOUNT` 哨兵表示「这笔金额整条算不出来」。

    `shares` 是**真正参与本次计算**的份额(严格校验后的值),不是磁盘原值 ——
    明细回显它而不是原值,既避免把 dict / list 之类的脏值原样外泄,也让「金额是怎么来的」
    可复算:`amount == shares × (official_nav 或 old_cost)`。份额不可用时 `shares=None`。
    """
    invalid = []
    shares = _usable_amount(entry, "sell_shares", MAX_SHARES, invalid)
    if shares is None:
        return None, None, None, invalid + [INVALID_AMOUNT]
    if nav_d is not None:
        try:
            return shares, shares * nav_d, BASIS_OFFICIAL_NAV, invalid
        except ArithmeticError:
            return shares, None, None, invalid + [INVALID_AMOUNT]
    cost = _usable_amount(entry, "old_cost", MAX_COST, invalid)
    if cost is None:
        return shares, None, None, invalid + [INVALID_AMOUNT]
    try:
        return shares, shares * cost, BASIS_OLD_COST_FALLBACK, invalid
    except ArithmeticError:
        return shares, None, None, invalid + [INVALID_AMOUNT]


def project_buy_amount(entry):
    """单笔待结算买入的在途金额 → `(amount, basis, invalid_fields)`。

    `buy_amount` 是**含申购费的扣款总额**(gross debit),不是净申购额、也不是份额市值;
    份额此刻未知(要等官净结算才算得出),所以买入侧没有 shares 一元。
    不可用(缺失 / Dirty / 非法 / 非有限 / 越界)→ `amount=None`,不计入金额合计。
    """
    invalid = []
    amount = _usable_amount(entry, "buy_amount", MAX_AMOUNT, invalid)
    if amount is None:
        return None, None, invalid + [INVALID_AMOUNT]
    return amount, BASIS_GROSS_DEBIT, invalid


# ══════════════════════════════════════════════════════════════════════════════
# 阶段 / 展示投影
# ══════════════════════════════════════════════════════════════════════════════

def retry_count_of(entry) -> int:
    """条目的重试次数,恒为非负 int(磁盘上可能是 None / "bad" / float)。"""
    try:
        return max(0, int(entry.get("retry_count") or 0))
    except (TypeError, ValueError):
        return 0


def _days_waited(target_date, today):
    """成交日到今天过了几个自然日;任一读不出 → None。"""
    target = parse_ymd(target_date)
    if target is None or today is None:
        return None
    try:
        return (today - target).days
    except TypeError:
        return None


def pending_stage_meta(entry, target_date, *, failed=False, today=None) -> dict:
    """在途条目的阶段元信息(下单日推断 + 三态 stage + 人话下一步)。

    `/api/funds/{code}/history` 的在途行用这一份,阶段文案不许各写一套。

    - `submitted_at` 带 `YYYY-MM-DD` 前缀时 `order_date` 取它的日期段,
      否则回退成业务日期(`sell_date` / `buy_date`)并标 `order_date_inferred=True`;
    - `failed=True`(来自 `failed_pending*` 归档)恒为 `failed` 阶段,与 retry 次数无关;
    - 否则 `retry_count > 0` → `retrying`,`== 0` → `waiting_nav`;
      v1.14.3:传了 `today`(date)且成交日已过去 `PENDING_OVERDUE_DAYS` 天仍在等净值的,文案提示等得比平常久
      (阶段仍是 `waiting_nav`,系统照常自动结算,不换价、不归档)。
    """
    submitted_at = entry.get("submitted_at")
    submitted_text = str(submitted_at) if submitted_at else ""
    has_submitted_date = bool(_SUBMITTED_DATE_RE.match(submitted_text))
    order_date = submitted_text[:10] if has_submitted_date else target_date
    if failed:
        stage, stage_label = STAGE_FAILED, "自动结算失败"
        next_action = "核对官方净值与交易日期"
    elif retry_count_of(entry) > 0:
        stage, stage_label = STAGE_RETRYING, "等待系统重试"
        next_action = "系统将在下次刷新时自动重试"
    else:
        stage, stage_label = STAGE_WAITING_NAV, "等待官方净值"
        next_action = "官方净值公布后系统自动结算"
        waited = _days_waited(target_date, today)
        if waited is not None and waited >= PENDING_OVERDUE_DAYS:
            stage_label = f"等待官方净值已 {waited} 天"
            next_action = "等得比平常久:请核对成交日期、这只基金是否还在公布净值;净值公布后系统仍会自动结算"
    return {
        "submitted_at": submitted_at,
        "order_date": order_date,
        "order_date_inferred": not has_submitted_date,
        "expected_trade_date": target_date,
        "stage": stage,
        "stage_label": stage_label,
        "next_action": next_action,
    }

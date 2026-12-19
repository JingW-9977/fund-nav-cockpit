"""互认基金交易记账约束。仅采用核实过的人民币份额、渠道费率和确切净值日。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import hashlib
import json
import re

from core import cost_order, dca_records, funds_schema, hk_mutual
from core.money import decimal_input_bounded, money_state_token, stored_decimal
from core.timeutil import parse_ymd, today_bjt
from core.valuation.regions import is_mutual_dealing_day


MISSING_NAV_DATE = "mutual_missing_nav_date"
MISSING_NAV_ERROR = "成交日缺少该份额官方净值，按渠道回单核对实际成交日"


@dataclass(frozen=True)
class MissingNav:
    """完整历史确认的缺日。后续净值只校验历史与本轮行情一致，不能作成交价。"""

    day: str
    first: str
    through: str
    latest: Decimal

    def matches(self, code, actual, trade_date):
        if not hk_mutual.is_mutual(code) or not hk_mutual.verified_actual(code, actual):
            return False
        return (self.day == trade_date and self.first < self.day < self.through == actual["date"]
                and self.latest == stored_decimal(actual["nav"], "nav")[0])


# 按原定成交日前后两周查回单，改过一次的仍按最初日期校验，不能逐次挪远。
CORRECTION_DAYS = 14


def correction_range(entry, field, today):
    original = parse_ymd(entry.get("mutual_original_date", entry.get(field)))
    if not original or not 2000 <= original.year < 9999:
        return None
    radius = timedelta(days=CORRECTION_DAYS)
    lower, upper = max(date(2000, 1, 1), original - radius), min(today, original + radius)
    return (lower.isoformat(), upper.isoformat()) if lower <= upper else None


def holding_basis(item):
    """撤单所需的持仓事实。使用落盘原精度，不从展现均价推算总成本。"""
    if not isinstance(item, dict):
        return None
    values = {}
    for field in ("shares", "total_cost", "cost"):
        amount, _ = stored_decimal(item.get(field), "holding_shares" if field == "shares" else field)
        if amount is None or not decimal_input_bounded(amount):
            return None
        values[field] = format(amount, "f")
    if (Decimal(values["shares"]) > 0) != (Decimal(values["total_cost"]) > 0):
        return None
    if "cash_dividend" in item or "cash_dividend_date" in item:
        dividend, _ = stored_decimal(item.get("cash_dividend"), "cash_dividend")
        as_of = parse_ymd(item.get("cash_dividend_date"))
        if (dividend is None or not decimal_input_bounded(dividend) or not as_of
                or as_of > today_bjt() or not Decimal(values["shares"])):
            return None
        values.update(cash_dividend=format(dividend, "f"), cash_dividend_date=as_of.isoformat())
    return values


ORDER_ID = "mutual_order_id"
_RESTORE = "mutual_restore"


def order_identity(row):
    """内部去重标识随原单进入已确认流水。"""
    value = row.get(ORDER_ID)
    return {ORDER_ID: value} if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) else {}


def public_order(row):
    if not isinstance(row, dict) or (_RESTORE not in row and ORDER_ID not in row):
        return row
    return {k: v for k, v in row.items() if k not in (_RESTORE, ORDER_ID)}


def project_orders(out):
    """只改响应的浅拷贝，不让详情和写请求回执透出账单内部证据。"""
    for field in (*funds_schema.CONTAINER_FIELDS, funds_schema.FIELD_LEGACY_PENDING_SELL):
        if field in out:
            value = out[field]
            out[field] = [public_order(row) for row in value] if isinstance(value, list) else public_order(value)


def holdings_reviewed(item):
    """手工调整或确认了当前持仓后，不能靠更早的快照覆盖该次确认。"""
    for entry in funds_schema.pending_sell_rows(item) + funds_schema.rows_of(item, "failed_pending"):
        saved = entry.get(_RESTORE)
        if isinstance(saved, dict):
            saved["adjusted"] = True


def _sale_guard(item, entry, before, after):
    """绑定撤单依据、扣减原单和扣减后的持仓，不绑定可更正的成交日与费率。"""
    parts = [money_state_token(entry.get(k)) for k in (
        "old_shares", "sell_shares", "old_cost", "allocated_cost", "allocated_dividend",
    )]
    raw = json.dumps([item.get("code"), item.get("created"), item.get("cost_checked_seq"),
                      entry.get("mutual_hk"), entry.get("allocated_dividend_date"), entry.get("is_clear"),
                      entry.get("cost_seq"), entry.get(ORDER_ID), parts, before, after], sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def remember_sale(item, entry, before):
    """仅新手工赎回记录保存扣减前原值。旧单永不凭比例补证。"""
    after = holding_basis(item)
    if before and after and "cost_review" not in item:
        entry[_RESTORE] = {"before": before, "guard": _sale_guard(item, entry, before, after)}


def restorable_sale(item, entry, current):
    """只撤回此刻仍为最后一次成本变化且扣减前后均可核实的卖出。"""
    saved = entry.get(_RESTORE)
    if not isinstance(saved, dict) or "adjusted" in saved or not current or not valid_terms(entry):
        return None
    before = saved.get("before")
    if (not before or holding_basis(before) != before or not cost_order.sequence(entry)
            or cost_order.sequence(entry) + 1 != cost_order.next_sequence(item)
            or "cost_review" in item or not cost_order.can_backfill_dca(item)
            or _sale_guard(item, entry, before, current) != saved.get("guard")):
        return None
    return before


def dealing_day(start: date, delta: int) -> date:
    """0 含当天，正负偏移均跳过当天。任一市场日历未知时不猜节假日。"""
    step = timedelta(days=1 if delta >= 0 else -1)
    remaining = abs(delta) or 1
    current = start if delta == 0 else start + step
    for _ in range(3 * remaining + 60):
        tradable = is_mutual_dealing_day(current)
        if tradable is None:
            raise ValueError("两地交易日历未覆盖该年，暂时无法推算互认成交日")
        if tradable:
            remaining -= 1
            if remaining == 0:
                return current
        current += step
    raise ValueError("无法确定互认成交日")


def valid_terms(row: object) -> bool:
    """缺香港编号或锁定费率的旧计划和在途不能直接恢复结算。"""
    if not isinstance(row, dict):
        return False
    key = row.get("mutual_hk")
    return bool(isinstance(key, str) and re.fullmatch(r"[0-9]{10}", key)
                and row.get("fee_rate") is not None and stored_decimal(row["fee_rate"], "fee_rate")[0] is not None)


def needs_debit_check(row: dict) -> bool:
    """定投计划只代表排期。未确认扣款前不计入已扣资金，也不自动结算。"""
    if not dca_records.is_dca_pending_row(row):
        return False
    checked = parse_ymd(row.get(dca_records.CHECKED_KEY))
    target = parse_ymd(row.get("buy_date"))
    return checked is None or target is None or not target <= checked <= today_bjt()


def can_settle(code: str, row: dict) -> bool:
    """两个结算入口和锁外预取共用。普通基金沿用原有流程。"""
    if not hk_mutual.is_mutual(code):
        return True
    if not valid_terms(row) or needs_debit_check(row):
        return False
    # 损坏、非交易日、未知来源的在途永不套用人工确认状态。
    target = parse_ymd(row.get("buy_date", row.get("sell_date")))
    if target is None or is_mutual_dealing_day(target) is not True:
        return False
    if row.get("src") is not None and not dca_records.is_dca_pending_row(row):
        return False
    profile = hk_mutual.local_profile(code)
    return bool(profile and profile.get("hk_code") == row["mutual_hk"] and profile.get("currency") == "CNY")

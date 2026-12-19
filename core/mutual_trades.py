"""互认基金交易记账约束。仅采用核实过的人民币份额、渠道费率和确切净值日。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
import re

from core import dca_records, hk_mutual
from core.money import stored_decimal
from core.timeutil import parse_ymd, today_bjt
from core.valuation.regions import is_mutual_dealing_day


MISSING_NAV_DATE = "mutual_missing_nav_date"
MISSING_NAV_ERROR = "成交日缺少该份额官方净值，按渠道回单核对实际成交日"


@dataclass(frozen=True)
class MissingNav:
    """完整历史确认的缺日。后续净值只校验历史与本轮行情一致，不能作成交价。"""

    day: str
    through: str
    latest: Decimal

    def matches(self, code, actual, trade_date):
        if not hk_mutual.is_mutual(code) or not hk_mutual.verified_actual(code, actual):
            return False
        return (self.day == trade_date and self.day < self.through == actual["date"]
                and self.latest == stored_decimal(actual["nav"], "nav")[0])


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

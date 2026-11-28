"""入账日预览与旧估值、历史份额、缺口和重复式披露隔离。"""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal

import pytest

from core.disclosure_timing import CN
from core.valuation.constants import _DISPLAY_POLICY_VERSION, _DISPLAY_STATUS_RECORDED
from web.services.disclosure_preview_service import build_preview

NOW = datetime(2026, 11, 9, 21, tzinfo=CN)


def setup(lag=1):
    fund = {"code": "021189", "name": "南方亚太精选ETF联接(QDII)A",
            "shares": "100", "cost": "1", "created": "2026-01-01", "history": []}
    position = {"code": "021189", "preview_daily_pnl": Decimal("999"),
                "preview_nav_date": "2026-11-09", "preview_kind": "locked"}
    cache = {"021189": {"actual": {"date": "2026-11-05", "nav": "1", "base_nav": "1", "rate": 0},
                       "pending_estimates": {"20261106": slot("20261106", "2")}}}
    policies = {"021189": {"lag": lag, "status": "identified", "sample_count": 10}}
    return fund, position, cache, policies


def slot(day, rate):
    return {"nav_date": day, "rate": 99, "source": "拟合", "display_rate": rate,
            "display_source": "拟合", "display_status": _DISPLAY_STATUS_RECORDED,
            "display_policy_version": _DISPLAY_POLICY_VERSION}


def project(fund, position, cache, policies, booked=None, log=None, now=NOW):
    booked = booked or {"booked_date": None, "per_code": {}}
    return build_preview([fund], [position], cache, {}, booked, log or {"funds": {}},
                         policies, now, "20261106", Decimal("100"))


def test_t1_reads_friday_display_rate_not_monday_live_or_raw_training_rate():
    fund, position, cache, policies = setup()
    original = deepcopy(cache)
    summary = project(fund, position, cache, policies)
    assert summary["amount"] == Decimal("2")
    assert position["booking_preview"]["target_nav_date"] == "2026-11-06"
    assert position["preview_daily_pnl"] == Decimal("999")
    assert cache == original


def test_official_arrival_replaces_exact_target_without_double_counting():
    fund, position, cache, policies = setup()
    fact = {"amount": Decimal("-382.3827"), "nav_dates": ["2026-11-06"]}
    booked = {"booked_date": "2026-11-09", "per_code": {"021189": fact}}
    log = {"funds": {"021189": {"events": [{"nav_date": "2026-11-06", "booked_date": "2026-11-09"}]}}}
    summary = project(fund, position, cache, policies, booked, log)
    assert summary["amount"] == fact["amount"]
    assert position["booking_preview"]["kind"] == "official"


def test_t2_historical_rate_and_principal_are_date_matched():
    fund, position, cache, policies = setup(2)
    entry = cache["021189"]
    entry["actual"]["date"] = "2026-11-04"
    entry["pending_estimates"]["20261105"] = slot("20261105", "3")
    assert project(fund, position, cache, policies)["amount"] == Decimal("3")


def test_chained_previous_unconfirmed_nav_is_used():
    fund, position, cache, policies = setup(1)
    entry = cache["021189"]
    entry["actual"]["date"] = "2026-11-04"
    entry["pending_estimates"]["20261105"] = slot("20261105", "3")
    assert project(fund, position, cache, policies)["amount"] == Decimal("2.06")


def test_buy_after_target_does_not_earn_old_day_pnl():
    fund, position, cache, policies = setup()
    fund["history"] = [{"type": "buy", "date": "2026-11-09", "shares": "40"}]
    assert project(fund, position, cache, policies)["amount"] == Decimal("1.2")


def test_sold_after_target_still_has_delayed_income():
    fund, position, cache, policies = setup()
    fund["shares"] = "60"
    fund["history"] = [{"type": "sell", "date": "2026-11-09", "shares": "40"}]
    assert project(fund, position, cache, policies)["amount"] == Decimal("2")


@pytest.mark.parametrize("damage", ["slot", "stamp", "basis", "history"])
def test_missing_or_untrusted_data_stays_missing(damage):
    fund, position, cache, policies = setup()
    if damage == "slot":
        cache["021189"]["pending_estimates"] = {}
    elif damage == "stamp":
        cache["021189"]["pending_estimates"]["20261106"].pop("display_source")
    elif damage == "basis":
        cache["021189"]["actual"]["date"] = "2026-11-04"
    else:
        fund["history"] = 7
    summary = project(fund, position, cache, policies)
    assert summary["amount"] is None
    assert summary["missing_count"] == 1
    assert position["booking_preview"]["complete"] is False


def test_unknown_profile_preserves_booked_fact_but_never_uses_unrelated_estimate():
    fund, position, cache, policies = setup()
    policies["021189"].update(lag=None, status="learning")
    booked = {"booked_date": "2026-11-09", "per_code": {
        "021189": {"amount": Decimal("10"), "nav_dates": ["2026-11-06"]}}}
    summary = project(fund, position, cache, policies, booked)
    assert summary["amount"] == Decimal("10")
    assert summary["learning_count"] == summary["missing_count"] == 1


def test_previous_booked_day_is_not_rebooked_today():
    fund, position, cache, policies = setup()
    log = {"funds": {"021189": {"events": [{"nav_date": "2026-11-06", "booked_date": "2026-11-06"}]}}}
    assert project(fund, position, cache, policies, log=log)["amount"] == 0
    view = position["booking_preview"]
    assert view["kind"] == "closed" and view["reason"] == "already_booked"
    assert view["nav_dates"] == []



def test_multiple_dates_booked_today_keep_all_dates_and_sum():
    fund, position, cache, policies = setup()
    log = {"funds": {"021189": {"events": [
        {"nav_date": d, "booked_date": "2026-11-09"} for d in ["2026-11-05", "2026-11-06"]]}}}
    booked = {"booked_date": "2026-11-09", "per_code": {
        "021189": {"amount": Decimal("7"), "nav_dates": ["2026-11-05", "2026-11-06"]}}}
    assert project(fund, position, cache, policies, booked, log)["amount"] == 7
    assert position["booking_preview"]["nav_dates"] == ["2026-11-05", "2026-11-06"]


def test_t0_existing_same_day_estimate_is_reused_without_double_shift():
    fund, position, cache, policies = setup(0)
    result = project(fund, position, cache, policies)
    assert result["amount"] == 999 and result["counts"]["locked"] == 1
    assert position["booking_preview"]["kind"] == "locked"



def test_overnight_t2_selects_target_once_without_shifting_market_mapping():
    fund, position, cache, policies = setup(2)
    fund["name"] = "国泰纳斯达克100指数"
    entry = cache["021189"]
    entry["strategy"] = {"anchor": "usIXIC"}
    entry["actual"]["date"] = "2026-11-04"
    entry["pending_estimates"]["20261105"] = slot("20261105", "3")
    assert project(fund, position, cache, policies)["amount"] == Decimal("3")


def test_api_projection_includes_new_preview_without_changing_legacy_fields(monkeypatch):
    from web import fund_ops
    from web.services.api_service import portfolio_from_positions
    from core import disclosure_timing
    fund, position, cache, policies = setup()
    fund["total_cost"] = "100"
    entry = cache["021189"]
    entry["actual"]["ljjz"] = "1"
    monkeypatch.setenv("FC_DISCLOSURE_TIMING", "auto")
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: NOW)
    monkeypatch.setattr(disclosure_timing, "read_profiles", lambda *_: policies)
    data = {"fund_list": [fund], "results": [{"code": "021189", "name": fund["name"],
            "est_rate": 5, "est_source": "拟合", "effective_date": "20261109", "is_today_real": True}],
            "_nav_log_view": {"funds": {}}, "_disclosure_profiles": {
                "identity": disclosure_timing.file_identities(("021189",)), "profiles": policies}}
    result = fund_ops._build_positions_from_cache(cache, [fund], data)
    payload = portfolio_from_positions(result)
    assert payload["summary"]["booking_preview"]["amount"] == 2
    assert payload["positions"][0]["booking_preview"]["target_nav_date"] == "2026-11-06"
    assert payload["positions"][0]["preview_nav_date"] == "2026-11-09"


def test_calendar_unavailable_keeps_real_booking_and_marks_forecast_missing(monkeypatch):
    """日历缺年不猜交易日，真实入账仍可展示。"""
    from core import disclosure_timing
    fund, position, cache, policies = setup()
    def unavailable(_day, _lag):
        raise NotImplementedError("calendar missing")
    monkeypatch.setattr(disclosure_timing, "target_day", unavailable)
    booked = {"booked_date": "2026-11-09", "per_code": {
        "021189": {"amount": Decimal("10"), "nav_dates": ["2026-11-06"]}}}
    result = project(fund, position, cache, policies, booked)
    assert result["amount"] == 10 and not result["complete"]
    assert position["booking_preview"]["reason"] == "calendar_unavailable"

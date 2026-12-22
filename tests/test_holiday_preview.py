"""目标净值日整日休市的预览归属：只有已核定的单一美股市场基金，按目标净值日对应场次显示「休市 0」。

全部为虚构基金；单一市场配置临时写进配置表。
"""
import copy
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.monthly_earnings import us_sessions_closed_for_nav_day
from core.timeutil import BJT
from core.valuation import display_evidence, nav_alignment, overseas_sessions as osx, session_schedule
from web import fund_ops
from web.services.disclosure_preview_service import build_preview

CODE, NAME = "999301", "示例美股指数(QDII)A"
SAME, NEXT = nav_alignment.NAV_DAY_MODE_US_SAME, nav_alignment.NAV_DAY_MODE_US_NEXT
MOMENTS = ["12:59", "13:00", "15:00"]


@pytest.fixture(autouse=True)
def single_market(monkeypatch):
    def configure(**extra):
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, CODE,
                            {"mode": SAME, "changed_at": "2026-07-06T00:00:00Z", **extra})
    configure(single_us_market=True)
    return configure


def slot(day, rate):
    record = {"session_date": day, "target_nav_date": day, "nav_day_mode": SAME, "raw_rate": rate,
              "raw_source": "拟合(海外)", "raw_method": "fit", "formula_version": "fit_fx_nav_v3", "phase": "closed",
              "updated_at": "2026-12-19 05:02", "quote_as_of": "2026-12-18 16:00", "compoundable": True}
    out = {"rate": rate, "source": "拟合(海外)", "nav_date": day, "key_shifted": True}
    osx.upsert_session_record(out, record)
    return out


def entry(act_day="2026-12-24", pending=None, anchor="usIXIC", snapshot=None):
    out = {"strategy": {"algo_id": "INDEX", "anchor": anchor}, "pending_estimates": pending or {},
           "actual": {"date": act_day, "nav": "1.8", "base_nav": "1.79", "ljjz": "1.8", "rate": 0.56}}
    return out | ({"intraday_pnl_snapshot": snapshot} if snapshot else {})


def holding(kind, day):
    buy = {"type": "buy", "date": "2026-01-05", "shares": "100", "nav": "1"}
    sold = {"held": "0", "part": "40", "cleared": "100"}[kind]
    history = [buy] + ([{"type": "sell", "date": day, "shares": sold, "nav": "1.8"}] if sold != "0" else [])
    return {"code": CODE, "name": NAME, "shares": str(100 - int(sold)), "cost": "1", "created": "2026-01-05", "history": history}


def project(monkeypatch, text, cached, kind="held", quote_day="20261224", lag=1):
    """按引擎的真实判据造估值行，再走完整持仓投影与入账日预览。返回 (行, 汇总, 入账日汇总)。"""
    now = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
    us = now.astimezone(ZoneInfo("America/New_York"))
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    anchor = cached["strategy"]["anchor"]
    traded = LiveMonitorEngine._anchor_traded_today({"anchor": anchor}, {anchor: {"date": quote_day}}, now_us=us)
    row = {"code": CODE, "name": NAME, "is_today_real": traded is not False, "anchor_code": anchor,
           "est_source": "拟合(海外)", "est_rate": 0.0 if traded is False else 0.56, "region": "US",
           "market_closed_today": "美股" if traded is False else None}
    item, cache, before = holding(kind, text[:10]), {CODE: cached}, copy.deepcopy(cached)
    out = fund_ops._build_positions_from_cache(cache, [item], {"fund_list": [item], "results": [row],
                                                              "_nav_log_view": {"funds": {}}})
    booking = build_preview([item], out["positions"], cache, {CODE: row}, {"booked_date": None, "per_code": {}},
                            {"funds": {}}, {CODE: {"lag": lag, "status": "identified", "sample_count": 10}}, now,
                            nav_alignment.last_closed_us_session(us), D("100"))
    assert cached == before, "投影不得改动缓存:待配槽、快照与误差历史都由引擎写"
    return out["positions"][0], out, booking


@pytest.mark.parametrize("clock", MOMENTS)
@pytest.mark.parametrize("kind", ["held", "part", "cleared"])
def test_christmas_target_is_a_stable_zero(monkeypatch, clock, kind):
    # 13:00 起引擎的「今日休市」标记翻日消失，当日快照会用 12-24 的旧行情重写
    snapshot = {"date": "20261228", "est_rate": 0.56, "est_source": "拟合(海外)", "daily_est_pnl": "1.008"}
    row, out, booking = project(monkeypatch, f"2026-12-28 {clock}", entry(snapshot=snapshot), kind)
    assert row["preview_nav_date"] == "2026-12-25"
    assert row["preview_kind"] == ("cleared" if kind == "cleared" else "closed") and row["preview_daily_pnl"] == 0
    assert out["preview_daily_pnl"] == 0 and out["preview_missing_count"] == 0
    if kind == "cleared":
        assert row["estimated_daily_pnl"] == 0
    view = row["booking_preview"]
    assert (view["kind"], view["amount"], view["reason"], view["target_nav_date"]) == ("closed", 0, "market_closed", "2026-12-25")
    assert view["nav_dates"] == [] and view["complete"] and booking["missing_count"] == 0


@pytest.mark.parametrize("clock", MOMENTS)
@pytest.mark.parametrize("kind", ["held", "cleared"])
def test_official_nav_for_the_same_target_wins(monkeypatch, clock, kind):
    row, _out, booking = project(monkeypatch, f"2026-12-28 {clock}", entry("2026-12-25"), kind)
    assert row["preview_nav_date"] == "2026-12-25"
    assert float(row["preview_daily_pnl"]) == pytest.approx(1.0)
    assert row["preview_kind"] == ("cleared" if kind == "cleared" else "official")
    assert row["booking_preview"]["reason"] == "already_booked"


@pytest.mark.parametrize("clock", ["10:00", *MOMENTS])
@pytest.mark.parametrize("kind", ["held", "cleared"])
def test_ordinary_monday_keeps_fridays_estimate(monkeypatch, clock, kind):
    cached = entry("2026-12-17", {"20261218": slot("20261218", 1.0)})
    row, _out, _booking = project(monkeypatch, f"2026-12-21 {clock}", cached, kind, quote_day="20261218")
    assert row["preview_nav_date"] == "2026-12-18" and float(row["preview_daily_pnl"]) == pytest.approx(1.8)
    # 周五开市却没留下估值:全天都是缺失，不因「美东今天是周日」变成 0
    row, _out, _booking = project(monkeypatch, f"2026-12-21 {clock}", entry("2026-12-17"), kind, quote_day="20261218")
    assert row["preview_daily_pnl"] is None


@pytest.mark.parametrize("clock", ["10:00", *MOMENTS])
@pytest.mark.parametrize("kind", ["held", "part", "cleared"])
def test_undisclosed_session_before_the_holiday_is_kept_for_every_row(monkeypatch, clock, kind):
    """12-24 开市且官净还没出:持仓、部分卖出、清仓都沿用那天的预估，不能清仓行单独变成 0；部分卖出不重复计。"""
    cached = entry("2026-12-23", {"20261224": slot("20261224", 1.0)})
    row, out, _booking = project(monkeypatch, f"2026-12-28 {clock}", cached, kind)
    assert row["preview_nav_date"] == "2026-12-24" and float(row["preview_daily_pnl"]) == pytest.approx(1.8)
    assert float(out["preview_daily_pnl"]) == pytest.approx(1.8) and out["preview_missing_count"] == 0


@pytest.mark.parametrize("text,quote_day,covered,kind,closed", [
    ("2026-12-22 11:00", "20261221", True, "missing", None),      # 开市却断行情:缺失，不是休市
    ("2026-12-22 11:00", "20261222", True, "live", None),
    ("2026-12-25 11:00", "20261224", True, "closed", "港股"),
    ("2026-12-22 11:00", "20261221", False, "closed", "港股"),    # 日历没覆盖:沿用引擎判定
])
def test_hk_stale_quote_on_an_open_day_is_missing_not_closed(monkeypatch, text, quote_day, covered, kind, closed):
    now = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    monkeypatch.setattr("core.engine.monitor.today_bjt", now.date)
    if not covered:
        monkeypatch.setattr(session_schedule, "_full_close_table", lambda family: {})
    traded = LiveMonitorEngine._anchor_traded_today({"anchor": "hkHSI"}, {"hkHSI": {"date": quote_day}}, now_bjt=now)
    row = {"code": "999302", "name": "示例恒生指数(QDII)A", "is_today_real": traded is not False, "anchor_code": "hkHSI",
           "est_source": "拟合(海外)", "est_rate": 0.0 if traded is False else 0.56, "region": "HK",
           "market_closed_today": "港股" if traded is False else None}
    before = dict(row)
    held = {**holding("held", text[:10]), "code": "999302", "name": row["name"]}
    out = fund_ops._build_positions_from_cache({"999302": entry("2026-12-21", anchor="hkHSI")}, [held], {
        "fund_list": [held], "results": [row], "_nav_log_view": {"funds": {}}})
    shown = out["positions"][0]
    assert (shown["preview_kind"], shown["market_closed_today"]) == (kind, closed)
    assert out["preview_missing_count"] == (kind == "missing") and row == before


@pytest.mark.parametrize("clock", MOMENTS)
@pytest.mark.parametrize("case", ["multi_market", "proxy_anchor", "unverified", "uncovered"])
def test_only_verified_single_market_funds_become_zero(monkeypatch, single_market, clock, case):
    cached = entry(anchor="sh513100" if case == "proxy_anchor" else "usIXIC")
    if case == "multi_market":
        single_market()
    elif case == "unverified":
        monkeypatch.delitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, CODE)
    elif case == "uncovered":
        monkeypatch.setattr(session_schedule, "_US_FULL_CLOSE", {})
    row, out, booking = project(monkeypatch, f"2026-12-28 {clock}", cached)
    assert (row["preview_kind"], row["preview_daily_pnl"]) == ("missing", None)
    assert out["preview_missing_count"] == 1
    assert row["booking_preview"]["reason"] == "target_estimate_missing" and booking["missing_count"] == 1


def test_one_open_session_without_quotes_is_never_zeroed(monkeypatch):
    """端午后首个净值日含 06-19(美股六月节休市)与 06-22 两场，06-22 开市却缺报价:不能整段归零。"""
    cands = osx.session_candidates("20260622", SAME)
    assert [c["status"] for c in cands] == ["holiday", "open"]
    row, _out, _booking = project(monkeypatch, "2026-06-23 10:00", entry("2026-06-18"), quote_day="20260618")
    assert row["preview_nav_date"] == "2026-06-22" and row["preview_daily_pnl"] is None


def test_booking_preview_uses_its_own_target(monkeypatch):
    """同一天，T+1 与 T+2 档各按自己的目标净值日判断。"""
    cached = entry("2026-12-23", {"20261224": slot("20261224", 1.0)})
    row, _out, _booking = project(monkeypatch, "2026-12-28 13:00", cached, lag=2)
    view = row["booking_preview"]
    assert (view["target_nav_date"], view["kind"]) == ("2026-12-24", "pending") and float(view["amount"]) == pytest.approx(1.8)
    row, _out, _booking = project(monkeypatch, "2026-12-29 11:00", entry("2026-12-24"), lag=2)
    assert (row["booking_preview"]["target_nav_date"], row["booking_preview"]["reason"]) == ("2026-12-25", "market_closed")


@pytest.mark.parametrize("target,mode,closed", [
    ("20261225", SAME, True), ("20261224", SAME, False), ("20261228", SAME, False), ("20261228", NEXT, True),
    ("20260622", SAME, False), ("20261226", SAME, False), ("", SAME, False), ("bad", SAME, False),
])
def test_all_sessions_confirmed_closed(target, mode, closed):
    assert osx.all_sessions_confirmed_closed(target, mode) is closed


def test_same_rule_as_the_earnings_calendar():
    """与收益日历的休市判断逐日一致(两边日历都覆盖的年份)。"""
    day = date(2024, 1, 2)
    while day < date(2027, 12, 20):
        for mode in (SAME, NEXT):
            if osx.session_candidates(day.strftime("%Y%m%d"), mode):
                assert (osx.all_sessions_confirmed_closed(day.strftime("%Y%m%d"), mode)
                        == bool(us_sessions_closed_for_nav_day(day, mode))), (day, mode)
        day += timedelta(days=1)


def test_placeholder_zero_never_enters_evidence():
    now = datetime(2026, 12, 28, 12, 59, tzinfo=BJT)
    row = {"code": CODE, "name": NAME, "est_rate": 0.0, "est_source": "拟合(海外)", "effective_date": "2026-12-25",
           "market_closed_today": "美股", "region": "US"}
    assert display_evidence._capture_intent(row, scope="alice", now=now, official_day="20261224") is None

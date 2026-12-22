"""目标净值日整日休市的预览归属：只有已核定的单一美股市场基金，按目标净值日对应场次显示「休市 0」。

全部为虚构基金；单一市场配置临时写进配置表。
"""
import copy
import csv
import io
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from zoneinfo import ZoneInfo

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.monthly_earnings import us_sessions_closed_for_nav_day
from core.timeutil import BJT, clock_override
from core.valuation import display_evidence, nav_alignment, overseas_sessions as osx, session_schedule
from core.valuation.constants import _DISPLAY_POLICY_VERSION
from web import fund_ops
from web.services import daily_pnl_service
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


def holding(kind, day, buys=(("2026-01-05", "100"),), sell_nav="1.8", queued=False):
    """`kind` 决定今天卖出多少(不卖 / 卖 40 份 / 全部卖出)；`sell_nav` 是成交净值，`queued` 是待结算卖出。"""
    whole = sum(int(shares) for _day, shares in buys)
    sold = {"held": 0, "part": 40, "cleared": whole}[kind]
    history = [{"type": "buy", "date": bought, "shares": shares, "nav": "1"} for bought, shares in buys]
    out = {"code": CODE, "name": NAME, "shares": str(whole - sold), "cost": "1", "created": buys[0][0], "history": history}
    if sold and queued:
        out["pending_sells"] = [{"sell_date": day, "sell_shares": str(sold), "old_shares": str(whole), "old_cost": "1"}]
    elif sold:
        history.append({"type": "sell", "date": day, "shares": str(sold), "nav": sell_nav})
    return out


def project(monkeypatch, text, cached, kind="held", quote_day="20261224", lag=1, **held):
    """按引擎的真实判据造估值行，再走完整持仓投影与入账日预览。返回 (行, 汇总, 入账日汇总)。"""
    now = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
    us = now.astimezone(ZoneInfo("America/New_York"))
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    anchor = cached["strategy"]["anchor"]
    traded = LiveMonitorEngine._anchor_traded_today({"anchor": anchor}, {anchor: {"date": quote_day}}, now_us=us)
    row = {"code": CODE, "name": NAME, "is_today_real": traded is not False, "anchor_code": anchor,
           "est_source": "拟合(海外)", "est_rate": 0.0 if traded is False else 0.56, "region": "US",
           "market_closed_today": "美股" if traded is False else None}
    item, cache, before = holding(kind, text[:10], **held), {CODE: cached}, copy.deepcopy(cached)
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


PENDING = {"20261224": slot("20261224", 1.0)}
OFFICIAL = {"date": "2026-12-25", "nav": "1.80", "base_nav": "1.79", "ljjz": "1.80", "rate": 0.56}


@pytest.mark.parametrize("queued", [False, True])
@pytest.mark.parametrize("kind", ["held", "part", "cleared"])
@pytest.mark.parametrize("buys,estimate,official", [
    ([("2026-01-05", "100")], 1.8, 1.0),
    ([("2026-12-24", "100")], 0, 1.0),                                  # 目标日当天买入:那天还没有份额
    ([("2026-01-05", "100"), ("2026-12-25", "50")], 1.8, 1.0),          # 目标日(或之后)加仓的不算
    ([("2026-01-05", "100"), ("2026-12-28", "50")], 1.8, 1.0),
])
def test_earlier_target_uses_that_days_shares_and_nav(monkeypatch, buys, estimate, official, kind, queued):
    """收益属于卖出之前的净值日:持有、部分卖出、清仓同一个数，不用今天卖出的份额，也不用今天的成交净值。"""
    held = dict(buys=buys, sell_nav="1.90", queued=queued)
    for clock in ("10:00", "13:00"):
        row, out, booking = project(monkeypatch, f"2026-12-28 {clock}", entry("2026-12-23", PENDING), kind, lag=2, **held)
        assert row["preview_nav_date"] == "2026-12-24"
        assert float(row["preview_daily_pnl"]) == pytest.approx(estimate) == float(row["estimated_daily_pnl"])
        assert float(out["preview_daily_pnl"]) == pytest.approx(estimate) and out["preview_missing_count"] == 0
        assert float(booking["amount"]) == pytest.approx(estimate)      # 入账日预览目标同一天
    row, out, _booking = project(monkeypatch, "2026-12-28 13:00", {**entry(), "actual": OFFICIAL}, kind, **held)
    assert row["preview_nav_date"] == "2026-12-25" and row.get("preview_source", "official") == "official"
    assert float(row["preview_daily_pnl"]) == pytest.approx(official) == float(out["preview_daily_pnl"])
    if kind == "cleared":       # 官净已出:没有另一个「当日预估」，不拿今天卖出的份额再算
        assert row["estimated_daily_pnl"] is None and row["estimated_daily_pnl_time"] is None
    else:                       # 部分卖出已含在那一天的适用份额里，行内数不再加一遍
        assert float(row["estimated_daily_pnl"]) == pytest.approx(official)


@pytest.mark.parametrize("snapshot_rate", [2.9, -2.0])
def test_official_echo_never_adds_todays_sale(monkeypatch, snapshot_rate):
    """上一净值日官净已出、当天又有今天的快照:部分卖出与清仓都不混进今天的估值率。"""
    snapshot = {"date": "20261222", "est_rate": snapshot_rate, "est_source": "拟合(海外)", "est_nav": "1.85",
                "daily_est_pnl": "5.2", "est_time": "2026-12-21 16:00"}
    act = {"date": "2026-12-21", "nav": "1.80", "base_nav": "1.75", "ljjz": "1.80", "rate": 2.857}
    for kind in ("held", "part", "cleared"):
        row, out, _booking = project(monkeypatch, "2026-12-22 20:00", {**entry(snapshot=snapshot), "actual": act}, kind,
                                     quote_day="20261221", queued=True, buys=[("2026-01-05", "100"), ("2026-12-21", "50")])
        assert float(row["preview_daily_pnl"]) == pytest.approx(5.0) == float(out["preview_daily_pnl"])
        assert row["estimated_daily_pnl"] == (None if kind == "cleared" else pytest.approx(5.0))


def test_same_day_sale_still_uses_the_traded_nav(monkeypatch):
    """白天市场卖出日就是净值日:成交净值照常参与，已核实官净按成交净值与前一净值之差算。"""
    now = datetime(2026, 12, 22, 21, 0, tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    cached = {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}, "pending_estimates": {},
              "actual": {"date": "2026-12-22", "nav": "1.80", "base_nav": "1.79", "ljjz": "1.80", "rate": 0.56}}
    item = {**holding("cleared", "2026-12-22", sell_nav="1.81"), "code": "999303", "name": "示例宽基指数A"}
    row = {"code": "999303", "name": item["name"], "is_today_real": False, "anchor_code": "sh000300", "est_source": "官方"}
    out = fund_ops._build_positions_from_cache({"999303": cached}, [item], {
        "fund_list": [item], "results": [row], "_nav_log_view": {"funds": {}}})
    (shown,) = out["positions"]
    assert (shown["preview_source"], shown["preview_nav_date"]) == ("official", "2026-12-22")
    assert float(shown["preview_daily_pnl"]) == pytest.approx(2.0)


@pytest.mark.parametrize("prior,today_buy,expected", [("100", "50", 5.0), (None, "100", 0), ("100", None, 5.0)])
def test_shares_bought_today_earn_nothing_when_cleared_today(monkeypatch, prior, today_buy, expected):
    """白天市场当天买入又清仓:当天买的份额没有当天收益；没有当天买入时与原来一致。"""
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: datetime(2026, 12, 22, 21, 0, tzinfo=BJT))
    buys = [pair for pair in (("2026-01-05", prior), ("2026-12-22", today_buy)) if pair[1]]
    item = {**holding("cleared", "2026-12-22", buys=buys, sell_nav="1.80"), "code": "999303", "name": "示例宽基指数A"}
    cached = {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}, "pending_estimates": {},
              "actual": {"date": "2026-12-22", "nav": "1.80", "base_nav": "1.75", "ljjz": "1.80", "rate": 2.857}}
    row = {"code": "999303", "name": item["name"], "is_today_real": False, "anchor_code": "sh000300", "est_source": "官方"}
    out = fund_ops._build_positions_from_cache({"999303": cached}, [item], {
        "fund_list": [item], "results": [row], "_nav_log_view": {"funds": {}}})
    (shown,) = out["positions"]
    assert float(shown["preview_daily_pnl"]) == pytest.approx(expected) == float(shown["official_daily_pnl"])


def test_unreadable_flows_leave_a_cleared_row_missing(monkeypatch):
    """流水说不清那天有多少份:预览与行内数都留空，不拿今天卖出的份额猜。"""
    monkeypatch.setattr("web.services.daily_pnl_service._shares_asof_nav_date", lambda item, day: None)
    row, _out, _booking = project(monkeypatch, "2026-12-28 13:00", entry("2026-12-23", PENDING), "cleared")
    assert (row["preview_daily_pnl"], row["preview_source"]) == (None, "missing")
    assert (row["estimated_daily_pnl"], row["estimated_daily_pnl_time"]) == (None, None)


def test_stale_hk_row_drops_every_model_field_and_stays_consistent(monkeypatch):
    """自己跟的指数停在昨天:涨幅、区间、候选、汇率调整一起作废，估值列、持仓行与导出口径一致。"""
    from web.services import api_service, export_service
    now = datetime(2026, 12, 22, 11, 0, tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    monkeypatch.setattr(api_service, "today_bjt", now.date)
    monkeypatch.setattr(nav_alignment, "now_us_eastern", lambda: now.astimezone(ZoneInfo("America/New_York")))
    code = "999305"
    row = {"code": code, "name": "示例恒生科技指数(QDII)A", "is_today_real": True, "anchor_code": "hkHSTECH", "region": "HK",
           "est_source": "拟合(海外)", "est_rate": 3.0, "est_nav": "1.854", "est_time": "2026-12-21 16:08",
           "est_rate_low": 2.65, "est_rate_high": 3.35, "est_rate_band": 0.35, "est_rate_band_source": "近期误差",
           "est_rate_band_n": 20, "candidates": [{"method": "fit"}], "fx_adjustment_pp": 0.1, "fx_pair": "HKDCNY"}
    item, cache = {**holding("held", "2026-12-22"), "code": code, "name": row["name"]}, {code: entry("2026-12-21", anchor="hkHSTECH")}
    data = {"fund_list": [item], "results": [row], "_nav_log_view": {"funds": {}}}
    (shown,), _capture, _dates = api_service.project_valuation(data, cache, [item])
    assert {k: shown[k] for k in ("est_rate", "est_rate_low", "est_rate_high", "est_rate_band", "candidates", "fx_pair")} == dict.fromkeys(
        ("est_rate", "est_rate_low", "est_rate_high", "est_rate_band", "candidates", "fx_pair"))
    payload = fund_ops._build_positions_from_cache(cache, [item], data)
    assert payload["positions"][0]["is_today_real"] is False is shown["is_today_real"]
    monkeypatch.setattr(export_service, "get_monitor_result", lambda **_: data)
    monkeypatch.setattr(fund_ops, "build_positions_payload", lambda *a, **k: payload)
    _name, raw = export_service.export_positions_csv(object())
    (line,) = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
    assert (line["实时涨幅(%)"], line["今日真实"]) == ("", "否")


@pytest.mark.parametrize("quoted,shown", [("2026-12-22 12:00", None), ("2026-12-22 16:08", "locked")])
def test_official_echo_row_still_needs_a_closing_quote(monkeypatch, quoted, shown):
    """互认等已回显官方涨跌幅的行没有休市标记:指数停在昨天时同样只认带收盘报价的锁定值，官方涨跌幅照旧。"""
    now = datetime(2026, 12, 22, 18, 0, tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    code = "999302"
    row = {"code": code, "name": "示例恒生指数(QDII)A", "is_today_real": False, "anchor_code": "hkHSI", "region": "HK",
           "est_source": "官方", "est_rate": 0.56, "est_nav": "1.8", "est_time": "2026-12-21 16:08", "market_closed_today": None}
    snapshot = {"date": "20261222", "est_rate": 1.2, "est_nav": "1.8216", "est_source": "拟合(海外)", "est_time": quoted,
                "daily_est_pnl": "2.16"}
    item = {**holding("held", "2026-12-22"), "code": code, "name": row["name"]}
    out = fund_ops._build_positions_from_cache({code: entry("2026-12-21", anchor="hkHSI", snapshot=snapshot)}, [item], {
        "fund_list": [item], "results": [row], "_nav_log_view": {"funds": {}}})
    (position,) = out["positions"]
    assert (position["preview_kind"], position["est_rate"]) == (shown or "missing", 0.56)


@pytest.mark.parametrize("evidence,amount", [(None, None), ({"anchor": "hkHSI", "session_date": "20261221"}, None),
                                             ({"anchor": "hkHSTECH", "session_date": "20261222"}, None),
                                             ({"anchor": "hkHSI", "session_date": "20261222"}, 1.62)])
def test_booking_preview_accepts_a_stamp_made_from_todays_close(monkeypatch, evidence, amount):
    """快照被买卖清掉、引擎又回显官方时:只有按同一只指数当天收盘报价盖的展示章才能用来估入账。"""
    now, code = datetime(2026, 12, 22, 17, 0, tzinfo=BJT), "999302"
    row = {"code": code, "name": "示例恒生指数(QDII)A", "is_today_real": False, "anchor_code": "hkHSI", "est_source": "官方",
           "est_time": "2026-12-22 16:08", "est_rate": 0.56}
    stamp = {"rate": 0.9, "nav_date": "20261222", "display_rate": 0.9, "display_source": "拟合(海外)", "display_status": "recorded",
             "display_policy_version": _DISPLAY_POLICY_VERSION, **({"hk_close": evidence} if evidence else {})}
    item = {**holding("held", "2026-12-22"), "code": code, "name": row["name"]}
    position = {"code": code, "preview_kind": "missing", "preview_nav_date": "2026-12-22", "preview_daily_pnl": None}
    booking = build_preview([item], [position], {code: entry("2026-12-21", {"20261222": stamp}, anchor="hkHSI")}, {code: row},
                            {"booked_date": None, "per_code": {}}, {"funds": {}},
                            {code: {"lag": 0, "status": "identified", "sample_count": 10}}, now, "20261221", D("100"))
    assert booking["amount"] == (None if amount is None else pytest.approx(D(str(amount))))


@pytest.mark.parametrize("kind", ["held", "part", "cleared"])
@pytest.mark.parametrize("text,feed,quoted,shown", [
    ("2026-12-22 11:00", "none", "2026-12-21 16:08", None),        # 指数报价整个取不到，快照装的还是昨天的行情
    ("2026-12-22 16:30", "none", "2026-12-21 16:08", None),
    ("2026-12-22 11:00", "none", "2026-12-22 10:58", "live"),      # 刚断:快照自己的报价就是今天的
    ("2026-12-22 16:30", "none", "2026-12-22 16:08", "locked"),
    ("2026-12-22 11:00", "none", "2026-12-22 10:58:30", "live"),
    ("2026-12-22 11:00", "none", "2026-12-22 11:00", "live"),
    ("2026-12-22 11:00", "none", "2026-12-22", "live"),            # 行情只给了日期:证明得了是今天的
    ("2026-12-22 11:00", "none", "", None),                        # 说不清是哪天的行情:没写时刻、读不懂
    ("2026-12-22 11:00", "none", None, None),
    ("2026-12-22 11:00", "none", "2026-12-21", None),
    ("2026-12-22 11:00", "none", "2026-12-22 25:61", None),
    ("2026-12-22 11:00", "none", 202612221058, None),
    ("2026-12-22 11:00", "none", "2026-12-23 16:08", None),        # 比现在还晚的报价
    ("2026-12-22 11:00", "none", "2026-12-22 11:01", None),
    ("2026-12-22 11:00", "no_row", "", None),                      # 引擎这轮没给出这只:按缓存里登记的锚判断
    ("2026-12-22 11:00", "no_row", "2026-12-22 10:58", "live"),
    ("2026-12-22 15:30", "no_row", "2026-12-22 15:29", "live"),    # 实时 / 锁定也按港股收盘，不按 A 股
    ("2026-12-22 15:30", "no_anchor", "2026-12-22 15:29", "live"),
    ("2026-12-22 16:30", "no_anchor", "2026-12-22 16:08", "locked"),
    ("2026-12-24 13:30", "no_anchor", "2026-12-24 12:08", "locked"),
    ("2026-12-22 11:00", "no_anchor", "2026-12-21 16:08", None),
    ("2026-12-25 11:00", "none", "", "live"),                      # 今天港股不开市:不在这里判断
    ("2026-12-22 11:00", "own_index_stale", "2026-12-21 16:08", None),     # 恒指正常，自己跟的指数停在昨天
    ("2026-12-24 13:30", "own_index_stale", "2026-12-24 12:08", "locked"),     # 半日市按提前收盘时间
    ("2026-12-24 13:30", "own_index_stale", "2026-12-24 11:58", None),
    ("2026-12-24 13:30", "own_index_stale", "2026-12-24", None),               # 只有日期证明不了是收盘价
    ("2026-12-24 12:05", "own_index_stale", "2026-12-24 12:08", None),
    ("2026-12-22 09:40", "own_index_stale", "2026-12-21 16:08", "live"),   # 开盘缓冲内沿用原有判断
    ("2026-12-25 11:00", "own_index_stale", "2026-12-24 12:08", "live"),   # 日历说今天休市:不在这里判断
])
def test_hk_fund_without_todays_quote_is_missing(monkeypatch, text, feed, quoted, shown, kind):
    now = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    code, name, day = "999305", "示例恒生科技指数(QDII)A", text[:10]
    real = feed == "own_index_stale"
    row = {"code": code, "name": name, "is_today_real": real, "anchor_code": "hkHSTECH", "region": "HK",
           "est_source": "拟合(海外)" if real else "官方", "est_rate": 1.2 if real else 0.56,
           "est_nav": "1.8216" if real else "1.8", "market_closed_today": None,
           "est_time": ("2026-12-23 16:08" if day == "2026-12-24" else quoted) if real else None}
    snapshot = {"date": day.replace("-", ""), "est_rate": 1.2, "est_nav": "1.8216", "est_source": "拟合(海外)",
                "est_time": quoted, "daily_est_pnl": "2.16"}
    item = {**holding(kind, day), "code": code, "name": name}
    act_day = {"2026-12-25": "2026-12-24", "2026-12-24": "2026-12-23"}.get(day, "2026-12-21")
    stamped = {"rate": 1.2, "nav_date": day.replace("-", ""), "display_rate": 1.2, "display_source": "拟合(海外)",
               "display_status": "recorded", "display_policy_version": _DISPLAY_POLICY_VERSION}
    cached = {code: entry(act_day, {day.replace("-", ""): stamped}, anchor="hkHSTECH", snapshot=snapshot)}
    if feed == "no_anchor":
        row["anchor_code"] = None
    results = [] if feed == "no_row" else [row]
    out = fund_ops._build_positions_from_cache(cached, [item], {
        "fund_list": [item], "results": results, "_nav_log_view": {"funds": {}}})
    (position,) = out["positions"]
    assert position.get("preview_source", position["preview_kind"]) == (shown or "missing")
    assert position["preview_daily_pnl"] is None if shown is None else float(position["preview_daily_pnl"]) == pytest.approx(2.16)
    if kind != "cleared" and not real and day != "2026-12-25":
        assert position["is_today_real"] is False                   # 引擎没给出当天行情，就不能标「今日真实」
    # 入账日预览与持仓行同一结论
    rows = {r["code"]: daily_pnl_service.without_stale_quote(r, day.replace("-", ""), now.strftime("%H%M")) for r in results}
    booking = build_preview([item], out["positions"], cached, rows, {"booked_date": None, "per_code": {}}, {"funds": {}},
                            {code: {"lag": 0, "status": "identified", "sample_count": 10}}, now, "20261221", D("100"))
    assert (booking["amount"] is None) == (shown is None) == bool(booking["missing_count"])


@pytest.mark.parametrize("kind", ["held", "part", "cleared"])
@pytest.mark.parametrize("text,quoted,shown", [
    ("2026-12-22 11:00", "2026-12-21 16:08", None),       # 盘前拿上一交易日行情写下的
    ("2026-12-22 11:00", "2026-12-22 09:36", None),       # 指数仍停在昨天，这个时刻证明不了什么
    ("2026-12-22 16:30", "2026-12-22 09:36", None),
    ("2026-12-22 16:30", "", None),
    ("2026-12-22 16:30", "2026-12-22 16:08", "locked"),   # 带当天收盘报价的锁定值照常保留
])
def test_hk_snapshot_never_stands_in_for_a_stale_quote(monkeypatch, text, quoted, shown, kind):
    """开市断行情时，当天的旧快照不能顶成实时收益:持仓、卖出补差、清仓、入账日预览与估值列一致。"""
    from web.services import api_service
    now = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    monkeypatch.setattr(api_service, "today_bjt", now.date)
    monkeypatch.setattr(nav_alignment, "now_us_eastern", lambda: now.astimezone(ZoneInfo("America/New_York")))
    code, name = "999302", "示例恒生指数(QDII)A"
    row = {"code": code, "name": name, "is_today_real": False, "anchor_code": "hkHSI", "est_source": "拟合(海外)",
           "est_rate": 0.0, "est_nav": "1.8", "region": "HK", "market_closed_today": "港股"}
    snapshot = {"date": "20261222", "est_rate": 1.2, "est_nav": "1.8216", "est_source": "拟合(海外)", "est_time": quoted,
                "daily_est_pnl": "2.16"}
    stamped = {"rate": 1.2, "nav_date": "20261222", "display_rate": 1.2, "display_source": "拟合(海外)",
               "display_status": "recorded", "display_policy_version": _DISPLAY_POLICY_VERSION}
    cached = {**entry("2026-12-21", {"20261222": stamped}, anchor="hkHSI", snapshot=snapshot)}
    item, before = {**holding(kind, "2026-12-22"), "code": code, "name": name}, copy.deepcopy(cached)
    out = fund_ops._build_positions_from_cache({code: cached}, [item], {
        "fund_list": [item], "results": [row], "_nav_log_view": {"funds": {}}})
    (position,) = out["positions"]
    booking = build_preview([item], out["positions"], {code: cached},
                            {code: daily_pnl_service.without_stale_quote(row, "20261222", now.strftime("%H%M"))},
                            {"booked_date": None, "per_code": {}}, {"funds": {}},
                            {code: {"lag": 0, "status": "identified", "sample_count": 10}}, now, "20261221", D("100"))
    if shown is None:
        assert position["preview_daily_pnl"] is None and position["market_closed_today"] is None
        assert position["estimated_daily_pnl_status"] in ("echo_official", "cleared_today")
        assert position.get("preview_source", position["preview_kind"]) == "missing"
        assert booking["missing_count"] == 1 and position["booking_preview"]["reason"] == "target_estimate_missing"
    else:
        assert position.get("preview_source", position["preview_kind"]) == shown
        assert float(position["preview_daily_pnl"]) == pytest.approx(2.16)
        assert booking["missing_count"] == 0 and float(booking["amount"]) == pytest.approx(2.16)
    funds, _capture, _dates = api_service.project_valuation({"results": [row]}, {code: cached}, [item])
    assert funds[0]["est_rate"] is None and funds[0]["est_nav"] is None
    assert cached == before and row["market_closed_today"] == "港股"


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


@pytest.mark.parametrize("kind", ["held", "part", "cleared"])
@pytest.mark.parametrize("output", ["normal", "isolated", "absent"])
@pytest.mark.parametrize("text,anchor,quotes,quoted,shown", [
    ("2026-12-22 11:00", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 09:36", None),
    ("2026-12-22 12:30", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 09:36", None),         # 午休、收盘后没有「陈旧」标记，结论不变
    ("2026-12-22 16:30", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 09:36", None),
    ("2026-12-22 16:30", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 16:08", "locked"),     # 已核实的当日收盘报价照常保留
    ("2026-12-24 13:30", "hkHSI", {"hkHSI": "20261223"}, "2026-12-24 12:08", "locked"),     # 半日市按提前收盘时间
    ("2026-12-24 13:30", "hkHSI", {"hkHSI": "20261223"}, "2026-12-24 11:58", None),
    ("2026-12-22 11:00", "hkHSTECH", {"hkHSI": "20261222", "hkHSTECH": "20261221"}, "2026-12-22 09:36", None),
    ("2026-12-22 11:00", "hkHSTECH", {"hkHSI": "20261221"}, "2026-12-22 10:58", "live"),    # 恒指停住不等于别的港股指数也停住
    ("2026-12-22 11:00", "hkHSTECH", {"hkHSI": "20261221", "hkHSTECH": "20261222"}, "2026-12-22 10:58", "live"),
    ("2026-12-22 11:00", "hkHSI", {}, "2026-12-22 10:58", "live"),                          # 整个取不到:快照自己证明是今天的
    ("2026-12-22 11:00", "hkHSI", {}, "2026-12-21 16:08", None),
    ("2026-12-22 09:45", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 09:36", "live"),       # 开盘缓冲内
])
def test_missing_engine_row_still_knows_the_index_is_stale(monkeypatch, text, anchor, quotes, quoted, shown, output, kind):
    """估值出错被隔离、引擎这轮没给出这只:按缓存登记的指数和同一轮行情判断，与正常行同一结论。"""
    from web.services import api_service
    now = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    monkeypatch.setattr(api_service, "today_bjt", now.date)
    monkeypatch.setattr(nav_alignment, "now_us_eastern", lambda: now.astimezone(ZoneInfo("America/New_York")))
    code, name, day = "999302", "示例恒生指数(QDII)A", text[:10]
    prices = {qt: {"price": 100.0, "change_pct": 0.5, "date": quote_day} for qt, quote_day in quotes.items()}
    market_times = LiveMonitorEngine.market_times_from(prices, {}, now=now)
    snapshot = {"date": day.replace("-", ""), "est_rate": 1.2, "est_nav": "1.8216", "est_source": "拟合(海外)",
                "est_time": quoted, "daily_est_pnl": "2.16"}
    stamped = {"rate": 1.2, "nav_date": day.replace("-", ""), "display_rate": 1.2, "display_source": "拟合(海外)",
               "display_status": "recorded", "display_policy_version": _DISPLAY_POLICY_VERSION}
    act_day = "2026-12-23" if day == "2026-12-24" else "2026-12-21"
    cached = entry(act_day, {day.replace("-", ""): stamped}, anchor=anchor, snapshot=snapshot)
    item, before = {**holding(kind, day), "code": code, "name": name}, copy.deepcopy(cached)
    own_day = quotes.get(anchor)
    row = {"normal": {"code": code, "name": name, "region": "HK", "anchor_code": anchor, "is_today_real": False,
                      "est_source": "官方", "est_rate": 0.56, "est_nav": "1.8", "market_closed_today": None,
                      "est_time": f"{own_day[:4]}-{own_day[4:6]}-{own_day[6:]} 16:08" if own_day else None},
           "isolated": LiveMonitorEngine._degraded_row(item, cached, ValueError("虚构")), "absent": None}[output]
    results = [row] if row else []
    data = {"fund_list": [item], "results": results, "market_times": market_times, "_nav_log_view": {"funds": {}}}
    out = fund_ops._build_positions_from_cache({code: cached}, [item], data)
    (position,) = out["positions"]
    assert position.get("preview_source", position["preview_kind"]) == (shown or "missing")
    assert position["preview_daily_pnl"] is None if shown is None else float(position["preview_daily_pnl"]) == pytest.approx(2.16)
    if kind != "cleared":
        assert position["is_today_real"] is False and out["preview_missing_count"] == (shown is None)
    booking = build_preview([item], out["positions"], {code: cached}, {code: row} if row else {},
                            {"booked_date": None, "per_code": {}}, {"funds": {}},
                            {code: {"lag": 0, "status": "identified", "sample_count": 10}}, now, "20261221", D("100"))
    assert (booking["amount"] is None) == (shown is None) == bool(booking["missing_count"])
    funds, _capture, _dates = api_service.project_valuation(data, {code: cached}, [item])
    assert [fund["est_rate"] for fund in funds] == ([] if not row else [0.56] if output == "normal" else [None])
    assert cached == before and "_quote_stale" not in str(out)


@pytest.mark.parametrize("anchor", ["hkHSTECH", "hkHSCEI", "hkHSF"])
@pytest.mark.parametrize("hsi_day", ["20261221", "20261222", None])
def test_hk_fresh_index_survives_stale_hsi_from_engine_to_preview(monkeypatch, anchor, hsi_day):
    """只给本轮实际行情，由引擎生成估值和快照。恒指没跟上不能抹掉其它指数的当日报价。"""
    from web.services import api_service
    now = datetime(2026, 12, 22, 11, 0, tzinfo=BJT)
    monkeypatch.setattr("time.time", now.timestamp)
    code = "999302"
    item = {**holding("held", "2026-12-22"), "code": code, "name": "示例恒生指数(QDII)A",
            "shares": D("100"), "cost": D("1"), "total_cost": D("100")}
    cache = {code: entry("2026-12-21", anchor=anchor)}
    cache[code]["strategy"]["desc"] = "测试港股指数"
    prices = {anchor: {"price": 12345.6, "date": "20261222", "time": "1058", "change_pct": 1.2, "volume": 1}}
    if hsi_day:
        prices["hkHSI"] = {**prices[anchor], "date": hsi_day, "change_pct": 0.52}
    engine = LiveMonitorEngine()
    with clock_override(now), engine.cycle_scope():
        results = engine._estimate_cycle_results([item], cache, prices, {}, "20261222", {anchor, "hkHSI"},
                                                 {"HKDCNH": {"ts": now.timestamp(), "change_pct": 0.0}})
        (row,) = results
        assert row.get("is_today_real") and not row.get("market_closed_today")
        assert cache[code]["intraday_pnl_snapshot"]["est_time"] == "2026-12-22 10:58"
        times = engine.market_times_from(prices, {}, now=now)
        assert bool(times["hk"].get("quote_stale")) == (hsi_day == "20261221")
        data = {"fund_list": [item], "results": results, "_nav_log_view": {"funds": {}}, "market_times": times}
        (fund,), _, _ = api_service.project_valuation(data, cache, [item])
        assert (fund["est_rate"], fund["is_today_real"]) == (1.2, True)
        (position,) = fund_ops._build_positions_from_cache(cache, [item], data)["positions"]
        assert position["preview_kind"] == "live" and D(str(position["preview_daily_pnl"])) == D("2.16")
        booking = build_preview([item], [position], cache, {code: row}, {}, {"funds": {}},
                                {code: {"lag": 0, "status": "identified"}}, now, "20261221", D("100"))
        assert D(str(booking["amount"])) == D("2.16")


@pytest.mark.parametrize("day,expected", [("20261222", True), ("20261224", True), ("20261225", False)])
def test_own_hk_quote_only_overrides_stale_hsi_on_session_days(day, expected):
    now = datetime.strptime(day + "1100", "%Y%m%d%H%M").replace(tzinfo=BJT)
    prices = {"hkHSI": {"date": "20261221"}, "hkHSTECH": {"date": day}}
    assert LiveMonitorEngine._anchor_traded_today({"anchor": "hkHSTECH"}, prices, now_bjt=now) is expected


def test_verified_hk_replay_does_not_validate_a_different_intraday_snapshot():
    """回放行有收盘时间，旧收益快照只有早盘时间。预览须用回放行，不能借它的时间采信旧金额。"""
    now = datetime(2026, 12, 22, 22, 35, 30, tzinfo=BJT)
    code = "999302"
    item = {**holding("held", "2026-12-22"), "code": code, "name": "示例恒生指数(QDII)A"}
    row = {"code": code, "name": item["name"], "anchor_code": "hkHSTECH", "region": "HK",
           "is_today_real": True, "est_rate": 1.2, "est_nav": "1.8216", "est_time": "2026-12-22 22:35:20",
           "est_source": "拟合(海外)"}
    snapshot = {"date": "20261222", "est_rate": 2.0, "est_nav": "1.836", "est_source": "拟合(海外)",
                "est_time": "2026-12-22 09:36", "daily_est_pnl": "3.60"}
    cache = {code: entry("2026-12-21", anchor="hkHSTECH", snapshot=snapshot)}
    times = {"hk": {"quote_dates": {"hkHSTECH": "20261221"}}}
    with clock_override(now):
        data = {"fund_list": [item], "results": [row], "market_times": times, "_nav_log_view": {"funds": {}}}
        (position,) = fund_ops._build_positions_from_cache(cache, [item], data)["positions"]
    assert D(str(position["preview_daily_pnl"])) == D("2.16")
    assert "_quote_stale" not in str(position)


@pytest.mark.parametrize("day,tm,expected", [
    ("20261222", "1608", True), ("20261222", "2345", False), ("20261222", "2560", False),
    ("20261224", "1208", True), ("20261224", "1158", False),
])
def test_hk_close_stamp_needs_an_observed_quote(day, tm, expected):
    """尚未到的报价不能在待配槽留下收盘凭据，绕过持仓预览的时间校验。"""
    now = datetime.strptime(day + "2235", "%Y%m%d%H%M").replace(tzinfo=BJT)
    with clock_override(now):
        prices = {"hkHSTECH": {"date": day, "time": tm}}
        assert LiveMonitorEngine._hk_final_quote("hkHSTECH", prices, day) is expected


@pytest.mark.parametrize("kind", ["held", "part", "cleared"])
@pytest.mark.parametrize("text,anchor,quotes,quoted,shown", [
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 09:36", None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, None, None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, "", None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 25:60", None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22", None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 23:45", None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 22:35:01", None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 22:35:00", "locked"),
    ("2026-12-22 22:35", "hkHSTECH", {"hkHSTECH": "20261221"}, "2026-12-23 16:08", None),
    ("2026-12-24 22:35", "hkHSI", {"hkHSI": "20261223"}, "2026-12-24 12:00", "locked"),
    ("2026-12-22 23:50", "hkHSTECH", {"hkHSI": "20261222", "hkHSTECH": "20261221"}, "2026-12-22 09:36", None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261221"}, "2026-12-22 16:08", "locked"),     # 收盘后才停住:锁定值有收盘报价
    ("2026-12-24 22:35", "hkHSI", {"hkHSI": "20261223"}, "2026-12-24 12:08", "locked"),     # 半日市
    ("2026-12-24 22:35", "hkHSI", {"hkHSI": "20261223"}, "2026-12-24 11:58", None),
    ("2026-12-22 22:35", "hkHSI", {"hkHSI": "20261222"}, "2026-12-22 16:08", "locked"),     # 行情正常的晚上照旧
    ("2026-12-22 22:35", "hkHSTECH", {"hkHSI": "20261221"}, "2026-12-22 16:08", "locked"),
])
def test_evening_replay_of_a_morning_estimate_is_not_todays_result(monkeypatch, text, anchor, quotes, quoted, shown, kind):
    """美股盘中引擎把当天冻结的估值原样放出来(标着「今天」):指数当天早就停住时，早盘的值不能变回锁定收益。"""
    from web.services import api_service
    now = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: now)
    monkeypatch.setattr(api_service, "today_bjt", now.date)
    monkeypatch.setattr(nav_alignment, "now_us_eastern", lambda: now.astimezone(ZoneInfo("America/New_York")))
    code, name, day = "999302", "示例恒生指数(QDII)A", text[:10]
    prices = {qt: {"price": 100.0, "date": quote_day} for qt, quote_day in quotes.items()}
    snapshot = {"date": day.replace("-", ""), "est_rate": 1.2, "est_nav": "1.8216", "est_source": "拟合(海外)",
                "est_time": quoted, "daily_est_pnl": "2.16"}
    act_day = "2026-12-23" if day == "2026-12-24" else "2026-12-21"
    cached = entry(act_day, anchor=anchor, snapshot=snapshot)
    item = {**holding(kind, day), "code": code, "name": name}
    row = {"code": code, "name": name, "region": "HK", "anchor_code": anchor, "is_today_real": True, "est_source": "拟合(海外)",
           "est_rate": 1.2, "est_nav": "1.8216", "est_time": quoted, "market_closed_today": None}
    data = {"fund_list": [item], "results": [row], "_nav_log_view": {"funds": {}},
            "market_times": LiveMonitorEngine.market_times_from(prices, {}, now=now)}
    out = fund_ops._build_positions_from_cache({code: cached}, [item], data)
    (position,) = out["positions"]
    assert position.get("preview_source", position["preview_kind"]) == (shown or "missing")
    assert position["preview_daily_pnl"] is None if shown is None else float(position["preview_daily_pnl"]) == pytest.approx(2.16)
    assert position["is_today_real"] is (shown is not None)
    booking = build_preview([item], out["positions"], {code: cached}, {code: row}, {"booked_date": None, "per_code": {}},
                            {"funds": {}}, {code: {"lag": 0, "status": "identified", "sample_count": 10}}, now, "20261221", D("100"))
    assert (booking["amount"] is None) == (shown is None) == bool(booking["missing_count"])
    (fund,), _capture, _dates = api_service.project_valuation(data, {code: cached}, [item])
    assert (fund["est_rate"], fund["is_today_real"]) == ((1.2, True) if shown else (None, False))

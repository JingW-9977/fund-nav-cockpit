"""市场状态按交易日历判断：半日市、全日休市、行情陈旧与日历未覆盖(`monitor.market_times_from`)。"""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core import trading_calendar
from core.engine import monitor, quote_stream
from core.engine.monitor import LiveMonitorEngine
from core.timeutil import BJT
from core.valuation import nav_alignment, session_schedule
from web.services.dashboard_state import clock_bucket

CN_CODES = ("sh000001", "sz399001", "sz399006", "sh000688")


def at(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)


def quotes(cn=None, hk=None, us=None):
    out = {code: {"price": 1.0, "change_pct": 0.0, "date": cn} for code in CN_CODES if cn}
    if hk:
        out["hkHSI"] = {"price": 1.0, "change_pct": 0.0, "date": hk}
    if us:
        out |= {code: {"price": 1.0, "change_pct": 0.0, "date": us} for code in ("usIXIC", "usINX")}
    return out


def market_times(text, prices=None):
    return LiveMonitorEngine.market_times_from(prices or {}, {}, now=at(text))


def status(text, market, prices=None):
    return market_times(text, prices)[market]["status"]


@pytest.mark.parametrize("day", ["2026-12-24", "2026-12-31"])
@pytest.mark.parametrize("clock,expected", [("11:59", "交易中"), ("12:00", "已休市"), ("13:00", "已休市"), ("15:59", "已休市")])
def test_hong_kong_half_days(day, clock, expected):
    ymd = day.replace("-", "")
    for prices in ({}, quotes(ymd, ymd, ymd)):
        slot = market_times(f"{day} {clock}", prices)["hk"]
        assert slot["status"] == expected and "quote_stale" not in slot


@pytest.mark.parametrize("clock,expected,inflight", [("01:59", "交易中", "20261224"), ("02:00", "已休市", None),
                                                      ("04:59", "已休市", None)])
def test_us_early_close_ends_trading_and_inflight(clock, expected, inflight):
    now = at(f"2026-12-25 {clock}")
    assert status(f"2026-12-25 {clock}", "us", quotes("20261225", None, "20261224")) == expected
    assert nav_alignment.us_session_in_progress(now.astimezone(ZoneInfo("America/New_York"))) == inflight


@pytest.mark.parametrize("clock", ["10:00", "14:00"])
def test_a_share_new_year_is_closed_even_with_todays_quotes(clock):
    """休市日行情仍带当日时间戳时，以日历为准；所有市场都不算交易中，前端回到 300 秒档。"""
    times = market_times(f"2027-01-01 {clock}", quotes("20270101", "20270101", "20270101"))
    assert {times[m]["status"] for m in ("cn", "hk", "us", "jp")} == {"已休市"}
    assert times["is_trading_day"] is False
    assert times["next_trading_ts"] == at("2027-01-04 08:00").timestamp()      # 日股 09:00 JST


@pytest.mark.parametrize("text,market,expected", [
    ("2026-12-22 09:29", "cn", "已休市"), ("2026-12-22 09:30", "cn", "交易中"), ("2026-12-22 11:30", "cn", "午休"),
    ("2026-12-22 13:00", "cn", "交易中"), ("2026-12-22 15:00", "cn", "已休市"),
    ("2026-12-22 12:00", "hk", "午休"), ("2026-12-22 15:59", "hk", "交易中"), ("2026-12-22 16:00", "hk", "已休市"),
    ("2026-12-22 08:00", "jp", "交易中"), ("2026-12-22 10:30", "jp", "午休"), ("2026-12-22 14:30", "jp", "已休市"),
    ("2026-12-26 10:00", "cn", "已休市"), ("2026-12-26 10:00", "hk", "已休市"),
    ("2026-12-25 10:00", "hk", "已休市"), ("2026-12-25 10:00", "cn", "交易中"),       # 香港圣诞休市，内地开市
    ("2026-12-26 01:00", "us", "已休市"), ("2026-12-31 10:00", "jp", "已休市"),
    # 夏令时 21:30～04:00，冬令时 22:30～05:00
    ("2026-10-30 21:30", "us", "交易中"), ("2026-11-02 21:30", "us", "已休市"), ("2026-11-02 22:30", "us", "交易中"),
    ("2026-11-03 04:59", "us", "交易中"), ("2026-11-03 05:00", "us", "已休市"),
])
def test_ordinary_days_weekends_and_dst(text, market, expected):
    assert status(text, market) == expected


def test_markets_open_and_close_independently():
    times = market_times("2026-12-24 11:59")
    assert [times[m]["status"] for m in ("cn", "hk", "us", "jp")] == ["午休", "交易中", "已休市", "交易中"]
    # 日股勤劳感谢日休市，内地与香港照常
    times = market_times("2026-11-23 10:00")
    assert [times[m]["status"] for m in ("cn", "hk", "jp")] == ["交易中", "交易中", "已休市"]


def test_stale_quotes_on_a_trading_day_are_not_a_holiday():
    """已知正常交易日行情停在上一交易日:仍是交易中，另标行情陈旧；没有行情时不标。"""
    stale = quotes("20261221", "20261221", "20261221")
    times = market_times("2026-12-22 11:00", stale)
    assert [times[m]["status"] for m in ("cn", "hk")] == ["交易中", "交易中"]
    assert times["cn"]["quote_stale"] is times["hk"]["quote_stale"] is True and times["is_trading_day"] is True
    assert market_times("2026-12-22 23:30", stale)["us"] == {**market_times("2026-12-22 23:30", stale)["us"],
                                                             "status": "交易中", "quote_stale": True}
    assert "quote_stale" not in market_times("2026-12-22 09:35", stale)["hk"]          # 开盘缓冲内
    assert "quote_stale" not in market_times("2026-12-22 11:00")["hk"]                 # 行情缺失
    # 陈旧标记不进首页时钟桶，行情恢复与否不会让覆盖层被拒
    fresh = market_times("2026-12-22 11:00", quotes("20261222", "20261222"))
    assert clock_bucket(times) == clock_bucket(fresh)
    assert clock_bucket(market_times("2026-12-24 11:59")) != clock_bucket(market_times("2026-12-24 12:00"))


def test_uncovered_years_fall_back_without_assuming_closed(monkeypatch):
    monkeypatch.setattr(session_schedule, "_HK_FULL_CLOSE", {})
    monkeypatch.setattr(session_schedule, "_US_FULL_CLOSE", {})

    def uncovered(_day):
        raise NotImplementedError

    monkeypatch.setattr(trading_calendar, "is_trading_day", uncovered)
    assert monitor._exchange_open_day("cn", at("2026-12-22 10:00").date()) is None
    today, before = quotes("20261222", "20261222"), quotes("20261221", "20261221")
    for prices, expected in ((today, "交易中"), ({}, "交易中"), (before, "已休市")):
        times = market_times("2026-12-22 11:00", prices)
        assert [times[m]["status"] for m in ("cn", "hk")] == [expected] * 2
        assert "quote_stale" not in times["hk"]
    assert market_times("2026-12-22 09:40", before)["hk"]["status"] == "交易中"
    assert market_times("2026-12-22 11:00", today)["is_trading_day"] is True
    assert market_times("2026-12-22 11:00", before)["is_trading_day"] is False


@pytest.mark.parametrize("now,expected", [
    ("2026-12-24 12:30", "2026-12-24 13:00"),       # A 股下午开盘；港股半日市没有下午场
    ("2026-12-24 15:30", "2026-12-24 22:30"),
    ("2026-12-25 15:30", "2026-12-28 08:00"),       # 美股圣诞休市，接下来是周一日股
    ("2026-12-31 16:30", "2026-12-31 22:30"),
    ("2026-02-13 16:30", "2026-02-13 22:30"),
])
def test_next_session_skips_published_closures(now, expected):
    assert LiveMonitorEngine._next_session_start_ts(at(now)) == at(expected).timestamp()


def test_quote_sampling_window_keeps_its_buffer():
    """后台行情采集沿用原来的开收盘缓冲，不随展示状态缩短。"""
    for text in ("2026-12-24 13:00", "2027-01-01 10:00", "2026-12-22 16:10", "2026-12-22 09:20"):
        assert quote_stream.session_active(at(text)) is True


def test_hong_kong_slot_lists_only_quotes_that_arrived():
    """各港股指数这一轮的行情日:取不到的不列，不拿上次留下的回显冒充，别的市场也不带。"""
    prices = {"hkHSI": {"price": 1.0, "date": "20261221"}, "hkHSTECH": {"price": 1.0, "date": "20261222"},
              "hkHSCEI": {"price": 1.0}, "hkHSF": None, "usIXIC": {"price": 1.0, "date": "20261221"}}
    times = market_times("2026-12-22 11:00", prices)
    assert times["hk"]["quote_dates"] == {"hkHSI": "20261221", "hkHSTECH": "20261222"}
    assert "quote_dates" not in market_times("2026-12-22 11:00")["hk"]
    assert not any("quote_dates" in times[market] for market in ("cn", "us", "jp"))

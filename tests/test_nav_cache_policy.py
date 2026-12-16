"""v1.12.17 #18:官净内存缓存的容量与「已是此刻可能公布的最新净值就不再重抓」规则。"""
import time
from datetime import datetime

import pytest

from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.timeutil import BJT


def _bjt(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT)


def _records(nav_date):
    return [
        {"FSRQ": nav_date, "DWJZ": "1.1000", "LJJZ": "1.1000", "JZZZL": "0.50"},
        {"FSRQ": "2024-01-05", "DWJZ": "1.0945", "LJJZ": "1.0945", "JZZZL": "0.10"},
    ]


@pytest.fixture
def fetch_log(monkeypatch):
    """假官净接口:按 code 返回 nav_dates 里登记的净值日,记录每次真抓。"""
    state = {"calls": [], "nav_dates": {}}

    def fake(code, page_size=3):
        state["calls"].append(code)
        return _records(state["nav_dates"].get(code, "2026-10-12"))

    monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", fake)
    return state


def _at(monkeypatch, text):
    monkeypatch.setattr(monitor_mod, "_now_bjt", lambda: _bjt(text))
    monkeypatch.setattr(monitor_mod, "today_bjt", lambda: _bjt(text).date())


class TestLatestPublishableNavDate:
    @pytest.mark.parametrize("now, expected", [
        ("2026-10-12 15:00", "2026-10-12"),   # 交易日收盘后:当日净值可能已出
        ("2026-10-12 14:59", "2026-10-09"),   # 收盘前:最多是上一交易日(跨周末)
        ("2026-10-13 09:30", "2026-10-12"),
        ("2026-10-10 20:00", "2026-10-09"),   # 调休补班的周六不是交易所交易日
        ("2026-10-11 16:00", "2026-10-09"),
        ("2026-10-05 16:00", "2026-09-30"),   # 国庆长假中:节前最后一个交易日
        ("2026-10-08 10:00", "2026-09-30"),   # 节后首日收盘前
        ("2026-10-08 15:30", "2026-10-08"),
    ])
    def test_latest_closed_trading_day(self, now, expected):
        assert LiveMonitorEngine._latest_publishable_nav_date(_bjt(now)).isoformat() == expected

    @pytest.mark.parametrize("now, expected", [
        # 半年末 / 年末落在周末:基金另行披露该自然日净值,当天起就可能出现
        ("2024-06-30 12:00", "2024-06-30"),
        ("2024-07-01 10:00", "2024-06-30"),   # 节后首日收盘前仍在等 6-30 净值
        ("2024-07-01 15:30", "2024-07-01"),
        ("2023-12-31 09:00", "2023-12-31"),
        ("2024-01-01 16:00", "2023-12-31"),   # 元旦休市,跨年仍认上年 12-31
        ("2024-01-02 10:00", "2023-12-31"),
        ("2026-06-30 10:00", "2026-06-29"),   # 6-30 是交易日:按收盘规则,收盘前不提前
        ("2026-06-30 15:00", "2026-06-30"),
    ])
    def test_period_end_natural_day_nav(self, now, expected):
        assert LiveMonitorEngine._latest_publishable_nav_date(_bjt(now)).isoformat() == expected

    @pytest.mark.usefixtures("cn_calendar_coverage_2026")
    def test_uncovered_calendar_year_only_skips_weekends(self):
        # 中国交易日历(上游 + 覆盖层)固定只覆盖到 2026:2027 按周一到周五都算交易日,
        # 日期只会偏晚(多抓不少抓)
        assert LiveMonitorEngine._latest_publishable_nav_date(_bjt("2027-02-08 16:00")).isoformat() == "2027-02-08"
        assert LiveMonitorEngine._latest_publishable_nav_date(_bjt("2027-02-08 09:00")).isoformat() == "2027-02-05"

    def test_broken_calendar_falls_back_to_today(self, monkeypatch):
        monkeypatch.setattr(monitor_mod.trading_calendar, "is_trading_day", lambda day: False)
        assert LiveMonitorEngine._latest_publishable_nav_date(_bjt("2026-10-12 16:00")).isoformat() == "2026-10-12"


class TestNavCacheTtl:
    def _cached_engine(self, fetch_log, nav_date, age_seconds):
        fetch_log["nav_dates"]["000001"] = nav_date
        eng = LiveMonitorEngine()
        eng.get_actual_nav("000001")
        eng._nav_cache_ts["000001"] = time.time() - age_seconds
        fetch_log["calls"].clear()
        return eng

    @pytest.mark.parametrize("now, nav_date", [
        ("2026-10-12 21:00", "2026-10-12"),   # 当晚官净已出
        ("2026-10-13 10:00", "2026-10-12"),   # 白天手里已是上一交易日净值
        ("2026-10-10 12:00", "2026-10-09"),   # 周末手里是周五净值
        ("2026-10-06 12:00", "2026-09-30"),   # 长假手里是节前最后一个交易日净值
    ])
    def test_latest_publishable_nav_is_not_refetched(self, monkeypatch, fetch_log, now, nav_date):
        _at(monkeypatch, now)
        eng = self._cached_engine(fetch_log, nav_date, age_seconds=6 * 3600)
        assert eng.get_actual_nav("000001")["date"] == nav_date
        assert fetch_log["calls"] == []

    def test_long_ttl_still_refetches_once_a_day_for_corrections(self, monkeypatch, fetch_log):
        _at(monkeypatch, "2026-10-10 12:00")
        eng = self._cached_engine(fetch_log, "2026-10-09", age_seconds=24 * 3600 + 1)
        eng.get_actual_nav("000001")
        assert fetch_log["calls"] == ["000001"]

    @pytest.mark.parametrize("now, nav_date", [
        ("2024-06-30 12:00", "2024-06-28"),   # 半年末逢周末:自然日净值随时可能到
        ("2026-10-12 15:30", "2026-10-09"),   # 收盘后当日净值随时可能到
        ("2026-10-13 10:00", "2026-10-09"),   # 上一交易日净值还没到(晚披露 / QDII)
    ])
    def test_older_nav_waits_with_short_ttl(self, monkeypatch, fetch_log, now, nav_date):
        _at(monkeypatch, now)
        eng = self._cached_engine(fetch_log, nav_date, age_seconds=120)
        eng.get_actual_nav("000001")
        assert fetch_log["calls"] == []                        # 5 分钟内仍复用
        eng._nav_cache_ts["000001"] = time.time() - 301
        eng.get_actual_nav("000001")
        assert fetch_log["calls"] == ["000001"]                # 过 5 分钟重抓等新值

    @pytest.mark.parametrize("bad_day", ["", "2026-10-13", "2026x10x09"])
    def test_bad_date_throttles_without_caching_or_overwriting(self, monkeypatch, fetch_log, bad_day):
        _at(monkeypatch, "2026-10-12 21:00")
        now = 0
        monkeypatch.setattr(monitor_mod, "monotonic", lambda: now)
        engine = LiveMonitorEngine()
        code = "990889"
        fetch_log["nav_dates"][code] = bad_day
        old = {"date": "2026-10-09", "nav": "1.02"}
        assert engine.get_actual_nav(code, {code: {"actual": old}}) is old
        assert engine._nav_cache.get(code) is None
        now = 299
        assert engine.get_actual_nav(code) is None and fetch_log["calls"] == [code]
        now = 301
        fetch_log["nav_dates"][code] = "2026-10-12"
        assert engine.get_actual_nav(code)["date"] == "2026-10-12"
        assert fetch_log["calls"] == [code, code]


class TestCacheCapacity:
    def test_whole_instance_fits_without_round_to_round_eviction(self, monkeypatch, fetch_log):
        # 原上限 200:按固定顺序过 450 只时前面的被后面的挤掉,下一轮整轮重抓
        _at(monkeypatch, "2026-10-12 21:00")
        codes = [f"{i:06d}" for i in range(450)]
        eng = LiveMonitorEngine()
        for _ in range(2):
            for code in codes:
                eng.get_actual_nav(code)
        assert len(fetch_log["calls"]) == len(codes)

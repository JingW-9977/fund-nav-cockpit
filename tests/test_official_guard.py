'官净日期单调守卫。'
import logging
from datetime import date, datetime
from decimal import Decimal

import pytest

from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.timeutil import BJT
from core.valuation import official_guard as og

TODAY = date(2026, 10, 30)


def _act(day, nav="1.1000", base="1.0900", rate=0.92, **extra):
    act = {"date": day, "nav": Decimal(nav), "base_nav": Decimal(base), "rate": rate,
           "ljjz": Decimal(nav), "base_date": "2026-10-28"}
    act.update(extra)
    return act


# ── 纯函数 ──────────────────────────────────────────────────────────────────

class TestBasicValid:
    @pytest.mark.parametrize("actual, expected", [
        (_act("2026-10-30"), True),
        (_act("2026-10-30", rate=None), True),                 # rate 缺失是标签级问题
        (_act("20261030"), True),                              # 紧凑日期同样可解析
        (_act("2026-10-31"), False),                           # 未来日期
        (_act("2026-13-01"), False),                           # 不可解析
        (_act("2026-10-30", nav="0"), False),
        (_act("2026-10-30", nav="-1"), False),
        ({"date": "2026-10-30", "nav": float("inf")}, False),
        ({"date": "2026-10-30", "nav": "abc"}, False),
        ({"date": "2026-10-30", "nav": True}, False),
        (None, False),
        ("garbage", False),
    ])
    def test_cases(self, actual, expected):
        assert og.basic_valid(actual, TODAY) is expected


class TestDecide:
    def test_no_baseline_accepts(self):
        assert og.decide(None, _act("2026-10-29"), from_network=False, today=TODAY).accept
        assert og.decide("junk", _act("2026-10-29"), from_network=True, today=TODAY).accept

    def test_same_day_corrections_require_network(self):
        cur = _act("2026-10-29")
        for from_network in (True, False):
            assert og.decide(cur, _act("2026-10-30"), from_network=from_network, today=TODAY).accept
            assert og.decide(cur, dict(cur), from_network=from_network, today=TODAY).accept
            for changes in ({"nav": "1.1010"}, {"base": "1.0950"}, {"rate": -1}, {"nav_event": True}):
                updated = _act("2026-10-29", **changes)
                assert og.decide(cur, updated, from_network=from_network, today=TODAY).accept is from_network

    def test_process_cache_older_rejected_even_if_baseline_odd(self):
        got = og.decide(_act("2026-10-30"), _act("2026-10-29"), from_network=False, today=TODAY)
        assert (got.accept, got.reason) == (False, "process_cache_older_than_disk")
        # 来源不明(None 也按进程缓存规则)由调用方映射为 from_network=False;基线未来日期也不解除 ①
        got = og.decide(_act("2026-10-31"), _act("2026-10-29"), from_network=False, today=TODAY)
        assert not got.accept

    def test_network_older_rejected_when_baseline_basically_valid(self):
        got = og.decide(_act("2026-10-30"), _act("2026-10-29"), from_network=True, today=TODAY)
        assert (got.accept, got.reason) == (False, "network_older_than_disk")

    def test_network_corrects_future_dated_baseline(self):
        got = og.decide(_act("2026-10-31"), _act("2026-10-30"), from_network=True, today=TODAY)
        assert (got.accept, got.reason) == (True, "baseline_invalid_corrected")

    def test_network_corrects_nonpositive_nav_baseline(self):
        got = og.decide(_act("2026-10-30", nav="0"), _act("2026-10-29"), from_network=True, today=TODAY)
        assert got.accept and got.reason == "baseline_invalid_corrected"

    def test_label_level_failures_do_not_lift_guard(self):
        # A1:rate=None;B1:标签被判离群(记在 entry 的 official_rate_rejected,actual 本身不变)—— 两者都不解除守卫
        for baseline in (_act("2026-10-30", rate=None), _act("2026-10-30", rate=float("nan")),
                         _act("2026-10-30", **{"official_rate_rejected": [{"date": "2026-10-30", "rule": "B1"}]})):
            got = og.decide(baseline, _act("2026-10-29"), from_network=True, today=TODAY)
            assert not got.accept, baseline

    @pytest.mark.parametrize("bad", ["", None, "2026x10x30", "2026-10-31", "2026-02-30"])
    def test_invalid_candidate_cannot_replace_or_initialize(self, bad):
        for current in (None, _act("2026-10-29")):
            for network in (True, False):
                assert not og.decide(current, _act(bad), from_network=network, today=TODAY).accept

    def test_invalid_baseline_can_be_repaired(self):
        assert og.decide(_act(None), _act("2026-10-29"), from_network=False, today=TODAY).reason == "baseline_date_unparseable"


# ── 引擎接入 ────────────────────────────────────────────────────────────────

class TestApplyOfficialCandidate:
    def _engine(self):
        eng = LiveMonitorEngine()
        eng._nav_cache["000001"] = _act("2026-10-29")
        eng._nav_cache_ts["000001"] = 1.0
        return eng

    def test_process_cache_older_than_disk_is_not_written_back_and_evicted(self, caplog):
        eng = self._engine()
        disk = _act("2026-10-30")
        cache = {"000001": {"actual": dict(disk), "actual_ts": 100.0}}
        latest = {}
        with caplog.at_level(logging.WARNING, logger=monitor_mod.logger.name):
            ok = eng._apply_official_candidate(cache, "000001", _act("2026-10-29"), og.SOURCE_PROCESS_CACHE, TODAY, latest)
        assert ok is False
        assert cache["000001"]["actual"] == disk and cache["000001"]["actual_ts"] == 100.0
        assert latest == {"000001": disk}                       # 观测拿盘上值,不记倒退
        assert "000001" not in eng._nav_cache and "000001" not in eng._nav_cache_ts
        assert sum("官净日期守卫拒绝写回" in r.message for r in caplog.records) == 1

    def test_warning_is_deduplicated_per_code_and_key(self, caplog):
        eng = self._engine()
        cache = {"000001": {"actual": _act("2026-10-30")}}
        with caplog.at_level(logging.WARNING, logger=monitor_mod.logger.name):
            for _ in range(3):
                eng._apply_official_candidate(cache, "000001", _act("2026-10-29"), og.SOURCE_NETWORK, TODAY, {})
            eng._apply_official_candidate(cache, "000001", _act("2026-10-28"), og.SOURCE_NETWORK, TODAY, {})
        assert sum("官净日期守卫拒绝写回" in r.message for r in caplog.records) == 2

    def test_network_older_than_valid_disk_rejected_even_when_rate_missing(self):
        eng = self._engine()
        cache = {"000001": {"actual": _act("2026-10-30", rate=None)}}
        latest = {}
        assert eng._apply_official_candidate(cache, "000001", _act("2026-10-29"), og.SOURCE_NETWORK, TODAY, latest) is False
        assert cache["000001"]["actual"]["date"] == "2026-10-30" and cache["000001"]["actual"]["rate"] is None
        assert "000001" in eng._nav_cache                       # 网络来源的拒绝不动进程缓存

    @pytest.mark.parametrize("candidate", [_act("2026-10-29"), "bad", None])
    def test_invalid_disk_is_not_forwarded_on_rejection(self, candidate):
        eng = self._engine()
        disk = _act("2026-10-31")
        cache = {"000001": {"actual": disk}}
        latest = {}
        assert not eng._apply_official_candidate(cache, "000001", candidate, og.SOURCE_DISK_FALLBACK, TODAY, latest)
        assert latest == {}
        assert cache["000001"]["actual"] is disk

    def test_network_corrects_future_dated_disk_value(self):
        eng = self._engine()
        cache = {"000001": {"actual": _act("2026-10-31"), "actual_ts": 1.0}}
        latest = {}
        fixed = _act("2026-10-30")
        assert eng._apply_official_candidate(cache, "000001", fixed, og.SOURCE_NETWORK, TODAY, latest) is True
        assert cache["000001"]["actual"] == fixed and latest == {"000001": fixed}
        assert cache["000001"]["actual_ts"] > 1.0

    def test_same_day_revision_and_newer_day_write_back(self):
        eng = self._engine()
        cache = {"000001": {"actual": _act("2026-10-29")}}
        latest = {}
        revised = _act("2026-10-29", nav="1.1010")
        assert eng._apply_official_candidate(cache, "000001", revised, og.SOURCE_NETWORK, TODAY, latest)
        for source in (og.SOURCE_PROCESS_CACHE, None):
            assert not eng._apply_official_candidate(cache, "000001", _act("2026-10-29"), source, TODAY, latest)
            assert latest["000001"] == revised
            assert "000001" not in eng._nav_cache
        assert cache["000001"]["actual"] == revised
        newer = _act("2026-10-30")
        assert eng._apply_official_candidate(cache, "000001", newer, None, TODAY, latest)
        assert cache["000001"]["actual"] == newer and latest["000001"] == newer

    def test_expiry_and_missing_cache_do_not_lose_date_floor(self, tmp_path, monkeypatch):
        from core import config

        monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
        engine, latest = self._engine(), {}
        code = "990801"
        old, new = _act("2026-10-29"), _act("2026-10-30")
        config.save_cache({code: {"actual": new, "actual_ts": 1}})
        cache = config.load_cache_view((code,))
        assert code not in cache
        apply = engine._apply_official_candidate
        assert not apply(cache, code, old, og.SOURCE_NETWORK, TODAY, latest, index={})
        assert not latest and code not in cache
        assert config.load_cache_raw_view((code,))[code]["actual"]["date"] == new["date"]
        assert apply(cache, code, new, og.SOURCE_NETWORK, TODAY, latest, index={})
        assert cache[code]["actual"] == new
        stale = {"actual": old}
        latest.clear()
        index = {code: ("2026-10-30", {})}
        assert not apply({code: stale}, code, old, og.SOURCE_DISK_FALLBACK, TODAY, latest, index=index)
        assert not latest and stale == {"actual": old}  # 留作展示，不能续期或送去入账
        assert engine._cycle_reference_nav[code] == old
        assert apply({code: stale}, code, new, og.SOURCE_NETWORK, TODAY, latest, index=index)

    def test_no_baseline_writes_through(self):
        eng = self._engine()
        cache = {}
        latest = {}
        act = _act("2026-10-29")
        assert eng._apply_official_candidate(cache, "000001", act, None, TODAY, latest)
        assert cache["000001"]["actual"] == act and latest == {"000001": act}


class TestNavWorkerSource:
    def test_worker_marks_network_then_process_cache_then_disk_fallback(self, monkeypatch):
        calls = []

        def fake(code, page_size=3):
            calls.append(code)
            return [
                {"FSRQ": "2026-10-29", "DWJZ": "1.1000", "LJJZ": "1.1000", "JZZZL": "0.50"},
                {"FSRQ": "2026-10-28", "DWJZ": "1.0945", "LJJZ": "1.0945", "JZZZL": "0.10"},
            ]

        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", fake)
        monkeypatch.setattr(monitor_mod, "_now_bjt", lambda: datetime(2026, 10, 30, 10, 0, tzinfo=BJT))
        eng = LiveMonitorEngine()
        cache = {}
        code, act, source = eng._fetch_nav_worker("000001", cache)
        assert (code, act["date"], source) == ("000001", "2026-10-29", og.SOURCE_NETWORK)
        code, act2, source = eng._fetch_nav_worker("000001", cache)
        assert source == og.SOURCE_PROCESS_CACHE and act2 is act and calls == ["000001"]
        # 进程缓存逐出 + 上游异常 → 回退盘上值
        del eng._nav_cache["000001"]
        del eng._nav_cache_ts["000001"]
        monkeypatch.setattr(monitor_mod.FETCHER, "get_nav_raw", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
        disk = _act("2026-10-30")
        code, act3, source = eng._fetch_nav_worker("000001", {"000001": {"actual": disk}})
        assert act3 is disk and source == og.SOURCE_DISK_FALLBACK
        # worker 只在自己的作用域内设置来源,退出即还原调用方原值(直接调 get_actual_nav 的残留不归它管)
        token = monitor_mod._NAV_SOURCE.set("sentinel")
        try:
            eng._fetch_nav_worker("000001", {"000001": {"actual": disk}})
            assert monitor_mod._NAV_SOURCE.get() == "sentinel"
        finally:
            monitor_mod._NAV_SOURCE.reset(token)

    def test_patched_get_actual_nav_yields_unknown_source(self, monkeypatch):
        eng = LiveMonitorEngine()
        monkeypatch.setattr(eng, "get_actual_nav", lambda code, cache=None: _act("2026-10-29"))
        code, act, source = eng._fetch_nav_worker("000001", {})
        assert act["date"] == "2026-10-29" and source is None

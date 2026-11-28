"""首页「永不重建」阶段 A1(v1.13.0):纯计算抽取的差分测试骨架。

方案见 docs/DASHBOARD_STORAGE.md「4.2 纯计算接口」。这里钉住抽取本身「行为逐位同今」:
① `estimate_rows(EstimateInputs)` 与 `_estimate_cycle_results(...)` 同输入逐字段相等;`now_bjt=None` 走实时钟,
   给钟时整段估值内 `today_bjt()` 被钉死(intraday 快照日期取钉死日),退出即还原;
② `market_times_from(prices, gold, now=)` 与 `_compute_market_times(prices)` 在同一时钟、同一黄金行情下逐字段相等,
   纯函数不抓黄金;`now=None` 仍按各市场各取一次本地钟(测试 patch `monitor.datetime` 的老路径不变);
③ `peek_fx_rates` / `peek_gold_prices` 零网络,返回 `(缓存, ts)`,缓存部分与 `fetch_*` 命中 TTL 的返回相同;
④ `project_valuation` 不记展示证据,`get_valuation_payload` = 投影 + 记录 的拼装;`project_positions` 在 cache-only 闸内,
   aux 缺失抛 CacheOnlyMiss、不触网,aux 齐备时与 `build_positions_payload` 相等;`cycle_scope` 重置累加器、沿用篮子视图、退出还原。
后续阶段(状态机 / 事件序列)的差分用例追加在本文件。
"""
import copy
import time
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from core import funds_schema, timeutil
from core.engine import fx_rates as fx_mod
from core.engine import gold as gold_mod
from core.engine.monitor import EstimateInputs, LiveMonitorEngine
from tests.store_helpers import FakeStore
from tests.test_estimate_isolation import _engine, _entry, _item, _ok_row
from web import cache_only, fund_ops
from web.services import api_service

BJT = timezone(timedelta(hours=8))


def _boom(*_args, **_kwargs):
    raise AssertionError("纯计算路径不得走到这里")


def _inputs(fund_list, cache, now=None):
    return EstimateInputs(fund_list=fund_list, cache=cache, prices={}, bond_avg={},
                          max_price_date="20260918", is_overseas_keys=set(), fx_rates={}, now_bjt=now)


# ── ① 时钟注入与估值入口 ──────────────────────────────────────────────────────

class TestClockOverride:
    def test_pins_now_and_today_inside_only(self):
        pinned = datetime(2026, 10, 30, 18, 0, tzinfo=timezone.utc)   # = 10-31 02:00 BJT
        with timeutil.clock_override(pinned):
            assert timeutil.now_bjt() == pinned.astimezone(timeutil.BJT)
            assert timeutil.today_bjt() == date(2026, 10, 31)
        assert abs((timeutil.now_bjt() - datetime.now(timeutil.BJT)).total_seconds()) < 5

    def test_none_is_noop_and_naive_rejected(self):
        with timeutil.clock_override(None):
            assert abs((timeutil.now_bjt() - datetime.now(timeutil.BJT)).total_seconds()) < 5
        with pytest.raises(ValueError):
            with timeutil.clock_override(datetime(2026, 1, 1)):
                pass

    def test_nested_override_restores_outer(self):
        outer = datetime(2026, 1, 1, 12, 0, tzinfo=BJT)
        inner = datetime(2026, 2, 2, 12, 0, tzinfo=BJT)
        with timeutil.clock_override(outer):
            with timeutil.clock_override(inner):
                assert timeutil.today_bjt() == date(2026, 2, 2)
            assert timeutil.today_bjt() == date(2026, 1, 1)


class TestEstimateRows:
    def test_matches_cycle_results_on_same_inputs(self):
        funds = [_item("A"), _item("B"), _item("C")]
        eng = _engine(fail_codes=("B",))
        cache_direct = {"A": _entry(), "B": _entry(), "C": _entry()}
        cache_via = copy.deepcopy(cache_direct)
        with eng.cycle_scope():
            direct = eng._estimate_cycle_results(funds, cache_direct, {}, {}, "20260918", set(), {})
            direct_failed = list(eng._cycle_estimate_failures)
        with eng.cycle_scope():
            via = eng.estimate_rows(_inputs(funds, cache_via))
            via_failed = list(eng._cycle_estimate_failures)
        assert via == direct
        assert cache_via == cache_direct
        assert via_failed == direct_failed == ["B"]

    def test_pinned_clock_reaches_intraday_snapshot_and_restores(self):
        eng = LiveMonitorEngine()
        eng._estimate_fund = lambda item, *a, **k: dict(_ok_row(item), is_today_real=True, est_source="实时估值")
        cache = {"A": _entry()}
        pinned = datetime(2026, 1, 2, 10, 30, tzinfo=BJT)
        with eng.cycle_scope():
            rows = eng.estimate_rows(_inputs([_item("A")], cache, now=pinned))
        assert rows[0]["is_today_real"] is True
        assert cache["A"]["intraday_pnl_snapshot"]["date"] == "20260102"
        assert timeutil.today_bjt() != date(2026, 1, 2)

    def test_summarize_rows_matches_run_monitor_summary_block(self):
        eng = LiveMonitorEngine()
        rows = [_ok_row(_item("A")), _ok_row(_item("B"))]
        manual_rows = copy.deepcopy(rows)
        expected = eng.compute_summary(manual_rows)
        eng.decorate_contribution(manual_rows, expected["total_est_pnl"])
        expected["estimate_failed"] = ["Z"]
        got = eng.summarize_rows(rows, ["Z"])
        assert got == expected
        assert rows == manual_rows
        assert "estimate_failed" not in eng.summarize_rows(copy.deepcopy(rows), [])


class TestCycleScope:
    def test_seed_maps_shared_accumulators_reset_and_restored(self):
        eng = LiveMonitorEngine()
        holding = {"A": [{"code": "600000", "weight": 1.0}]}
        seed = {"holding": holding, "observations": ["stale"], "estimate_failures": ["Z"],
                "fx_recovery_meta": {("A", "20261030"): {"ts": 1}},
                "official_dates": {"A": {"2026-09-17"}}}
        # 构造函数就地给 _cycle_holding_map 赋空 dict,会在构造线程留下一份 {"holding": {}} 上下文(既有行为);
        # 这里只钉「scope 退出后回到进入前的那份」。
        baseline = eng.cycle_state_snapshot()
        with eng.cycle_scope(seed):
            assert eng._cycle_holding_map is holding
            assert eng._cycle_known_official_dates == {"A": {"2026-09-17"}}
            assert eng._cycle_replay_observations == [] and eng._cycle_estimate_failures == []
            assert eng._cycle_fx_recovery_meta == {}
            eng._cycle_fx_recovery_meta[("B", "20261030")] = {"ts": 2}
            assert set(seed["fx_recovery_meta"]) == {("A", "20261030")}
            eng._cycle_estimate_failures.append("A")
            snap = eng.cycle_state_snapshot()
            assert snap["holding"] is holding and snap["estimate_failures"] == ["A"]
        assert eng.cycle_state_snapshot() == baseline
        assert seed["observations"] == ["stale"]      # seed 本身不被改写

    def test_estimation_retry_drops_first_attempt_fx_metadata(self):
        eng = LiveMonitorEngine()
        with eng.cycle_scope():
            eng._cycle_fx_recovery_meta[("A", "20261030")] = {"ts": 1}
            eng._estimate_cycle_results([], {}, {}, {}, "", set(), {})
            assert eng._cycle_fx_recovery_meta == {}

    def test_snapshot_without_any_context_is_empty(self):
        eng = LiveMonitorEngine()
        token = eng._cycle_context.set(None)
        try:
            assert eng.cycle_state_snapshot() == {}
        finally:
            eng._cycle_context.reset(token)

    def test_scope_inside_run_context_does_not_leak(self):
        eng = LiveMonitorEngine()
        token = eng._cycle_context.set({"estimate_failures": ["outer"]})
        try:
            with eng.cycle_scope():
                eng._cycle_estimate_failures.append("inner")
            assert eng._cycle_estimate_failures == ["outer"]
        finally:
            eng._cycle_context.reset(token)


# ── ② 市场状态纯函数 ──────────────────────────────────────────────────────────

_PRICES = {
    "sh000001": {"price": 3000.0, "change_pct": 0.5, "date": "20260526"},
    "sz399001": {"price": 9000.0, "change_pct": -0.2, "date": "20260526"},
    "hkHSI": {"price": 20000.0, "change_pct": 0.1, "date": "20260526"},
    "usIXIC": {"price": 15000.0, "change_pct": 0.3, "date": "20260526"},
    "usINX": {"price": 5000.0, "change_pct": 0.2, "date": "20260526"},
}
_GOLD = {
    "sh518880": {"name": "黄金ETF", "price": 5.5, "change_pct": 0.1, "date": "20260526"},
    "hf_XAU": {"name": "伦敦金", "price": 2400.0, "change_pct": -0.4, "date": "20260526"},
}


class TestMarketTimesFrom:
    @pytest.mark.parametrize("fixed", [
        datetime(2026, 5, 26, 10, 0, tzinfo=BJT),    # A 股交易中、美股休盘
        datetime(2026, 5, 26, 22, 30, tzinfo=BJT),   # 美股交易中
        datetime(2026, 5, 23, 10, 0, tzinfo=BJT),    # 周六
    ])
    def test_equals_legacy_under_same_clock_and_gold(self, fixed):
        def fake_now(tz=None):
            return fixed.astimezone(tz) if tz is not None else fixed

        with patch("core.engine.monitor.datetime") as mdt, \
                patch("core.engine.monitor.gold_mod.fetch_gold_prices_versioned", return_value=(dict(_GOLD), 123.0)) as fetch:
            mdt.now.side_effect = fake_now
            legacy = LiveMonitorEngine._compute_market_times(dict(_PRICES))
            same_clock_default = LiveMonitorEngine.market_times_from(dict(_PRICES), dict(_GOLD))
        assert fetch.call_count == 1
        with patch("core.engine.monitor.gold_mod.fetch_gold_prices_versioned", side_effect=_boom):
            pure = LiveMonitorEngine.market_times_from(dict(_PRICES), dict(_GOLD), now=fixed)
        assert pure == legacy == same_clock_default
        assert pure["as_of"] == fixed.isoformat(timespec="seconds")
        assert pure["gold"]["indices"][0]["price"] == 5.5

    def test_injected_clock_is_one_instant_for_all_markets(self):
        fixed = datetime(2026, 5, 26, 21, 35, tzinfo=BJT)
        mt = LiveMonitorEngine.market_times_from(dict(_PRICES), {}, now=fixed)
        assert mt["cn"]["status"] == "已休市"
        assert mt["us"]["text"] == "交易中 09:35"          # 21:35 BJT = 09:35 美东(夏令时)
        assert mt["jp"]["text"] == "已休市"
        assert mt["as_of"] == fixed.isoformat(timespec="seconds")
        assert mt["is_trading_day"] is True


# ── ②b 统一时钟贯穿投影(Review R1 P2):美东钟与 monitor 回退钟都由注入时钟派生 ──────────

class TestUnifiedClock:
    def test_us_eastern_clock_follows_override_across_close_boundary(self):
        from core.valuation import nav_alignment
        from core.engine import monitor as monitor_mod
        before = datetime(2026, 10, 30, 3, 59, 59, tzinfo=BJT)    # = 10-29 15:59:59 EDT,美股仍在盘中
        after = datetime(2026, 10, 30, 4, 0, 1, tzinfo=BJT)       # = 10-29 16:00:01 EDT,已收盘
        with timeutil.clock_override(before):
            et = nav_alignment.now_us_eastern()
            assert (et.date().isoformat(), et.hour, et.minute, et.second) == ("2026-10-29", 15, 59, 59)
            assert LiveMonitorEngine._us_in_session() is True
            assert monitor_mod._us_now_aware() == et
            closed_before = nav_alignment.last_closed_us_session(et)
        with timeutil.clock_override(after):
            et = nav_alignment.now_us_eastern()
            assert (et.hour, et.minute, et.second) == (16, 0, 1)
            assert LiveMonitorEngine._us_in_session() is False
            closed_after = nav_alignment.last_closed_us_session(et)
        assert closed_before != closed_after                        # 场次判定随同一只钟切换,不会各判各的

    def test_monitor_fallback_clocks_derive_from_injected_bjt(self, monkeypatch):
        from core.engine import monitor as monitor_mod
        fixed = datetime(2026, 10, 30, 22, 30, tzinfo=BJT)           # 10:30 EDT
        monkeypatch.setattr(monitor_mod, "_now_bjt", lambda: fixed)
        assert monitor_mod._bjt_now_aware() == fixed
        assert monitor_mod._us_now_aware().strftime("%H%M") == "1030"
        assert LiveMonitorEngine._us_in_session() is True
        monkeypatch.setattr(monitor_mod, "_now_bjt", lambda: datetime(2026, 10, 30, 22, 30))   # naive 注入也补 BJT
        assert monitor_mod._bjt_now_aware().tzinfo is not None
        assert monitor_mod._us_now_aware().strftime("%H%M") == "1030"


# ── ③ FX / 黄金只读窥视 ──────────────────────────────────────────────────────

class TestPeek:
    def test_peek_fx_rates_reads_cache_without_network(self, monkeypatch):
        now = time.time()
        fresh = {"price": 7.1035, "prev_close": 7.1, "change_pct": 0.05, "ts": now - 30}
        stale = {"price": 0.91, "prev_close": 0.9, "change_pct": 1.0, "ts": now - 3600}
        monkeypatch.setattr(fx_mod, "_FX_CACHE", {"data": {"USDCNH": fresh, "HKDCNH": stale},
                                                   "ts": now - 30, "last_fail_ts": 0.0})
        monkeypatch.setattr(fx_mod, "_refresh_fx_locked", _boom)
        rates, ts = fx_mod.peek_fx_rates()
        assert rates == {"USDCNH": fresh} and ts == now - 30
        assert rates == fx_mod.fetch_fx_rates()
        rates["USDCNH"]["price"] = 0.0                     # 返回的是副本
        assert fx_mod._FX_CACHE["data"]["USDCNH"]["price"] == 7.1035

    def test_paired_cache_reader_takes_one_reference_even_if_refresh_lands_mid_read(self, monkeypatch):
        """Review R2 P2:读者只读 `view` 一个引用 —— 刷新恰好落在读者取到引用之后完成,也只会拿到旧对或新对,绝不拼接。"""
        now = time.time()
        old = {"USDCNH": {"price": 7.0, "prev_close": 7.0, "change_pct": 0.1, "ts": now - 30}}
        new = {"USDCNH": {"price": 7.2, "prev_close": 7.0, "change_pct": 2.8, "ts": now}}

        class Racy(fx_mod._PairedCache):
            def get(self, key, default=None):
                view = dict.get(self, key, default)
                if key == "view" and dict.get(self, "ts") == now - 30:
                    self.set_pair(new, now)                 # 后台刷新在读者拿到引用后立刻完成
                return view

        cache = Racy({"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
        cache.set_pair(old, now - 30)
        monkeypatch.setattr(fx_mod, "_FX_CACHE", cache)
        rates, ts = fx_mod.peek_fx_rates()
        assert (rates["USDCNH"]["change_pct"], ts) == (0.1, now - 30)      # 旧对,不是「旧涨幅 + 新版本」
        assert cache["data"] is new and cache["ts"] == now                  # 刷新确实已落
        rates, ts = fx_mod.peek_fx_rates()
        assert (rates["USDCNH"]["change_pct"], ts) == (2.8, now)            # 下一次读到新对
        assert fx_mod.fetch_fx_rates_versioned() == fx_mod.peek_fx_rates()

    def test_paired_cache_has_view_from_construction_so_first_refresh_cannot_splice(self, monkeypatch):
        """Review R3 P2:dict 构造器不走 __setitem__;构造时补上 view,首次刷新落在读取中途也只会得到旧空对。"""
        now = time.time()
        new = {"USDCNH": {"price": 7.2, "prev_close": 7.0, "change_pct": 2.8, "ts": now}}

        class Racy(fx_mod._PairedCache):
            def get(self, key, default=None):
                view = dict.get(self, key, default)
                if key == "view" and not dict.get(self, "data"):
                    self.set_pair(new, now)                 # 首次刷新恰在读者取到引用之后完成
                return view

        cache = Racy({"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
        assert cache["view"] == {"data": {}, "ts": 0.0}          # 构造即有配对视图
        monkeypatch.setattr(fx_mod, "_FX_CACHE", cache)
        assert fx_mod.peek_fx_rates() == ({}, 0.0)               # 旧空对,不是「{} + 新版本」
        assert fx_mod.peek_fx_rates()[1] == now
        gold_cache = gold_mod._PairedCache({"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
        assert gold_cache["view"] == {"data": {}, "ts": 0.0}
        assert isinstance(fx_mod._FX_CACHE, dict) and "view" in gold_mod._GOLD_PRICE_CACHE

    def test_paired_cache_keeps_per_key_writes_compatible(self, monkeypatch):
        """测试 / 旧代码直接改 data / ts(含 monkeypatch.setitem)→ view 随之重建;整体换成普通 dict → 退回逐键读。"""
        now = time.time()
        cache = fx_mod._PairedCache({"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
        monkeypatch.setattr(fx_mod, "_FX_CACHE", cache)
        monkeypatch.setitem(cache, "data", {"USDCNH": {"price": 7.1, "change_pct": 0.5, "ts": now - 5}})
        monkeypatch.setitem(cache, "ts", now - 5)
        assert fx_mod.peek_fx_rates() == ({"USDCNH": {"price": 7.1, "change_pct": 0.5, "ts": now - 5}}, now - 5)
        plain = {"data": {"USDCNH": {"price": 7.3, "change_pct": 0.7, "ts": now - 1}}, "ts": now - 1, "last_fail_ts": 0.0}
        monkeypatch.setattr(fx_mod, "_FX_CACHE", plain)
        assert fx_mod.peek_fx_rates()[1] == now - 1
        fx_mod._store_fx({"USDCNH": {"price": 7.4, "change_pct": 0.9, "ts": now}}, now)
        assert plain["view"]["ts"] == now and fx_mod.peek_fx_rates()[1] == now

    def test_gold_paired_cache_same_semantics(self, monkeypatch):
        now = time.time()
        old = {"hf_XAU": {"name": "伦敦金", "price": 2300.0}}
        new = {"hf_XAU": {"name": "伦敦金", "price": 2400.0}}

        class Racy(gold_mod._PairedCache):
            def get(self, key, default=None):
                view = dict.get(self, key, default)
                if key == "view" and dict.get(self, "ts") == now - 30:
                    self.set_pair(new, now)
                return view

        cache = Racy({"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
        cache.set_pair(old, now - 30)
        monkeypatch.setattr(gold_mod, "_GOLD_PRICE_CACHE", cache)
        assert gold_mod.peek_gold_prices() == (old, now - 30)
        assert gold_mod.peek_gold_prices() == (new, now)
        assert gold_mod.fetch_gold_prices_versioned() == gold_mod.peek_gold_prices() == (new, now)
        assert gold_mod.fetch_gold_prices() == new

    def test_peek_fx_rates_expired_cache_is_empty(self, monkeypatch):
        old = time.time() - 2 * fx_mod.FX_MAX_AGE_SECONDS
        monkeypatch.setattr(fx_mod, "_FX_CACHE", {"data": {"USDCNH": {"price": 7.1, "ts": old}},
                                                   "ts": old, "last_fail_ts": 0.0})
        assert fx_mod.peek_fx_rates() == ({}, old)

    def test_peek_gold_prices_reads_cache_without_network(self, monkeypatch):
        now = time.time()
        monkeypatch.setattr(gold_mod, "_GOLD_PRICE_CACHE", {"data": dict(_GOLD), "ts": now - 5, "last_fail_ts": 0.0})
        monkeypatch.setattr(gold_mod, "_refresh_gold_locked", _boom)
        prices, ts = gold_mod.peek_gold_prices()
        assert prices == _GOLD and ts == now - 5
        assert prices == gold_mod.fetch_gold_prices()
        assert prices is not gold_mod._GOLD_PRICE_CACHE["data"]
        monkeypatch.setattr(gold_mod, "_GOLD_PRICE_CACHE", {"data": {}, "ts": 0.0, "last_fail_ts": 0.0})
        assert gold_mod.peek_gold_prices() == ({}, 0.0)


# ── ④ web 投影 ────────────────────────────────────────────────────────────────

def _valuation_row(code="000001"):
    return {
        "code": code, "name": "测试基金", "est_nav": "1.0050", "est_rate": 0.5, "est_rate_raw": 0.5,
        "est_source": "实时估值", "confidence": "high", "confidence_reason": "", "effective_date": "2026-10-30",
        "actual": {"date": "2026-10-29", "nav": "1.0000", "base_nav": "0.9900", "rate": 1.01},
        "region": "A", "success": True, "is_today_real": True, "candidates": [],
        "daily_est_pnl": 0, "market_val": 0,
    }


def _store_rows():
    return [{"code": "000001", "name": "测试基金", "shares": "100", "cost": "1.0000", "total_cost": "100.00",
             "created": "2026-01-05", "history": []}]


class TestProjectValuation:
    def test_projection_does_not_record_evidence(self, monkeypatch):
        monkeypatch.setattr(api_service, "_record_display_batch", _boom)
        data = {"results": [_valuation_row()], "market_times": {"cn": {"status": "交易中"}},
                "quote_snapshot": {"seq": 7, "source": "stream", "published_wall": 1.0}}
        cache = {"000001": {"actual": _valuation_row()["actual"], "pending_estimates": {"2026-10-30": {}}}}
        funds, capture_rows, incomparable = api_service.project_valuation(data, cache, _store_rows())
        assert [f["code"] for f in funds] == ["000001"]
        assert funds[0]["market_group"] and "accuracy" in funds[0]
        assert capture_rows[0]["_display_pending"] is True
        assert capture_rows[0]["_display_revision"] == "quote:7:1.0"
        assert incomparable == {}

    def test_get_valuation_payload_is_projection_plus_record(self, monkeypatch):
        recorded = []
        monkeypatch.setattr(api_service, "_record_display_batch", lambda rows, **kw: recorded.append((rows, kw)))
        monkeypatch.setattr(api_service.display_evidence, "load_display_evidence", lambda: {})
        store = FakeStore(_store_rows(), username="tester")
        data = {"results": [_valuation_row()], "market_times": {"cn": {}}, "cached": False,
                "server_elapsed_ms": 12, "fund_list": funds_schema.validate_rows(_store_rows()).views,
                "quote_snapshot": None}
        pinned = datetime(2026, 10, 30, 14, 0, tzinfo=BJT)
        with timeutil.clock_override(pinned):
            payload = api_service.get_valuation_payload(store, _monitor_data=data)
            funds, capture_rows, incomparable = api_service.project_valuation(data, {}, _store_rows())
        assert payload["funds"] == funds
        assert list(payload) == ["funds", "market_times", "cached", "server_elapsed_ms", "snapshot",
                                 "display_evidence_status"]
        assert payload["display_evidence_status"] == {"persisted": True, "reason": None}
        assert len(recorded) == 1 and recorded[0][0] == capture_rows
        assert recorded[0][1]["scope"] == "tester" and recorded[0][1]["incomparable_dates"] == incomparable

    def test_record_valuation_evidence_reports_failure_without_raising(self, monkeypatch):
        monkeypatch.setattr(api_service.display_evidence, "load_display_evidence", lambda: {})
        monkeypatch.setattr(api_service, "_record_display_batch", _boom_oserror)
        status = api_service.record_valuation_evidence([], {}, scope="tester")
        assert status == {"persisted": False, "reason": "evidence_write_failed"}


def _boom_oserror(*_args, **_kwargs):
    raise OSError("disk")


class TestProjectPositions:
    def _monitor(self):
        views = funds_schema.validate_rows(_store_rows()).views
        return {"results": [], "fund_list": views, "summary": {}, "market_times": {}}

    def test_cache_only_and_equal_to_full_build_when_aux_complete(self, monkeypatch):
        monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", lambda *a, **k: iter(()))
        monkeypatch.setattr(fund_ops, "_collect_div_events_need", lambda *a, **k: {})
        seen = []
        real = fund_ops._build_positions_from_cache

        def spy(cache, fund_list, monitor_data):
            seen.append(cache_only.enabled())
            return real(cache, fund_list, monitor_data)

        monkeypatch.setattr(fund_ops, "_build_positions_from_cache", spy)
        store = FakeStore(_store_rows())
        pinned = datetime(2026, 10, 30, 14, 0, tzinfo=BJT)
        with timeutil.clock_override(pinned):
            overlay = fund_ops.project_positions(self._monitor(), store)
            full = fund_ops.build_positions_payload(self._monitor(), store=store)
        assert seen == [True, False]
        assert overlay == full
        assert not cache_only.enabled()

    def test_missing_aux_raises_cache_only_miss_without_network(self, monkeypatch):
        monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz",
                            lambda *a, **k: iter([("000001", "2026-01-05", None)]))
        monkeypatch.setattr(fund_ops, "_fetch_ljjz_network", _boom)
        monkeypatch.setattr(fund_ops, "_fetch_div_events_network", _boom)
        with pytest.raises(cache_only.CacheOnlyMiss):
            fund_ops.project_positions(self._monitor(), FakeStore(_store_rows()))
        assert not cache_only.enabled()


# ── ⑤ 不变量 9 / A6:事件级差分(真实估值器,不打桩)──────────────────────────────
# 固定种子的自写随机事件序列(QuoteEvent 新旧序号 / BaseReplaced / 复合发布),每一步把状态机的可见页面
# 与「同一输入上直接走完整周期投影」逐字段比较(元数据白名单:display_evidence_status / server_elapsed_ms /
# cached / snapshot 的现算年龄)。B / C / D 的事件留对应阶段。

import random  # noqa: E402

from core.engine import quote_stream as qs  # noqa: E402
from web.services import dashboard_state as ds  # noqa: E402
from web.services import page_refresh  # noqa: E402
from web.services.page_refresh import BuiltPage, PageRefresh, _Entry  # noqa: E402

_NOW = datetime(2026, 10, 30, 10, 30, tzinfo=BJT)
_QT = ["sh000001", "sz399001", "sz399006", "sh000688", "sh000300"]
_KEY = ("dashboard", ("demo_user", "/tmp/demo_user"), ("nonadmin",))
_FUNDS = [
    {"code": "000001", "name": "测试沪深300", "shares": "100", "cost": "1.0000", "total_cost": "100.00",
     "created": "2026-01-05", "history": []},
    {"code": "000002", "name": "测试创业板", "shares": "50", "cost": "2.0000", "total_cost": "100.00",
     "created": "2026-02-05", "history": []},
]


def _real_cache():
    def entry(anchor, nav, base, rate):
        return {"strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": anchor},
                "actual": {"rate": rate, "nav": nav, "base_nav": base, "date": "2026-10-29", "ljjz": nav,
                           "base_date": "2026-10-28"},
                "deviation": {"fit_mae": 0.2}}
    return {"000001": entry("sh000300", "1.2000", "1.1940", 0.5), "000002": entry("sz399006", "2.1000", "2.0790", 1.0)}


def _quotes(seq, chg):
    prices = {qt: {"price": 3000.0 + chg, "change_pct": round(chg, 2), "date": "20261030"} for qt in _QT}
    prices["sz399006"]["change_pct"] = round(chg * 1.5, 2)
    return qs.QuoteSnapshot(
        prices=prices, covered_qt=frozenset(_QT), covered_codes=frozenset(["000001", "000002"]), seq=seq,
        published_wall=1_700_000_000.0 + seq, published_monotonic=100.0 + seq,
        cycle_ms=12.0, degraded=False, source="stream", period_ms=5000,
    )


def _reference_page(engine_factory, store, fund_list, base_cache, cycle_state, snapshot, *, funds_revision="1:2:3"):
    """「同一输入上的完整周期」投影:全新引擎实例、全新副本,直接调周期用的函数,不经状态机。"""
    eng = engine_factory()
    cache = copy.deepcopy(base_cache)
    prices = snapshot.view(_QT)
    with timeutil.clock_override(_NOW), eng.cycle_scope(cycle_state):
        rows = eng._estimate_cycle_results(fund_list, cache, prices, {}, "20261030", set(), {})
        summary = eng.compute_summary(rows)
        eng.decorate_contribution(rows, summary["total_est_pnl"])
        market_times = LiveMonitorEngine.market_times_from(prices, {}, now=_NOW)
        quote_meta = snapshot.meta()
        monitor_like = {"results": rows, "market_times": market_times, "settled_msgs": [], "summary": summary,
                        "server_elapsed_ms": None, "fund_list": fund_list, "cached": True,
                        "quote_snapshot": quote_meta, "_nav_log_view": {}}
        funds, _rows, _inc = api_service.project_valuation(monitor_like, cache, fund_list)
        valuation = {"funds": funds, "market_times": market_times, "cached": True, "server_elapsed_ms": None,
                     "snapshot": qs.describe(quote_meta), "display_evidence_status": None}
        positions = fund_ops._build_positions_from_cache(cache, fund_list, monitor_like)
        portfolio = api_service.portfolio_from_positions(positions)
        watchlist = api_service.get_watchlist_payload(store, _snapshot=api_service._ReadSnapshot(monitor_like, fund_list, cache))
        return (api_service.assemble_dashboard(valuation, portfolio, watchlist, funds_revision=funds_revision),
                cache, cycle_state)


# 白名单(只剔除这些):display_evidence_status / server_elapsed_ms / cached 是发布元数据;snapshot 里只有 age_ms / stale 是读时
# 按单调钟现算的年龄 —— as_of / seq / source / degraded 都要比,多出任何字段也算不同(final_consistency R5:行情时间与来源错了必须失败)。
_SNAPSHOT_DYNAMIC = ("age_ms", "stale")


def _norm(payload):
    page = copy.deepcopy(payload)
    valuation = page["valuation"]
    for key in ("display_evidence_status", "server_elapsed_ms", "cached"):
        valuation.pop(key, None)
    snapshot = valuation.get("snapshot")
    if isinstance(snapshot, dict):
        for key in _SNAPSHOT_DYNAMIC:
            snapshot.pop(key, None)
        page["_seq"] = snapshot.get("seq")
    else:
        page["_seq"] = None
    return page


def _seed_from(engine_factory, store, fund_list, snapshot, *, base_cache=None):
    """一次完整周期 → 基底 BuiltPage(seed 含 _cycle_inputs);页面内容就是参考投影。`base_cache` 缺省 = `_real_cache()`。"""
    base_cache = _real_cache() if base_cache is None else copy.deepcopy(base_cache)
    cycle_state = {"needed_qt": list(_QT)}
    payload, cycle_cache, cycle_state = _reference_page(engine_factory, store, fund_list, base_cache, cycle_state, snapshot)
    eng = engine_factory()
    with timeutil.clock_override(_NOW), eng.cycle_scope(cycle_state):
        pass
    prices = snapshot.view(_QT)
    market_times = LiveMonitorEngine.market_times_from(prices, {}, now=_NOW)
    monitor_data = {
        "results": [], "market_times": market_times, "settled_msgs": [], "summary": {}, "fund_list": fund_list,
        "cached": False, "server_elapsed_ms": 5, "quote_snapshot": snapshot.meta(),
        "_cycle_inputs": {"fund_list": fund_list, "cache": cycle_cache, "prices": prices, "bond_avg": {},
                          "max_price_date": "20261030", "is_overseas_keys": set(), "fx_rates": {}, "fx_needed": False,
                          "fx_as_of": 0.0, "gold_as_of": 0.0, "market_times": market_times, "settled_msgs": [],
                          "cycle_state": cycle_state},
    }
    seed = {"store": store, "viewer_role": "user", "monitor_data": monitor_data, "funds": fund_list, "cache": cycle_cache,
            "funds_revision": "1:2:3", "evidence": {"capture_rows": [], "incomparable_dates": {}, "identities": None,
                                                     "scope": "demo_user"}}
    return BuiltPage(payload, snapshot.meta(), facts={"day": "2026-10-30"}, seed=seed), cycle_cache, cycle_state


class _StreamAt:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot

    def current(self):
        return self.snapshot


# 阶段 B 起与 TestFundsEventDifferential 共用(原为 TestEventDifferential 的类内夹具,内容不变)。
_REAL_ITER_MISSING_BUY_LJJZ = fund_ops._iter_missing_buy_ljjz


@pytest.fixture
def rig(monkeypatch):
    monkeypatch.setattr(ds.timeutil, "now_bjt", lambda: _NOW)
    monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", lambda *a, **k: iter(()))
    monkeypatch.setattr(fund_ops, "_collect_div_events_need", lambda *a, **k: {})
    monkeypatch.setattr(api_service, "record_valuation_evidence",
                        lambda rows, inc, *, scope, identities=None: {"persisted": True, "reason": None})
    stream = _StreamAt()
    monkeypatch.setattr(qs, "STREAM", stream)
    monkeypatch.setattr(qs, "session_active", lambda now=None: True)
    clock = {"now": 1000.0}
    pages = PageRefresh(clock=lambda: clock["now"])
    pages.start()
    pages._dispatch_locked = lambda: None
    monkeypatch.setattr(page_refresh, "PAGES", pages)
    engine = LiveMonitorEngine()
    manager = ds.DashboardStateManager(engine=engine, clock=lambda: clock["now"])
    store = FakeStore([dict(row) for row in _FUNDS], username="demo_user")
    fund_list = [dict(row) for row in _FUNDS]
    try:
        yield {"pages": pages, "manager": manager, "store": store, "fund_list": fund_list, "stream": stream,
               "clock": clock, "engine_factory": LiveMonitorEngine}
    finally:
        manager.stop(timeout=2.0)
        pages.stop()


class TestEventDifferential:
    def _publish(self, rig, value):
        pages, manager = rig["pages"], rig["manager"]
        entry = pages._entries.get(_KEY) or _Entry(token=("t",), completed=rig["clock"]["now"])
        with pages._lock:
            pages._entries[_KEY] = entry
            pages._running[_KEY] = entry

        def commit(display):
            with pages._lock:
                entry.base_value = value
                entry.value = display
                entry.completed = rig["clock"]["now"]
                return True

        verdict = manager.publish_base(_KEY, value, lambda: True, commit)
        with pages._lock:
            pages._running.pop(_KEY, None)
        return verdict, entry

    @pytest.mark.parametrize("seed", [20261030, 7, 99])
    def test_random_event_sequence_matches_full_cycle_projection(self, rig, seed):
        rnd = random.Random(seed)
        manager, store, fund_list = rig["manager"], rig["store"], rig["fund_list"]
        factory = rig["engine_factory"]
        seq = 10
        value, base_cache, cycle_state = _seed_from(factory, store, fund_list, _quotes(seq, 0.5))
        verdict, entry = self._publish(rig, value)
        assert verdict == "published"
        expected_snapshot = _quotes(seq, 0.5)
        state = manager._state(_KEY)
        official_fields = None
        for step in range(18):
            kind = rnd.choice(["quote", "quote", "quote", "stale_quote", "base", "composite_base"])
            chg = round(rnd.uniform(-2.5, 2.5), 2)
            if kind == "quote":
                seq += 1
                snapshot = _quotes(seq, chg)
                assert manager.overlay(state, snapshot) is True, (seed, step)
                expected_snapshot = snapshot
            elif kind == "stale_quote":
                before = _norm(entry.value.payload)
                assert manager.overlay(state, _quotes(seq - rnd.randint(1, 3), chg)) is False
                assert _norm(entry.value.payload) == before, (seed, step)        # 旧序号被拒:可见值不变
                continue
            else:
                base_seq = seq - rnd.randint(0, 2) if kind == "base" else seq - 1
                base_snapshot = _quotes(base_seq, chg)
                rig["stream"].snapshot = _quotes(seq + 1, round(chg + 0.3, 2)) if kind == "composite_base" else None
                value, base_cache, cycle_state = _seed_from(factory, store, fund_list, base_snapshot)
                verdict, entry = self._publish(rig, value)
                assert verdict == "published", (seed, step)
                if kind == "composite_base":
                    seq += 1
                    expected_snapshot = rig["stream"].snapshot
                    assert entry.value is not value                             # 复合值可见
                else:
                    seq = max(seq, base_seq)
                    expected_snapshot = base_snapshot
                    assert entry.value is value                                 # 新基底事实优先,即使行情序号更旧
                rig["stream"].snapshot = None
            reference, _c, _s = _reference_page(factory, store, fund_list, base_cache, cycle_state, expected_snapshot)
            got, want = _norm(entry.value.payload), _norm(reference)
            assert got == want, (seed, step, kind)
            assert got["_seq"] == expected_snapshot.seq
            fields = [(p["code"], p["nav"], p["pnl_rate"], p["total_cost"], p["shares"]) for p in got["portfolio"]["positions"]]
            if official_fields is not None:
                assert fields == official_fields, (seed, step)                  # 行情 / 基底事件不动官方字段
            official_fields = fields
        assert manager.stats()["overlays_published"] >= 1
        assert state.base.inputs["cache"] == base_cache                         # 基底输入未被覆盖推进

    def test_norm_keeps_snapshot_fields_so_wrong_quote_identity_fails(self, rig):
        """变异验证:改错 snapshot 的 as_of / source / degraded / seq,差分必须失败;只有 age_ms / stale 可变。"""
        store, fund_list, factory = rig["store"], rig["fund_list"], rig["engine_factory"]
        snapshot = _quotes(5, 0.9)
        reference, _c, _s = _reference_page(factory, store, fund_list, _real_cache(), {"needed_qt": list(_QT)}, snapshot)
        same = copy.deepcopy(reference)
        same["valuation"]["snapshot"]["age_ms"] = 99999.0
        same["valuation"]["snapshot"]["stale"] = True
        assert _norm(same) == _norm(reference)
        for field, bad in (("as_of", "1900-01-01T00:00:00+08:00"), ("source", "inline"), ("degraded", True), ("seq", 4)):
            mutated = copy.deepcopy(reference)
            mutated["valuation"]["snapshot"][field] = bad
            assert _norm(mutated) != _norm(reference), field
        extra = copy.deepcopy(reference)
        extra["valuation"]["snapshot"]["unexpected_field"] = 3
        assert _norm(extra) != _norm(reference)
        assert set(_norm(reference)["valuation"]["snapshot"]) == {"as_of", "seq", "source", "degraded"}

    def test_overlay_equals_reference_on_identical_inputs_including_pending_slot(self, rig):
        """单步精确性:覆盖值与参考投影逐字段相等,且覆盖把留样(pending 槽)只推进在副本上。"""
        store, fund_list, factory, manager = rig["store"], rig["fund_list"], rig["engine_factory"], rig["manager"]
        value, base_cache, cycle_state = _seed_from(factory, store, fund_list, _quotes(1, 0.5))
        verdict, entry = self._publish(rig, value)
        assert verdict == "published"
        frozen = copy.deepcopy(base_cache)
        snapshot = _quotes(2, -1.2)
        assert manager.overlay(manager._state(_KEY), snapshot)
        reference, ref_cache, _ = _reference_page(factory, store, fund_list, base_cache, cycle_state, snapshot)
        assert _norm(entry.value.payload) == _norm(reference)
        assert entry.value.payload["valuation"]["funds"][0]["est_rate"] == -1.2
        assert entry.value.payload["valuation"]["funds"][1]["est_rate"] == -1.8
        assert base_cache == frozen
        assert ref_cache["000001"]["pending_estimates"]["20261030"]["rate"] == -1.2   # 参考副本推进了留样,基底没有


# ── ⑥ 阶段 B:资金事件差分(真实估值器,不打桩)──────────────────────────────────────
# 每例:用 fund_ops 同名纯变更函数改 _FUNDS 副本 → register_funds_write 登记 → 直接处理(不经线程)→ 可见页与
# 「同一新资金视图 + 清掉受影响基金 intraday 快照的缓存副本」上的完整周期投影逐字段相等;再来一拍 QuoteEvent 仍一致;
# 份额 / 成本 / 在途与新资金行一致(红线)。

from decimal import Decimal  # noqa: E402
from types import SimpleNamespace  # noqa: E402

_AFTER = ("t", "after")          # 写后 source token(与 _publish 条目 token ("t",) 同一「北京日」分量)
_REVISION = "7:8:9"


def _ljjz_cache():
    """_real_cache + 两只基金建仓日与 10-28 的买入日 LJJZ(真实 aux 判齐时建仓日不缺;10-29 缺)。"""
    cache = _real_cache()
    cache["000001"]["buy_ljjz_map"] = {"2026-01-05": {"ljjz": "1.0000", "dwjz": "1.0000"},
                                       "2026-10-28": {"ljjz": "1.1940", "dwjz": "1.1940"}}
    cache["000002"]["buy_ljjz_map"] = {"2026-02-05": {"ljjz": "2.0000", "dwjz": "2.0000"}}
    return cache


def _row(rows, code):
    return next(row for row in rows if row["code"] == code)


def _buy_pending(rows):                       # 金额模式(fund_service 金额买入走它)
    fund_ops._enqueue_pending_buy(_row(rows, "000001"), Decimal("500"), Decimal("0.0015"), "2026-10-30",
                                  submitted_at=_NOW)


def _buy_instant(rows):                       # 即时买入(带净值),买入日选缓存里已有 LJJZ 的 10-28
    fund_ops.buy_fund(_row(rows, "000001"), Decimal("20"), Decimal("1.1940"), fee_rate=Decimal("0"),
                      buy_date="2026-10-28")


def _sell_partial(rows):                      # 部分卖出(留空净值 → 待结算)
    payload = SimpleNamespace(all=False, percent=None, shares="40", nav=None, date="2026-10-30",
                              redeem_fee_rate="0.005", cutoff_mode="before15")
    fund_ops.sell_fund(_row(rows, "000001"), payload, submitted=_NOW)


def _set_position(rows):                      # 设置持仓:改份额与总成本(update_fund_entry 同一组变更)
    row = _row(rows, "000002")
    row["shares"] = Decimal("80")
    fund_ops._set_total_cost(row, Decimal("80"), Decimal("150.00"))


def _cash_dividend(rows):                     # 分红填写:已收现金分红
    row = _row(rows, "000001")
    row[fund_ops.CASH_DIVIDEND_FIELD] = Decimal("3.20")
    row[fund_ops.CASH_DIVIDEND_DATE_FIELD] = "2026-10-20"


def _delete(rows):                            # 删除持仓
    rows[:] = [row for row in rows if row["code"] != "000002"]


_FUNDS_CASES = [
    ("buy_pending", _buy_pending, ["000001"]),
    ("buy_instant", _buy_instant, ["000001"]),
    ("sell_partial", _sell_partial, ["000001"]),
    ("set_position", _set_position, ["000002"]),
    ("cash_dividend", _cash_dividend, ["000001"]),
    ("delete", _delete, ["000002"]),
]


def _positions_by_code(payload):
    return {p["code"]: p for p in payload["portfolio"]["positions"]}


class TestFundsEventDifferential:
    """不变量 9 / 11(阶段 B):资金事件后的可见页 == 同一新资金视图 + 清掉快照的缓存副本上的完整周期投影。"""

    _publish = TestEventDifferential._publish

    @staticmethod
    def _arm(rig, monkeypatch):
        """开关打开、状态机视为运行中(不起线程:直接调处理函数)、全局 MANAGER 指向本实例;store 归属与 _KEY 一致。"""
        manager = rig["manager"]
        monkeypatch.setenv("FC_DASHBOARD_STATE", "1")
        monkeypatch.setattr(ds, "MANAGER", manager)
        monkeypatch.setattr(manager, "is_running", lambda: True)
        rig["store"].root = _KEY[1][1]
        return manager

    def _seed(self, rig, *, base_cache=None, fund_list=None, seq=10, chg=0.5):
        value, cycle_cache, cycle_state = _seed_from(rig["engine_factory"], rig["store"], fund_list or rig["fund_list"],
                                                     _quotes(seq, chg), base_cache=base_cache)
        verdict, _entry = self._publish(rig, value)
        assert verdict == "published"
        return value, cycle_cache, cycle_state

    @staticmethod
    def _popped(cycle_cache, codes):
        cache = copy.deepcopy(cycle_cache)
        for code in codes:
            for key in funds_schema.matching_cache_keys(cache, code):
                cache[key].pop("intraday_pnl_snapshot", None)
        return cache

    @staticmethod
    def _assert_red_line(payload, rows):
        """红线:持仓行份额 / 总成本 / 在途字段 = 新资金行;已删除的基金不再出现。"""
        by_code = {row["code"]: row for row in rows}
        positions = payload["portfolio"]["positions"]
        assert positions and {p["code"] for p in positions} <= set(by_code)
        for p in positions:
            row = by_code[p["code"]]
            assert Decimal(str(p["shares"])) == Decimal(str(row["shares"])), p["code"]
            assert Decimal(str(p["total_cost"])) == Decimal(str(row["total_cost"])), p["code"]
            pending = fund_ops._row_pending_fields(row)
            for name in ("pending", "pending_sell_count", "pending_buy_count", "pending_buy_amount"):
                assert p[name] == pending[name], (p["code"], name)

    def _register_and_process(self, rig, manager, rows, codes):
        ticket = manager.register_funds_write(rig["store"], rows, codes, _AFTER, _REVISION)
        assert ticket is not None
        ticket.submit()
        assert manager.drain_funds_events() == 1
        return ticket.wait(0)

    @pytest.mark.parametrize("name,mutate,codes", _FUNDS_CASES, ids=[case[0] for case in _FUNDS_CASES])
    def test_funds_event_matches_full_cycle_projection(self, rig, monkeypatch, name, mutate, codes):
        manager = self._arm(rig, monkeypatch)
        if name == "buy_instant":
            # 即时买入新增买入日:用真实 aux 判齐(买入日 LJJZ 在缓存里 → 不回落)
            monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", _REAL_ITER_MISSING_BUY_LJJZ)
        factory, store = rig["engine_factory"], rig["store"]
        _value, cycle_cache, cycle_state = self._seed(rig, base_cache=_ljjz_cache())
        rows = copy.deepcopy(rig["fund_list"])
        mutate(rows)
        assert self._register_and_process(rig, manager, rows, codes) == "published", manager.stats()
        expected_cache = self._popped(cycle_cache, codes)
        new_list = funds_schema.validate_rows(copy.deepcopy(rows)).views
        state = manager._state(_KEY)
        assert state.base.inputs["cache"] == expected_cache                 # 副本内同义清快照(#11),其余缓存不动
        assert state.base.gen == 2 and state.base.funds_revision == _REVISION
        shown = rig["pages"]._entries[_KEY].value.payload
        reference, _c, _s = _reference_page(factory, store, new_list, expected_cache, cycle_state, _quotes(10, 0.5),
                                            funds_revision=_REVISION)         # 热流无快照 → 基底自带行情
        assert _norm(shown) == _norm(reference), name
        self._assert_red_line(shown, rows)
        if name == "delete":
            assert "000002" not in _positions_by_code(shown)
            assert [f["code"] for f in shown["valuation"]["funds"]] == ["000001"]
        # 之后的 QuoteEvent 接在派生基底上,仍与完整周期一致
        snapshot = _quotes(11, -0.8)
        assert manager.overlay(state, snapshot) is True
        shown = rig["pages"]._entries[_KEY].value.payload
        reference, _c, _s = _reference_page(factory, store, new_list, expected_cache, cycle_state, snapshot,
                                            funds_revision=_REVISION)
        assert _norm(shown) == _norm(reference), name
        assert shown["valuation"]["snapshot"]["seq"] == 11
        self._assert_red_line(shown, rows)

    def test_funds_event_on_stream_snapshot_matches_full_cycle(self, rig, monkeypatch):
        manager = self._arm(rig, monkeypatch)
        factory, store = rig["engine_factory"], rig["store"]
        _value, cycle_cache, cycle_state = self._seed(rig, base_cache=_ljjz_cache())
        rows = copy.deepcopy(rig["fund_list"])
        _sell_partial(rows)
        rig["stream"].snapshot = _quotes(12, 1.1)                             # 热流快照覆盖本账户且新于基底 → 用它
        assert self._register_and_process(rig, manager, rows, ["000001"]) == "published"
        new_list = funds_schema.validate_rows(copy.deepcopy(rows)).views
        reference, _c, _s = _reference_page(factory, store, new_list, self._popped(cycle_cache, ["000001"]), cycle_state,
                                            _quotes(12, 1.1), funds_revision=_REVISION)
        shown = rig["pages"]._entries[_KEY].value.payload
        assert _norm(shown) == _norm(reference)
        assert manager._state(_KEY).displayed.quotes_seq == 12 and manager.stats()["funds_quotes_stream"] == 1
        self._assert_red_line(shown, rows)

    def test_position_change_after_official_nav_drops_stale_intraday_snapshot(self, rig, monkeypatch):
        """官净公布后调整持仓:周期只在 is_today_real 时覆盖快照、官净公布后不再自愈;资金事件在副本里清掉它,
        持仓行当日收益不再按变动前份额回显旧快照(与写路由 invalidate_intraday_pnl_snapshot 同义)。"""
        manager = self._arm(rig, monkeypatch)
        factory, store, fund_list = rig["engine_factory"], rig["store"], rig["fund_list"]
        # ① 盘中周期(官净停在 10-29,is_today_real)按 100 份写下 000001 的当日快照
        _v, intraday_cache, _s = _seed_from(factory, store, fund_list, _quotes(10, 0.5))
        stale = copy.deepcopy(intraday_cache["000001"]["intraday_pnl_snapshot"])
        assert stale["date"] == "20261030"
        # ② 10-30 官净公布:该行 is_today_real=False,周期不再覆盖快照 → 旧快照留在缓存里并被持仓投影消费
        published = copy.deepcopy(intraday_cache)
        published["000001"]["actual"] = {"rate": 0.5, "nav": "1.2060", "base_nav": "1.2000", "date": "2026-10-30",
                                         "ljjz": "1.2060", "base_date": "2026-10-29"}
        value, cycle_cache, cycle_state = self._seed(rig, base_cache=published)
        assert cycle_cache["000001"]["intraday_pnl_snapshot"] == stale
        base_row = next(r for r in value.payload["valuation"]["funds"] if r["code"] == "000001")
        assert base_row["est_source"] == "官方"
        stale_pnl = _positions_by_code(value.payload)["000001"]["estimated_daily_pnl"]
        assert stale_pnl is not None and Decimal(str(stale_pnl)) == Decimal(stale["daily_est_pnl"])
        # ③ 设置持仓 100 → 50
        rows = copy.deepcopy(fund_list)
        row = _row(rows, "000001")
        row["shares"] = Decimal("50")
        fund_ops._set_total_cost(row, Decimal("50"), Decimal("50.00"))
        assert self._register_and_process(rig, manager, rows, ["000001"]) == "published"
        shown = rig["pages"]._entries[_KEY].value.payload
        assert _positions_by_code(shown)["000001"]["estimated_daily_pnl"] != stale_pnl
        new_list = funds_schema.validate_rows(copy.deepcopy(rows)).views
        reference, _c, _s = _reference_page(factory, store, new_list, self._popped(cycle_cache, ["000001"]), cycle_state,
                                            _quotes(10, 0.5), funds_revision=_REVISION)
        assert _norm(shown) == _norm(reference)
        self._assert_red_line(shown, rows)
        # 对照:不清快照时同一投影仍回显旧值 —— 变化确由副本内清快照带来
        unpopped, _c, _s = _reference_page(factory, store, new_list, cycle_cache, cycle_state, _quotes(10, 0.5),
                                           funds_revision=_REVISION)
        assert _positions_by_code(unpopped)["000001"]["estimated_daily_pnl"] == stale_pnl

    def test_instant_buy_without_local_ljjz_falls_back_to_full_cycle(self, rig, monkeypatch):
        """即时买入新增的买入日在缓存里没有 LJJZ → CacheOnlyMiss → skipped:aux_missing,条目保持等待态(202 → 完整周期)。"""
        manager = self._arm(rig, monkeypatch)
        monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", _REAL_ITER_MISSING_BUY_LJJZ)
        self._seed(rig, base_cache=_ljjz_cache())
        assert manager.overlay(manager._state(_KEY), _quotes(11, 0.3)) is True    # 基底本身 aux 齐备
        rows = copy.deepcopy(rig["fund_list"])
        fund_ops.buy_fund(_row(rows, "000001"), Decimal("20"), Decimal("1.2000"), fee_rate=Decimal("0"),
                          buy_date="2026-10-29")
        assert self._register_and_process(rig, manager, rows, ["000001"]) == "skipped:aux_missing"
        entry = rig["pages"]._entries[_KEY]
        assert entry.value is None and entry.token == _AFTER
        assert rig["pages"].read(_KEY, lambda: _AFTER, lambda: None).status_code == 202
        assert manager.stats()["funds_skipped_aux_missing"] == 1 and manager._state(_KEY).gen == 1

    def test_base_replaced_by_new_cycle_after_registration_is_stale(self, rig, monkeypatch):
        manager = self._arm(rig, monkeypatch)
        self._seed(rig)
        rows = copy.deepcopy(rig["fund_list"])
        _sell_partial(rows)
        ticket = manager.register_funds_write(rig["store"], rows, ["000001"], _AFTER, _REVISION)
        ticket.submit()
        # 写后的完整周期先完成(基于写后资金)并发布 → 换了基底
        value, _c, _s = _seed_from(rig["engine_factory"], rig["store"],
                                   funds_schema.validate_rows(copy.deepcopy(rows)).views, _quotes(11, 0.2))
        verdict, entry = self._publish(rig, value)
        assert verdict == "published"
        assert manager.drain_funds_events() == 1
        assert ticket.wait(0) == "skipped:stale_base" and manager.stats()["funds_skipped_stale_base"] == 1
        assert rig["pages"]._entries[_KEY].value is value                   # 周期结果照常可见,不被资金事件盖掉


class TestFundsEventFromWriteRoute:
    """阶段 B2:真实写路由(`fund_service.buy_fund_entry` 金额模式)→ 资金锁内登记 → 状态机处理 → 首页 200 且
    `refresh.layer == "funds_event"`,持仓行份额 / 在途与写后资金行一致。不起工作线程:回执上限置 0(立即超时),
    再手动 `drain_funds_events()`。"""

    def test_buy_route_event_publishes_with_funds_event_layer(self, rig, monkeypatch):
        from pathlib import Path

        from web.schemas import BuyPayload
        from web.services import fund_service

        diff = TestFundsEventDifferential()
        manager = diff._arm(rig, monkeypatch)
        rig["store"].root = Path(_KEY[1][1])                    # 写路由要 stat funds_file;str(root) 仍与 _KEY 同一归属
        diff._seed(rig, base_cache=_ljjz_cache())
        pages, store = rig["pages"], rig["store"]
        entry = pages._entries[_KEY]
        with pages._lock:
            entry.token = page_refresh.source_token(store)       # 条目 token = 写前盘上 token(真实读取即如此)
        monkeypatch.setattr(fund_service, "now_bjt", lambda: _NOW)
        monkeypatch.setattr(fund_service, "FUNDS_EVENT_RECEIPT_SECONDS", 0.0)
        monkeypatch.setattr(fund_service, "normalize_fund", lambda item, **kw: {"code": item["code"]})
        resp = fund_service.buy_fund_entry(
            "000001", BuyPayload(amount=Decimal("500"), fee_rate=Decimal("0.0015"), date="2026-10-30",
                                 cutoff_mode="before15"), store=store)
        assert resp["ok"] is True and resp["pending"] is True
        after = page_refresh.source_token(store)
        marked = pages._entries[_KEY]
        assert marked is not entry and marked.token == after and marked.value is None
        assert pages.read(_KEY, lambda: after, lambda: None).status_code == 202      # 发布前照旧 202
        assert manager.drain_funds_events() == 1
        assert manager.stats()["funds_published"] == 1
        served = pages.read(_KEY, lambda: after, lambda: None)
        assert served["refresh"]["layer"] == page_refresh.LAYER_FUNDS_EVENT
        assert served["funds_revision"] == "missing"                                 # FakeStore 无资金文件
        diff._assert_red_line(served, store.funds)
        assert _positions_by_code(served)["000001"]["pending_buy_amount"] is not None


class TestFundsEventInvalidationCarry:
    """Review first_full P1:被取代 / 被跳过的前次资金事件,其待清 intraday 快照代码不丢 —— A 由 100 份改 50(官净已公布,
    周期不会自愈旧快照)、紧接着改 B:A 的持仓行当日收益不再回显陈旧快照,与同输入完整投影(A、B 快照均已清)逐字段相等。"""

    @staticmethod
    def _official_published(rig, monkeypatch):
        diff = TestFundsEventDifferential()
        manager = diff._arm(rig, monkeypatch)
        factory, store, fund_list = rig["engine_factory"], rig["store"], rig["fund_list"]
        _v, intraday_cache, _s = _seed_from(factory, store, fund_list, _quotes(10, 0.5))   # 盘中按 100 份写下快照
        published = copy.deepcopy(intraday_cache)
        published["000001"]["actual"] = {"rate": 0.5, "nav": "1.2060", "base_nav": "1.2000", "date": "2026-10-30",
                                         "ljjz": "1.2060", "base_date": "2026-10-29"}    # 10-30 官净公布 → is_today_real=False
        value, cycle_cache, cycle_state = diff._seed(rig, base_cache=published)
        stale_pnl = _positions_by_code(value.payload)["000001"]["estimated_daily_pnl"]
        assert stale_pnl is not None and "intraday_pnl_snapshot" in cycle_cache["000001"]
        return diff, manager, cycle_cache, cycle_state, stale_pnl

    @staticmethod
    def _rows_a_then_b(fund_list):
        rows_a = copy.deepcopy(fund_list)
        row = _row(rows_a, "000001")
        row["shares"] = Decimal("50")
        fund_ops._set_total_cost(row, Decimal("50"), Decimal("50.00"))
        rows_ab = copy.deepcopy(rows_a)
        _set_position(rows_ab)                                                  # 再改 B(000002 → 80 份 / 150)
        return rows_a, rows_ab

    @staticmethod
    def _assert_a_not_stale(rig, diff, cycle_cache, cycle_state, rows_ab, stale_pnl):
        shown = rig["pages"]._entries[_KEY].value.payload
        assert _positions_by_code(shown)["000001"]["estimated_daily_pnl"] != stale_pnl
        new_list = funds_schema.validate_rows(copy.deepcopy(rows_ab)).views
        reference, _c, _s = _reference_page(rig["engine_factory"], rig["store"], new_list,
                                            diff._popped(cycle_cache, ["000001", "000002"]), cycle_state,
                                            _quotes(10, 0.5), funds_revision="r2")
        assert _norm(shown) == _norm(reference)
        diff._assert_red_line(shown, rows_ab)

    def _register(self, rig, manager, rows, code, token, revision):
        ticket = manager.register_funds_write(rig["store"], rows, [code], ("t", token), revision)
        assert ticket is not None
        ticket.submit()
        return ticket

    def test_queued_supersede_keeps_earlier_codes(self, rig, monkeypatch):
        diff, manager, cycle_cache, cycle_state, stale_pnl = self._official_published(rig, monkeypatch)
        rows_a, rows_ab = self._rows_a_then_b(rig["fund_list"])
        first = self._register(rig, manager, rows_a, "000001", "a1", "r1")
        second = self._register(rig, manager, rows_ab, "000002", "a2", "r2")
        assert manager.drain_funds_events() == 1                                # 排队取代:只算最新一份
        assert first.wait(0) == second.wait(0) == "published"
        self._assert_a_not_stale(rig, diff, cycle_cache, cycle_state, rows_ab, stale_pnl)

    def test_in_flight_supersede_keeps_earlier_codes(self, rig, monkeypatch):
        diff, manager, cycle_cache, cycle_state, stale_pnl = self._official_published(rig, monkeypatch)
        rows_a, rows_ab = self._rows_a_then_b(rig["fund_list"])
        first = self._register(rig, manager, rows_a, "000001", "a1", "r1")
        real_compute = manager.compute
        tickets = {}

        def compute_then_write_b(base, snapshot, now=None):
            candidate = real_compute(base, snapshot, now)
            if "second" not in tickets:                                         # A 的事件算完、提交前又改了 B
                tickets["second"] = self._register(rig, manager, rows_ab, "000002", "a2", "r2")
            return candidate

        monkeypatch.setattr(manager, "compute", compute_then_write_b)
        assert manager.drain_funds_events() == 2
        assert first.wait(0) == tickets["second"].wait(0) == "published"
        assert manager.stats()["funds_superseded"] == 1 and manager.stats()["funds_published"] == 1
        self._assert_a_not_stale(rig, diff, cycle_cache, cycle_state, rows_ab, stale_pnl)

    def test_codes_of_skipped_event_carry_to_next_registration(self, rig, monkeypatch):
        diff, manager, cycle_cache, cycle_state, stale_pnl = self._official_published(rig, monkeypatch)
        rows_a, rows_ab = self._rows_a_then_b(rig["fund_list"])
        monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", lambda *a, **k: iter([("000001", "2026-01-05", None)]))
        first = self._register(rig, manager, rows_a, "000001", "a1", "r1")
        assert manager.drain_funds_events() == 1 and first.wait(0) == "skipped:aux_missing"
        assert rig["pages"]._entries[_KEY].value is None                        # 条目仍在旧基底上等待
        monkeypatch.setattr(fund_ops, "_iter_missing_buy_ljjz", lambda *a, **k: iter(()))
        second = self._register(rig, manager, rows_ab, "000002", "a2", "r2")
        assert manager.drain_funds_events() == 1 and second.wait(0) == "published"
        self._assert_a_not_stale(rig, diff, cycle_cache, cycle_state, rows_ab, stale_pnl)


class TestFundsEventCrossBaseSupersede:
    """Review 第 2 轮 P1:旧事件登记在已被完整周期换掉的基底上、尚未处理时被新事件取代,只链回执不带代码 ——
    完整周期已按 A 的写后份额生成正确快照,随后只改 B,A 的当日收益仍是新基底快照值,与同输入完整投影逐字段相等。"""

    @staticmethod
    def _cycle_base_with_a_at_50(rig, diff):
        """写后的完整周期:A 已是 50 份,盘中按 50 份写下快照,随后 10-30 官净公布(周期不再覆盖快照)。"""
        factory, store = rig["engine_factory"], rig["store"]
        rows_a, rows_ab = TestFundsEventInvalidationCarry._rows_a_then_b(rig["fund_list"])
        views_a = funds_schema.validate_rows(copy.deepcopy(rows_a)).views
        _v, intraday_cache, _s = _seed_from(factory, store, views_a, _quotes(10, 0.5))
        published = copy.deepcopy(intraday_cache)
        published["000001"]["actual"] = {"rate": 0.5, "nav": "1.2060", "base_nav": "1.2000", "date": "2026-10-30",
                                         "ljjz": "1.2060", "base_date": "2026-10-29"}
        value, cycle_cache, cycle_state = diff._seed(rig, base_cache=published, fund_list=views_a)
        fresh_pnl = _positions_by_code(value.payload)["000001"]["estimated_daily_pnl"]
        assert fresh_pnl is not None and "intraday_pnl_snapshot" in cycle_cache["000001"]
        return rows_ab, cycle_cache, cycle_state, fresh_pnl

    @staticmethod
    def _assert_a_kept(rig, diff, rows_ab, cycle_cache, cycle_state, fresh_pnl):
        shown = rig["pages"]._entries[_KEY].value.payload
        assert _positions_by_code(shown)["000001"]["estimated_daily_pnl"] == fresh_pnl      # 没被清成缺值
        new_list = funds_schema.validate_rows(copy.deepcopy(rows_ab)).views
        reference, _c, _s = _reference_page(rig["engine_factory"], rig["store"], new_list,
                                            diff._popped(cycle_cache, ["000002"]), cycle_state, _quotes(10, 0.5),
                                            funds_revision="r2")
        assert _norm(shown) == _norm(reference)
        diff._assert_red_line(shown, rows_ab)

    def test_queued_old_base_event_does_not_carry_codes(self, rig, monkeypatch):
        diff = TestFundsEventDifferential()
        manager = diff._arm(rig, monkeypatch)
        diff._seed(rig)                                                         # 旧基底:A 100 份
        rows_a, _rows_ab = TestFundsEventInvalidationCarry._rows_a_then_b(rig["fund_list"])
        first = manager.register_funds_write(rig["store"], rows_a, ["000001"], ("t", "a1"), "r1")   # 未处理
        rows_ab, cycle_cache, cycle_state, fresh_pnl = self._cycle_base_with_a_at_50(rig, diff)   # 完整周期换基底
        assert manager._state(_KEY).pending_invalidations == set()
        second = manager.register_funds_write(rig["store"], rows_ab, ["000002"], ("t", "a2"), "r2")  # 只改 B
        second.submit()
        assert manager._pending_funds[_KEY].codes == ("000002",)                # 跨基底:旧事件的代码没并进来
        assert manager.drain_funds_events() == 1
        assert first.wait(0) == second.wait(0) == "published"                   # 回执照旧链到新事件
        self._assert_a_kept(rig, diff, rows_ab, cycle_cache, cycle_state, fresh_pnl)

    def test_in_flight_old_base_event_does_not_carry_codes(self, rig, monkeypatch):
        """计算中:旧基底上的事件 1 正在算,完整周期换了基底、事件 2 在新基底上登记(只改 B)→ 事件 1 判 stale_base,
        事件 2 只清 B。"""
        diff = TestFundsEventDifferential()
        manager = diff._arm(rig, monkeypatch)
        diff._seed(rig)
        rows_a, _rows_ab = TestFundsEventInvalidationCarry._rows_a_then_b(rig["fund_list"])
        first = manager.register_funds_write(rig["store"], rows_a, ["000001"], ("t", "a1"), "r1")
        first.submit()
        real_compute = manager.compute
        seen = {}

        def compute_then_new_cycle_and_write_b(base, snapshot, now=None):
            candidate = real_compute(base, snapshot, now)
            if "second" not in seen:
                seen["cycle"] = self._cycle_base_with_a_at_50(rig, diff)
                seen["second"] = manager.register_funds_write(rig["store"], seen["cycle"][0], ["000002"],
                                                              ("t", "a2"), "r2")
                seen["second"].submit()
            return candidate

        monkeypatch.setattr(manager, "compute", compute_then_new_cycle_and_write_b)
        assert manager.drain_funds_events() == 2
        assert first.wait(0) == "skipped:stale_base" and seen["second"].wait(0) == "published"
        self._assert_a_kept(rig, diff, *seen["cycle"])

"""写权模式下完整周期让出官净三步(W4),以及抽出的共用函数与周期原路径等价(W2)。全部离线。"""
import copy
from unittest.mock import patch

import pytest

from core.engine import monitor as monitor_mod
from core.engine import official_mode
from core.engine.monitor import LiveMonitorEngine
from web import cache_state


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cache_state.MONITOR_RESULT_CACHE.clear()
    monkeypatch.setenv("FC_MODEL_SHADOW", "0")
    monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
    monkeypatch.delenv(official_mode.MODE_ENV, raising=False)
    yield
    cache_state.MONITOR_RESULT_CACHE.clear()


def _item_cache(pending, act_date="2026-05-12", act_rate=0.5, window=None):
    item = {"code": "000001", "name": "测试基金", "shares": 100.0, "cost": 1.0,
            "history": [], "pending_sells": []}
    actual = {"rate": act_rate, "nav": 1.5, "base_nav": 1.5, "date": act_date}
    if window is not None:
        actual["window"] = window
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
        "actual": actual,
        "deviation": {"fit_mae": 0.2},
        "pending_estimates": pending,
    }
    return item, {"000001": entry}


def _estimate(item, cache):
    eng = LiveMonitorEngine()
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.4):
        eng._estimate_fund(item, cache, prices={}, bond_avg={}, max_price_date="20260513",
                           is_overseas_keys=set())
    return cache["000001"]


_PAIR_TABLES = ("error_history", "candidate_errors", "shadow_errors", "model_shadow_errors",
                "error_offset", "multi_session_diag", "official_rate_rejected", "pending_missing_diag")


class TestPairOfficialParity:
    def test_shared_pairing_matches_cycle_pairing(self):
        pending = {"20260512": {"rate": 0.8, "nav_date": "20260512", "source": "拟合"}}
        item, cache = _item_cache(copy.deepcopy(pending))
        expected = _estimate(item, cache)

        _, fresh = _item_cache(copy.deepcopy(pending))
        entry = fresh["000001"]
        paired = LiveMonitorEngine.pair_official(entry, code="000001", name="测试基金", act=entry["actual"])
        assert paired == ["20260512"]
        for key in _PAIR_TABLES:
            assert entry.get(key) == expected.get(key), key
        assert "20260512" not in entry.get("pending_estimates", {})

    def test_repeat_is_noop(self):
        pending = {"20260512": {"rate": 0.8, "nav_date": "20260512", "source": "拟合"}}
        _, cache = _item_cache(pending)
        entry = cache["000001"]
        LiveMonitorEngine.pair_official(entry, code="000001", name="测试基金", act=entry["actual"])
        snapshot = copy.deepcopy(entry)
        assert LiveMonitorEngine.pair_official(entry, code="000001", name="测试基金", act=entry["actual"]) == []
        assert entry == snapshot

    def test_write_mode_cycle_does_not_pair(self, monkeypatch):
        monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_WRITE)
        pending = {"20260512": {"rate": 0.8, "nav_date": "20260512", "source": "拟合"}}
        item, cache = _item_cache(pending)
        entry = _estimate(item, cache)
        assert "error_history" not in entry
        # 待配槽原样留给官净流;周期照常为新交易日开槽(留样仍归周期)。
        assert "20260512" in entry["pending_estimates"]
        assert "20260513" in entry["pending_estimates"]


class TestWriteModeCycleYields:
    def test_settlement_is_skipped_without_reading_funds(self, monkeypatch):
        monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_WRITE)

        class ForbiddenStore:
            def __getattr__(self, name):
                raise AssertionError(f"写权模式下周期不得碰资金表: {name}")

        fund_list = [{"code": "000001", "name": "测试基金", "shares": 1.0, "cost": 1.0, "history": [],
                      "pending_sells": [{"sell_date": "2026-05-11", "sell_shares": 1.0}]}]
        eng = LiveMonitorEngine()
        monkeypatch.setattr(eng, "_prefetch_settle_navs", lambda *a, **k: pytest.fail("不得预取结算净值"))
        assert eng._try_settle_pending(fund_list, {}, ForbiddenStore()) == []
        assert fund_list[0]["pending_sells"], "周期不得改内存里的待结算队列"

    @pytest.mark.parametrize("write_mode", [False, True])
    def test_nav_fetch_and_ledger_follow_mode(self, monkeypatch, write_mode):
        if write_mode:
            monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_WRITE)
        calls = {"nav": 0, "ledger": 0}
        eng = LiveMonitorEngine()
        act = {"date": "2026-05-12", "nav": 1.5, "base_nav": 1.49, "rate": 0.5}

        def nav_worker(code, cache=None):
            calls["nav"] += 1
            return code, dict(act), "network"

        def observe(acts, today_iso=None):
            calls["ledger"] += 1
            return 0

        monkeypatch.setattr(eng, "_fetch_nav_worker", nav_worker)
        monkeypatch.setattr(monitor_mod.nav_confirm_log, "observe_batch", observe)
        monkeypatch.setattr(monitor_mod.quote_stream, "acquire_partial", lambda *a, **k: ({}, None, frozenset()))
        monkeypatch.setattr(monitor_mod.quote_stream, "note_usage", lambda *a, **k: None)
        cache = {"000001": {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}}}
        eng._fetch_all_data([{"code": "000001", "name": "测试基金"}], cache)
        if write_mode:
            assert calls == {"nav": 0, "ledger": 0}
            assert "actual" not in cache["000001"], "写权模式下周期不写官净"
        else:
            assert calls == {"nav": 1, "ledger": 1}
            assert cache["000001"]["actual"]["date"] == "2026-05-12"


class TestApplyOfficial:
    def test_accept_writes_actual_and_reject_keeps_disk(self):
        from core.timeutil import today_bjt
        today = today_bjt()
        newer = {"date": "2026-05-12", "nav": 1.5, "base_nav": 1.49, "rate": 0.5}
        older = {"date": "2026-05-11", "nav": 1.49, "base_nav": 1.48, "rate": 0.2}
        entry = {}
        decision = monitor_mod.apply_official(entry, None, newer, source="network", today=today, now=1000.0)
        assert decision.accept and entry["actual"] == newer and entry["actual_ts"] == 1000.0
        decision = monitor_mod.apply_official(entry, newer, older, source="network", today=today, now=2000.0)
        assert not decision.accept and entry["actual"] == newer and entry["actual_ts"] == 1000.0

'v1.10.21 T56:估值循环的单基金异常隔离(`LiveMonitorEngine._estimate_fund_isolated` / `_degraded_row`)。'
import copy
import json
import logging
from decimal import Decimal

import pytest

from core import config
from core.engine.monitor import _EST_SOURCE_ISOLATED, LiveMonitorEngine
from core.money import D
from core.user_store import UserStore
from web.decimal_utils import DecimalJSONResponse


def _item(code, shares="100", cost="1.0000", name=None):
    try:
        total_cost = Decimal(shares) * Decimal(cost)
    except ArithmeticError:
        total_cost = shares
    return {"code": code, "name": name or f"基金{code}", "shares": shares, "cost": cost,
            "total_cost": total_cost,
            "created": "2026-01-05", "history": []}


def _entry(nav="1.2000", base="1.1000"):
    return {
        "actual": {"date": "2026-09-17", "nav": nav, "base_nav": base, "rate": 9.09},
        "error_history": [{"date": "2026-09-16", "est": 1.0, "official": 0.9, "diff": 0.1}],
    }


def _ok_row(item):
    return {"code": item["code"], "name": item["name"], "shares": D(item["shares"]), "cost": D("100"),
            "market_val": D("120"), "daily_est_pnl": D("1.5"), "daily_actual_pnl": D("10"),
            "region": "A", "is_today_real": False, "est_rate": 1.25, "success": True}


def _engine(fail_codes=(), mutate=None, exc=None):
    """`_estimate_fund` 拍死:fail_codes 里的基金(可先 mutate cache)抛异常,其余返回正常行。"""
    eng = LiveMonitorEngine()
    exc = exc or RuntimeError("boom")

    def fake_estimate(item, cache, prices, bond_avg, max_date, keys, fx_rates=None):
        code = item["code"]
        if code in fail_codes:
            if mutate is not None:
                mutate(cache, code)
            raise exc
        return _ok_row(item)

    eng._estimate_fund = fake_estimate
    eng._build_intraday_pnl_snapshot = lambda entry, row, today: {"stub": True}
    return eng


def _cycle(eng, fund_list, cache):
    return eng._estimate_cycle_results(fund_list, cache, {}, {}, "20260918", set(), {})


class TestIsolation:
    def test_one_failure_isolated_others_continue(self):
        # ①
        funds = [_item("A"), _item("B"), _item("C")]
        cache = {"A": _entry(), "B": _entry(), "C": _entry()}
        eng = _engine(fail_codes=("B",))
        results = _cycle(eng, funds, cache)
        assert [r["code"] for r in results] == ["A", "B", "C"]
        assert results[0]["success"] is True and results[2]["success"] is True
        bad = results[1]
        assert bad["success"] is False
        assert bad["est_rate"] is None and bad["est_nav"] is None and bad["candidates"] == []
        assert bad["market_val"] == Decimal("120.0000")          # 100 份 × 官净 1.2
        assert bad["daily_actual_pnl"] == Decimal("10.0000")     # 100 × (1.2 − 1.1)
        assert bad["daily_est_pnl"] == Decimal("0")
        assert bad["cost"] == Decimal("100.0000")
        assert bad["est_source"] == _EST_SOURCE_ISOLATED
        assert bad["confidence"] == "low" and "RuntimeError" in bad["confidence_reason"]
        assert bad["is_today_real"] is False and bad["pending"] is False
        assert bad["actual"]["nav"] == "1.2000"
        assert eng._cycle_estimate_failures == ["B"]

    def test_entry_rolled_back_to_pre_estimate_shape(self):
        # ② estimate 途中写了半截 pending 槽 + 动了 error_history → 异常后整份放回。
        cache = {"B": _entry()}
        before = copy.deepcopy(cache["B"])

        def mutate(c, code):
            c[code].setdefault("pending_estimates", {})["20260918"] = {"rate": 9.9}
            c[code]["error_history"].append({"date": "2026-09-17", "est": 5.0, "official": 1.0, "diff": 4.0})

        _cycle(_engine(fail_codes=("B",), mutate=mutate), [_item("B")], cache)
        assert cache["B"] == before
        assert "pending_estimates" not in cache["B"]

    def test_entry_created_during_estimate_is_popped(self):
        # ③
        cache = {}

        def mutate(c, code):
            c.setdefault(code, {})["pending_estimates"] = {"20260918": {"rate": 1.0}}

        results = _cycle(_engine(fail_codes=("B",), mutate=mutate), [_item("B")], cache)
        assert "B" not in cache
        assert results[0]["success"] is False and results[0]["market_val"] == Decimal("0")

    def test_partial_observations_truncated(self):
        # ④ A 的观测保留,B 半截观测截掉。
        eng = _engine(fail_codes=("B",), mutate=lambda c, code: eng._cycle_replay_observations.append(("B", {"half": True})))
        eng._cycle_replay_observations = [("A", {"probe": True})]
        _cycle(eng, [_item("A"), _item("B")], {"A": _entry(), "B": _entry()})
        assert eng._cycle_replay_observations == [("A", {"probe": True})]

    def test_missing_actual_still_yields_degraded_row(self):
        # ⑤
        results = _cycle(_engine(fail_codes=("B",)), [_item("B")], {"B": {"error_history": []}})
        assert len(results) == 1
        bad = results[0]
        assert bad["success"] is False and bad["market_val"] == Decimal("0") and bad["shares"] == Decimal("100")
        assert bad["actual"] == {}

    def test_warning_logged_with_code_and_type(self, caplog):
        # ⑥
        with caplog.at_level(logging.WARNING, logger="core.engine.monitor"):
            _cycle(_engine(fail_codes=("B",), exc=KeyError("nav")), [_item("B")], {"B": _entry()})
        msgs = [r.getMessage() for r in caplog.records if "估值异常已隔离" in r.getMessage()]
        assert msgs and "B" in msgs[0] and "KeyError" in msgs[0]

    def test_summary_and_json_accept_degraded_row(self):
        # ⑦ 真 compute_summary(Decimal 汇总)+ 响应类序列化(allow_nan=False)。
        eng = _engine(fail_codes=("B",))
        results = _cycle(eng, [_item("A"), _item("B")], {"A": _entry(), "B": _entry()})
        summary = eng.compute_summary(results)
        assert summary["total_market_val"] == Decimal("240.0000")   # 120(A 正常行)+ 120(B 按官净)
        assert summary["total_est_pnl"] == Decimal("1.5")           # B 不贡献预估
        body = DecimalJSONResponse(content={}).render({"results": results, "summary": summary})
        parsed = json.loads(body)
        assert parsed["results"][1]["success"] is False and parsed["results"][1]["est_rate"] is None

    def test_failure_list_resets_between_rounds(self):
        # CAS 重试会再次进入 _estimate_cycle_results:上一轮失败名单不残留。
        eng = _engine(fail_codes=("B",))
        _cycle(eng, [_item("B")], {"B": _entry()})
        assert eng._cycle_estimate_failures == ["B"]
        eng._estimate_fund = lambda item, *a, **k: _ok_row(item)
        _cycle(eng, [_item("B")], {"B": _entry()})
        assert eng._cycle_estimate_failures == []

    def test_degraded_row_builder_failure_drops_row_but_not_cycle(self, monkeypatch):
        # 降级行本身都造不出(极端脏 item):不出行、不中止整轮,失败码仍登记。
        from core.engine import monitor as monitor_module

        monkeypatch.setattr(monitor_module.regions, "classify_region", lambda name: (_ for _ in ()).throw(ValueError("x")))
        eng = _engine(fail_codes=("B",))
        results = _cycle(eng, [_item("A"), _item("B")], {"A": _entry(), "B": _entry()})
        assert [r["code"] for r in results] == ["A"]
        assert eng._cycle_estimate_failures == ["B"]

    def test_degraded_row_survives_decimal_overflow(self):
        # 份额 1e999999(合法有限 Decimal)× 官净 12 超 Decimal Emax → decimal.Overflow:
        # 降级行仍出(市值 / 成本 / 盈亏按 0、success=False),不因第二次异常丢行。
        results = _cycle(_engine(fail_codes=("B",)), [_item("B", shares="1e999999", cost="12")],
                         {"B": _entry(nav="12.0000", base="11.0000")})
        assert len(results) == 1
        bad = results[0]
        assert bad["success"] is False
        assert bad["market_val"] == Decimal("0") and bad["cost"] == Decimal("0") and bad["daily_actual_pnl"] == Decimal("0")
        assert bad["shares"] == Decimal("1E+999999")

    def test_no_failure_path_unchanged(self):
        # 无异常时行为逐字不变:无 estimate_failed、无 warning 路径、行原样。
        eng = _engine()
        results = _cycle(eng, [_item("A")], {"A": _entry()})
        assert results == [_ok_row(_item("A"))]
        assert eng._cycle_estimate_failures == []


class TestDegradedRowConsumers:
    """consumer-side(自审 #2):降级行要能穿过持仓投影与快照写入,市值按官净计入、不炸 JSON。"""

    def test_positions_payload_and_snapshot_accept_degraded_row(self, monkeypatch, tmp_path):
        from tests.store_helpers import FakeStore
        from web import fund_ops
        from web.services import snapshot_service as S

        funds = [_item("A"), _item("B")]
        cache_file = tmp_path / "quant_engine_cache.json"
        cache_file.write_text(json.dumps({"_version": config.CACHE_VERSION, "A": _entry(), "B": _entry()}), encoding="utf-8")
        monkeypatch.setattr(config, "CACHE_FILE", cache_file)
        monkeypatch.setattr(config, "DATA_DIR", tmp_path)
        monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
        monkeypatch.setattr(fund_ops, "_fetch_ljjz_network", lambda need: {})
        S._LAST_SNAP_DATE.clear()
        store = FakeStore(funds, root=tmp_path)

        results = _cycle(_engine(fail_codes=("B",)), funds, {"A": _entry(), "B": _entry()})
        monitor = {"results": results, "fund_list": funds, "summary": {}, "market_times": {}}

        payload = fund_ops.build_positions_payload(monitor, store=store)
        body = json.loads(DecimalJSONResponse(content={}).render(payload))
        by_code = {p["code"]: p for p in body["positions"]}
        assert by_code["B"]["is_today_real"] is False
        assert Decimal(by_code["B"]["market_val"]) == Decimal("120.0000")      # 100 份 × 官净 1.2

        S.record_daily_snapshot(monitor, store=store)
        history = S._load_history(store)
        assert len(history) == 1 and history[0]["fund_count"] == 2
        assert history[0]["market_val"] == 240.0                                # A 120 + B 按官净 120


# ══ ⑧ run_monitor 端到端(镜像 test_user_cache_guard 的 harness 拍法)══════════════════


@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    from web import cache_state
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    yield tmp_path


def _harness(fail_codes=()):
    eng = LiveMonitorEngine()

    def fake_estimate(item, cache, prices, bond_avg, max_date, keys, fx_rates=None):
        code = item["code"]
        entry = cache.setdefault(code, {})
        if code in fail_codes:
            entry["pending_estimates"] = {"20260918": {"rate": 9.9}}   # 半截写入,必须被回滚
            raise RuntimeError("boom")
        entry["error_offset"] = 0.25                                    # 正常基金的本轮写入,必须落盘
        return _ok_row(item)

    eng._init_strategies = lambda fund_list, cache: None
    eng._maybe_refresh_anchors = lambda fund_list: None
    eng._fetch_all_data = lambda fund_list, cache: {}
    eng._prefetch_settle_navs = lambda fund_list, cache: {}
    eng._compute_market_times = lambda prices: {}
    eng._compute_bond_averages = lambda codes, cache: {}
    eng._portfolio_needs_fx = lambda fund_list, cache: False
    eng._shadow_needs_fx = lambda: False
    eng._holding_shadow_needs_fx = lambda: False
    eng._estimate_fund = fake_estimate
    eng._build_intraday_pnl_snapshot = lambda entry, row, today: {"stub": True}
    return eng


class TestRunMonitorEndToEnd:
    def test_summary_records_failure_and_disk_entry_unchanged(self, env):
        store = UserStore("alice")
        with store.lock:
            store.save_funds([_item("A"), _item("B")])
            store.save_user_cache({})
        fund_list = store.load_funds()
        config.save_cache({"A": _entry(), "B": _entry()})
        disk_before_b = copy.deepcopy(config.load_cache()["B"])

        results, _times, _msgs, summary = _harness(fail_codes=("B",)).run_monitor(fund_list, store=store)

        assert summary["estimate_failed"] == ["B"]
        assert [r["code"] for r in results] == ["A", "B"] and results[1]["success"] is False
        disk = config.load_cache()
        assert disk["B"] == disk_before_b                      # 半截 pending 槽没有落盘
        assert disk["A"]["error_offset"] == 0.25               # 其余基金本轮写入照常落盘

    def test_no_failure_has_no_estimate_failed_key(self, env):
        store = UserStore("alice")
        with store.lock:
            store.save_funds([_item("A")])
            store.save_user_cache({})
        config.save_cache({"A": _entry()})
        _results, _t, _m, summary = _harness().run_monitor(store.load_funds(), store=store)
        assert "estimate_failed" not in summary

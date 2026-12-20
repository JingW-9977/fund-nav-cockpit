"""写权模式下完整周期(经 `monitor_service` 的正式入口、真实引擎)只读官净,不取官净、不入账、不结算、不配对(W4)。

对照组(关闭模式)同一份数据跑一轮:周期照旧取官净、记入账基线、结算到期卖出、配对待配槽 —— 证明两种模式的
差别恰好是这三步,其余(留样开槽、合计、守门)照常。只拍死网络边界,数据根全部指向 tmp。
"""
import json
import time
from datetime import timedelta
from decimal import Decimal

import pytest

from core import config, nav_confirm_log
from core import quant_cache_store as qstore
from core import user_cache_guard as guard
from core.engine import monitor as monitor_mod
from core.engine import official_mode
from core.timeutil import today_bjt
from core.user_store import UserStore
from web import cache_state, fund_ops
from web.services import monitor_service as ms
from web.services import snapshot_service as snap

CODE = "005827"
NAME = "易方达蓝筹精选"


@pytest.fixture(autouse=True)
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    config.CACHE_FILE.write_text(json.dumps({"_version": config.CACHE_VERSION}), encoding="utf-8")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", tmp_path / "nav_confirm_log.json")
    nav_confirm_log._reset_mem_cache()
    monkeypatch.setattr(monitor_mod, "peek_all_resolved", lambda: {})
    monkeypatch.setenv("FC_MODEL_SHADOW", "0")
    monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")

    def _reset():
        cache_state.READ_CACHE.clear()
        cache_state.MONITOR_RESULT_CACHE.clear()
        snap._LAST_SNAP_DATE.clear()
        guard.reset_stats()
        qstore._memo.clear()
        qstore._manifest_memo.clear()

    _reset()
    yield tmp_path
    _reset()
    nav_confirm_log._reset_mem_cache()


def _days():
    nav_day = today_bjt() - timedelta(days=1)
    return nav_day.strftime("%Y-%m-%d"), nav_day.strftime("%Y%m%d")


@pytest.fixture
def store(env):
    day, ymd = _days()
    s = UserStore("alice")
    s.ensure_dirs()
    with s.lock:
        s.save_funds([{
            "code": CODE, "name": NAME, "shares": "100", "cost": "1.5000", "total_cost": "150.00",
            "created": "2026-01-05",
            "history": [{"type": "buy", "date": "2026-01-05", "shares": "100", "nav": "1.5000"}],
            "pending_sells": [{"sell_date": day, "sell_shares": "10", "old_cost": "1.5000", "fee_rate": "0"}],
        }])
    with config.CACHE_LOCK:
        cache = config.load_cache()
        cache[CODE] = {
            "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
            "actual": {"date": day, "nav": "2.0000", "base_nav": "1.9900", "base_date": "", "rate": 0.5},
            # 官净 10 小时前写入:关闭 / 影子模式下早已过期(周期会重新取),写权模式下由官净流负责、不过期。
            "actual_ts": time.time() - 10 * 3600,
            "pending_estimates": {ymd: {"rate": 0.8, "nav_date": ymd, "source": "拟合"}},
        }
        config.save_cache(cache)
    return s


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    eng = ms.monitor_engine
    calls = {"nav": 0, "settle_nav": 0}
    day, _ = _days()

    def nav_worker(code, cache=None):
        calls["nav"] += 1
        return code, {"date": day, "nav": Decimal("2.0000"), "base_nav": Decimal("1.9900"),
                      "base_date": "", "rate": 0.5}, "network"

    def settle_nav(*a, **k):
        calls["settle_nav"] += 1
        return None

    monkeypatch.setattr(eng, "_maybe_refresh_anchors", lambda fund_list: None)
    monkeypatch.setattr(eng, "_fetch_nav_worker", nav_worker)
    monkeypatch.setattr(eng, "_submit_holding_fetches", lambda fund_list: None)
    monkeypatch.setattr(eng, "_collect_holding_results", lambda: {})
    monkeypatch.setattr(eng, "_collect_holding_v2_rows", lambda: {})
    monkeypatch.setattr(monitor_mod.quote_stream, "acquire_partial", lambda *a, **k: None)
    monkeypatch.setattr(monitor_mod.FETCHER, "get_prices", lambda codes: {})
    monkeypatch.setattr(monitor_mod.FETCHER, "get_settle_nav", settle_nav)
    monkeypatch.setattr(eng, "_calc_fit_rate",
                        lambda strat, nav_date, prices: 0.8 if (strat or {}).get("anchor") else None)
    monkeypatch.setattr(eng, "_portfolio_needs_fx", lambda fund_list, cache: False)
    monkeypatch.setattr(eng, "_shadow_needs_fx", lambda: False)
    monkeypatch.setattr(eng, "_holding_shadow_needs_fx", lambda: False)
    monkeypatch.setattr(fund_ops, "_fetch_ljjz_network",
                        lambda need: {k: {"ljjz": "9.99", "dwjz": "9.88"} for k in need})
    return calls


def _disk_entry():
    return dict(config.load_cache_raw_view((CODE,)).get(CODE) or {})


@pytest.mark.parametrize("write_mode", [True, False])
def test_full_cycle_yields_exactly_the_three_official_steps(store, env, no_network, monkeypatch, write_mode):
    if write_mode:
        monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_WRITE)
    else:
        monkeypatch.delenv(official_mode.MODE_ENV, raising=False)
    # 模式在进程启动时定、运行中不变;这里在播种之后才切模式,先丢掉播种时按旧模式清理过的内存缓存。
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    day, ymd = _days()
    data = ms.get_monitor_result(store=store)
    (row,) = data["results"]
    assert row["code"] == CODE and row["shares"] is not None, "两种模式下基金都照常出行"
    disk_row = store.load_funds_table().rows[0]
    entry = _disk_entry()
    log_exists = (env / "nav_confirm_log.json").exists()
    if write_mode:
        assert no_network == {"nav": 0, "settle_nav": 0}, "写权模式下周期不取官净、不取结算净值"
        assert disk_row["pending_sells"], "写权模式下周期不结算"
        assert len(disk_row["history"]) == 1
        assert not log_exists, "写权模式下周期不写入账账本"
        assert "error_history" not in entry and ymd in entry["pending_estimates"], "写权模式下周期不配对"
        assert entry["actual"]["date"] == day, "盘上官净原样保留,不因时间戳旧而过期"
        assert time.time() - entry["actual_ts"] > 9 * 3600, "周期不写官净(含时间戳)"
    else:
        assert no_network["nav"] == 1
        assert not disk_row.get("pending_sells") and disk_row["history"][-1]["type"] == "sell"
        assert log_exists
        assert [r["date"] for r in entry["error_history"]] == [day]
        assert ymd not in (entry.get("pending_estimates") or {})


@pytest.mark.parametrize("write_mode", [True, False])
def test_full_cycle_leaves_evidence_pairing_to_the_stream(store, env, monkeypatch, write_mode):
    """复审 P1-4:写权模式下完整周期只追加证据观测、从不配对(误差表里已有官净也不配);
    关闭模式照旧在周期尾部用已配误差表配对证据。"""
    from core.valuation import evidence_ledger, ledger_v3

    if write_mode:
        monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_WRITE)
    else:
        monkeypatch.delenv(official_mode.MODE_ENV, raising=False)
    # 同上:模式在播种之后才切,先丢掉按旧模式清理过的内存缓存。
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    day, _ymd = _days()
    ledger_path = env / "valuation_replay_ledger.json"
    ledger_v3.initialize(ledger_v3.directory(ledger_path))
    # 早先一轮周期留下的官净前预测(虚构)。
    early, reasons = evidence_ledger.make_observation_with_reasons(
        code=CODE, candidate="holding_top10", formula_version="holding_v2", basket_fingerprint="basket-a",
        target_nav_date=day, estimate=0.42, capture_phase=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="cn", eligible=True, display_policy_version="display_policy_v1",
    )
    assert not reasons
    evidence_ledger.flush_observations([(CODE, early)], {}, path=ledger_path)
    calls = []
    real_append, real_flush = evidence_ledger.append_observations, evidence_ledger.flush_observations
    monkeypatch.setattr(monitor_mod.evidence_ledger, "append_observations",
                        lambda *a, **k: calls.append("append") or real_append(*a, **k))
    monkeypatch.setattr(monitor_mod.evidence_ledger, "flush_observations",
                        lambda *a, **k: calls.append("flush") or real_flush(*a, **k))
    if write_mode:
        # 官净流已把该日官净配进误差表并提交。
        with config.CACHE_LOCK:
            cache = config.load_cache()
            monitor_mod.LiveMonitorEngine.pair_official(
                cache[CODE], code=CODE, name=NAME, act=cache[CODE]["actual"],
            )
            config.save_cache(cache)
        assert [r["date"] for r in _disk_entry()["error_history"]] == [day]

    ms.get_monitor_result(store=store)
    fund = evidence_ledger.read_store(ledger_path)["funds"][CODE]
    if write_mode:
        assert early["id"] in {r["id"] for r in fund["pending"]} and fund["paired"] == [], "周期不配对证据"
        assert calls == ["append"], "写权模式下周期只走只追加入口"
        # 官净流用已提交的官方值配对，恰好一次。
        rates = evidence_ledger.official_rates_from_cache({CODE: _disk_entry()})
        assert evidence_ledger.pair_official_outcomes(rates, path=ledger_path)["paired"] == 1
        assert evidence_ledger.pair_official_outcomes(rates, path=ledger_path)["paired"] == 0
    else:
        assert calls == ["flush"]
        assert [r["id"] for r in fund["paired"]] == [early["id"]]

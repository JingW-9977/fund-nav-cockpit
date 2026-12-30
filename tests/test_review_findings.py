"""全项目审查发现的时间、缓存、认证与并发边界回归。"""
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier, Event
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from core import config
from core.engine import fx_rates
from core.engine.monitor import LiveMonitorEngine
from core.valuation import candidates, evaluation, evidence_ledger, fx_quality, nav_alignment
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS
from scripts import create_readonly_user
from web import auth, cache_state
from web.services import monitor_service
from starlette.requests import Request
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


@pytest.mark.parametrize("fit_day,expected", [
    ("20260904", {"fit": 2.0}),
    ("20260902", {"fit": None}),          # 锚报价还停在已公布的净值日:不是新一天的估值
])
def test_fit_candidate_needs_a_quote_newer_than_the_latest_nav(fit_day, expected):
    rates, _ = LiveMonitorEngine()._candidate_snapshot(
        {"algo_id": "INDEX", "anchor": "sh000300"},
        {"sh000300": {"date": fit_day, "change_pct": 2.0}},
        {}, False, "20260902", code="000001",
    )
    assert rates == expected            # v1.16.0:基础候选只有 fit(gsz / hybrid 已退役,快照里不再有它们的键)


@pytest.mark.parametrize("age", [2 * 86400, 901, -61])
def test_stale_fx_does_not_reenter_through_failure_cache(monkeypatch, age):
    now = time.time()
    quote = {"change_pct": 0.8, "ts": now - age}
    monkeypatch.setattr(fx_rates, "_FX_CACHE", {
        "data": {"USDCNH": quote}, "ts": now, "last_fail_ts": now,
    })
    assert fx_rates.fetch_fx_rates() == {}
    assert candidates.fx_pct_for_anchor("usINX", {"USDCNH": quote}) == (None, None)


def test_recent_fx_survives_a_short_source_failure(monkeypatch):
    now = time.time()
    quote = {"change_pct": 0.8, "ts": now - 80}
    monkeypatch.setattr(fx_rates, "_FX_CACHE", {
        "data": {"USDCNH": quote}, "ts": now - 80, "last_fail_ts": now,
    })
    assert fx_rates.fetch_fx_rates() == {"USDCNH": quote}


@pytest.mark.parametrize("quote_time", ["2026-09-04T15:55:00", "2026-09-07T10:00:00"])
def test_fx_must_share_anchor_session_even_when_fresh(monkeypatch, quote_time):
    timestamp = datetime.fromisoformat(quote_time).replace(tzinfo=ZoneInfo("America/New_York")).timestamp()
    monkeypatch.setattr(fx_quality, "time", SimpleNamespace(time=lambda: timestamp))
    engine = LiveMonitorEngine()
    rates, _ = engine._candidate_snapshot(
        {"algo_id": "INDEX", "anchor": "usINX"}, {"usINX": {"date": "20260904", "change_pct": 2}},
        {"USDCNH": {"ts": timestamp, "change_pct": 0.2}}, True, "20260903",
    )
    assert rates["fit"] == (2.2 if quote_time.startswith("2026-09-04") else None)
    engine._cycle_shadow_map = {"x": ["usINX"]}
    shadow = engine._shadow_snapshot("x", "20260903", {"usINX": {"date": "20260904", "change_pct": 2}},
                                    {"USDCNH": {"ts": timestamp, "change_pct": 0.2}})
    assert shadow == ({"usINX": 2.2} if quote_time.startswith("2026-09-04") else {})


def test_missing_fx_excludes_foreign_fit_candidate():
    rates, _ = LiveMonitorEngine()._candidate_snapshot(
        {"algo_id": "INDEX", "anchor": "usINX"}, {"usINX": {"date": "20260904", "change_pct": 2}}, {}, True, "20260903",
    )
    assert rates == {"fit": None}


def test_missing_fx_preserves_previous_complete_pending_slot(monkeypatch):
    from copy import deepcopy
    timestamp = datetime(2026, 9, 4, 15, 55, tzinfo=ZoneInfo("America/New_York")).timestamp()
    monkeypatch.setattr(fx_quality, "time", SimpleNamespace(time=lambda: timestamp))
    code = "999998"
    monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, code, {"mode": nav_alignment.NAV_DAY_MODE_US_SAME})
    cache = {code: {
        "strategy": {"algo_id": "INDEX", "anchor": "usINX", "desc": "测试"},
        "actual": {"nav": 1.0, "base_nav": 1.0, "rate": 0.0, "date": "2026-09-03"},
    }}
    engine = LiveMonitorEngine()
    args = dict(prices={"usINX": {"date": "20260904", "change_pct": 2}}, bond_avg={}, max_price_date="20260904", is_overseas_keys=set())
    engine.estimate_one(code, "测试QDII", cache, **args,
                        fx_rates={"USDCNH": {"ts": timestamp, "change_pct": 0.2}})
    pending = deepcopy(cache[code]["pending_estimates"]["20260904"])
    engine.estimate_one(code, "测试QDII", cache, **args, fx_rates={})
    assert cache[code]["pending_estimates"]["20260904"] == pending


@pytest.mark.parametrize("captured_time,later", [
    ("2026-09-03T16:05:00", "2026-09-04T01:00:00"),
    ("2026-09-04T16:05:00", "2026-09-05T01:00:00"),
    ("2026-09-04T16:05:00", "2026-09-07T09:00:00"),
])
def test_closed_session_keeps_its_validated_fx_after_midnight(monkeypatch, captured_time, later):
    capture_clock = datetime.fromisoformat(captured_time).replace(tzinfo=ZoneInfo("America/New_York"))
    session_day = capture_clock.strftime("%Y%m%d")
    timestamp = capture_clock.timestamp()
    monkeypatch.setattr(fx_quality, "time", SimpleNamespace(time=lambda: timestamp))
    engine = LiveMonitorEngine()
    # 仅隔离实际运行当天的休市展示判断；FX、候选、pending 与持久化路径使用真实实现。
    monkeypatch.setattr(engine, "_anchor_traded_today", lambda *a: None)
    code = "999998"
    monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, code, {"mode": nav_alignment.NAV_DAY_MODE_US_SAME})
    cache = {code: {
        "strategy": {"algo_id": "INDEX", "anchor": "usINX", "desc": "测试"},
        "actual": {"nav": 1.0, "base_nav": 1.0, "rate": 0.0, "date": "2026-09-02"},
    }}
    prices = {"usINX": {"date": session_day, "change_pct": 2}}
    args = dict(prices=prices, bond_avg={}, max_price_date=session_day, is_overseas_keys=set())
    engine.estimate_one(code, "测试QDII", cache, **args,
                        fx_rates={"USDCNH": {"ts": timestamp - 300, "change_pct": 0.2}})
    # 16:05 收到 16:00 发出的报价。序列化往返等价于进程重启，不能只依赖内存缓存撑过美东午夜。
    cache = json.loads(json.dumps(cache))
    captured = cache[code]["session_fx_quotes"]["usINX"]["captured_at"]
    timestamp = datetime.fromisoformat(later).replace(tzinfo=ZoneInfo("America/New_York")).timestamp()
    result = engine.estimate_one(code, "测试QDII", cache, **args,
                                 fx_rates={"USDCNH": {"ts": timestamp, "change_pct": -1.0}})
    assert result.est_source.startswith("拟合")
    assert cache[code]["pending_estimates"][session_day]["candidates"]["fit"] == pytest.approx(2.2)
    assert cache[code]["session_fx_quotes"]["usINX"]["captured_at"] == captured
    assert candidates.fx_pct_for_anchor("usINX", {"USDCNH": {"ts": captured, "change_pct": 0.2}}) == (None, None)


@pytest.mark.parametrize("case", ["open", "new_session", "changed_price", "invalid_capture", "too_old", "cold"])
def test_session_fx_cannot_be_relabelled_or_used_as_live_quote(monkeypatch, case):
    timestamp = datetime(2026, 9, 4, 15, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
    monkeypatch.setattr(fx_quality, "time", SimpleNamespace(time=lambda: timestamp))
    entry = {}
    prices = {"usINX": {"date": "20260904", "change_pct": 2}}
    candidates.bind_session_fx(entry, prices, {"USDCNH": {"ts": timestamp, "change_pct": 0.2}})
    timestamp += 30 * 60 if case == "open" else 2 * 86400
    if case == "new_session":
        prices["usINX"]["date"] = "20260907"
    elif case == "changed_price":
        prices["usINX"]["change_pct"] = 3
    elif case == "invalid_capture":
        entry["session_fx_quotes"]["usINX"]["quote"]["ts"] -= 3600
    elif case == "too_old":
        timestamp += 8 * 86400
    elif case == "cold":
        entry = {}
    rates = candidates.bind_session_fx(entry, prices, {})
    assert candidates.calc_fx_adjustment({"algo_id": "INDEX", "anchor": "usINX"},
                                         "20260903", prices, rates) == (0.0, None)


def _earnings_fund(code, nav_rows, *, buy_day, shares=1000):
    from core.data import DataFetcher
    from core.monthly_earnings import EarningsFund
    from core.portfolio_returns import build_share_timeline, nav_series_from_total_return_rows

    fund = {"code": code, "shares": str(shares),
            "history": [{"type": "buy", "date": buy_day, "shares": str(shares), "nav": "1"}]}
    nav = nav_series_from_total_return_rows(DataFetcher._build_total_return_series(
        [{"FSRQ": day, "DWJZ": str(value)} for day, value in nav_rows]))
    return EarningsFund(code, build_share_timeline(fund, nav), nav)


def test_missing_official_day_is_not_zero_or_later_daily_profit():
    from datetime import date
    from core.monthly_earnings import DAY_PARTIAL, build_monthly_earnings

    gap = _earnings_fund("000001", [("2026-08-28", 1.0), ("2026-09-01", 1.2)], buy_day="2026-08-28")
    peer = _earnings_fund("000002", [("2026-08-28", 1.0), ("2026-08-31", 1.0), ("2026-09-01", 1.0)],
                          buy_day="2026-08-28", shares=1)
    result = build_monthly_earnings([gap, peer], end_day=date(2026, 9, 30))
    days = {day["date"].isoformat(): day for day in result["days"]}
    for iso in ("2026-08-31", "2026-09-01"):
        assert days[iso]["status"] == DAY_PARTIAL and days[iso]["missing_codes"] == ["000001"]
        assert days[iso]["pnl"] == 0        # 缺口两侧都不把 0.2 的涨幅挪到后一天冒充当日收益


def test_known_weekend_may_use_friday_as_opening_nav():
    from datetime import date
    from core.monthly_earnings import DAY_COMPLETE, build_monthly_earnings

    fund = _earnings_fund("000001", [("2026-08-28", 1.0), ("2026-08-31", 1.2)], buy_day="2026-08-28")
    # 截到最新官净日：之后的交易日只会是待公布行，与本条的周末承接无关。
    result = build_monthly_earnings([fund], end_day=date(2026, 8, 31))
    (day,) = result["days"]
    assert day["status"] == DAY_COMPLETE and day["pnl"] == 200


def test_known_weekend_survives_missing_annual_calendar(monkeypatch):
    from datetime import date
    from core import monthly_earnings

    def unknown(_):
        raise NotImplementedError
    monkeypatch.setattr(monthly_earnings, "is_trading_day", unknown)
    fund = _earnings_fund("000001", [("2027-01-08", 1.2), ("2027-01-12", 1.3)], buy_day="2027-01-08")
    assert monthly_earnings._gap_is_confirmed_closure(fund, date(2027, 1, 8), date(2027, 1, 10)) is True
    assert monthly_earnings._gap_is_confirmed_closure(fund, date(2027, 1, 8), date(2027, 1, 11)) is False


@pytest.mark.parametrize("scope", ["review-user", None])
def test_invalidation_during_builder_does_not_republish_old_result(scope):
    entered, release = Event(), Event()
    cache_state.invalidate_read_cache()

    def old_builder():
        entered.set()
        assert release.wait(5)
        return "old"

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(cache_state.get_cached_read, "funds", old_builder, "review-user")
        try:
            assert entered.wait(5)
            cache_state.invalidate_read_cache("funds", scope=scope)
        finally:
            release.set()
        assert pending.result() == "old"
    assert cache_state.get_cached_read("funds", lambda: "new", "review-user") == "new"


@pytest.mark.parametrize("kind", ["monitor", "monitor_result", "positions"])
def test_monitor_invalidation_while_computing_forces_next_read_to_rebuild(monkeypatch, kind):
    entered, release = Event(), Event()
    calls = []
    cache_state.invalidate_read_cache()
    monkeypatch.setattr(monitor_service, "_load_fund_list", lambda _: [])
    monkeypatch.setattr(monitor_service, "record_daily_snapshot", lambda *a, **k: None)
    monkeypatch.setattr(monitor_service, "_record_monitor_cache_size", lambda: None)

    def run(*_, **__):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert release.wait(5)
        return [], {}, [], {}

    monkeypatch.setattr(monitor_service.monitor_engine, "run_monitor", run)
    with ThreadPoolExecutor(max_workers=1) as pool:
        old = pool.submit(monitor_service.get_monitor_result, STORE)
        try:
            assert entered.wait(5)
            cache_state.invalidate_read_cache(kind)
        finally:
            release.set()
        previous = old.result(timeout=5)
    assert monitor_service._reuse_monitor_slot(STORE.username, previous, []) is None
    assert monitor_service.get_monitor_result(store=STORE)["cached"] is False
    assert len(calls) == 2


def test_account_update_revokes_old_session_and_rebinds_new_session(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth, "SESSION_DIR", sessions)
    monkeypatch.setattr(create_readonly_user, "AUTH_FILE", auth_file)
    monkeypatch.setattr(create_readonly_user, "_read_password", lambda _: "test-password")
    monkeypatch.setattr(create_readonly_user, "_hash_password", lambda _: "new-test-hash")
    config.save_auth_config(auth_file, {"users": {
        "reader": {"role": "read_only", "owner": "owner_a", "hash": "test-hash"},
        "owner_a": {"role": "user"}, "owner_b": {"role": "user"},
    }})
    old, _ = auth._issue_session("reader", role="read_only")
    assert auth._session_get(old) is not None
    assert create_readonly_user.main(["--user", "reader", "--owner", "owner_b"]) == 0
    assert auth._session_get(old) is None
    new, _ = auth._issue_session("reader", role="read_only")
    assert auth._session_get(new) is not None
    assert auth._data_username_for("reader") == "owner_b"


def test_verified_request_keeps_owner_from_same_auth_snapshot(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path)
    old_config = {"users": {"reader": {"role": "read_only", "owner": "owner_a"}}}
    config.save_auth_config(auth_file, old_config)
    token, _ = auth._issue_session("reader", role="read_only")
    request = Request({"type": "http", "method": "GET", "path": "/api/funds",
                       "headers": [(b"cookie", f"fctoken={token}".encode())]})
    monkeypatch.setattr(auth, "_cleanup_expired", lambda: None)
    user = auth.verify_session(request)
    config.save_auth_config(auth_file, {"users": {"reader": {"role": "read_only", "owner": "owner_b"}}})
    assert auth.current_user_store(user, request).username == "owner_a"
    assert auth._session_get(token) is None


def test_deleted_then_recreated_account_never_revalidates_old_session(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path)
    original = {"users": {"reader": {"role": "user"}}}
    config.save_auth_config(auth_file, original)
    token, _ = auth._issue_session("reader", role="user")
    config.save_auth_config(auth_file, {"users": {}})
    config.save_auth_config(auth_file, original)
    assert auth._session_get(token) is None


def test_corrupt_auth_never_deletes_sessions_or_reinitializes_accounts(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path)
    config.save_auth_config(auth_file, {"users": {"reader": {"role": "user"}}})
    token, _ = auth._issue_session("reader", role="user")
    original = auth_file.read_bytes()
    auth_file.write_text("{", encoding="utf-8")
    assert auth._session_get(token) is None
    assert auth._session_path(token).exists()
    with pytest.raises(auth.HTTPException) as exc:
        auth.load_auth_config()
    assert exc.value.status_code == 503
    assert auth_file.read_text(encoding="utf-8") == "{"
    auth_file.write_bytes(original)
    assert auth._session_get(token) is not None


def test_account_update_cannot_interleave_password_check_and_session_issue(tmp_path, monkeypatch):
    auth_file = tmp_path / "auth.json"
    monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
    config.save_auth_config(auth_file, {"users": {"reader": {"role": "user"}}})
    entered, release, attempted, updated = Event(), Event(), Event(), Event()

    def authenticate(*_):
        entered.set()
        assert release.wait(5)
        assert not updated.is_set()
        return "user"

    def issue(*_, **__):
        assert not updated.is_set()
        return "issued"

    def update():
        attempted.set()
        config.save_auth_config(auth_file, {"users": {"reader": {"role": "read_only"}}})
        updated.set()

    monkeypatch.setattr(auth, "_authenticate", authenticate)
    monkeypatch.setattr(auth, "build_login_response", issue)
    with ThreadPoolExecutor(max_workers=2) as pool:
        login = pool.submit(auth.login_user, "reader", "test-only", None)
        try:
            assert entered.wait(5)
            edit = pool.submit(update)
            assert attempted.wait(5)
        finally:
            release.set()
        assert login.result(timeout=5) == "issued"
        edit.result(timeout=5)
    assert updated.is_set()


def test_old_formula_history_cannot_calibrate_current_estimates():
    old = [{"date": f"2026-05-{i:02d}", "diff": 0.4, "source": "拟合"} for i in range(1, 31)]
    assert evaluation.select_fallback_error_offset(old, "拟合")["offset"] == 0
    current = [{**row, "candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS)} for row in old]
    assert evaluation.select_fallback_error_offset(current, "拟合")["offset"] == 0.4


@pytest.fixture
def isolated_cache(tmp_path, monkeypatch):
    path = tmp_path / "cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", path)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    path.write_text(json.dumps({"_version": config.CACHE_VERSION}), encoding="utf-8")
    config.save_cache({"a": {"value": 0}, "b": {"value": 0}})
    return path


def test_disjoint_entry_commits_do_not_undo_each_other(isolated_cache):
    left, right = config.load_cache(), config.load_cache()
    left["a"]["value"] = 1
    right["b"]["value"] = 2
    assert config.save_cache(left) == set()
    assert config.save_cache(right) == set()
    actual = config.load_cache()
    assert actual["a"]["value"] == 1
    assert actual["b"]["value"] == 2


def test_same_entry_conflict_preserves_new_state(isolated_cache):
    old, new = config.load_cache(), config.load_cache()
    old["a"]["value"] = 1
    new["a"]["value"] = 2
    config.save_cache(new)
    assert config.save_cache(old) == {"a"}
    assert config.load_cache()["a"]["value"] == 2


def test_deleted_entry_cannot_be_resurrected_by_inflight_snapshot(isolated_cache):
    old = config.load_cache()
    old["a"]["value"] = 1
    assert config.prune_cache_entries(["a"]) == {"a"}
    assert config.save_cache(old) == {"a"}
    assert "a" not in config.load_cache()


def test_monitor_does_not_retry_deleted_entry_with_stale_fund_list(isolated_cache, monkeypatch):
    engine = LiveMonitorEngine()
    calls = []

    def run(*_, **__):
        calls.append(1)
        old = config.load_cache()
        old["a"]["value"] = 99
        config.prune_cache_entries(["a"])
        engine._save_cache_scrubbed(old, STORE)

    monkeypatch.setattr(engine, "_run_monitor", run)
    with pytest.raises(config.CacheConflictError):
        engine.run_monitor([{"code": "a", "name": "test"}], store=STORE)
    assert calls == [1]
    assert "a" not in config.load_cache()


def test_external_writer_is_seen_and_not_overwritten(isolated_cache):
    old = config.load_cache()
    code = (
        "from pathlib import Path; from core import config; import sys; "
        "config.CACHE_FILE=Path(sys.argv[1]); "
        "config.save_cache({'a': {'value': 3}})"
    )
    subprocess.run([sys.executable, "-B", "-c", code, str(isolated_cache)], check=True, capture_output=True)
    assert config.load_cache()["a"]["value"] == 3
    old["a"]["value"] = 1
    assert config.save_cache(old) == {"a"}
    assert json.loads(isolated_cache.read_text())["a"]["value"] == 3


def test_uncommitted_mutation_does_not_leak_into_shared_memory(isolated_cache):
    view = config.load_cache()
    view["a"]["value"] = 1
    config.save_cache(view)
    view["a"]["value"] = 999
    assert config.load_cache_readonly()["a"]["value"] == 1


@pytest.mark.parametrize("state", ["missing", "empty", "invalid"])
def test_readonly_cache_does_not_reuse_memory_after_file_becomes_unavailable(isolated_cache, state):
    assert config.load_cache_readonly()["a"]["value"] == 0
    if state == "missing":
        isolated_cache.unlink()
    else:
        isolated_cache.write_text("" if state == "empty" else "{", encoding="utf-8")
    assert "a" not in config.load_cache_readonly()


def test_cas_save_does_not_put_expired_fields_back_into_memory(isolated_cache, monkeypatch):
    config.save_cache({"a": {"value": 1, "actual": {"nav": 1.2}, "actual_ts": time.time() - 5 * 3600}})
    monkeypatch.setitem(config._mem_cache, "ts", 0)
    view = config.load_cache()
    assert "actual" not in view["a"]
    config.save_cache(view)
    assert "actual" not in config.load_cache_readonly()["a"]


@pytest.fixture
def monitor_failure_probe(isolated_cache, monkeypatch):
    engine = LiveMonitorEngine()
    calls = {"fetch": 0, "settle": 0, "estimate": 0, "ledger": 0}
    monkeypatch.setattr(engine, "_init_strategies", lambda *_: None)
    monkeypatch.setattr(engine, "_maybe_refresh_anchors", lambda *_: None)
    monkeypatch.setattr(engine, "_compute_market_times", lambda *_: {})
    monkeypatch.setattr(engine, "_compute_bond_averages", lambda *_: {})

    def fetch(*_):
        calls["fetch"] += 1
        return {}

    def settle(*_, **__):
        calls["settle"] += 1
        return ["测试结算已完成"]

    def ledger(*_, **__):
        calls["ledger"] += 1

    monkeypatch.setattr(engine, "_fetch_all_data", fetch)
    monkeypatch.setattr(engine, "_try_settle_pending", settle)
    monkeypatch.setattr(evidence_ledger, "flush_observations", ledger)
    return engine, calls


@pytest.mark.parametrize("conflicts", [1, 3])
def test_monitor_conflict_only_recomputes_without_refetch_or_resettlement(monitor_failure_probe, monkeypatch, conflicts):
    engine, calls = monitor_failure_probe

    def estimate(item, cache, *_, **__):
        calls["estimate"] += 1
        cache["a"]["computed"] = calls["estimate"]
        if calls["estimate"] <= conflicts:
            newer = config.load_cache()
            newer["a"]["external"] = calls["estimate"]
            config.save_cache(newer)

    monkeypatch.setattr(engine, "_estimate_fund", estimate)
    _, _, messages, summary = engine.run_monitor([{"code": "a", "name": "测试"}], store=STORE)
    assert calls["fetch"] == calls["settle"] == 1
    assert messages == ["测试结算已完成"]
    assert summary["cache_conflicts"] == conflicts
    assert config.load_cache()["a"]["external"] == conflicts
    if conflicts == 3:
        assert summary["cache_persisted"] is False
        assert calls["ledger"] == 0
        assert "computed" not in config.load_cache()["a"]
    else:
        assert calls["estimate"] == 2
        assert calls["ledger"] == 1
        assert config.load_cache()["a"]["computed"] == 2


def test_disk_failure_returns_read_result_without_monitor_or_daily_cache(monitor_failure_probe, monkeypatch):
    engine, calls = monitor_failure_probe
    daily = []
    cache_state.invalidate_read_cache()

    def estimate(item, *args, **kwargs):
        engine._cycle_champion_unreadable.append(item["code"])

    monkeypatch.setattr(engine, "_estimate_fund", estimate)
    monkeypatch.setattr(monitor_service, "monitor_engine", engine)
    monkeypatch.setattr(monitor_service, "_load_fund_list", lambda _: [{"code": "a", "name": "测试"}])
    monkeypatch.setattr(monitor_service, "record_daily_snapshot", lambda *a, **k: daily.append(1))
    monkeypatch.setattr(monitor_service, "_record_monitor_cache_size", lambda: None)

    def fail(*_, **__):
        raise OSError("测试磁盘写失败")

    monkeypatch.setattr(config, "save_json_file", fail)
    result = monitor_service.get_monitor_result(store=STORE)
    assert result["summary"]["cache_persisted"] is False
    assert result["summary"]["uncommitted_champion_unreadable"] == ["a"]
    assert result["settled_msgs"] == ["测试结算已完成"]
    assert not daily and calls["ledger"] == 0
    assert monitor_service._reuse_monitor_slot(STORE.username, result, result["fund_list"]) is None
    assert monitor_service.get_monitor_result(store=STORE)["cached"] is False
    assert calls["fetch"] == 2


def test_two_monitor_network_windows_overlap_and_contexts_stay_separate(isolated_cache, monkeypatch):
    engine = LiveMonitorEngine()
    barrier = Barrier(2)
    captured = []
    monkeypatch.setattr(engine, "_init_strategies", lambda *_: None)
    monkeypatch.setattr(engine, "_maybe_refresh_anchors", lambda *_: None)
    monkeypatch.setattr(engine, "_try_settle_pending", lambda *a, **k: [])
    monkeypatch.setattr(engine, "_compute_market_times", lambda *_: {})
    monkeypatch.setattr(engine, "_compute_bond_averages", lambda *_: {})
    monkeypatch.setattr(engine, "_estimate_fund", lambda *a, **k: None)
    monkeypatch.setattr(evidence_ledger, "flush_observations", lambda rows, *a, **k: captured.extend(rows))

    def fetch(funds, cache):
        code = funds[0]["code"]
        assert not config.CACHE_LOCK._is_owned()
        engine._cycle_shadow_map = {code: []}
        engine._cycle_replay_observations.append({"test_code": code})
        barrier.wait(timeout=5)
        assert engine._cycle_shadow_map == {code: []}
        cache[code]["value"] = 1
        return {}

    monkeypatch.setattr(engine, "_fetch_all_data", fetch)
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(engine.run_monitor, [{"code": code, "name": code}], store=STORE)
                for code in ("a", "b")]
        for job in jobs:
            job.result(timeout=10)
    assert sorted(row["test_code"] for row in captured) == ["a", "b"]
    assert config.load_cache()["a"]["value"] == config.load_cache()["b"]["value"] == 1

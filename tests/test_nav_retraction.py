"""净值冲销后的结算与核对。只用虚构持仓和隔离账本。"""
from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core import config, cost_order, nav_confirm_log as ncl
from core.valuation import official_guard
from core.engine import monitor
from core.engine.monitor import LiveMonitorEngine
from scripts.dca_reconcile import compute_planned
from tests.store_helpers import FakeStore
from web.fund_ops import _build_positions_from_cache, buy_fund, sell_fund
from web.services.api_service import project_valuation
from web.services.earnings_service import _unsettled_buy_starts

CODE = "990812"
BASE, OLD, NEW = "2026-08-03", "2026-08-04", "2026-08-05"
LATEST = dict(date=NEW, base_date=BASE, base_nav="2.0000", nav="2.2000", rate=10)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(ncl, "_LOG_FILE", tmp_path / "nav_confirm_log.json")
    for day, base in ((BASE, "2026-07-31"), (OLD, BASE)):
        ncl.observe_batch({CODE: dict(date=day, base_date=base, base_nav="2.0000", nav="2.0000", rate=0)}, day)
    yield
    ncl._reset_mem_cache()


def withdraw():
    ncl.observe_batch({CODE: LATEST}, NEW)
    ncl._reset_mem_cache()
    assert OLD in ncl.settlement_index()[CODE][1]


def row():
    return dict(code=CODE, name="示例", shares=Decimal("20"), cost=Decimal("1"), total_cost=Decimal("20"))


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_retraction_after_zero_change_survives_restart_until_checked(ledger, side):
    item = row()
    if side == "buy":
        item["pending_buys"] = [{"buy_date": OLD, "buy_amount": "40", "fee_rate": "0"}]
    else:
        item["pending_sells"] = [{"sell_date": OLD, "sell_shares": "5", "old_cost": "1", "fee_rate": "0"}]
    engine = LiveMonitorEngine()
    store = FakeStore([item])
    assert engine.settle_codes(store, {CODE}, {CODE: {"actual": dict(date=OLD, nav="2")}}, {}).saved
    original = deepcopy(store.funds[0])
    assert original["history"][-1]["type"] == side and "cost_review" not in original
    withdraw()
    cache = {CODE: {"actual": LATEST}}
    engine._try_settle_pending([deepcopy(original)], cache, store)
    checked = store.funds[0]
    assert checked["cost_review"] == {"retracted": [OLD]}
    assert _unsettled_buy_starts([checked])[CODE] == date.fromisoformat(OLD)
    assert all(checked[k] == original[k] for k in ("history", "shares", "cost", "total_cost"))
    assert cost_order.review_status(checked)["retracted"] == [OLD]
    with pytest.raises(HTTPException, match="撤回"):
        buy_fund(checked, "2", "1", 0, NEW)
    with pytest.raises(HTTPException, match="撤回"):
        sell_fund(checked, SimpleNamespace(shares="1", all=False, percent=None, nav="2", date=NEW))
    assert "撤回" in compute_planned(checked, [], today_str=NEW)["invalid"]
    ncl._reset_mem_cache()
    assert not LiveMonitorEngine().settle_codes(store, {CODE}, cache, {}).saved
    cost_order.confirm_review(checked)
    assert not engine.settle_codes(store, {CODE}, cache, {}).saved
    assert "cost_review" not in store.funds[0] and store.funds[0]["history"] == original["history"]


def test_withdrawn_price_stays_pending_but_verified_later_date_can_settle(ledger):
    withdraw()
    item = row()
    item["pending_buys"] = [dict(buy_date=OLD, buy_amount="44", fee_rate="0")]
    store, engine = FakeStore([item]), LiveMonitorEngine()
    cache = {CODE: {"actual": LATEST}}
    key = (CODE, OLD.replace("-", ""))
    assert not engine.settle_codes(store, {CODE}, cache, {key: (key[1], "2")}).saved
    assert not engine.settle_codes(store, {CODE}, {CODE: {"actual": dict(date=OLD, nav="2")}}, {}).saved
    assert "retry_count" not in store.funds[0]["pending_buys"][0]
    assert engine.settle_codes(store, {CODE}, cache, {key: ("20260805", "2.2")}).saved
    trade = store.funds[0]["history"][-1]
    assert trade["date"] == NEW and trade["applied_date"] == OLD and trade["shares"] == 20
    assert not engine.settle_codes(store, {CODE}, cache, {}).saved
    assert "cost_review" not in store.funds[0]


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("writer", [False, True])
def test_reissued_flat_day_unlocks_pending_without_rebooking(ledger, side, writer):
    withdraw()
    item = row()
    if side == "buy":
        item["pending_buys"] = [dict(buy_date=OLD, buy_amount="40", fee_rate="0")]
    else:
        item["pending_sells"] = [dict(sell_date=OLD, sell_shares="5", old_cost="1", fee_rate="0")]
    engine, store = LiveMonitorEngine(), FakeStore([item])
    before = ncl.load_log()["funds"][CODE]["events"]
    restored = {**LATEST, "base_date": OLD, "prev_rate": 0}
    cache = {CODE: {"actual": restored}}
    assert not engine.settle_codes(store, {CODE}, cache, {}).saved
    with pytest.raises(HTTPException, match="撤回"):
        buy_fund(row(), "1", "2", 0, OLD)
    if writer:
        ncl.observe_codes({CODE: restored}, today_iso=NEW, booked_days={CODE: NEW})
    else:
        assert ncl.observe_batch({CODE: restored}, NEW) == 0
    ncl._reset_mem_cache()
    assert OLD not in ncl.settlement_index()[CODE][1]
    assert ncl.observe_batch({CODE: restored}, NEW) == 0
    assert ncl.load_log()["funds"][CODE]["events"] == before
    buy_fund(row(), "1", "2", 0, OLD)
    assert engine.settle_codes(store, {CODE}, cache, {}).saved
    trade = store.funds[0]["history"][-1]
    assert trade["type"] == side and trade["date"] == OLD
    assert not engine.settle_codes(store, {CODE}, cache, {}).saved
    withdraw()


def test_older_quote_cannot_release_a_withdrawal_but_republished_history_can(ledger):
    withdraw()
    stale = {**LATEST, "date": OLD}
    ncl.observe_batch({CODE: stale}, NEW)
    assert OLD in ncl.settlement_index()[CODE][1]
    next_act = dict(date="2026-08-06", nav="2.2", base_date=NEW, base_nav="2.2", rate=0)
    ncl.observe_batch({CODE: next_act}, next_act["date"])
    assert OLD in ncl.settlement_index()[CODE][1]
    ncl.observe_batch({CODE: {**next_act, "official_window": {"20260804": 0}}}, next_act["date"])
    assert OLD not in ncl.settlement_index()[CODE][1]


@pytest.mark.parametrize("source", ["writer", "cycle", "missing", "expired"])
def test_lagging_nav_keeps_holding_and_value_without_settlement(ledger, source, tmp_path, monkeypatch):
    withdraw()
    item = {**row(), "shares": Decimal("100"), "total_cost": Decimal("100")}
    item["pending_buys"] = [dict(buy_date=BASE, buy_amount="40", fee_rate="0")]
    stale = dict(date=BASE, base_date="2026-07-31", nav="2", base_nav="1.9", rate=5.26)
    engine, latest = LiveMonitorEngine(), {}
    cache = {CODE: {"actual": stale}}
    if source == "expired":
        monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
        config.save_cache({CODE: {"actual": {**stale, "date": OLD}, "actual_ts": 1}})
        cache = config.load_cache_view((CODE,))
        assert CODE not in cache
    elif source == "missing":
        cache = {}
    if source != "writer":
        assert not engine._apply_official_candidate(
            cache, CODE, stale, official_guard.SOURCE_NETWORK, date.fromisoformat(NEW), latest,
        )
        assert not latest
    store = FakeStore([deepcopy(item)])
    assert not engine.settle_codes(store, {CODE}, cache, {}).saved
    result = engine._estimate_fund(item, cache, {}, {}, "20260805", set(), fx_rates={})
    assert result and result["actual"]["date"] == BASE
    assert result["nav_lag_ledger_date"] == NEW and not result["is_today_real"]
    assert result["est_rate"] is None and result["daily_actual_pnl"] == 0
    assert engine.compute_summary([result])["total_market_val"] == Decimal("200")
    data = {"results": [result]}
    projected, capture, _ = project_valuation(data, cache, [item])
    assert not capture
    assert projected[0]["nav_lag_ledger_date"] == NEW and projected[0]["est_rate"] is None
    payload = _build_positions_from_cache(cache, [item], data)
    assert payload["total_market"] == Decimal("200")
    pos = payload["positions"][0]
    assert pos["official_nav_date"] == BASE and pos["official_daily_pnl"] is None
    if source in ("expired", "missing"):
        assert "actual" not in cache.get(CODE, {})
    assert engine._apply_official_candidate(
        cache, CODE, LATEST, official_guard.SOURCE_NETWORK, date.fromisoformat(NEW), latest,
    )
    recovered = engine._estimate_fund(item, cache, {}, {}, "20260805", set(), fx_rates={})
    assert not recovered.get("nav_lag_ledger_date") and recovered["market_val"] == Decimal("220")


@pytest.mark.parametrize("mode", ["cycle", "writer", "expired_offline"])
def test_refresh_keeps_reference_price_without_writing_old_quote(ledger, tmp_path, monkeypatch, mode):
    withdraw()
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(monitor.official_mode, "write_mode", lambda: mode == "writer")
    monkeypatch.setattr(monitor.quote_stream, "acquire_partial", lambda *args: ({}, {}, set()))
    monkeypatch.setattr(monitor.quote_stream, "note_usage", lambda *args: None)
    engine = LiveMonitorEngine()
    monkeypatch.setattr(engine, "_submit_holding_fetches", lambda *_: None)
    monkeypatch.setattr(engine, "_collect_needed_qt_codes", lambda *_: [])
    stale = dict(date=BASE, base_date="2026-07-31", nav="2", base_nav="2", rate=0)
    now = monitor.time.time() if mode != "expired_offline" else 1
    config.save_cache({CODE: {"actual": stale, "actual_ts": now}})
    cache = config.load_cache_view((CODE,))
    assert (CODE in cache) == (mode != "expired_offline")
    calls = []

    def fetch(code, _cache):
        calls.append(code)
        return code, stale if mode == "cycle" else None, official_guard.SOURCE_NETWORK

    monkeypatch.setattr(engine, "_fetch_nav_worker", fetch)
    booked = []
    monkeypatch.setattr(ncl, "observe_batch", booked.append)
    with engine.cycle_scope():
        engine._fetch_all_data([row()], cache)
        result, = engine._estimate_cycle_results([row()], cache, {}, {}, "20260805", set(), {})
    assert result["market_val"] == Decimal("40") and result["nav_lag_ledger_date"] == NEW
    assert calls == ([] if mode == "writer" else [CODE])
    assert not booked
    if mode == "expired_offline":
        assert CODE not in cache  # 不建空条目，保存时不会抹掉盘上原价
    else:
        assert cache[CODE]["actual_ts"] == now
    assert config.load_cache_raw_view((CODE,))[CODE]["actual_ts"] == now


@pytest.mark.parametrize("case, expected", [
    ("mutual", "expired"), ("no_ledger", "expired"), ("unreadable", "expired"),
    ("older_ledger", "expired"), ("offline", "expired"), ("withdrawn", "withdrawn"),
    ("withdrawn_offline", "withdrawn"), ("withdrawn_writer", "withdrawn"),
    ("withdrawn_with_newer_cache", "expired"), ("no_price", "missing"),
])
def test_reference_price_keeps_holding_across_refresh_and_projection(ledger, tmp_path, monkeypatch, case, expected):
    code = "968999" if case == "mutual" else CODE
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(monitor.official_mode, "write_mode", lambda: case == "withdrawn_writer")
    monkeypatch.setattr(monitor.quote_stream, "acquire_partial", lambda *_: ({}, {}, set()))
    monkeypatch.setattr(monitor.quote_stream, "note_usage", lambda *_: None)
    if case.startswith("withdrawn"):
        withdraw()
    elif case in ("no_ledger", "offline", "unreadable"):
        monkeypatch.setattr(ncl, "_LOG_FILE", tmp_path / "other.json")
        if case == "unreadable":
            ncl._LOG_FILE.write_text("broken", encoding="utf-8")
    item = {**row(), "code": code, "shares": Decimal("100"), "total_cost": Decimal("100"),
            "pending_buys": [dict(buy_date=OLD, buy_amount="40", fee_rate="0")]}
    engine = LiveMonitorEngine()
    monkeypatch.setattr(engine, "_submit_holding_fetches", lambda *_: None)
    monkeypatch.setattr(engine, "_collect_needed_qt_codes", lambda *_: [])
    raw = dict(date=NEW, nav="2.2", base_date=OLD, base_nav="2", rate=10)
    older = dict(date=OLD, nav="2", base_date=BASE, base_nav="2", rate=0)
    if code != CODE:
        raw = dict(date=NEW, nav="2.2", nav_only=True)
        older = dict(date=OLD, nav="2", nav_only=True)
    if expected == "withdrawn":
        raw = older
    stamp = monitor.time.time() if expected == "withdrawn" else 1
    if case != "no_price":
        config.save_cache({code: {"actual": raw, "actual_ts": stamp}})
    cache = config.load_cache_view((code,))
    if expected == "expired":
        assert "actual" not in cache.get(code, {})
    fetched = None if case in ("withdrawn_offline", "offline", "no_price") else older
    monkeypatch.setattr(engine, "_fetch_nav_worker", lambda *_: (code, fetched, official_guard.SOURCE_NETWORK))
    booked = []
    monkeypatch.setattr(ncl, "observe_batch", booked.append)
    with engine.cycle_scope():
        engine._fetch_all_data([item], cache)
        seed = engine.cycle_state_snapshot()
        rows = engine._estimate_cycle_results([item], cache, {}, {}, "20260805", set(), {})
    assert len(rows) == 1
    result = rows[0]
    assert not booked and result["shares"] == 100
    assert result["nav_reference_status"] == expected and result["est_rate"] is None
    assert result["daily_actual_pnl"] == 0 and not result["is_today_real"]
    assert not engine.settle_codes(FakeStore([deepcopy(item)]), {code}, cache, {}).saved
    data = {"results": rows}
    projected, capture, _ = project_valuation(data, cache, [item])
    assert projected[0]["nav_reference_status"] == expected and not capture
    payload = _build_positions_from_cache(cache, [item], data)
    pos, = payload["positions"]
    assert pos["shares"] == 100 and pos["official_daily_pnl"] is None
    assert pos["est_rate"] is None and pos["estimated_daily_pnl"] is None
    if expected == "missing":
        assert projected[0]["actual"] is None
        assert pos["market_val"] is None and pos["nav"] is None
        assert result["market_val"] is None
    else:
        assert result["actual"]["date"] == pos["official_nav_date"] == raw["date"]
        value = Decimal(raw["nav"]) * 100
        assert result["market_val"] == payload["total_market"] == engine.compute_summary(rows)["total_market_val"] == value
        assert config.load_cache_raw_view((code,))[code]["actual_ts"] == stamp
    if expected in ("missing", "withdrawn"):
        assert pos["holding_pnl_amount"] is None and payload["holding_pnl_amount"] is None
    if expected == "expired":
        assert "actual" not in cache.get(code, {})
        assert not result.get("nav_lag_ledger_date")
    with engine.cycle_scope(seed):
        again, = engine._estimate_cycle_results([item], cache, {}, {}, "20260805", set(), {})
    assert again["market_val"] == result["market_val"] and again["nav_reference_status"] == expected


@pytest.mark.parametrize("code", [CODE, "968999"])
def test_expired_price_remains_display_only_on_second_offline_refresh(ledger, tmp_path, monkeypatch, code):
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
    monkeypatch.setattr(monitor.official_mode, "write_mode", lambda: False)
    monkeypatch.setattr(monitor.quote_stream, "acquire_partial", lambda *_: ({}, {}, set()))
    monkeypatch.setattr(monitor.quote_stream, "note_usage", lambda *_: None)
    monkeypatch.setattr(monitor.evidence_ledger, "flush_observations", lambda *_a, **_kw: None)
    monkeypatch.setattr(monitor.anchor_overrides, "load_overrides", lambda: {})
    monkeypatch.setattr(monitor, "peek_all_resolved", lambda: {})
    price = {"date": NEW, "nav": "2.2", "nav_only": True} if code != CODE else LATEST
    config.save_cache({code: {"actual": price, "actual_ts": 1}})
    store = FakeStore([{**row(), "code": code}])
    for _ in range(2):
        engine = LiveMonitorEngine()
        monkeypatch.setattr(engine, "_maybe_refresh_anchors", lambda *_: None)
        monkeypatch.setattr(engine, "_submit_holding_fetches", lambda *_: None)
        monkeypatch.setattr(engine, "_collect_needed_qt_codes", lambda *_: [])
        monkeypatch.setattr(engine, "_fetch_nav_worker", lambda *_: (code, None, None))
        monkeypatch.setattr(engine, "_compute_market_times", lambda *_: {})
        monkeypatch.setattr(engine, "_compute_bond_averages", lambda *_: {})
        monkeypatch.setattr(engine, "_portfolio_needs_fx", lambda *_: False)
        results, _, _, summary = engine.run_monitor(store.load_funds(), store=store)
        assert results[0]["nav_reference_status"] == "expired"
        assert summary["total_market_val"] == Decimal("44")
        assert "actual" not in config.load_cache_view((code,)).get(code, {})
        disk = config.load_cache_raw_view((code,))[code]
        assert disk["actual"] == price and disk["actual_ts"] == 1


def test_expired_reference_cannot_overwrite_concurrent_recovery(ledger, tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "cache.json")
    config.save_cache({CODE: {"actual": LATEST, "actual_ts": 1}})
    engine = LiveMonitorEngine()
    cache = config.load_cache_view((CODE,))
    cache[CODE] = {"strategy": {"algo_id": "BASIC"}}
    older = dict(date=BASE, nav="2")
    assert not engine._apply_official_candidate(
        cache, CODE, older, official_guard.SOURCE_NETWORK, date.fromisoformat(NEW), {},
    )
    recovered = {**LATEST, "nav": "2.3"}
    config.save_cache({CODE: {"actual": recovered, "actual_ts": monitor.time.time()}})
    with pytest.raises(config.CacheConflictError):
        engine._save_cache_scrubbed(cache, FakeStore([row()]))
    assert "actual" not in cache[CODE]
    assert config.load_cache_view((CODE,))[CODE]["actual"] == recovered


def test_reinstated_or_revised_day_is_not_a_withdrawal():
    orig = dict(nav_date=OLD, nav="2", base_nav="2", rate=0)
    cancel = dict(nav_date=OLD, revision_of=OLD, replaces=orig, booked_date=NEW)
    assert not ncl.withdrawn_days({"events": [orig, cancel, orig]})
    assert not ncl.withdrawn_days({"events": [orig, {**cancel, "nav": "2.1", "base_nav": "2"}]})

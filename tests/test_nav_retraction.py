"""净值冲销后的结算与核对。只用虚构持仓和隔离账本。"""
from copy import deepcopy
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core import cost_order, nav_confirm_log as ncl
from core.engine.monitor import LiveMonitorEngine
from scripts.dca_reconcile import compute_planned
from tests.store_helpers import FakeStore
from web.fund_ops import buy_fund, sell_fund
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


def test_reinstated_or_revised_day_is_not_a_withdrawal():
    orig = dict(nav_date=OLD, nav="2", base_nav="2", rate=0)
    cancel = dict(nav_date=OLD, revision_of=OLD, replaces=orig, booked_date=NEW)
    assert not ncl.withdrawn_days({"events": [orig, cancel, orig]})
    assert not ncl.withdrawn_days({"events": [orig, {**cancel, "nav": "2.1", "base_nav": "2"}]})

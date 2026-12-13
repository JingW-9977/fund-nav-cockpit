"""账户并发和组合持有收益的回归样例，只使用内存账户。"""
from copy import deepcopy
from decimal import Decimal

import pytest
from fastapi import HTTPException

from tests.store_helpers import FakeStore
from web.fund_ops import _build_positions_from_cache
from web.schemas import FundUpdatePayload
from web.services import api_service, fund_service, portfolio_returns_service


def holding(code):
    return {"code": code, "name": "模拟基金", "shares": Decimal("1000"),
            "total_cost": Decimal("1000"), "cost": Decimal("1"), "history": [],
            "created": "2026-01-05"}


@pytest.mark.parametrize("delete", [True, False])
def test_batch_rejects_stale_selection_before_first_mutation(delete, monkeypatch):
    rows = [holding("990001"), holding("990002")]
    store = FakeStore(deepcopy(rows))
    monkeypatch.setattr(api_service, "funds_revision_of", lambda store: "changed")
    with pytest.raises(HTTPException) as exc:
        if delete:
            fund_service.batch_delete_funds_entry(["990001", "990002"], store, expected_revision="initial")
        else:
            fund_service.batch_update_funds_entry(
                ["990001", "990002"], group="组合", store=store, expected_revision="initial")
    assert exc.value.status_code == 409
    assert store.funds == rows
    store.save_funds.assert_not_called()


@pytest.mark.parametrize("change", [
    {"shares": 1500}, {"total_cost": 1500}, {"cash_dividend": "12", "cash_dividend_date": "2026-02-03"},
])
def test_clear_checks_holding_and_dividends(change):
    row = {**holding("990001"), **change}
    store = FakeStore([deepcopy(row)])
    payload = FundUpdatePayload(shares="0", total_cost="0", expected={
        "shares": "1000", "total_cost": "1000", "cash_dividend": None, "cash_dividend_date": None})
    with pytest.raises(HTTPException) as exc:
        fund_service.update_fund_entry("990001", payload, store=store)
    assert exc.value.status_code == 409
    assert store.funds == [row]
    store.save_funds.assert_not_called()


@pytest.mark.parametrize("old", [{}, {"amount": "100", "freq": "monthly", "day": 3}])
def test_changed_dca_prevents_partial_update(old):
    row = {**holding("990001"), "dca": {"amount": "200", "freq": "monthly", "day": 3}}
    store = FakeStore([deepcopy(row)])
    with pytest.raises(HTTPException) as exc:
        fund_service.update_fund_entry("990001", FundUpdatePayload(
            group="组合", dca={}, expected_dca=old), store=store)
    assert exc.value.status_code == 409
    assert store.funds == [row]
    store.save_funds.assert_not_called()


def test_unchanged_dca_allows_explicit_clear():
    row = {**holding("990001"), "dca": {"amount": "200.00", "freq": "monthly", "day": 3}}
    store = FakeStore([row])
    fund_service.update_fund_entry("990001", FundUpdatePayload(
        dca={}, expected_dca={"amount": 200, "freq": "monthly", "day": 3}), store=store)
    assert not store.funds[0].get("dca")


@pytest.mark.parametrize("mixed", [True, False])
def test_official_profit_only_counts_matched_cost(mixed):
    # 缺少分红截至日，兼容行内的零不代表收益为零。
    rows = [{**holding("990002"), "cash_dividend": "20"}]
    if mixed:
        rows.append(holding("990001"))
    cache = {x["code"]: {"actual": {"nav": 1.1, "date": "2026-02-03", "rate": 0}} for x in rows}
    data = _build_positions_from_cache(cache, rows, {})
    summary = api_service.portfolio_from_positions(data)["summary"]
    assert summary["total_cost"] == len(rows) * 1000
    assert summary["holding_pnl_count"] == int(mixed)
    assert summary["holding_pnl_cost"] == (1000 if mixed else 0)
    expected = 10 if mixed else None
    assert summary["total_rate"] == expected
    for scope in ("all", "a_share"):
        assert portfolio_returns_service._holding_return(data, set(cache), scope) == expected


@pytest.mark.parametrize("day", [8, 9])
def test_repair_legacy_dca_only_if_exact_invalid_plan_matches(day):
    original = {"amount": "100", "freq": "weekly", "day": 8}
    store = FakeStore([{**holding("990001"), "dca": {**original, "day": day}}])
    new = {**original, "day": 5}
    payload = FundUpdatePayload(dca=new, expected_dca=original)
    if day == 8:
        fund_service.update_fund_entry("990001", payload, store=store)
        assert store.funds[0]["dca"]["day"] == 5
    else:
        with pytest.raises(HTTPException) as exc:
            fund_service.update_fund_entry("990001", payload, store=store)
        assert exc.value.status_code == 409
        store.save_funds.assert_not_called()

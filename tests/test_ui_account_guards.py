"""账户并发和组合持有收益的回归样例，只使用内存与临时目录中的模拟账户。"""
from copy import deepcopy
from decimal import Decimal
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder

from core import config, cost_order
from core.user_store import UserStore
from web.routes import fund_routes

from tests.store_helpers import FakeStore
from web.fund_ops import _build_positions_from_cache
from web.schemas import BatchDeletePayload, BatchUpdatePayload, FundUpdatePayload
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
    assert summary["holding_pnl_amount"] == ("100.00" if mixed else None)
    assert next(p for p in data["positions"] if p["code"] == "990002")["holding_pnl_amount"] is None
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


@pytest.fixture
def file_store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    store = UserStore("example")
    store.ensure_dirs()
    return store


@pytest.mark.parametrize("amount", ["100.10", "33.33"])
@pytest.mark.parametrize("action", ["repair", "disable", "changed"])
def test_invalid_dca_amount_roundtrip(file_store, amount, action):
    plan = {"amount": amount, "freq": "weekly", "day": 8}
    with file_store.lock:
        file_store.save_funds([{**holding("990001"), "dca": plan}])
    original = jsonable_encoder(fund_service.get_fund_detail("990001", file_store))["fund"]["dca"]
    assert isinstance(original["amount"], float)
    if action == "changed":
        original["amount"] = 33.32
    new = {} if action == "disable" else {**plan, "day": 3}
    update = FundUpdatePayload(dca=new, expected_dca=original)
    if action == "changed":
        before = file_store.funds_file.read_bytes()
        with pytest.raises(HTTPException) as exc:
            fund_service.update_fund_entry("990001", update, store=file_store)
        assert exc.value.status_code == 409
        assert file_store.funds_file.read_bytes() == before
    else:
        fund_service.update_fund_entry("990001", update, store=file_store)
        saved = file_store.load_funds()[0].get("dca")
        if action == "disable":
            assert saved is None
        else:
            assert saved["day"] == 3 and saved["amount"] == Decimal(amount)


@pytest.mark.parametrize("change", [
    {"dca": {}, "group": "组合"}, {"dca": {"amount": "200", "freq": "daily"}},
    {"shares": "0", "total_cost": "0"}, {"shares": "0", "expected": {"shares": "1000"}},
])
def test_legacy_update_without_complete_basis_refused(change):
    old = {**holding("990001"), "dca": {"amount": "100", "freq": "daily"}}
    store = FakeStore([deepcopy(old)])
    with pytest.raises(HTTPException) as exc:
        fund_service.update_fund_entry("990001", FundUpdatePayload(**change), store=store)
    assert exc.value.status_code == 409
    assert store.funds == [old]
    store.save_funds.assert_not_called()


@pytest.mark.parametrize("delete", [True, False])
def test_real_batch_revision_and_conflict_audit(file_store, monkeypatch, delete):
    with file_store.lock:
        file_store.save_funds([holding("990001"), holding("990002")])
    rev = api_service.funds_revision_of(file_store)
    out = fund_service.batch_update_funds_entry(["990001"], group="甲组", store=file_store, expected_revision=rev)
    assert out["ok"]
    current = api_service.funds_revision_of(file_store)
    assert current and rev and current != rev
    audit = Mock()
    monkeypatch.setattr(fund_routes, "audit", audit)
    route = fund_routes.batch_delete_funds if delete else fund_routes.batch_update_funds
    operation = "batch_delete_funds" if delete else "batch_update_funds"
    before = file_store.funds_file.read_bytes()
    for wrong in (None, rev, current):
        data = {"codes": ["990002"], "expected_revision": wrong}
        payload = BatchDeletePayload(**data) if delete else BatchUpdatePayload(**data, group="乙组")
        audit.reset_mock()
        if wrong != current:
            with pytest.raises(HTTPException) as exc:
                route(payload, request=None, user="example", store=file_store)
            assert exc.value.status_code == 409
            assert file_store.funds_file.read_bytes() == before
            assert api_service.funds_revision_of(file_store) == current
            assert audit.call_args.args[2]["status"] == 409
        else:
            assert route(payload, request=None, user="example", store=file_store)["ok"]
            assert file_store.funds_file.read_bytes() != before
        audit.assert_called_once()
        assert audit.call_args.args[1] == operation
        assert audit.call_args.kwargs["ok"] == (wrong == current)


@pytest.mark.parametrize("review", [None, {}, {"deferred": "2026-02-09"}, {"late": ["bad-date"]}])
@pytest.mark.parametrize("revision", [None, "e" * 64])
def test_clear_invalid_review_reports_damage_without_writing(file_store, review, revision):
    with file_store.lock:
        file_store.save_funds([{**holding("990001"), "cost_review": review}])
    before = file_store.funds_file.read_bytes()
    payload = FundUpdatePayload(shares="0", total_cost="0", group="新分组", cost_review_revision=revision,
                                expected={"shares": "1000", "total_cost": "1000",
                                          "cash_dividend": None, "cash_dividend_date": None})
    with pytest.raises(HTTPException) as exc:
        fund_service.update_fund_entry("990001", payload, store=file_store)
    assert exc.value.status_code == 409
    assert exc.value.detail == "成本核对记录异常，持仓未清空。请先修复核对记录。"
    assert file_store.funds_file.read_bytes() == before


def test_new_cost_review_cannot_be_silently_acknowledged_by_clear():
    row = {**holding("990001"), "cost_review": {"deferred": ["2026-02-09"]}}
    store = FakeStore([deepcopy(row)])
    basis = {"shares": "1000", "total_cost": "1000", "cash_dividend": None, "cash_dividend_date": None}
    for stale in (None, "e" * 64):
        payload = FundUpdatePayload(shares="0", total_cost="0", expected=basis, cost_review_revision=stale)
        with pytest.raises(HTTPException) as exc:
            fund_service.update_fund_entry("990001", payload, store=store)
        assert exc.value.status_code == 409
        assert exc.value.detail.startswith("持仓已在别处变化")
        assert store.funds == [row]
        store.save_funds.assert_not_called()
    revision = cost_order.review_status(row)["revision"]
    payload = FundUpdatePayload(shares="0", total_cost="0", expected=basis, cost_review_revision=revision)
    fund_service.update_fund_entry("990001", payload, store=store)
    assert store.funds[0]["shares"] == 0
    assert "cost_review" not in store.funds[0]
    assert store.funds[0]["dca_accounted"] == ["2026-02-09"]

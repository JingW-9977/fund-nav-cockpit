"""成本生效顺序和成交日交叉的回归。"""
from copy import deepcopy
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core import dca_records
from core.engine.monitor import LiveMonitorEngine
from web.fund_ops import _enqueue_pending_buy, buy_fund, sell_fund


def holding():
    return dict(code="000001", name="示例", shares=D("100"), total_cost=D("100"), cost=D("1"),
                history=[dict(type="buy", date="2026-01-01", shares="100", nav="1", src="opening")])


def sell(row, day, nav="2"):
    return sell_fund(row, SimpleNamespace(all=False, shares="50", percent=None, nav=nav, date=day,
                                          redeem_fee_rate="0"))


@pytest.mark.parametrize("nav", ["2", None])
def test_backdated_sell_never_takes_future_buy_cost(nav):
    item = holding()
    buy_fund(item, "100", "2", 0, "2026-01-12", "dca")
    before = deepcopy(item)
    with pytest.raises(HTTPException, match="成本"):
        sell(item, "2026-01-09", nav)
    assert before == item


@pytest.mark.parametrize("nav", ["2", None])
def test_backdated_buy_after_sale_refused_before_mutation(nav):
    item = holding()
    sell(item, "2026-01-12", nav)
    before = deepcopy(item)
    with pytest.raises(HTTPException, match="成本"):
        buy_fund(item, "100", "2", 0, "2026-01-09")
    with pytest.raises(HTTPException, match="成本"):
        _enqueue_pending_buy(item, "100", 0, "2026-01-09")
    assert before == item


def test_same_day_cost_and_late_sell_history():
    day = "2026-01-12"
    first = holding()
    buy_fund(first, "100", "2", 0, day, "dca")
    sell(first, day)
    assert first["total_cost"] == 225
    with pytest.raises(dca_records.DcaRecordError):
        dca_records.void(first, day)
    second = holding()
    sell(second, day, None)
    buy_fund(second, "100", "2", 0, day, "dca")
    assert second["total_cost"] == 250
    cache = {"000001": {"actual": {"date": day, "nav": "2"}}}
    assert LiveMonitorEngine()._settle_pending_sells([second], cache)[0]
    assert second["total_cost"] == 250
    dca_records.void(second, day)
    assert second["total_cost"] == 50


def test_already_queued_buy_settles_after_later_sale_and_warns():
    row = holding()
    _enqueue_pending_buy(row, "100", 0, "2026-01-09")
    sell(row, "2026-01-12")
    cache = {"000001": {"actual": {"date": "2026-01-09", "nav": "2"}}}
    assert LiveMonitorEngine()._settle_pending_buys([row], cache)[0]
    assert row["shares"] == 100 and row["total_cost"] == 150
    assert row["cost_review"]["late"] == ["2026-01-09"]
    assert "pending_buys" not in row


def test_old_out_of_order_history_cannot_reverse_cost():
    item = holding()
    buy_fund(item, "100", "2", 0, "2026-01-12", "dca")
    item["history"][-1].pop("cost_seq", None)
    item["history"].append({"type": "sell", "date": "2026-01-09", "shares": "10", "nav": "1"})
    with pytest.raises(dca_records.DcaRecordError):
        dca_records.void(item, "2026-01-12")


@pytest.mark.parametrize("invalid", [None, [], {"late": ["bad"]}])
def test_unreadable_review_never_exhausts_pending_retries(invalid):
    row = holding()
    _enqueue_pending_buy(row, "100", 0, "2026-01-09")
    sell(row, "2026-01-12", None)
    row["cost_review"] = invalid
    before = deepcopy(row)
    engine = LiveMonitorEngine()
    cache = {"000001": {"actual": {"date": "2026-01-12", "base_date": "2026-01-09",
                                    "nav": "2", "base_nav": "2"}}}
    for _ in range(10):
        assert engine._settle_pending_buys([row], cache) == ([], False)
        assert engine._settle_pending_sells([row], cache) == ([], False)
    assert row == before


def test_only_costs_already_allocated_when_dca_arrives_need_review():
    from web.services.fund_service import get_fund_history_payload
    from tests.store_helpers import FakeStore

    item = holding()
    sell(item, "2026-01-12", None)
    buy_fund(item, "100", "2", 0, "2026-01-09", src="dca", scheduled_dca=True)
    assert item["shares"] == 150 and item["total_cost"] == 250
    assert item["pending_sells"][0]["allocated_cost"] == 50
    assert item["cost_review"] == {"late": ["2026-01-09"]}
    # 同一个成交日的第二笔卖出已经计入补买，只有第一笔有待核对标记。
    sell(item, "2026-01-12")
    cache = {"000001": {"actual": {"date": "2026-01-12", "nav": "2"}}}
    assert LiveMonitorEngine()._settle_pending_sells([item], cache)[0]
    sales = [r for r in get_fund_history_payload("000001", FakeStore([item]))["history"] if r["type"] == "sell"]
    assert len(sales) == 2
    assert [row["cost_seq"] for row in sales if row.get("cost_review_pending")] == [1]
    assert all("cost_review_pending" not in row for row in item["history"])


def test_dca_exception_cannot_be_used_for_a_manual_buy_or_bad_sale_date():
    item = holding()
    sell(item, "2026-01-12")
    with pytest.raises(HTTPException):
        buy_fund(item, "100", "2", 0, "2026-01-09", scheduled_dca=True)
    item["history"][-1]["date"] = "坏日期"
    before = deepcopy(item)
    with pytest.raises(HTTPException):
        buy_fund(item, "100", "2", 0, "2026-01-09", src="dca", scheduled_dca=True)
    assert item == before

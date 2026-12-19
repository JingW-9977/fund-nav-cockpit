"""香港互认份额的记账、逐笔持久化和重启补记。"""
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from pydantic import ValidationError

from core import config, hk_mutual
from core.data import FETCHER
from core.engine import monitor
from core.engine.monitor import LiveMonitorEngine
from core.user_store import UserStore
from scripts import dca_reconcile
from web.schemas import BuyPayload, DcaRecordPayload, FundUpdatePayload, RetryFailedBuyPayload, SellPayload
from web.services import fund_service as svc
from web import fund_ops
from web.services.calendar_service import find_workday_payload

CODE = "968998"
KEY = "9999999998"
DAY = "2026-07-02"
NAV = Decimal("1.2500")
PLAN = {"freq": "daily", "amount": "100.00", "fee_rate": "0.003"}
PROFILE = {"FCODE": CODE, "HKFCODE": KEY, "SHORTNAME": "示例互认", "CURRENCY": "人民币"}


@pytest.fixture()
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    result = UserStore("demo")
    result.ensure_dirs()
    result.save_funds([{"code": CODE, "name": "示例互认", "shares": "100", "total_cost": "100",
                        "cost": "1", "created": "2026-06-25", "cash_dividend": "5",
                        "cash_dividend_date": "2026-06-30"}])
    monkeypatch.setattr(hk_mutual, "catalog", lambda *a, **k: {CODE: PROFILE})
    monkeypatch.setattr(hk_mutual, "local_profile", lambda code: hk_mutual.profile(PROFILE))
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({DAY: str(NAV)}, False))
    monkeypatch.setattr(svc, "_register_funds_event", lambda *a: None)
    monkeypatch.setattr(svc, "normalize_fund", lambda item, **kw: item)
    monkeypatch.setattr(svc, "now_bjt", lambda: datetime(2026, 7, 3, 15, 10))
    monkeypatch.setattr(monitor, "today_bjt", lambda: date(2026, 7, 4))
    return result


def cached():
    return {CODE: {"actual": {"date": DAY, "nav": NAV, "official_source": "hk_mutual"}}}


def test_shadow_exact_nav_limits_requests_and_never_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(hk_mutual, "_local_catalog", lambda *a: ({CODE: PROFILE}, 0))
    calls = []

    def prices(session, row, *, history, on_request):
        assert history and row["HKFCODE"] == KEY
        if not on_request():
            raise ValueError("no token")
        return {DAY: str(NAV)}

    monkeypatch.setattr(hk_mutual, "_prices", prices)
    assert FETCHER.get_settle_nav(CODE, DAY, on_request=lambda: calls.append(True) or False) is None
    assert FETCHER.get_settle_nav(CODE, DAY, on_request=lambda: calls.append(True) or True) == (DAY, NAV)
    assert len(calls) == 2 and not (tmp_path / "hk_mutual").exists()


def test_calendar_fails_closed_and_skips_hong_kong_holiday():
    assert find_workday_payload("2026-06-30", 1, mutual=True)["date"] == DAY
    assert find_workday_payload("2026-07-01", 0, mutual=True)["date"] == DAY
    assert find_workday_payload(DAY, -1, mutual=True)["date"] == "2026-06-30"
    with pytest.raises(HTTPException):
        find_workday_payload("2099-07-01", 0, mutual=True)


def test_mutual_rejects_wrong_day_nav_identity_or_fee(store, monkeypatch):
    original = store.load_funds()
    for payload in (BuyPayload(date="2026-07-01", amount=5, fee_rate="0"),
                    BuyPayload(date="2026-07-08", amount=5, fee_rate="0"),
                    BuyPayload(date=DAY, shares=4, nav="1.26", fee_rate="0"),
                    BuyPayload(date=DAY, amount=5)):
        with pytest.raises(HTTPException):
            svc.buy_fund_entry(CODE, payload, store)
    monkeypatch.setattr(hk_mutual, "catalog", lambda s: {})
    with pytest.raises(HTTPException):
        svc.sell_fund_entry(CODE, SellPayload(date=DAY, shares=1, redeem_fee_rate="0"), store)
    assert store.load_funds() == original


def test_exact_price_never_accepts_stale_or_shifted_values(store, monkeypatch):
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({DAY: "1.2500"}, True))
    assert FETCHER.get_settle_nav(CODE, DAY) is None
    with pytest.raises(HTTPException, match="未核实"):
        svc.buy_fund_entry(CODE, BuyPayload(date=DAY, shares=1, nav=NAV, fee_rate=0), store)
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({"2026-07-03": "1.2500"}, False))
    assert FETCHER.get_settle_nav(CODE, DAY) is None


def test_exact_nav_above_four_places_kept_for_both_trade_modes(store, monkeypatch):
    price = Decimal("1.234567")
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({DAY: str(price)}, False))
    with pytest.raises(HTTPException, match="不符"):
        svc.buy_fund_entry(CODE, BuyPayload(date=DAY, shares=10, nav="1.234568", fee_rate=0), store)
    svc.buy_fund_entry(CODE, BuyPayload(date=DAY, shares=10, nav=price, fee_rate=0), store)
    row = store.load_funds()[0]
    assert row["history"][0]["nav"] == price and row["total_cost"] == Decimal("112.34567")
    svc.sell_fund_entry(CODE, SellPayload(date=DAY, shares=1, redeem_fee_rate=0), store)
    engine = LiveMonitorEngine()
    rows = store.load_funds()
    cache = cached()
    cache[CODE]["actual"]["nav"] = price
    assert engine._settle_pending_sells(rows, cache, engine._prefetch_settle_navs(rows, cache))[1]
    assert rows[0]["history"][-1]["nav"] == price


def test_immediate_buys_partial_and_full_sales_use_own_rate_and_cash(store):
    assert svc.get_buy_fee_payload(CODE, store)["fee_rate"] is None
    payload = BuyPayload(date=DAY, shares="100", nav=NAV, fee_rate="0.003")
    svc.buy_fund_entry(CODE, payload, store, request_key="mutual-immediate-buy-once")
    replay = svc.buy_fund_entry(CODE, payload, store, request_key="mutual-immediate-buy-once")
    assert replay["replayed"]
    assert svc.get_buy_fee_payload(CODE, store)["fee_rate"] == "0.003"
    row = store.load_funds()[0]
    assert row["shares"] == 200 and row["total_cost"] == Decimal("225.375")
    assert Decimal(row["history"][0]["amount"]) == Decimal("125.375")
    svc.sell_fund_entry(CODE, SellPayload(date=DAY, percent=25, nav=NAV, redeem_fee_rate="0.01"), store)
    row = store.load_funds()[0]
    assert row["shares"] == 150 and row["total_cost"] == Decimal("169.03125")
    assert Decimal(row["cash_dividend"]) == Decimal("3.75")
    last = row["history"][-1]
    assert Decimal(last["allocated_dividend"]) == Decimal("1.25")
    assert Decimal(last["allocated_cost"]) == Decimal("56.34375")
    assert last["pnl"] == Decimal("5.53")
    svc.sell_fund_entry(CODE, SellPayload(date=DAY, all=True, nav=NAV, redeem_fee_rate=0), store)
    row = store.load_funds()[0]
    assert row["shares"] == row["total_cost"] == 0 and "cash_dividend" not in row


@pytest.mark.parametrize("sell", [False, True])
def test_pending_requires_fresh_exact_day_and_restarts_once(store, monkeypatch, sell):
    if sell:
        svc.sell_fund_entry(CODE, SellPayload(date=DAY, shares=40, redeem_fee_rate="0.005"), store)
    else:
        svc.buy_fund_entry(CODE, BuyPayload(date=DAY, amount=125, fee_rate=0), store)
    engine = LiveMonitorEngine()
    settle = engine._settle_pending_sells if sell else engine._settle_pending_buys
    pending = store.load_funds()
    before = deepcopy(pending)
    cache = cached()
    exact = engine._prefetch_settle_navs(pending, cache)
    assert exact == {(CODE, "20260702"): ("20260702", NAV)}
    for bad in ({}, {(CODE, "20260702"): ("20260703", NAV)}, {(CODE, "20260702"): ("20260702", 2)}):
        assert settle(pending, cache, bad) == ([], False)
        assert pending == before
    with monkeypatch.context() as m:
        m.setattr(hk_mutual, "local_profile", lambda code: {"hk_code": "0000000000", "currency": "CNY"})
        assert settle(pending, cache, exact) == ([], False)
    with store.lock:
        rows = store.load_funds()
        assert settle(rows, cache, exact)[1]
        store.save_funds(rows)
    restarted = UserStore("demo").load_funds()
    assert settle(restarted, cache, exact) == ([], False)
    row = restarted[0]
    assert len(row["history"]) == 1 and row["history"][0]["mutual_hk"] == KEY
    if sell:
        assert row["shares"] == 60 and row["total_cost"] == 60 and row["history"][0]["pnl"] == Decimal("9.75")
        assert Decimal(row["history"][0]["allocated_dividend"]) == 2
    else:
        assert row["shares"] == 200 and row["total_cost"] == 225 and Decimal(row["history"][0]["amount"]) == 125


def test_channel_schedule_fifo_skips_hong_kong_holiday_and_keeps_terms(store, monkeypatch):
    # 6-30 申购的批次遇香港假日，确认落 7-2，本次卖出时持有 0 天。
    with store.lock:
        rows = store.load_funds()
        rows[0]["history"] = [
            {"type": "buy", "shares": "40", "nav": 1, "date": "2026-06-25"},
            {"type": "buy", "shares": "60", "nav": 1, "date": "2026-06-30"},
        ]
        store.save_funds(rows)
    schedule = {"confirm_days": 1, "tiers": [{"start_days": 0, "rate": "0.01"},
                                              {"start_days": 1, "rate": "0"}]}
    result = svc.sell_fund_entry(CODE, SellPayload(date=DAY, shares=80, mutual_fee_schedule=schedule), store)
    assert result["fee_rate"] == "0.005" and result["fee_basis"] == "fund_schedule_fifo"
    assert [part[-1] for part in result["fee_lots"]] == ["2026-06-26", DAY]
    rows = store.load_funds()
    entry = rows[0]["pending_sells"][0]
    assert entry["mutual_fee_schedule"] == schedule
    engine = LiveMonitorEngine()
    cache = cached()
    exact = engine._prefetch_settle_navs(rows, cache)
    assert engine._settle_pending_sells(rows, cache, exact)[1]
    sale = rows[0]["history"][-1]
    assert sale["mutual_fee_schedule"] == schedule
    assert sale["pnl"] == Decimal("19.50") and sale["fee_rate"] == Decimal("0.005")


def test_reject_unconfirmed_batch_and_invalid_channel_input(store):
    before = store.load_funds()
    schedule = {"confirm_days": 8, "tiers": [{"start_days": 0, "rate": "0.01"}]}
    with pytest.raises(HTTPException, match="确认日"):
        svc.sell_fund_entry(CODE, SellPayload(date=DAY, all=True, mutual_fee_schedule=schedule), store)
    with pytest.raises(ValidationError):
        SellPayload(all=True, redeem_fee_rate=0, mutual_fee_schedule=schedule)
    duplicate = {**schedule, "tiers": schedule["tiers"] * 2}
    with pytest.raises(ValidationError):
        SellPayload(all=True, mutual_fee_schedule=duplicate)
    assert store.load_funds() == before


def test_retry_keeps_new_money_terms_and_excludes_legacy(store):
    svc.buy_fund_entry(CODE, BuyPayload(date=DAY, amount=125, fee_rate=0), store)
    with store.lock:
        rows = store.load_funds()
        entry = rows[0].pop("pending_buys")[0]
        old = {k: v for k, v in entry.items() if k != "mutual_hk"}
        rows[0]["failed_pending_buys"] = [entry, old]
        store.save_funds(rows)
    retry, = [h["retry_id"] for h in svc.get_fund_history_payload(CODE, store)["history"] if "retry_id" in h]
    svc.retry_failed_buy_entry(CODE, RetryFailedBuyPayload(retry_id=retry), store)
    row = store.load_funds()[0]
    assert len(row["failed_pending_buys"]) == 1
    assert row["pending_buys"][0]["mutual_hk"] == KEY
    with pytest.raises(HTTPException):
        svc.retry_failed_buy_entry(CODE, RetryFailedBuyPayload(retry_id=retry), store)


def test_plan_versions_track_fees_and_mutual_holiday(store, monkeypatch):
    monkeypatch.setattr(svc, "now_bjt", lambda: datetime(2026, 6, 30))
    svc.update_fund_entry(CODE, FundUpdatePayload(dca=PLAN, expected_dca={}), store=store)
    row = store.load_funds()[0]
    assert row["dca_last"] == "2026-06-30" and row["dca"]["mutual_hk"] == KEY
    assert not dca_reconcile.compute_planned(row, [], today_str="2026-07-01")["pending"]
    changed = {**PLAN, "fee_rate": "0"}
    svc._apply_dca_change(row, {**changed, "mutual_hk": KEY}, DAY)
    pending = dca_reconcile.compute_planned(row, [], today_str="2026-07-03")["pending"]
    assert [(p["date"], p["fee_rate"]) for p in pending] == [(DAY, Decimal("0.003")), ("2026-07-03", 0)]
    with pytest.raises(HTTPException, match="定投计划已变化"):
        svc.update_fund_entry(CODE, FundUpdatePayload(dca={}, expected_dca={**changed, "mutual_hk": KEY}), store=store)
    with pytest.raises(ValidationError):
        FundUpdatePayload(dca={**PLAN, "fee_rate": "1e999999"})


@pytest.mark.parametrize("void", [True, False])
def test_dca_never_turns_unconfirmed_deduction_into_shares(store, monkeypatch, void):
    monkeypatch.setattr(svc, "now_bjt", lambda: datetime(2026, 6, 30))
    svc.update_fund_entry(CODE, FundUpdatePayload(dca=PLAN, expected_dca={}), store=store)
    monkeypatch.setattr(svc, "now_bjt", lambda: datetime(2026, 7, 3))
    monkeypatch.setattr(dca_reconcile, "today_bjt", lambda: date(2026, 7, 2))
    monkeypatch.setattr(dca_reconcile, "_effective_anchors", lambda items: {})
    monkeypatch.setattr(dca_reconcile.purchase_fee, "default_buy_fee", lambda *a: pytest.fail("不能套用境内默认费率"))
    args = SimpleNamespace(execute=True, code=None)
    assert dca_reconcile._process_user(store, args) == 0
    assert dca_reconcile._process_user(store, args) == 0
    row = store.load_funds()[0]
    assert len(row["pending_buys"]) == 1 and row["pending_buys"][0]["buy_date"] == DAY
    assert row["shares"] == 100
    engine = LiveMonitorEngine()
    cache = cached()
    assert not engine._settle_navs_needed([row], cache)
    assert fund_ops._compute_pending_buy_market([row]) == 0
    assert fund_ops._compute_pending_buy_count([row]) == 0
    assert fund_ops._row_pending_fields(row)["mutual_unchecked_count"] == 1
    if void:
        svc.void_dca_record_entry(CODE, DcaRecordPayload(date=DAY), store)
        assert dca_reconcile._process_user(store, args) == 0
        after = store.load_funds()[0]
        assert not after.get("pending_buys") and after["shares"] == 100
    else:
        svc.check_dca_record_entry(CODE, DcaRecordPayload(date=DAY), store)
        rows = store.load_funds()
        assert fund_ops._compute_pending_buy_market(rows) == 100
        assert fund_ops._compute_pending_buy_count(rows) == 1
        exact = engine._prefetch_settle_navs(rows, cache)
        assert engine._settle_pending_buys(rows, cache, exact)[1]
        assert rows[0]["total_cost"] == 200 and rows[0]["shares"] == Decimal("179.76")

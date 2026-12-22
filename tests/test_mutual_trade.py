"""香港互认份额的记账、逐笔持久化和重启补记。"""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal
from threading import Barrier
from types import SimpleNamespace

from fastapi import HTTPException
import pytest
from pydantic import ValidationError

from core import config, hk_mutual
from core.data import FETCHER, SettleNavError
from core.engine import monitor
from core.engine.monitor import LiveMonitorEngine
from core.user_store import UserStore
from scripts import dca_reconcile
from tests.test_multi_user_e2e import env  # noqa: F401
from web.schemas import (
    BuyPayload, DcaRecordPayload, FundUpdatePayload, MutualPendingCorrectionPayload, MutualPendingVoidPayload,
    RetryFailedBuyPayload, SellPayload,
)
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



LATER = "2026-07-03"
GAP = {"2026-06-30": "1.06", LATER: "1.25"}


def _later_cache():
    cache = cached()
    cache[CODE]["actual"].update(date=LATER, base_date="2026-06-30", base_nav=Decimal("1.06"))
    return cache


def _queue(store, sell):
    if sell:
        svc.sell_fund_entry(CODE, SellPayload(date=DAY, shares=40, redeem_fee_rate="0.02"), store)
    else:
        svc.buy_fund_entry(CODE, BuyPayload(date=DAY, amount=125, fee_rate=0), store)


def _gap_order(store, monkeypatch, sell=False):
    _queue(store, sell)
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: (GAP, False))
    engine = LiveMonitorEngine()
    assert not engine._try_settle_pending(store.load_funds(), _later_cache(), store)
    failed, = [h for h in svc.get_fund_history_payload(CODE, store)["history"] if h.get("pending")]
    assert failed["stage"] == "failed" and "缺少官方净值" in failed["stage_label"]
    assert "retry_id" not in failed and failed["date"] == DAY
    return failed["correction_id"]


@pytest.mark.parametrize("sell", [True, False])
def test_missing_day_moves_to_manual_once_then_settles_at_receipt_date(store, monkeypatch, sell):
    from web.services.earnings_service import _unsettled_buy_starts

    token = _gap_order(store, monkeypatch, sell)
    pending, failed = ("pending_sells", "failed_pending") if sell else ("pending_buys", "failed_pending_buys")
    engine = LiveMonitorEngine()
    disk = UserStore("demo")
    row, = disk.load_funds()
    assert row["shares"] == (60 if sell else 100)
    assert not row.get(pending) and not row.get("history")
    assert row[failed][0]["mutual_missing_nav_date"] == DAY
    assert row[failed][0].get("retry_count", 0) == 0
    assert _unsettled_buy_starts([row]) == ({} if sell else {CODE: date.fromisoformat(DAY)})
    before = disk.funds_file.read_bytes()
    assert not engine._try_settle_pending([row], _later_cache(), disk)
    assert before == disk.funds_file.read_bytes()
    args = {"correction_id": token, "date": LATER, "redeem_fee_rate": "0.005" if sell else None}
    for bad in ({"date": "2026-07-01"}, {"date": DAY}, {"redeem_fee_rate": None if sell else "0"}):
        with pytest.raises(HTTPException):
            svc.correct_mutual_pending_entry(CODE, MutualPendingCorrectionPayload(**{**args, **bad}), disk)
        assert before == disk.funds_file.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(FETCHER, "get_settle_nav", lambda *a: (DAY, NAV))
        with pytest.raises(HTTPException, match="尚未核实"):
            svc.correct_mutual_pending_entry(CODE, MutualPendingCorrectionPayload(**args), disk)
        assert before == disk.funds_file.read_bytes()
    payload = MutualPendingCorrectionPayload(**args)
    assert svc.correct_mutual_pending_entry(CODE, payload, disk)["original_date"] == DAY
    with pytest.raises(HTTPException, match="已变化"):
        svc.correct_mutual_pending_entry(CODE, payload, disk)
    restored, = disk.load_funds()
    assert restored["shares"] == row["shares"] and restored["total_cost"] == row["total_cost"]
    assert not restored[failed] and len(restored[pending]) == 1
    assert _unsettled_buy_starts([restored]) == ({} if sell else {CODE: date.fromisoformat(LATER)})
    assert len(engine._try_settle_pending([restored], _later_cache(), disk)) == 1
    assert not engine._try_settle_pending(disk.load_funds(), _later_cache(), disk)
    final, = disk.load_funds()
    assert _unsettled_buy_starts([final]) == {}
    trade, = final["history"]
    assert trade["date"] == LATER and trade["mutual_original_date"] == DAY and trade["nav"] == NAV
    assert "applied_date" not in trade
    if sell:
        assert trade["pnl"] == Decimal("9.75") and trade["fee_basis"] == "explicit"
        assert Decimal(trade["allocated_dividend"]) == 2 and Decimal(final["cash_dividend"]) == 3
        assert final["shares"] == 60 and final["total_cost"] == 60
    else:
        assert final["shares"] == 200 and final["total_cost"] == 225


@pytest.mark.parametrize("sell", [True, False])
def test_late_or_stale_history_cannot_prove_gap_and_wait_logs_are_bounded(store, monkeypatch, caplog, sell):
    _queue(store, sell)
    monkeypatch.setattr(monitor, "_SETTLE_WAIT_LOGGED", set())
    caplog.set_level("INFO", logger=monitor.logger.name)
    before = store.funds_file.read_bytes()
    engine = LiveMonitorEngine()
    for snapshot in ((GAP, True), ({}, False), ({"2026-06-30": "1.06"}, False),
                     ({**GAP, LATER: "1.28"}, False)):
        monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: snapshot)
        assert not engine._try_settle_pending(store.load_funds(), _later_cache(), store)
    waits = [r for r in caplog.records if "结算暂缓" in r.message]
    assert len(waits) == 1 and waits[0].levelname == "INFO"
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: (GAP, False))
    for cache in (cached(), {CODE: {"actual": {"date": LATER, "nav": NAV}}}):
        assert not engine._try_settle_pending(store.load_funds(), cache, store)
    assert before == store.funds_file.read_bytes()


def test_same_day_receipt_restored_price_wins_over_inflight_gap(store, monkeypatch):
    token = _gap_order(store, monkeypatch)
    engine = LiveMonitorEngine()
    # 模拟第二轮已出网，手工更正和同日补发的价格先于它在锁内读盘。
    old = store.load_funds()
    old[0]["pending_buys"] = old[0].pop("failed_pending_buys")
    entry = old[0]["pending_buys"][0]
    entry.pop("mutual_missing_nav_date")
    entry.pop("last_error")
    missing = engine._prefetch_settle_navs(old, _later_cache())
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({**GAP, DAY: "1.00"}, False))
    svc.correct_mutual_pending_entry(CODE, MutualPendingCorrectionPayload(correction_id=token, date=DAY), store)
    with monkeypatch.context() as patch:
        patch.setattr(engine, "_prefetch_settle_navs", lambda *a: missing)
        assert not engine._try_settle_pending(old, _later_cache(), store)
    assert not store.load_funds()[0]["failed_pending_buys"]
    assert len(engine._try_settle_pending(store.load_funds(), _later_cache(), store)) == 1
    assert store.load_funds()[0]["shares"] == 225


def test_same_amount_duplicate_orders_and_revision_change_during_correction(store, monkeypatch):
    _queue(store, False)
    _queue(store, False)
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: (GAP, False))
    LiveMonitorEngine()._try_settle_pending(store.load_funds(), _later_cache(), store)
    ids = [r["correction_id"] for r in svc.get_fund_history_payload(CODE, store)["history"]]
    assert len(set(ids)) == 2
    barrier = Barrier(2)

    def concurrent_lookup(*args):
        barrier.wait(timeout=5)
        return LATER, NAV

    monkeypatch.setattr(FETCHER, "get_settle_nav", concurrent_lookup)

    def correct():
        try:
            payload = MutualPendingCorrectionPayload(correction_id=ids[0], date=LATER)
            svc.correct_mutual_pending_entry(CODE, payload, store)
            return 200
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: correct(), range(2)))
    assert sorted(results) == [200, 409]
    rows = store.load_funds()
    assert len(rows[0]["pending_buys"]) == len(rows[0]["failed_pending_buys"]) == 1


def test_checked_dca_gap_retains_original_slot_and_requires_exact_day(store, monkeypatch):
    row, = store.load_funds()
    row["pending_buys"] = [{"buy_date": DAY, "buy_amount": "125", "mutual_hk": KEY,
                              "fee_rate": "0", "src": "dca_prediction"}]
    store.save_funds([row])
    engine = LiveMonitorEngine()
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: (GAP, False))
    assert not engine._try_settle_pending([row], _later_cache(), store)
    assert "correction_id" not in svc.get_fund_history_payload(CODE, store)["history"][0]
    svc.check_dca_record_entry(CODE, DcaRecordPayload(date=DAY), store)
    assert not engine._try_settle_pending(store.load_funds(), _later_cache(), store)
    token = svc.get_fund_history_payload(CODE, store)["history"][0]["correction_id"]
    svc.correct_mutual_pending_entry(CODE, MutualPendingCorrectionPayload(correction_id=token, date=LATER), store)
    assert dca_reconcile._occupied_dates(store.load_funds()[0]) == ({DAY}, True)
    assert len(engine._try_settle_pending(store.load_funds(), _later_cache(), store)) == 1
    trade, = store.load_funds()[0]["history"]
    assert trade["dca_checked"] == LATER and trade["src"] == "dca_prediction"
    assert dca_reconcile._occupied_dates(store.load_funds()[0]) == ({DAY}, True)


@pytest.mark.parametrize("other_paid", [True, False])
def test_two_debit_dates_land_together_without_merging_or_losing_the_other(store, monkeypatch, other_paid):
    from core import dca_records

    row, = store.load_funds()
    row["pending_buys"] = [
        {"buy_date": day, "buy_amount": amount, "mutual_hk": KEY, "fee_rate": "0", "src": "dca_prediction"}
        for day, amount in [(DAY, "125"), (LATER, "100")]
    ]
    store.save_funds([row])
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: (GAP, False))
    engine = LiveMonitorEngine()
    svc.check_dca_record_entry(CODE, DcaRecordPayload(date=DAY), store)
    assert not engine._try_settle_pending(store.load_funds(), _later_cache(), store)
    orders = svc.get_fund_history_payload(CODE, store)["history"]
    token, = [o["correction_id"] for o in orders if "correction_id" in o]
    svc.correct_mutual_pending_entry(CODE, MutualPendingCorrectionPayload(correction_id=token, date=LATER), store)
    row, = store.load_funds()
    assert dca_reconcile._occupied_dates(row) == ({DAY, LATER}, True)
    assert [o.get("mutual_original_date") for o in row["pending_buys"]] == [None, DAY]
    action = svc.check_dca_record_entry if other_paid else svc.void_dca_record_entry
    action(CODE, DcaRecordPayload(date=LATER), store)
    assert len(engine._try_settle_pending(store.load_funds(), _later_cache(), store)) == (2 if other_paid else 1)
    final, = store.load_funds()
    assert final["shares"] == (280 if other_paid else 200)
    assert dca_records._matches(final, DAY)[0][1]["date"] == LATER
    assert len(dca_records._matches(final, LATER)) == int(other_paid)
    assert dca_reconcile._occupied_dates(final) == ({DAY, LATER}, True)
    svc.void_dca_record_entry(CODE, DcaRecordPayload(date=DAY), store)
    after, = store.load_funds()
    assert after["shares"] == (180 if other_paid else 100)
    assert len(dca_records._matches(after, LATER)) == int(other_paid)
    assert not dca_records._matches(after, DAY)
    assert dca_reconcile._occupied_dates(after) == ({DAY, LATER}, True)


@pytest.mark.parametrize("initial", [True, False])
def test_reject_correction_before_opening_or_allocated_purchase(store, monkeypatch, initial):
    if not initial:
        svc.buy_fund_entry(CODE, BuyPayload(date=DAY, shares=10, nav=NAV, fee_rate=0), store)
    token = _gap_order(store, monkeypatch, True)
    target = "2026-06-24" if initial else "2026-06-30"
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({**GAP, target: "1.06"}, False))
    payload = MutualPendingCorrectionPayload(correction_id=token, date=target, redeem_fee_rate=0)
    before = store.funds_file.read_bytes()
    with pytest.raises(HTTPException, match="更正日早于"):
        svc.correct_mutual_pending_entry(CODE, payload, store)
    assert before == store.funds_file.read_bytes()


@pytest.mark.usefixtures("env")
def test_mutual_gap_route_rejects_readonly_and_extra_fields_and_audits(monkeypatch):
    from tests.test_multi_user_e2e import _client, _login

    monkeypatch.setattr(svc, "_register_funds_event", lambda *a: None)
    monkeypatch.setattr(hk_mutual, "catalog", lambda *a, **k: {CODE: PROFILE})
    monkeypatch.setattr(hk_mutual, "local_profile", lambda code: hk_mutual.profile(PROFILE))
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: (GAP, False))
    store = UserStore("alice")
    store.ensure_dirs()
    store.save_funds([{"code": CODE, "name": "示例", "shares": "100", "cost": "1", "total_cost": "100",
                       "failed_pending_buys": [{"buy_date": DAY, "buy_amount": "125", "mutual_hk": KEY,
                                                "fee_rate": "0", "mutual_missing_nav_date": DAY}]}])
    client, viewer = _client(), _client()
    headers = _login(client, "alice", "alice-pass-123")
    readonly = _login(viewer, "viewer", "viewer-pass-123")
    order, = client.get(f"/api/funds/{CODE}/history").json()["history"]
    body = {"correction_id": order["correction_id"], "date": LATER}
    url = f"/api/funds/{CODE}/mutual-pending/correct"
    assert viewer.post(url, headers=readonly, json=body).status_code == 403
    assert client.post(url, headers=headers, json={**body, "buy_amount": 1}).status_code == 422
    assert client.post(url, headers=headers, json={**body, "redeem_fee_rate": 1}).status_code == 422
    audits = []
    monkeypatch.setattr("web.routes.fund_routes.audit", lambda *a, **k: audits.append((a, k.get("ok", True))))
    assert client.post(url, headers=headers, json=body).status_code == 200
    assert client.post(url, headers=headers, json=body).status_code == 409
    assert [ok for _, ok in audits] == [True, False]
    assert audits[0][0][2]["original_date"] == DAY
    corrected, = client.get(f"/api/funds/{CODE}/history").json()["history"]
    body = {"void_id": corrected["void_id"], "mode": corrected["void_mode"]}
    url = f"/api/funds/{CODE}/mutual-pending/void"
    assert viewer.post(url, headers=readonly, json=body).status_code == 403
    assert client.post(url, headers=headers, json={**body, "amount": 10}).status_code == 422
    assert client.post(url, headers=headers, json=body).status_code == 200
    assert client.post(url, headers=headers, json=body).status_code == 409
    assert [a[1] for a, _ in audits[-2:]] == ["void_mutual_pending", "void_mutual_pending"]
    assert [ok for _, ok in audits[-2:]] == [True, False]



def _void_payload(row):
    return MutualPendingVoidPayload(void_id=row["void_id"], mode=row["void_mode"])


def _pending_orders(store):
    return [r for r in svc.get_fund_history_payload(CODE, store)["history"] if r.get("pending")]


@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("sell", [False, True])
def test_void_manual_pending_or_gap_is_single_use_and_releases_calendar(store, monkeypatch, failed, sell):
    from web.services.earnings_service import _unsettled_buy_starts

    initial, = store.load_funds()
    if failed:
        _gap_order(store, monkeypatch, sell)
    else:
        _queue(store, sell)
    order, = _pending_orders(store)
    assert order["stage"] == ("failed" if failed else "waiting_nav")
    assert order["void_mode"] == ("restore" if sell else "remove")
    assert bool(_unsettled_buy_starts(store.load_funds())) == (not sell)
    token = _void_payload(order)
    wrong = token.model_copy(update={"mode": "confirm_holding"})
    with pytest.raises(HTTPException, match="已变化"):
        svc.void_mutual_pending_entry(CODE, wrong, store)
    receipt = svc.void_mutual_pending_entry(CODE, token, store)
    assert receipt["date"] == DAY and receipt["type"] == order["type"]
    fresh = UserStore(store.username)
    assert not _pending_orders(fresh)
    assert not _unsettled_buy_starts(fresh.load_funds())
    final, = fresh.load_funds()
    assert not final.get("history")
    for key in ("shares", "cost", "total_cost", "cash_dividend", "cash_dividend_date"):
        assert final[key] == initial[key]
    saved = fresh.funds_file.read_bytes()
    with pytest.raises(HTTPException, match="已变化"):
        svc.void_mutual_pending_entry(CODE, token, fresh)
    assert fresh.funds_file.read_bytes() == saved


@pytest.mark.parametrize("sell_all", [False, True])
@pytest.mark.parametrize("dividend", [None, "0", "5.00000001"])
def test_sale_restores_original_precision_and_cash_state_after_restart(store, sell_all, dividend):
    row, = store.load_funds()
    row.update(shares="100.001", total_cost="125.43829991", cost="1.2544")
    if dividend is None:
        row.pop("cash_dividend")
        row.pop("cash_dividend_date")
    else:
        row["cash_dividend"] = dividend
    store.save_funds([row])
    initial, = store.load_funds()
    payload = SellPayload(date=DAY, redeem_fee_rate="0.01", **({"all": True} if sell_all else {"shares": "45.1"}))
    svc.sell_fund_entry(CODE, payload, store)
    fresh = UserStore(store.username)
    order, = _pending_orders(fresh)
    assert order["void_mode"] == "restore"
    svc.void_mutual_pending_entry(CODE, _void_payload(order), fresh)
    row, = store.load_funds()
    for name in ("shares", "total_cost", "cost", "cash_dividend", "cash_dividend_date"):
        assert row.get(name) == initial.get(name)
    assert ("cash_dividend" in row) == (dividend is not None)


@pytest.mark.parametrize("change", ["shares", "total_cost", "dividend", "as_of", "sale", "buy", "missing", "damaged"])
def test_later_change_or_unproven_sale_requires_confirming_current_balances(store, change):
    _queue(store, True)
    old, = _pending_orders(store)
    assert old["void_mode"] == "restore"
    if change == "buy":
        svc.buy_fund_entry(CODE, BuyPayload(date=DAY, shares=10, nav=NAV, fee_rate=0), store)
    elif change == "sale":
        _queue(store, True)
    else:
        row, = store.load_funds()
        if change == "missing":
            row["pending_sells"][0].pop("mutual_restore")
        elif change == "damaged":
            row["pending_sells"][0]["mutual_restore"]["before"]["cash_dividend"] = "9.6"
        elif change == "dividend":
            row["cash_dividend"] = "6.4"
        elif change == "as_of":
            row["cash_dividend_date"] = DAY
        else:
            row[change] = "61"
        store.save_funds([row])
    with pytest.raises(HTTPException, match="已变化"):
        svc.void_mutual_pending_entry(CODE, _void_payload(old), store)
    first = _pending_orders(store)[0]
    assert first["void_mode"] == "confirm_holding"
    before, = store.load_funds()
    for field in ("shares", "total_cost", "cash_dividend", "cash_dividend_date"):
        assert first["void_holding"][field] == str(before[field])
    svc.void_mutual_pending_entry(CODE, _void_payload(first), store)
    after, = store.load_funds()
    for field in ("shares", "cost", "total_cost", "cash_dividend", "cash_dividend_date"):
        assert after[field] == before[field]
    assert len(_pending_orders(store)) == int(change == "sale")


def test_sale_with_unreadable_cash_cannot_be_confirmed(store):
    _queue(store, True)
    row, = store.load_funds()
    row.pop("cash_dividend_date")
    store.save_funds([row])
    order, = _pending_orders(store)
    assert "void_id" not in order and "先在调整持仓" in order["void_blocked_reason"]


def test_void_racing_requests_do_not_double_restore_and_stale_settlement_cannot_revive_order(store):
    _queue(store, True)
    old = store.load_funds()
    token = _void_payload(_pending_orders(store)[0])
    barrier = Barrier(2)

    def void():
        barrier.wait(timeout=5)
        try:
            svc.void_mutual_pending_entry(CODE, token, store)
            return 200
        except HTTPException as exc:
            return exc.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda _: void(), range(2)))
    assert sorted(statuses) == [200, 409]
    assert not LiveMonitorEngine()._try_settle_pending(old, cached(), store)
    final, = store.load_funds()
    assert final["shares"] == 100 and final["total_cost"] == 100
    assert not final.get("history") and not _pending_orders(store)


@pytest.mark.parametrize("dca", [False, True])
def test_before_oldest_nav_stays_active_with_receipt_exit_for_checked_orders(store, monkeypatch, dca):
    _queue(store, False)
    if dca:
        row, = store.load_funds()
        row["pending_buys"][0].update(src="dca_prediction", dca_checked=LATER)
        store.save_funds([row])
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({LATER: "1.25"}, False))
    assert FETCHER.get_settle_nav(CODE, DAY, report_mutual_gap=True) is None
    engine = LiveMonitorEngine()
    assert not engine._try_settle_pending(store.load_funds(), _later_cache(), store)
    row, = _pending_orders(store)
    assert row["stage"] == "waiting_nav" and "缺少" not in row["stage_label"]
    assert ("void_id" in row) == (not dca)
    payload = MutualPendingCorrectionPayload(correction_id=row["correction_id"], date=LATER)
    svc.correct_mutual_pending_entry(CODE, payload, store)
    assert len(engine._try_settle_pending(store.load_funds(), _later_cache(), store)) == 1
    assert store.load_funds()[0]["history"][0]["date"] == LATER


def test_correction_cannot_backdate_buy_across_sale(store, monkeypatch):
    _queue(store, False)
    _queue(store, True)
    engine = LiveMonitorEngine()
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({**GAP, DAY: "1.25"}, False))
    with store.lock:
        rows = store.load_funds()
        assert engine._settle_pending_sells(rows, cached(), engine._prefetch_settle_navs(rows, cached()))[1]
        store.save_funds(rows)
    order, = _pending_orders(store)
    payload = MutualPendingCorrectionPayload(correction_id=order["correction_id"], date="2026-06-30")
    before = store.funds_file.read_bytes()
    with pytest.raises(HTTPException, match="已分摊成本") as exc:
        svc.correct_mutual_pending_entry(CODE, payload, store)
    assert exc.value.status_code == 409 and before == store.funds_file.read_bytes()


def test_correction_ref_tracks_order_not_account_revision_and_bounds_never_slide(store, monkeypatch):
    row, = store.load_funds()
    row["created"] = "2026-05-20"
    store.save_funds([row])
    _queue(store, False)
    old, = _pending_orders(store)
    assert old["correction_min_date"] == "2026-06-18" and old["correction_max_date"] == LATER
    _queue(store, False)
    one, two = _pending_orders(store)
    assert one["correction_ref"] == old["correction_ref"] == two["correction_ref"]
    assert len({one["correction_id"], two["correction_id"], old["correction_id"]}) == 3
    assert one["void_id"] != two["void_id"]
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({"2026-06-18": "1.0", "2026-06-17": "1.1"}, False))
    payload = MutualPendingCorrectionPayload(correction_id=one["correction_id"], date="2026-06-18")
    svc.correct_mutual_pending_entry(CODE, payload, store)
    corrected, = [r for r in _pending_orders(store) if r["date"] != DAY]
    assert corrected["correction_min_date"] == "2026-06-18"
    assert corrected["correction_ref"] != one["correction_ref"]
    with pytest.raises(HTTPException, match="14 天"):
        svc.correct_mutual_pending_entry(CODE, MutualPendingCorrectionPayload(
            correction_id=corrected["correction_id"], date="2026-06-17"), store)



@pytest.mark.parametrize("sell", [False, True])
def test_replay_matches_exact_order_after_replacement_and_settlement(store, monkeypatch, sell):
    monkeypatch.setattr(svc, "normalize_fund", lambda item, **kw: fund_ops.normalize_fund(item, cache={}))
    payload = (SellPayload(date=DAY, shares=40, redeem_fee_rate="0.005") if sell
               else BuyPayload(date=DAY, amount=125, fee_rate=0))
    submit = svc.sell_fund_entry if sell else svc.buy_fund_entry
    old_key = "mutual-original-pending"
    new_key = "mutual-new-pending-item"

    def replay(key):
        return submit(CODE, payload, store, request_key=key, request_retry=True)

    def assert_internal_only(value):
        assert "mutual_order_id" not in str(value) and "mutual_restore" not in str(value)

    initial = submit(CODE, payload, store, request_key=old_key)
    assert_internal_only(initial)
    assert old_key not in store.funds_file.read_text()
    assert replay(old_key)["replayed"]
    order, = _pending_orders(store)
    svc.void_mutual_pending_entry(CODE, _void_payload(order), store)
    submit(CODE, payload, store, request_key=new_key)
    before = store.funds_file.read_bytes()
    with pytest.raises(HTTPException) as exc:
        replay(old_key)
    assert exc.value.status_code == 409 and store.funds_file.read_bytes() == before
    assert_internal_only(replay(new_key))
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: (GAP, False))
    engine = LiveMonitorEngine()
    assert not engine._try_settle_pending(store.load_funds(), _later_cache(), store)
    delayed, = _pending_orders(store)
    assert delayed["stage"] == "failed" and replay(new_key)["replayed"]
    assert_internal_only(delayed)
    service_result = replay(new_key)
    assert_internal_only(service_result)
    corrected = MutualPendingCorrectionPayload(correction_id=delayed["correction_id"], date=LATER,
                                                redeem_fee_rate="0.01" if sell else None)
    svc.correct_mutual_pending_entry(CODE, corrected, store)
    if sell:
        assert _pending_orders(store)[0]["void_mode"] == "restore"
    assert len(engine._try_settle_pending(store.load_funds(), _later_cache(), store)) == 1
    assert_internal_only(svc.get_fund_history_payload(CODE, store))
    assert replay(new_key)["replayed"]
    assert_internal_only(replay(new_key))
    assert len(store.load_funds()[0]["history"]) == 1
    with pytest.raises(HTTPException):
        replay(old_key)


def test_legacy_single_sale_can_only_be_removed_after_checking_holdings(store):
    row, = store.load_funds()
    row["pending_sell"] = {"sell_date": DAY, "sell_shares": "30", "old_cost": "1"}
    store.save_funds([row])
    order, = _pending_orders(store)
    assert order["mutual_legacy"] and order["void_mode"] == "confirm_holding"
    assert order["void_holding"]["shares"] == "100"
    assert "correction_id" not in order
    svc.void_mutual_pending_entry(CODE, _void_payload(order), store)
    fresh, = store.load_funds()
    assert "pending_sell" not in fresh and not _pending_orders(store)
    assert fresh["shares"] == 100 and fresh["total_cost"] == 100 and Decimal(fresh["cash_dividend"]) == 5


def test_manual_position_confirmation_does_not_let_an_older_order_restore_again(store):
    _queue(store, True)
    original, = _pending_orders(store)
    assert original["void_mode"] == "restore"
    svc.update_fund_entry(CODE, FundUpdatePayload(shares="60", total_cost="60"), store=store)
    reviewed, = _pending_orders(store)
    assert reviewed["void_mode"] == "confirm_holding"
    with pytest.raises(HTTPException):
        svc.void_mutual_pending_entry(CODE, _void_payload(original), store)
    svc.void_mutual_pending_entry(CODE, _void_payload(reviewed), store)
    assert store.load_funds()[0]["shares"] == 60


def test_void_is_unavailable_when_identity_or_ownership_is_wrong(store, monkeypatch):
    _queue(store, False)
    order, = _pending_orders(store)
    other = UserStore("other")
    other.ensure_dirs()
    other.save_funds(store.load_funds())
    from web.services import api_service
    monkeypatch.setattr(api_service, "funds_revision_of", lambda _: "same-version")
    token = _void_payload(_pending_orders(store)[0])
    with pytest.raises(HTTPException):
        svc.void_mutual_pending_entry(CODE, token, other)
    assert len(_pending_orders(other)) == 1
    monkeypatch.setattr(api_service, "funds_revision_of", lambda _: None)
    latest, = _pending_orders(store)
    assert "void_id" not in latest and "correction_id" not in latest
    with pytest.raises(HTTPException):
        svc.void_mutual_pending_entry(CODE, _void_payload(order), store)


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
    with pytest.raises(SettleNavError):                 # 历史没取全:写权官净流按故障登记
        FETCHER.get_settle_nav(CODE, DAY, raise_errors=True)
    with pytest.raises(HTTPException, match="未核实"):
        svc.buy_fund_entry(CODE, BuyPayload(date=DAY, shares=1, nav=NAV, fee_rate=0), store)
    monkeypatch.setattr(hk_mutual, "history", lambda *a, **k: ({"2026-07-03": "1.2500"}, False))
    assert FETCHER.get_settle_nav(CODE, DAY) is None and FETCHER.get_settle_nav(CODE, DAY, raise_errors=True) is None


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
    assert result["fee_rate"] == "0.005" and result["fee_basis"] == "channel_schedule_fifo"
    assert [part[-1] for part in result["fee_lots"]] == ["2026-06-26", DAY]
    rows = store.load_funds()
    entry = rows[0]["pending_sells"][0]
    assert entry["mutual_fee_schedule"] == schedule
    engine = LiveMonitorEngine()
    cache = cached()
    exact = engine._prefetch_settle_navs(rows, cache)
    assert engine._settle_pending_sells(rows, cache, exact)[1]
    sale = rows[0]["history"][-1]
    assert sale["mutual_fee_schedule"] == schedule and sale["fee_basis"] == "channel_schedule_fifo"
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

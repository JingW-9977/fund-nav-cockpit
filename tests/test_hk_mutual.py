"""人民币互认份额：目录、报价、隔离与重启。仅用虚构份额和离线响应。"""
from decimal import Decimal
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from core import config, hk_mutual
from core.data import DataFetcher, FETCHER
from core.engine.monitor import LiveMonitorEngine
from core.user_store import UserStore
from web import fund_ops
from web.schemas import DcaRecordPayload, FundCreatePayload, FundUpdatePayload
from web.services import api_service, fund_service

CNY = "968998"
USD = "968999"
KEY = "9999999998"
DAY = "2025-01-06"
ENTRY = {"FCODE": CNY, "HKFCODE": KEY, "CURRENCY": "人民币", "SHORTNAME": "示例成长分派",
         "JZRQ": DAY, "NAV": "1.2345"}
FOREIGN = {**ENTRY, "FCODE": USD, "HKFCODE": "9999999999", "CURRENCY": "美元"}
PRICE = {"FCODE": CNY, "HKFCODE": KEY, "CURRENCY": "元", "PDATE": DAY,
         "NAV": "1.2345", "NAVCHGRT": "15", "ACCNAV": "", "BONUS": ""}
PRIOR = {**PRICE, "PDATE": "2025-01-03", "NAV": "1.26"}


def reply(rows, total=None):
    return {"Code": "1", "Data": rows, "TotalCount": len(rows) if total is None else total}


@pytest.fixture()
def feed(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    payloads = {
        "MethodFundList": reply([ENTRY, FOREIGN]),
        "MethodJZ": reply([PRICE, PRIOR]),
        "dividends": reply([]),
        "secondary": {},
        1: {"Datas": [
            {"CATEGORY": 780, "CODE": USD, "NAME": "示例美元", "FundBaseInfo": {}},
            {"CATEGORY": 780, "CODE": CNY, "NAME": "示例成长", "FundBaseInfo": None},
            {"CATEGORY": 700, "CODE": "990001", "NAME": "示例境内", "FundBaseInfo": {}},
        ]},
    }

    def get(url, *, params, **kwargs):
        result = Mock(status_code=200, content=b"{}")
        key = params.get("m", "secondary")
        if key == "MethodJZ" and params.get("action") == 3:
            key = "dividends"       # 同一接口按 action 区分净值与分红表
        result.json.return_value = payloads[key]
        return result

    monkeypatch.setattr(FETCHER.session, "get", Mock(side_effect=get))
    monkeypatch.setattr(FETCHER.mutual_session, "get", FETCHER.session.get)
    return payloads


@pytest.fixture()
def store(feed):
    handle = UserStore("demo")
    handle.ensure_dirs()
    handle.save_funds([])
    return handle


def test_search_and_create_verify_currency_even_with_manual_name(store):
    results = FETCHER.search_funds("示例")
    assert [r["code"] for r in results] == [CNY, "990001"]
    assert results[0] == {"code": CNY, "name": ENTRY["SHORTNAME"], "category": "香港互认基金 · 人民币",
                          "nav": PRICE["NAV"], "nav_date": DAY,
                          "share_class": {"hk_code": KEY, "currency": "CNY", "hedge": "unknown",
                                          "payout": "distribution"}}
    assert FETCHER.search_funds(CNY) == [results[0]]
    assert not FETCHER.search_funds(USD)
    assert not FETCHER.get_nav_raw(USD)
    assert not FETCHER.get_nav_chart_data(USD)["nav_list"]
    for code in (USD, "968997"):
        with pytest.raises(HTTPException, match="人民币"):
            fund_service.create_fund_entry(FundCreatePayload(code=code, name="手填"), store)
    assert not store.load_funds()
    fund_service.create_fund_entry(FundCreatePayload(code=CNY), store)
    assert store.load_funds()[0]["name"] == ENTRY["SHORTNAME"]
    assert not store.load_funds()[0]["shares"]
    with pytest.raises(HTTPException, match="已存在"):
        fund_service.create_fund_entry(FundCreatePayload(code=CNY), store)


def test_old_unverified_quotes_and_history_are_ignored(store, monkeypatch):
    from core.pending_projection import official_nav_of
    from web.services import official_nav_history

    fund_service.create_fund_entry(FundCreatePayload(code=CNY, shares=100, cost=1, created=DAY), store)
    funds = store.load_funds()
    cache = {CNY: {"actual": {"nav": "2", "rate": "3", "date": DAY}}}
    info = fund_ops.normalize_fund(funds[0], cache)
    assert info["nav"] is info["est_rate"] is None
    assert info["pnl_method"] == "unavailable"
    assert official_nav_of(cache, CNY) is None
    assert LiveMonitorEngine._disk_nav_fallback(CNY, cache) is None
    degraded = LiveMonitorEngine._degraded_row(funds[0], cache[CNY], ValueError())
    assert not degraded["actual"] and not degraded["market_val"]
    assert fund_ops._build_positions_from_cache(cache, funds, {"results": []})["total_market"] == 0
    old = {CNY: {"max_pages": 5, "records": [{"FSRQ": DAY, "DWJZ": "2"}], "refreshed_at": hk_mutual.time.time()}}
    monkeypatch.setattr(official_nav_history, "_load_returns_nav_cache", lambda *args: old)
    fetched = official_nav_history.fetch_official_nav_records(
        funds, max_pages=2, require_complete=True, store=store, allow_stale=True,
    )
    assert fetched.unavailable == [CNY] and not fetched.records_by_code[CNY]


def test_nav_only_end_to_end(store, feed):
    feed["MethodJZ"] = reply([PRICE])       # 新份额只有一个净值日：没有前值，只能展示单价
    fund_service.create_fund_entry(FundCreatePayload(code=CNY, shares=100, cost=1, created=DAY), store)
    funds = store.load_funds()
    engine = LiveMonitorEngine()
    cache = {}
    engine._init_strategies(funds, cache)
    assert not cache.get(CNY, {}).get("strategy")
    act = engine.get_actual_nav(CNY)
    assert act == {"date": DAY, "nav": Decimal("1.2345"), "rate": None, "ljjz": None, "nav_only": True}
    # 即使旧缓存有锚和同日行情也不能启动模型。
    cache[CNY] = {"actual": act, "strategy": {"anchor": "sh000300"}}
    row = engine._estimate_fund(funds[0], cache, {"sh000300": {"rate": 5}}, {}, "", set())
    data = {"results": [row]}
    projected, captures, _ = api_service.project_valuation(data, cache, funds)
    assert row["no_estimate"] and not row["anchor_code"] and not captures
    assert projected[0]["market_group"] == "海外" and not projected[0]["active_qdii"]
    assert projected[0]["est_rate"] is None and projected[0]["est_nav"] is None
    assert "pending_estimates" not in cache[CNY]
    payload = fund_ops._build_positions_from_cache(cache, funds, data)
    pos = payload["positions"][0]
    assert pos["market_val"] == payload["total_market"] == Decimal("123.45")
    assert pos["pnl_method"] == "unavailable" and pos["pnl_fallback_reason"] == "dividend_records_missing"
    assert pos["estimated_daily_pnl"] is pos["official_daily_pnl"] is None
    assert payload["holding_pnl_count"] == 0
    for day, method in [("2025-01-03", "unavailable"), (DAY, "recorded_dividend")]:
        item = {**funds[0], "cash_dividend": "2.00", "cash_dividend_date": day}
        holding = fund_ops.normalize_fund(item, cache)
        assert holding["pnl_method"] == method
        if day == DAY:
            assert holding["pnl_rate"] == pytest.approx(25.45)


@pytest.mark.parametrize("bad", [
    {"FCODE": USD}, {"HKFCODE": "123"}, {"CURRENCY": "美元"}, {"NAV": "NaN"}, {"NAV": "0"},
    {"NAV": True}, {"PDATE": "2025-02-29"}, {"PDATE": "2999-01-01"}, {"PDATE": PRIOR["PDATE"]},
])
def test_bad_price_and_cross_share_rejected(feed, bad):
    feed["MethodJZ"] = reply([{**PRICE, **bad}, PRIOR])
    assert not FETCHER.get_nav_raw(CNY)
    assert not FETCHER.get_nav_chart_data(CNY)["nav_list"]


def test_paging_and_restart_preserve_history(feed, monkeypatch):
    monkeypatch.setattr(hk_mutual, "_PAGE", 1)
    original = FETCHER.session.get.side_effect

    def paged(url, *, params, **kw):
        response = original(url, params=params, **kw)
        if params.get("m") == "MethodJZ":
            response.json.return_value = reply([[PRICE, PRIOR][params["pageindex"]]], total=2)
        return response

    FETCHER.session.get.side_effect = paged
    chart = fund_service.get_nav_chart_payload(CNY, days=0, official_date=DAY, official_nav="1.2345")
    assert chart["nav_only"] and chart["official_revision_matched"]
    assert [p["date"] for p in chart["nav_list"]] == [PRIOR["PDATE"], DAY]
    assert chart["summary"] is chart["benchmark"] is None
    assert not any("return_pct" in p for p in chart["nav_list"])
    FETCHER.session.get.reset_mock()
    restarted = DataFetcher()
    assert restarted.get_nav_chart_data(CNY)["nav_list"] == chart["nav_list"]
    assert restarted.search_funds(CNY)
    FETCHER.session.get.assert_not_called()
    monkeypatch.setattr(hk_mutual, "_HISTORY_TTL", 0)
    FETCHER.session.get.side_effect = original
    clock = hk_mutual.time.monotonic()
    monkeypatch.setattr(hk_mutual.time, "monotonic", lambda: clock)
    for partial in (reply([PRICE], 2), reply([PRIOR])):
        clock += 61
        feed["MethodJZ"] = partial
        result = restarted.get_nav_chart_data(CNY)
        assert result["history_refresh_failed"] and result["nav_list"] == chart["nav_list"]
    clock += 61
    assert not restarted.get_nav_chart_data(CNY, expected_date=DAY, expected_nav="2")["official_revision_matched"]
    # 过了身份不符的退避期后，同日改值仍能生效。
    clock += 61
    monkeypatch.setattr(hk_mutual, "_PAGE", 500)
    feed["MethodJZ"] = reply([{**PRICE, "NAV": "1.2356"}, PRIOR])
    assert restarted.get_nav_chart_data(CNY)["nav_list"][-1]["nav"] == Decimal("1.2356")


def test_broken_catalog_denied_and_budget_respected(feed, monkeypatch):
    assert not FETCHER.get_nav_raw(CNY, on_request=lambda: False)
    FETCHER.session.get.assert_not_called()
    for bad in (reply([ENTRY, FOREIGN], 3), reply([ENTRY, ENTRY]), reply([ENTRY, {**FOREIGN, "HKFCODE": KEY}])):
        monkeypatch.setattr(hk_mutual, "_catalog_retry", None)
        feed["MethodFundList"] = bad
        assert not FETCHER.search_funds(CNY)


def test_secondary_same_day_conflict_never_replaces_primary(feed):
    item = {"fbrq": DAY + " 00:00:00", "jjjz": "1.234"}
    feed["secondary"] = {"result": {"status": {"code": 0}, "data": {"total_num": 1, "data": [item]}}}
    assert FETCHER.get_nav_raw(CNY)[0]["DWJZ"] == PRICE["NAV"]
    item["jjjz"] = "1.2456"
    assert not FETCHER.get_nav_raw(CNY)
    assert not FETCHER.get_nav_chart_data(CNY)["nav_list"]
    item["fbrq"] = PRIOR["PDATE"]
    assert FETCHER.get_nav_raw(CNY)[0]["DWJZ"] == PRICE["NAV"]


def test_legacy_pending_never_uses_new_quote():
    from copy import deepcopy
    from scripts.dca_reconcile import compute_planned

    engine = LiveMonitorEngine()
    item = {"code": CNY, "shares": 100, "cost": 1, "name": "示例分派", "dca_last": PRIOR["PDATE"],
            "dca": {"amount": 100, "freq": "daily"}, "pending_buys": [{"buy_date": DAY, "buy_amount": 20}],
            "pending_sells": [{"sell_date": DAY, "sell_shares": 10}]}
    old = deepcopy(item)
    cache = {CNY: {"actual": {"date": DAY, "nav": Decimal("1.2345"), "nav_only": True}}}
    assert engine._settle_navs_needed([item], cache) == {}
    assert engine._settle_pending_buys([item], cache) == ([], False)
    assert engine._settle_pending_sells([item], cache) == ([], False)
    result = compute_planned(item, [], today_str=DAY)
    assert result["invalid"] and result["new_last"] == PRIOR["PDATE"]
    assert not result["planned"] and not result["pending"] and item == old


def test_mutual_settlement_requires_exact_date_and_confirmed_terms(store):
    from web.schemas import BuyPayload, SellPayload
    assert not FETCHER.get_nav_full(CNY)
    assert FETCHER.get_ljjz_at_date(CNY, DAY) is None
    assert FETCHER.get_nav_range_checked(CNY, DAY, DAY) == ([], False)
    assert FETCHER.get_settle_nav(CNY, DAY) == (DAY, Decimal(PRICE["NAV"]))
    assert FETCHER.get_settle_nav(CNY, "2025-01-04") is None
    with pytest.raises(HTTPException, match="定投"):
        fund_service.update_fund_entry(CNY, FundUpdatePayload(dca={"freq": "daily", "amount": 1}), store=store)
    with pytest.raises(HTTPException, match="费率"):
        fund_service.buy_fund_entry(CNY, BuyPayload(amount=10, date=DAY), store)
    with pytest.raises(HTTPException, match="费率"):
        fund_service.sell_fund_entry(CNY, SellPayload(all=True, date=DAY), store)
    for write in (fund_service.check_dca_record_entry, fund_service.void_dca_record_entry):
        with pytest.raises(HTTPException) as exc:
            write(CNY, DcaRecordPayload(date=DAY), store)
        assert exc.value.status_code == 404
    assert not store.load_funds()


def test_update_rejects_legacy_foreign_holding(store):
    store.save_funds([{"code": USD, "name": "示例外币", "shares": 10, "cost": 1, "total_cost": 10}])
    original = store.load_funds()
    with pytest.raises(HTTPException, match="人民币"):
        fund_service.update_fund_entry(USD, FundUpdatePayload(shares=20, cost=1), store=store)
    assert store.load_funds() == original


def test_catalog_pages_isolate_bad_rows_and_duplicate_identity(feed):
    rows = [{**ENTRY, "FCODE": f"968{i:03}", "HKFCODE": f"{i:010}"} for i in range(27)]
    feed["MethodFundList"] = reply([FOREIGN, None, {"FCODE": []}, *rows, rows[-1]])
    first = fund_service.search_funds_payload("香港互认", 50)
    last = fund_service.search_funds_payload("香港互认", 20, 20)
    assert first["total"] == last["total"] == 26
    assert len(first["results"]) == 20
    assert [r["code"] for r in first["results"] + last["results"]] == [r["FCODE"] for r in rows[:-1]]
    assert not FETCHER.search_funds(rows[-1]["FCODE"])


def test_catalog_single_flight_retry_and_corrupt_disk(feed, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    path = config.DATA_DIR / "hk_mutual" / "catalog.json"
    path.parent.mkdir(exist_ok=True)
    config.save_json_file(path, {"ts": hk_mutual.time.time(), "rows": [{"bad": True}]})
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(FETCHER.search_funds, [CNY] * 6))
    assert all(r[0]["code"] == CNY for r in results)
    assert FETCHER.session.get.call_count == 1
    monkeypatch.setattr(hk_mutual, "_CATALOG_TTL", 0)
    feed["MethodFundList"] = {}
    for _ in range(5):
        assert FETCHER.search_funds(CNY)
    assert FETCHER.session.get.call_count == 2
    assert FETCHER.mutual_session.get_adapter(hk_mutual._URL).max_retries.total == 0


def test_history_revision_mismatch_backoff_across_client_values(feed):
    for price in ("2", "3", "4", "5"):
        chart = FETCHER.get_nav_chart_data(CNY, expected_date=DAY, expected_nav=price)
        assert chart["history_refresh_failed"] and not chart["official_revision_matched"]
    calls = FETCHER.session.get.call_args_list
    assert sum(c.kwargs["params"].get("m") == "MethodJZ" for c in calls) == 1


def test_history_stale_read_after_catalog_expiry_and_no_identity_fallback(feed, monkeypatch):
    prices, stale = hk_mutual.history(FETCHER.mutual_session, CNY)
    assert not stale and len(prices) == 2
    now = hk_mutual.time.time() + 86401
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    feed["MethodFundList"] = {}
    assert not FETCHER.search_funds(CNY)
    assert hk_mutual.history(FETCHER.mutual_session, CNY) == (prices, True)
    path = config.DATA_DIR / "hk_mutual" / f"{CNY}.json"
    config.save_json_file(path, {**hk_mutual._snapshot(path), "key": FOREIGN["HKFCODE"]})
    assert hk_mutual.history(FETCHER.mutual_session, CNY) == ({}, True)


@pytest.mark.parametrize("removed", ["2025-01-02", "2025-01-03"])
def test_history_confirms_withdrawal_and_rejects_regression(feed, monkeypatch, removed):
    session = FETCHER.mutual_session
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    monkeypatch.setattr(hk_mutual.time, "monotonic", lambda: now)
    old = [PRICE, PRIOR, {**PRIOR, "PDATE": "2025-01-02"}, {**PRIOR, "PDATE": "2024-12-31"}]
    feed["MethodJZ"] = reply(old)
    prices, stale = hk_mutual.history(session, CNY)
    assert not stale and len(prices) == 4
    now += 301
    new_day = "2025-01-07"
    changed = [{**PRICE, "PDATE": new_day}, *(r for r in old if r["PDATE"] != removed)]
    feed["MethodJZ"] = reply(changed)
    assert hk_mutual.history(session, CNY) == (prices, True)
    session.get.reset_mock()
    now += 30
    assert hk_mutual.history(session, CNY) == (prices, True)
    session.get.assert_not_called()
    now += 31
    monkeypatch.setattr(hk_mutual, "_history_retry", {})  # 模拟重启，撤日证据仍在
    revised, stale = hk_mutual.history(session, CNY, new_day, PRICE["NAV"])
    assert not stale and max(revised) == new_day and removed not in revised
    path = config.DATA_DIR / "hk_mutual" / f"{CNY}.json"
    assert hk_mutual._save(path, now - 1, prices, code=CNY, key=KEY)["rows"] == revised
    feed["MethodJZ"] = reply(changed[1:])
    for _ in range(2):
        now += 301
        assert hk_mutual.history(session, CNY) == (revised, True)
    assert hk_mutual._snapshot(path)["rows"] == revised


def test_auto_daily_excludes_nav_only_even_when_held(store, monkeypatch):
    from core import disclosure_timing

    monkeypatch.setattr(disclosure_timing, "mode", lambda: "auto")
    fund_service.create_fund_entry(FundCreatePayload(code=CNY, shares=10000, cost=1, created=DAY), store)
    funds = store.load_funds()
    cache = {CNY: {"actual": LiveMonitorEngine().get_actual_nav(CNY)}}
    summary = fund_ops._build_positions_from_cache(cache, funds, {"results": []})
    pos = summary["positions"][0]
    assert pos["data_status"] == pos["official_daily_pnl_status"] == "not_applicable"
    assert not pos.get("preview_kind") and not pos.get("booking_preview")
    assert summary["total_cost"] == 10000 and summary["daily_cost"] == 0
    assert summary["preview_missing_count"] == summary["daily_pnl_missing_count"] == summary["booked_missing_count"] == 0
    preview = summary["booking_preview"]
    assert preview["complete"] and preview["missing_count"] == preview["learning_count"] == 0


def test_mixed_daily_cost_and_contribution_use_same_funds(store, monkeypatch):
    from datetime import datetime
    from core.timeutil import BJT

    monkeypatch.setattr(fund_ops, "now_bjt", lambda: datetime(2026, 7, 22, 14, 15, tzinfo=BJT))
    fund_service.create_fund_entry(FundCreatePayload(code=CNY, shares=10000, cost=1, created=DAY), store)
    ordinary = {"code": "000001", "name": "示例普通", "shares": 90000, "cost": 1, "total_cost": 90000,
                "created": DAY}
    cache = {CNY: {"actual": LiveMonitorEngine().get_actual_nav(CNY)},
             "000001": {"actual": {"date": "2026-07-21", "nav": "1", "base_nav": "0.99", "rate": 1}}}
    data = {"results": [{"code": "000001", "name": "示例普通", "is_today_real": True,
                         "est_nav": "1.01", "est_rate": 1}]}
    mixed = fund_ops._build_positions_from_cache(cache, [*store.load_funds(), ordinary], data)
    summary = api_service.portfolio_from_positions(mixed)["summary"]
    assert summary["daily_cost"] == 90000 and summary["total_cost"] == 100000
    assert summary["preview_daily_pnl"] == 900 and summary["preview_daily_pnl_pct"] == 1
    assert summary["preview_missing_count"] == summary["daily_pnl_missing_count"] == 0


def test_corrupt_history_refetched_without_trusting_bad_days(feed):
    session = FETCHER.mutual_session
    path = config.DATA_DIR / "hk_mutual" / f"{CNY}.json"
    path.parent.mkdir(exist_ok=True)
    config.save_json_file(path, {"ts": hk_mutual.time.time(), "code": CNY, "key": KEY,
                                 "rows": {DAY: "abc", "2999-01-01": "123"}})
    prices, stale = hk_mutual.history(session, CNY)
    assert not stale and prices == {DAY: PRICE["NAV"], PRIOR["PDATE"]: PRIOR["NAV"]}
    assert hk_mutual._snapshot(path)["rows"] == prices


def test_bad_client_revision_does_not_block_valid_chart_or_amount_entry(feed, monkeypatch):
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    assert FETCHER.get_nav_chart_data(CNY)["nav_list"]
    now += 301
    feed["MethodJZ"] = reply([{**PRICE, "NAV": "1.25"}, PRIOR])
    wrong = FETCHER.get_nav_chart_data(CNY, expected_date=DAY, expected_nav="7")
    assert not wrong["official_revision_matched"] and wrong["history_refresh_failed"]
    FETCHER.mutual_session.get.reset_mock()
    for expected in ("1.25", None):
        current = FETCHER.get_nav_chart_data(CNY, expected_date=DAY, expected_nav=expected)
        assert not current["history_refresh_failed"] and current["official_revision_matched"]
        assert current["nav_list"][-1]["nav"] == Decimal("1.25")
    FETCHER.mutual_session.get.assert_not_called()


def test_rolling_window_retains_full_prefix_and_uses_new_prices(feed, monkeypatch):
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    monkeypatch.setattr(hk_mutual.time, "monotonic", lambda: now)
    session = FETCHER.mutual_session
    feed["MethodJZ"] = reply([PRICE, PRIOR, {**PRIOR, "PDATE": "2025-01-02"}])
    original, stale = hk_mutual.history(session, CNY)
    assert not stale and len(original) == 3
    today = "2025-01-07"
    feed["MethodJZ"] = reply([{**PRICE, "PDATE": today}, {**PRICE, "NAV": "1.25"}])
    now += 301
    for _ in range(3):
        prices, stale = hk_mutual.history(session, CNY)
        assert not stale and prices == {**original, DAY: "1.25", today: PRICE["NAV"]}
        now += 61
    assert hk_mutual._snapshot(config.DATA_DIR / "hk_mutual" / f"{CNY}.json")["rows"] == prices


def test_cross_process_history_older_response_cannot_overwrite(tmp_path):
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    path = tmp_path / f"{CNY}.json"
    ready, resume = ctx.Event(), ctx.Event()
    worker = ctx.Process(target=_delayed_history_write, args=(path, ready, resume))
    worker.start()
    try:
        assert ready.wait(15)
        hk_mutual._save(path, hk_mutual.time.time(), {DAY: "1.25"}, code=CNY, key=KEY)
    finally:
        resume.set()
        worker.join(15)
        if worker.is_alive():
            worker.terminate()
            worker.join()
    assert worker.exitcode == 0
    assert hk_mutual._snapshot(path)["rows"] == {DAY: "1.25"}


def _delayed_history_write(path, ready, resume):
    started = hk_mutual.time.time() - 1
    ready.set()
    assert resume.wait(20)
    hk_mutual._save(path, started, {DAY: "1.11"}, code=CNY, key=KEY)


@pytest.mark.parametrize("mixed", [True, False])
def test_snapshot_repair_keeps_nav_only_value_out_of_return(store, monkeypatch, mixed):
    from web.services import snapshot_service as snap

    fund = {"code": CNY, "name": "示例分派", "shares": 100, "cost": 1, "total_cost": 100,
            "created": PRIOR["PDATE"], "cash_dividend": "10", "cash_dividend_date": "2025-01-07"}
    other = {"code": "990001", "name": "示例普通", "shares": 100, "cost": 1, "total_cost": 100,
             "created": PRIOR["PDATE"], "market_group": "A股"}
    store.save_funds([fund, other] if mixed else [fund])
    monkeypatch.setattr(snap, "_PARTIAL_REPAIR_ATTEMPT", {})
    snap._save_history([{"date": DAY, "partial": True, "fund_count": int(mixed),
                         "expected_fund_count": 1 + int(mixed), "actual_pnl_basis": "official_ljjz_v1",
                         "actual_daily_pnl": "1.23"}], store)
    ordinary = Mock(return_value=[{"FSRQ": DAY, "DWJZ": "1.10", "LJJZ": "1.10"}])
    monkeypatch.setattr(FETCHER, "get_nav_full", ordinary)
    assert not hk_mutual.history(FETCHER.mutual_session, CNY)[1]
    FETCHER.mutual_session.get.reset_mock()
    for day in ("2025-01-07", "2025-01-08", "2025-01-09"):
        snap._maybe_repair_stale_partials(store, snap._scope_of(store), day)
    point, = snap._load_history(store)
    assert "partial" not in point and point["fund_count"] == 1 + int(mixed)
    assert point["market_val"] == (233.45 if mixed else 123.45)
    assert point["by_market"]["海外"] == 123.45
    assert point["total_cost"] == (200 if mixed else 100)
    assert point["holding_pnl_cost"] == (100 if mixed else 0)
    assert point["pnl_rate"] == (10.0 if mixed else None)
    assert point["actual_daily_pnl"] == "1.23"
    assert [call.args[0] for call in ordinary.call_args_list] == (["990001"] if mixed else [])
    FETCHER.mutual_session.get.assert_not_called()


def test_missing_mutual_price_keeps_partial_without_reloading_every_fund(store, feed, monkeypatch):
    from web.services import snapshot_service as snap

    store.save_funds([{"code": code, "name": "示例", "shares": 100, "cost": 1,
                       "total_cost": 100, "created": PRIOR["PDATE"]} for code in (CNY, "990001")])
    monkeypatch.setattr(snap, "_PARTIAL_REPAIR_ATTEMPT", {})
    point = {"date": DAY, "partial": True, "fund_count": 1, "expected_fund_count": 2}
    snap._save_history([point], store)
    feed["MethodJZ"] = reply([])
    ordinary = Mock(return_value=[])
    monkeypatch.setattr(FETCHER, "get_nav_full", ordinary)
    for day in ("2025-01-07", "2025-01-08", "2025-01-09"):
        snap._maybe_repair_stale_partials(store, snap._scope_of(store), day)
    assert snap._load_history(store) == [point]
    ordinary.assert_not_called()


@pytest.mark.parametrize("advance", [False, True])
def test_shorter_history_never_discards_earliest_day_or_repeats_fetch(feed, monkeypatch, advance):
    session = FETCHER.mutual_session
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    monkeypatch.setattr(hk_mutual.time, "monotonic", lambda: now)
    original, stale = hk_mutual.history(session, CNY)
    assert not stale and len(original) == 2
    extra = [{**PRICE, "PDATE": "2025-01-07"}] if advance else []
    feed["MethodJZ"] = reply([*extra, PRICE])
    now += 301
    session.get.reset_mock()
    for _ in range(4):
        prices, stale = hk_mutual.history(session, CNY)
        assert not stale and prices[PRIOR["PDATE"]] == PRIOR["NAV"]
        assert max(prices) == ("2025-01-07" if advance else DAY)
        now += 61
    assert sum(c.kwargs["params"].get("m") == "MethodJZ" for c in session.get.call_args_list) == 1


def test_snapshot_dates_before_entry_and_after_last_price_repair_independently(store, feed, monkeypatch):
    from web.services import snapshot_service as snap

    ordinary = {"code": "990001", "name": "示例普通", "shares": 100, "cost": 1,
                "total_cost": 100, "created": "2025-01-01"}
    mutual = {**ordinary, "code": CNY, "name": "示例分派", "created": DAY}
    store.save_funds([ordinary, mutual])
    monkeypatch.setattr(snap, "_PARTIAL_REPAIR_ATTEMPT", {})
    late = "2025-01-07"
    points = [{"date": d, "partial": True, "fund_count": 0, "expected_fund_count": count}
              for d, count in [(PRIOR["PDATE"], 1), (DAY, 2), (late, 2)]]
    snap._save_history(points, store)
    full = Mock(return_value=[{"FSRQ": p["date"], "DWJZ": "1.10", "LJJZ": "1.10"} for p in reversed(points)])
    monkeypatch.setattr(FETCHER, "get_nav_full", full)
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    snap._maybe_repair_stale_partials(store, snap._scope_of(store), "2025-01-08")
    first, second, last = snap._load_history(store)
    assert first["market_val"] == 110 and first["fund_count"] == 1
    assert second["market_val"] == 233.45 and second["fund_count"] == 2
    assert last == points[-1] and full.call_count == 1
    # 重建进程第一次看到的历史尚未覆盖最后一日，不能重抓普通基金或回填较早价格。
    monkeypatch.setattr(snap, "_PARTIAL_REPAIR_ATTEMPT", {})
    snap._maybe_repair_stale_partials(store, snap._scope_of(store), "2025-01-08")
    assert full.call_count == 1
    now += 301
    feed["MethodJZ"] = reply([{**PRICE, "PDATE": late, "NAV": "1.50"}, PRICE, PRIOR])
    snap._maybe_repair_stale_partials(store, snap._scope_of(store), "2025-01-09")
    new = snap._load_history(store)
    assert new[:2] == [first, second] and new[2]["market_val"] == 260
    assert new[2]["pnl_rate"] == 10 and "partial" not in new[2]
    assert full.call_count == 2


def test_pending_withdrawal_does_not_repair_assets(feed, monkeypatch):
    session = FETCHER.mutual_session
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    start = {**PRIOR, "PDATE": "2024-12-31"}
    feed["MethodJZ"] = reply([PRICE, PRIOR, start])
    assert hk_mutual.snapshot_prices(session, CNY, DAY)
    now += 301
    feed["MethodJZ"] = reply([PRICE, start])
    assert hk_mutual.history(session, CNY)[1]
    assert not hk_mutual.snapshot_prices(session, CNY, DAY)

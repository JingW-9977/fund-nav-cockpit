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
        "secondary": {},
        1: {"Datas": [
            {"CATEGORY": 780, "CODE": USD, "NAME": "示例美元", "FundBaseInfo": {}},
            {"CATEGORY": 780, "CODE": CNY, "NAME": "示例成长", "FundBaseInfo": None},
            {"CATEGORY": 700, "CODE": "990001", "NAME": "示例境内", "FundBaseInfo": {}},
        ]},
    }

    def get(url, *, params, **kwargs):
        result = Mock(status_code=200, content=b"{}")
        result.json.return_value = payloads[params.get("m", "secondary")]
        return result

    monkeypatch.setattr(FETCHER.session, "get", Mock(side_effect=get))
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
                          "nav": PRICE["NAV"], "nav_date": DAY}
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
    assert fund_ops._build_positions_from_cache(cache, funds, {"results": []})["total_market"] == 0
    old = {CNY: {"max_pages": 5, "records": [{"FSRQ": DAY, "DWJZ": "2"}], "refreshed_at": hk_mutual.time.time()}}
    monkeypatch.setattr(official_nav_history, "_load_returns_nav_cache", lambda *args: old)
    fetched = official_nav_history.fetch_official_nav_records(
        funds, max_pages=2, require_complete=True, store=store, allow_stale=True,
    )
    assert fetched.unavailable == [CNY] and not fetched.records_by_code[CNY]


def test_nav_only_end_to_end(store):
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
    for partial in (reply([PRICE], 2), reply([PRICE])):
        feed["MethodJZ"] = partial
        result = restarted.get_nav_chart_data(CNY)
        assert result["history_refresh_failed"] and result["nav_list"] == chart["nav_list"]
    assert not restarted.get_nav_chart_data(CNY, expected_date=DAY, expected_nav="2")["official_revision_matched"]
    monkeypatch.setattr(hk_mutual, "_PAGE", 500)
    feed["MethodJZ"] = reply([{**PRICE, "NAV": "1.2356"}, PRIOR])
    assert restarted.get_nav_chart_data(CNY)["nav_list"][-1]["nav"] == Decimal("1.2356")


def test_broken_catalog_denied_and_budget_respected(feed):
    assert not FETCHER.get_nav_raw(CNY, on_request=lambda: False)
    FETCHER.session.get.assert_not_called()
    for bad in (reply([ENTRY, FOREIGN], 3), reply([ENTRY, ENTRY]), reply([ENTRY, {**FOREIGN, "HKFCODE": KEY}])):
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


def test_no_auto_settlement_and_no_reinvestment_series(store):
    assert not FETCHER.get_nav_full(CNY)
    assert FETCHER.get_ljjz_at_date(CNY, DAY) is None
    assert FETCHER.get_nav_range_checked(CNY, DAY, DAY) == ([], False)
    assert FETCHER.get_settle_nav(CNY, DAY) is None
    with pytest.raises(HTTPException, match="定投"):
        fund_service.update_fund_entry(CNY, FundUpdatePayload(dca={"freq": "daily", "amount": 1}), store=store)
    with pytest.raises(HTTPException, match="在途"):
        fund_service.buy_fund_entry(CNY, None, store)
    with pytest.raises(HTTPException, match="在途"):
        fund_service.sell_fund_entry(CNY, None, store)
    for write in (fund_service.check_dca_record_entry, fund_service.void_dca_record_entry):
        with pytest.raises(HTTPException, match="在途"):
            write(CNY, DcaRecordPayload(date=DAY), store)
    assert not store.load_funds()

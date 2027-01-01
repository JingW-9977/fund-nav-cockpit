"""首页保留无价持仓后，核对组合成本、收益率与当日快照的完整性。"""
import csv
from datetime import datetime
from decimal import Decimal

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.timeutil import BJT
from tests.store_helpers import FakeStore
from web import fund_ops
from web.services import snapshot_service as snap
from web.services.api_service import get_portfolio_history_payload
from web.services.export_service import export_portfolio_history_csv

DAY = "2026-08-05"
NOW = datetime(2026, 8, 5, 16, tzinfo=BJT)
A, B = "990815", "990816"


@pytest.fixture
def account(tmp_path, monkeypatch):
    monkeypatch.setattr(snap, "_LAST_SNAP_DATE", {})
    monkeypatch.setattr(snap, "_PARTIAL_REPAIR_ATTEMPT", {})
    monkeypatch.setattr(snap, "today_bjt", NOW.date)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: NOW)
    holdings = [
        dict(code=code, name=name, shares="100", cost="1", total_cost="100", created="2026-07-01")
        for code, name in [(A, "示例甲"), (B, "示例乙")]
    ]
    store = FakeStore(holdings, root=tmp_path)

    def project(data, store):
        return fund_ops._build_positions_from_cache(data["cache"], store.load_funds(), data)

    monkeypatch.setattr(fund_ops, "build_positions_payload", project)
    return store


def _monitor(store, status=None):
    cache, results = {}, []
    for item in store.load_funds():
        code = item["code"]
        if code == B and status:
            ref = None if status == "missing" else dict(nav="1.2", date="2026-08-03")
            results.append(LiveMonitorEngine._degraded_row(
                item, {"actual": ref}, None, reference=status, lag_floor="2026-08-04",
            ))
            continue
        price = Decimal("1.01" if code == A else "1.02")
        act = dict(date=DAY, nav=price, base_date="2026-08-04", base_nav="1", rate=1 if code == A else 2)
        cache[code] = {"actual": act}
        results.append(dict(code=code, name=item["name"], actual=act, shares=Decimal("100"),
                            market_val=price * 100, cost=Decimal("100"), is_today_real=False))
    return {"fund_list": store.load_funds(), "results": results, "cache": cache, "_nav_log_view": {"funds": {}}}


def test_missing_price_keeps_cost_on_row_only(account):
    payload = fund_ops.build_positions_payload(_monitor(account, "missing"), store=account)
    first, unpriced = payload["positions"]
    assert first["market_val"] == payload["total_market"] == Decimal("101")
    assert unpriced["market_val"] is None and unpriced["total_cost"] == Decimal("100")
    assert payload["official_daily_pnl"] == 1
    assert payload["official_daily_pnl_pct"] == 1
    assert payload["total_cost"] == payload["daily_cost"] == Decimal("100")
    assert payload["holding_pnl_cost"] == Decimal("100")
    assert payload["actual_daily_pnl"] is None


@pytest.mark.parametrize("status", ["missing", "expired", "lagging", "withdrawn"])
def test_incomplete_snapshot_is_replaced_when_nav_recovers(account, status):
    data = _monitor(account, status)
    snap.record_daily_snapshot(data, store=account)
    partial, = snap._load_history(account)
    assert partial["partial"] and partial["expected_fund_count"] == 2
    assert partial["fund_count"] == (1 if status == "missing" else 2)
    assert partial["market_val"] == (101 if status == "missing" else 221)
    assert sum(partial["by_market"].values()) == partial["market_val"]
    assert partial["total_cost"] == (100 if status == "missing" else 200)
    assert partial["actual_daily_pnl"] is None
    assert snap._scope_of(account) not in snap._LAST_SNAP_DATE

    snap.record_daily_snapshot(_monitor(account), store=account)
    complete, = snap._load_history(account)
    assert "partial" not in complete and "expected_fund_count" not in complete
    assert complete["market_val"] == 203 and complete["total_cost"] == 200
    assert complete["fund_count"] == 2 and complete["actual_daily_pnl"] == 3
    assert snap._LAST_SNAP_DATE[snap._scope_of(account)][0] == DAY


@pytest.mark.parametrize("all_missing", [False, True])
def test_incomplete_day_can_be_repaired_after_restart(account, monkeypatch, all_missing):
    if all_missing:
        account.funds = account.funds[1:]
    snap.record_daily_snapshot(_monitor(account, "missing"), store=account)
    partial, = snap._load_history(account)
    assert partial["partial"] and partial["expected_fund_count"] == len(account.funds)
    if all_missing:
        assert partial["market_val"] is None and partial["fund_count"] == 0
        assert not partial["by_market"]
    monkeypatch.setattr(snap, "_LAST_SNAP_DATE", {})
    monkeypatch.setattr(snap, "_PARTIAL_REPAIR_ATTEMPT", {})

    def history(held):
        prices = {f["code"]: {DAY: Decimal("1.50")} for f in held}
        series = {code: ([DAY], [Decimal("1.50")]) for code in prices}
        return prices, series, series

    monkeypatch.setattr(snap, "_fetch_all_nav_and_ljjz", history)
    snap._maybe_repair_stale_partials(account, snap._scope_of(account), "2026-08-06")
    repaired, = snap._load_history(account)
    assert "partial" not in repaired and repaired["date"] == DAY
    assert repaired["market_val"] == 150 * len(account.funds)


@pytest.mark.parametrize("status", ["missing", "expired", "lagging", "withdrawn"])
def test_restart_does_not_replace_complete_day_with_incomplete_prices(account, monkeypatch, status):
    snap.record_daily_snapshot(_monitor(account), store=account)
    complete, = snap._load_history(account)
    monkeypatch.setattr(snap, "_LAST_SNAP_DATE", {})
    snap.record_daily_snapshot(_monitor(account, status), store=account)
    assert snap._load_history(account) == [complete]
    point, = get_portfolio_history_payload(store=account)["history"]
    assert point["market_val"] == 203 and "partial" not in point and "_funds_digest" not in point

    # 重启后如果持仓已变，即使只数不变，旧点也不再适用。
    account.funds[1].update(shares="200", total_cost="200")
    snap.record_daily_snapshot(_monitor(account, "missing"), store=account)
    changed, = snap._load_history(account)
    assert changed["partial"] and changed["market_val"] == 101 and changed["expected_fund_count"] == 2


def test_unpriced_day_stays_blank_in_history_and_csv(account):
    account.funds = account.funds[1:]
    snap.record_daily_snapshot(_monitor(account, "missing"), store=account)
    point, = get_portfolio_history_payload(store=account)["history"]
    assert point["date"] == DAY and point["partial"] and point["market_val"] is None
    _, content = export_portfolio_history_csv(account)
    row, = csv.DictReader(content.decode("utf-8-sig").splitlines())
    assert row["日期"] == DAY and row["市值"] == "" and row["标记不完整"] == "是"


def test_watch_only_reference_does_not_block_completion(account):
    data = _monitor(account)
    data["results"].append(dict(code="990817", shares=0, market_val=0, cost=0, nav_reference_status="expired"))
    snap.record_daily_snapshot(data, store=account)
    complete, = snap._load_history(account)
    assert "partial" not in complete and complete["market_val"] == 203
    assert snap._scope_of(account) in snap._LAST_SNAP_DATE

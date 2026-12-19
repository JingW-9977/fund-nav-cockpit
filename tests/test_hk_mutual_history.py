"""互认历史、走势、日历和快照回算。全部使用离线虚构份额。"""
from datetime import date
from decimal import Decimal as D
from unittest.mock import Mock

import pytest

from core import anchor_overrides, config, hk_mutual, mutual_history
from core.data import FETCHER
from core.monthly_earnings import DAY_PARTIAL, EarningsFund, build_monthly_earnings
from core.portfolio_returns import SCOPE_OVERSEAS, build_portfolio_return_series, build_share_timeline
from tests.test_hk_mutual_official import CNY, KEY, PRICES, SECONDARY, feed as feed, price_rows, reply, sina
from web.services import fund_service, official_nav_history

START = date(2025, 1, 3)
END = date(2025, 1, 8)
FUND = {"code": CNY, "name": "示例人民币", "created": START.isoformat(), "shares": "10000",
        "total_cost": "12000", "history": [{"type": "buy", "date": START.isoformat(), "shares": "10000"}]}


def _series(data):
    return official_nav_history._history_series(CNY, data, start=START, end=END)


def _earnings(series, *, fund=FUND, frozen=None):
    return build_monthly_earnings(
        [EarningsFund(CNY, build_share_timeline(fund, series), series)],
        end_day=END, frozen=frozen,
    )


def _portfolio(series):
    return build_portfolio_return_series([FUND], {CNY: series}, {CNY: SCOPE_OVERSEAS},
                                         requested_scope=SCOPE_OVERSEAS, requested_start=START, end_day=END)


def test_verified_mutual_history_uses_own_prices_and_checked_dividend(feed):
    result = official_nav_history.fetch_official_nav_records([FUND], max_pages=2, require_complete=True)
    assert result.unavailable == []
    rows = result.records_by_code[CNY]
    assert [row["FSRQ"] for row in rows] == sorted(PRICES, reverse=True)
    assert rows[2]["FHFCZ"] == "0.0100"
    assert rows[2]["JZZZL"] == "0.0000"
    assert rows[3]["PENDING"] == "boundary"
    series = _series(rows)
    points = _portfolio(series)["points"]
    assert [p["daily_pnl"] for p in points[-3:]] == pytest.approx([D("0"), D("119"), D("41")])
    assert "cash_dividend" in points[-3]["events"]
    days = _earnings(series)["days"]
    assert [r["pnl"] for r in days] == [D("0"), D("119"), D("41")]
    assert all(d["confirmed"] for d in days)
    assert _earnings(series, frozen={date(2025, 1, 7): D("42")})["days"][1]["pnl"] == D("42")
    cash = mutual_history.verified_dividends(None, CNY, START.isoformat(), END.isoformat())
    assert cash == {"2025-01-06": D(".01"), "2025-01-07": D("0"), "2025-01-08": D("0")}
    assert mutual_history.verified_dividends(None, CNY, START.isoformat(), END.isoformat(), expected_nav=D("1.2060")) == cash
    assert mutual_history.verified_dividends(None, CNY, START.isoformat(), END.isoformat(), expected_nav=D("1.205")) is None
    assert mutual_history.verified_dividends(None, CNY, "2025-01-02", END.isoformat()) is None


def test_missing_day_is_not_a_zero_or_a_price_return(feed):
    feed["secondary"] = sina({day: v for day, v in SECONDARY.items() if day != "2025-01-06"})
    rows = mutual_history.records(FETCHER.mutual_session, CNY)
    series = _series(rows)
    days = _earnings(series)["days"]
    assert all(day["status"] == DAY_PARTIAL and not day["confirmed"] for day in days[:2])
    assert days[-1]["pnl"] == D("41")
    curve = _portfolio(series)
    points = curve["points"]
    assert curve["period_complete"] is True
    assert curve["mutual_gap_dates"] == ["2025-01-06", "2025-01-07"]
    assert [p["coverage_pct"] for p in points[-3:]] == [0, 0, 100]
    assert [p["cumulative_pnl"] for p in points[-3:]] == [None, None, pytest.approx(D("41"))]
    assert curve["summary"]["period_pnl"] == pytest.approx(D("41"))
    assert [p["daily_pnl"] for p in points[-3:]] == [None, None, pytest.approx(D("41"))]
    assert mutual_history.verified_dividends(None, CNY, START.isoformat(), END.isoformat()) is None
    assert mutual_history.verified_dividends(None, CNY, "2025-01-07", END.isoformat()) == {"2025-01-08": 0}
    chart = fund_service.get_nav_chart_payload(CNY)
    assert chart["unverified_count"] == 2
    assert chart["summary"] is chart["benchmark"] is None
    assert chart["period_complete"] is False
    assert [p["date"] for p in chart["nav_list"]] == list(PRICES)
    assert chart["nav_list"][2]["return_pct"] is None
    assert chart["nav_list"][-1]["segment_start"] == "2025-01-07"
    assert chart["raw_nav_list"][2]["daily_return_pct"] is None


def test_never_take_legacy_history_or_different_share(feed):
    legacy = [{"FSRQ": k, "DWJZ": v, "FHFCZ": ""} for k, v in PRICES.items()]
    assert not _series(legacy).points
    rows = mutual_history.records(FETCHER.mutual_session, CNY)
    assert not mutual_history.total_return_series(rows, "968997")
    assert not mutual_history.records(None, "../968998", cache_only=True)
    assert not mutual_history.records(None, "968997", cache_only=True)
    assert not mutual_history.records(None, CNY, cache_only=True, expected_date="2025-01-06", expected_nav="1.30")


def test_restart_reuses_monthly_evidence_and_rejects_wrong_hong_kong_id(feed, monkeypatch):
    session = FETCHER.mutual_session
    first = mutual_history.records(session, CNY)
    monkeypatch.setattr(hk_mutual, "_catalog_memory", None)
    session.get.reset_mock()
    assert mutual_history.records(session, CNY) == first
    session.get.assert_not_called()
    path = config.DATA_DIR / "hk_mutual" / f"{CNY}.returns.2025-01.json"
    old = hk_mutual._snapshot(path)
    assert old["key"] == KEY
    config.save_json_file(path, {**old, "key": "9999999996"})
    assert all(row.get("PENDING") for row in mutual_history.records(None, CNY, cache_only=True))
    assert mutual_history.records(session, CNY) == first


def test_revision_does_not_reuse_old_cash_or_wealth(feed, monkeypatch):
    session = FETCHER.mutual_session
    assert mutual_history.records(session, CNY)[0]["JZZZL"]
    feed["MethodJZ"] = reply(price_rows({**PRICES, "2025-01-07": "1.25"}))
    monkeypatch.setattr(hk_mutual, "_HISTORY_TTL", 0)
    data = mutual_history.records(session, CNY)
    assert data[0].get("PENDING") and data[1].get("PENDING")
    assert _earnings(_series(data))["days"][-1]["status"] == DAY_PARTIAL


@pytest.mark.parametrize("first,last", [
    ("2025-01-06", "2025-01-07"), ("2025-01-06", "2025-01-08"),
    ("2025-01-02", "2025-01-07"), ("2025-01-03", "2025-01-08"), ("2025-01-02", "2025-01-08"),
])
def test_price_reference_never_shortens_verified_fund_history(feed, monkeypatch, first, last):
    monkeypatch.setattr(anchor_overrides, "get_override", lambda _: {"anchor": "usNDX", "fx_hedge": "hedged"})
    original = FETCHER.mutual_session.get

    def get(url, *, params, **kw):
        if "fqkline" in url:
            assert params["param"].startswith("us.NDX,day,")
            result = Mock(status_code=200, content=b"{}")
            result.json.return_value = {"data": {"us.NDX": {"day": [
                [first, 0, "100"], [last, 0, "102"],
            ]}}}
            return result
        return original(url, params=params, **kw)

    monkeypatch.setattr(FETCHER.mutual_session, "get", get)
    chart = fund_service.get_nav_chart_payload(CNY, days=0)
    assert not chart["nav_only"]
    assert chart["date_range"] == "2025-01-02 ~ 2025-01-08"
    assert [p["date"] for p in chart["nav_list"]] == list(PRICES)
    assert chart["raw_nav_list"][-1]["date"] == END.isoformat()
    assert chart["summary"]["fund_return_pct"] == 1.344538
    assert chart["summary"]["excess_return_pp"] is None
    if first != min(PRICES) or last != END.isoformat():
        assert chart["benchmark"] is None
        assert chart["summary"]["benchmark_return_pct"] is None
        assert "reference_difference_pp" not in chart["summary"]
    else:
        assert chart["benchmark"]["kind"] == "price_reference"
        assert chart["benchmark"]["total_return"] is False
        assert chart["summary"]["benchmark_return_pct"] == 2
        assert chart["summary"]["reference_difference_pp"] == -0.655462


def test_known_missing_joint_trading_day_breaks_wealth(feed, monkeypatch):
    monkeypatch.setattr(mutual_history, "is_mutual_dealing_day", lambda d: d == date(2025, 1, 7))
    feed["MethodJZ"] = reply(price_rows({day: p for day, p in PRICES.items() if day != "2025-01-07"}))
    data = mutual_history.records(FETCHER.mutual_session, CNY)
    assert data[0]["PENDING"] == "coverage"
    assert "FHFCZ" not in data[0]


@pytest.mark.parametrize("queue", ["history", "pending_sells", "failed_pending"])
def test_snapshot_restores_shares_cost_and_only_receipted_cash(feed, queue):
    from web.services.snapshot_service import _build_daily_snapshots

    mutual_history.records(FETCHER.mutual_session, CNY)
    d1, d2, d3 = "2025-01-06", "2025-01-07", "2025-01-08"
    buy = {"type": "buy", "date": d2, "amount": "60", "shares": "50"}
    fund = {**FUND, "shares": "75", "total_cost": "90", "cash_dividend_date": d1, "cash_dividend": "0.50",
            "history": [{"type": "buy", "date": START.isoformat(), "shares": "100", "amount": "120"}, buy]}
    sell = {"allocated_cost": "90", "allocated_dividend": "0.50", "allocated_dividend_date": d1}
    if queue != "history":
        fund[queue] = [{**sell, "sell_date": d3, "sell_shares": "75"}]
    else:
        fund["history"].append({**sell, "type": "sell", "date": d3, "shares": "75"})
    result = _build_daily_snapshots([fund], {CNY: PRICES}, {}, {}, START.isoformat())
    assert [row["total_cost"] for row in result] == [120, 120, 180, 90]
    assert [row["market_val"] for row in result] == [120, 119, 180.28, 90.45]
    assert [row["holding_pnl_cost"] for row in result] == [0, 120, 180, 90]
    assert result[0]["pnl_rate"] is None
    assert result[1]["pnl_rate"] == 0
    assert result[2]["pnl_rate"] == pytest.approx(0.7139)
    assert result[3]["pnl_rate"] == pytest.approx(1.0556)


def test_failed_full_redemption_restores_pre_sale_cost_and_cash(feed):
    from web.services.snapshot_service import _build_daily_snapshots

    mutual_history.records(FETCHER.mutual_session, CNY)
    fund = {**FUND, "shares": "0", "total_cost": "0", "failed_pending": [{
        "sell_date": END.isoformat(), "sell_shares": "10000", "allocated_cost": "12000",
        "allocated_dividend": "100", "allocated_dividend_date": "2025-01-06",
        "mutual_missing_nav_date": END.isoformat(),
    }]}
    snapshots = _build_daily_snapshots([fund], {CNY: PRICES}, {}, {}, START.isoformat())
    assert [r["date"] for r in snapshots] == ["2025-01-03", "2025-01-06", "2025-01-07"]
    assert [r["total_cost"] for r in snapshots] == [12000, 12000, 12000]
    assert [r["pnl_rate"] for r in snapshots] == [None, 0, pytest.approx(.9917)]


def test_snapshot_never_counts_announced_dividend_as_received(feed):
    from web.services.snapshot_service import _build_daily_snapshots

    mutual_history.records(FETCHER.mutual_session, CNY)
    result = _build_daily_snapshots([FUND], {CNY: PRICES}, {}, {}, START.isoformat())
    assert result[0]["holding_pnl_cost"] == 12000
    assert all(row["pnl_rate"] is None for row in result[1:])
    assert result[1]["market_val"] == 11900


@pytest.mark.parametrize("queue", ["pending_buys", "failed_pending_buys"])
def test_snapshot_skips_ineligible_legacy_buys_only(feed, queue):
    from web.services.snapshot_service import _build_daily_snapshots

    buy = {"buy_date": "2025-01-07", "buy_amount": "100", "fee_rate": "0"}
    fund = {**FUND, queue: [buy]}
    snapshots = _build_daily_snapshots([fund], {CNY: PRICES}, {}, {}, START.isoformat())
    assert snapshots[-1]["date"] == END.isoformat()
    buy["mutual_hk"] = KEY
    snapshots = _build_daily_snapshots([fund], {CNY: PRICES}, {}, {}, START.isoformat())
    assert snapshots[-1]["date"] == "2025-01-06"


@pytest.mark.parametrize("queue", ["history", "failed_pending"])
def test_missing_history_cost_is_not_guessed(feed, queue):
    from web.services.snapshot_service import _build_daily_snapshots

    bad_trade = {"date": END.isoformat(), "shares": 1000, "type": "sell"}
    fund = {**FUND, "shares": 9000, "total_cost": "10800"}
    if queue == "history":
        fund["history"] = [*FUND["history"], bad_trade]
    else:
        fund[queue] = [{"sell_date": END.isoformat(), "sell_shares": 1000}]
    result = _build_daily_snapshots([fund], {CNY: PRICES}, {}, {}, START.isoformat())
    assert [r["date"] for r in result] == [END.isoformat()]


def test_domestic_uses_only_explicit_joint_reference_and_no_mean_line(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    from core.valuation.mutual_sessions import JOINT, MEAN

    response = Mock(status_code=200, content=b"{}")
    response.json.return_value = {"data": {"sh000300": {"day": [
        ["2025-01-06", "3", "3.100"], ["2025-01-07", "3", "3.200"],
    ]}}}
    session = Mock()
    session.get.return_value = response
    override = {"anchor": MEAN}
    monkeypatch.setattr(anchor_overrides, "get_override", lambda _: override)
    assert mutual_history.reference_history(session, CNY, START.isoformat(), END.isoformat()) is None
    override["anchor"] = "sh000300"
    assert mutual_history.reference_history(session, CNY, START.isoformat(), END.isoformat()) is None
    session.get.assert_not_called()
    override["mutual_alignment"] = JOINT
    assert mutual_history.reference_history(session, CNY, START.isoformat(), END.isoformat())["points"][1]["close"] == D("3.2")
    assert mutual_history.reference_history(None, CNY, "2025-01-06", "2025-01-07")["points"][0]["close"] == D("3.1")
    assert session.get.call_count == 1


def test_realtime_newer_contradiction_prevents_reviving_old_history(feed):
    session = FETCHER.mutual_session
    assert mutual_history.records(session, CNY)[0]["JZZZL"]
    revised = {**SECONDARY, "2025-01-08": ("1.2060", "1.4160")}
    feed["secondary"] = sina(revised)
    assert hk_mutual.latest(session, CNY)[0].get("PENDING") == "dividend"
    data = mutual_history.records(None, CNY, cache_only=True)
    assert data[0]["PENDING"] == "dividend" and not data[0]["JZZZL"]
    assert mutual_history.verified_dividends(None, CNY, "2025-01-07", END.isoformat()) is None


def test_separate_months_recover_after_timeout_without_crossing_a_gap(feed, monkeypatch):
    from datetime import timedelta

    # 模拟跨月查询的开始与中断，只有一个月可用。新进程仅需补齐未取月份。
    dates = [date(2025, 1, 27) + timedelta(days=d) for d in range(10)]
    prices = {d.isoformat(): "1.00" for d in dates}
    feed["MethodJZ"] = reply(price_rows(prices))
    feed["dividends"] = reply([])
    months = []
    session = FETCHER.mutual_session

    def fetch(session, code, lo, hi, on_request):
        months.append(lo[:7])
        if lo[:7] == "2025-01" and months.count("2025-01") == 1:
            return None
        return {day: (D(nav), D(nav)) for day, nav in prices.items() if lo <= day <= hi}

    monkeypatch.setattr(hk_mutual, "_secondary_window", fetch)
    first = mutual_history.records(session, CNY)
    assert months[-2:] == ["2025-02", "2025-01"]
    assert first[-3].get("PENDING") == "coverage"
    assert first[0]["JZZZL"] == "0.0000"
    monkeypatch.setattr(mutual_history, "_retry", {})
    second = mutual_history.records(session, CNY)
    assert months[-2:] == ["2025-01", "2025-01"]
    assert second[-3]["JZZZL"] == "0.0000"


def test_inflight_revision_and_expired_budget_reject_results(feed, monkeypatch):
    session = FETCHER.mutual_session
    assert not mutual_history.records(session, CNY, deadline=0)
    session.get.assert_not_called()
    original = mutual_history._assemble

    def changed(*args):
        rows = original(*args)
        path = config.DATA_DIR / "hk_mutual" / f"{CNY}.json"
        snapshot = hk_mutual._snapshot(path)
        snapshot["rows"][END.isoformat()] = "1.3012"
        config.save_json_file(path, snapshot)
        return rows

    monkeypatch.setattr(mutual_history, "_assemble", changed)
    assert not mutual_history.records(session, CNY)

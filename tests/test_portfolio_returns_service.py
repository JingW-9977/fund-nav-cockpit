"""`/api/portfolio/returns` 服务编排、缓存与参数契约。"""

import os
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from core import config as core_config
from core.data import DataFetcher, NavHistoryPolicy
from core.portfolio_returns import (
    SCOPE_A_SHARE,
    SCOPE_ALL,
    SCOPE_OVERSEAS,
    nav_series_from_total_return_rows,
)
from web.routes import api_routes
from web.services import official_nav_history as nav_history
from web.services import portfolio_returns_service as service
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()
    with service._TOKEN_MEMO_LOCK:
        service._TOKEN_MEMO.clear()


D = Decimal
DAY_1 = date(2026, 8, 25)
DAY_2 = date(2026, 8, 26)
DAY_3 = date(2026, 8, 27)
DAY_4 = date(2026, 8, 28)


@pytest.fixture(autouse=True)
def _clear_returns_cache():
    service._returns_cache_clear()
    yield
    service._returns_cache_clear()


def _nav(*rows):
    records = [
        {"FSRQ": day.isoformat(), "DWJZ": str(nav), **extra}
        for day, nav, extra in rows
    ]
    return nav_series_from_total_return_rows(
        DataFetcher._build_total_return_series(records)
    )


def _fund(code="000001", *, shares="100", name="测试基金", market_group="A股"):
    return {
        "code": code,
        "name": name,
        "shares": D(shares),
        "cost": D("1"),
        "created": DAY_1.isoformat(),
        "market_group": market_group,
        "history": [
            {"type": "buy", "date": DAY_1.isoformat(), "shares": D(shares)},
        ],
    }


def _position(
    code="000001",
    *,
    total_cost="100",
    pnl_rate="10",
    preview_pnl="5",
    preview_date=DAY_3,
    nav="1.10",
):
    return {
        "code": code,
        "total_cost": D(total_cost),
        "pnl_rate": D(pnl_rate),
        "market_val": D(total_cost) * (D("1") + D(pnl_rate) / D("100")),
        "nav": D(nav),
        "preview_daily_pnl": None if preview_pnl is None else float(D(preview_pnl)),
        "preview_kind": "live" if preview_pnl is not None else "missing",
        "preview_nav_date": preview_date.isoformat() if preview_date is not None else None,
    }


def _patch_inputs(
    monkeypatch,
    funds,
    nav_by_code,
    positions_data,
    *,
    fetch_counter=None,
    fetch_calls=None,
    nav_unavailable=None,
    today=DAY_2,
):
    monkeypatch.setattr(service, "today_bjt", lambda: today)
    monkeypatch.setattr(service, "_funds_view", lambda _store: funds)

    def fetch(*_args, **kwargs):
        if fetch_counter is not None:
            fetch_counter["count"] += 1
        if fetch_calls is not None:
            fetch_calls.append(kwargs)
        return nav_by_code, list(nav_unavailable or ())

    monkeypatch.setattr(service, "_fetch_nav_series", fetch)
    monkeypatch.setattr(service, "get_positions_result", lambda store=None: positions_data)


def test_batch_scopes_share_positions_and_match_single_scope_contract(monkeypatch):
    funds = [_fund(), _fund("000002", market_group="海外")]
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))
    positions = {"positions": [_position(), _position("000002")], "total_rate": 10.0,
                 "preview_as_of": "2026-08-26T15:00:00+08:00", "preview_sell_by_code": {}}
    _patch_inputs(monkeypatch, funds, {fund["code"]: nav for fund in funds}, positions)
    calls = []

    def project(store=None):
        calls.append(1)
        return positions

    monkeypatch.setattr(service, "get_positions_result", project)
    batch = service.get_portfolio_returns_payloads(days=7, store=STORE)
    assert len(calls) == 1
    assert set(batch) == {SCOPE_ALL, SCOPE_A_SHARE, SCOPE_OVERSEAS}
    assert batch[SCOPE_ALL]["summary"] == {
        "period_return": 10.0, "period_pnl": 20.0, "holding_return": 10.0, "precision": "exact",
    }
    assert batch[SCOPE_ALL]["comparison_domain"] == {
        "cumulative_return": {"min": 0.0, "max": 15.0},
        "cumulative_pnl": {"min": 0.0, "max": 30.0},
    }
    for scope, result in batch.items():
        assert result == service.get_portfolio_returns_payload(days=7, scope=scope, store=STORE)


def test_bootstrap_fetches_nav_once_and_matches_every_range_scope(monkeypatch):
    funds = [_fund(), _fund("000002", market_group="海外")]
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}), (DAY_3, D("1.15"), {}))
    positions = {
        "positions": [_position(), _position("000002")],
        "total_rate": 10.0,
        "preview_as_of": "2026-08-27T15:00:00+08:00",
        "preview_sell_by_code": {},
    }
    fetch_counter = {"count": 0}
    _patch_inputs(
        monkeypatch, funds, {fund["code"]: nav for fund in funds}, positions,
        fetch_counter=fetch_counter, today=DAY_3,
    )
    expected = {}
    for period, days in service._BOOTSTRAP_RANGES:
        service._returns_cache_clear()
        key = f"days={days}&period={period}"
        expected[key] = service.get_portfolio_returns_payloads(days=days, period=period, store=STORE)

    service._returns_cache_clear()
    fetch_counter["count"] = 0
    records = [
        {"FSRQ": point.day.isoformat(), "DWJZ": str(point.nav)}
        for point in nav.points
    ]
    def fetch_records(*_args, **_kwargs):
        fetch_counter["count"] += 1
        return {fund["code"]: records for fund in funds}, []
    monkeypatch.setattr(service, "_fetch_nav_records", fetch_records)
    monkeypatch.setattr(
        service, "get_positions_result",
        lambda **_kwargs: pytest.fail("已传 positions_data 时不得重复投影"),
    )
    result = service.get_portfolio_returns_bootstrap(
        store=STORE, positions_data=positions,
    )

    assert result["schema"] == "portfolio_returns_bootstrap_v1"
    assert fetch_counter["count"] == 1
    assert result["ranges"] == expected
    for scoped in result["ranges"].values():
        assert set(scoped) == {SCOPE_ALL, SCOPE_A_SHARE, SCOPE_OVERSEAS}
        for payload in scoped.values():
            assert {"period_return", "period_pnl", "holding_return", "precision"} <= payload["summary"].keys()
            assert "coverage_pct" in payload["points"][-1]
            assert "preview" in payload


def test_bootstrap_deep_page_failure_retries_only_failed_fund_per_window(monkeypatch):
    domestic = _fund("000001")
    overseas = _fund("000002", market_group="海外")
    funds = [domestic, overseas]
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}), (DAY_3, D("1.15"), {}))
    positions = {
        "positions": [_position("000001"), _position("000002")],
        "total_rate": 10.0,
        "preview_as_of": "2026-08-27T15:00:00+08:00",
        "preview_sell_by_code": {},
    }
    _patch_inputs(monkeypatch, funds, {}, positions, today=DAY_3)
    raw = [{"FSRQ": point.day.isoformat(), "DWJZ": str(point.nav)} for point in nav.points]
    monkeypatch.setattr(
        service, "_fetch_nav_records",
        lambda *_args, **_kwargs: ({"000001": raw}, ["000002"]),
    )
    narrow_calls = []

    def fetch_narrow(requested_funds, **kwargs):
        narrow_calls.append(([fund["code"] for fund in requested_funds], kwargs["start"]))
        return {"000002": nav}, []

    monkeypatch.setattr(service, "_fetch_nav_series", fetch_narrow)
    monkeypatch.setattr(
        service, "_official_cache_put",
        lambda *_args, **_kwargs: pytest.fail("bootstrap 不得污染旧单窗缓存"),
    )

    result = service.get_portfolio_returns_bootstrap(store=STORE)

    assert len(narrow_calls) == len(service._BOOTSTRAP_RANGES)
    assert all(codes == ["000002"] for codes, _start in narrow_calls)
    short = result["ranges"]["days=7&period=days"]
    assert short[SCOPE_A_SHARE]["quality"]["nav_unavailable_codes"] == []
    assert short[SCOPE_OVERSEAS]["quality"]["nav_unavailable_codes"] == []


def test_bootstrap_retries_acquired_but_empty_window_per_fund(monkeypatch):
    """宽抓有记录但裁窗为空时，只按旧窄窗契约补取该基金。"""
    domestic = _fund("000001")
    overseas = _fund("000002", market_group="海外")
    funds = [domestic, overseas]
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}), (DAY_3, D("1.15"), {}))
    positions = {
        "positions": [_position("000001"), _position("000002")],
        "total_rate": 10.0,
        "preview_as_of": "2026-08-27T15:00:00+08:00",
        "preview_sell_by_code": {},
    }
    _patch_inputs(monkeypatch, funds, {}, positions, today=DAY_3)
    valid = [{"FSRQ": point.day.isoformat(), "DWJZ": str(point.nav)} for point in nav.points]
    monkeypatch.setattr(
        service, "_fetch_nav_records",
        lambda *_args, **_kwargs: ({"000001": valid, "000002": [{"FSRQ": "bad-date", "DWJZ": "1"}]}, []),
    )
    calls = []

    def fetch_narrow(requested_funds, **kwargs):
        calls.append([fund["code"] for fund in requested_funds])
        return {"000002": nav}, []

    monkeypatch.setattr(service, "_fetch_nav_series", fetch_narrow)
    result = service.get_portfolio_returns_bootstrap(store=STORE)

    assert calls and all(codes == ["000002"] for codes in calls)
    for scoped in result["ranges"].values():
        assert scoped[SCOPE_A_SHARE]["quality"]["nav_unavailable_codes"] == []
        assert scoped[SCOPE_OVERSEAS]["quality"]["nav_unavailable_codes"] == []


def test_bootstrap_propagates_expired_nav_cache_refresh_failure(tmp_path, monkeypatch):
    """磁盘官净超过 300 秒且上游失败时，各期间必须明确标记 unavailable。"""
    store = FakeStore(root=tmp_path)
    fund = _fund()
    positions = {
        "positions": [_position()],
        "total_rate": 10.0,
        "preview_as_of": None,
        "preview_sell_by_code": {},
    }
    now = {"value": 1000.0}
    raw = [
        {"FSRQ": DAY_3.isoformat(), "DWJZ": "1.15"},
        {"FSRQ": DAY_2.isoformat(), "DWJZ": "1.10"},
        {"FSRQ": DAY_1.isoformat(), "DWJZ": "1.00"},
    ]
    monkeypatch.setattr(service.time, "time", lambda: now["value"])
    monkeypatch.setattr(service, "today_bjt", lambda: DAY_3)
    monkeypatch.setattr(service, "_funds_view", lambda _store: [fund])
    monkeypatch.setattr(service, "get_positions_result", lambda store=None: positions)
    monkeypatch.setattr(service.FETCHER, "get_nav_full", lambda *_args, **_kwargs: list(raw))
    ytd_pages = service._nav_max_pages(date(DAY_3.year, 1, 1), DAY_3)
    service._fetch_nav_records(
        [fund], max_pages=ytd_pages, require_complete=True, store=store,
    )
    now["value"] += nav_history._NAV_DISK_CACHE_TTL_SEC + 1
    refresh_calls = []

    def fail_refresh(_code, **kwargs):
        refresh_calls.append(kwargs)
        return []

    monkeypatch.setattr(service.FETCHER, "get_nav_full", fail_refresh)

    result = service.get_portfolio_returns_bootstrap(store=store)

    # 历史官净刷新走专用请求策略(超时 / 有限重试 / 总预算)，其余调用参数不变。
    assert isinstance(refresh_calls[0].pop("policy"), NavHistoryPolicy)
    assert refresh_calls[0] == {
        "max_pages": 2,
        "require_complete": True,
        "cache_result": False,
        "skip_cache_read": True,
    }
    for scoped in result["ranges"].values():
        assert scoped[SCOPE_ALL]["quality"]["nav_unavailable_codes"] == ["000001"]


def test_payload_exposes_official_curve_and_separate_preview(monkeypatch):
    fund = _fund()
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))
    positions = {
        "positions": [_position()],
        "total_rate": 10.0,
        "preview_as_of": "2026-08-26T15:00:00+08:00",
        "preview_sell_by_code": {},
    }
    _patch_inputs(monkeypatch, [fund], {"000001": nav}, positions)

    payload = service.get_portfolio_returns_payload(days=7, scope=SCOPE_ALL, store=STORE)

    assert payload["formula_version"] == "portfolio_twr_official_v1"
    assert payload["as_of"] == DAY_2.isoformat()
    assert payload["coverage_thresholds"] == {
        "official_min_pct": 95.0,
        "partial_min_pct": 80.0,
    }
    assert payload["summary"] == {
        "period_return": 10.0,
        "period_pnl": 10.0,
        "precision": "exact",
        "holding_return": 10.0,
    }
    official = payload["points"][-1]
    assert official["quality"] == "official"
    assert official["daily_return"] == 10.0
    assert official["closing_exposure"] == 110.0
    assert "covered_through_by_code" not in official
    assert "preview_covered_through_by_code" not in payload
    assert payload["preview"] == {
        "date": DAY_3.isoformat(),
        "base_date": DAY_2.isoformat(),
        "base_quality": "official",
        "base_exposure": 110.0,
        "base_age_days": 1,
        "as_of": "2026-08-26T15:00:00+08:00",
        "daily_return": pytest.approx(4.545455),
        "cumulative_return": 15.0,
        "daily_pnl": 5.0,
        "cumulative_pnl": 15.0,
        "quality": "estimated",
        "contribution_count": 1,
        "missing_count": 0,
        "deduplicated_count": 0,
        "mixed_nav_dates": False,
    }
    assert payload["comparison_domain"] == {
        "cumulative_return": {"min": 0.0, "max": 15.0},
        "cumulative_pnl": {"min": 0.0, "max": 15.0},
    }
    assert payload["fingerprints"]["transactions"].startswith("sha256:")
    assert payload["fingerprints"]["nav_data"].startswith("sha256:")


def test_preview_already_covered_by_official_curve_is_not_added_twice(monkeypatch):
    fund = _fund()
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))
    positions = {
        "positions": [_position(preview_pnl="10", preview_date=DAY_2)],
        "total_rate": 10.0,
        "preview_as_of": "2026-08-26T20:00:00+08:00",
        "preview_sell_by_code": {
            "000001": {"amount": D("2"), "kind": "official", "nav_date": DAY_2.isoformat()},
        },
    }
    _patch_inputs(monkeypatch, [fund], {"000001": nav}, positions)

    payload = service.get_portfolio_returns_payload(days=7, store=STORE)

    assert payload["summary"]["period_pnl"] == 10.0
    assert payload["preview"] is None


def test_preview_with_missing_target_date_is_not_guessed_as_today(monkeypatch):
    fund = _fund()
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))
    position = _position(preview_pnl="5", preview_date=None)
    position["preview_kind"] = "live"
    positions = {
        "positions": [position],
        "total_rate": 10.0,
        "preview_as_of": "2026-08-26T20:00:00+08:00",
        "preview_sell_by_code": {},
    }
    _patch_inputs(monkeypatch, [fund], {"000001": nav}, positions)

    preview = service.get_portfolio_returns_payload(days=7, store=STORE)["preview"]

    assert preview is not None
    assert preview["date"] == DAY_2.isoformat()
    assert preview["base_quality"] == "official"
    assert preview["base_exposure"] == 110.0
    assert preview["base_age_days"] == 0
    assert preview["daily_pnl"] is None
    assert preview["cumulative_pnl"] is None
    assert preview["contribution_count"] == 0
    assert preview["missing_count"] == 1


def test_preview_with_different_market_nav_dates_is_explicitly_marked(monkeypatch):
    funds = [
        _fund("000001", shares="100", market_group="A股"),
        _fund("000002", shares="50", name="全球基金(QDII)", market_group="海外"),
    ]
    nav_by_code = {
        "000001": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
        "000002": _nav((DAY_1, 2, {}), (DAY_2, D("2.10"), {})),
    }
    positions = {
        "positions": [
            _position("000001", preview_pnl="5", preview_date=DAY_3),
            _position("000002", preview_pnl="3", preview_date=DAY_4),
        ],
        "total_rate": 10.0,
        "preview_as_of": "2026-08-27T08:00:00+08:00",
        "preview_sell_by_code": {},
    }
    _patch_inputs(monkeypatch, funds, nav_by_code, positions)

    preview = service.get_portfolio_returns_payload(days=7, store=STORE)["preview"]

    assert preview is not None
    assert preview["date"] == DAY_4.isoformat()
    assert preview["base_age_days"] == 2
    assert preview["daily_pnl"] == 8.0
    assert preview["contribution_count"] == 2
    assert preview["mixed_nav_dates"] is True


@pytest.mark.parametrize("weight", [70, 90, 98])
def test_mutual_gap_limits_one_day_without_stopping_cumulative_or_preview(monkeypatch, weight):
    # 互认除息当日只有单位净值，不能把 10% 的跌幅当亏损。次日含息收益已核实，续计 5%。
    code = "968998"
    funds = [_fund(shares=str(weight)), _fund(code, shares=str(100 - weight), market_group="海外")]
    navs = {
        "000001": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}), (DAY_3, D("1.20"), {})),
        code: nav_series_from_total_return_rows([
            {"date": DAY_1.isoformat(), "_nav_decimal": D(1), "wealth": D(1), "_segment": 0},
            {"date": DAY_2.isoformat(), "_nav_decimal": D(".90"), "wealth": D(1), "_segment": 1},
            {"date": DAY_3.isoformat(), "_nav_decimal": D(".945"), "wealth": D("1.05"), "_segment": 1},
        ]),
    }
    positions = {"positions": [
        _position(preview_pnl="2", preview_date=DAY_4),
        _position(code, preview_pnl="1", preview_date=DAY_4),
    ]}
    _patch_inputs(monkeypatch, funds, navs, positions, today=DAY_3)
    result = service.get_portfolio_returns_payloads(days=7, store=STORE)
    ordinary, overseas, mixed = (result[key] for key in (SCOPE_A_SHARE, SCOPE_OVERSEAS, SCOPE_ALL))
    assert ordinary["quality"]["mutual_gap_dates"] == []
    assert ordinary["points"][1]["quality"] == "official"
    assert overseas["points"][1]["daily_pnl"] is None
    assert overseas["points"][1]["cumulative_return"] is None
    assert overseas["summary"]["period_return"] == 5
    assert overseas["preview"]["daily_pnl"] == 1
    assert mixed["quality"]["mutual_gap_dates"] == [DAY_2.isoformat()]
    assert mixed["quality"]["mutual_gap_codes"] == [code]
    assert mixed["quality"]["degraded_reasons"] == {code: "mutual_return_unverified"}
    gap = mixed["points"][1]
    assert gap["coverage_pct"] == weight
    assert gap["quality"] == ("partial" if weight >= 80 else "unavailable")
    assert gap["daily_return"] == (weight / 10 if weight >= 80 else None)
    expected = D(weight) * D(".2") + D(100 - weight) * D(".045")
    assert mixed["points"][-1]["quality"] == "official"
    assert mixed["as_of"] == DAY_3.isoformat()
    assert mixed["summary"]["period_pnl"] == float(expected)
    assert mixed["preview"]["base_date"] == DAY_3.isoformat()
    assert mixed["preview"]["cumulative_pnl"] == float(expected + 3)


def test_cash_flow_nav_missing_survives_an_earlier_mutual_gap(monkeypatch):
    code = "968998"
    mutual = _fund(code, shares="10", market_group="海外")
    mutual["history"].append({"date": DAY_4.isoformat(), "type": "buy", "shares": D(5)})
    mutual["shares"] = D(15)
    navs = {
        "000001": _nav(*[(day, 1, {}) for day in (DAY_1, DAY_2, DAY_3, DAY_4)]),
        code: nav_series_from_total_return_rows([
            {"date": DAY_1.isoformat(), "_nav_decimal": D(1), "wealth": D(1), "_segment": 0},
            {"date": DAY_2.isoformat(), "_nav_decimal": D(".90"), "wealth": D(1), "_segment": 1},
            {"date": DAY_3.isoformat(), "_nav_decimal": D(".99"), "wealth": D("1.10"), "_segment": 1},
        ]),
    }
    _patch_inputs(monkeypatch, [_fund(), mutual], navs, {"positions": []}, today=DAY_4)
    data = service.get_portfolio_returns_payloads(days=7, store=STORE)
    for scope in (SCOPE_ALL, SCOPE_OVERSEAS):
        quality = data[scope]["quality"]
        assert quality["degraded_reasons"] == {code: "cash_flow_nav_missing"}
        assert quality["mutual_gap_codes"] == [code]
        assert quality["mutual_gap_dates"] == [DAY_2.isoformat()]
        assert data[scope]["points"][-1]["cumulative_pnl"] is None
    assert data[SCOPE_A_SHARE]["quality"]["mutual_gap_codes"] == []


def test_preview_after_latest_mutual_gap_keeps_covered_ordinary_contribution_once(monkeypatch):
    code = "968998"
    funds = [_fund(shares="90"), _fund(code, shares="10", market_group="海外")]
    navs = {
        "000001": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
        code: nav_series_from_total_return_rows([
            {"date": DAY_1.isoformat(), "_nav_decimal": D(1), "wealth": D(1), "_segment": 0},
            {"date": DAY_2.isoformat(), "_nav_decimal": D(".90"), "wealth": D(1), "_segment": 1},
        ]),
    }
    positions = {"positions": [
        _position(preview_pnl="9", preview_date=DAY_2),
        _position(code, preview_pnl="1", preview_date=DAY_3),
    ]}
    _patch_inputs(monkeypatch, funds, navs, positions)
    mixed = service.get_portfolio_returns_payloads(days=7, store=STORE)[SCOPE_ALL]
    assert mixed["points"][-1]["cumulative_pnl"] == 9
    assert mixed["preview"]["base_quality"] == "partial"
    assert mixed["preview"]["base_exposure"] == 108
    assert mixed["preview"]["deduplicated_count"] == 1
    assert mixed["preview"]["daily_pnl"] == 1
    assert mixed["preview"]["cumulative_pnl"] == 10

    # 持仓接口先于历史抓取，旧预估若恰好属于这个待核日，历史曲线不将它接回。
    positions["positions"][1] = _position(code, preview_pnl="999", preview_date=DAY_2)
    mixed = service.get_portfolio_returns_payloads(days=7, store=STORE)[SCOPE_ALL]
    assert mixed["preview"]["daily_pnl"] is mixed["preview"]["cumulative_pnl"] is None
    assert mixed["preview"]["missing_count"] == 1
    assert "mutual_gap_days_by_code" not in str(mixed)


def test_preview_extends_last_partial_point_without_dropping_or_double_counting(monkeypatch):
    funds = [
        _fund("A", shares="80", market_group="A股"),
        _fund("B", shares="20", name="全球基金(QDII)", market_group="海外"),
    ]
    nav_by_code = {
        "A": _nav(
            (DAY_1, 1, {}),
            (DAY_2, 1, {}),
            (DAY_3, D("1.10"), {}),
        ),
        "B": _nav((DAY_1, 1, {}), (DAY_2, 1, {})),
    }
    positions = {
        "positions": [
            _position("A", total_cost="80", pnl_rate="10", preview_pnl="2", preview_date=DAY_4),
            _position("B", total_cost="20", pnl_rate="0", preview_pnl="3", preview_date=DAY_3),
        ],
        "total_rate": 8.0,
        "preview_as_of": "2026-08-28T14:30:00+08:00",
        "preview_sell_by_code": {
            # A 在 partial 基点 DAY_3 已有官净贡献，这一份同目标日调整必须去重。
            "A": {"amount": D("1"), "kind": "official", "nav_date": DAY_3.isoformat()},
        },
    }
    _patch_inputs(
        monkeypatch,
        funds,
        nav_by_code,
        positions,
        today=DAY_3,
    )

    payload = service.get_portfolio_returns_payload(days=7, store=STORE)
    preview = payload["preview"]

    assert payload["as_of"] == DAY_2.isoformat()
    assert payload["summary"]["period_pnl"] == 0.0
    assert payload["points"][-1]["quality"] == "partial"
    assert payload["points"][-1]["cumulative_pnl"] == 8.0
    assert preview is not None
    assert preview["base_date"] == DAY_3.isoformat()
    assert preview["base_quality"] == "partial"
    assert preview["base_exposure"] == 108.0
    assert preview["base_age_days"] == 1
    assert preview["daily_pnl"] == 5.0
    assert preview["cumulative_pnl"] == 13.0
    assert preview["cumulative_return"] == 13.0
    assert preview["contribution_count"] == 2
    assert preview["deduplicated_count"] == 1


def test_preview_deduplicates_older_code_return_already_in_partial_base(monkeypatch):
    funds = [
        _fund("A", shares="80", market_group="A股"),
        _fund("B", shares="20", name="全球基金(QDII)", market_group="海外"),
    ]
    nav_by_code = {
        "A": _nav(
            (DAY_1, 1, {}),
            (DAY_2, 1, {}),
            (DAY_3, D("1.10"), {}),
        ),
        "B": _nav((DAY_1, 1, {}), (DAY_2, 1, {})),
    }
    positions = {
        "positions": [
            _position("A", total_cost="80", pnl_rate="10", preview_pnl="2", preview_date=DAY_4),
            # B 的 DAY_2 收益已进入 DAY_3 partial 累计链，不能因 B 在 DAY_3
            # 没有官净就把该 official echo 再计一次。
            _position("B", total_cost="20", pnl_rate="0", preview_pnl="3", preview_date=DAY_2),
        ],
        "total_rate": 8.0,
        "preview_as_of": "2026-08-28T14:30:00+08:00",
        "preview_sell_by_code": {},
    }
    _patch_inputs(monkeypatch, funds, nav_by_code, positions, today=DAY_3)

    payload = service.get_portfolio_returns_payload(days=7, store=STORE)
    preview = payload["preview"]

    assert payload["points"][-1]["quality"] == "partial"
    assert payload["points"][-1]["cumulative_pnl"] == 8.0
    assert preview is not None
    assert preview["base_date"] == DAY_3.isoformat()
    assert preview["daily_pnl"] == 2.0
    assert preview["cumulative_pnl"] == 10.0
    assert preview["contribution_count"] == 1
    assert preview["deduplicated_count"] == 1


def test_preview_date_never_folds_left_of_request_or_partial_base(monkeypatch):
    funds = [
        _fund("A", shares="80", market_group="A股"),
        _fund("B", shares="20", name="全球基金(QDII)", market_group="海外"),
    ]
    nav_by_code = {
        "A": _nav((DAY_1, 1, {}), (DAY_2, 1, {}), (DAY_3, D("1.10"), {})),
    }
    positions = {
        "positions": [
            _position("A", total_cost="80", preview_pnl=None, preview_date=None),
            # B 从未进入官方累计链，这笔较旧 target 仍可补金额，但图上预估点
            # 必须落在请求日，不能从 DAY_3 partial 基点向 DAY_2 左折。
            _position(
                "B",
                total_cost="20",
                nav="1",
                preview_pnl="3",
                preview_date=DAY_2,
            ),
        ],
        "total_rate": 8.0,
        "preview_as_of": "2026-08-28T14:30:00+08:00",
        "preview_sell_by_code": {},
    }
    _patch_inputs(
        monkeypatch,
        funds,
        nav_by_code,
        positions,
        nav_unavailable=["B"],
        today=DAY_4,
    )

    preview = service.get_portfolio_returns_payload(days=7, store=STORE)["preview"]

    assert preview is not None
    assert preview["base_date"] == DAY_3.isoformat()
    assert preview["date"] == DAY_4.isoformat()
    assert preview["base_age_days"] == 1
    assert preview["daily_pnl"] == 3.0


def test_nav_fetch_failure_uses_position_official_nav_for_coverage(monkeypatch):
    funds = [
        _fund("A", shares="99", market_group="A股"),
        _fund("B", shares="1", name="全球基金(QDII)", market_group="海外"),
    ]
    nav_by_code = {
        "A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
    }
    positions = {
        "positions": [
            _position("A", total_cost="99", nav="1.10", preview_pnl=None, preview_date=None),
            _position("B", total_cost="1", nav="1", preview_pnl=None, preview_date=None),
        ],
        "total_rate": 9.9,
        "preview_as_of": None,
        "preview_sell_by_code": {},
    }
    _patch_inputs(
        monkeypatch,
        funds,
        nav_by_code,
        positions,
        nav_unavailable=["B"],
    )

    payload = service.get_portfolio_returns_payload(days=7, store=STORE)
    point = payload["points"][-1]

    assert point["quality"] == "official"
    assert point["coverage_pct"] == 99.0
    assert point["actual_exposure"] == 100.0
    assert point["covered_exposure"] == 99.0
    assert payload["quality"]["precision"] == "inferred"
    assert payload["quality"]["nav_unavailable_codes"] == ["B"]
    assert payload["quality"]["degraded_reasons"]["B"] == (
        "nav_history_unavailable_fallback_exposure"
    )


def test_market_scopes_share_calendar_and_reconcile_daily_pnl(monkeypatch):
    funds = [
        _fund("000001", shares="100", market_group="A股"),
        _fund(
            "000002",
            shares="50",
            name="全球基金(QDII)",
            market_group="海外",
        ),
    ]
    nav_by_code = {
        "000001": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
        "000002": _nav((DAY_1, 2, {}), (DAY_2, D("2.20"), {})),
    }
    positions = {
        "positions": [
            _position("000001", total_cost="100", pnl_rate="10"),
            _position("000002", total_cost="100", pnl_rate="20"),
        ],
        "total_rate": 15.0,
        "preview_as_of": "2026-08-26T15:00:00+08:00",
        "preview_sell_by_code": {},
    }
    counter = {"count": 0}
    _patch_inputs(monkeypatch, funds, nav_by_code, positions, fetch_counter=counter)

    combined = service.get_portfolio_returns_payload(days=7, scope=SCOPE_ALL, store=STORE)
    domestic = service.get_portfolio_returns_payload(days=7, scope=SCOPE_A_SHARE, store=STORE)
    overseas = service.get_portfolio_returns_payload(days=7, scope=SCOPE_OVERSEAS, store=STORE)

    assert counter["count"] == 1
    assert [point["date"] for point in domestic["points"]] == [
        point["date"] for point in overseas["points"]
    ]
    assert combined["points"][-1]["daily_pnl"] == (
        domestic["points"][-1]["daily_pnl"] + overseas["points"][-1]["daily_pnl"]
    )
    assert domestic["summary"]["holding_return"] == 10.0
    assert overseas["summary"]["holding_return"] == 20.0
    assert combined["comparison_domain"] == domestic["comparison_domain"]
    assert combined["comparison_domain"] == overseas["comparison_domain"]


def test_market_bucket_projection_allocates_one_cent_rounding_residual(monkeypatch):
    funds = [
        _fund("000001", shares="1", market_group="A股"),
        _fund("000002", shares="1", name="全球基金(QDII)", market_group="海外"),
    ]
    nav_by_code = {
        "000001": _nav((DAY_1, 1, {}), (DAY_2, D("1.005"), {})),
        "000002": _nav((DAY_1, 1, {}), (DAY_2, D("1.005"), {})),
    }
    positions = {
        "positions": [
            _position("000001", preview_pnl=None, preview_date=None),
            _position("000002", preview_pnl=None, preview_date=None),
        ],
        "total_rate": 0.5,
        "preview_as_of": None,
        "preview_sell_by_code": {},
    }
    _patch_inputs(monkeypatch, funds, nav_by_code, positions)

    combined = service.get_portfolio_returns_payload(days=7, scope=SCOPE_ALL, store=STORE)
    domestic = service.get_portfolio_returns_payload(days=7, scope=SCOPE_A_SHARE, store=STORE)
    overseas = service.get_portfolio_returns_payload(days=7, scope=SCOPE_OVERSEAS, store=STORE)

    combined_point = combined["points"][-1]
    domestic_point = domestic["points"][-1]
    overseas_point = overseas["points"][-1]
    assert combined_point["daily_pnl"] == 0.01
    assert combined_point["daily_pnl"] == (
        domestic_point["daily_pnl"] + overseas_point["daily_pnl"]
    )
    assert combined_point["cumulative_pnl"] == (
        domestic_point["cumulative_pnl"] + overseas_point["cumulative_pnl"]
    )
    assert combined["summary"]["period_pnl"] == (
        domestic["summary"]["period_pnl"] + overseas["summary"]["period_pnl"]
    )


def test_official_cache_is_invalidated_when_current_shares_change(monkeypatch):
    fund = _fund()
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))
    positions = {
        "positions": [_position()],
        "total_rate": 10.0,
        "preview_as_of": None,
        "preview_sell_by_code": {},
    }
    counter = {"count": 0}
    _patch_inputs(monkeypatch, [fund], {"000001": nav}, positions, fetch_counter=counter)

    first = service.get_portfolio_returns_payload(days=7, store=STORE)
    second = service.get_portfolio_returns_payload(days=7, store=STORE)
    fund["shares"] = D("101")
    third = service.get_portfolio_returns_payload(days=7, store=STORE)

    assert counter["count"] == 2
    assert first["fingerprints"]["transactions"] == second["fingerprints"]["transactions"]
    assert third["fingerprints"]["transactions"] != first["fingerprints"]["transactions"]


def test_transaction_fingerprint_distinguishes_missing_and_invalid_container():
    missing = _fund()
    missing.pop("history")
    invalid = dict(missing)
    invalid["history"] = None
    scopes = {missing["code"]: SCOPE_A_SHARE}

    assert service._transaction_fingerprint([missing], scopes) != (
        service._transaction_fingerprint([invalid], scopes)
    )


def test_window_fetch_is_page_limited_but_strict_about_partial_failures(monkeypatch):
    fund = _fund()
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))
    positions = {
        "positions": [_position()],
        "total_rate": 10.0,
        "preview_as_of": None,
        "preview_sell_by_code": {},
    }
    fetch_calls = []
    _patch_inputs(
        monkeypatch,
        [fund],
        {"000001": nav},
        positions,
        fetch_calls=fetch_calls,
    )

    service.get_portfolio_returns_payload(days=7, store=STORE)

    # 历史官净窄窗取数同样带专用请求策略(超时 / 有限重试 / 总预算)。
    assert len(fetch_calls) == 1
    assert isinstance(fetch_calls[0].pop("policy"), NavHistoryPolicy)
    assert fetch_calls == [{
        "max_pages": 3,
        "require_complete": True,
        "start": date(2026, 8, 19),
        "end": DAY_2,
    }]


def test_nav_slice_and_fingerprint_ignore_oversized_shared_cache_history():
    baseline = date(2026, 8, 24)
    short_records = [
        {"FSRQ": baseline.isoformat(), "DWJZ": "0.99"},
        {"FSRQ": DAY_1.isoformat(), "DWJZ": "1"},
        {"FSRQ": DAY_2.isoformat(), "DWJZ": "1.10"},
    ]
    oversized_records = [
        {"FSRQ": date(2025, 1, 1).isoformat(), "DWJZ": "0.50"},
        *short_records,
    ]

    sliced_short = service._slice_nav_records(short_records, start=DAY_1, end=DAY_2)
    sliced_oversized = service._slice_nav_records(oversized_records, start=DAY_1, end=DAY_2)

    assert sliced_short == sliced_oversized
    short = nav_series_from_total_return_rows(DataFetcher._build_total_return_series(sliced_short))
    oversized = nav_series_from_total_return_rows(
        DataFetcher._build_total_return_series(sliced_oversized)
    )
    assert service._nav_fingerprint(["A"], {"A": short}, {}) == (
        service._nav_fingerprint(["A"], {"A": oversized}, {})
    )


def test_failed_official_build_releases_singleflight_key(monkeypatch):
    fund = _fund()
    positions = {
        "positions": [_position()],
        "total_rate": 0.0,
        "preview_as_of": None,
        "preview_sell_by_code": {},
    }
    monkeypatch.setattr(service, "today_bjt", lambda: DAY_2)
    monkeypatch.setattr(service, "_funds_view", lambda _store: [fund])
    monkeypatch.setattr(service, "get_positions_result", lambda store=None: positions)
    monkeypatch.setattr(
        service,
        "_build_official_bundle",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("boom")),
    )

    with pytest.raises(RuntimeError, match="boom"):
        service.get_portfolio_returns_payload(days=7, store=STORE)

    assert service._OFFICIAL_KEY_LOCKS == {}


def test_expired_cache_entry_does_not_pin_singleflight_lock_after_failure():
    key = ("expired",)
    service._OFFICIAL_CACHE[key] = {
        "ts": time.monotonic() - service._OFFICIAL_CACHE_TTL_SEC - 1,
        "bundle": {"stale": True},
    }

    assert service._official_cache_get(key) is None
    assert key not in service._OFFICIAL_KEY_LOCKS
    with pytest.raises(RuntimeError, match="boom"):
        with service._official_key_lock(key):
            raise RuntimeError("boom")

    assert key not in service._OFFICIAL_CACHE
    assert key not in service._OFFICIAL_KEY_LOCKS


def test_coverage_projection_floors_instead_of_rounding_into_official_threshold():
    serialized = service._serialize_official({
        "formula_version": "portfolio_twr_official_v1",
        "scope": SCOPE_ALL,
        "period_start": DAY_1.isoformat(),
        "period_complete": True,
        "official_as_of": None,
        "summary": {"period_return": None, "period_pnl": None, "precision": "exact"},
        "points": [{
            "date": DAY_2.isoformat(),
            "interval_start": DAY_1.isoformat(),
            "daily_return": D("1"),
            "cumulative_return": D("1"),
            "daily_pnl": D("1"),
            "cumulative_pnl": D("1"),
            "actual_exposure": D("100"),
            "covered_exposure": D("94.995"),
            "closing_exposure": D("100"),
            "coverage_pct": D("94.995"),
            "quality": "partial",
            "precision": "exact",
            "events": [],
        }],
        "degraded_codes": [],
        "degraded_reasons": {},
    })

    assert serialized["points"][0]["coverage_pct"] == 94.99


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"days": 365}, "unsupported days"),
        ({"scope": "us"}, "unsupported scope"),
        ({"period": "month"}, "unsupported period"),
    ],
)
def test_service_rejects_unknown_query_values(kwargs, message):
    with pytest.raises(ValueError, match=message):
        service.get_portfolio_returns_payload(**kwargs, store=STORE)


def test_route_forwards_valid_query_and_maps_value_error_to_422(monkeypatch):
    captured = {}

    def valid(**kwargs):
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(api_routes, "get_portfolio_returns_payload", valid)
    assert api_routes.api_portfolio_returns(
        days=30,
        scope="overseas",
        period="ytd",
        user="tester",
        store=None,
    ) == {"ok": True}
    assert captured == {"days": 30, "scope": "overseas", "period": "ytd", "store": None}

    monkeypatch.setattr(
        api_routes,
        "get_portfolio_returns_payload",
        lambda **_kwargs: (_ for _ in ()).throw(ValueError("unsupported scope: bad")),
    )
    with pytest.raises(HTTPException) as exc_info:
        api_routes.api_portfolio_returns(
            days=30,
            scope="bad",
            period="days",
            user="tester",
            store=None,
        )
    assert exc_info.value.status_code == 422


def _token_store(root: Path, username: str = "tester"):
    root.mkdir(parents=True, exist_ok=True)
    funds_file = root / "funds.json"
    history_file = root / ".fc_portfolio_history.json"
    user_cache_file = root / "user_cache.json"
    funds_file.write_bytes(b'{"funds":[]}')
    history_file.write_bytes(b'{"history":[]}')
    user_cache_file.write_bytes(b'{"_schema_version":"1.0","funds":{}}')
    return SimpleNamespace(
        username=username,
        root=root,
        funds_file=funds_file,
        history_file=history_file,
        user_cache_file=user_cache_file,
    )


def test_cache_token_follows_the_official_market_evidence(tmp_path, monkeypatch):
    """v1.16.0 复审 B:收益曲线按「A股 / 海外」分桶,分桶取决于正式资料里的官方市场证据;
    资料改了归属而持仓文件没变时,浏览器收益缓存的令牌也得变。"""
    import json

    from core.valuation import market_facts, profile

    official_cache = tmp_path / "quant_engine_cache.json"
    official_cache.write_bytes(b'{"_version":"5.1","028663":{"actual":{"nav":1}}}')
    monkeypatch.setattr(core_config, "CACHE_FILE", official_cache)
    monkeypatch.setattr(core_config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(service, "require_store", lambda store: store)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 11, 17))
    monkeypatch.setattr(service.dashboard_identity, "fund_codes", lambda store: ["028663", "510300"])
    store = _token_store(tmp_path / "alice", "alice")

    def write(funds):
        (tmp_path / "valuation_profile.json").write_text(json.dumps({
            "schema": 1, "updated_at": "2026-11-17T00:00:00Z", "rules": profile.RULES_VERSION, "funds": {
                code: {"name": code, "facts": body, "fetched_at": "", "allocation_fetched_at": "", "classified_on": "",
                       "result": {"decision": profile.DECISION_PENDING, "dims": {}}} for code, body in funds.items()},
        }), encoding="utf-8")
        market_facts._reset_cache()

    market_facts._reset_cache()
    try:
        before = service.get_portfolio_returns_cache_token(user="alice", store=store)["data_token"]
        write({"028663": {"ftype": "指数型-股票", "index_name": "恒生A股电网设备指数", "holdings": {"stocks": []}}})
        changed = service.get_portfolio_returns_cache_token(user="alice", store=store)["data_token"]
        assert changed != before
        write({"028663": {"ftype": "指数型-股票", "index_name": "恒生A股电网设备指数", "holdings": {"stocks": []}},
               "999999": {"ftype": "QDII-商品", "index_name": "", "holdings": {"stocks": []}}})
        assert service.get_portfolio_returns_cache_token(user="alice", store=store)["data_token"] == changed, \
            "别的基金的资料更新不影响这个账户的令牌"
    finally:
        market_facts._reset_cache()


def test_cache_token_isolates_account_and_tracks_exact_local_fact_bytes(tmp_path, monkeypatch):
    official_cache = tmp_path / "quant_engine_cache.json"
    official_cache.write_bytes(b'{"_version":"5.1","000001":{"actual":{"nav":1}}}')
    monkeypatch.setattr(core_config, "CACHE_FILE", official_cache)
    monkeypatch.setattr(service, "require_store", lambda store: store)
    first_store = _token_store(tmp_path / "alice", "alice")
    second_store = _token_store(tmp_path / "bob", "bob")

    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 24))
    first = service.get_portfolio_returns_cache_token(user="alice", store=first_store)
    assert first["account"] != service.get_portfolio_returns_cache_token(user="bob", store=second_store)["account"]

    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 25))
    assert service.get_portfolio_returns_cache_token(user="alice", store=first_store)["data_token"] != first["data_token"]
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 24))
    first = service.get_portfolio_returns_cache_token(user="alice", store=first_store)

    for target, replacement in (
        (first_store.funds_file, b'{"funds":[{"code":"000001"}]}'),
        (first_store.history_file, b'{"history":[{"date":"2026-01-01"}]}'),
        (first_store.user_cache_file, b'{"_schema_version":"1.0","funds":{"000001":{"buy_ljjz_map":{"2026-01-01":{"ljjz":"1"}}}}}'),
        (official_cache, b'{"_version":"5.1","000001":{"actual":{"nav":2}}}'),
    ):
        before = service.get_portfolio_returns_cache_token(user="alice", store=first_store)
        stamp = target.stat()
        target.write_bytes(replacement)
        # The token memo uses stat identity; tmpfs can preserve timestamps for
        # a rapid in-place write with the same byte count.
        os.utime(target, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
        after = service.get_portfolio_returns_cache_token(user="alice", store=first_store)
        assert after["data_token"] != before["data_token"]

    before_intraday = service.get_portfolio_returns_cache_token(user="alice", store=first_store)
    first_store.user_cache_file.write_bytes(
        b'{"_schema_version":"1.0","funds":{"000001":{"buy_ljjz_map":{"2026-01-01":{"ljjz":"1"}},'
        b'"intraday_pnl_snapshot":{"pnl":"99"}}}}'
    )
    assert service.get_portfolio_returns_cache_token(
        user="alice", store=first_store,
    )["data_token"] == before_intraday["data_token"]

    before_estimate = service.get_portfolio_returns_cache_token(user="alice", store=first_store)
    official_cache.write_bytes(
        b'{"_version":"5.1","000001":{"actual":{"nav":2},"pending_estimates":[1,2,3]}}',
    )
    assert service.get_portfolio_returns_cache_token(user="alice", store=first_store)["data_token"] == before_estimate["data_token"]


def test_cache_token_does_not_build_returns_or_fetch_nav(tmp_path, monkeypatch):
    official_cache = tmp_path / "quant_engine_cache.json"
    official_cache.write_bytes(b"{}")
    monkeypatch.setattr(core_config, "CACHE_FILE", official_cache)
    monkeypatch.setattr(service, "require_store", lambda store: store)
    monkeypatch.setattr(service, "_build_official_bundle", lambda *_args, **_kwargs: pytest.fail("不应构建收益"))
    monkeypatch.setattr(service.FETCHER, "get_nav_full", lambda *_args, **_kwargs: pytest.fail("不应抓取 NAV"))

    token = service.get_portfolio_returns_cache_token(
        user="tester",
        store=_token_store(tmp_path / "tester"),
    )
    assert token["schema"] == "portfolio_returns_cache_token_v1"
    assert token["exact_revalidate_after_seconds"] == 21600


def test_file_token_memo_uses_stat_and_detects_same_size_write_and_atomic_replace(tmp_path, monkeypatch):
    target = tmp_path / "facts.json"
    target.write_bytes(b'{"value":"aa"}')
    original = service._file_content_token_uncached
    calls = []

    def counted(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(service, "_file_content_token_uncached", counted)
    first = service._file_content_token(target)
    assert service._file_content_token(target) == first
    assert len(calls) == 1

    before = target.stat()
    target.write_bytes(b'{"value":"bb"}')
    # Keep the same inode and size while making the update visible on tmpfs.
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    after = target.stat()
    assert (after.st_dev, after.st_ino, after.st_size) == (
        before.st_dev, before.st_ino, before.st_size,
    )
    assert after.st_mtime_ns != before.st_mtime_ns
    second = service._file_content_token(target)
    assert second != first and len(calls) == 2

    replacement = tmp_path / "replacement.json"
    replacement.write_bytes(b'{"value":"cc"}')
    replacement.replace(target)
    third = service._file_content_token(target)
    assert third != second and len(calls) == 3


def test_cache_token_rejects_unreadable_fact_file(tmp_path, monkeypatch):
    store = _token_store(tmp_path / "tester")
    monkeypatch.setattr(service, "require_store", lambda value: value)
    monkeypatch.setattr(core_config, "CACHE_FILE", tmp_path / "missing-cache.json")
    original_open = open

    def guarded_open(path, *args, **kwargs):
        if Path(path) == store.funds_file:
            raise PermissionError("denied")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(service, "open", guarded_open, raising=False)
    with pytest.raises(RuntimeError, match="事实文件不可读"):
        service.get_portfolio_returns_cache_token(user="tester", store=store)


def test_cache_token_route_maps_unreadable_facts_to_503(monkeypatch):
    monkeypatch.setattr(
        api_routes,
        "get_portfolio_returns_cache_token",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("事实文件不可读")),
    )
    with pytest.raises(HTTPException) as exc_info:
        api_routes.api_portfolio_returns_cache_token(user="tester", store=STORE)
    assert exc_info.value.status_code == 503


def test_bootstrap_route_maps_unreadable_identity_to_503(monkeypatch):
    monkeypatch.setattr(
        api_routes,
        "get_portfolio_returns_cache_token",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("事实文件不可读")),
    )
    with pytest.raises(HTTPException) as exc_info:
        api_routes.api_portfolio_returns_bootstrap(user="tester", store=STORE)
    assert exc_info.value.status_code == 503


def test_missing_mutual_history_degrades_only_affected_scopes_including_bootstrap(monkeypatch):
    nav = _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))
    funds = [_fund(market_group="海外")]
    positions = {"positions": [_position()], "total_rate": 10.0}
    _patch_inputs(monkeypatch, funds, {"000001": nav}, positions)
    expected = service.get_portfolio_returns_payloads(days=7, store=STORE)
    funds.append(_fund("968998", shares="10000", market_group="海外"))
    positions["positions"].append(_position("968998", total_cost="10000"))
    service._returns_cache_clear()
    batch = service.get_portfolio_returns_payloads(days=7, store=STORE)
    records = [{"FSRQ": point.day.isoformat(), "DWJZ": str(point.nav)} for point in nav.points]

    def fetch_records(selected, *args, **kwargs):
        assert [f["code"] for f in selected] == ["000001", "968998"]
        return {"000001": records}, []

    monkeypatch.setattr(service, "_fetch_nav_records", fetch_records)
    boot = service.get_portfolio_returns_bootstrap(store=STORE, positions_data=positions)
    for scope in (SCOPE_ALL, SCOPE_A_SHARE, SCOPE_OVERSEAS):
        assert batch[scope]["nav_only_excluded_count"] == 0
        if scope == SCOPE_A_SHARE:
            assert batch[scope]["points"] == expected[scope]["points"]
        else:
            assert "968998" in batch[scope]["quality"]["degraded_codes"]
            assert batch[scope]["summary"]["period_return"] is None
        for scoped in boot["ranges"].values():
            assert scoped[scope]["nav_only_excluded_count"] == 0
            assert ("968998" in scoped[scope]["quality"]["degraded_codes"]) == (scope != SCOPE_A_SHARE)


# ── 请求区间起点:上一年 / 起点前的收益不进预览 ─────────────────────────────────
YEAR_END, NEW_YEAR, FIRST_SESSION = date(2026, 12, 31), date(2027, 1, 1), date(2027, 1, 4)


def _year_end_book(monkeypatch, positions, *, today, overseas_published=True, a_first=False, sells=None,
                   a_shares="100", o_shares="100"):
    """一只 A 股、一只海外各 100 份;曲线基线是 2026-12-31 的官净。"""
    funds = [_fund("990001", shares=a_shares), _fund("990002", name="示例海外(QDII)", market_group="海外", shares=o_shares)]
    for fund in funds:
        fund["created"] = "2026-12-01"
        fund["history"][0]["date"] = "2026-12-01"
    days = [(date(2026, 12, 1), 1, {}), (date(2026, 12, 30), 1, {})]
    a_share = [*days, (YEAR_END, D("1.01"), {})] + ([(FIRST_SESSION, D("1.06"), {})] if a_first else [])
    overseas = days + ([(YEAR_END, D("1.03"), {})] if overseas_published else [])
    data = {"positions": positions, "total_rate": 1.0, "preview_as_of": f"{today}T10:00:00+08:00",
            "preview_sell_by_code": sells or {}}
    _patch_inputs(monkeypatch, funds, {"990001": _nav(*a_share), "990002": _nav(*overseas)}, data, today=today)


def _line(code, value, day, kind="pending", **extra):
    return {**_position(code, preview_pnl=value, preview_date=day), "preview_kind": kind, **extra}


def _previews(**query):
    payloads = service.get_portfolio_returns_payloads(store=STORE, **query)
    return {scope: payloads[scope]["preview"] for scope in (SCOPE_ALL, SCOPE_A_SHARE, SCOPE_OVERSEAS)}


@pytest.mark.parametrize("published", [True, False])
@pytest.mark.parametrize("kind", ["pending", "locked", "live", "official"])
@pytest.mark.parametrize("today", [NEW_YEAR, date(2027, 1, 3)])
def test_last_years_return_never_enters_this_year(monkeypatch, today, kind, published):
    """上一年最后一天的预估、锁定值、官方回显，不论官净是否已公布都不进今年;官净只作起点。"""
    _year_end_book(monkeypatch, [_line("990001", "1", YEAR_END, "official"), _line("990002", "3", YEAR_END, kind)],
                   today=today, overseas_published=published)
    assert _previews(period="ytd") == {SCOPE_ALL: None, SCOPE_A_SHARE: None, SCOPE_OVERSEAS: None}
    payload = service.get_portfolio_returns_payload(period="ytd", store=STORE)
    assert payload["range"]["requested_start"] == "2027-01-01" and payload["summary"]["period_pnl"] in (None, 0.0)


@pytest.mark.parametrize("carrier", ["held", "cleared", "legacy_sell"])
def test_first_new_year_return_counts_and_year_end_does_not(monkeypatch, carrier):
    positions, sells = [_line("990001", "5", FIRST_SESSION, "live")], {}
    if carrier == "legacy_sell":
        positions.append(_line("990002", None, YEAR_END, "missing"))
        sells = {"990002": {"amount": D("3"), "kind": "pending", "nav_date": YEAR_END.isoformat()},
                 "990001": {"amount": D("2"), "kind": "live", "nav_date": FIRST_SESSION.isoformat()}}
    else:
        positions.append(_line("990002", "3", YEAR_END, cleared_today=carrier == "cleared"))
        if carrier == "cleared":
            positions[-1]["preview_kind"] = "cleared"
    _year_end_book(monkeypatch, positions, today=FIRST_SESSION, sells=sells)
    preview = _previews(period="ytd")
    extra = 2 if carrier == "legacy_sell" else 0
    whole = preview[SCOPE_ALL]
    assert (whole["daily_pnl"], whole["cumulative_pnl"]) == (5.0 + extra, 5.0 + extra)
    assert whole["contribution_count"] == (2 if extra else 1) and not whole["mixed_nav_dates"]
    assert whole["missing_count"] == (1 if carrier == "cleared" else 0)      # 份额仍在却没有持仓行 → 只此一处缺
    assert whole["cumulative_return"] == pytest.approx((5 + extra) / 204 * 100, abs=1e-5)
    assert preview[SCOPE_A_SHARE]["daily_pnl"] == 5.0 + extra
    assert preview[SCOPE_A_SHARE]["cumulative_return"] == pytest.approx((5 + extra) / 101 * 100, abs=1e-5)
    if carrier != "cleared":
        assert preview[SCOPE_OVERSEAS] is None


def test_missing_value_outside_the_window_is_not_a_gap_but_inside_is(monkeypatch):
    for day, missing in ((YEAR_END, 0), (FIRST_SESSION, 1)):
        _year_end_book(monkeypatch, [_line("990001", "5", FIRST_SESSION, "live"), _line("990002", None, day, "missing")],
                       today=FIRST_SESSION)
        service._returns_cache_clear()
        preview = _previews(period="ytd")
        assert (preview[SCOPE_ALL]["contribution_count"], preview[SCOPE_ALL]["missing_count"]) == (1, missing)
        assert (preview[SCOPE_OVERSEAS] is None) is (missing == 0)


def test_first_new_year_official_nav_deduplicates_as_before(monkeypatch):
    # A 股占九成仓位，01-04 的官方点已可见;海外那只还没公布
    _year_end_book(monkeypatch, [_line("990001", "50", FIRST_SESSION, "official"), _line("990002", "4", FIRST_SESSION)],
                   today=FIRST_SESSION, a_first=True, a_shares="1000")
    payloads = service.get_portfolio_returns_payloads(period="ytd", store=STORE)
    assert payloads[SCOPE_A_SHARE]["summary"]["period_pnl"] == 50.0 and payloads[SCOPE_A_SHARE]["preview"] is None
    whole = payloads[SCOPE_ALL]["preview"]
    assert (whole["daily_pnl"], whole["contribution_count"], whole["deduplicated_count"]) == (4.0, 1, 1)


@pytest.mark.parametrize("query", [{"days": 7}, {"days": 30}, {"days": 90}, {"period": "holding"}])
def test_other_windows_still_include_the_year_end(monkeypatch, query):
    """起点更早的窗口里，海外 12-31 尚未公布的预估照常计入。"""
    _year_end_book(monkeypatch, [_line("990001", "5", FIRST_SESSION, "live"), _line("990002", "3", YEAR_END)],
                   today=FIRST_SESSION, overseas_published=False)
    preview = _previews(**query)
    assert (preview[SCOPE_ALL]["daily_pnl"], preview[SCOPE_ALL]["contribution_count"]) == (8.0, 2)
    assert preview[SCOPE_ALL]["mixed_nav_dates"] and preview[SCOPE_OVERSEAS]["daily_pnl"] == 3.0


def test_short_window_after_a_long_holiday_is_not_a_new_year_special_case(monkeypatch):
    """国庆后的 7 天窗口:目标日 09-30 早于起点 10-01，同样不计入;30 天窗口照常。"""
    before = date(2026, 9, 30)
    fund = _fund("990002", name="示例海外(QDII)", market_group="海外")
    nav = _nav((DAY_1, 1, {}), (date(2026, 9, 29), 1, {}))
    data = {"positions": [_line("990002", "3", before)], "total_rate": 1.0, "preview_as_of": None, "preview_sell_by_code": {}}
    _patch_inputs(monkeypatch, [fund], {"990002": nav}, data, today=date(2026, 10, 8))
    assert _previews(days=7)[SCOPE_ALL] is None
    assert _previews(days=30)[SCOPE_ALL]["daily_pnl"] == 3.0


def test_target_on_the_baseline_day_is_not_added_again(monkeypatch):
    """起点前没有历史时，基线落在窗口内的首个净值日;那天的收益同样只作起点。"""
    data = {"positions": [_line("990001", "5", DAY_1, "official")], "total_rate": 1.0, "preview_as_of": None,
            "preview_sell_by_code": {}}
    _patch_inputs(monkeypatch, [_fund("990001")], {"990001": _nav((DAY_1, 1, {}))}, data, today=DAY_2)
    assert _previews(days=30)[SCOPE_ALL] is None


def test_closed_zero_is_neither_missing_nor_a_participant(monkeypatch):
    _year_end_book(monkeypatch, [_line("990001", "5", FIRST_SESSION, "live"), _line("990002", "0", FIRST_SESSION, "closed")],
                   today=FIRST_SESSION)
    preview = _previews(period="ytd")
    assert (preview[SCOPE_ALL]["contribution_count"], preview[SCOPE_ALL]["missing_count"]) == (1, 0)
    # 单独成范围时预估就是 0、累计等于官方基点，不能显示成「没有预估」
    alone = preview[SCOPE_OVERSEAS]
    assert (alone["daily_pnl"], alone["daily_return"], alone["cumulative_pnl"], alone["cumulative_return"]) == (0, 0, 0, 0)
    assert (alone["contribution_count"], alone["missing_count"], alone["mixed_nav_dates"]) == (0, 0, False)
    assert (alone["base_date"], alone["date"]) == ("2026-12-31", "2027-01-04")


@pytest.mark.parametrize("line,legacy", [
    ({"kind": "closed"}, False), ({"kind": "cleared", "cleared_today": True, "preview_source": "closed"}, False),
    ({"kind": "closed"}, True),
])
def test_closed_zero_never_mixes_dates_and_needs_a_target_day(monkeypatch, line, legacy):
    """海外目标日休市为 0、A 股是另一天的预估:不提示日期不一；没有目标日的休市行(周末)不产生预估点。
    清仓行看它底层的来源，与持有时同一口径。"""
    kind, extra = line["kind"], {k: v for k, v in line.items() if k != "kind"}
    earlier = date(2027, 1, 1)

    def book(day):
        closed = _line("990002", "0", day or earlier, kind, **extra)
        if day is None:
            closed["preview_nav_date"] = None
        rows = [_line("990001", "5", FIRST_SESSION, "live"), closed]
        sells = None
        if legacy:
            rows[1] = _line("990002", "2", YEAR_END)          # 区间外，不计
            sells = {"990002": {"amount": "0", "kind": kind, "nav_date": day and str(day)}}
        _year_end_book(monkeypatch, rows, today=FIRST_SESSION, sells=sells, o_shares="0" if extra else "100")
        return _previews(period="ytd")

    preview = book(earlier)
    whole, alone = preview[SCOPE_ALL], preview[SCOPE_OVERSEAS]
    assert (whole["daily_pnl"], whole["mixed_nav_dates"], whole["contribution_count"]) == (5, False, 1)
    assert (alone["daily_pnl"], alone["contribution_count"]) == (0, 0)
    assert (book(None)[SCOPE_OVERSEAS] or {"daily_pnl": None})["daily_pnl"] is None


@pytest.mark.parametrize("extra", [{"kind": "live"}, {"kind": "cleared", "cleared_today": True, "preview_source": "live"},
                                   {"kind": "cleared", "cleared_today": True}])
def test_flat_day_on_an_open_market_still_counts(monkeypatch, extra):
    """正常开市、恰好没有涨跌的 0 是参与了的:照常计入只数和对应日期。最后一例是旧快照里没有来源的清仓行。"""
    kind = extra["kind"]
    flat = _line("990002", "0", date(2027, 1, 1), kind, **{k: v for k, v in extra.items() if k != "kind"})
    _year_end_book(monkeypatch, [_line("990001", "5", FIRST_SESSION, "live"), flat], today=FIRST_SESSION)
    preview = _previews(period="ytd")
    assert (preview[SCOPE_ALL]["contribution_count"], preview[SCOPE_ALL]["mixed_nav_dates"]) == (2, True)
    assert (preview[SCOPE_OVERSEAS]["daily_pnl"], preview[SCOPE_OVERSEAS]["contribution_count"]) == (0, 1)


@pytest.mark.parametrize("query", [{"days": 30}, {"period": "ytd"}, {"period": "holding"}])
def test_missing_nav_history_keeps_todays_preview(monkeypatch, query):
    """历史官净全取不到、窗口里只剩今天的卖出日期:那天没有官净作起点，今天的预估照常计入。"""
    today = date(2026, 12, 22)
    fund = {**_fund("990001"), "created": "2026-12-01",
            "history": [{"type": "sell", "date": str(today), "shares": D("40"), "nav": D("1.1"), "pnl": D("0")}]}
    data = {"positions": [_line("990001", "5", today, "live")], "total_rate": 1.0, "preview_sell_by_code": {},
            "preview_as_of": f"{today}T10:00:00+08:00"}
    _patch_inputs(monkeypatch, [fund], {"990001": _nav()}, data, today=today)
    preview = _previews(**query)[SCOPE_ALL]
    assert (preview["daily_pnl"], preview["contribution_count"], preview["missing_count"]) == (5, 1, 0)


def test_window_filter_leaves_official_curve_and_holding_return_untouched(monkeypatch):
    def official(positions):
        service._returns_cache_clear()
        _year_end_book(monkeypatch, positions, today=FIRST_SESSION, a_first=True)
        payloads = service.get_portfolio_returns_payloads(period="ytd", store=STORE)
        return {scope: (p["points"], p["summary"], p["range"]) for scope, p in payloads.items()}

    inside = official([_line("990001", "5", FIRST_SESSION), _line("990002", "3", FIRST_SESSION)])
    assert inside == official([_line("990001", "5", YEAR_END), _line("990002", "3", YEAR_END)])


def test_bootstrap_windows_match_single_requests_across_new_year(monkeypatch):
    _year_end_book(monkeypatch, [_line("990001", "5", FIRST_SESSION, "live"), _line("990002", "3", YEAR_END)],
                   today=FIRST_SESSION, overseas_published=False)
    seen = {}

    def record(*args, requested_start=None, **kwargs):
        seen.setdefault(requested_start, 0)
        seen[requested_start] += 1
        return real(*args, requested_start=requested_start, **kwargs)

    real = service._preview_payload
    monkeypatch.setattr(service, "_preview_payload", record)
    for query in ({"days": 7}, {"days": 30}, {"days": 90}, {"period": "ytd"}, {"period": "holding"}):
        service.get_portfolio_returns_payloads(store=STORE, **query)
    assert seen[date(2027, 1, 1)] == 3 and seen[date(2026, 12, 28)] == 3

"""走势图在官方净值修订时穿透进程缓存的契约。"""

from __future__ import annotations

import json
import time
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import date, timedelta
from threading import Event, local

import pytest

import core.data as data_module
from core.data import FETCHER, LRUCache
from web.services import fund_service


_CODE = "991827"


class _Response:
    """模拟东方财富净值历史响应，只提供读取链实际消费的字段。"""

    def __init__(self, records, total=None):
        payload = {"TotalCount": len(records) if total is None else total, "Data": {"LSJZList": records}}
        self.content = json.dumps(payload).encode("utf-8")
        self.headers = {"Content-Length": str(len(self.content))}
        self._payload = payload

    def json(self):
        return self._payload


def _record(day, nav, ljjz):
    return {"FSRQ": day, "DWJZ": nav, "LJJZ": ljjz, "JZZZL": "0"}


@pytest.fixture
def upstream(monkeypatch):
    """保留真实五分钟 fetcher 缓存，拦截全部网络出口。"""
    monkeypatch.setattr(FETCHER, "_nav_full_cache", LRUCache(maxsize=200))
    monkeypatch.setattr(FETCHER, "_nav_chart_probe_at", LRUCache(maxsize=200))
    monkeypatch.setattr(FETCHER, "_nav_chart_inflight", set())
    monkeypatch.setattr(FETCHER, "_nav_chart_bootstrap_inflight", {})
    state = {
        "records": [
            _record("2026-10-08", "1.10", "1.10"),
            _record("2026-10-07", "1.00", "1.00"),
        ],
        "calls": 0,
        "pages": [],
        "fail": False,
        "fail_pages": set(),
        "clock": 1000.0,
    }

    monkeypatch.setattr(data_module.time, "monotonic", lambda: state["clock"])

    def get(_url, *, params=None, **_kwargs):
        assert params["fundCode"] == _CODE
        page = params["pageIndex"]
        state["calls"] += 1
        state["pages"].append(page)
        if state["fail"] or page in state["fail_pages"]:
            raise RuntimeError("模拟上游不可用")
        records = state["records"]
        return _Response(records[(page - 1) * 20:page * 20], total=len(records))

    monkeypatch.setattr(FETCHER.session, "get", get)
    monkeypatch.setattr(fund_service, "peek_resolved_anchor", lambda _code: None)
    yield state


def _chart(*, date, nav, ljjz):
    """调用真实服务入口，模拟抽屉携带当前官方事实重新请求。"""
    return fund_service.get_nav_chart_payload(
        _CODE, days=90, official_date=date, official_nav=nav, official_ljjz=ljjz,
    )


def test_matching_official_revision_reuses_fetcher_cache(upstream):
    """同一官净事实重复打开抽屉，五分钟内不重抓历史。"""
    first = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert first["official_revision_matched"] is True
    assert first["history_refresh_failed"] is False
    assert first["nav_list"][-1]["date"] == "2026-10-08"
    assert upstream["calls"] == 1

    second = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert second["official_revision_matched"] is True
    assert second["nav_list"] == first["nav_list"]
    assert upstream["calls"] == 1


@pytest.mark.parametrize(
    ("revised_records", "expected_date", "expected_nav", "expected_ljjz"),
    [
        (
            [_record("2026-10-09", "1.20", "1.20"),
             _record("2026-10-08", "1.10", "1.10"),
             _record("2026-10-07", "1.00", "1.00")],
            "2026-10-09", "1.20", "1.20",
        ),
        (
            [_record("2026-10-08", "1.15", "1.16"),
             _record("2026-10-07", "1.00", "1.00")],
            "2026-10-08", "1.15", "1.16",
        ),
    ],
)
def test_new_day_or_same_day_correction_bypasses_fresh_cache(
        upstream, revised_records, expected_date, expected_nav, expected_ljjz):
    """新净值日与同日更正均刷新历史，不沿用仍在 TTL 内的旧图。"""
    old = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert old["official_revision_matched"] is True
    assert upstream["calls"] == 1

    upstream["clock"] += 61  # 冷缓存成功后同基金有 60 秒预算冷却。
    upstream["records"] = revised_records
    fresh = _chart(date=expected_date, nav=expected_nav, ljjz=expected_ljjz)
    assert fresh["official_revision_matched"] is True
    assert upstream["pages"] == [1, 1, 1]  # 冷缓存普通深抓、修订浅探+整段
    assert fresh["nav_list"][-1]["date"] == expected_date
    assert fresh["nav_list"][-1]["nav"] == pytest.approx(float(expected_nav))
    assert fresh["nav_list"] != old["nav_list"]

    again = _chart(date=expected_date, nav=expected_nav, ljjz=expected_ljjz)
    assert again["official_revision_matched"] is True
    assert upstream["calls"] == 3


@pytest.mark.parametrize("upstream_failed", [False, True])
def test_unavailable_revision_never_claims_chart_is_current(upstream, upstream_failed):
    """上游尚未更新或暂不可用时，返回状态必须允许稍后再次重试。"""
    old = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert old["official_revision_matched"] is True
    upstream["clock"] += 61
    upstream["fail"] = upstream_failed

    stale = _chart(date="2026-10-09", nav="1.20", ljjz="1.20")
    assert stale["official_revision_matched"] is False
    assert upstream["calls"] == 2

    for _ in range(5):
        assert _chart(date="2026-10-09", nav="1.20", ljjz="1.20")["official_revision_matched"] is False
    assert upstream["calls"] == 2

    upstream["fail"] = False
    upstream["records"] = [
        _record("2026-10-09", "1.20", "1.20"),
        *upstream["records"],
    ]
    upstream["clock"] += 61
    recovered = _chart(date="2026-10-09", nav="1.20", ljjz="1.20")
    assert recovered["official_revision_matched"] is True
    assert recovered["nav_list"][-1]["date"] == "2026-10-09"
    assert upstream["calls"] == 4


def _many_records(count: int, newest: date = date(2026, 10, 8)):
    """生成跨多页的降序净值，核对浅探不会偷跑整段抓取。"""
    return [
        _record((newest - timedelta(days=i)).isoformat(), "1.10", "1.10")
        for i in range(count)
    ]


def test_invalid_revision_uses_ordinary_history_without_false_sync(upstream):
    """伪日期、非正及非有限净值不成为强制重验身份。"""
    for day, nav, ljjz in [
        ("2026-02-30", "1.1", "1.1"),
        ("2026-10-09", "0", "1.1"),
        ("2026-10-09", "NaN", "1.1"),
        ("2026-10-09", "1.1", "Infinity"),
    ]:
        result = _chart(date=day, nav=nav, ljjz=ljjz)
        assert result["official_revision_matched"] is True
    assert upstream["pages"] == [1]


def test_successful_deep_fetch_has_per_code_cooldown(upstream):
    """冷缓存成功深抓后，轮换新身份不能立刻占用另一段抓数预算。"""
    _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert upstream["pages"] == [1]
    for i in range(10):
        result = _chart(date="2026-10-09", nav=f"1.{20 + i}", ljjz="1.2")
        assert result["official_revision_matched"] is False
    assert upstream["pages"] == [1]
    upstream["clock"] += 61
    _chart(date="2026-10-09", nav="1.2", ljjz="1.2")
    assert upstream["pages"] == [1, 1]


def test_valid_bogus_revisions_probe_one_page_with_backoff_even_after_ttl(upstream):
    """轮换任意合法 query 不重置按 code 的限频，旧缓存过期后仍不深抓。"""
    upstream["records"] = _many_records(41)
    _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert len(upstream["pages"]) == 3
    upstream["clock"] += 61
    records, _, pages = FETCHER._nav_full_cache[_CODE]
    FETCHER._nav_full_cache[_CODE] = (records, time.time() - 301, pages)
    start = upstream["calls"]
    for i in range(20):
        result = _chart(date="2026-10-09", nav=f"1.{20 + i}", ljjz="1.2")
        assert result["official_revision_matched"] is False
        assert result["nav_list"][-1]["date"] == "2026-10-08"
    assert upstream["calls"] == start + 1
    assert upstream["pages"][-1] == 1

    upstream["clock"] += 61
    _chart(date="2026-10-10", nav="2", ljjz="2")
    assert upstream["calls"] == start + 2
    upstream["clock"] += 61
    _chart(date="2026-10-11", nav="3", ljjz="3")
    assert upstream["calls"] == start + 2  # 第二次未命中后退避 120 秒


def test_cold_cache_bootstraps_once_then_reuses_old_chart(upstream):
    """冷缓存含伪官净身份时只做普通抓取，旧历史可显示并标记未同步。"""
    upstream["records"] = _many_records(41)
    bogus = _chart(date="2026-10-09", nav="1.2", ljjz="1.2")
    assert len(bogus["nav_list"]) == 41
    assert bogus["nav_list"][-1]["date"] == "2026-10-08"
    assert bogus["official_revision_matched"] is False
    assert sorted(upstream["pages"]) == [1, 2, 3]

    ordinary = fund_service.get_nav_chart_payload(_CODE, days=90)
    assert ordinary["nav_list"] == bogus["nav_list"]
    assert sorted(upstream["pages"]) == [1, 2, 3]


def test_cold_failure_retries_immediately_without_revision_probe(upstream):
    """首链失败不写负缓存或身份冷却；手动重试立刻可恢复。"""
    upstream["fail"] = True
    first = _chart(date="2026-10-09", nav="1.20", ljjz="1.20")
    assert first["nav_list"] == []
    assert first["official_revision_matched"] is False
    assert upstream["pages"] == [1]
    assert FETCHER._nav_chart_probe_at.get(_CODE) is None

    upstream["fail"] = False
    upstream["records"] = [
        _record("2026-10-09", "1.20", "1.20"), *upstream["records"],
    ]
    recovered = _chart(date="2026-10-09", nav="1.20", ljjz="1.20")
    assert recovered["official_revision_matched"] is True
    assert recovered["nav_list"][-1]["date"] == "2026-10-09"
    assert upstream["pages"] == [1, 1]


def test_cold_failure_budget_same_for_bogus_and_ordinary_queries(upstream):
    """伪身份与普通空缓存都只走一次普通抓取，失败后各次可重试。"""
    upstream["fail"] = True
    for day, nav, ljjz in [
        ("2026-10-09", "9", "9"),
        (None, None, None),
        ("2026-10-10", "8", "8"),
    ]:
        result = _chart(date=day, nav=nav, ljjz=ljjz)
        assert result["nav_list"] == []
    assert upstream["pages"] == [1, 1, 1]
    assert FETCHER._nav_chart_probe_at.get(_CODE) is None


def test_concurrent_cold_requests_share_one_history_fetch(upstream, monkeypatch):
    """同基金同时首次进入只启动一条完整历史抓取链。"""
    entered, release = Event(), Event()
    original_get = FETCHER.session.get
    page_one_count = 0

    def slow_get(url, *, params=None, **kwargs):
        nonlocal page_one_count
        if params["pageIndex"] == 1:
            page_one_count += 1
            entered.set()
            assert release.wait(5)
        return original_get(url, params=params, **kwargs)

    monkeypatch.setattr(FETCHER.session, "get", slow_get)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_chart, date="2026-10-09", nav="9", ljjz="9")
        assert entered.wait(5)
        second = pool.submit(_chart, date="2026-10-10", nav="8", ljjz="8")
        assert not second.done()
        release.set()
        assert first.result(timeout=5)["nav_list"]
        assert second.result(timeout=5)["nav_list"]
    assert page_one_count == 1
    assert upstream["pages"] == [1]


def test_concurrent_windows_extend_page_coverage_serially(upstream, monkeypatch):
    """小窗口先完成后，成立来等待者按 max_pages 守卫串行扩容。"""
    upstream["records"] = _many_records(41)
    entered, release = Event(), Event()
    original_get = FETCHER.session.get
    page_one_count = 0

    def slow_get(url, *, params=None, **kwargs):
        nonlocal page_one_count
        if params["pageIndex"] == 1:
            page_one_count += 1
            if page_one_count == 1:
                entered.set()
                assert release.wait(5)
        return original_get(url, params=params, **kwargs)

    monkeypatch.setattr(FETCHER.session, "get", slow_get)
    def chart(days, pages):
        return FETCHER.get_nav_chart_data(
            _CODE, days=days, max_pages=pages,
            expected_date="2026-10-09", expected_nav="9", expected_ljjz="9",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        short = pool.submit(chart, 90, 1)
        assert entered.wait(5)
        full = pool.submit(chart, 0, 3)
        assert not full.done()
        release.set()
        assert len(short.result(timeout=5)["nav_list"]) == 20
        full_result = full.result(timeout=5)
    assert len(full_result["nav_list"]) == 41
    assert full_result["official_revision_matched"] is False
    assert full_result["period_complete"] is True
    assert page_one_count == 2
    assert sorted(upstream["pages"]) == [1, 1, 2, 3]
    assert FETCHER._nav_full_cache[_CODE][2] == 3


def test_late_waiter_uses_expanded_cache_records_with_page_metadata(upstream, monkeypatch):
    """小窗口首链后，延迟等待者看到扩容元数据时必须取同一缓存的完整序列。"""
    upstream["records"] = _many_records(41)
    first_page_entered, release_first_page = Event(), Event()
    extender_waiting, late_waiting, release_late = Event(), Event(), Event()
    roles = local()
    original_get = FETCHER.session.get
    page_one_count = 0

    class GatedFuture(Future):
        def result(self, timeout=None):
            role = getattr(roles, "name", "")
            if role == "late" and not getattr(roles, "released", False):
                late_waiting.set()
                assert release_late.wait(5)
                roles.released = True
            elif role == "extender":
                extender_waiting.set()
            return super().result(timeout)

    def slow_get(url, *, params=None, **kwargs):
        nonlocal page_one_count
        if params["pageIndex"] == 1:
            page_one_count += 1
            if page_one_count == 1:
                first_page_entered.set()
                assert release_first_page.wait(5)
        return original_get(url, params=params, **kwargs)

    def chart(role, pages):
        roles.name = role
        return FETCHER.get_nav_chart_data(
            _CODE, days=90 if pages == 1 else 0, max_pages=pages,
            expected_date="2026-10-09", expected_nav="9", expected_ljjz="9",
        )

    monkeypatch.setattr(data_module, "Future", GatedFuture)
    monkeypatch.setattr(FETCHER.session, "get", slow_get)
    with ThreadPoolExecutor(max_workers=3) as pool:
        short = pool.submit(chart, "short", 1)
        assert first_page_entered.wait(5)
        extender = pool.submit(chart, "extender", 3)
        late = pool.submit(chart, "late", 3)
        assert extender_waiting.wait(5) and late_waiting.wait(5)
        release_first_page.set()
        assert len(short.result(timeout=5)["nav_list"]) == 20
        assert len(extender.result(timeout=5)["nav_list"]) == 41
        release_late.set()
        late_result = late.result(timeout=5)

    assert len(late_result["nav_list"]) == 41
    assert late_result["period_complete"] is True
    assert page_one_count == 2
    assert sorted(upstream["pages"]) == [1, 1, 2, 3]
    assert FETCHER._nav_full_cache[_CODE][2] == 3


def test_expired_matching_history_survives_ordinary_network_failure(upstream):
    """匹配官净的完整旧序列在普通 TTL 刷新失败时仍可显示。"""
    first = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    records, _, pages = FETCHER._nav_full_cache[_CODE]
    FETCHER._nav_full_cache[_CODE] = (records, time.time() - 301, pages)
    upstream["fail"] = True
    second = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert second["nav_list"] == first["nav_list"]
    assert second["official_revision_matched"] is True
    assert second["history_refresh_failed"] is True
    assert upstream["pages"] == [1, 1]


def test_expired_cache_concurrent_failure_is_one_chain_then_retry(upstream, monkeypatch):
    """过期缓存的并发失败共用结果；本次等待者不再各自重抓。"""
    first = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    records, _, pages = FETCHER._nav_full_cache[_CODE]
    FETCHER._nav_full_cache[_CODE] = (records, time.time() - 301, pages)
    upstream["fail"] = True
    entered, release, both_waiting = Event(), Event(), Event()
    original_get = FETCHER.session.get
    waiting_count = 0

    class ObservedFuture(Future):
        def result(self, timeout=None):
            nonlocal waiting_count
            waiting_count += 1
            if waiting_count == 2:
                both_waiting.set()
            return super().result(timeout)

    def slow_get(url, *, params=None, **kwargs):
        entered.set()
        assert release.wait(5)
        return original_get(url, params=params, **kwargs)

    monkeypatch.setattr(data_module, "Future", ObservedFuture)
    monkeypatch.setattr(FETCHER.session, "get", slow_get)
    with ThreadPoolExecutor(max_workers=3) as pool:
        a = pool.submit(_chart, date="2026-10-08", nav="1.10", ljjz="1.10")
        assert entered.wait(5)
        b = pool.submit(_chart, date="2026-10-08", nav="1.10", ljjz="1.10")
        c = pool.submit(_chart, date="2026-10-08", nav="1.10", ljjz="1.10")
        assert both_waiting.wait(5)
        assert not b.done() and not c.done()
        release.set()
        for future in (a, b, c):
            result = future.result(timeout=5)
            assert result["nav_list"] == first["nav_list"]
            assert result["official_revision_matched"] is True
    assert upstream["pages"] == [1, 1]

    # 下一次独立手动请求仍可立即重试。
    upstream["fail"] = False
    _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert upstream["pages"] == [1, 1, 1]


def test_deep_fetch_failure_keeps_old_chart_unmatched(upstream):
    """浅探见到修订后深抓分页失败，旧图保留且不误称已同步。"""
    upstream["records"] = _many_records(21)
    old = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    upstream["records"] = [
        _record("2026-10-09", "1.20", "1.20"), *upstream["records"],
    ]
    upstream["clock"] += 61
    upstream["fail_pages"] = {2}
    result = _chart(date="2026-10-09", nav="1.20", ljjz="1.20")
    assert result["official_revision_matched"] is False
    assert result["nav_list"] == old["nav_list"]
    assert upstream["pages"][-3:] == [1, 2, 2]  # 深抓分页失败后原有单页补抓


def test_parallel_mismatch_requests_share_one_shallow_probe(upstream, monkeypatch):
    """首个探测未返回时其他请求直接复用旧图，不并发探测。"""
    _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    upstream["clock"] += 61
    entered, release = Event(), Event()
    original_get = FETCHER.session.get

    def slow_get(url, *, params=None, **kwargs):
        if params["pageIndex"] == 1:
            entered.set()
            assert release.wait(5)
        return original_get(url, params=params, **kwargs)

    monkeypatch.setattr(FETCHER.session, "get", slow_get)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_chart, date="2026-10-09", nav="1.20", ljjz="1.20")
        assert entered.wait(5)
        second = pool.submit(_chart, date="2026-10-09", nav="1.20", ljjz="1.20")
        assert second.result(timeout=5)["official_revision_matched"] is False
        release.set()
        assert first.result(timeout=5)["official_revision_matched"] is False
    assert upstream["pages"] == [1, 1]


def test_empty_ljjz_matches_monitor_fallback(upstream):
    """上游 LJJZ 空串时，走势图与 monitor 一样以 DWJZ 作累计身份。"""
    upstream["records"][0]["LJJZ"] = ""
    result = _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    assert result["official_revision_matched"] is True
    assert upstream["pages"] == [1]


def test_missing_ljjz_does_not_guess_unit_nav_is_cumulative(upstream):
    """请求只给官净单位值时，不把分红基金的累计净值误设为单位净值。"""
    upstream["records"][0]["LJJZ"] = "2.10"
    result = _chart(date="2026-10-08", nav="1.10", ljjz=None)
    assert result["official_revision_matched"] is True
    assert upstream["pages"] == [1]


def test_no_revision_empty_history_is_empty_not_sync(upstream):
    """无有效官净身份时上游空历史属于普通空态。"""
    upstream["records"] = []
    result = fund_service.get_nav_chart_payload(_CODE, days=90)
    assert result["nav_list"] == []
    assert result["official_revision_matched"] is True
    assert upstream["pages"] == [1]


def test_deep_fetch_inflight_blocks_second_probe_beyond_sixty_seconds(upstream, monkeypatch):
    """整段深抓超过 60 秒仍只允许一个本基金探测链。"""
    _chart(date="2026-10-08", nav="1.10", ljjz="1.10")
    upstream["records"] = [
        _record("2026-10-09", "1.20", "1.20"), *upstream["records"],
    ]
    upstream["clock"] += 61
    entered, release = Event(), Event()
    original_get = FETCHER.session.get
    page_one_count = 0

    def slow_deep_get(url, *, params=None, **kwargs):
        nonlocal page_one_count
        if params["pageIndex"] == 1:
            page_one_count += 1
            if page_one_count == 2:
                entered.set()
                assert release.wait(5)
        return original_get(url, params=params, **kwargs)

    monkeypatch.setattr(FETCHER.session, "get", slow_deep_get)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_chart, date="2026-10-09", nav="1.20", ljjz="1.20")
        assert entered.wait(5)
        upstream["clock"] += 61
        second = pool.submit(_chart, date="2026-10-09", nav="1.20", ljjz="1.20")
        assert second.result(timeout=5)["official_revision_matched"] is False
        assert page_one_count == 2
        release.set()
        assert first.result(timeout=5)["official_revision_matched"] is True
    assert FETCHER._nav_chart_inflight == set()

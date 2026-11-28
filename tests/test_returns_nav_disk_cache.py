"""历史官净共享持久缓存(收益走势 / 收益日历共用)：完整性、增量更正与账户隔离。"""

import json
import os
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest

from tests.store_helpers import FakeStore
from web.services import official_nav_history as service


def _records(*rows):
    return [
        {"FSRQ": day, "DWJZ": nav, "JZZZL": rate}
        for day, nav, rate in rows
    ]


def _store(tmp_path, username):
    root = tmp_path / username
    root.mkdir()
    return FakeStore(username=username, root=root)


BASE = _records(
    ("2026-09-04", "1.04", "0.97"),
    ("2026-09-03", "1.03", "0.98"),
    ("2026-09-02", "1.02", "1.00"),
    ("2026-09-01", "1.01", None),
)


@pytest.fixture(autouse=True)
def reset_nav_disk_memo():
    service._reset_returns_nav_cache_memo()
    yield
    service._reset_returns_nav_cache_memo()


def test_identity_memo_parses_and_hashes_once_with_scoped_independent_views(
        tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    payload = {
        code: service._make_nav_cache_entry(code, list(BASE), 1000.0, 1000.0, 4)
        for code in ("000001", "000002")
    }
    service._returns_nav_cache_path(store).write_text(
        json.dumps({"schema": service._NAV_DISK_CACHE_SCHEMA, "funds": payload}),
        encoding="utf-8",
    )
    original_load = service.core_config.load_json_file
    original_digest = service._nav_cache_entry_digest
    calls = {"load": 0, "digest": 0}

    def counted_load(*args, **kwargs):
        calls["load"] += 1
        return original_load(*args, **kwargs)

    def counted_digest(*args, **kwargs):
        calls["digest"] += 1
        return original_digest(*args, **kwargs)

    monkeypatch.setattr(service.core_config, "load_json_file", counted_load)
    monkeypatch.setattr(service, "_nav_cache_entry_digest", counted_digest)
    monkeypatch.setattr(service.time, "time", lambda: 1000.0)

    first = service._load_returns_nav_cache(store, ["000001"])
    first["000001"]["records"][0]["DWJZ"] = "9.99"
    second = service._load_returns_nav_cache(store, ["000001"])
    full = service._load_returns_nav_cache(store)

    assert set(first) == set(second) == {"000001"}
    assert second["000001"]["records"][0]["DWJZ"] == BASE[0]["DWJZ"]
    assert set(full) == {"000001", "000002"}
    assert calls == {"load": 1, "digest": 2}


def test_concurrent_cold_reads_share_one_parse(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    entry = service._make_nav_cache_entry("000001", list(BASE), 1000.0, 1000.0, 4)
    service._returns_nav_cache_path(store).write_text(
        json.dumps({"schema": service._NAV_DISK_CACHE_SCHEMA, "funds": {"000001": entry}}),
        encoding="utf-8",
    )
    original = service.core_config.load_json_file
    calls = []

    def slow_load(*args, **kwargs):
        calls.append(1)
        time.sleep(0.03)
        return original(*args, **kwargs)

    monkeypatch.setattr(service.core_config, "load_json_file", slow_load)
    monkeypatch.setattr(service.time, "time", lambda: 1000.0)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(
            lambda _index: service._load_returns_nav_cache(store, ["000001"]),
            range(4),
        ))

    assert all(set(result) == {"000001"} for result in results)
    assert len(calls) == 1


def test_identity_memo_detects_external_replace_corruption_and_missing(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    path = service._returns_nav_cache_path(store)
    first = service._make_nav_cache_entry("000001", list(BASE), 1000.0, 1000.0, 4)
    path.write_text(
        json.dumps({"schema": service._NAV_DISK_CACHE_SCHEMA, "funds": {"000001": first}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(service.time, "time", lambda: 1001.0)
    assert service._load_returns_nav_cache(store)["000001"]["records"][0]["DWJZ"] == "1.04"

    corrected = [dict(row) for row in BASE]
    corrected[0]["DWJZ"] = "1.05"
    replacement = service._make_nav_cache_entry(
        "000001", corrected, 1001.0, 1001.0, 4,
    )
    before = path.stat()
    path.write_text(
        json.dumps({"schema": service._NAV_DISK_CACHE_SCHEMA, "funds": {"000001": replacement}}),
        encoding="utf-8",
    )
    # The corrected entry has the same length; make the in-place update
    # observable to the stat-based memo on tmpfs.
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
    after = path.stat()
    assert (after.st_dev, after.st_ino, after.st_size) == (
        before.st_dev, before.st_ino, before.st_size,
    )
    assert after.st_mtime_ns != before.st_mtime_ns
    assert service._load_returns_nav_cache(store)["000001"]["records"][0]["DWJZ"] == "1.05"

    path.write_text('{"schema":', encoding="utf-8")
    assert service._load_returns_nav_cache(store) == {}
    path.unlink()
    assert service._load_returns_nav_cache(store) == {}


def test_persist_merges_external_write_and_registers_written_snapshot(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    path = service._returns_nav_cache_path(store)
    one = service._make_nav_cache_entry("000001", list(BASE), 1000.0, 1000.0, 4)
    path.write_text(
        json.dumps({"schema": service._NAV_DISK_CACHE_SCHEMA, "funds": {"000001": one}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(service.time, "time", lambda: 1002.0)
    assert set(service._load_returns_nav_cache(store)) == {"000001"}

    # 模拟另一个进程在本进程 memo 之后提交同账户基金；persist 必须按新身份重读并 merge。
    two = service._make_nav_cache_entry("000002", list(BASE), 1001.0, 1001.0, 4)
    path.write_text(
        json.dumps({
            "schema": service._NAV_DISK_CACHE_SCHEMA,
            "funds": {"000001": one, "000002": two},
        }),
        encoding="utf-8",
    )
    changed = [dict(row) for row in BASE]
    changed[0]["DWJZ"] = "1.06"
    update = service._make_nav_cache_entry("000001", changed, 1002.0, 1002.0, 4)
    service._persist_returns_nav_cache(
        store, {"000001": update}, ["000001", "000002"],
    )

    original_load = service.core_config.load_json_file
    loads = {"count": 0}

    def counted(*args, **kwargs):
        loads["count"] += 1
        return original_load(*args, **kwargs)

    monkeypatch.setattr(service.core_config, "load_json_file", counted)
    persisted = service._load_returns_nav_cache(store)
    assert set(persisted) == {"000001", "000002"}
    assert persisted["000001"]["records"][0]["DWJZ"] == "1.06"
    assert loads["count"] == 0


def test_cold_restart_reuses_complete_account_cache(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    calls = []
    monkeypatch.setattr(service.time, "time", lambda: 1000.0)

    def fetch(code, *, max_pages, require_complete, cache_result=True, skip_cache_read=False):
        calls.append((code, max_pages, require_complete, cache_result, skip_cache_read))
        return list(BASE)

    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}]
    first, unavailable = service._fetch_nav_records(
        funds, max_pages=4, require_complete=True, store=store,
    )
    second, second_unavailable = service._fetch_nav_records(
        funds, max_pages=4, require_complete=True, store=store,
    )

    assert first == second == {"000001": BASE}
    assert unavailable == second_unavailable == []
    assert calls == [("000001", 4, True, True, False)]
    payload = json.loads(service._returns_nav_cache_path(store).read_text(encoding="utf-8"))
    assert payload["schema"] == service._NAV_DISK_CACHE_SCHEMA
    assert stat.S_IMODE(service._returns_nav_cache_path(store).stat().st_mode) == 0o600


def test_stale_cache_incrementally_applies_updates_and_deletions(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    now = {"value": 1000.0}
    calls = []
    incremental = _records(
        ("2026-09-05", "1.06", "1.92"),
        ("2026-09-04", "1.05", "2.94"),
        ("2026-09-02", "1.02", "1.00"),
    )

    def fetch(_code, *, max_pages, require_complete, cache_result=True, skip_cache_read=False):
        calls.append((max_pages, require_complete, cache_result, skip_cache_read))
        return list(BASE if len(calls) == 1 else incremental)

    monkeypatch.setattr(service.time, "time", lambda: now["value"])
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}]
    service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=store)
    now["value"] += service._NAV_DISK_CACHE_TTL_SEC + 1
    refreshed, unavailable = service._fetch_nav_records(
        funds, max_pages=4, require_complete=True, store=store,
    )

    assert calls == [(4, True, True, False), (2, True, False, True)]
    assert unavailable == []
    assert [row["FSRQ"] for row in refreshed["000001"]] == [
        "2026-09-05", "2026-09-04", "2026-09-02", "2026-09-01",
    ]
    assert refreshed["000001"][1]["DWJZ"] == "1.05"
    persisted = service._load_returns_nav_cache(store)["000001"]["records"]
    assert persisted[0]["FSRQ"] == "2026-09-05"


def test_expired_cache_fetch_failure_is_unavailable_without_rewriting(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    now = {"value": 1000.0}
    calls = {"count": 0}

    def fetch(_code, **_kwargs):
        calls["count"] += 1
        return list(BASE) if calls["count"] == 1 else []

    monkeypatch.setattr(service.time, "time", lambda: now["value"])
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}]
    service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=store)
    cache_path = service._returns_nav_cache_path(store)
    before = cache_path.read_bytes()
    now["value"] += service._NAV_DISK_CACHE_TTL_SEC + 1
    records, unavailable = service._fetch_nav_records(
        funds, max_pages=4, require_complete=True, store=store,
    )

    assert records == {"000001": []}
    assert unavailable == ["000001"]
    assert cache_path.read_bytes() == before


def test_nonoverlapping_incremental_is_replaced_only_by_complete_full_fetch(
        tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    now = {"value": 1000.0}
    calls = []
    no_overlap = _records(("2026-10-02", "1.20", "1"), ("2026-10-01", "1.19", "1"))
    replacement = [*no_overlap, *BASE]

    def fetch(_code, *, max_pages, require_complete, cache_result=True, skip_cache_read=False):
        calls.append((max_pages, require_complete, cache_result, skip_cache_read))
        return [list(BASE), no_overlap, replacement][len(calls) - 1]

    monkeypatch.setattr(service.time, "time", lambda: now["value"])
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}]
    service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=store)
    now["value"] += service._NAV_DISK_CACHE_TTL_SEC + 1
    records, unavailable = service._fetch_nav_records(
        funds, max_pages=4, require_complete=True, store=store,
    )

    assert calls == [
        (4, True, True, False),
        (2, True, False, True),
        (4, True, True, True),
    ]
    assert unavailable == []
    assert records["000001"] == replacement


def test_weekly_full_refresh_updates_correction_outside_incremental_window(
        tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    now = {"value": 1000.0}
    corrected = [dict(row) for row in BASE]
    corrected[-1]["DWJZ"] = "0.99"
    calls = []

    def fetch(_code, *, max_pages, require_complete, cache_result=True, skip_cache_read=False):
        calls.append((max_pages, require_complete, cache_result, skip_cache_read))
        return list(BASE if len(calls) == 1 else corrected)

    monkeypatch.setattr(service.time, "time", lambda: now["value"])
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}]
    service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=store)
    now["value"] += service._NAV_DISK_FULL_REFRESH_SEC + 1
    records, unavailable = service._fetch_nav_records(
        funds, max_pages=4, require_complete=True, store=store,
    )

    assert calls == [(4, True, True, False), (4, True, True, True)]
    assert unavailable == []
    assert records["000001"][-1]["DWJZ"] == "0.99"


def test_coverage_expansion_bypasses_process_cache(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    calls = []

    def fetch(_code, *, max_pages, require_complete, cache_result=True, skip_cache_read=False):
        calls.append((max_pages, cache_result, skip_cache_read))
        return list(BASE)

    monkeypatch.setattr(service.time, "time", lambda: 1000.0)
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}]
    service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=store)
    service._fetch_nav_records(funds, max_pages=5, require_complete=True, store=store)

    assert calls == [(4, True, False), (5, True, True)]


def test_nav_cache_isolated_by_account(tmp_path, monkeypatch):
    alice = _store(tmp_path, "alice")
    bob = _store(tmp_path, "bob")
    calls = []
    monkeypatch.setattr(service.time, "time", lambda: 1000.0)
    monkeypatch.setattr(
        service.FETCHER, "get_nav_full",
        lambda code, **_kwargs: calls.append(code) or list(BASE),
    )
    funds = [{"code": "000001"}]

    service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=alice)
    service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=bob)

    assert calls == ["000001", "000001"]
    assert service._returns_nav_cache_path(alice) != service._returns_nav_cache_path(bob)


def test_corrupt_cache_fails_closed_to_network(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    service._returns_nav_cache_path(store).write_text(
        json.dumps({
            "schema": service._NAV_DISK_CACHE_SCHEMA,
            "funds": {"000001": {
                "records": [{"FSRQ": "bad", "DWJZ": "999"}],
                "refreshed_at": 1000.0,
                "full_refreshed_at": 1000.0,
                "max_pages": 4,
            }},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(service.time, "time", lambda: 1000.0)
    monkeypatch.setattr(service.FETCHER, "get_nav_full", lambda *_args, **_kwargs: [])

    records, unavailable = service._fetch_nav_records(
        [{"code": "000001"}], max_pages=4, require_complete=True, store=store,
    )

    assert records == {"000001": []}
    assert unavailable == ["000001"]


def test_non_strict_fetch_never_populates_durable_cache(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    monkeypatch.setattr(
        service.FETCHER, "get_nav_full", lambda *_args, **_kwargs: list(BASE),
    )

    records, unavailable = service._fetch_nav_records(
        [{"code": "000001"}], max_pages=4, require_complete=False, store=store,
    )

    assert records == {"000001": BASE}
    assert unavailable == []
    assert not service._returns_nav_cache_path(store).exists()


def test_future_timestamp_is_rejected_and_replaced_by_current_fetch(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    now = 1000.0
    future = service._make_nav_cache_entry("000001", list(BASE), 2000.0, 2000.0, 4)
    service._returns_nav_cache_path(store).write_text(
        json.dumps({"schema": service._NAV_DISK_CACHE_SCHEMA, "funds": {"000001": future}}),
        encoding="utf-8",
    )
    corrected = [dict(row) for row in BASE]
    corrected[0]["DWJZ"] = "1.05"
    monkeypatch.setattr(service.time, "time", lambda: now)
    monkeypatch.setattr(
        service.FETCHER, "get_nav_full", lambda *_args, **_kwargs: corrected,
    )

    records, unavailable = service._fetch_nav_records(
        [{"code": "000001"}], max_pages=4, require_complete=True, store=store,
    )
    persisted = service._load_returns_nav_cache(store)["000001"]

    assert unavailable == []
    assert records["000001"][0]["DWJZ"] == "1.05"
    assert persisted["refreshed_at"] == now


@pytest.mark.parametrize("error", [ValueError("bad"), TypeError("bad"), RecursionError("bad")])
def test_loader_exceptions_fail_closed_to_network(tmp_path, monkeypatch, error):
    store = _store(tmp_path, "alice")
    calls = []
    monkeypatch.setattr(service.core_config, "load_json_file", lambda *_args: (_ for _ in ()).throw(error))
    monkeypatch.setattr(
        service.FETCHER, "get_nav_full",
        lambda code, **_kwargs: calls.append(code) or list(BASE),
    )

    records, unavailable = service._fetch_nav_records(
        [{"code": "000001"}], max_pages=4, require_complete=True, store=store,
    )

    assert records == {"000001": BASE}
    assert unavailable == []
    assert calls == ["000001"]


def test_incremental_merge_caps_full_5000_row_cache_without_deep_refetch(
        tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    now = {"value": 1000.0}
    latest = date(2026, 9, 1)
    full = [
        {"FSRQ": (latest - timedelta(days=index)).isoformat(), "DWJZ": "1", "JZZZL": "0"}
        for index in range(5000)
    ]
    incremental = [
        {"FSRQ": (latest + timedelta(days=1)).isoformat(), "DWJZ": "1.01", "JZZZL": "1"},
        *full[:39],
    ]
    calls = []

    def fetch(_code, *, max_pages, require_complete, cache_result=True, skip_cache_read=False):
        calls.append((max_pages, cache_result, skip_cache_read))
        return full if len(calls) == 1 else incremental

    monkeypatch.setattr(service.time, "time", lambda: now["value"])
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}]
    service._fetch_nav_records(funds, max_pages=250, require_complete=True, store=store)
    now["value"] += service._NAV_DISK_CACHE_TTL_SEC + 1
    records, unavailable = service._fetch_nav_records(
        funds, max_pages=250, require_complete=True, store=store,
    )

    assert calls == [(250, True, False), (2, False, True)]
    assert unavailable == []
    assert len(records["000001"]) == 5000
    assert records["000001"][0]["FSRQ"] == "2026-09-02"


def test_deeper_memory_result_is_sliced_to_requested_persistent_window(
        tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    latest = date(2026, 9, 1)
    deep = [
        {"FSRQ": (latest - timedelta(days=index)).isoformat(), "DWJZ": "1", "JZZZL": "0"}
        for index in range(6000)
    ]
    monkeypatch.setattr(service.time, "time", lambda: 1000.0)
    monkeypatch.setattr(service.FETCHER, "get_nav_full", lambda *_args, **_kwargs: deep)

    records, unavailable = service._fetch_nav_records(
        [{"code": "000001"}], max_pages=250, require_complete=True, store=store,
    )
    persisted = service._load_returns_nav_cache(store)["000001"]

    assert unavailable == []
    assert len(records["000001"]) == len(persisted["records"]) == 5000
    assert records["000001"] == deep[:5000]


# ── v1.12.12:收益日历共用同一份官净缓存 ──────────────────────────────────────

def test_calendar_falls_back_to_validated_cache_when_refresh_fails(tmp_path, monkeypatch):
    """allow_stale(收益日历)：刷新失败退回已校验旧官净并单列 stale；收益走势旧契约不变。"""
    store = _store(tmp_path, "alice")
    now = {"value": 1000.0}
    calls = {"count": 0}

    def fetch(_code, **_kwargs):
        calls["count"] += 1
        return list(BASE) if calls["count"] == 1 else []

    monkeypatch.setattr(service.time, "time", lambda: now["value"])
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}]
    service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=store)
    before = service._returns_nav_cache_path(store).read_bytes()
    now["value"] += service._NAV_DISK_CACHE_TTL_SEC + 1

    calendar = service.fetch_official_nav_records(
        funds, max_pages=4, require_complete=True, store=store, allow_stale=True,
    )
    assert calendar.records_by_code == {"000001": BASE}
    assert calendar.stale_codes == ["000001"] and calendar.unavailable == []
    assert service._returns_nav_cache_path(store).read_bytes() == before   # 旧官净不被刷新时间冒充

    trend, unavailable = service._fetch_nav_records(funds, max_pages=4, require_complete=True, store=store)
    assert trend == {"000001": []} and unavailable == ["000001"]


def test_gap_codes_force_one_strict_deep_fetch_inside_ttl(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    calls = []

    def fetch(code, *, max_pages, require_complete, cache_result=True, skip_cache_read=False):
        calls.append((code, max_pages, cache_result, skip_cache_read))
        return list(BASE)

    monkeypatch.setattr(service.time, "time", lambda: 1000.0)
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    funds = [{"code": "000001"}, {"code": "000002"}]
    service.fetch_official_nav_records(funds, max_pages=4, require_complete=True, store=store)
    calls.clear()
    service.fetch_official_nav_records(
        funds, max_pages=4, require_complete=True, store=store, force_full_codes=["000002"],
    )
    # TTL 内只有被点名的缺口基金重新严格深抓，且绕过进程内缓存。
    assert calls == [("000002", 4, True, True)]
    # 磁盘里还没有条目的缺口基金同样绕过进程内 5 分钟缓存，确保真的重抓上游。
    calls.clear()
    service.fetch_official_nav_records(
        [{"code": "000003"}], max_pages=4, require_complete=True, store=store, force_full_codes=["000003"],
    )
    assert calls == [("000003", 4, True, True)]


def test_history_policy_is_forwarded_only_when_given(tmp_path, monkeypatch):
    store = _store(tmp_path, "alice")
    seen = []

    def fetch(_code, **kwargs):
        seen.append(kwargs.get("policy"))
        return list(BASE)

    monkeypatch.setattr(service.time, "time", lambda: 1000.0)
    monkeypatch.setattr(service.FETCHER, "get_nav_full", fetch)
    policy = service.history_policy(budget_seconds=30)
    service.fetch_official_nav_records(
        [{"code": "000001"}], max_pages=4, require_complete=True, store=None, policy=policy,
    )
    service.fetch_official_nav_records([{"code": "000002"}], max_pages=4, require_complete=True, store=store)
    assert seen[0] is policy and seen[1] is None
    assert policy.deadline is not None and policy.request_timeout() == (3.05, 5.0)

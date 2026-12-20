"""慢计算隔离、资金事实失效、有界并发与 HTTP 冷启动契约。"""

import json
import logging
import math
import os
import time
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Event, Lock
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from web import cache_only, fund_ops
from web.cache_state import invalidate_read_cache
from web.routes import api_routes
from web.services import page_refresh as service
from web.services import monitor_service
from web.services.page_refresh import BuiltPage, PageRefresh, StaleBuild
from tests.store_helpers import FakeStore

STORE = FakeStore()   # T57:get_monitor_result 必传 store;本文件只用它当 scope 令牌


@pytest.fixture(autouse=True)
def dashboard_snapshot_version(monkeypatch):

    monkeypatch.setenv("FC_VERSION", "test-version")


def settled(pages):
    """等待后台收尾，测试不依赖碰巧完成的线程调度。

    构建收尾先清 running 槽、后写 page.refresh 日志：只看 running 会早于日志返回，紧接着断言
    日志就偶发失败(并行跑全量时实测)。fixture 管理的实例另有在途构建计数，等它也归零。"""
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        with pages._lock:
            idle = not pages._running
        if idle and getattr(pages, "_inflight_builds", lambda: 0)() == 0:
            return
        time.sleep(0.005)
    pytest.fail("后台工作未收尾")


def _count_inflight_builds(manager):
    """给构建入口包一层在途计数(含收尾日志)，供 settled() 判断真正收尾。"""
    lock = Lock()
    inflight = [0]
    real_build = manager._build

    def tracked(*args, **kwargs):
        with lock:
            inflight[0] += 1
        try:
            return real_build(*args, **kwargs)
        finally:
            with lock:
                inflight[0] -= 1

    manager._build = tracked
    manager._inflight_builds = lambda: inflight[0]


@pytest.fixture
def pages():
    manager = PageRefresh()
    _count_inflight_builds(manager)
    manager.start()
    yield manager
    manager.stop()
    settled(manager)


def dashboard(value=1):
    return BuiltPage({"valuation": {"funds": [value], "server_elapsed_ms": 999}})


def persist_dashboard(store, value, completed_wall=None, *, variant=""):

    token_reader = lambda: service.source_token(store)  # noqa: E731
    return service._save_dashboard_snapshot(
        store, value, completed_wall or time.time(),
        expected_source_token=token_reader(),
        expected_identity=service._dashboard_disk_identity(store),
        token_reader=token_reader, variant=variant,
    )


def test_variant_snapshot_save_retires_legacy_unscoped_snapshot(tmp_path):
    """分角色快照落盘后删除不再读写的旧快照；未分角色的保存不会删自己。"""
    store = FakeStore(username="owner", root=tmp_path / "owner")
    token_reader = lambda: service.source_token(store)  # noqa: E731
    identity = service._dashboard_disk_identity(store)
    legacy = service._dashboard_snapshot_path(store)
    assert persist_dashboard(store, dashboard("legacy"))
    assert legacy.exists()
    assert service._save_dashboard_snapshot(
        store, dashboard("scoped"), time.time(), expected_source_token=token_reader(),
        expected_identity=identity, token_reader=token_reader, variant="nonadmin",
    )
    assert not legacy.exists()
    assert service._dashboard_snapshot_path(store, "nonadmin").exists()
    assert service._load_dashboard_snapshot(
        store, variant="nonadmin",
    )[0].payload["valuation"]["funds"] == ["scoped"]


def test_identity_race_after_write_keeps_legacy_snapshot(tmp_path):
    """分角色快照写盘后若最终身份校验失败，本轮快照无效，旧快照必须保留。"""
    store = FakeStore(username="owner", root=tmp_path / "owner")
    assert persist_dashboard(store, dashboard("legacy"))
    legacy = service._dashboard_snapshot_path(store)
    expected = service.source_token(store)
    reads = []

    def racing_token():
        reads.append(1)
        return expected if len(reads) == 1 else "changed-after-write"

    assert not service._save_dashboard_snapshot(
        store, dashboard("scoped"), time.time(), expected_source_token=expected,
        expected_identity=service._dashboard_disk_identity(store), token_reader=racing_token,
        variant="nonadmin",
    )
    assert len(reads) == 2
    assert legacy.exists()


def test_legacy_snapshot_cleanup_failure_does_not_fail_save(tmp_path, monkeypatch):
    store = FakeStore(username="owner", root=tmp_path / "owner")
    token_reader = lambda: service.source_token(store)  # noqa: E731
    assert persist_dashboard(store, dashboard("legacy"))
    legacy = service._dashboard_snapshot_path(store)
    real_unlink = Path.unlink

    def deny_legacy(self, *args, **kwargs):
        if self == legacy:
            raise PermissionError("denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", deny_legacy)
    assert service._save_dashboard_snapshot(
        store, dashboard("scoped"), time.time(), expected_source_token=token_reader(),
        expected_identity=service._dashboard_disk_identity(store), token_reader=token_reader,
        variant="admin",
    )
    assert legacy.exists()


def test_dashboard_disk_snapshot_isolated_by_access_scope(tmp_path):
    store = FakeStore(username="owner", root=tmp_path / "owner")
    token_reader = lambda: service.source_token(store)  # noqa: E731
    identity = service._dashboard_disk_identity(store)
    now = time.time()
    for variant, value in (("admin", "system"), ("nonadmin", "account")):
        assert service._save_dashboard_snapshot(
            store, dashboard(value), now, expected_source_token=token_reader(),
            expected_identity=identity, token_reader=token_reader, variant=variant,
        )
    assert service._load_dashboard_snapshot(store, variant="admin")[0].payload["valuation"]["funds"] == ["system"]
    assert service._load_dashboard_snapshot(store, variant="nonadmin")[0].payload["valuation"]["funds"] == ["account"]
    assert service._load_dashboard_snapshot(store, variant="admin")[0].payload["valuation"]["funds"] == ["system"]


def test_cold_and_stale_reads_never_wait_for_blocked_builder():
    now = [100.0]
    pages = PageRefresh(clock=lambda: now[0])
    pages.start()
    gate = Event()
    entered = Event()
    calls = []
    key = ("dashboard", "user")

    def slow():
        calls.append(1)
        entered.set()
        assert gate.wait(3)
        return dashboard(len(calls))

    try:
        result = pages.read(key, lambda: (), slow)
        assert result.status_code == 202
        assert entered.wait(1)
        assert pages.read(key, lambda: (), slow).status_code == 202
        assert len(calls) == 1
        gate.set()
        settled(pages)
        first = pages.read(key, lambda: (), slow)
        assert first["refresh"]["state"] == "fresh"
        assert first["valuation"]["server_elapsed_ms"] is None
        gate.clear()
        entered.clear()
        now[0] += 11
        cached = pages.read(key, lambda: (), slow)
        assert entered.wait(1)
        assert cached["valuation"]["funds"] == [1]
        assert cached["refresh"]["state"] == "refreshing"
        assert cached["refresh"]["computed_at"] == first["refresh"]["computed_at"]
        assert cached["refresh"]["age_ms"] == 11000
        cached["valuation"]["funds"].append(999)
        assert pages.read(key, lambda: (), slow)["valuation"]["funds"] == [1]
        assert len(calls) == 2
    finally:
        gate.set()
        pages.stop()
        settled(pages)


def test_capacity_concurrency_and_waiting_list_are_bounded():
    pages = PageRefresh(workers=2, capacity=3)
    pages.start()
    gate = Event()
    calls = []

    def slow():
        calls.append(1)
        assert gate.wait(3)
        return dashboard()

    try:
        for user in range(20):
            assert pages.read(("dashboard", user), lambda: (), slow).status_code == 202
        assert len(pages._running) == 2
        assert len(pages._entries) == 3
        assert len(pages._waiting) <= 3
    finally:
        pages.stop()
        gate.set()
        settled(pages)
    assert len(calls) == 2


def test_invalidation_discards_inflight_result_and_refuses_old_snapshot(pages):
    token = [1]
    gate = Event()
    entered = Event()
    key = ("dashboard", "user")

    def slow():
        entered.set()
        assert gate.wait(3)
        return dashboard("old")

    try:
        pages.read(key, lambda: tuple(token), slow)
        assert entered.wait(1)
        token[0] = 2
        assert pages.read(key, lambda: tuple(token), slow).status_code == 202
    finally:
        gate.set()
    settled(pages)
    assert pages.read(key, lambda: tuple(token), lambda: dashboard("new")).status_code == 202
    settled(pages)
    assert pages.read(key, lambda: tuple(token), slow)["valuation"]["funds"] == ["new"]
    token[0] = 3
    assert pages.read(key, lambda: tuple(token), slow).status_code == 202


def test_source_token_covers_portfolio_epoch_user_path_and_beijing_day(tmp_path, monkeypatch):
    store = SimpleNamespace(username="page-test", root=tmp_path, funds_file=tmp_path / "funds.json")
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    initial = service.source_token(store)
    store.funds_file.write_text("[]")
    written = service.source_token(store)
    assert written != initial
    invalidate_read_cache("positions", scope=store.username)
    invalidated = service.source_token(store)
    assert invalidated != written
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 10))
    assert service.source_token(store) != invalidated


def test_dashboard_snapshot_restores_first_real_payload_after_process_restart(tmp_path, monkeypatch):
    """冷启动第一请求直接拿最近成功资产，同时仍会按正常 TTL 后台更新。"""
    root = tmp_path / "users" / "alice"
    root.mkdir(parents=True)
    funds_file = root / "funds.json"
    user_cache_file = root / "user_cache.json"
    quant_cache_file = tmp_path / "quant_engine_cache.json"
    funds_file.write_text('{"funds": []}', encoding="utf-8")
    user_cache_file.write_text('{"funds": {}}', encoding="utf-8")
    quant_cache_file.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache_file)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    store = SimpleNamespace(
        username="alice", root=root, funds_file=funds_file, user_cache_file=user_cache_file,
    )
    assert persist_dashboard(store, dashboard("persisted"))

    pages = PageRefresh()
    pages.start()
    key = ("dashboard", ("alice", str(root)), ())
    calls = []
    try:
        pages.restore_dashboard(key, lambda: service.source_token(store), store)
        result = pages.read(
            key, lambda: service.source_token(store),
            lambda: calls.append(1) or dashboard("rebuilt"),
            persistent_token_reader=lambda: service._dashboard_disk_identity(store),
        )
        assert result["valuation"]["funds"] == ["persisted"]
        assert result["refresh"]["state"] == "fresh"
        assert calls == []
    finally:
        pages.stop()
        settled(pages)


def _snapshot_then_drift(tmp_path, monkeypatch, changed):
    """落一份首页快照后改动一类盘上事实；返回 (store, root)。"""
    root = tmp_path / "users" / "alice"
    root.mkdir(parents=True)
    files = {
        "funds": root / "funds.json",
        "user_cache": root / "user_cache.json",
        "quant_cache": tmp_path / "quant_engine_cache.json",
        "anchor_overrides": tmp_path / "anchor_overrides.json",
        "anchor_resolve_cache": tmp_path / "anchor_resolve_cache.json",
        "nav_confirm_log": tmp_path / "nav_confirm_log.json",
    }
    for path in files.values():
        path.write_text('{}', encoding="utf-8")
    files["funds"].write_text('{"funds":[{"code":"000001"}]}', encoding="utf-8")
    files["quant_cache"].write_text(
        '{"_version":"' + service.config.CACHE_VERSION + '","000001":{"actual":{"nav":1,"ljjz":1}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(service.config, "clean_expired_cache", lambda data: data)
    monkeypatch.setattr(service.config, "CACHE_FILE", files["quant_cache"])
    monkeypatch.setattr(service.nav_confirm_log, "_LOG_FILE", files["nav_confirm_log"])
    day = [date(2026, 9, 28)]
    monkeypatch.setattr(service, "today_bjt", lambda: day[0])
    store = SimpleNamespace(
        username="alice", root=root, funds_file=files["funds"],
        user_cache_file=files["user_cache"],
    )
    assert persist_dashboard(store, dashboard("old-money"))
    if changed == "day":
        day[0] = date(2026, 9, 29)
    elif changed == "quant_cache":
        before = files[changed].stat()
        files[changed].write_text(
            '{"_version":"' + service.config.CACHE_VERSION + '","000001":{"actual":{"nav":2,"ljjz":2}}}',
            encoding="utf-8",
        )
        # Same-size writes on tmpfs may retain mtime/ctime, hiding the update
        # from the stat-based monetary-fact identity.
        os.utime(files[changed], ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
        after = files[changed].stat()
        assert (after.st_dev, after.st_ino, after.st_size) == (
            before.st_dev, before.st_ino, before.st_size,
        )
        assert after.st_mtime_ns != before.st_mtime_ns
    elif changed == "user_cache":
        files[changed].write_text(
            '{"funds":{"000001":{"buy_ljjz_map":{"2026-09-01":{"ljjz":2,"dwjz":1}}}}}',
            encoding="utf-8",
        )
    elif changed == "nav_confirm_log":
        files[changed].write_text('{"funds":{"000001":{"events":[{"nav":2}]}}}', encoding="utf-8")
    else:
        files[changed].write_text('{"changed": true}', encoding="utf-8")
    return store, root


@pytest.mark.parametrize("changed", ["funds", "day"])
def test_dashboard_snapshot_rejects_funds_and_day_drift(tmp_path, monkeypatch, changed):
    """持仓(资金文件)或跨日变化不得回显旧金额。"""
    store, root = _snapshot_then_drift(tmp_path, monkeypatch, changed)
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", ("alice", str(root)), ())
    try:
        pages.restore_dashboard(key, lambda: service.source_token(store), store)
        result = pages.read(key, lambda: service.source_token(store), lambda: dashboard("fresh"))
        assert result.status_code == 202
    finally:
        pages.stop()
        settled(pages)


@pytest.mark.parametrize("changed", ["user_cache", "quant_cache", "nav_confirm_log"])
def test_dashboard_snapshot_serves_old_after_official_fact_drift(tmp_path, monkeypatch, changed):
    'v1.12.41。'
    store, root = _snapshot_then_drift(tmp_path, monkeypatch, changed)
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", ("alice", str(root)), ())
    readers = {
        "persistent_token_reader": lambda: service._dashboard_disk_identity(store),
        "serve_token_reader": lambda: service._dashboard_disk_identity(store, tolerate_unstable_money=True),
    }
    try:
        pages.restore_dashboard(key, lambda: service.source_token(store), store)
        result = pages.read(key, lambda: service.source_token(store), lambda: dashboard("fresh"), **readers)
        assert result["valuation"]["funds"] == ["old-money"]
        assert result["refresh"]["state"] == "refreshing"
        settled(pages)
        rebuilt = pages.read(key, lambda: service.source_token(store), lambda: dashboard("unused"), **readers)
        assert rebuilt["valuation"]["funds"] == ["fresh"]
    finally:
        pages.stop()
        settled(pages)


def test_dashboard_snapshot_is_account_local(tmp_path, monkeypatch):
    quant_cache_file = tmp_path / "quant_engine_cache.json"
    quant_cache_file.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache_file)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    stores = {}
    for username in ("alice", "bob"):
        root = tmp_path / "users" / username
        root.mkdir(parents=True)
        funds = root / "funds.json"
        user_cache = root / "user_cache.json"
        funds.write_text('{}', encoding="utf-8")
        user_cache.write_text('{}', encoding="utf-8")
        stores[username] = SimpleNamespace(
            username=username, root=root, funds_file=funds, user_cache_file=user_cache,
        )
    assert persist_dashboard(stores["alice"], dashboard("alice-assets"))

    assert service._load_dashboard_snapshot(stores["alice"])[0].payload["valuation"]["funds"] == [
        "alice-assets"
    ]
    assert service._load_dashboard_snapshot(stores["bob"]) is None


def test_restored_dashboard_refresh_can_publish_cache_updates(tmp_path, monkeypatch):
    """恢复条目的后台构建会改量化缓存；该自更新不能把新结果误杀成永久 202。"""
    root = tmp_path / "users" / "alice"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    store = SimpleNamespace(
        username="alice", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    assert persist_dashboard(store, dashboard("old"), time.time() - service.FRESH_SECONDS - 1)
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", ("alice", str(root)), ())

    def build():
        quant_cache.write_text('{"actual": "new"}', encoding="utf-8")
        return dashboard("new")

    try:
        pages.restore_dashboard(key, lambda: service.source_token(store), store)
        pages.read(
            key, lambda: service.source_token(store), build,
            persistent_token_reader=lambda: service._dashboard_disk_identity(store),
        )
        settled(pages)
        result = pages.read(
            key, lambda: service.source_token(store), lambda: dashboard("unexpected"),
            persistent_token_reader=lambda: service._dashboard_disk_identity(store),
        )
        assert result["valuation"]["funds"] == ["new"]
    finally:
        pages.stop()
        settled(pages)


def test_snapshot_persist_refuses_identity_captured_before_fact_drift(tmp_path, monkeypatch):
    """P2 回归：构建收尾身份之后事实变化，不能把新身份贴到旧 payload。"""
    root = tmp_path / "users" / "alice"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    store = SimpleNamespace(
        username="alice", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    token_reader = lambda: service.source_token(store)  # noqa: E731
    source = token_reader()
    identity = service._dashboard_disk_identity(store)
    quant_cache.write_text('{"official": "new"}', encoding="utf-8")

    assert not service._save_dashboard_snapshot(
        store, dashboard("old"), time.time(), expected_source_token=source,
        expected_identity=identity, token_reader=token_reader,
    )
    assert not service._dashboard_snapshot_path(store).exists()


def test_snapshot_persist_refuses_source_generation_drift(tmp_path, monkeypatch):
    """盘上 stat 未变但写接口已发出失效代次时，同样不得持久化旧结果。"""
    root = tmp_path / "users" / "source-race"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    store = SimpleNamespace(
        username="source-race", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    token_reader = lambda: service.source_token(store)  # noqa: E731
    source = token_reader()
    identity = service._dashboard_disk_identity(store)
    invalidate_read_cache("positions", scope=store.username)

    assert not service._save_dashboard_snapshot(
        store, dashboard("old"), time.time(), expected_source_token=source,
        expected_identity=identity, token_reader=token_reader,
    )
    assert not service._dashboard_snapshot_path(store).exists()


def test_build_stabilizes_durable_payload_after_external_cache_write(tmp_path, monkeypatch):
    """首轮读完后外部 cache 写入时，盘上快照必须来自稳定的第二次投影。"""
    root = tmp_path / "users" / "stabilize"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    store = SimpleNamespace(
        username="stabilize", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", (store.username, str(root)), ())
    calls = []

    def build():
        calls.append(1)
        if len(calls) == 1:
            payload = dashboard("old")
            quant_cache.write_text('{"official": "new"}', encoding="utf-8")
            return payload
        return dashboard("new")

    token_reader = lambda: service.source_token(store)  # noqa: E731
    identity_reader = lambda: service._dashboard_disk_identity(store)  # noqa: E731

    def persist(value, completed_wall, source, identity):
        return service._save_dashboard_snapshot(
            store, value, completed_wall, expected_source_token=source,
            expected_identity=identity, token_reader=token_reader,
        )

    try:
        assert pages.read(
            key, token_reader, build, persist=persist,
            persistent_token_reader=identity_reader,
        ).status_code == 202
        settled(pages)
        restored = service._load_dashboard_snapshot(store)
        assert len(calls) == 2
        assert restored[0].payload["valuation"]["funds"] == ["new"]
        # 当前进程仍发布首轮业务结果；稳定化只服务下次重启，不改现有响应语义。
        assert pages.read(
            key, token_reader, build, persist=persist,
            persistent_token_reader=identity_reader,
        )["valuation"]["funds"] == ["old"]
    finally:
        pages.stop()
        settled(pages)


def test_auxiliary_stabilization_exception_keeps_first_value(tmp_path, monkeypatch):
    """辅助投影异常只放弃持久快照，首份成功结果仍是 fresh 内存值。"""
    root = tmp_path / "users" / "aux-error"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    store = SimpleNamespace(
        username="aux-error", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", (store.username, str(root)), ())
    calls = []

    def build():
        calls.append(1)
        if len(calls) == 1:
            quant_cache.write_text('{"changed": true}', encoding="utf-8")
            return dashboard("first")
        raise StaleBuild("辅助结果失效")

    token_reader = lambda: service.source_token(store)  # noqa: E731
    try:
        pages.read(
            key, token_reader, build, persist=lambda *_: None,
            persistent_token_reader=lambda: service._dashboard_disk_identity(store),
        )
        settled(pages)
        result = pages.read(key, token_reader, build)
        assert result["valuation"]["funds"] == ["first"]
        assert result["refresh"]["state"] == "fresh"
        assert pages._entries[key].failed is False
    finally:
        pages.stop()
        settled(pages)


def test_first_value_is_readable_while_stabilization_is_still_running(tmp_path, monkeypatch):
    root = tmp_path / "users" / "aux-latency"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    store = SimpleNamespace(
        username="aux-latency", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", (store.username, str(root)), ())
    stabilizing = Event()
    release = Event()
    calls = []

    def build():
        calls.append(1)
        if len(calls) == 1:
            quant_cache.write_text('{"changed": true}', encoding="utf-8")
            return dashboard("first")
        stabilizing.set()
        assert release.wait(3)
        return dashboard("stable")

    token_reader = lambda: service.source_token(store)  # noqa: E731
    try:
        pages.read(
            key, token_reader, build, persist=lambda *_: None,
            persistent_token_reader=lambda: service._dashboard_disk_identity(store),
        )
        assert stabilizing.wait(1)
        result = pages.read(key, token_reader, build)
        assert result["valuation"]["funds"] == ["first"]
        release.set()
        settled(pages)
    finally:
        release.set()
        pages.stop()
        settled(pages)


def test_cache_only_monitor_miss_never_runs_monitor(monkeypatch):
    """辅助投影遇到失效 monitor 槽须立即放弃，不能再发行情网络请求。"""
    calls = []
    monkeypatch.setattr(monitor_service, "_load_fund_list", lambda _store: [])
    monkeypatch.setattr(monitor_service, "_read_cached", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        monitor_service.monitor_engine, "run_monitor",
        lambda *_args, **_kwargs: calls.append(1),
    )

    with cache_only.cache_only_reads(), pytest.raises(cache_only.CacheOnlyMiss):
        monitor_service.get_monitor_result(store=STORE)
    assert calls == []


def test_cache_only_ljjz_miss_never_fetches_or_writes(monkeypatch):
    """辅助投影的 LJJZ 缺口只能中止，不能触网或落全局/账户缓存。"""
    submitted = []
    saved_global = []
    saved_user = []
    monkeypatch.setattr(
        fund_ops.GLOBAL_FETCH_POOL, "submit",
        lambda *_args, **_kwargs: submitted.append(1),
    )
    monkeypatch.setattr(fund_ops, "save_cache", lambda *_args, **_kwargs: saved_global.append(1))
    monkeypatch.setattr(
        fund_ops.user_cache_guard, "save_user_cache_guarded",
        lambda *_args, **_kwargs: saved_user.append(1),
    )

    with cache_only.cache_only_reads(), pytest.raises(cache_only.CacheOnlyMiss):
        fund_ops._fetch_ljjz_network([("000001", "2026-09-01")])
    assert submitted == []
    assert saved_global == []
    assert saved_user == []


def test_empty_quote_meta_round_trips_as_none(tmp_path, monkeypatch):
    root = tmp_path / "users" / "empty-quote"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    store = SimpleNamespace(
        username="empty-quote", root=root, funds_file=funds, user_cache_file=user_cache,
    )

    assert persist_dashboard(store, BuiltPage(dashboard("ok").payload, {}))
    raw = service.config.load_json_file(service._dashboard_snapshot_path(store), {})
    assert raw["quote_meta"] is None
    restored = service._load_dashboard_snapshot(store)
    assert restored is not None and restored[0].quote_meta is None


def test_save_json_file_default_keeps_two_argument_atomic_contract(tmp_path, monkeypatch):
    """普通 JSON 写入仍兼容既有的两参数原子写 wrapper。"""
    target = tmp_path / "ordinary.json"
    calls = []

    def two_argument_atomic(path, data):
        calls.append((path, data))

    monkeypatch.setattr(service.config, "_atomic_write_json", two_argument_atomic)
    service.config.save_json_file(target, {"value": 1})
    assert calls == [(target, {"value": 1})]


def test_save_json_file_explicit_mode_reaches_atomic_writer(tmp_path, monkeypatch):
    """敏感 JSON 写入显式把权限传到 replace 前的原子写阶段。"""
    target = tmp_path / "private.json"
    calls = []

    def mode_aware_atomic(path, data, *, mode=None):
        calls.append((path, data, mode))

    monkeypatch.setattr(service.config, "_atomic_write_json", mode_aware_atomic)
    service.config.save_json_file(target, {"secret": True}, mode=0o600)
    assert calls == [(target, {"secret": True}, 0o600)]


def test_dashboard_snapshot_post_replace_permission_failure_writes_unavailable_shell(
        tmp_path, monkeypatch):
    root = tmp_path / "users" / "private-file"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    store = SimpleNamespace(
        username="private-file", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    snapshot_path = service._dashboard_snapshot_path(store)
    with service._SNAPSHOT_PERSISTED_LOCK:
        service._SNAPSHOT_PERSISTED.pop(str(snapshot_path), None)
    real_chmod = service.os.chmod

    def fail_final_chmod(path, mode):
        # 两次原子写的临时文件 chmod 均成功；只让 replace 后的目标复核失败。
        if path == snapshot_path:
            raise PermissionError("denied after replace")
        return real_chmod(path, mode)

    monkeypatch.setattr(service.os, "chmod", fail_final_chmod)
    assert not persist_dashboard(store, dashboard("secret-assets"))
    raw = service.config.load_json_file(snapshot_path, {})
    assert raw == {"schema": "dashboard_snapshot_unavailable"}
    with service._SNAPSHOT_PERSISTED_LOCK:
        assert str(snapshot_path) not in service._SNAPSHOT_PERSISTED


def test_snapshot_persist_post_write_drift_stays_unservable(tmp_path, monkeypatch):
    """事实恰在原子写后变化时，返回失败且盘上旧身份下一次恢复必 miss。"""
    root = tmp_path / "users" / "alice"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    store = SimpleNamespace(
        username="alice", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    token_reader = lambda: service.source_token(store)  # noqa: E731
    source = token_reader()
    identity = service._dashboard_disk_identity(store)
    real_save = service.config.save_json_file

    def save_then_drift(path, data, **kwargs):
        real_save(path, data, **kwargs)
        funds.write_text('{"funds": [{"code": "000002"}]}', encoding="utf-8")

    monkeypatch.setattr(service.config, "save_json_file", save_then_drift)
    assert not service._save_dashboard_snapshot(
        store, dashboard("old"), time.time(), expected_source_token=source,
        expected_identity=identity, token_reader=token_reader,
    )
    assert service._load_dashboard_snapshot(store) is None


def test_dashboard_snapshot_rejects_cross_version_dirty_expired_and_future_quote(tmp_path, monkeypatch):
    root = tmp_path / "users" / "alice"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    monkeypatch.setenv("FC_VERSION", "v1")
    store = SimpleNamespace(
        username="alice", root=root, funds_file=funds, user_cache_file=user_cache,
    )

    assert persist_dashboard(store, dashboard("v1"))
    code_fingerprint = service._CODE_FINGERPRINT
    monkeypatch.setattr(service, "_CODE_FINGERPRINT", "same-version-hotfix")
    assert service._load_dashboard_snapshot(store) is None
    monkeypatch.setattr(service, "_CODE_FINGERPRINT", code_fingerprint)

    monkeypatch.setenv("FC_VERSION", "v2")
    assert service._load_dashboard_snapshot(store) is None

    monkeypatch.delenv("FC_VERSION")
    assert not persist_dashboard(store, dashboard("missing-version"))
    assert service._load_dashboard_snapshot(store) is None

    monkeypatch.setenv("FC_VERSION", "v1")
    snapshot_path = service._dashboard_snapshot_path(store)
    snapshot_path.write_text('{broken', encoding="utf-8")
    assert service._load_dashboard_snapshot(store) is None

    with service._SNAPSHOT_PERSISTED_LOCK:
        service._SNAPSHOT_PERSISTED.pop(str(snapshot_path), None)
    assert persist_dashboard(
        store, dashboard("expired"), time.time() - service.MAX_AGE_SECONDS - 1,
    )
    assert service._load_dashboard_snapshot(store) is not None

    with service._SNAPSHOT_PERSISTED_LOCK:
        service._SNAPSHOT_PERSISTED.pop(str(snapshot_path), None)
    future = time.time() + 60
    quoted = BuiltPage(
        dashboard("future").payload,
        {"published_wall": future, "published_monotonic": time.monotonic(), "seq": 1},
    )
    assert persist_dashboard(store, quoted)
    assert service._load_dashboard_snapshot(store) is None


def test_snapshot_persist_is_rate_limited_without_delaying_fact_changes(tmp_path, monkeypatch):
    root = tmp_path / "users" / "alice"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    for path in (funds, user_cache, quant_cache):
        path.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    store = SimpleNamespace(
        username="alice", root=root, funds_file=funds, user_cache_file=user_cache,
    )
    calls = []
    real_save = service.config.save_json_file

    def counted_save(path, data, **kwargs):
        calls.append(path)
        real_save(path, data, **kwargs)

    monkeypatch.setattr(service.config, "save_json_file", counted_save)
    now = time.time()
    assert persist_dashboard(store, dashboard("one"), now)
    assert persist_dashboard(store, dashboard("two"), now + 1)
    assert len(calls) == 1

    quant_cache.write_text('{"official": "changed"}', encoding="utf-8")
    assert persist_dashboard(store, dashboard("three"), now + 2)
    assert len(calls) == 2


def test_failure_cooldown_and_maximum_stale_age():
    now = [100.0]
    pages = PageRefresh(clock=lambda: now[0])
    pages.start()
    key = ("dashboard", "user")
    calls = []

    def failed():
        calls.append(1)
        raise RuntimeError("不应回显的上游细节")

    try:
        pages.read(key, lambda: (), failed)
        settled(pages)
        result = pages.read(key, lambda: (), failed)
        assert result.status_code == 503
        assert "上游细节" not in result.body.decode()
        assert len(calls) == 1
        now[0] += 11
        pages.read(key, lambda: (), lambda: dashboard())
        settled(pages)
        now[0] += 11
        pages.read(key, lambda: (), failed)
        settled(pages)
        assert pages.read(key, lambda: (), failed)["refresh"]["state"] == "error"
        now[0] += 901
        assert isinstance(pages.read(key, lambda: (), failed), JSONResponse)
    finally:
        pages.stop()
        settled(pages)


def test_idle_poll_at_300_seconds_returns_old_data_without_clearing_page():
    now = [100.0]
    pages = PageRefresh(clock=lambda: now[0])
    pages.start()
    gate = Event()
    key = ("dashboard", "user")
    try:
        pages.read(key, lambda: (), dashboard)
        settled(pages)
        now[0] += 301

        def slow():
            assert gate.wait(3)
            return dashboard(2)

        result = pages.read(key, lambda: (), slow)
        assert result["valuation"]["funds"] == [1]
        assert result["refresh"]["state"] == "refreshing"
        assert service.FRESH_SECONDS > 5
        assert service.MAX_AGE_SECONDS > 300
    finally:
        pages.stop()
        gate.set()
        settled(pages)


def test_fifo_gives_third_key_a_turn_before_hot_key_can_reclaim_worker():
    now = [100.0]
    pages = PageRefresh(workers=1, clock=lambda: now[0])
    pages.start()
    gates = {key: Event() for key in "abc"}
    entered = {key: Event() for key in "abc"}
    order = []

    def builder(key):
        def build():
            order.append(key)
            entered[key].set()
            assert gates[key].wait(3)
            return dashboard(key)
        return build

    try:
        for key in "abc":
            pages.read(("dashboard", key), lambda: (), builder(key))
        assert entered["a"].wait(1)
        gates["a"].set()
        assert entered["b"].wait(1)
        now[0] += 11
        pages.read(("dashboard", "a"), lambda: (), builder("a"))
        gates["b"].set()
        assert entered["c"].wait(1)
        assert order == ["a", "b", "c"]
    finally:
        pages.stop()
        for gate in gates.values():
            gate.set()
        settled(pages)


def test_failed_build_log_has_error_type_and_location_but_no_message(pages, caplog):
    """失败日志带异常类型与项目内抛出位置(此前只有 outcome=failed，returns_bootstrap 偶发失败无从定位)，
    异常消息可能含上游响应或金额，不进日志。"""
    def fail_upstream():
        raise RuntimeError("不应进日志的上游细节 12345.67")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        pages.read(("returns_bootstrap", "user"), lambda: (), fail_upstream)
        settled(pages)
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("page.refresh {")][-1]
    record = json.loads(line.split(" ", 1)[1])
    assert record["kind"] == "returns_bootstrap" and record["outcome"] == "failed"
    assert record["error"]["type"] == "RuntimeError"
    assert record["error"]["at"].startswith("tests/test_page_refresh.py:")
    assert record["error"]["at"].endswith(" fail_upstream")
    assert "上游细节" not in line and "12345.67" not in line


def test_failed_build_log_omits_error_when_build_succeeds(pages, caplog):
    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        pages.read(("dashboard", "user"), lambda: (), dashboard)
        settled(pages)
    line = [r.getMessage() for r in caplog.records if r.getMessage().startswith("page.refresh {")][-1]
    record = json.loads(line.split(" ", 1)[1])
    assert record["outcome"] == "published" and "error" not in record


def test_failure_location_skips_dependency_frames():
    """依赖库(venv)与标准库内的帧跳过：定位停在调用它的项目代码。"""
    import requests

    def call_dependency():
        requests.get("not-a-url")

    with pytest.raises(requests.exceptions.MissingSchema) as raised:
        call_dependency()
    reason = service._failure_reason(raised.value)
    assert reason["type"] == "requests.exceptions.MissingSchema"
    assert reason["at"].startswith("tests/test_page_refresh.py:")
    assert reason["at"].endswith(" call_dependency")


def test_failed_builds_back_off_5_15_30_seconds():
    now = [100.0]
    pages = PageRefresh(clock=lambda: now[0])
    pages.start()
    calls = []
    key = ("dashboard", "user")

    def fail():
        calls.append(1)
        raise RuntimeError("故障")

    try:
        pages.read(key, lambda: (), fail)
        for count, delay in enumerate((5, 15, 30), start=1):
            settled(pages)
            response = pages.read(key, lambda: (), fail)
            assert response.status_code == 503
            assert int(response.headers["retry-after"]) == delay
            now[0] += delay - 0.1
            pages.read(key, lambda: (), fail)
            assert len(calls) == count
            now[0] += 0.2
            pages.read(key, lambda: (), fail)
    finally:
        pages.stop()
        settled(pages)


def test_shutdown_rejects_restart_until_old_jobs_finish_and_drops_old_generation(pages):
    gate = Event()
    entered = Event()

    def slow():
        entered.set()
        assert gate.wait(3)
        return dashboard()

    try:
        pages.read(("dashboard", "user"), lambda: (), slow)
        assert entered.wait(1)
        pages.stop()
        assert not pages.start()
    finally:
        gate.set()
    settled(pages)
    assert not pages._entries
    assert pages.start()
    assert pages.read(("dashboard", "user"), lambda: (), lambda: dashboard()).status_code == 202


def test_quote_age_is_recomputed_and_background_observation_is_separate(pages, caplog):
    caplog.set_level(logging.INFO, logger=service.__name__)
    meta = {"published_monotonic": time.monotonic() - 20, "published_wall": time.time() - 20,
            "seq": 7, "source": "test", "degraded": False}
    key = ("dashboard", "private-user")
    pages.read(key, lambda: (), lambda: BuiltPage(dashboard().payload, meta))
    settled(pages)
    result = pages.read(key, lambda: (), lambda: None)
    snapshot = result["valuation"]["snapshot"]
    assert snapshot["seq"] == 7
    assert snapshot["age_ms"] >= 20_000
    assert snapshot["stale"] is True
    messages = [r.getMessage() for r in caplog.records if r.name == service.__name__]
    assert any("page.refresh" in message for message in messages)
    assert not any("private-user" in message or "obs.request" in message for message in messages)


def test_http_cold_start_and_three_scopes_share_one_blocked_job(pages, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "PAGES", pages)
    store = SimpleNamespace(username="page-http", root=tmp_path, funds_file=tmp_path / "funds.json")
    app = FastAPI()
    app.include_router(api_routes.router)
    app.dependency_overrides[api_routes.verify_session] = lambda: "page-http"
    app.dependency_overrides[api_routes.current_user_store] = lambda: store
    gate = Event()
    entered = Event()
    calls = []

    def slow(**kwargs):
        calls.append(kwargs)
        entered.set()
        assert gate.wait(3)
        return {scope: {"scope": scope, "as_of": "2026-09-08"}
                for scope in ("all", "a_share", "overseas")}

    monkeypatch.setattr(api_routes, "get_portfolio_returns_payloads", slow)
    client = TestClient(app)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(client.get, f"/api/portfolio/returns?scope={scope}")
                       for scope in ("all", "a_share", "overseas")]
            for future in futures:
                response = future.result(timeout=1)
                assert response.status_code == 202
                assert response.json()["status"] == "refreshing"
                assert response.headers["cache-control"] == "no-store"
        assert entered.wait(1)
        assert len(calls) == 1
        assert client.get("/api/portfolio/returns?scope=bad").status_code == 422
        assert client.get("/api/portfolio/returns?days=1").status_code == 422
        assert client.get("/api/portfolio/returns?period=bad").status_code == 422
    finally:
        gate.set()
    settled(pages)
    response = client.get("/api/portfolio/returns?scope=overseas")
    assert response.status_code == 200
    assert response.json()["scope"] == "overseas"
    assert response.json()["as_of"] == "2026-09-08"
    assert len(calls) == 1
    monkeypatch.setattr(api_routes, "get_dashboard_payload", lambda **kwargs: dashboard().payload)
    assert client.get("/api/dashboard").status_code == 202
    settled(pages)
    assert client.get("/api/dashboard").json()["refresh"]["state"] == "fresh"
    app.dependency_overrides.pop(api_routes.verify_session)
    assert client.get("/api/dashboard").status_code == 401
    client.close()


def test_returns_bootstrap_http_is_single_flight_and_publishes_bound_identity(pages, tmp_path, monkeypatch):
    monkeypatch.setattr(service, "PAGES", pages)
    monkeypatch.setattr(api_routes, "get_positions_result", lambda **_kwargs: {})
    funds_file = tmp_path / "funds.json"
    funds_file.write_text('{"funds":[]}', encoding="utf-8")
    store = SimpleNamespace(username="bootstrap-http", root=tmp_path, funds_file=funds_file)
    app = FastAPI()
    app.include_router(api_routes.router)
    app.dependency_overrides[api_routes.verify_session] = lambda: "bootstrap-http"
    app.dependency_overrides[api_routes.current_user_store] = lambda: store
    identity = {
        "schema": "portfolio_returns_cache_token_v1",
        "account": "account",
        "data_token": "facts-1",
        "exact_revalidate_after_seconds": 21600,
    }
    monkeypatch.setattr(api_routes, "get_portfolio_returns_cache_token", lambda **_kwargs: dict(identity))
    gate = Event()
    entered = Event()
    calls = []

    def slow(**_kwargs):
        calls.append(1)
        entered.set()
        assert gate.wait(3)
        return {"schema": "portfolio_returns_bootstrap_v1", "ranges": {}}

    monkeypatch.setattr(api_routes, "get_portfolio_returns_bootstrap", slow)
    client = TestClient(app)
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            responses = [pool.submit(client.get, "/api/portfolio/returns/bootstrap") for _ in range(3)]
            assert all(response.result(timeout=1).status_code == 202 for response in responses)
        assert entered.wait(1)
        assert len(calls) == 1
    finally:
        gate.set()
    settled(pages)
    response = client.get("/api/portfolio/returns/bootstrap")
    assert response.status_code == 200
    assert response.json()["cache_identity"] == identity
    assert response.json()["refresh"]["state"] == "fresh"
    assert len(calls) == 1
    client.close()


def test_returns_bootstrap_is_rebuilt_when_market_evidence_changed_generation_midway(pages, tmp_path, monkeypatch):
    """v1.16.0 复审 B 第三轮(同类):收益详情按「A股 / 海外」分桶。构建前后令牌相等,不能证明中途分桶时
    真的读到了官方证据(那一次读取可能恰好失败、退回按名称分)。证据在构建期间换过版 → 作废重建。"""
    monkeypatch.setattr(service, "PAGES", pages)
    funds_file = tmp_path / "funds.json"
    funds_file.write_text('{"funds":[]}', encoding="utf-8")
    store = SimpleNamespace(username="bootstrap-evidence", root=tmp_path, funds_file=funds_file)
    app = FastAPI()
    app.include_router(api_routes.router)
    app.dependency_overrides[api_routes.verify_session] = lambda: "bootstrap-evidence"
    app.dependency_overrides[api_routes.current_user_store] = lambda: store
    generation, builds = [7], []

    def bootstrap(**_kwargs):
        builds.append(1)
        if len(builds) == 1:
            generation[0] += 1          # 第一轮构建中途:资料换版 / 某次读取失败
        return {"schema": "portfolio_returns_bootstrap_v1", "ranges": {}}

    monkeypatch.setattr(api_routes.market_facts, "generation", lambda: generation[0])
    monkeypatch.setattr(api_routes, "get_positions_result", lambda **_kwargs: {})
    monkeypatch.setattr(
        api_routes, "get_portfolio_returns_cache_token",
        lambda **_kwargs: {
            "schema": "portfolio_returns_cache_token_v1", "account": "account",
            "data_token": "same-before-and-after", "exact_revalidate_after_seconds": 21600,
        },
    )
    monkeypatch.setattr(api_routes, "get_portfolio_returns_bootstrap", bootstrap)
    client = TestClient(app)
    assert client.get("/api/portfolio/returns/bootstrap").status_code == 202
    settled(pages)
    response = client.get("/api/portfolio/returns/bootstrap")
    if response.status_code == 202:      # 首轮作废后的重建还在排队
        settled(pages)
        response = client.get("/api/portfolio/returns/bootstrap")
    assert response.status_code == 200
    assert builds == [1, 1], "首轮作废,第二轮才算数"
    client.close()


def test_returns_bootstrap_cold_request_does_not_wait_for_positions(pages, tmp_path, monkeypatch):
    """首次 positions 预热属于后台；事实漂移后丢弃首轮，重试绑定新身份。"""
    monkeypatch.setattr(service, "PAGES", pages)
    funds_file = tmp_path / "funds.json"
    funds_file.write_text('{"funds":[]}', encoding="utf-8")
    store = SimpleNamespace(username="bootstrap-positions", root=tmp_path, funds_file=funds_file)
    app = FastAPI()
    app.include_router(api_routes.router)
    app.dependency_overrides[api_routes.verify_session] = lambda: "bootstrap-positions"
    app.dependency_overrides[api_routes.current_user_store] = lambda: store
    gate = Event()
    entered = Event()
    identity = ["before"]
    calls = []

    def positions(**_kwargs):
        calls.append(1)
        identity[0] = "after"  # 模拟 positions 在返回前写入 user_cache
        entered.set()
        assert gate.wait(3)
        return {}

    monkeypatch.setattr(api_routes, "get_positions_result", positions)
    monkeypatch.setattr(
        api_routes, "get_portfolio_returns_cache_token",
        lambda **_kwargs: {
            "schema": "portfolio_returns_cache_token_v1", "account": "account",
            "data_token": identity[0], "exact_revalidate_after_seconds": 21600,
        },
    )
    monkeypatch.setattr(
        api_routes, "get_portfolio_returns_bootstrap",
        lambda **_kwargs: {"schema": "portfolio_returns_bootstrap_v1", "ranges": {}},
    )
    client = TestClient(app)
    response = client.get("/api/portfolio/returns/bootstrap")
    assert response.status_code == 202
    assert entered.wait(1)
    # 构建正停在自写 strong token 之后；轮询不能替换 entry 再排第二次构建。
    assert client.get("/api/portfolio/returns/bootstrap").status_code == 202
    assert calls == [1]
    gate.set()
    settled(pages)
    response = client.get("/api/portfolio/returns/bootstrap")
    assert response.status_code == 202
    settled(pages)
    response = client.get("/api/portfolio/returns/bootstrap")
    assert response.status_code == 200
    assert response.json()["cache_identity"]["data_token"] == "after"
    assert calls == [1, 1]
    client.close()


_BOOTSTRAP_IDENTITY = {
    "schema": "portfolio_returns_cache_token_v1", "account": "account",
    "data_token": "facts", "exact_revalidate_after_seconds": 21600,
}


def _bootstrap_client(pages, tmp_path, monkeypatch, username):
    monkeypatch.setattr(service, "PAGES", pages)
    funds_file = tmp_path / "funds.json"
    funds_file.write_text('{"funds":[]}', encoding="utf-8")
    store = SimpleNamespace(username=username, root=tmp_path, funds_file=funds_file)
    app = FastAPI()
    app.include_router(api_routes.router)
    app.dependency_overrides[api_routes.verify_session] = lambda: username
    app.dependency_overrides[api_routes.current_user_store] = lambda: store
    monkeypatch.setattr(api_routes, "get_positions_result", lambda **_kwargs: {})
    monkeypatch.setattr(
        api_routes, "get_portfolio_returns_bootstrap",
        lambda **_kwargs: {"schema": "portfolio_returns_bootstrap_v1", "ranges": {}},
    )
    return TestClient(app)


def _refresh_records(caplog, kind):
    records = []
    for message in (r.getMessage() for r in caplog.records):
        if message.startswith("page.refresh {"):
            record = json.loads(message.split(" ", 1)[1])
            if record["kind"] == kind:
                records.append((message, record))
    return records


def test_returns_bootstrap_identity_drift_in_build_is_discarded_not_failed(pages, tmp_path, monkeypatch, caplog):

    from web.dashboard_identity import MoneyBasisChanged

    client = _bootstrap_client(pages, tmp_path, monkeypatch, "bootstrap-drift")
    calls = []

    def token(**_kwargs):
        calls.append(1)
        if len(calls) == 4:   # 请求线程 1 次 + 首轮构建内第 3 次(收尾校验)
            raise MoneyBasisChanged("首页金额依据读取期间发生变化")
        return dict(_BOOTSTRAP_IDENTITY)

    monkeypatch.setattr(api_routes, "get_portfolio_returns_cache_token", token)
    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert client.get("/api/portfolio/returns/bootstrap").status_code == 202
        settled(pages)
        # 作废不进失败退避：下一次轮询直接重建，而不是 503 + Retry-After
        assert client.get("/api/portfolio/returns/bootstrap").status_code == 202
        settled(pages)
        response = client.get("/api/portfolio/returns/bootstrap")
    assert response.status_code == 200
    assert response.json()["cache_identity"]["data_token"] == "facts"
    assert [record["outcome"] for _line, record in _refresh_records(caplog, "returns_bootstrap")] == [
        "discarded_stale", "published"]
    client.close()


def test_returns_bootstrap_unreadable_identity_still_fails_and_logs_cause(pages, tmp_path, monkeypatch, caplog):
    """文件真读不了仍按失败退避；失败日志另记被路由包装的直接原因(类型 + 位置，不含消息)。"""
    client = _bootstrap_client(pages, tmp_path, monkeypatch, "bootstrap-unreadable")
    calls = []

    def unreadable_token(**_kwargs):
        calls.append(1)
        if len(calls) == 2:   # 首轮构建开头那次
            raise RuntimeError("收益缓存事实文件不可读:/secret/12345.67")
        return dict(_BOOTSTRAP_IDENTITY)

    monkeypatch.setattr(api_routes, "get_portfolio_returns_cache_token", unreadable_token)
    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert client.get("/api/portfolio/returns/bootstrap").status_code == 202
        settled(pages)
        response = client.get("/api/portfolio/returns/bootstrap")
    assert response.status_code == 503
    assert int(response.headers["retry-after"]) >= 1
    line, record = _refresh_records(caplog, "returns_bootstrap")[-1]
    assert record["outcome"] == "failed"
    assert record["error"]["type"] == "fastapi.exceptions.HTTPException"
    assert record["error"]["at"].startswith("web/routes/api_routes.py:")
    assert record["error"]["at"].endswith(" read_build_identity")
    assert record["error"]["cause"]["type"] == "RuntimeError"
    assert record["error"]["cause"]["at"].startswith("tests/test_page_refresh.py:")
    assert record["error"]["cause"]["at"].endswith(" unreadable_token")
    assert "secret" not in line and "12345.67" not in line
    client.close()


def test_running_strong_drift_never_hides_funds_token_change(pages):
    """允许构建中强令牌漂移时，资金源 token 变化仍必须立即换代。"""
    source = ["funds-1"]
    gate = Event()

    def build():
        assert gate.wait(3)
        return dashboard("old")

    key = ("returns_bootstrap", "external-funds")
    assert pages.read(key, lambda: source[0], build, strong_token=("facts-1",),
                      allow_running_strong_drift=True).status_code == 202
    source[0] = "funds-2"
    assert pages.read(key, lambda: source[0], lambda: dashboard("new"),
                      strong_token=("facts-2",),
                      allow_running_strong_drift=True).status_code == 202
    gate.set()
    settled(pages)
    assert pages.read(key, lambda: source[0], lambda: dashboard("new"),
                      strong_token=("facts-2",),
                      allow_running_strong_drift=True).status_code == 202
    settled(pages)
    assert pages.read(key, lambda: source[0], lambda: dashboard("unused"),
                      strong_token=("facts-2",),
                      allow_running_strong_drift=True)["valuation"]["funds"] == ["new"]


def test_switch_off_keeps_synchronous_service_and_does_not_start_workers(monkeypatch):
    manager = PageRefresh()
    monkeypatch.setattr(service, "PAGES", manager)
    monkeypatch.setenv("FC_PAGE_BACKGROUND", "0")
    assert not service.start()
    assert service.page_response("dashboard", None, dashboard) == dashboard().payload
    assert not manager.enabled


def test_unpersisted_monitor_result_is_never_published_as_page_cache(pages, monkeypatch):
    invalidate_read_cache()
    monkeypatch.setattr(monitor_service, "_load_fund_list", lambda _: [])
    monkeypatch.setattr(monitor_service, "_record_monitor_cache_size", lambda: None)
    monkeypatch.setattr(monitor_service.monitor_engine, "run_monitor",
                        lambda *a, **kw: ([], {}, [], {"cache_persisted": False}))
    key = ("dashboard", "user")

    def build():
        monitor_service.get_monitor_result(store=STORE)
        return dashboard()

    pages.read(key, lambda: (), build)
    settled(pages)
    assert pages.read(key, lambda: (), build).status_code == 503
    # 隔离在后台上下文内，原直接调用的降级契约保留。
    assert monitor_service.get_monitor_result(store=STORE)["summary"]["cache_persisted"] is False


def test_user_results_and_response_recheck_are_isolated(pages):
    for user in ("a", "b"):
        pages.read(("dashboard", user), lambda: (), lambda user=user: dashboard(user))
    settled(pages)
    assert pages.read(("dashboard", "a"), lambda: (), dashboard)["valuation"]["funds"] == ["a"]
    assert pages.read(("dashboard", "b"), lambda: (), dashboard)["valuation"]["funds"] == ["b"]
    calls = []

    def changed_during_read():
        calls.append(1)
        return () if len(calls) == 1 else ("changed",)

    assert pages.read(("dashboard", "a"), changed_during_read, dashboard).status_code == 202


def test_strong_token_replaces_value_under_stable_key_without_lru_growth(pages):
    """强事实身份变化替换同一稳定槽，旧整包不可服务且不为每代新增 LRU key。"""
    key = ("returns_bootstrap", "account")
    reader = lambda: ()  # noqa: E731
    pages.read(key, reader, lambda: dashboard("facts-1"), strong_token=("facts-1",))
    settled(pages)
    assert pages.read(
        key, reader, lambda: dashboard("unused"), strong_token=("facts-1",),
    )["valuation"]["funds"] == ["facts-1"]

    assert pages.read(
        key, reader, lambda: dashboard("facts-2"), strong_token=("facts-2",),
    ).status_code == 202
    assert list(pages._entries) == [key]
    settled(pages)
    assert pages.read(
        key, reader, lambda: dashboard("unused"), strong_token=("facts-2",),
    )["valuation"]["funds"] == ["facts-2"]


def _store(tmp_path):
    store = SimpleNamespace(username="own-write", root=tmp_path, funds_file=tmp_path / "funds.json")
    store.funds_file.write_text("[]")
    return store


def _bump_mtime(path):
    path.write_text(path.read_text() + " ")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))


def _settle_write(store):
    """模拟 core 结算写盘:funds 锁内「写前通知 → save_funds → 写后通知」两阶段。"""
    from core.engine import monitor as monitor_mod
    monitor_mod.note_funds_writing()
    _bump_mtime(store.funds_file)
    monitor_mod.note_funds_written()


def test_own_settle_write_during_build_is_published_with_new_token(pages, tmp_path, monkeypatch, caplog):
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "own")
    reader = lambda: service.source_token(store)  # noqa: E731

    def build():
        _settle_write(store)                     # 结算写盘(core 在 funds 锁内两阶段回调)
        return dashboard("settled")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        settled(pages)
    assert any('"outcome": "published_after_own_write"' in r.getMessage() for r in caplog.records)
    # 写盘后的 stat 就是当前事实:后续读取直接 200,不再重建
    result = pages.read(key, reader, lambda: dashboard("rebuilt"))
    assert result["valuation"]["funds"] == ["settled"]
    assert result["refresh"]["state"] == "fresh"


def test_external_write_during_build_still_discards(pages, tmp_path, monkeypatch, caplog):
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "ext")
    reader = lambda: service.source_token(store)  # noqa: E731

    def build():
        _bump_mtime(store.funds_file)            # 没有 core 回调 = 外部写者(cron 脚本 / 手改)
        return dashboard("stale")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        settled(pages)
    assert any('"outcome": "discarded"' in r.getMessage() for r in caplog.records)
    assert pages.read(key, reader, lambda: dashboard("fresh")).status_code == 202


def test_external_write_after_own_settle_discards(pages, tmp_path, monkeypatch, caplog):
    """自写盘之后又被外部改动:写盘那一刻的 token 与收尾 token 不等 → 仍按失效丢弃。"""
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "mixed")
    reader = lambda: service.source_token(store)  # noqa: E731

    def build():
        _settle_write(store)
        _bump_mtime(store.funds_file)            # 之后的外部写
        return dashboard("stale")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        settled(pages)
    assert any('"outcome": "discarded"' in r.getMessage() for r in caplog.records)


def test_own_write_token_does_not_override_write_invalidation(pages, tmp_path, monkeypatch, caplog):
    """自写盘期间发生 web 侧写失效(买入/卖出 invalidate)→ 代次变了,照样丢弃。"""
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "gen")
    reader = lambda: service.source_token(store)  # noqa: E731

    def build():
        _settle_write(store)
        invalidate_read_cache("positions", scope=store.username)
        return dashboard("stale")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        settled(pages)
    assert any('"outcome": "discarded"' in r.getMessage() for r in caplog.records)


def test_monitor_max_age_reaches_builder_only_for_the_page_that_asks(pages):
    seen = {}

    def returns_build():
        seen["returns"] = monitor_service.accepted_monitor_age()
        return BuiltPage({"all": {"v": 1}})

    def dashboard_build():
        seen["dashboard"] = monitor_service.accepted_monitor_age()
        return dashboard()

    pages.read(("returns", "u", ("days", 30)), lambda: (), returns_build, scope="all",
               monitor_max_age=service.RETURNS_MONITOR_MAX_AGE_SECONDS)
    pages.read(("dashboard", "u"), lambda: (), dashboard_build)
    settled(pages)
    assert seen == {"returns": 60.0, "dashboard": None}
    assert monitor_service.accepted_monitor_age() is None


def test_invalidation_before_own_write_is_not_laundered(pages, tmp_path, monkeypatch, caplog):
    """review P1:外部失效发生在自写盘**之前** → 写前身份不干净,豁免不成立,仍丢弃。"""
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "pre-gen")
    reader = lambda: service.source_token(store)  # noqa: E731

    def build():
        invalidate_read_cache("positions", scope=store.username)   # 先失效(卖出等)
        _settle_write(store)                                       # 再自写盘
        return dashboard("stale")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        settled(pages)
    assert any('"outcome": "discarded"' in r.getMessage() for r in caplog.records)
    assert not any("published_after_own_write" in r.getMessage() for r in caplog.records)


def test_external_file_write_before_own_write_is_not_laundered(pages, tmp_path, monkeypatch, caplog):
    """review P1:外部进程改盘在先(无回调)、自写盘在后 → 写前 stat 已不等于起点,丢弃。"""
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "pre-file")
    reader = lambda: service.source_token(store)  # noqa: E731

    def build():
        _bump_mtime(store.funds_file)            # 外部写(cron 脚本 / 手改)
        _settle_write(store)
        return dashboard("stale")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        settled(pages)
    assert any('"outcome": "discarded"' in r.getMessage() for r in caplog.records)


def test_poll_after_own_write_keeps_entry_and_serves_202_not_old_value(pages, tmp_path, monkeypatch, caplog):
    """review P2:自写盘之后、构建收尾之前的轮询不得换掉条目、不得再排一次构建,
    也不得把结算前的旧值当新事实服务;收尾照常 published_after_own_write。"""
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "poll")
    reader = lambda: service.source_token(store)  # noqa: E731
    # 先有一份已发布的旧值
    pages.read(key, reader, lambda: dashboard("before"))
    settled(pages)
    assert pages.read(key, reader, lambda: dashboard("x"))["valuation"]["funds"] == ["before"]

    builds = []
    go = Event()
    wrote = Event()
    release = Event()

    def build():
        builds.append(1)
        # 等首个读取拿到旧值再自写盘:读取在复制旧值后会再核一次 token,构建线程若抢先写盘,
        # 首个读取会按设计保守地返回 202(并行跑全量时线程调度变化，曾偶发撞上)。
        assert go.wait(3)
        _settle_write(store)
        wrote.set()
        assert release.wait(3)
        return dashboard("settled")

    # 让旧值过新鲜期,触发第二次构建
    pages._entries[key].completed -= service.FRESH_SECONDS + 1
    first = pages.read(key, reader, build)
    assert first["valuation"]["funds"] == ["before"]           # 旧值仍新鲜可服务(token 未变)
    go.set()
    assert wrote.wait(3)
    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        # 自写盘在途:轮询看到 token 变了 —— 条目保留、不排新构建、返回 202 而非结算前旧值
        polled = pages.read(key, reader, build)
        assert polled.status_code == 202
        assert pages._running.get(key) is pages._entries[key]
        release.set()
        settled(pages)
    assert builds == [1]                                       # 自写盘那次构建只跑了一遍,没有第二次
    assert any("published_after_own_write" in r.getMessage() for r in caplog.records)
    result = pages.read(key, reader, build)
    assert result["valuation"]["funds"] == ["settled"] and result["refresh"]["state"] == "fresh"
    assert builds == [1]
    assert pages._entries[key].own_token is None


def test_invalidation_between_before_and_after_callbacks_is_rejected(pages, tmp_path, monkeypatch, caplog):
    """review 第二轮 P1:写前干净、写后只准文件 stat 变;两次回调之间的失效代次变化不豁免。"""
    from core.engine import monitor as monitor_mod
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "mid-gen")
    reader = lambda: service.source_token(store)  # noqa: E731

    def build():
        monitor_mod.note_funds_writing()
        _bump_mtime(store.funds_file)
        invalidate_read_cache("positions", scope=store.username)   # 锁挡不住的独立失效
        monitor_mod.note_funds_written()
        return dashboard("stale")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        settled(pages)
    assert any('"outcome": "discarded"' in r.getMessage() for r in caplog.records)
    assert not any("published_after_own_write" in r.getMessage() for r in caplog.records)


def test_day_rollover_between_callbacks_is_rejected(pages, tmp_path, monkeypatch, caplog):
    from core.engine import monitor as monitor_mod
    store = _store(tmp_path)
    day = [date(2026, 9, 9)]
    monkeypatch.setattr(service, "today_bjt", lambda: day[0])
    key = ("dashboard", "mid-day")
    reader = lambda: service.source_token(store)  # noqa: E731

    def build():
        monitor_mod.note_funds_writing()
        _bump_mtime(store.funds_file)
        day[0] = date(2026, 9, 10)
        monitor_mod.note_funds_written()
        return dashboard("stale")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        settled(pages)
    assert any('"outcome": "discarded"' in r.getMessage() for r in caplog.records)


def test_poll_between_file_write_and_after_callback_keeps_entry(pages, tmp_path, monkeypatch, caplog):
    """review 第二轮 P2:文件已改、写后回调未登记的间隙里轮询 → 条目保留、返回 202、不重排;
    写后校验通过后照常 published_after_own_write。"""
    from core.engine import monitor as monitor_mod
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "gap")
    reader = lambda: service.source_token(store)  # noqa: E731
    builds = []
    file_written = Event()
    proceed = Event()

    def build():
        builds.append(1)
        monitor_mod.note_funds_writing()
        _bump_mtime(store.funds_file)            # save_funds 已落盘
        file_written.set()
        assert proceed.wait(3)                   # 写后回调被延后:这就是间隙
        monitor_mod.note_funds_written()
        return dashboard("settled")

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, build).status_code == 202
        assert file_written.wait(3)
        entry = pages._entries[key]
        assert entry.writing is True
        polled = pages.read(key, reader, build)  # 间隙里的轮询
        assert polled.status_code == 202
        assert pages._entries[key] is entry and pages._running.get(key) is entry
        proceed.set()
        settled(pages)
    assert builds == [1]
    assert any("published_after_own_write" in r.getMessage() for r in caplog.records)
    result = pages.read(key, reader, build)
    assert result["valuation"]["funds"] == ["settled"]
    assert builds == [1] and entry.writing is False and entry.own_token is None


def test_dirty_before_phase_does_not_enter_writing_state(pages, tmp_path, monkeypatch):
    """写前身份已不干净:不进过渡态,轮询照常换条目重排(不会被 writing 卡住)。"""
    from core.engine import monitor as monitor_mod
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", "dirty-pre")
    reader = lambda: service.source_token(store)  # noqa: E731
    at_before = Event()
    proceed = Event()

    def build():
        invalidate_read_cache("positions", scope=store.username)
        monitor_mod.note_funds_writing()
        at_before.set()
        assert proceed.wait(3)
        _bump_mtime(store.funds_file)
        monitor_mod.note_funds_written()
        return dashboard("stale")

    pages.read(key, reader, build)
    assert at_before.wait(3)
    old = pages._entries[key]
    assert old.writing is False
    pages.read(key, reader, lambda: dashboard("fresh"))       # 轮询:token 变了 → 换条目
    assert pages._entries[key] is not old
    proceed.set()
    settled(pages)
    # 旧构建的自写盘对「fresh」那次构建而言是外部改盘 → 它可能被丢弃并再排一次;
    # 这里只守「不会被 writing 卡死」:有限次轮询内必能拿到新结果。
    for _ in range(5):
        result = pages.read(key, reader, lambda: dashboard("x"))
        if not isinstance(result, JSONResponse):
            break
        settled(pages)
    assert result["valuation"]["funds"] in (["fresh"], ["x"])


def test_stale_build_is_discarded_without_failure_backoff(pages, tmp_path, monkeypatch, caplog):
    """强身份前后变化属于良性丢弃，下一代 key 可立即重建。"""
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("returns_bootstrap", "facts-1")
    reader = lambda: service.source_token(store)  # noqa: E731

    with caplog.at_level(logging.INFO, logger="web.services.page_refresh"):
        assert pages.read(key, reader, lambda: (_ for _ in ()).throw(StaleBuild("changed"))).status_code == 202
        settled(pages)
    entry = pages._entries[key]
    assert entry.failed is False and entry.failures == 0 and entry.retry_at == 0.0
    assert any('"outcome": "discarded_stale"' in record.getMessage() for record in caplog.records)

    assert pages.read(key, reader, lambda: dashboard("fresh")).status_code == 202
    settled(pages)
    assert pages.read(key, reader, lambda: dashboard("unused"))["valuation"]["funds"] == ["fresh"]


@pytest.mark.parametrize("failed_read", [2, 3])
def test_completed_identity_failure_never_publishes_assets(pages, failed_read):
    """开工或收尾身份不可读且无消费证明时，不能发布绕过金额守门的条目。"""
    identity = {"money_basis": "old"}
    reads = []

    def read_identity():
        reads.append(1)
        if len(reads) == failed_read:  # 请求可读，开工或收尾失败。
            raise ValueError("临时读取失败")
        return identity

    key = ("dashboard", "identity-failed")
    pages.read(key, lambda: (), lambda: dashboard("old"),
               persistent_token_reader=read_identity)
    settled(pages)
    with pages._lock:
        assert pages._entries[key].value is None
    identity["money_basis"] = "new"
    assert pages.read(key, lambda: (), lambda: dashboard("new"),
                      persistent_token_reader=read_identity).status_code == 202
    settled(pages)
    assert pages.read(key, lambda: (), lambda: dashboard("new"),
                      persistent_token_reader=read_identity)["valuation"]["funds"] == ["new"]


@pytest.mark.parametrize("keeps_changing", [False, True])
def test_synchronous_dashboard_retries_fact_drift(monkeypatch, keeps_changing):
    """关闭后台模式后也有限重试，不把合法身份竞争变成500。"""
    monkeypatch.setattr(service, "PAGES", SimpleNamespace(enabled=False))
    app = FastAPI()
    app.include_router(api_routes.router)
    app.dependency_overrides[api_routes.verify_session] = lambda: "sync"
    app.dependency_overrides[api_routes.current_user_store] = lambda: STORE
    calls = []

    def build(**_kwargs):
        calls.append(1)
        if len(calls) == 1 or keeps_changing:
            raise StaleBuild("官净变化")
        return {"valuation": {"funds": ["new"]}}

    monkeypatch.setattr(api_routes, "get_dashboard_payload", build)
    with TestClient(app) as client:
        response = client.get("/api/dashboard")
    assert response.status_code == (503 if keeps_changing else 200)
    assert len(calls) == 2
    if not keeps_changing:
        assert response.json()["valuation"]["funds"] == ["new"]


def test_dashboard_built_across_an_evidence_generation_change_is_neither_published_nor_saved(pages, monkeypatch):
    """v1.16.0 复审 B 第四轮:走真实的发布与保存入口。构建期间官方市场证据换过版(例如真正分组的那次读取失败、
    页面按名称分了组),而盘上身份前后相等 —— 这一页必须整页作废:不发布、不保存、不计失败退避;
    下一轮构建(证据稳定)才发布并保存。"""
    from web.projection_facts import record_projection_read

    generation, builds, saved = [3], [], []

    def build_payload(_quote_meta):
        builds.append(1)
        for name in ("quant", "user_cache", "nav"):
            record_projection_read(name, 1, lambda: 1)
        if len(builds) == 1:
            generation[0] += 1                      # 第一轮:中途证据换版 / 读取失败
            return {"valuation": {"funds": ["grouped-by-name"]}}
        return {"valuation": {"funds": ["grouped-by-evidence"]}}

    source = ("file", "/data/valuation_profile.json", 1, 2)
    identity = {"day": "2026-11-18", "market_evidence": [["028663", "domestic", "cn"]],
                "market_evidence_source": list(source)}
    monkeypatch.setattr(service.market_facts, "snapshot",
                        lambda: service.market_facts.Evidence(source, {}, generation[0]))
    monkeypatch.setattr(service.market_facts, "generation", lambda: generation[0])
    monkeypatch.setattr(service, "_dashboard_disk_identity", lambda _store, **_kwargs: dict(identity))
    key = ("dashboard", "evidence-generation")
    reader = lambda: (1,)  # noqa: E731

    def read():
        return pages.read(
            key, reader, lambda: service.build_dashboard_page(STORE, build_payload),
            persist=lambda value, wall, source, ident: saved.append((value.payload["valuation"]["funds"], ident)),
            persistent_token_reader=lambda: dict(identity),
        )

    assert read().status_code == 202
    settled(pages)
    entry = pages._entries[key]
    assert entry.value is None and saved == [], "按名称分好组的那一页:不发布、不保存"
    assert entry.failed is False and entry.failures == 0 and entry.retry_at == 0, "属于良性过期,不退避"
    assert read().status_code == 202
    settled(pages)
    assert read()["valuation"]["funds"] == ["grouped-by-evidence"]
    assert saved == [(["grouped-by-evidence"], identity)]
    assert builds == [1, 1]


@pytest.mark.parametrize("identity_source", [
    ["file", "/data/valuation_profile.json", 1, 2],          # 读身份时资料读到了
    None,                                                    # 旧形态的身份里没有来源:同样不放行
])
def test_dashboard_grouped_without_evidence_is_not_published_under_an_identity_that_has_it(
        pages, monkeypatch, identity_source):
    """v1.16.0 复审 B 第五轮:构建一开始官方资料就读不出来(版次没再变,整页按名称分组),
    读盘上身份时又读到了 —— 构建前后盘上身份完全相等。页面分组用的不是身份里记的那份证据:整页作废。"""
    from web.projection_facts import record_projection_read

    unreadable = ("unreadable", "/data/valuation_profile.json", 1, 2)
    page_source, builds, saved = [unreadable], [], []

    def build_payload(_quote_meta):
        builds.append(1)
        for name in ("quant", "user_cache", "nav"):
            record_projection_read(name, 1, lambda: 1)
        return {"valuation": {"funds": ["by-name" if page_source[0] is unreadable else "by-evidence"]}}

    identity = {"day": "2026-11-18", "market_evidence": [["028663", "domestic", "cn"]]}
    if identity_source is not None:
        identity["market_evidence_source"] = identity_source
    monkeypatch.setattr(service.market_facts, "snapshot",
                        lambda: service.market_facts.Evidence(page_source[0], {}, 5))
    monkeypatch.setattr(service.market_facts, "generation", lambda: 5)
    monkeypatch.setattr(service, "_dashboard_disk_identity", lambda _store, **_kwargs: dict(identity))
    key = ("dashboard", "evidence-source", str(identity_source))
    reader = lambda: (1,)  # noqa: E731

    def read():
        return pages.read(
            key, reader, lambda: service.build_dashboard_page(STORE, build_payload),
            persist=lambda value, wall, source, ident: saved.append(value.payload["valuation"]["funds"]),
            persistent_token_reader=lambda: dict(identity),
        )

    assert read().status_code == 202
    settled(pages)
    entry = pages._entries[key]
    assert entry.value is None and saved == [], "不发布、不保存"
    assert entry.failed is False and entry.failures == 0 and entry.retry_at == 0
    if identity_source is not None:
        page_source[0] = tuple(identity_source)              # 下一轮构建读到了同一版资料
        assert read().status_code == 202
        settled(pages)
        assert read()["valuation"]["funds"] == ["by-evidence"]
        assert saved == [["by-evidence"]]


def test_dashboard_final_money_drift_has_no_failure_backoff(pages, monkeypatch):
    """实际首页收尾身份竞争不计失败，下一次轮询可立即重新构建。"""
    from web import dashboard_identity
    from web.projection_facts import record_projection_read

    def build_payload(_quote_meta):
        for name in ("quant", "user_cache", "nav"):
            record_projection_read(name, 1, lambda: 1)
        return {"valuation": {"funds": ["unverified"]}}

    def failed_identity(_store):
        raise dashboard_identity.MoneyBasisChanged("continuous changes")

    monkeypatch.setattr(service, "_dashboard_disk_identity", failed_identity)
    key = ("dashboard", "finishing-drift")
    reader = lambda: (1,)  # noqa: E731
    response = pages.read(key, reader, lambda: service.build_dashboard_page(STORE, build_payload))
    assert response.status_code == 202
    settled(pages)
    entry = pages._entries[key]
    assert entry.value is None
    assert entry.failed is False and entry.failures == 0 and entry.retry_at == 0
    assert pages.read(key, reader, lambda: dashboard("fresh")).status_code == 202
    settled(pages)
    assert pages.read(key, reader, lambda: dashboard("unused"))["valuation"]["funds"] == ["fresh"]


def test_dashboard_final_fund_codes_drift_has_no_failure_backoff(pages, monkeypatch):
    """v1.12.16:收尾身份里资金代码读取期间的漂移(fund_code_sets)与金额依据漂移同类：作废、不退避。
    此前 build_dashboard_page 只认 MoneyBasisChanged,这一种会记 failed 并退避。"""
    from web import dashboard_identity
    from web.projection_facts import record_projection_read

    def build_payload(_quote_meta):
        for name in ("quant", "user_cache", "nav"):
            record_projection_read(name, 1, lambda: 1)
        return {"valuation": {"funds": ["unverified"]}}

    def drifting_identity(_store):
        raise dashboard_identity.IdentityDrift("资金代码读取期间发生变化")

    monkeypatch.setattr(service, "_dashboard_disk_identity", drifting_identity)
    key = ("dashboard", "finishing-codes-drift")
    reader = lambda: (1,)  # noqa: E731
    assert pages.read(key, reader, lambda: service.build_dashboard_page(STORE, build_payload)).status_code == 202
    settled(pages)
    entry = pages._entries[key]
    assert entry.value is None
    assert entry.failed is False and entry.failures == 0 and entry.retry_at == 0


def test_failure_reason_records_explicit_cause_then_unsuppressed_context():
    """包装异常另记直接原因：显式 from 优先；无 from 时取未被抑制的隐式上下文；from None 不记。"""
    def inner():
        raise KeyError("不应进日志 12345.67")

    def explicit():
        try:
            inner()
        except KeyError as exc:
            raise ValueError("包装") from exc

    def implicit():
        try:
            inner()
        except KeyError:
            raise ValueError("包装")  # 故意不写 from,验证隐式上下文

    def suppressed():
        try:
            inner()
        except KeyError:
            raise ValueError("包装") from None

    for fn, has_cause in ((explicit, True), (implicit, True), (suppressed, False)):
        with pytest.raises(ValueError) as raised:
            fn()
        reason = service._failure_reason(raised.value)
        assert reason["type"] == "ValueError"
        assert reason["at"].endswith(f" {fn.__name__}")
        if has_cause:
            assert reason["cause"]["type"] == "KeyError"
            assert reason["cause"]["at"].endswith(" inner")
        else:
            assert "cause" not in reason
        assert "12345.67" not in json.dumps(reason, ensure_ascii=False)


_WIRE_MONEY_FIELDS = (
    "shares", "cost", "nav", "market_val", "total_cost", "preview_daily_pnl", "pending_buy_amount",
)


def decimal_dashboard_payload():
    """与 api_service 投影同形的最小首页 payload：持仓 / 自选金额域为 Decimal，比率为 float。"""
    return {
        "valuation": {
            "funds": [{"code": "000001", "est_nav": Decimal("1.2345"), "est_rate": 0.42}],
            "cached": False,
            "server_elapsed_ms": 12.3,
        },
        "portfolio": {
            "positions": [
                {"code": "000001", "shares": Decimal("1000.00"), "cost": Decimal("1.2000"),
                 "nav": Decimal("1.2345"), "market_val": Decimal("1234.50"),
                 "total_cost": Decimal("1200.00"), "preview_daily_pnl": Decimal("12.34"),
                 "pending_buy_amount": Decimal("0"), "pnl_rate": 2.875},
                {"code": "000002", "shares": Decimal("200.50"), "cost": Decimal("2.5000"),
                 "nav": Decimal("2.4000"), "market_val": Decimal("481.20"),
                 "total_cost": Decimal("501.25"), "preview_daily_pnl": Decimal("-5.67"),
                 "pending_buy_amount": Decimal("300.00"), "pnl_rate": -4.0},
            ],
            "summary": {"total_market": Decimal("1715.70"), "preview_daily_pnl": Decimal("6.67")},
        },
        "watchlist": [
            {"code": "000003", "pending_buy_amount": Decimal("100.00"),
             "dca": {"amount": Decimal("500"), "freq": "weekly"}},
        ],
    }


def _is_json_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _typed(value):
    """连同 JSON 类型做深比较：1 与 1.0、"12.34" 与 12.34 都算不同。"""
    if isinstance(value, dict):
        return {key: _typed(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_typed(item) for item in value]
    return type(value).__name__, value


def _wire_store(tmp_path, monkeypatch):
    root = tmp_path / "users" / "wire"
    root.mkdir(parents=True)
    funds = root / "funds.json"
    user_cache = root / "user_cache.json"
    quant_cache = tmp_path / "quant_engine_cache.json"
    funds.write_text('{"funds": []}', encoding="utf-8")
    user_cache.write_text('{"funds": {}}', encoding="utf-8")
    quant_cache.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 10, 9))
    return SimpleNamespace(
        username="wire", root=root, funds_file=funds, user_cache_file=user_cache,
    )


def test_snapshot_persists_decimal_as_json_number_and_restores_numbers(tmp_path, monkeypatch):
    """(a) 落盘文件里的金额域是 JSON number(与路由 jsonable_encoder 同规则)，装入内存槽后是 float / int。"""
    store = _wire_store(tmp_path, monkeypatch)
    value = BuiltPage(decimal_dashboard_payload())
    assert persist_dashboard(store, value, variant="nonadmin")

    raw = json.loads(service._dashboard_snapshot_path(store, "nonadmin").read_text(encoding="utf-8"))
    for row in raw["payload"]["portfolio"]["positions"]:
        for field in _WIRE_MONEY_FIELDS:
            assert _is_json_number(row[field]), (row["code"], field, row[field])
    # Decimal → float，无小数位 → int：与 FastAPI 路由实时输出逐值逐类型一致。
    assert _typed(raw["payload"]["watchlist"][0]["dca"]["amount"]) == ("int", 500)
    assert _typed(raw["payload"]) == _typed(jsonable_encoder(decimal_dashboard_payload()))
    # 只在落盘那一刻编码：内存里已发布的 BuiltPage 仍是 Decimal。
    assert isinstance(value.payload["portfolio"]["positions"][0]["preview_daily_pnl"], Decimal)

    pages = PageRefresh()
    key = ("dashboard", (store.username, str(store.root)), ("nonadmin",))
    pages.restore_dashboard(key, lambda: service.source_token(store), store, variant="nonadmin")
    restored = pages._entries[key].value.payload
    for row in restored["portfolio"]["positions"]:
        for field in _WIRE_MONEY_FIELDS:
            assert _is_json_number(row[field]), (row["code"], field, row[field])
    assert _typed(restored) == _typed(raw["payload"])


def _live_and_restored_dashboard(tmp_path, monkeypatch):
    """同一份数据：实时构建并落盘后模拟进程重启，返回实时与冷启动恢复两份 /api/dashboard JSON。"""
    from web.main import app

    store = _wire_store(tmp_path, monkeypatch)
    builds = []

    def build_payload(**_kwargs):
        builds.append(1)
        return decimal_dashboard_payload()

    monkeypatch.setattr(api_routes, "get_dashboard_payload", build_payload)
    app.dependency_overrides[api_routes.verify_session] = lambda: store.username
    app.dependency_overrides[api_routes.current_user_store] = lambda: store
    live_pages = PageRefresh()
    restarted = PageRefresh()
    client = TestClient(app)
    try:
        live_pages.start()
        monkeypatch.setattr(service, "PAGES", live_pages)
        assert client.get("/api/dashboard").status_code == 202
        settled(live_pages)
        live = client.get("/api/dashboard")
        assert live.status_code == 200
        assert service._dashboard_snapshot_path(store, "nonadmin").exists()
        live_pages.stop()
        settled(live_pages)

        # 新进程：空内存槽，首个响应只能来自磁盘快照(fresh 恢复不触发重建)。
        builds.clear()
        restarted.start()
        monkeypatch.setattr(service, "PAGES", restarted)
        restored = client.get("/api/dashboard")
        assert restored.status_code == 200
        settled(restarted)
        assert builds == []
        return live.json(), restored.json()
    finally:
        app.dependency_overrides.pop(api_routes.verify_session, None)
        app.dependency_overrides.pop(api_routes.current_user_store, None)
        client.close()
        for manager in (live_pages, restarted):
            manager.stop()
            settled(manager)


def test_http_dashboard_cold_restore_matches_live_wire_json(tmp_path, monkeypatch):
    """(b) 冷启动恢复响应与实时响应逐值逐类型深度相等；金额域在两份响应里都是 JSON number。"""
    live, restored = _live_and_restored_dashboard(tmp_path, monkeypatch)
    for body in (live, restored):
        for row in body["portfolio"]["positions"]:
            for field in ("preview_daily_pnl", "market_val", "total_cost"):
                assert _is_json_number(row[field]), (field, row[field])
    assert live["refresh"]["state"] == restored["refresh"]["state"] == "fresh"
    # 读时现算的结果年龄与来源层(v1.13.x 阶段 B:实时 = cycle、冷启动 = restored)是仅有允许不同的字段；
    # computed_at 相同证明恢复的就是这次构建。
    assert (live["refresh"].pop("layer"), restored["refresh"].pop("layer")) == (
        service.LAYER_CYCLE, service.LAYER_RESTORED)
    live["refresh"].pop("age_ms")
    restored["refresh"].pop("age_ms")
    assert _typed(restored) == _typed(live)


def test_http_dashboard_group_sum_identical_after_cold_restore(tmp_path, monkeypatch):
    """(c) 按前端 computeGroupStat 的 `todayAmt += preview.value` 累加：两份响应合计相等且有限。"""
    live, restored = _live_and_restored_dashboard(tmp_path, monkeypatch)
    totals = []
    for body in (live, restored):
        total = 0
        for row in body["portfolio"]["positions"]:
            value = row["preview_daily_pnl"]
            assert _is_json_number(value), value  # 字符串在 JS 里 0 + "12.34" 会变成拼接
            total += value
        assert math.isfinite(total)
        totals.append(total)
    assert totals[0] == totals[1]
    assert totals[0] == pytest.approx(float(Decimal("12.34") + Decimal("-5.67")))


@pytest.mark.parametrize("field", ["code_version", "code_fingerprint"])
def test_pre_v1_12_8_string_snapshot_is_not_restored_across_versions(tmp_path, monkeypatch, field):
    """(d) v1.12.7 写的定点字符串快照：部署后 FC_VERSION 与源码指纹必变，恢复时不装入任何条目。"""
    monkeypatch.setenv("FC_VERSION", "v1.12.8")
    store = _wire_store(tmp_path, monkeypatch)
    identity = service._dashboard_disk_identity(store)
    path = service._dashboard_snapshot_path(store, "nonadmin")
    old_identity = {"code_version": "v1.12.7", "code_fingerprint": "v1.12.7-source-digest"}

    def write_legacy(snapshot_identity):
        service.config.save_json_file(path, {
            "schema": service.DASHBOARD_SNAPSHOT_SCHEMA,
            "identity": snapshot_identity,
            "completed_at": time.time(),
            # 旧版经 decimal_default 写出的形态：金额域为定点字符串。
            "payload": {"portfolio": {"positions": [{
                "code": "000001", "preview_daily_pnl": "12.34", "market_val": "1234.50",
                "total_cost": "1200.00",
            }]}},
            "quote_meta": None,
        }, mode=0o600)

    key = ("dashboard", (store.username, str(store.root)), ("nonadmin",))
    token_reader = lambda: service.source_token(store)  # noqa: E731
    pages = PageRefresh()
    write_legacy(dict(identity, **{field: old_identity[field]}))
    pages.restore_dashboard(key, token_reader, store, variant="nonadmin")
    assert key not in pages._entries
    # 对照：同一份内容若版本身份一致会被装入 —— 拒绝来自版本身份，而不是其他校验。
    write_legacy(identity)
    pages.restore_dashboard(key, token_reader, store, variant="nonadmin")
    assert key in pages._entries


@pytest.mark.parametrize("bad", [
    Decimal("NaN"), Decimal("Infinity"), Decimal("-Infinity"), Decimal("sNaN"),
    float("nan"), float("inf"),
], ids=["decimal-nan", "decimal-inf", "decimal-neg-inf", "decimal-snan", "float-nan", "float-inf"])
def test_non_finite_payload_skips_snapshot_without_nan_literal(tmp_path, monkeypatch, caplog, bad):
    """非有限值实时路由同样无法输出(allow_nan=False → 500)：不抛错、不写 NaN / Infinity 字面量，
    也不再兜底成 "0"；本轮放弃落盘，上一份有效快照保持原样。"""
    caplog.set_level(logging.WARNING, logger=service.__name__)
    store = _wire_store(tmp_path, monkeypatch)
    path = service._dashboard_snapshot_path(store, "nonadmin")
    assert persist_dashboard(store, BuiltPage(decimal_dashboard_payload()), variant="nonadmin")
    before = path.read_bytes()
    with service._SNAPSHOT_PERSISTED_LOCK:
        service._SNAPSHOT_PERSISTED.pop(str(path), None)  # 越过 60 秒节流，真正走到编码
    payload = decimal_dashboard_payload()
    payload["portfolio"]["positions"][0]["preview_daily_pnl"] = bad

    assert persist_dashboard(store, BuiltPage(payload), variant="nonadmin") is False
    after = path.read_bytes()
    assert after == before
    assert b"NaN" not in after and b"Infinity" not in after
    assert any("page.refresh.persist_skipped" in record.getMessage() for record in caplog.records)


def _soft_owner(store):
    return (store.username, str(store.root))


class _Identity:
    """测试用首页盘上身份:资金文件 stamp 跟随真实文件,官方金额依据由用例控制。"""

    def __init__(self, store, money="m0"):
        self.store, self.money, self.version = store, money, "v"

    def __call__(self):
        stat = self.store.funds_file.stat()
        return {"day": "2026-09-09", "account": self.store.username, "code_version": self.version,
                "code_fingerprint": "f", "money_basis": self.money,
                "funds": [stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size]}


def _read(pages, key, reader, ident, builder):
    return pages.read(key, reader, builder, persistent_token_reader=ident)


def _publish(pages, key, reader, ident, value):
    assert _read(pages, key, reader, ident, lambda: dashboard(value)).status_code == 202
    settled(pages)
    assert _read(pages, key, reader, ident, lambda: dashboard("unused"))["valuation"]["funds"] == [value]


def _soft_write(store):
    """模拟 fund_service 的软写入:资金锁内写盘 + 本账户读缓存失效。"""
    _bump_mtime(store.funds_file)
    invalidate_read_cache("funds", "positions", "monitor", "monitor_result", scope=store.username)


def _keep(pages, store, reader, ident, before, before_identity):
    return pages.keep_after_soft_write(
        _soft_owner(store), before, reader(), identity=ident(), before_identity=before_identity,
    )


def _soft_setup(pages, tmp_path, monkeypatch, value="before"):
    store = _store(tmp_path)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 9))
    key = ("dashboard", _soft_owner(store), ("nonadmin",))
    reader = lambda: service.source_token(store)  # noqa: E731
    ident = _Identity(store)
    _publish(pages, key, reader, ident, value)
    return store, key, reader, ident


def test_soft_write_serves_old_value_as_refreshing_then_rebuilds(pages, tmp_path, monkeypatch):
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    before, before_identity = reader(), ident()
    _soft_write(store)
    assert _keep(pages, store, reader, ident, before, before_identity) == 1
    kept = _read(pages, key, reader, ident, lambda: dashboard("after"))
    assert kept["valuation"]["funds"] == ["before"]          # 旧金额不清空
    assert kept["refresh"]["state"] == "refreshing"          # 明示后台更新中，并已排队重建
    settled(pages)
    rebuilt = _read(pages, key, reader, ident, lambda: dashboard("unused"))
    assert rebuilt["valuation"]["funds"] == ["after"] and rebuilt["refresh"]["state"] == "fresh"


def test_soft_write_keep_requires_exact_before_token(pages, tmp_path, monkeypatch):
    """写前身份对不上(中间夹了别的写入)→ 不保留，照旧 202,绝不回显可能已过期的金额。"""
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    _bump_mtime(store.funds_file)                              # 一次未登记的写入(如买入)
    before, before_identity = reader(), ident()
    _soft_write(store)
    assert _keep(pages, store, reader, ident, before, before_identity) == 0
    assert _read(pages, key, reader, ident, lambda: dashboard("after")).status_code == 202


@pytest.mark.parametrize("when", ["before_write", "during_write"])
def test_soft_write_keep_tolerates_official_fact_change(pages, tmp_path, monkeypatch, when):
    'v1.12.41。'
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    if when == "before_write":
        ident.money = "m1"
    before, before_identity = reader(), ident()
    _soft_write(store)
    if when == "during_write":
        ident.money = "m1"
    assert _keep(pages, store, reader, ident, before, before_identity) == 1
    kept = _read(pages, key, reader, ident, lambda: dashboard("after"))
    assert kept["valuation"]["funds"] == ["before"] and kept["refresh"]["state"] == "refreshing"
    settled(pages)
    assert _read(pages, key, reader, ident, lambda: dashboard("unused"))["valuation"]["funds"] == ["after"]


def test_soft_write_keep_rejects_code_version_change_during_write(pages, tmp_path, monkeypatch):
    """硬身份(除资金文件 stamp)在写前写后必须一致：期间换了代码版本就不保留，照旧 202。"""
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    before, before_identity = reader(), ident()
    _soft_write(store)
    ident.version = "v2"
    assert _keep(pages, store, reader, ident, before, before_identity) == 0
    assert _read(pages, key, reader, ident, lambda: dashboard("after")).status_code == 202


def test_soft_write_keep_requires_readable_identities_and_dashboard_only(pages, tmp_path, monkeypatch):
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    owner = _soft_owner(store)
    returns_key = ("returns", owner, ("days", 30))
    assert pages.read(returns_key, reader, lambda: dashboard("returns")).status_code == 202
    settled(pages)
    before, before_identity = reader(), ident()
    _soft_write(store)
    after = reader()
    assert pages.keep_after_soft_write(owner, before, after, identity=None, before_identity=before_identity) == 0
    assert pages.keep_after_soft_write(owner, before, after, identity=ident(), before_identity=None) == 0
    assert pages.keep_after_soft_write(owner, before, after, identity=ident(), before_identity=before_identity) == 1
    assert pages._entries[returns_key].token == before         # 收益页没有金额依据身份,不保留
    assert pages._entries[key].persistent_token == ident()


def test_soft_write_keep_skips_cross_day(pages, tmp_path, monkeypatch):
    store = _store(tmp_path)
    day = [date(2026, 9, 9)]
    monkeypatch.setattr(service, "today_bjt", lambda: day[0])
    key = ("dashboard", _soft_owner(store), ("nonadmin",))
    reader = lambda: service.source_token(store)  # noqa: E731
    ident = _Identity(store)
    _publish(pages, key, reader, ident, "dash")
    before, before_identity = reader(), ident()
    _soft_write(store)
    day[0] = date(2026, 9, 10)
    assert _keep(pages, store, reader, ident, before, before_identity) == 0     # 跨北京日


def test_soft_write_during_build_discards_inflight_result_and_rebuilds(pages, tmp_path, monkeypatch):
    """在途构建基于写前事实(不含新自选行):条目被替换后它的结果必须丢弃，不能当新鲜值发布。"""
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    gate, entered = Event(), Event()

    def slow():
        entered.set()
        assert gate.wait(3)
        return dashboard("stale-build")

    pages._entries[key].completed -= service.FRESH_SECONDS + 1
    assert _read(pages, key, reader, ident, slow)["valuation"]["funds"] == ["before"]
    assert entered.wait(1)
    before, before_identity = reader(), ident()
    _soft_write(store)
    assert _keep(pages, store, reader, ident, before, before_identity) == 1
    gate.set()
    settled(pages)
    served = _read(pages, key, reader, ident, lambda: dashboard("after"))
    assert served["valuation"]["funds"] == ["before"]          # 在途旧构建未发布
    assert served["refresh"]["state"] == "refreshing"
    settled(pages)
    assert _read(pages, key, reader, ident, lambda: dashboard("unused"))["valuation"]["funds"] == ["after"]


def test_hard_write_after_soft_keep_still_returns_202(pages, tmp_path, monkeypatch):
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    before, before_identity = reader(), ident()
    _soft_write(store)
    assert _keep(pages, store, reader, ident, before, before_identity) == 1
    _soft_write(store)                                          # 随后一次未登记(资金)写入
    assert _read(pages, key, reader, ident, lambda: dashboard("after")).status_code == 202


def test_soft_write_mark_carries_token_and_identity(tmp_path, monkeypatch):
    """模块入口:写前标记同时带 source token 与首页盘上身份;身份读不出时为 None(不保留)。"""
    store = _store(tmp_path)
    monkeypatch.setattr(service.PAGES, "_executor", object())
    calls = []

    def identity(_store, **kwargs):
        calls.append(kwargs)
        return {"money_basis": "m0"}

    monkeypatch.setattr(service, "_dashboard_disk_identity", identity)
    mark = service.soft_write_token(store)
    assert mark.token == service.source_token(store) and mark.identity == {"money_basis": "m0"}
    # 保留只看硬身份：官净 / 入账读不稳不让写前标记失效(v1.12.41)
    assert calls == [{"tolerate_unstable_money": True}]

    for error in (OSError("disk"), TypeError("未预期的身份读取异常")):
        def boom(_store, error=error, **_kwargs):
            raise error

        monkeypatch.setattr(service, "_dashboard_disk_identity", boom)
        assert service.soft_write_token(store).identity is None


def test_soft_write_mark_never_raises_into_the_write(tmp_path, monkeypatch):
    """fable 终审 P3-1:写前标记是体验优化，token 读取的任何异常都只放弃保留(返回 None),
    不能让资金锁内的加自选 / 改分组 / 删除 / 排序写入失败。"""
    store = _store(tmp_path)
    monkeypatch.setattr(service.PAGES, "_executor", object())

    def boom(_store):
        raise KeyError("未预期的 token 读取异常")

    monkeypatch.setattr(service, "source_token", boom)
    assert service.soft_write_token(store) is None


# ─── v1.13.x 阶段 B:资金写入登记换条目(mark_funds_write)与资金事件发布(publish_funds_event) ───

def test_funds_write_mark_swaps_to_awaiting_entry_then_rebuild_publishes(pages, tmp_path, monkeypatch):
    """登记换新条目:token = 写后、可见值清空(读取照旧 202,绝不回显写前金额)、base_value 沿用旧基底、冷启动身份
    不再参与判定、已过新鲜期;之后的读取照常排队完整周期重建并发布新结果。"""
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    entry = pages._entries[key]
    base = entry.base_value
    assert base is not None and base is entry.value
    before = reader()
    _soft_write(store)                                          # 机械上与硬资金写入相同:写盘 + 本账户读缓存失效
    after = reader()
    assert after != before
    assert pages.base_state(key, base) == service.BASE_ON
    assert pages.mark_funds_write(key, after, base) is True
    marked = pages._entries[key]
    assert marked is not entry and marked.token == after and marked.value is None and marked.base_value is base
    assert marked.persistent_token is None and marked.strong_token == entry.strong_token
    assert marked.completed <= time.monotonic() - service.FRESH_SECONDS
    assert marked.completed_wall == entry.completed_wall and marked.overlay_rendered_at is None
    assert key not in pages._waiting and marked.failed is False
    assert pages.base_state(key, base) == service.BASE_AWAITING_FUNDS
    assert pages.base_state(key, base, token=before) == service.BASE_SUPERSEDED
    assert pages.entry_on_base(key, base) is False                  # 阶段 A 的「在基底上」要求有可见值
    assert _read(pages, key, reader, ident, lambda: dashboard("after")).status_code == 202
    settled(pages)
    rebuilt = _read(pages, key, reader, ident, lambda: dashboard("unused"))
    assert rebuilt["valuation"]["funds"] == ["after"] and rebuilt["refresh"]["state"] == "fresh"


@pytest.fixture
def quiet_pages():
    """注入时钟、不真起构建的刷新器(排队项留在 _waiting 里可断言)。"""
    clock = {"now": 1000.0}
    manager = PageRefresh(clock=lambda: clock["now"])
    manager.start()
    manager._dispatch_locked = lambda: None
    yield manager, clock
    manager.stop()


_FUNDS_KEY = ("dashboard", ("alice", "/x"), ("nonadmin",))


def _published_entry(pages, clock, token=("2026-11-03", "/x/funds.json", 1)):
    base = dashboard("base")
    # 首页读取不带 strong_token(api_routes.api_dashboard),条目同为 None
    entry = service._Entry(token=token, strong_token=None, persistent_token={"day": "2026-11-03"}, value=base,
                           base_value=base, completed=clock["now"], completed_wall=1_700_000_000.0)
    with pages._lock:
        pages._entries[_FUNDS_KEY] = entry
    return entry, base


def test_publish_funds_event_serves_result_and_still_queues_full_rebuild(quiet_pages):
    pages, clock = quiet_pages
    entry, base = _published_entry(pages, clock)
    after = (entry.token[0], entry.token[1], 2)
    pages._waiting[_FUNDS_KEY] = ("stale-work",)
    assert pages.mark_funds_write(_FUNDS_KEY, after, base) is True
    assert _FUNDS_KEY not in pages._waiting                         # 排队中的旧条目任务作废
    marked = pages._entries[_FUNDS_KEY]
    assert marked.completed == clock["now"] - service.FRESH_SECONDS
    assert pages.read(_FUNDS_KEY, lambda: after, lambda: dashboard("unused")).status_code == 202
    assert pages._waiting[_FUNDS_KEY][0] is marked                  # 等待期间读取:202 + 排队完整周期
    pages._waiting.clear()
    clock["now"] += 0.3
    event = dashboard("event")
    assert pages.publish_funds_event(_FUNDS_KEY, after, base, event) is True
    assert pages._entries[_FUNDS_KEY] is marked
    assert marked.value is event and marked.base_value is event and marked.overlay_rendered_at == 1000.3
    assert marked.completed == 990.0 and marked.overlay_rendered_wall > 0.0          # 周期年龄不动
    served = pages.read(_FUNDS_KEY, lambda: after, lambda: dashboard("unused"))
    assert served["valuation"]["funds"] == ["event"] and served["refresh"]["state"] == "fresh"
    assert _FUNDS_KEY in pages._waiting                             # 已过新鲜期:照常排队完整周期重建
    assert pages.base_state(_FUNDS_KEY, event) == service.BASE_ON
    assert pages.base_state(_FUNDS_KEY, base) == service.BASE_REPLACED


def test_publish_funds_event_refuses_token_base_or_replaced_entry(quiet_pages):
    pages, clock = quiet_pages
    entry, base = _published_entry(pages, clock)
    after = (entry.token[0], entry.token[1], 2)
    event = dashboard("event")
    assert pages.publish_funds_event(_FUNDS_KEY, after, base, event) is False        # 未登记:token 仍是写前
    assert pages.mark_funds_write(_FUNDS_KEY, after, base) is True
    assert pages.publish_funds_event(_FUNDS_KEY, entry.token, base, event) is False  # token 不符
    assert pages.publish_funds_event(_FUNDS_KEY, after, dashboard("other"), event) is False  # 基底不符
    assert pages.publish_funds_event(_FUNDS_KEY, after, base, {"not": "page"}) is False
    assert pages.publish_funds_event(("dashboard", ("nobody", "/y"), ()), after, base, event) is False
    later = (entry.token[0], entry.token[1], 3)
    assert pages.mark_funds_write(_FUNDS_KEY, later, base) is True                   # 第二次写入:再换条目
    assert pages.publish_funds_event(_FUNDS_KEY, after, base, event) is False        # 旧写入的事件作废
    assert pages.base_state(_FUNDS_KEY, base, token=after) == service.BASE_SUPERSEDED
    assert pages.read(_FUNDS_KEY, lambda: later + ("x",), lambda: None).status_code == 202   # 未登记写入 → 硬失效换条目
    assert pages.publish_funds_event(_FUNDS_KEY, later, base, event) is False
    assert pages.base_state(_FUNDS_KEY, base) == service.BASE_REPLACED
    assert pages._entries[_FUNDS_KEY].value is None


def test_mark_funds_write_refusals(quiet_pages):
    pages, clock = quiet_pages
    entry, base = _published_entry(pages, clock)
    after = (entry.token[0], entry.token[1], 2)
    assert pages.mark_funds_write(_FUNDS_KEY, after, dashboard("other")) is False    # 条目不以它为基底
    assert pages.mark_funds_write(_FUNDS_KEY, ("2026-11-04",) + after[1:], base) is False   # 跨北京日
    assert pages.mark_funds_write(_FUNDS_KEY, after, base, before_token=("elsewhere",)) is False  # 夹了别的写入
    assert pages.mark_funds_write(_FUNDS_KEY, after, None) is False
    assert pages.mark_funds_write(_FUNDS_KEY, None, base) is False
    assert pages.mark_funds_write(("dashboard", ("nobody", "/y"), ()), after, base) is False
    assert pages._entries[_FUNDS_KEY] is entry
    assert pages.mark_funds_write(_FUNDS_KEY, after, base, before_token=entry.token) is True
    pages.stop()
    assert pages.mark_funds_write(_FUNDS_KEY, after, base) is False                 # 停服


def test_mark_funds_write_discards_build_started_before_write(quiet_pages):
    """写前起跑的在途构建:条目已被换掉,收尾按既有规则丢弃(不能以写前资金发布),新条目仍在等资金事件。"""
    pages, clock = quiet_pages
    entry, base = _published_entry(pages, clock)
    token = entry.token
    after = (token[0], token[1], 2)
    with pages._lock:
        pages._running[_FUNDS_KEY] = entry

    def builder():
        assert pages.mark_funds_write(_FUNDS_KEY, after, base) is True                # 写入发生在构建中途
        return dashboard("stale-build")

    pages._build(_FUNDS_KEY, entry, pages._generation, lambda: token, builder)
    marked = pages._entries[_FUNDS_KEY]
    assert marked is not entry and marked.value is None and marked.base_value is base
    assert entry.value is base and _FUNDS_KEY not in pages._running
    assert pages.read(_FUNDS_KEY, lambda: after, lambda: None).status_code == 202


def _returns_store(tmp_path, monkeypatch, day=None):
    days = day or [date(2026, 10, 21)]
    monkeypatch.setattr(service, "today_bjt", lambda: days[0])
    store = SimpleNamespace(username="returns-user", root=tmp_path, funds_file=tmp_path / "funds.json")
    store.funds_file.write_text('{"funds": []}')
    return store


def _returns(value):
    return BuiltPage({scope: {"scope": scope, "value": value} for scope in ("all", "a_share", "overseas")})


def _read_returns(store, builder):
    return service.page_response(
        "returns", store, builder, params=("days", 30), scope="all",
        monitor_max_age=service.RETURNS_MONITOR_MAX_AGE_SECONDS,
    )


def test_returns_page_serves_same_day_result_older_than_max_age(tmp_path, monkeypatch):
    """超过 900 s 的同日旧收益结果照常回显并标更新中、后台重建；此前返回 202,前端把收益小图清成「加载中」。"""
    now = [100.0]
    pages = PageRefresh(clock=lambda: now[0])
    _count_inflight_builds(pages)
    pages.start()
    monkeypatch.setattr(service, "PAGES", pages)
    store = _returns_store(tmp_path, monkeypatch)
    gate = Event()

    def slow():
        assert gate.wait(3)
        return _returns(2)

    try:
        assert _read_returns(store, lambda: _returns(1)).status_code == 202      # 冷启动尚无结果
        settled(pages)
        assert _read_returns(store, lambda: _returns("unused"))["value"] == 1
        now[0] += service.MAX_AGE_SECONDS + 1
        stale = _read_returns(store, slow)
        assert stale["value"] == 1
        assert stale["refresh"]["state"] == "refreshing"
        assert stale["refresh"]["age_ms"] > service.MAX_AGE_SECONDS * 1000
        gate.set()
        settled(pages)
        rebuilt = _read_returns(store, lambda: _returns("unused"))
        assert rebuilt["value"] == 2 and rebuilt["refresh"]["state"] == "fresh"
    finally:
        gate.set()
        pages.stop()
        settled(pages)


@pytest.mark.parametrize("change", ["funds", "day"])
def test_returns_page_still_rejects_old_result_after_funds_write_or_new_day(tmp_path, monkeypatch, pages, change):
    """资金文件写入(买卖、设置持仓、在途结算)与跨北京日仍硬失效：不回显旧收益，等重建。"""
    monkeypatch.setattr(service, "PAGES", pages)
    day = [date(2026, 10, 21)]
    store = _returns_store(tmp_path, monkeypatch, day)
    assert _read_returns(store, lambda: _returns(1)).status_code == 202
    settled(pages)
    assert _read_returns(store, lambda: _returns("unused"))["value"] == 1
    if change == "funds":
        _bump_mtime(store.funds_file)
    else:
        day[0] = date(2026, 10, 22)
    assert _read_returns(store, lambda: _returns(2)).status_code == 202
    settled(pages)
    assert _read_returns(store, lambda: _returns("unused"))["value"] == 2


@pytest.mark.parametrize("kind,expected", [
    ("dashboard", math.inf), ("returns", math.inf), ("returns_bootstrap", service.MAX_AGE_SECONDS),
])
def test_page_response_same_day_stale_window_by_kind(tmp_path, monkeypatch, kind, expected):
    """首页与收益曲线同北京日旧结果可回显；收益明细首包仍按 900 s。"""
    captured = {}

    class FakePages:
        enabled = True

        def restore_dashboard(self, *_args, **_kwargs):
            return None

        def read(self, _key, _token_reader, _builder, **kwargs):
            captured.update(kwargs)
            return "served"

    monkeypatch.setattr(service, "PAGES", FakePages())
    store = _returns_store(tmp_path, monkeypatch)
    params = ("nonadmin",) if kind == "dashboard" else ()
    assert service.page_response(kind, store, lambda: None, params=params) == "served"
    assert captured["max_age"] == expected


def test_storage_stage_counts_survive_background_log(pages, caplog):
    """后台日志保留操作次数和丢弃数，普通阶段不误作存储次数。"""
    from core import stage_timing
    from web.observability import record_stage
    def build():
        with stage_timing.stage_sink(record_stage):
            for _ in range(3):
                stage_timing.record_stage("qcache_compare", 1.0)
            stage_timing.record_stage("ledger_v3_file_fsync", 2.0)
            stage_timing.record_stage("monitor_run", 5.0)
        return dashboard()
    with caplog.at_level(logging.INFO, logger=service.__name__):
        pages.read(("dashboard", "user"), lambda: (), build)
        settled(pages)
    record = _refresh_records(caplog, "dashboard")[-1][1]
    assert record["stage_calls"] == {"qcache_compare": 3, "ledger_v3_file_fsync": 1}
    assert record["stages"]["qcache_compare"] == 3.0
    assert record["dropped_observations"] == 0


# ─── v1.13.x 阶段 B:refresh.layer(可见值来源层)──────────────────────────────────────────────

def test_refresh_layer_cycle_overlay_and_soft_write_keeps_layer(pages, tmp_path, monkeypatch):
    """完整周期发布 → cycle;行情覆盖 → overlay;软写入保留换新条目时沿用旧值的层;之后的重建回到 cycle。"""
    store, key, reader, ident = _soft_setup(pages, tmp_path, monkeypatch)
    assert _read(pages, key, reader, ident, lambda: dashboard("unused"))["refresh"]["layer"] == service.LAYER_CYCLE
    entry = pages._entries[key]
    assert pages.publish_overlay(key, entry.base_value, dashboard("overlay")) is True
    served = _read(pages, key, reader, ident, lambda: dashboard("unused"))
    assert served["valuation"]["funds"] == ["overlay"] and served["refresh"]["layer"] == service.LAYER_OVERLAY
    before, before_identity = reader(), ident()
    _soft_write(store)
    assert _keep(pages, store, reader, ident, before, before_identity) == 1
    assert pages._entries[key] is not entry and pages._entries[key].layer == service.LAYER_OVERLAY
    kept = _read(pages, key, reader, ident, lambda: dashboard("after"))
    assert kept["valuation"]["funds"] == ["overlay"] and kept["refresh"]["layer"] == service.LAYER_OVERLAY
    settled(pages)
    rebuilt = _read(pages, key, reader, ident, lambda: dashboard("unused"))
    assert rebuilt["valuation"]["funds"] == ["after"] and rebuilt["refresh"]["layer"] == service.LAYER_CYCLE


def test_refresh_layer_funds_event_waiting_state_has_no_layer_and_202_body_unchanged(quiet_pages):
    pages, clock = quiet_pages
    entry, base = _published_entry(pages, clock)
    entry.layer = service.LAYER_CYCLE
    assert pages.read(_FUNDS_KEY, lambda: entry.token, lambda: None)["refresh"]["layer"] == service.LAYER_CYCLE
    after = (entry.token[0], entry.token[1], 2)
    assert pages.mark_funds_write(_FUNDS_KEY, after, base) is True
    assert pages._entries[_FUNDS_KEY].layer is None                               # 等待态:尚无可见值
    pending = pages.read(_FUNDS_KEY, lambda: after, lambda: None)
    assert pending.status_code == 202
    assert json.loads(pending.body) == {"status": "refreshing", "retry_after_ms": 2000}   # 202 体不带 refresh / layer
    event = dashboard("event")
    assert pages.publish_funds_event(_FUNDS_KEY, after, base, event) is True
    served = pages.read(_FUNDS_KEY, lambda: after, lambda: None)
    assert served["valuation"]["funds"] == ["event"] and served["refresh"]["layer"] == service.LAYER_FUNDS_EVENT
    assert set(served["refresh"]) == {"state", "computed_at", "rebuilt_at", "age_ms", "retry_after_ms", "layer"}
    assert pages.publish_overlay(_FUNDS_KEY, event, dashboard("overlay")) is True   # 之后的覆盖以资金事件结果为基底
    assert pages.read(_FUNDS_KEY, lambda: after, lambda: None)["refresh"]["layer"] == service.LAYER_OVERLAY


def test_refresh_layer_prebuild_publish_is_cycle(quiet_pages, monkeypatch):
    pages, _clock = quiet_pages
    monkeypatch.setattr(service, "source_token", lambda s: ("src",))
    monkeypatch.setattr(service, "_dashboard_disk_identity", lambda s, **k: {"day": "2026-11-03"})
    monkeypatch.setattr(service, "_save_dashboard_snapshot", lambda *a, **k: True)
    store = SimpleNamespace(username="alice", root="/x")
    prebuilt = BuiltPage({"valuation": {"funds": ["prebuilt"]}}, None, facts={"day": "2026-11-03"})
    assert pages.publish_dashboard(store, prebuilt, source=("src",)) is True
    served = pages.read(_FUNDS_KEY, lambda: ("src",), lambda: None)
    assert served["valuation"]["funds"] == ["prebuilt"] and served["refresh"]["layer"] == service.LAYER_CYCLE


def test_refresh_layer_restored_after_cold_start(tmp_path, monkeypatch):
    root = tmp_path / "users" / "alice"
    root.mkdir(parents=True)
    funds_file = root / "funds.json"
    user_cache_file = root / "user_cache.json"
    quant_cache_file = tmp_path / "quant_engine_cache.json"
    funds_file.write_text('{"funds": []}', encoding="utf-8")
    user_cache_file.write_text('{"funds": {}}', encoding="utf-8")
    quant_cache_file.write_text('{}', encoding="utf-8")
    monkeypatch.setattr(service.config, "CACHE_FILE", quant_cache_file)
    monkeypatch.setattr(service, "today_bjt", lambda: date(2026, 9, 28))
    store = SimpleNamespace(username="alice", root=root, funds_file=funds_file, user_cache_file=user_cache_file)
    assert persist_dashboard(store, dashboard("persisted"))
    pages = PageRefresh()
    pages.start()
    key = ("dashboard", ("alice", str(root)), ())
    try:
        pages.restore_dashboard(key, lambda: service.source_token(store), store)
        assert pages._entries[key].layer == service.LAYER_RESTORED
        result = pages.read(key, lambda: service.source_token(store), lambda: dashboard("rebuilt"),
                            persistent_token_reader=lambda: service._dashboard_disk_identity(store))
        assert result["valuation"]["funds"] == ["persisted"] and result["refresh"]["layer"] == service.LAYER_RESTORED
    finally:
        pages.stop()
        settled(pages)


def test_refresh_layer_on_multi_scope_pages_is_cycle(pages):
    """非首页页面同样带 layer(只有完整周期发布,恒为 cycle);每个分组一份。"""
    key = ("earnings", ("alice", "/x"), ())
    assert pages.read(key, lambda: ("t",), lambda: BuiltPage({"a": {}, "b": {}})).status_code == 202
    settled(pages)
    result = pages.read(key, lambda: ("t",), lambda: BuiltPage({"a": {}, "b": {}}))
    assert {name: payload["refresh"]["layer"] for name, payload in result.items()} == {
        "a": service.LAYER_CYCLE, "b": service.LAYER_CYCLE}


def test_corrupt_funds_identity_turns_into_explicit_error_after_confirmation():
    """v1.15.3(11-10 审查 P2):资金文件读不出持续 5 秒以上 → 503 明确报「需要从备份恢复」,不再无限「更新中」;
    短暂出现仍按 202;恢复可读后计时清零。"""
    from web import dashboard_identity
    now = [100.0]
    pages = PageRefresh(clock=lambda: now[0])
    key = ("dashboard", "user")
    state = {"bad": True}

    def identity():
        if state["bad"]:
            raise dashboard_identity.FundsFileUnreadable("资金文件 JSON 读不出")
        return {"day": "2026-11-13"}

    first = pages.read(key, lambda: (), lambda: dashboard(), persistent_token_reader=identity)
    assert first.status_code == 202
    now[0] += service.FUNDS_UNREADABLE_CONFIRM_SECONDS
    second = pages.read(key, lambda: (), lambda: dashboard(), persistent_token_reader=identity)
    assert second.status_code == 503
    body = json.loads(second.body)
    assert body["code"] == "funds_unreadable" and "从备份恢复" in body["detail"]
    state["bad"] = False
    pages.read(key, lambda: (), lambda: dashboard(), persistent_token_reader=identity)
    state["bad"] = True
    assert pages.read(key, lambda: (), lambda: dashboard(), persistent_token_reader=identity).status_code == 202


def test_fund_code_sets_raises_unreadable_for_corrupt_file(tmp_path):
    from web import dashboard_identity
    store = SimpleNamespace(funds_file=tmp_path / "funds.json", root=tmp_path)
    store.funds_file.write_text("{坏的", encoding="utf-8")
    with pytest.raises(dashboard_identity.FundsFileUnreadable):
        dashboard_identity.fund_code_sets(store)
    store.funds_file.write_text('{"funds": 5}', encoding="utf-8")
    with pytest.raises(dashboard_identity.FundsFileUnreadable):
        dashboard_identity.fund_code_sets(store)


def test_rebuild_failure_wins_over_overlay_freshness():
    """v1.15.3(11-10 审查 P2):完整重建失败后,即使行情覆盖刚刷新过展示时间,状态也给 error,并带 rebuilt_at。"""
    now = [100.0]
    pages = PageRefresh(clock=lambda: now[0])
    pages.start()
    key = ("dashboard", "user")
    try:
        pages.read(key, lambda: (), lambda: dashboard())
        settled(pages)
        ok = pages.read(key, lambda: (), lambda: dashboard())
        assert ok["refresh"]["state"] == "fresh" and ok["refresh"]["rebuilt_at"]
        entry = pages._entries[key]
        with pages._lock:
            entry.failed = True
            entry.retry_at = now[0] + 30
            entry.overlay_rendered_at = now[0]
            entry.overlay_rendered_wall = entry.completed_wall + 5
        got = pages.read(key, lambda: (), lambda: dashboard())
        assert got["refresh"]["state"] == "error"
        assert got["refresh"]["rebuilt_at"] < got["refresh"]["computed_at"]
    finally:
        pages.stop()
        settled(pages)


def test_background_task_gets_slot_after_waiting_despite_dashboard_stream():
    """v1.15.3(11-10 审查 P2):首页任务源源不断时,后台任务等满 BACKGROUND_MAX_WAIT_SECONDS 就轮到它。"""
    now = [100.0]
    pages = PageRefresh(workers=2, clock=lambda: now[0])
    submitted = []
    pages._executor = SimpleNamespace(submit=lambda fn, key, *a: submitted.append(key))

    def enqueue(key):
        entry = service._Entry(())
        pages._entries[key] = entry
        if key not in pages._waiting:
            pages._waiting_since[key] = now[0]
        pages._waiting[key] = (entry, pages._generation, lambda: (), None, None, None, None)

    with pages._lock:
        pages._running[("dashboard", "busy")] = service._Entry(())
        enqueue(("returns_bootstrap", "u"))
        enqueue(("dashboard", "d1"))
        pages._dispatch_locked()
    assert submitted == [("dashboard", "d1")], "没等够时首页优先"
    with pages._lock:
        pages._running.pop(("dashboard", "d1"))
        now[0] += service.BACKGROUND_MAX_WAIT_SECONDS
        enqueue(("dashboard", "d2"))
        pages._dispatch_locked()
    assert submitted[-1] == ("returns_bootstrap", "u"), "等够了轮到后台任务"
    assert ("returns_bootstrap", "u") not in pages._waiting_since


def test_fund_code_sets_oversized_int_and_read_error_are_unreadable(tmp_path, monkeypatch):
    """Review R1:超长整数(普通 ValueError)与读盘 OSError 也归「读不出」,文件被替换的瞬间按正在变化。"""
    from web import dashboard_identity
    store = SimpleNamespace(funds_file=tmp_path / "funds.json", root=tmp_path)
    store.funds_file.write_text('{"funds": [{"code": "000001", "shares": ' + "1" * 5000 + '}]}', encoding="utf-8")
    with pytest.raises(dashboard_identity.FundsFileUnreadable):
        dashboard_identity.fund_code_sets(store)
    store.funds_file.write_text('{"funds": []}', encoding="utf-8")
    real = Path.read_bytes

    def denied(self):
        if self == store.funds_file:
            raise PermissionError("模拟读盘失败")
        return real(self)
    monkeypatch.setattr(Path, "read_bytes", denied)
    dashboard_identity._CODES_MEMO.clear()
    with pytest.raises(dashboard_identity.FundsFileUnreadable):
        dashboard_identity.fund_code_sets(store)


def test_funds_stat_error_is_unreadable(tmp_path, monkeypatch):
    """Review R2:资金文件 stat 本身出错也归「读不出」(进 5 秒确认后的 503),不再一直 pending。"""
    from web import dashboard_identity
    store = SimpleNamespace(funds_file=tmp_path / "funds.json", root=tmp_path)
    store.funds_file.write_text('{"funds": []}', encoding="utf-8")

    def denied(path):
        raise PermissionError("模拟 stat 失败")
    monkeypatch.setattr(dashboard_identity.money_fact_memo, "file_identity", denied)
    with pytest.raises(dashboard_identity.FundsFileUnreadable):
        dashboard_identity.fund_code_sets(store)


# ─── P1-5(2026-12 审查):预建发布的身份核对与换值一体，旧事实盖不住已发布的新页面 ───────────────────

_PB_KEY = ("dashboard", ("alice", "/x"), ("nonadmin",))
_PB_TOKEN = ("2026-12-18", "/x/funds.json", 1)


def _pb_facts(nav):
    # 硬身份(日期 / 账户 / 资金文件)相同，只有官净事实不同 —— 与官净更正落盘后的盘上身份变化同构
    return {"day": "2026-12-18", "account": "alice", "funds": [1, 1, 1, 1], "money_basis": f"nav-{nav}"}


def _pb_page(nav, built_at):
    return BuiltPage({"valuation": {"funds": [nav]}}, None, facts=_pb_facts(nav), built_at=built_at)


@pytest.fixture
def prebuild_disk(monkeypatch):
    """可控的盘上事实:`identity` / `token` 是当前盘上身份;`on_identity` 是一次性钩子，在某次身份读取**读完之后、
    返回之前**执行 —— 正好落在预建「核对盘上身份」与「换值」之间，模拟此时别的发布者插进来。"""
    disk = {"identity": _pb_facts("1.10"), "token": _PB_TOKEN, "on_identity": None}

    def identity(_store, **_kwargs):
        current = dict(disk["identity"])
        hook, disk["on_identity"] = disk["on_identity"], None
        if hook is not None:
            hook()
        return current

    saved = []
    monkeypatch.setattr(service, "source_token", lambda _store: disk["token"])
    monkeypatch.setattr(service, "_dashboard_disk_identity", identity)
    monkeypatch.setattr(service, "_save_dashboard_snapshot",
                        lambda _store, value, *_a, **_k: saved.append(value) or True)
    return disk, SimpleNamespace(username="alice", root="/x"), saved


def _served_nav(pages):
    served = pages.read(_PB_KEY, lambda: _PB_TOKEN, lambda: None)
    return served["valuation"]["funds"]


def test_prebuild_older_page_cannot_overwrite_newer_page_published_during_its_check(quiet_pages, prebuild_disk):
    """审查复现:旧预建(1.10)核对完盘上身份后，官净更正为 1.11 且新页面已发布;旧预建再换值必须被拒，内存不动。"""
    pages, _clock = quiet_pages
    disk, store, saved = prebuild_disk
    old, new = _pb_page("1.10", 1.0), _pb_page("1.11", 2.0)

    def correction_published():
        disk["identity"] = _pb_facts("1.11")
        assert pages.publish_dashboard(store, new, source=_PB_TOKEN) is True

    disk["on_identity"] = correction_published
    assert pages.publish_dashboard(store, old, source=_PB_TOKEN) is False
    entry = pages._entries[_PB_KEY]
    assert entry.value is new and entry.persistent_token == _pb_facts("1.11")
    assert saved == [new]                                   # 被拒的旧页面也不落盘
    assert _served_nav(pages) == ["1.11"]


def test_prebuild_rejected_when_read_triggered_build_publishes_newer_facts_meanwhile(pages, prebuild_disk):
    """读取触发的完整周期(_build)在预建核对与换值之间发布了新事实:预建重核时盘上身份已变，放弃;周期结果保留。"""
    disk, store, saved = prebuild_disk
    assert pages.publish_dashboard(store, _pb_page("1.10", 0.5), source=_PB_TOKEN) is True
    stale = _pb_page("1.10", 1.0)
    rebuilt = _pb_page("1.11", 3.0)

    def cycle_publishes():
        disk["identity"] = _pb_facts("1.11")
        result = pages.read(_PB_KEY, lambda: _PB_TOKEN, lambda: rebuilt,
                            persistent_token_reader=lambda: dict(disk["identity"]))
        assert result["valuation"]["funds"] == ["1.10"]       # 官净是软变化:先回显旧页并排队重建
        settled(pages)
        assert pages._entries[_PB_KEY].value is rebuilt

    disk["on_identity"] = cycle_publishes
    assert pages.publish_dashboard(store, stale, source=_PB_TOKEN) is False
    entry = pages._entries[_PB_KEY]
    assert entry.value is rebuilt and entry.base_value is rebuilt and entry.built_at == 3.0
    assert [page.payload["valuation"]["funds"] for page in saved] == [["1.10"]]


def test_prebuild_same_facts_never_replaces_a_later_build(quiet_pages, prebuild_disk):
    """同一份盘上事实:较早算完的预建不覆盖已发布的较晚构建;更晚的照常换上。"""
    pages, _clock = quiet_pages
    _disk, store, _saved = prebuild_disk
    later, earlier, newest = _pb_page("1.10", 5.0), _pb_page("1.10", 3.0), _pb_page("1.10", 7.0)
    assert pages.publish_dashboard(store, later, source=_PB_TOKEN) is True
    assert pages.publish_dashboard(store, earlier, source=_PB_TOKEN) is False
    assert pages._entries[_PB_KEY].value is later
    assert pages.publish_dashboard(store, newest, source=_PB_TOKEN) is True
    assert pages._entries[_PB_KEY].value is newest


def test_prebuild_rejected_when_funds_write_registered_during_check(quiet_pages, prebuild_disk):
    """核对与换值之间资金写入已登记(等资金事件):账户发布锁内重核来源 token 拦下，等待态条目原样保留。"""
    pages, _clock = quiet_pages
    disk, store, saved = prebuild_disk
    first = _pb_page("1.10", 1.0)
    assert pages.publish_dashboard(store, first, source=_PB_TOKEN) is True
    after = (_PB_TOKEN[0], _PB_TOKEN[1], 2)

    def funds_write():
        disk["token"] = after
        assert pages.mark_funds_write(_PB_KEY, after, first) is True

    disk["on_identity"] = funds_write
    assert pages.publish_dashboard(store, _pb_page("1.10", 2.0), source=_PB_TOKEN) is False
    entry = pages._entries[_PB_KEY]
    assert entry.token == after and entry.value is None and entry.base_value is first
    assert saved == [first]


def test_prebuild_rejected_when_page_stops_or_restarts_during_check(quiet_pages, prebuild_disk):
    """核对期间页面后台停服:不发布。停服后又重启(代次变化):快照失配，按新代重新核对 —— 期间官净已更正就放弃。"""
    pages, _clock = quiet_pages
    disk, store, saved = prebuild_disk
    disk["on_identity"] = pages.stop
    assert pages.publish_dashboard(store, _pb_page("1.10", 1.0), source=_PB_TOKEN) is False
    assert _PB_KEY not in pages._entries and saved == []

    assert pages.start() is True

    def restart_after_correction():
        pages.stop()
        disk["identity"] = _pb_facts("1.11")
        assert pages.start() is True

    disk["identity"] = _pb_facts("1.10")
    disk["on_identity"] = restart_after_correction
    assert pages.publish_dashboard(store, _pb_page("1.10", 2.0), source=_PB_TOKEN) is False
    assert _PB_KEY not in pages._entries and saved == []


def test_prebuild_quote_overlay_during_check_does_not_block_publish(quiet_pages, prebuild_disk):
    """只换行情的覆盖不换基底:它插在核对与换值之间不算「更新的页面」,预建照常发布。"""
    pages, clock = quiet_pages
    disk, store, saved = prebuild_disk
    base = dashboard("base")
    entry = service._Entry(token=_PB_TOKEN, persistent_token=_pb_facts("1.09"), value=base, base_value=base,
                           completed=clock["now"], completed_wall=1_700_000_000.0, built_at=0.5)
    with pages._lock:
        pages._entries[_PB_KEY] = entry
    disk["on_identity"] = lambda: pages.publish_overlay(_PB_KEY, base, dashboard("overlay"))
    page = _pb_page("1.10", 1.0)
    assert pages.publish_dashboard(store, page, source=_PB_TOKEN) is True
    assert pages._entries[_PB_KEY].value is page and saved == [page]


def test_prebuild_running_build_or_drifting_identity_leaves_page_untouched(quiet_pages, prebuild_disk, monkeypatch):
    pages, _clock = quiet_pages
    _disk, store, saved = prebuild_disk
    first = _pb_page("1.10", 1.0)
    assert pages.publish_dashboard(store, first, source=_PB_TOKEN) is True
    entry = pages._entries[_PB_KEY]
    with pages._lock:
        pages._running[_PB_KEY] = entry                     # 该页正在构建:不抢
    assert pages.publish_dashboard(store, _pb_page("1.10", 2.0), source=_PB_TOKEN) is False
    with pages._lock:
        pages._running.pop(_PB_KEY)

    from web import dashboard_identity

    def drifting(_store, **_kwargs):
        raise dashboard_identity.MoneyBasisChanged("官净正在改写")

    monkeypatch.setattr(service, "_dashboard_disk_identity", drifting)
    assert pages.publish_dashboard(store, _pb_page("1.10", 3.0), source=_PB_TOKEN) is False
    assert pages._entries[_PB_KEY] is entry and entry.value is first and saved == [first]


def test_prebuild_returns_true_once_memory_swapped_even_if_snapshot_not_saved(quiet_pages, prebuild_disk, monkeypatch):
    """返回值只表示内存页面是否换上(审查指出旧实现「返回失败但内存已改」):落盘失败只记日志。"""
    pages, _clock = quiet_pages
    _disk, store, _saved = prebuild_disk
    monkeypatch.setattr(service, "_save_dashboard_snapshot", lambda *_a, **_k: False)
    page = _pb_page("1.10", 1.0)
    assert pages.publish_dashboard(store, page, source=_PB_TOKEN) is True
    assert pages._entries[_PB_KEY].value is page


def test_prebuild_concurrent_publishers_never_move_displayed_facts_backwards(quiet_pages, monkeypatch):
    """多个预建(定时刷新 + 官净写后刷新)与盘上官净连续更正并发:可见事实版本只升不降。"""
    import random

    pages, _clock = quiet_pages
    rng = random.Random(20261218)
    disk = {"version": 0}
    disk_lock = Lock()

    def version():
        with disk_lock:
            return disk["version"]

    def facts(v):
        return {"day": "2026-12-18", "account": "alice", "money_basis": v}

    def identity(_store, **_kwargs):
        current = version()
        time.sleep(rng.uniform(0, 0.001))                    # 拉宽「核对 → 换值」窗口
        return facts(current)

    monkeypatch.setattr(service, "source_token", lambda _store: _PB_TOKEN)
    monkeypatch.setattr(service, "_dashboard_disk_identity", identity)
    monkeypatch.setattr(service, "_save_dashboard_snapshot", lambda *_a, **_k: True)
    store = SimpleNamespace(username="alice", root="/x")
    observed, stop = [], Event()

    def observer():
        while not stop.is_set():
            with pages._lock:
                entry = pages._entries.get(_PB_KEY)
                shown = entry.persistent_token["money_basis"] if entry is not None and entry.value else None
            if shown is not None and (not observed or observed[-1] != shown):
                observed.append(shown)
            time.sleep(0)

    def writer():
        for _ in range(40):
            with disk_lock:
                disk["version"] += 1
            time.sleep(0.001)

    def publisher():
        for _ in range(40):
            v = version()
            page = BuiltPage({"valuation": {"funds": [v]}}, None, facts=facts(v), built_at=time.monotonic())
            time.sleep(rng.uniform(0, 0.001))
            pages.publish_dashboard(store, page, source=_PB_TOKEN)

    with ThreadPoolExecutor(max_workers=5) as pool:
        watch = pool.submit(observer)
        jobs = [pool.submit(writer)] + [pool.submit(publisher) for _ in range(3)]
        for job in jobs:
            job.result()
        stop.set()
        watch.result()
    assert observed, "至少发布过一次"
    assert observed == sorted(observed), f"可见官净事实倒退: {observed}"


def test_prebuild_disk_changes_without_another_publisher(quiet_pages, prebuild_disk):
    pages, _clock = quiet_pages
    disk, store, saved = prebuild_disk
    old = _pb_page("1.10", 2.0)
    disk["on_identity"] = lambda: disk.update(identity=_pb_facts("1.11"))
    assert not pages.publish_dashboard(store, old, source=_PB_TOKEN)
    assert _PB_KEY not in pages._entries and not saved


@pytest.mark.parametrize(("incoming", "accepted"), [
    ((4, 11.0, 21.0), False), ((6, 9.0, 21.0), False), ((6, 11.0, 19.0), False),
    ((6, 11.0, 21.0), True), (None, False),
])
def test_prebuild_keeps_newer_overlay_of_same_facts(quiet_pages, prebuild_disk, incoming, accepted):
    pages, clock = quiet_pages
    disk, store, saved = prebuild_disk
    base = _pb_page("1.10", 1.0)
    with pages._lock:
        pages._entries[_PB_KEY] = service._Entry(
            token=_PB_TOKEN, persistent_token=base.facts, value=base, base_value=base,
            completed=clock["now"], completed_wall=1_700_000_000.0, built_at=base.built_at)
    overlay = dashboard("overlay")
    overlay.market_version = (5, 10.0, 20.0)
    disk["on_identity"] = lambda: pages.publish_overlay(_PB_KEY, base, overlay)
    page = _pb_page("1.10", 2.0)
    page.market_version = incoming
    assert pages.publish_dashboard(store, page, source=_PB_TOKEN) is accepted
    assert pages._entries[_PB_KEY].value is (page if accepted else overlay)
    assert saved == ([page] if accepted else [])


def test_prebuild_quote_sequence_without_state_seed(quiet_pages, prebuild_disk):
    pages, _clock = quiet_pages
    _disk, store, saved = prebuild_disk
    new = _pb_page("1.10", 1.0)
    new.quote_meta = {"source": "stream", "seq": 12}
    old = _pb_page("1.10", 2.0)
    old.quote_meta = {"source": "stream", "seq": 10}
    assert pages.publish_dashboard(store, new, source=_PB_TOKEN)
    assert not pages.publish_dashboard(store, old, source=_PB_TOKEN)
    assert saved == [new] and pages._entries[_PB_KEY].value is new

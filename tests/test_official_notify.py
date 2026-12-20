"""官净写后通知 web 侧(W6):按账户合并、先失效后刷新、失败隔离、生命周期与 lifespan 接线。

全部用虚构账户与假刷新函数，不出网、不读写真实数据。
"""
import ast
import inspect
import logging
import threading
import time

import pytest

from core.engine import official_events, official_mode, official_stream, quote_stream
from core.engine.official_events import OfficialWritten
from tests.store_helpers import FakeStore
from web import cache_state
from web.routes import ops_routes
from web.services import (build_process, dashboard_state, earnings_service, official_notify, page_refresh,
                          snapshot_service, storage_maintenance)


def _event(owners, *, funds_changed=(), codes=("000001",), kinds=("actual",)):
    return OfficialWritten(
        owners=frozenset(owners), codes=frozenset(codes), kinds=frozenset(kinds),
        funds_changed=frozenset(funds_changed), nav_dates={code: "2026-12-18" for code in codes}, at=time.time(),
    )


def _wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class _Recorder:
    """记录每次刷新的账户与时刻;可指定某账户抛错 / 返回 False,或在刷新里阻塞。"""

    def __init__(self, *, fail=(), unknown=(), gate=None):
        self.calls = []
        self.fail = set(fail)
        self.unknown = set(unknown)
        self.gate = gate
        self.entered = threading.Event()
        self._lock = threading.Lock()

    def __call__(self, owner):
        with self._lock:
            self.calls.append((owner, time.monotonic()))
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(5.0)
        if owner in self.fail:
            raise RuntimeError("模拟刷新失败")
        return owner not in self.unknown

    def owners(self):
        with self._lock:
            return [owner for owner, _ in self.calls]


@pytest.fixture
def notifier():
    created = []

    def make(**kwargs):
        kwargs.setdefault("debounce", 0.05)
        kwargs.setdefault("max_wait", 1.0)
        kwargs.setdefault("min_gap", 0.0)
        kwargs.setdefault("invalidate", lambda _owner: None)
        item = official_notify.OfficialNotifier(**kwargs)
        created.append(item)
        return item

    yield make
    for item in created:
        item.stop(timeout=3.0)


# ── 合并与刷新 ────────────────────────────────────────────────────────────────
def test_burst_is_coalesced_into_one_refresh_per_owner(notifier):
    n = notifier(debounce=0.15)
    rec = _Recorder()
    assert n.start(rec) is True
    for _ in range(5):
        n.on_event(_event({"alice", "bob"}))
    n.on_event(_event({"alice"}))
    assert _wait_until(lambda: len(rec.calls) >= 2)
    time.sleep(0.3)                                  # 再等一个静默期:不应有第三次
    assert sorted(rec.owners()) == ["alice", "bob"]
    stats = n.stats()
    assert stats["events"] == 6
    assert stats["coalesced"] == 9                  # 首条登记两个账户，其后 4×2 + 1 次都并入
    assert stats["refreshes"] == 2
    assert stats["pending"] == 0


def test_continuous_events_are_bounded_by_max_wait(notifier):
    n = notifier(debounce=0.2, max_wait=0.4)
    rec = _Recorder()
    n.start(rec)
    started = time.monotonic()
    while time.monotonic() - started < 1.3:          # 每 50 ms 一条，静默期永远等不到
        n.on_event(_event({"alice"}))
        time.sleep(0.05)
    burst = [at - started for owner, at in rec.calls]
    assert burst, "事件不断时最迟 max_wait 也要刷新"
    assert burst[0] < 0.9
    assert len(burst) >= 2


def test_min_gap_spaces_refreshes_of_the_same_owner(notifier):
    n = notifier(debounce=0.02, max_wait=0.05, min_gap=0.4)
    rec = _Recorder()
    n.start(rec)
    n.on_event(_event({"alice"}))
    assert _wait_until(lambda: len(rec.calls) == 1)
    n.on_event(_event({"alice"}))
    assert _wait_until(lambda: len(rec.calls) == 2)
    assert rec.calls[1][1] - rec.calls[0][1] >= 0.35


def test_event_during_refresh_triggers_a_trailing_refresh_and_never_blocks_publisher(notifier):
    gate = threading.Event()
    n = notifier()
    rec = _Recorder(gate=gate)
    n.start(rec)
    n.on_event(_event({"alice"}))
    assert rec.entered.wait(2.0)
    began = time.monotonic()
    n.on_event(_event({"alice"}, funds_changed={"alice"}))   # 刷新正卡着:回调仍立即返回
    assert time.monotonic() - began < 0.2
    assert n.stats()["pending"] == 1 and n.stats()["active"] is True
    gate.set()
    assert _wait_until(lambda: len(rec.calls) == 2), "刷新期间到达的写入要在本次之后再刷一次"
    assert rec.owners() == ["alice", "alice"]


def test_funds_changed_owners_are_invalidated_before_refresh(notifier, monkeypatch):
    """资金被结算改写的账户:写路由同款两项失效在刷新之前完成;只改官净的账户不失效。"""
    monkeypatch.setattr(cache_state, "READ_CACHE", {"alice:funds": {"ts": time.time(), "data": "旧持仓"},
                                                    "bob:funds": {"ts": time.time(), "data": "旧持仓"}})
    monkeypatch.setattr(cache_state, "_INVALIDATION_VERSIONS", {})
    monkeypatch.setattr(cache_state, "MONITOR_RESULT_CACHE", {"alice": {"data": {}, "ts": 0},
                                                              "bob": {"data": {}, "ts": 0}})
    monkeypatch.setattr(snapshot_service, "_LAST_SNAP_DATE", {"alice": ("2026-12-18", ()), "bob": ("2026-12-18", ())})
    before = {owner: cache_state.cache_generation("funds", owner) for owner in ("alice", "bob")}
    seen = {}

    def refresh(owner):
        seen[owner] = {
            "funds_cached": f"{owner}:funds" in cache_state.READ_CACHE,
            "generation_bumped": cache_state.cache_generation("funds", owner) != before[owner],
            "monitor_slot": owner in cache_state.MONITOR_RESULT_CACHE,
            "snap_mark": owner in snapshot_service._LAST_SNAP_DATE,
        }
        return True

    n = notifier(invalidate=None)                      # 用真实的 invalidate_after_funds_write
    n.start(refresh)
    n.on_event(_event({"alice", "bob"}, funds_changed={"alice"}, kinds=("actual", "ledger", "settle")))
    # 失效在回调内同步完成(不等刷新):回调返回时 /api/funds 的旧持仓已清
    assert "alice:funds" not in cache_state.READ_CACHE
    assert _wait_until(lambda: len(seen) == 2)
    assert seen["alice"] == {"funds_cached": False, "generation_bumped": True,
                             "monitor_slot": False, "snap_mark": False}
    assert seen["bob"] == {"funds_cached": True, "generation_bumped": False,
                           "monitor_slot": True, "snap_mark": True}
    assert n.stats()["invalidations"] == 1


def test_invalidation_failure_is_counted_and_refresh_still_runs(notifier):
    def boom(_owner):
        raise RuntimeError("模拟失效失败")

    n = notifier(invalidate=boom)
    rec = _Recorder()
    n.start(rec)
    n.on_event(_event({"alice"}, funds_changed={"alice"}))
    assert _wait_until(lambda: rec.owners() == ["alice"])
    assert n.stats()["invalidation_errors"] == 1


def test_refresh_failure_is_isolated_and_counted(notifier, caplog):
    n = notifier()
    rec = _Recorder(fail={"alice"})
    n.start(rec)
    with caplog.at_level(logging.WARNING, logger=official_notify.logger.name):
        n.on_event(_event({"alice", "bob"}))
        assert _wait_until(lambda: n.stats().get("refreshes") == 1 and n.stats().get("refresh_errors") == 1)
    assert sorted(rec.owners()) == ["alice", "bob"]
    assert any("官净写后刷新失败" in r.getMessage() for r in caplog.records)
    n.on_event(_event({"bob"}))                         # 线程没死，后续照常刷新
    assert _wait_until(lambda: n.stats().get("refreshes") == 2)


def test_unknown_and_invalid_owners_are_skipped(notifier):
    n = notifier()
    rec = _Recorder(unknown={"ghost"})
    n.start(rec)
    n.on_event(_event({"ghost", "../etc", ""}, funds_changed={"../etc"}))
    n.on_event(OfficialWritten(owners="alice", codes=frozenset(), kinds=frozenset({"actual"}),
                               funds_changed=None))   # 单个字符串按一个账户;None 按空
    n.on_event(OfficialWritten(owners=None, codes=frozenset(), kinds=frozenset(), funds_changed=123))
    assert _wait_until(lambda: n.stats().get("skipped_unknown") == 1 and n.stats().get("refreshes") == 1)
    assert sorted(rec.owners()) == ["alice", "ghost"]
    assert n.stats()["invalid_owners"] == 2
    assert n.stats().get("invalidations", 0) == 0


def test_not_started_and_stopped_notifier_ignore_events(notifier):
    n = notifier(debounce=5.0)
    rec = _Recorder()
    n.on_event(_event({"alice"}))                       # 未启动:空操作
    assert n.stats()["ignored"] == 1 and n.stats()["pending"] == 0
    n.start(rec)
    n.on_event(_event({"alice"}))                       # 静默期 5 s:还没刷新就停
    assert n.stats()["pending"] == 1
    thread = n._thread
    n.stop(timeout=2.0)
    assert not n.is_running()
    assert n._thread is None and not thread.is_alive()
    n.on_event(_event({"alice"}))
    stats = n.stats()
    assert stats["dropped_on_stop"] == 1
    assert stats["ignored"] == 2
    assert stats["pending"] == 0
    assert rec.calls == []


def test_stop_join_timeout_keeps_thread_and_refuses_restart(notifier, caplog):
    gate = threading.Event()
    n = notifier()
    rec = _Recorder(gate=gate)
    n.start(rec)
    n.on_event(_event({"alice"}))
    assert rec.entered.wait(2.0)
    with caplog.at_level(logging.WARNING, logger=official_notify.logger.name):
        n.stop(timeout=0.05)
    assert any("拒绝重启" in r.getMessage() for r in caplog.records)
    assert n.start(rec) is False, "上一代线程还在刷新时不得再起第二条"
    gate.set()
    assert _wait_until(lambda: not n._thread.is_alive())
    n.stop(timeout=1.0)
    assert n._thread is None
    assert n.start(rec) is True
    assert n.is_running()


# ── 模块级开关 ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("mode, role", [("0", None), ("shadow", None), ("bogus", None), ("1", "builder")])
def test_module_start_is_noop_unless_write_mode_in_main_process(monkeypatch, mode, role):
    monkeypatch.setenv(official_mode.MODE_ENV, mode)
    if role is None:
        monkeypatch.delenv(official_mode.BUILD_ROLE_ENV, raising=False)
    else:
        monkeypatch.setenv(official_mode.BUILD_ROLE_ENV, role)
    fresh = official_notify.OfficialNotifier()
    monkeypatch.setattr(official_notify, "NOTIFIER", fresh)
    subscribers = official_events.stats()["subscribers"]
    assert official_notify.enabled() is False
    assert official_notify.start(_Recorder()) is False
    assert fresh._thread is None and not fresh.is_running()
    assert official_events.stats()["subscribers"] == subscribers
    official_events.publish(_event({"alice"}))
    assert fresh.stats()["pending"] == 0
    official_notify.stop()                              # 未启动时停止也无副作用
    assert official_events.stats()["subscribers"] == subscribers


def test_module_start_subscribes_and_publish_reaches_refresh(monkeypatch):
    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.delenv(official_mode.BUILD_ROLE_ENV, raising=False)
    fresh = official_notify.OfficialNotifier(debounce=0.05, min_gap=0.0, invalidate=lambda _o: None)
    monkeypatch.setattr(official_notify, "NOTIFIER", fresh)
    rec = _Recorder()
    try:
        assert official_notify.start(rec) is True
        assert fresh.on_event in official_events._subscribers
        official_events.publish(_event({"alice"}))
        assert _wait_until(lambda: rec.owners() == ["alice"])
    finally:
        official_notify.stop(timeout=2.0)
    assert fresh.on_event not in official_events._subscribers
    assert not fresh.is_running()
    official_events.publish(_event({"alice"}))
    assert rec.owners() == ["alice"]


# ── refresh_owner(单账户版 /internal/refresh)─────────────────────────────────
@pytest.fixture
def owner_routes(monkeypatch):
    stores = [FakeStore(username="alice"), FakeStore(username="bob")]
    calls = {"monitor": [], "prebuild": [], "evidence": []}
    monitor = {"cached": False, "server_elapsed_ms": 1.0, "results": []}

    def get_monitor(store=None):
        calls["monitor"].append(store.username)
        return monitor

    monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: list(stores))
    monkeypatch.setattr(ops_routes, "filter_writable_owner_stores",
                        lambda items: [s for s in items if s.username == "alice"])
    monkeypatch.setattr(ops_routes, "get_monitor_result", get_monitor)
    monkeypatch.setattr(ops_routes, "_role_for_user", lambda _username: "admin")
    monkeypatch.setattr(ops_routes, "_prebuild_dashboard",
                        lambda store, data, role: calls["prebuild"].append((store.username, data is monitor, role)) or True)
    monkeypatch.setattr(ops_routes, "_capture_display_evidence",
                        lambda store, data: calls["evidence"].append(store.username))
    return calls


def test_refresh_owner_runs_monitor_then_prebuild_for_writable_owner(owner_routes):
    assert ops_routes.refresh_owner("alice") is True
    assert owner_routes == {"monitor": ["alice"], "prebuild": [("alice", True, "admin")], "evidence": []}


def test_refresh_owner_skips_prebuild_for_non_writable_owner(owner_routes):
    assert ops_routes.refresh_owner("bob") is True
    assert owner_routes == {"monitor": ["bob"], "prebuild": [], "evidence": []}


def test_refresh_owner_unknown_account_is_skipped(owner_routes):
    assert ops_routes.refresh_owner("ghost") is False
    assert owner_routes == {"monitor": [], "prebuild": [], "evidence": []}


def test_refresh_owner_prebuild_failure_falls_back_to_evidence(owner_routes, monkeypatch):
    def stale(*_args):
        raise page_refresh.StaleBuild("构建期间官净又变")

    monkeypatch.setattr(ops_routes, "_prebuild_dashboard", stale)
    assert ops_routes.refresh_owner("alice") is True
    assert owner_routes["evidence"] == ["alice"]


def test_notify_prebuild_from_older_facts_cannot_overwrite_cron_prebuild(monkeypatch, caplog):
    """P1-5:官净写后刷新按 1.10 算好首页、核对完盘上身份后，定时刷新已按更正后的 1.11 预建并发布。
    写后刷新随后换值必须被拒(账户发布锁内快照已变、重核身份不符),首页停在 1.11,不回退。真实 PageRefresh。"""
    pages = page_refresh.PageRefresh()
    pages.start()
    monkeypatch.setattr(page_refresh, "PAGES", pages)
    store = FakeStore(username="alice")
    disk = {"nav": "1.10"}
    hooks = []

    def facts(nav):
        return {"day": "2026-12-18", "account": "alice", "money_basis": f"nav-{nav}"}

    def identity(_store, **_kwargs):
        current = facts(disk["nav"])
        if hooks:
            hooks.pop()()
        return current

    def build_page(_store, callback):
        payload = callback({})
        return page_refresh.BuiltPage(payload, None, facts=facts(payload["nav"]), built_at=time.monotonic())

    monkeypatch.setattr(page_refresh, "source_token", lambda _store: ("2026-12-18", "funds", 1))
    monkeypatch.setattr(page_refresh, "_dashboard_disk_identity", identity)
    monkeypatch.setattr(page_refresh, "_save_dashboard_snapshot", lambda *_a, **_k: True)
    monkeypatch.setattr(page_refresh, "build_dashboard_page", build_page)
    monkeypatch.setattr(ops_routes, "get_dashboard_payload", lambda **kwargs: {"nav": kwargs["_monitor_data"]["nav"]})
    monkeypatch.setattr(ops_routes, "_role_for_user", lambda _username: "user")
    monkeypatch.setattr(ops_routes, "filter_writable_owner_stores", lambda items: list(items))
    evidence = []
    monkeypatch.setattr(ops_routes, "_capture_display_evidence", lambda s, data: evidence.append(s.username))
    key = ("dashboard", ("alice", str(store.root)), ("nonadmin",))
    cron = []

    def cron_publishes_correction():
        disk["nav"] = "1.11"
        data = {"nav": "1.11", "quote_snapshot": {"source": "stream", "seq": 8},
                "_cycle_inputs": {"fx_as_of": 4.0, "gold_as_of": 9.0}}
        cron.append(ops_routes._prebuild_dashboard(store, data, "user"))

    hooks.append(cron_publishes_correction)
    try:
        with caplog.at_level(logging.INFO, logger=ops_routes.__name__):
            ops_routes._prebuild_owner_page(store, {"nav": "1.10"}, ops_routes._NOTIFY_LABEL)
        assert cron == [True]
        assert pages._entries[key].value.payload == {"nav": "1.11"}
        assert pages._entries[key].value.market_version == (8, 4.0, 9.0)
        assert any("首页预建未发布" in r.getMessage() for r in caplog.records)
        assert evidence == []                                   # 被拒不是失败:不退回展示证据采集
    finally:
        pages.stop()


def test_refresh_owner_monitor_failure_propagates(owner_routes, monkeypatch):
    def boom(store=None):
        raise RuntimeError("monitor 失败")

    monkeypatch.setattr(ops_routes, "get_monitor_result", boom)
    with pytest.raises(RuntimeError):
        ops_routes.refresh_owner("alice")
    assert owner_routes["prebuild"] == []


# ── lifespan 接线 ─────────────────────────────────────────────────────────────
def _patch_lifespan(monkeypatch, calls, *, on_stream_start=None, on_stream_stop=None):
    from web import main

    monkeypatch.setattr(main, "_ensure_storage_layouts", lambda: None)
    monkeypatch.setattr(main, "ensure_multi_user_layout", lambda: None)

    def record(name, result=None, hook=None):
        def fn(*_args, **_kwargs):
            calls.append(name)
            if hook is not None:
                hook()
            return result
        return fn

    for module, label, started in ((quote_stream, "quote_stream", False), (page_refresh, "page_refresh", False),
                                   (dashboard_state, "dashboard_state", False),
                                   (build_process, "build_process", False),
                                   (earnings_service, "earnings_service", False),
                                   (storage_maintenance, "storage_maintenance", False)):
        monkeypatch.setattr(module, "start", record(f"{label}.start", started))
        monkeypatch.setattr(module, "stop", record(f"{label}.stop"))
    monkeypatch.setattr(official_stream, "start", record("official_stream.start", True, on_stream_start))
    monkeypatch.setattr(official_stream, "stop", record("official_stream.stop", None, on_stream_stop))
    monkeypatch.setattr(official_stream, "rps_limit", lambda: 2.0)
    real_start, real_stop = official_notify.start, official_notify.stop

    def notify_start(refresh):
        calls.append("official_notify.start")
        return real_start(refresh)

    def notify_stop(*args, **kwargs):
        calls.append("official_notify.stop")
        return real_stop(*args, **kwargs)

    monkeypatch.setattr(official_notify, "start", notify_start)
    monkeypatch.setattr(official_notify, "stop", notify_stop)
    return main.app


def test_lifespan_write_mode_subscribes_first_and_stops_stream_before_pages(monkeypatch, caplog):
    from fastapi.testclient import TestClient

    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.delenv(official_mode.BUILD_ROLE_ENV, raising=False)
    fresh = official_notify.OfficialNotifier()
    monkeypatch.setattr(official_notify, "NOTIFIER", fresh)
    calls, checks = [], {}

    def on_stream_start():
        checks["subscribed_at_start"] = fresh.on_event in official_events._subscribers
        checks["running_at_start"] = fresh.is_running()

    def on_stream_stop():
        checks["pages_up_at_stream_stop"] = not ({"dashboard_state.stop", "page_refresh.stop",
                                                  "build_process.stop"} & set(calls))
        checks["subscribed_at_stream_stop"] = fresh.on_event in official_events._subscribers

    app = _patch_lifespan(monkeypatch, calls, on_stream_start=on_stream_start, on_stream_stop=on_stream_stop)
    with caplog.at_level(logging.INFO, logger="web.main"):
        with TestClient(app):
            assert fresh._refresh is ops_routes.refresh_owner
    assert checks == {"subscribed_at_start": True, "running_at_start": True,
                      "pages_up_at_stream_stop": True, "subscribed_at_stream_stop": True}
    order = {name: calls.index(name) for name in calls}
    assert order["official_notify.start"] < order["official_stream.start"]
    assert (order["official_stream.stop"] < order["official_notify.stop"] < order["build_process.stop"]
            < order["dashboard_state.stop"] < order["page_refresh.stop"] < order["quote_stream.stop"])
    assert fresh.on_event not in official_events._subscribers
    assert not fresh.is_running() and fresh._thread is None
    messages = [r.getMessage() for r in caplog.records]
    assert any("官净流写权已启动" in m for m in messages)
    assert not any("官净流影子已启动" in m for m in messages)


def test_lifespan_shadow_mode_keeps_notifier_off(monkeypatch, caplog):
    from fastapi.testclient import TestClient

    monkeypatch.setenv(official_mode.MODE_ENV, "shadow")
    monkeypatch.delenv(official_mode.BUILD_ROLE_ENV, raising=False)
    fresh = official_notify.OfficialNotifier()
    monkeypatch.setattr(official_notify, "NOTIFIER", fresh)
    calls = []
    app = _patch_lifespan(monkeypatch, calls)
    subscribers = official_events.stats()["subscribers"]
    with caplog.at_level(logging.INFO, logger="web.main"):
        with TestClient(app):
            assert fresh._thread is None
            assert official_events.stats()["subscribers"] == subscribers
    messages = [r.getMessage() for r in caplog.records]
    assert any("官净流影子已启动" in m for m in messages)
    assert not any("官净流写权已启动" in m for m in messages)
    assert calls.index("official_stream.stop") < calls.index("dashboard_state.stop")


def test_lifespan_write_mode_unavailable_reports_and_keeps_other_services(monkeypatch, caplog):
    """P1-1(web):写权模式下官净流起不来(待办读不出 / 登记写者失败)→ 其余服务照常启动，但启动日志明确 ERROR
    「官净、入账账本、到期结算与误差配对不会更新」,/readyz 的 official_stream 检查项报 warning(HTTP 仍 200)。"""
    from fastapi.testclient import TestClient

    from web.services import official_status

    monkeypatch.setenv(official_mode.MODE_ENV, "1")
    monkeypatch.delenv(official_mode.BUILD_ROLE_ENV, raising=False)
    fresh = official_notify.OfficialNotifier()
    monkeypatch.setattr(official_notify, "NOTIFIER", fresh)
    calls = []
    app = _patch_lifespan(monkeypatch, calls)

    def failed_start():
        calls.append("official_stream.start")
        return False

    monkeypatch.setattr(official_stream, "start", failed_start)
    monkeypatch.setattr(official_stream, "stats", lambda: {
        "running": False, "mode": "1", "unavailable": "journal_unreadable: /fictional/path/official_write_journal.json"})
    with caplog.at_level(logging.INFO):
        with TestClient(app):
            check = official_status.readiness_check()
            started = list(calls)
    assert {"page_refresh.start", "dashboard_state.start", "build_process.start", "earnings_service.start",
            "storage_maintenance.start"} <= set(started)
    assert check["status"] == "warning" and check["takeover"] == "unavailable"
    assert check["cause"] == "journal_unreadable" and "/fictional" not in str(check)
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("官净流写权接管不可用" in m and "不会更新官方净值、入账账本、到期结算与误差配对" in m for m in errors)
    messages = [r.getMessage() for r in caplog.records]
    assert not any("官净流写权已启动" in m for m in messages)
    assert official_status.readiness_check()["takeover"] == "unknown"    # 关停后启动记录清掉


# ── 依赖方向 ──────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("module", [official_events, official_mode])
def test_core_event_modules_do_not_import_web(module):
    tree = ast.parse(inspect.getsource(module))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    assert not any(n == "web" or n.startswith("web.") for n in names)


def test_notifier_module_does_not_import_routes():
    """web 服务层不反向依赖路由:单账户刷新函数由 web.main 注入。"""
    tree = ast.parse(inspect.getsource(official_notify))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.add(node.module or "")
    assert not any(n.startswith("web.routes") or n == "web.main" for n in names)

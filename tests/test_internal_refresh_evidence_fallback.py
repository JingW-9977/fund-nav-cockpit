"""内部刷新首页预建失败后的展示证据兜底契约。"""

import logging
from types import SimpleNamespace

import pytest

from tests.store_helpers import FakeStore
from web import cache_only
from web.routes import ops_routes
from web.services import page_refresh


class _Request:
    client = SimpleNamespace(host="127.0.0.1")


def _prepare(monkeypatch, *, writable=True):
    store = FakeStore(username="owner")
    monitor = {"cached": False, "server_elapsed_ms": 1.5, "results": []}
    monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: [store])
    monkeypatch.setattr(
        ops_routes,
        "filter_writable_owner_stores",
        lambda stores: stores if writable else [],
    )
    monkeypatch.setattr(ops_routes, "get_monitor_result", lambda store=None: monitor)
    monkeypatch.setattr(ops_routes, "_role_for_user", lambda _username: "user")
    return store, monitor


@pytest.mark.parametrize(
    "failure",
    [page_refresh.StaleBuild("monitor 输入已变化"), RuntimeError("预建失败")],
)
def test_any_prebuild_failure_collects_evidence_under_cache_only(monkeypatch, failure):
    store, monitor = _prepare(monkeypatch)
    captures = []
    monkeypatch.setattr(
        ops_routes,
        "_prebuild_dashboard",
        lambda *_args: (_ for _ in ()).throw(failure),
    )

    def valuation(**kwargs):
        assert cache_only.enabled()
        captures.append(kwargs)

    monkeypatch.setattr(ops_routes, "get_valuation_payload", valuation)

    response = ops_routes.internal_refresh(_Request())

    assert response["refreshed"] == 1
    assert response["failed"] == 0
    assert captures == [{"store": store, "_monitor_data": monitor}]


@pytest.mark.parametrize(
    ("failure", "level", "text", "traceback"),
    [
        # v1.12.18:其他账户页面刚改写共有基金缓存分片时的 StaleBuild 是预期路径,不进 ERROR
        (page_refresh.StaleBuild("monitor 输入已变化"), logging.INFO, "首页预建遇共享缓存更新", False),
        (RuntimeError("预建失败"), logging.ERROR, "首页预建失败", True),
    ],
)
def test_prebuild_failure_log_level(monkeypatch, caplog, failure, level, text, traceback):
    _prepare(monkeypatch)
    monkeypatch.setattr(
        ops_routes,
        "_prebuild_dashboard",
        lambda *_args: (_ for _ in ()).throw(failure),
    )
    monkeypatch.setattr(ops_routes, "get_valuation_payload", lambda **_kwargs: None)

    with caplog.at_level(logging.INFO, logger=ops_routes.logger.name):
        response = ops_routes.internal_refresh(_Request())

    assert response["refreshed"] == 1
    matched = [record for record in caplog.records if text in record.getMessage()]
    assert len(matched) == 1
    assert matched[0].levelno == level
    assert (matched[0].exc_info is not None) is traceback
    if level == logging.INFO:
        assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


def test_evidence_failure_does_not_change_monitor_success(monkeypatch):
    _store, _monitor = _prepare(monkeypatch)
    monkeypatch.setattr(
        ops_routes,
        "_prebuild_dashboard",
        lambda *_args: (_ for _ in ()).throw(page_refresh.StaleBuild("stale")),
    )
    monkeypatch.setattr(
        ops_routes,
        "get_valuation_payload",
        lambda **_kwargs: (_ for _ in ()).throw(cache_only.CacheOnlyMiss("仍缺缓存")),
    )

    response = ops_routes.internal_refresh(_Request())

    assert response["status"] == "ok"
    assert response["refreshed"] == 1
    assert response["failed"] == 0


@pytest.mark.parametrize("published", [True, False])
def test_completed_prebuild_does_not_collect_evidence_twice(monkeypatch, published):
    _store, _monitor = _prepare(monkeypatch)
    monkeypatch.setattr(ops_routes, "_prebuild_dashboard", lambda *_args: published)
    monkeypatch.setattr(
        ops_routes,
        "get_valuation_payload",
        lambda **_kwargs: pytest.fail("成功预建后不应再跑兜底投影"),
    )

    response = ops_routes.internal_refresh(_Request())

    assert response["refreshed"] == 1


def test_read_only_owner_is_excluded_from_evidence_collection(monkeypatch):
    _store, _monitor = _prepare(monkeypatch, writable=False)
    monkeypatch.setattr(
        ops_routes,
        "_prebuild_dashboard",
        lambda *_args: pytest.fail("read_only owner 不应预建首页证据"),
    )
    monkeypatch.setattr(
        ops_routes,
        "get_valuation_payload",
        lambda **_kwargs: pytest.fail("read_only owner 不应采集展示证据"),
    )

    response = ops_routes.internal_refresh(_Request())

    assert response["refreshed"] == 1
    assert response["failed"] == 0


@pytest.mark.parametrize(
    "role_result",
    ["read_only", RuntimeError("认证不可用")],
)
def test_role_recheck_failure_never_falls_back_to_evidence(monkeypatch, role_result):
    _store, _monitor = _prepare(monkeypatch)

    def role(_username):
        if isinstance(role_result, Exception):
            raise role_result
        return role_result

    monkeypatch.setattr(ops_routes, "_role_for_user", role)
    monkeypatch.setattr(
        ops_routes,
        "_prebuild_dashboard",
        lambda *_args: pytest.fail("权限复核失败后不应预建首页证据"),
    )
    monkeypatch.setattr(
        ops_routes,
        "get_valuation_payload",
        lambda **_kwargs: pytest.fail("权限复核失败后不应采集展示证据"),
    )

    response = ops_routes.internal_refresh(_Request())

    assert response["refreshed"] == 1
    assert response["failed"] == 0


def test_owner_scope_change_during_refresh_fails_closed(monkeypatch):
    store = FakeStore(username="owner")
    monitor = {"cached": False, "server_elapsed_ms": 1.5, "results": []}
    scope_calls = {"count": 0}

    def owner_scope(stores):
        scope_calls["count"] += 1
        if scope_calls["count"] == 1:
            return stores
        raise ops_routes.SystemFundScopeError("认证范围已变化")

    monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: [store])
    monkeypatch.setattr(ops_routes, "filter_writable_owner_stores", owner_scope)
    monkeypatch.setattr(ops_routes, "get_monitor_result", lambda store=None: monitor)
    monkeypatch.setattr(ops_routes, "_role_for_user", lambda _username: "user")
    monkeypatch.setattr(
        ops_routes,
        "_prebuild_dashboard",
        lambda *_args: pytest.fail("owner 范围变化后不应预建首页证据"),
    )
    monkeypatch.setattr(
        ops_routes,
        "get_valuation_payload",
        lambda **_kwargs: pytest.fail("owner 范围变化后不应采集展示证据"),
    )

    response = ops_routes.internal_refresh(_Request())

    assert scope_calls["count"] == 2
    assert response["refreshed"] == 1
    assert response["failed"] == 0

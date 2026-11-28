"""定时刷新复用 monitor 预建首页快照的契约测试。"""

from types import SimpleNamespace

import pytest

from tests.store_helpers import FakeStore
from web import cache_only
from web.routes import ops_routes
from web.services import page_refresh


class _Request:
    client = SimpleNamespace(host="127.0.0.1")


@pytest.mark.parametrize(
    ("role", "variant"),
    (("admin", "admin"), ("user", "nonadmin")),
)
def test_prebuild_reuses_monitor_under_cache_only_and_publishes_role_variant(
        monkeypatch, role, variant):
    store = FakeStore(username=role)
    monitor = {"results": [{"code": "000001"}], "quote_snapshot": {"source": "test"}}
    source = ("source", role)
    captured = {}

    monkeypatch.setattr(page_refresh, "source_token", lambda actual: source)

    def dashboard(**kwargs):
        assert cache_only.enabled()
        captured["dashboard"] = kwargs
        kwargs["_quote_meta"].update(monitor["quote_snapshot"])
        return {"valuation": {}, "portfolio": {}}

    built = SimpleNamespace(payload={"ok": True}, facts={"identity": role})

    def build_page(actual, callback):
        assert actual is store
        captured["payload"] = callback({})
        return built

    def publish(actual, value, **kwargs):
        captured["publish"] = (actual, value, kwargs)
        return True

    monkeypatch.setattr(ops_routes, "get_dashboard_payload", dashboard)
    monkeypatch.setattr(page_refresh, "build_dashboard_page", build_page)
    monkeypatch.setattr(page_refresh.PAGES, "publish_dashboard", publish)

    assert ops_routes._prebuild_dashboard(store, monitor, role) is True
    assert captured["dashboard"]["store"] is store
    assert captured["dashboard"]["_monitor_data"] is monitor
    assert captured["dashboard"]["viewer_role"] == role
    assert captured["publish"] == (
        store,
        built,
        {"source": source, "variant": variant},
    )


def test_internal_refresh_cache_only_miss_keeps_valuation_evidence(monkeypatch):
    store = FakeStore(username="admin")
    monitor = {"cached": False, "server_elapsed_ms": 2.5, "results": []}
    evidence = []
    monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: [store])
    monkeypatch.setattr(ops_routes, "filter_writable_owner_stores", lambda stores: stores)
    monkeypatch.setattr(ops_routes, "get_monitor_result", lambda store=None: monitor)
    monkeypatch.setattr(ops_routes, "_role_for_user", lambda _username: "admin")
    monkeypatch.setattr(
        ops_routes,
        "_prebuild_dashboard",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            cache_only.CacheOnlyMiss("官净缓存未命中")
        ),
    )
    monkeypatch.setattr(
        ops_routes,
        "get_valuation_payload",
        lambda **kwargs: evidence.append(kwargs),
    )

    response = ops_routes.internal_refresh(_Request())

    assert response["status"] == "ok"
    assert response["refreshed"] == 1
    assert evidence == [{"store": store, "_monitor_data": monitor}]


def test_internal_refresh_prebuilds_each_writable_owner_serially(monkeypatch):
    stores = [FakeStore(username="admin"), FakeStore(username="user")]
    events = []

    def monitor(store=None):
        events.append(("monitor", store.username))
        return {"cached": False, "server_elapsed_ms": 1.0, "owner": store.username}

    def prebuild(store, monitor_data, role):
        events.append(("prebuild", store.username, monitor_data["owner"], role))
        return True

    monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: stores)
    monkeypatch.setattr(ops_routes, "filter_writable_owner_stores", lambda items: items)
    monkeypatch.setattr(ops_routes, "get_monitor_result", monitor)
    monkeypatch.setattr(
        ops_routes,
        "_role_for_user",
        lambda username: "admin" if username == "admin" else "user",
    )
    monkeypatch.setattr(ops_routes, "_prebuild_dashboard", prebuild)

    response = ops_routes.internal_refresh(_Request())

    assert response == {
        "status": "ok",
        "users": 2,
        "refreshed": 2,
        "failed": 0,
        "cached": 0,
        "server_elapsed_ms": 2.0,
    }
    assert events == [
        ("monitor", "admin"),
        ("prebuild", "admin", "admin", "admin"),
        ("monitor", "user"),
        ("prebuild", "user", "user", "user"),
    ]


def test_prebuild_rejection_does_not_turn_completed_monitor_into_failure(monkeypatch):
    store = FakeStore(username="admin")
    monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: [store])
    monkeypatch.setattr(ops_routes, "filter_writable_owner_stores", lambda stores: stores)
    monkeypatch.setattr(
        ops_routes,
        "get_monitor_result",
        lambda store=None: {"cached": True, "server_elapsed_ms": 0.2},
    )
    monkeypatch.setattr(ops_routes, "_role_for_user", lambda _username: "admin")
    monkeypatch.setattr(ops_routes, "_prebuild_dashboard", lambda *_args: False)

    response = ops_routes.internal_refresh(_Request())

    assert response["refreshed"] == 1
    assert response["failed"] == 0
    assert response["cached"] == 1

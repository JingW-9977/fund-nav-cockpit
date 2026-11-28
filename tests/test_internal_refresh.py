"""v1.8.18 /internal/refresh(localhost-only 定时刷新触发器)契约测试。

守门语义:仅 TCP 对端为回环(127.0.0.1 / ::1)的请求可触发 get_monitor_result;
其余一律 403 且不触发刷新。响应只含 status/cached/server_elapsed_ms,
绝不透出 results/fund_list 等业务数据(cron 无鉴权路径,泄露面必须为零)。
"""
import json

from fastapi.testclient import TestClient
import pytest

import web.routes.ops_routes as ops_routes
from tests.store_helpers import FakeStore
from core.valuation import display_evidence
from web.main import app
from web.services import system_fund_scope


def _client(host: str) -> TestClient:
    return TestClient(app, client=(host, 40000))


class TestInternalRefreshGate:
    @pytest.fixture(autouse=True)
    def _one_user_layout(self, monkeypatch):
        """本文件只测守门契约:固定一个内存用户 store,不受工作区 data/users 运行时目录影响。
        T57 起没有 legacy 单全局分支,stub 的 get_monitor_result 一律带 store 参数。"""
        monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: [FakeStore()])

    def test_non_loopback_403_and_not_triggered(self, monkeypatch):
        calls = []
        monkeypatch.setattr(ops_routes, "get_monitor_result", lambda *a, **k: calls.append(1))
        r = _client("203.0.113.9").get("/internal/refresh")
        assert r.status_code == 403
        assert calls == []

    def test_default_testclient_host_is_denied(self, monkeypatch):
        """TestClient 默认对端 host 是 'testclient'(非回环)→ 同样拒绝。"""
        calls = []
        monkeypatch.setattr(ops_routes, "get_monitor_result", lambda *a, **k: calls.append(1))
        r = TestClient(app).get("/internal/refresh")
        assert r.status_code == 403
        assert calls == []

    def test_loopback_ipv4_triggers_refresh(self, monkeypatch):
        monkeypatch.setattr(ops_routes, "get_monitor_result", lambda store=None: {
            "cached": False,
            "server_elapsed_ms": 12.3,
            "results": [{"code": "000001", "name": "不该出现"}],
            "fund_list": [{"code": "000001"}],
        })
        r = _client("127.0.0.1").get("/internal/refresh")
        assert r.status_code == 200
        # 响应白名单字段,业务数据零透出
        assert r.json() == {"status": "ok", "users": 1, "refreshed": 1, "failed": 0, "cached": 0, "server_elapsed_ms": 12.3}

    def test_loopback_ipv6_allowed(self, monkeypatch):
        monkeypatch.setattr(ops_routes, "get_monitor_result",
                            lambda store=None: {"cached": True, "server_elapsed_ms": 0.1})
        r = _client("::1").get("/internal/refresh")
        assert r.status_code == 200
        assert r.json()["cached"] == 1

    def test_refresh_failure_maps_to_503(self, monkeypatch):
        def boom(store=None):
            raise RuntimeError("上游行情源挂了")

        monkeypatch.setattr(ops_routes, "get_monitor_result", boom)
        r = _client("127.0.0.1").get("/internal/refresh")
        assert r.status_code == 503
        assert r.json() == {"detail": "刷新失败"}

    def test_no_user_stores_returns_explicit_empty_state(self, monkeypatch):
        """Review R1 P1:T57 删了 legacy 全局入口后,空用户目录不得再无参调用业务服务(那会 TypeError → 503),
        直接回明确的空状态。"""
        calls = []
        monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: [])
        monkeypatch.setattr(ops_routes, "get_monitor_result", lambda *a, **k: calls.append(1))
        r = _client("127.0.0.1").get("/internal/refresh")
        assert r.status_code == 200
        assert r.json() == {"status": "ok", "users": 0, "refreshed": 0, "failed": 0, "cached": 0, "server_elapsed_ms": 0.0}
        assert calls == []

    def test_broken_auth_scope_refreshes_market_without_recording_evidence(self, monkeypatch):
        """认证范围不可证明时，行情刷新继续，但不得采集可能含只读账号的共享证据。"""
        stores = [FakeStore(username=name) for name in ("admin", "user", "viewer", "orphan")]
        monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: stores)
        monitor_calls = []
        evidence_calls = []
        monkeypatch.setattr(
            ops_routes, "filter_writable_owner_stores",
            lambda _stores: (_ for _ in ()).throw(
                ops_routes.SystemFundScopeError("认证表损坏")
            ),
        )
        monkeypatch.setattr(
            ops_routes, "get_monitor_result",
            lambda store=None: monitor_calls.append(store.username) or {
                "cached": False, "server_elapsed_ms": 2.0,
            },
        )
        monkeypatch.setattr(
            ops_routes, "get_valuation_payload",
            lambda **kwargs: evidence_calls.append(kwargs),
        )

        r = _client("127.0.0.1").get("/internal/refresh")

        assert r.status_code == 200
        assert r.json()["refreshed"] == 4
        assert monitor_calls == ["admin", "user", "viewer", "orphan"]
        assert evidence_calls == []

    def test_valid_auth_refreshes_and_records_only_writable_owners(self, monkeypatch):
        """行情刷新全目录；共享证据仅采有效 admin/user。"""
        stores = [FakeStore(username=name) for name in ("admin", "user", "viewer", "orphan")]
        monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: stores)
        monkeypatch.setattr(
            system_fund_scope, "load_auth_config",
            lambda *_: {"users": {
                "admin": {"role": "admin"},
                "user": {"role": "user"},
                "viewer": {"role": "read_only", "owner": "user"},
            }},
        )
        monitor_calls = []
        evidence_calls = []
        monkeypatch.setattr(
            ops_routes, "get_monitor_result",
            lambda store=None: monitor_calls.append(store.username) or {
                "cached": False, "server_elapsed_ms": 1.0,
            },
        )
        monkeypatch.setattr(
            ops_routes, "get_valuation_payload",
            lambda **kwargs: evidence_calls.append(kwargs["store"].username),
        )

        r = _client("127.0.0.1").get("/internal/refresh")

        assert r.status_code == 200
        assert r.json()["users"] == 4
        assert monitor_calls == ["admin", "user", "viewer", "orphan"]
        assert evidence_calls == ["admin", "user"]

    def test_evidence_lock_failure_does_not_fail_refresh(self, monkeypatch):
        """严格锁 RuntimeError 只标证据未持久化，不把成功行情刷新计为失败。"""
        store = FakeStore()
        monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: [store])
        monkeypatch.setattr(ops_routes, "filter_writable_owner_stores", lambda stores: stores)
        monkeypatch.setattr(
            ops_routes, "get_monitor_result",
            lambda store=None: {"results": [], "quote_snapshot": {},
                                "cached": False, "server_elapsed_ms": 1.0},
        )
        monkeypatch.setattr("web.services.api_service._cache_view", lambda: {})
        monkeypatch.setattr(
            "web.services.api_service.display_evidence.record_display_batch",
            lambda *_, **__: (_ for _ in ()).throw(RuntimeError("strict lock")),
        )

        r = _client("127.0.0.1").get("/internal/refresh")

        assert r.status_code == 200
        assert r.json()["refreshed"] == 1
        assert r.json()["failed"] == 0

    def test_unexpected_evidence_error_does_not_fail_completed_refresh(self, monkeypatch, caplog):
        """证据采集是附属任务：投影抛出预期外异常只记日志，已完成的行情刷新仍计成功。"""
        stores = [FakeStore(username="admin"), FakeStore(username="user")]
        monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: stores)
        monkeypatch.setattr(ops_routes, "filter_writable_owner_stores", lambda s: s)
        monkeypatch.setattr(
            ops_routes, "get_monitor_result",
            lambda store=None: {"cached": False, "server_elapsed_ms": 1.0},
        )

        def broken_projection(**kwargs):
            if kwargs["store"].username == "admin":
                raise KeyError("unexpected")
            return {}

        monkeypatch.setattr(ops_routes, "get_valuation_payload", broken_projection)

        with caplog.at_level("ERROR", logger=ops_routes.logger.name):
            r = _client("127.0.0.1").get("/internal/refresh")

        assert r.status_code == 200
        assert r.json()["refreshed"] == 2
        assert r.json()["failed"] == 0
        assert any("展示证据采集失败" in record.getMessage() for record in caplog.records)

    def test_nested_corrupt_ledger_does_not_fail_refresh(self, monkeypatch, tmp_path):
        """真实嵌套脏账本由 valuation 降级，不把正常 monitor 刷新误报失败。"""
        path = tmp_path / "display_evidence.json"
        path.write_text(json.dumps({
            "version": 1, "pending": {"A": []}, "history": {}, "diagnostics": {},
        }), encoding="utf-8")
        before = path.read_bytes()
        monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", path)
        store = FakeStore(
            funds=[{"code": "A", "name": "A", "shares": "100"}], root=tmp_path,
        )
        monkeypatch.setattr(ops_routes, "iter_user_stores", lambda: [store])
        monkeypatch.setattr(ops_routes, "filter_writable_owner_stores", lambda stores: stores)
        monitor = {
            "results": [{
                "code": "A", "name": "A", "effective_date": "20260928",
                "est_rate": 0.2, "est_source": "混合",
                "actual": {"date": "2026-09-27", "rate": 0.0},
            }],
            "quote_snapshot": {}, "cached": False, "server_elapsed_ms": 1.0,
        }
        monkeypatch.setattr(
            ops_routes, "get_monitor_result", lambda store=None: monitor,
        )
        monkeypatch.setattr("web.services.api_service._cache_view", lambda: {
            "A": {"pending_estimates": {"20260928": {"rate": 0.2}}},
        })
        real_get_valuation = ops_routes.get_valuation_payload
        evidence_statuses = []

        def capture_status(**kwargs):
            payload = real_get_valuation(**kwargs)
            evidence_statuses.append(payload["display_evidence_status"])
            return payload

        monkeypatch.setattr(ops_routes, "get_valuation_payload", capture_status)

        r = _client("127.0.0.1").get("/internal/refresh")

        assert r.status_code == 200
        assert r.json()["refreshed"] == 1
        assert r.json()["failed"] == 0
        assert evidence_statuses == [{
            "persisted": False, "reason": "evidence_write_failed",
        }]
        assert path.read_bytes() == before

    def test_xff_header_is_ignored_by_app_gate(self, monkeypatch):
        """守门只认 request.client(ASGI scope 对端),绝不自行 parse XFF 头。

        XFF → client 的重写发生在 uvicorn ProxyHeadersMiddleware 层(app 外),由
        --forwarded-allow-ips 127.0.0.1 + nginx 追加式 $proxy_add_x_forwarded_for 保证
        外部伪造链解析回真实 IP(uvicorn ≥0.30 从右往左取第一个不可信 IP);nginx 另有
        location /internal/ 404 兜底。本测锁死 app 层回归:带伪造 XFF 的非回环对端仍 403。
        """
        calls = []
        monkeypatch.setattr(ops_routes, "get_monitor_result", lambda *a, **k: calls.append(1))
        r = _client("203.0.113.9").get(
            "/internal/refresh", headers={"X-Forwarded-For": "127.0.0.1"})
        assert r.status_code == 403
        assert calls == []

    def test_non_get_methods_rejected_and_not_triggered(self, monkeypatch):
        calls = []
        monkeypatch.setattr(ops_routes, "get_monitor_result", lambda *a, **k: calls.append(1))
        c = _client("127.0.0.1")
        for method in ("post", "put", "delete", "patch"):
            r = getattr(c, method)("/internal/refresh")
            assert r.status_code == 405, method
        assert calls == []

    def test_head_rejected_405_and_not_triggered(self, monkeypatch):
        """FastAPI @router.get 不隐式挂 HEAD(有别于纯 starlette Route)→ HEAD 一律 405,
        连守门都到不了,更不会触发刷新。锁死这个「比预期更紧」的现状。"""
        calls = []
        monkeypatch.setattr(ops_routes, "get_monitor_result", lambda *a, **k: calls.append(1))
        assert _client("203.0.113.9").head("/internal/refresh").status_code == 405
        assert _client("127.0.0.1").head("/internal/refresh").status_code == 405
        assert calls == []

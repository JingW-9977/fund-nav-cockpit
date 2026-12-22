"""备份恢复在工作线程里执行：等资金文件锁期间其它请求照常响应，中途断开也只会恰好恢复一次。

`TestClient` 每个请求各开一个事件循环，看不出「一个请求堵住整站」；这里用同一个事件循环里的
`httpx.AsyncClient` 直连 ASGI 应用。
"""
import asyncio
import json
import threading

import httpx
import pytest

from core import config
from core.user_store import UserStore
from web import auth as auth_mod
from web.main import app
from web.routes import ops_routes
from web.services import ops_service

PW = "example-pass-1234"
OLD = {"code": "990701", "name": "原持仓", "shares": "100", "cost": "1", "total_cost": "100"}
NEW = {"code": "990702", "name": "备份持仓", "shares": "50", "cost": "2", "total_cost": "100"}
BACKUP = json.dumps({"_schema_version": "1.0", "funds": [NEW]}).encode()
WAIT = 10


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    sessions = tmp_path / ".fc_sessions"
    sessions.mkdir()
    monkeypatch.setattr(auth_mod, "AUTH_FILE", tmp_path / ".fc_auth.json")
    monkeypatch.setattr(auth_mod, "SESSION_DIR", sessions)
    (tmp_path / ".fc_auth.json").write_text(json.dumps({"users": {
        name: auth_mod._auth_entry(PW, role=auth_mod.ROLE_USER) for name in ("alice", "bob")}}), encoding="utf-8")
    for name in ("alice", "bob"):
        store = UserStore(name)
        store.ensure_dirs()
        store.funds_file.write_text(json.dumps({"_schema_version": "1.0", "funds": [OLD]}), encoding="utf-8")
    monkeypatch.setattr("web.fund_ops._fetch_ljjz_network", lambda need: {})
    from web import cache_state
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    audits = []
    monkeypatch.setattr(ops_routes, "audit", lambda user, action, details=None, request=None, ok=True:
                        audits.append((user, action, ok, details)))
    return audits


async def _login(client, user):
    r = await client.post("/api/login", json={"username": user, "password": PW},
                          headers={"origin": "http://testserver"})
    assert r.status_code == 200, r.text
    client.headers["X-FC-Account"] = user
    return {"x-csrf-token": client.cookies["fccsrf"], "origin": "http://testserver", "x-filename": "demo.json"}


def _client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver")


def _codes(user):
    return [f["code"] for f in json.loads(UserStore(user).funds_file.read_text(encoding="utf-8"))["funds"]]


class _HeldLock:
    """另一个线程占着资金锁(模拟结算 / 买卖正在写);到时自动放开，旧实现下用例失败而不是挂死。"""

    def __init__(self, user):
        self._held, self._release = threading.Event(), threading.Event()

        def hold():
            with UserStore(user).lock:
                self._held.set()
                self._release.wait(WAIT)

        self._thread = threading.Thread(target=hold, daemon=True)

    def __enter__(self):
        self._thread.start()
        assert self._held.wait(WAIT)
        return self

    def release(self):
        self._release.set()
        self._thread.join(WAIT)

    def __exit__(self, *exc):
        self.release()


@pytest.fixture
def restoring(monkeypatch):
    """恢复函数已经开始执行的信号与调用次数。"""
    started, calls = threading.Event(), []
    real = ops_routes.restore_from_uploaded_bytes

    def spy(filename, raw, store):
        calls.append(threading.get_ident())
        started.set()
        return real(filename, raw, store=store)

    monkeypatch.setattr(ops_routes, "restore_from_uploaded_bytes", spy)
    return started, calls


async def _until(event):
    assert await asyncio.wait_for(asyncio.to_thread(event.wait, WAIT), WAIT + 1)


def test_other_requests_are_served_while_restore_waits_for_funds_lock(env, restoring):
    started, calls = restoring

    async def scenario():
        async with _client() as alice, _client() as bob:
            headers = await _login(alice, "alice")
            await _login(bob, "bob")
            with _HeldLock("alice") as held:
                upload = asyncio.create_task(alice.post("/api/backup/upload", headers=headers, content=BACKUP))
                await _until(started)
                health = await asyncio.wait_for(bob.get("/healthz"), 3)
                funds = await asyncio.wait_for(bob.get("/api/funds"), 3)
                assert health.status_code == 200
                assert [f["code"] for f in funds.json()["funds"]] == [OLD["code"]]
                assert not upload.done() and _codes("alice") == [OLD["code"]]     # 还在等锁，一个字节都没写
                held.release()
                response = await asyncio.wait_for(upload, WAIT)
            assert response.status_code == 200 and response.json()["fund_count"] == 1
        assert calls != [threading.get_ident()]                                   # 不在事件循环线程里执行

    asyncio.run(scenario())
    assert _codes("alice") == [NEW["code"]] and _codes("bob") == [OLD["code"]]
    assert [(u, a, ok) for u, a, ok, _ in env] == [("alice", "backup_upload", True)]


def test_cancelled_request_still_restores_exactly_once_and_audits(env, restoring):
    started, calls = restoring

    async def scenario():
        async with _client() as alice:
            headers = await _login(alice, "alice")
            with _HeldLock("alice") as held:
                upload = asyncio.create_task(alice.post("/api/backup/upload", headers=headers, content=BACKUP))
                await _until(started)
                upload.cancel()
                await asyncio.sleep(0.05)
                held.release()
                await asyncio.gather(upload, return_exceptions=True)
            for _ in range(200):
                if env:
                    break
                await asyncio.sleep(0.02)

    asyncio.run(scenario())
    assert len(calls) == 1
    assert _codes("alice") == [NEW["code"]]
    assert json.loads(UserStore("alice").funds_file.with_name("funds.json.bak").read_text())["funds"] == [OLD]
    assert [ok for _u, _a, ok, _d in env] == [True]


def test_disconnect_during_upload_never_starts_restore(env, restoring):
    started, calls = restoring

    async def scenario():
        async with _client() as alice:
            headers = await _login(alice, "alice")
            cookies = "; ".join(f"{k}={v}" for k, v in alice.cookies.items())
            raw = [(k.lower().encode(), v.encode()) for k, v in {
                **headers, "x-fc-account": "alice", "cookie": cookies, "host": "testserver"}.items()]
            messages = iter([{"type": "http.request", "body": BACKUP[:20], "more_body": True},
                             {"type": "http.disconnect"}])

            async def receive():
                return next(messages, {"type": "http.disconnect"})

            async def send(_message):
                return None

            scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                     "scheme": "http", "path": "/api/backup/upload", "raw_path": b"/api/backup/upload",
                     "query_string": b"", "root_path": "", "headers": raw,
                     "client": ("127.0.0.1", 1), "server": ("testserver", 80)}
            try:
                await asyncio.wait_for(app(scope, receive, send), WAIT)
            except Exception:  # noqa: BLE001 — 断开以何种异常结束由框架决定，这里只关心没有写入
                pass

    asyncio.run(scenario())
    assert not started.is_set() and calls == []
    assert _codes("alice") == [OLD["code"]]


@pytest.mark.parametrize("case", ["invalid", "write_failure", "rollback_failure"])
def test_failures_keep_original_status_and_protection(env, monkeypatch, case):
    before = UserStore("alice").funds_file.read_bytes()
    body, status = BACKUP, 500
    if case == "invalid":
        body, status = b"{not json", 400
    else:
        # 写新持仓时失败一次 = 能回滚；一直失败 = 回滚也写不回去，须如实说明并留下救援快照。
        real, failures = ops_service._replace_with_retry, []

        def failing(src, dst):
            if dst.name == "funds.json" and (case == "rollback_failure" or not failures):
                failures.append(src)
                raise OSError("disk full")
            return real(src, dst)

        monkeypatch.setattr(ops_service, "_replace_with_retry", failing)

    async def scenario():
        async with _client() as alice:
            headers = await _login(alice, "alice")
            return await alice.post("/api/backup/upload", headers=headers, content=body)

    response = asyncio.run(scenario())
    assert response.status_code == status, response.text
    assert UserStore("alice").funds_file.read_bytes() == before
    assert [(a, ok) for _u, a, ok, _d in env] == [("backup_upload", False)]
    detail = response.json()["detail"]
    assert env[0][3]["error"] == detail
    if case == "write_failure":
        assert detail.endswith("已回滚到恢复前状态")
    if case == "rollback_failure":
        assert "回滚未完全成功" in detail and "已校验快照" in detail

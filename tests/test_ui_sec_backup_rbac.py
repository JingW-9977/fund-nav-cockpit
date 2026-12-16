"""v1.9.40 UI-SEC:备份 RBAC + IP 脱敏契约。

三块:
1. `web.ip_privacy.mask_ip` 的确定性投影(IPv4 / IPv6 / mapped / 非法 / 缺失);
2. `require_write_role` 依赖本身 + 它确实挂在两个备份端点上(防日后被摘掉);
3. 真 TestClient 端到端:read_only 拿不到备份 zip(GET / POST 都 403),
   user / admin 正常;CSV 导出维持只读可用;两个只读接口不回原始 IP。
"""
import json
import time

import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from core import config
from web import auth as auth_mod
from web.auth import require_write_role
from web.ip_privacy import UNKNOWN_LABEL, mask_ip
from web.main import app
from web.services.audit_log_service import read_audit_page


# ─── 1. mask_ip 投影 ────────────────────────────────────────────────────────

class TestMaskIp:
    @pytest.mark.parametrize("raw,expected", [
        ("203.0.113.9", "203.0.x.x"),
        ("8.8.8.8", "8.8.x.x"),
        ("  8.8.8.8  ", "8.8.x.x"),          # 两端空白容错
        ("192.168.31.244", "192.168.x.x"),
        # 回环/未指定不特殊照顾:纯机械投影,避免与「本机」徽标文案两义
        ("127.0.0.1", "127.0.x.x"),
        ("::1", "0:0:0:x"),
        ("::ffff:127.0.0.1", "127.0.x.x"),     # IPv4-mapped 先归一再投影
        ("::ffff:192.0.2.1", "192.0.x.x"),
        ("2001:db8:85a3::8a2e:370:7334", "2001:db8:85a3:x"),
        ("fe80::1234:5678:9abc:def0", "fe80:0:0:x"),
        ("0.0.0.0", "0.0.x.x"),
        ("::", "0:0:0:x"),
        ("not-an-ip", UNKNOWN_LABEL),
        ("10.0.0.1:8765", UNKNOWN_LABEL),     # 历史脏行带端口 → 不回显原文
        ("", None),
        ("   ", None),
    ])
    def test_projection(self, raw, expected):
        assert mask_ip(raw) == expected

    @pytest.mark.parametrize("raw", [None, 123, 1.5, [], {}, True])
    def test_non_str_inputs_are_none(self, raw):
        assert mask_ip(raw) is None

    def test_never_returns_the_full_address(self):
        """任何合法公网地址的投影都不得包含完整原文。"""
        for raw in ("203.0.113.9", "2001:db8:85a3::8a2e:370:7334", "8.8.4.4"):
            out = mask_ip(raw)
            assert out is not None and raw not in out


# ─── 2. require_write_role 依赖 ────────────────────────────────────────────

class TestRequireWriteRole:
    @pytest.mark.parametrize("role", [auth_mod.ROLE_ADMIN, auth_mod.ROLE_USER])
    def test_write_capable_roles_pass(self, role):
        assert require_write_role(role=role) == role

    def test_read_only_denied(self):
        with pytest.raises(HTTPException) as ei:
            require_write_role(role=auth_mod.ROLE_READ_ONLY)
        assert ei.value.status_code == 403
        assert "只读账号" in ei.value.detail

    def test_backup_routes_declare_the_guard(self):
        """两个备份端点必须挂 require_write_role —— 前端隐藏不是权限闸。

        枚举 ops router 自身的 routes,不枚举 `app.routes`:FastAPI ≥0.14x 把 include_router
        包成私有 `_IncludedRouter`,`app.routes` 里不再有 APIRoute,旧写法在新版恒得空集。
        路由确实挂进 app 由下方端到端用例(read_only GET/POST 均 403)证明。
        """
        from web.routes.ops_routes import router as ops_router

        guarded = {"/api/backup/download", "/api/backup/upload"}
        seen = set()
        for route in ops_router.routes:
            if not isinstance(route, APIRoute) or route.path not in guarded:
                continue
            deps = {dep.call for dep in route.dependant.dependencies}
            assert require_write_role in deps, f"{route.path} 缺少 require_write_role"
            seen.add(route.path)
        assert seen == guarded


# ─── 3. 端到端(真 auth 栈 + 真 TestClient)────────────────────────────────

READ_ONLY_PW = "readonly-pass-123"
OWNER_PW = "alice-pass-1234"
ADMIN_PW = "admin-pass-1234"


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    auth_file = tmp_path / ".fc_auth.json"
    sess_dir = tmp_path / ".fc_sessions"
    sess_dir.mkdir()
    monkeypatch.setattr(auth_mod, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth_mod, "SESSION_DIR", sess_dir)
    users = {
        "admin": auth_mod._auth_entry(ADMIN_PW, role=auth_mod.ROLE_ADMIN),
        "alice": auth_mod._auth_entry(OWNER_PW, role=auth_mod.ROLE_USER),


        "viewer": {**auth_mod._auth_entry(READ_ONLY_PW, role=auth_mod.ROLE_READ_ONLY),
                   "owner": "alice"},
    }
    auth_file.write_text(json.dumps({"users": users}), encoding="utf-8")
    monkeypatch.setattr("web.services.fund_service.lookup_fund_name", lambda code: f"测试基金{code}")
    monkeypatch.setattr("web.fund_ops._fetch_ljjz_network", lambda need: {})

    class _NoopPool:
        def submit(self, *a, **k):
            return None

    monkeypatch.setattr("web.services.fund_service.GLOBAL_FETCH_POOL", _NoopPool())
    from web import cache_state
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    return tmp_path


def _login(client: TestClient, user: str, pw: str) -> dict:
    r = client.post("/api/login", json={"username": user, "password": pw},
                    headers={"origin": "http://testserver"})
    assert r.status_code == 200, r.text
    csrf = client.cookies.get("fccsrf")
    assert csrf
    client.headers["X-FC-Account"] = user
    return {"x-csrf-token": csrf, "origin": "http://testserver"}


def _seed_alice_position(client: TestClient, headers: dict):
    r = client.post("/api/funds", headers=headers,
                    json={"code": "005827", "shares": "100", "cost": "1.2345"})
    assert r.status_code == 200, r.text


class TestBackupRbacEndToEnd:
    def test_owner_can_download_backup(self, env):
        c = TestClient(app)
        h = _login(c, "alice", OWNER_PW)
        _seed_alice_position(c, h)
        r = c.get("/api/backup/download")
        assert r.status_code == 200, r.text
        assert r.content[:2] == b"PK"          # 真 zip

    def test_admin_can_download_backup(self, env):
        c = TestClient(app)
        h = _login(c, "admin", ADMIN_PW)
        r0 = c.post("/api/funds", headers=h, json={"code": "009860", "shares": "1", "cost": "1"})
        assert r0.status_code == 200, r0.text
        r = c.get("/api/backup/download")
        assert r.status_code == 200, r.text

    def test_read_only_cannot_download_backup(self, env):
        """★ 核心:即使前端角色判断失效(直接打接口),后端仍不给整库 zip。"""
        ca = TestClient(app)
        ha = _login(ca, "alice", OWNER_PW)
        _seed_alice_position(ca, ha)

        cv = TestClient(app)
        _login(cv, "viewer", READ_ONLY_PW)
        r = cv.get("/api/backup/download")
        assert r.status_code == 403, r.text
        assert r.content[:2] != b"PK"

    def test_read_only_cannot_upload_backup(self, env):
        cv = TestClient(app)
        hv = _login(cv, "viewer", READ_ONLY_PW)
        r = cv.post("/api/backup/upload", headers={**hv, "x-filename": "b.json"},
                    content=b'{"funds": []}')
        assert r.status_code == 403, r.text

    def test_read_only_keeps_csv_export(self, env):
        """降噪不越界:逐表 CSV 导出是既有只读能力,不能被这批顺手砍掉。"""
        ca = TestClient(app)
        ha = _login(ca, "alice", OWNER_PW)
        _seed_alice_position(ca, ha)

        cv = TestClient(app)
        _login(cv, "viewer", READ_ONLY_PW)
        for path in ("/api/export/positions.csv", "/api/export/funds.csv",
                     "/api/export/transactions.csv", "/api/export/portfolio-history.csv"):
            r = cv.get(path)
            assert r.status_code == 200, f"{path} -> {r.status_code} {r.text}"

    def test_read_only_owner_scope_read_still_works(self, env):
        """owner 绑定不变:viewer 仍看得到 alice 的持仓(只是不能整包下载)。"""
        ca = TestClient(app)
        ha = _login(ca, "alice", OWNER_PW)
        _seed_alice_position(ca, ha)

        cv = TestClient(app)
        _login(cv, "viewer", READ_ONLY_PW)
        r = cv.get("/api/funds")
        assert r.status_code == 200, r.text
        codes = [f.get("code") for f in r.json().get("funds", [])]
        assert "005827" in codes


class TestIpMaskingOnApi:
    def test_sessions_api_does_not_leak_raw_ip(self, env):
        c = TestClient(app, client=("203.0.113.9", 51000))
        _login(c, "alice", OWNER_PW)
        r = c.get("/api/auth/sessions")
        assert r.status_code == 200, r.text
        sessions = r.json()["sessions"]
        assert sessions
        assert all(s["ip"] == "203.0.x.x" for s in sessions)
        assert "203.0.113.9" not in r.text

    def test_session_file_keeps_raw_ip_for_local_forensics(self, env):
        """磁盘上仍是原值 —— 本机 SSH 排障要靠它,只是不出接口。"""
        c = TestClient(app, client=("203.0.113.9", 51000))
        _login(c, "alice", OWNER_PW)
        files = list(auth_mod.SESSION_DIR.glob("*.json"))
        assert files
        raw = [json.loads(f.read_text(encoding="utf-8")).get("ip") for f in files]
        assert "203.0.113.9" in raw

    def test_audit_page_masks_ip(self, env, tmp_path, monkeypatch):
        from web import audit as audit_mod
        from web.services import audit_log_service as svc

        log = tmp_path / "audit-sample.log"
        rows = [
            {"ts": "2026-08-20T10:00:00+08:00", "user": "alice", "action": "buy",
             "ok": True, "ip": "203.0.113.9", "details": {}},
            {"ts": "2026-08-20T10:01:00+08:00", "user": "alice", "action": "login",
             "ok": True, "ip": "2001:db8:85a3::1", "details": {}},
            {"ts": "2026-08-20T10:02:00+08:00", "user": "alice", "action": "login",
             "ok": True, "ip": None, "details": {}},
        ]
        log.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
                       encoding="utf-8")
        monkeypatch.setattr(audit_mod, "AUDIT_FILE", log)
        monkeypatch.setattr(svc, "AUDIT_FILE", log)

        page = read_audit_page(limit=10, username="alice")
        ips = [e["ip"] for e in page["entries"]]
        assert ips == [None, "2001:db8:85a3:x", "203.0.x.x"]   # 新→旧
        assert "203.0.113.9" not in json.dumps(page, ensure_ascii=False)

    def test_audit_log_route_masks_ip(self, env):
        c = TestClient(app, client=("203.0.113.9", 51000))
        _login(c, "alice", OWNER_PW)
        r = c.get("/api/audit/log?limit=20")
        assert r.status_code == 200, r.text
        assert "203.0.113.9" not in r.text


def test_expired_sessions_not_listed_after_masking(env):
    """脱敏改的是投影,不改过滤语义 —— 过期会话仍不出现。"""
    now = time.time()
    auth_mod._session_set("tok-live", {"user": "alice", "csrf": "c1", "expires": now + 600,
                                       "created": int(now), "ip": "203.0.113.9", "ua": "UA"})
    auth_mod._session_set("tok-dead", {"user": "alice", "csrf": "c2", "expires": now - 5,
                                       "created": int(now) - 100, "ip": "198.51.100.7", "ua": "UA"})

    class _Req:
        cookies = {}
        headers = {}
        client = None

    out = auth_mod.list_user_sessions("alice", _Req())
    assert len(out["sessions"]) == 1
    assert out["sessions"][0]["ip"] == "203.0.x.x"

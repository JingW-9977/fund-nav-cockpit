"""v1.12.41:API 响应带会话账户头 X-FC-Account。

同一浏览器的标签页共用一份登录 cookie;另一标签页换了账户后，旧页面的后续请求已属于新账户。
前端拿这个头与本页绑定的账户比对，不一致即整页重载(见 frontend/src/api/sessionLifecycle.ts)。
真实 bcrypt 登录 + 真实 session 文件，只拍死出站网络。
"""
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core import config
from web import auth as auth_mod
from web.main import app
from web.routes import api_routes
from web.services import page_refresh

HEADER = "X-FC-Account"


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
        "admin": auth_mod._auth_entry("admin-pass-123", role="admin"),
        "alice": auth_mod._auth_entry("alice-pass-123", role="user"),
        # 只读账户绑定 alice 的数据目录：头里仍是会话账户 viewer,与 /api/auth/status 同源
        "viewer": {**auth_mod._auth_entry("viewer-pass-123", role="read_only"), "owner": "alice"},
    }
    auth_file.write_text(json.dumps({"users": users}), encoding="utf-8")
    from web import cache_state
    cache_state.READ_CACHE.clear()
    cache_state.MONITOR_RESULT_CACHE.clear()
    return tmp_path


def _login(user: str, password: str) -> TestClient:
    client = TestClient(app)        # 每个账户一个 client = 独立 cookie jar
    response = client.post("/api/login", json={"username": user, "password": password},
                           headers={"origin": "http://testserver"})
    assert response.status_code == 200, response.text
    return client


@pytest.mark.parametrize("user,password", [
    ("admin", "admin-pass-123"),
    ("alice", "alice-pass-123"),
    ("viewer", "viewer-pass-123"),
])
def test_verified_api_response_carries_session_account(env, user, password):
    client = _login(user, password)
    response = client.get("/api/funds")
    assert response.status_code == 200, response.text
    assert response.headers.get(HEADER) == user
    # 前端用 /api/auth/status 的 user 绑定本页账户，两者必须同源(只读账户不能变成 owner)
    assert client.get("/api/auth/status").json()["user"] == user


def test_error_after_verification_still_carries_account(env):
    client = _login("alice", "alice-pass-123")
    response = client.get("/api/funds/999999")
    assert response.status_code == 404
    assert response.headers.get(HEADER) == "alice"


def test_unverified_requests_have_no_account_header(env):
    anonymous = TestClient(app)
    response = anonymous.get("/api/funds")
    assert response.status_code == 401
    assert HEADER not in response.headers
    # 非 /api 路径不标注(页面入口与静态资源不参与账户比对)
    client = _login("alice", "alice-pass-123")
    assert HEADER not in client.get("/healthz").headers


@pytest.mark.parametrize("failed,status", [(False, 202), (True, 503)])
def test_dashboard_pending_responses_carry_account(env, monkeypatch, failed, status):
    """首页「后台更新中」202 与重建失败 503 同样标注：旧页面在轮询这两种响应时也要能发现账户已切换。"""
    monkeypatch.setattr(page_refresh, "PAGES", SimpleNamespace(enabled=True))
    monkeypatch.setattr(api_routes, "page_response",
                        lambda *args, **kwargs: page_refresh.PageRefresh._pending(failed=failed))
    client = _login("admin", "admin-pass-123")
    response = client.get("/api/dashboard")
    assert response.status_code == status
    assert response.headers.get(HEADER) == "admin"


def test_account_header_value_is_percent_encoded():
    request = SimpleNamespace(state=SimpleNamespace(verified_data_identity=("张三 a/b", "zhangsan")))
    assert auth_mod.session_account_header(request) == "%E5%BC%A0%E4%B8%89%20a%2Fb"
    assert auth_mod.session_account_header(SimpleNamespace(state=SimpleNamespace())) is None

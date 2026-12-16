import hashlib
import json
import time

import bcrypt
import pytest
from fastapi import HTTPException
from fastapi.routing import APIRoute
from starlette.datastructures import State

from web import auth
from web.auth import verify_csrf
from web.main import app


ADMIN_PW = "admin-password-1"
READONLY_PW = "readonly-password-1"


class _URL:
    def __init__(self, path: str = "/api/funds", scheme: str = "https", netloc: str = "example.test"):
        self.path = path
        self.scheme = scheme
        self.netloc = netloc


class _Client:
    host = "203.0.113.9"


class _Req:
    def __init__(self, path: str = "/api/funds", token: str | None = None, csrf: str | None = None):
        self.scope = {}
        self.method = "GET"
        self.state = State()
        self.url = _URL(path=path)
        self.client = _Client()
        self.cookies = {}
        self.headers = {"origin": "https://example.test", "user-agent": "pytest"}
        if token:
            self.cookies["fctoken"] = token
        if csrf:
            self.cookies["fccsrf"] = csrf
            self.headers["x-csrf-token"] = csrf


@pytest.fixture()
def auth_env(tmp_path, monkeypatch):
    auth_file = tmp_path / ".fc_auth.json"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth, "SESSION_DIR", sess_dir)
    monkeypatch.setattr(auth, "audit", lambda *a, **k: None)
    auth.LOGIN_ATTEMPTS.clear()
    auth.LOGIN_ATTEMPTS_IP.clear()
    auth.LOGIN_ATTEMPTS_PAIR.clear()
    auth.save_auth_config(str(auth_file), {
        "users": {
            "admin": auth._auth_entry(ADMIN_PW, role=auth.ROLE_ADMIN),
            "readonly": auth._auth_entry(READONLY_PW, role=auth.ROLE_READ_ONLY),
        }
    })
    yield auth_file, sess_dir
    auth.LOGIN_ATTEMPTS.clear()
    auth.LOGIN_ATTEMPTS_IP.clear()
    auth.LOGIN_ATTEMPTS_PAIR.clear()


def _put_session(token: str, user: str, role: str | None, csrf: str = "csrf-token"):
    data = {"user": user, "csrf": csrf, "expires": time.time() + 3600}
    if role is not None:
        data["role"] = role
    auth._session_set(token, data)


def test_readonly_login_returns_role_and_session_stores_role(auth_env):
    _auth_file, sess_dir = auth_env
    resp = auth.login_user("readonly", READONLY_PW, _Req(path="/api/login"))

    assert json.loads(resp.body) == {"ok": True, "user": "readonly", "role": auth.ROLE_READ_ONLY}
    sessions = list(sess_dir.glob("*.json"))
    assert len(sessions) == 1
    session = json.loads(sessions[0].read_text(encoding="utf-8"))
    assert session["user"] == "readonly"
    assert session["role"] == auth.ROLE_READ_ONLY


def test_auth_status_includes_role(auth_env):
    _put_session("tok-read", "readonly", auth.ROLE_READ_ONLY)

    out = auth.get_auth_status(_Req(token="tok-read"))

    assert out["logged_in"] is True
    assert out["user"] == "readonly"
    assert out["role"] == auth.ROLE_READ_ONLY
    assert out["expires_at"] > 0


def test_readonly_session_can_read_but_cannot_write(auth_env):
    _put_session("tok-read", "readonly", auth.ROLE_READ_ONLY)

    assert auth.verify_session(_Req(token="tok-read")) == "readonly"
    with pytest.raises(HTTPException) as ei:
        auth.verify_csrf(_Req(path="/api/funds", token="tok-read", csrf="csrf-token"))

    assert ei.value.status_code == 403
    assert "只读账号" in ei.value.detail


def test_readonly_logout_keeps_csrf_allowed(auth_env):
    _put_session("tok-read", "readonly", auth.ROLE_READ_ONLY)

    assert auth.verify_csrf(_Req(path="/api/logout", token="tok-read", csrf="csrf-token")) is None


def test_old_session_without_role_falls_back_to_auth_config(auth_env):
    _put_session("tok-read-old", "readonly", None)

    with pytest.raises(HTTPException) as ei:
        auth.verify_csrf(_Req(path="/api/funds/000001/buy", token="tok-read-old", csrf="csrf-token"))

    assert ei.value.status_code == 403
    assert "只读账号" in ei.value.detail


def test_admin_write_still_allowed(auth_env):
    _put_session("tok-admin", "admin", auth.ROLE_ADMIN)

    assert auth.verify_csrf(_Req(path="/api/funds", token="tok-admin", csrf="csrf-token")) is None


def test_change_password_preserves_role(auth_env):
    auth_file, _sess_dir = auth_env

    auth.change_user_password("admin", ADMIN_PW, "admin-password-2", _Req())

    entry = json.loads(auth_file.read_text(encoding="utf-8"))["users"]["admin"]
    assert entry["role"] == auth.ROLE_ADMIN
    assert auth._verify_password("admin-password-2", entry)


def test_readonly_change_password_denied(auth_env):
    with pytest.raises(HTTPException) as ei:
        auth.change_user_password("readonly", READONLY_PW, "readonly-password-2", _Req())

    assert ei.value.status_code == 403
    assert "只读账号" in ei.value.detail


def test_all_non_login_write_routes_use_csrf_guard():
    allowed_without_csrf = {"/api/login", "/login"}
    write_methods = {"POST", "PUT", "DELETE", "PATCH"}
    offenders = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        if route.path in allowed_without_csrf:
            continue
        if not (set(route.methods or set()) & write_methods):
            continue
        deps = {dep.call for dep in route.dependant.dependencies}
        if verify_csrf not in deps:
            offenders.append(route.path)

    assert offenders == []


# ── 旧密码哈希格式不再支持(本机与 prod 全部账号已是 bcrypt + sha256 预哈希，登录自动迁移已删) ──

@pytest.mark.parametrize("legacy", [
    lambda pw: hashlib.sha256(pw.encode()).hexdigest(),
    lambda pw: {"hash": hashlib.sha256((pw + "s").encode()).hexdigest(), "salt": "s"},
    lambda pw: {"hash": bcrypt.hashpw(pw.encode(), bcrypt.gensalt(rounds=4)).decode(), "algo": "bcrypt"},
], ids=["sha256", "sha256-salt", "bcrypt-no-prehash"])
def test_legacy_hash_entries_fail_login_without_rewriting_auth_file(auth_env, legacy):
    auth_file, _sess_dir = auth_env
    config = json.loads(auth_file.read_text(encoding="utf-8"))
    config["users"]["old"] = legacy("old-password-1")
    auth.save_auth_config(str(auth_file), config)
    before = auth_file.read_bytes()

    with pytest.raises(HTTPException) as ei:
        auth.login_user("old", "old-password-1", _Req(path="/api/login"))

    assert ei.value.status_code == 401
    assert auth_file.read_bytes() == before


def test_corrupted_bcrypt_entry_fails_closed():
    assert auth._verify_password("pw-123456", {"algo": "bcrypt", "prehash": "sha256"}) is False
    assert auth._verify_password("pw-123456", {"algo": "bcrypt", "prehash": "sha256", "hash": 42}) is False
    assert auth._verify_password("pw-123456", None) is False


@pytest.mark.parametrize("entry", [
    "legacy-sha256-hex",
    {"hash": "x", "salt": "s"},
    {"algo": "bcrypt", "hash": "$2b$04$abcdefghijklmnopqrstuu"},
    {"algo": "bcrypt", "prehash": "sha256"},
    {"algo": "bcrypt", "prehash": "sha256", "hash": 42},
    {"algo": "bcrypt", "prehash": "sha256", "hash": "not-a-bcrypt-hash"},
], ids=["sha256", "sha256-salt", "bcrypt-no-prehash", "missing-hash", "hash-not-str", "hash-invalid"])
def test_every_failed_format_check_still_runs_dummy_bcrypt(monkeypatch, entry):
    """F-005:旧格式与损坏条目都在真正哈希前失败，必须补跑一次占位 bcrypt，耗时与「密码错」路径贴齐。"""
    dummy_calls = []
    real_dummy = auth._get_dummy_bcrypt_hash

    def counted_dummy():
        dummy_calls.append(1)
        return real_dummy()

    monkeypatch.setattr(auth, "_get_dummy_bcrypt_hash", counted_dummy)
    assert auth._verify_password("pw-123456", entry) is False
    assert len(dummy_calls) == 1

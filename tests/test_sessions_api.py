"""v1.6.44:活跃会话管理契约 —— list / revoke / revoke-others 函数级直调 + mock Request。

会话 id = sha256(token) hex(即 session 文件名 stem)。与 test_change_password.py
同范式:SESSION_DIR 隔离 tmp_path、audit 屏蔽。
"""
import hashlib
import json
import time

import pytest
from fastapi import HTTPException

from web import auth


class _Client:
    def __init__(self, host):
        self.host = host


class _Req:
    def __init__(self, token=None, host="203.0.113.7", ua="TestUA"):
        self.cookies = {"fctoken": token} if token else {}
        self.client = _Client(host)
        self.headers = {"user-agent": ua}


def _sid(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@pytest.fixture()
def sess_env(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path)
    monkeypatch.setattr(auth, "audit", lambda *a, **k: None)
    now = time.time()
    auth._session_set("tok-cur", {"user": "admin", "csrf": "c1", "expires": now + 3600, "created": int(now) - 10, "ip": "1.1.1.1", "ua": "Chrome"})
    auth._session_set("tok-old", {"user": "admin", "csrf": "c2", "expires": now + 3600, "created": int(now) - 99, "ip": "2.2.2.2", "ua": "Mobile Safari"})
    auth._session_set("tok-other", {"user": "other", "csrf": "c3", "expires": now + 3600})
    auth._session_set("tok-expired", {"user": "admin", "csrf": "c4", "expires": now - 5})
    return tmp_path


def test_list_only_own_unexpired_current_first(sess_env):
    out = auth.list_user_sessions("admin", _Req("tok-cur"))
    ids = [s["id"] for s in out["sessions"]]
    # 当前会话排最前;过期(tok-expired)与他人(tok-other)不出现
    assert ids == [_sid("tok-cur"), _sid("tok-old")]
    cur = out["sessions"][0]
    # v1.9.40 UI-SEC:出接口的 ip 是 mask_ip 投影(会话文件里仍是原值)
    assert cur["current"] is True and cur["ip"] == "1.1.x.x" and cur["ua"] == "Chrome"
    assert out["sessions"][1]["ip"] == "2.2.x.x"
    assert out["sessions"][1]["current"] is False


def test_issue_session_stamps_device_fields(sess_env):
    token, _csrf = auth._issue_session("admin", _Req(None, host="9.9.9.9", ua="TestUA/1.0"))
    data = json.loads((sess_env / f"{_sid(token)}.json").read_text(encoding="utf-8"))
    assert data["ip"] == "9.9.9.9"
    assert data["ua"] == "TestUA/1.0"
    assert data["created"] > 0


def test_revoke_own_session(sess_env):
    out = auth.revoke_user_session("admin", _sid("tok-old"), _Req("tok-cur"))
    assert out == {"ok": True}
    assert not (sess_env / f"{_sid('tok-old')}.json").exists()


def test_revoke_foreign_session_404_and_kept(sess_env):
    # 属主不符按 404(不泄露他人会话存在性),文件保留
    with pytest.raises(HTTPException) as ei:
        auth.revoke_user_session("admin", _sid("tok-other"), _Req("tok-cur"))
    assert ei.value.status_code == 404
    assert (sess_env / f"{_sid('tok-other')}.json").exists()


def test_revoke_bad_id_400(sess_env):
    # 非 64 位 hex 直接 400(路径安全:杜绝 ../ 之类拼进 SESSION_DIR)
    with pytest.raises(HTTPException) as ei:
        auth.revoke_user_session("admin", "../../etc/passwd", _Req("tok-cur"))
    assert ei.value.status_code == 400


def test_revoke_overlong_id_also_400(sess_env):
    # codex P3:>64 字符同样走统一 400(schema 不设 max_length,否则 Pydantic 先回 422,
    # 与 API.md §2.6「非 64 位 hex 一律 400」矛盾)
    with pytest.raises(HTTPException) as ei:
        auth.revoke_user_session("admin", "a" * 65, _Req("tok-cur"))
    assert ei.value.status_code == 400


def test_revoke_others_keeps_current_and_foreign(sess_env):
    out = auth.revoke_other_sessions("admin", _Req("tok-cur"))
    # tok-old + tok-expired(同属 admin,顺手清)被删;当前与他人保留
    assert out == {"ok": True, "removed": 2}
    assert (sess_env / f"{_sid('tok-cur')}.json").exists()
    assert (sess_env / f"{_sid('tok-other')}.json").exists()
    assert not (sess_env / f"{_sid('tok-old')}.json").exists()

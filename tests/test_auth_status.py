"""v1.6.42:get_auth_status 契约 —— 登录态带回 expires_at(epoch 秒),供前端临期预警。

与 test_change_password.py 同范式:函数级直调 + mock Request + SESSION_DIR 隔离 tmp_path。
"""
import time

from web import auth


class _Req:
    def __init__(self, cookies):
        self.cookies = cookies


def test_logged_in_includes_expires_at(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path)
    expires = int(time.time()) + 1800
    auth._session_set("tok-x", {"user": "admin", "csrf": "c", "expires": expires})
    out = auth.get_auth_status(_Req({"fctoken": "tok-x"}))
    assert out == {"logged_in": True, "user": "admin", "role": auth.ROLE_ADMIN, "expires_at": expires}


def test_no_cookie_logged_out_without_expires_at(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path)
    out = auth.get_auth_status(_Req({}))
    assert out == {"logged_in": False}
    assert "expires_at" not in out


def test_expired_session_logged_out(tmp_path, monkeypatch):
    # 过期会话:_session_get 拒绝 → 登出态(顺带守护 expires 语义没被 expires_at 改动弄歪)
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path)
    auth._session_set("tok-old", {"user": "admin", "csrf": "c", "expires": time.time() - 10})
    out = auth.get_auth_status(_Req({"fctoken": "tok-old"}))
    assert out == {"logged_in": False}

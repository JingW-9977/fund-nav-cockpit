"""v1.6.41:change_user_password 契约测试(UI 暴露改密入口,补该端点的零测试覆盖)。

与 test_auth_cookies.py 同范式:函数级直调 + mock Request,不走 TestClient。
AUTH_FILE / SESSION_DIR 隔离到 tmp_path,audit 落盘屏蔽,限速桶逐用例清空。
覆盖:原密码错误 400(且计入限速桶)、新密码过短 / 与原密码相同 400、
成功路径(新哈希可验+旧哈希失效、全部会话作废、双 cookie 删除)、限速 429。
"""
import json
import threading
import time

import pytest
from fastapi import HTTPException

from web import auth

OLD_PW = "old-password-1"
NEW_PW = "new-password-2"


class _MockURL:
    def __init__(self, scheme: str):
        self.scheme = scheme


class _MockClient:
    def __init__(self, host: str):
        self.host = host


class _MockReq:
    def __init__(self, scheme: str = "https", host: str = "203.0.113.7"):
        self.url = _MockURL(scheme)
        self.client = _MockClient(host)


@pytest.fixture()
def auth_env(tmp_path, monkeypatch):
    """隔离认证文件/会话目录到 tmp,清限速桶,屏蔽 audit(不污染真实 .fc_audit.log)。"""
    auth_file = tmp_path / ".fc_auth.json"
    sess_dir = tmp_path / "sessions"
    sess_dir.mkdir()
    monkeypatch.setattr(auth, "AUTH_FILE", auth_file)
    monkeypatch.setattr(auth, "SESSION_DIR", sess_dir)
    monkeypatch.setattr(auth, "audit", lambda *a, **k: None)
    auth.LOGIN_ATTEMPTS.clear()
    auth.LOGIN_ATTEMPTS_IP.clear()
    auth.LOGIN_ATTEMPTS_PAIR.clear()
    cfg = {"users": {"admin": {"hash": auth._hash_password_bcrypt(OLD_PW), "algo": "bcrypt", "prehash": "sha256"}}}
    auth.save_auth_config(str(auth_file), cfg)
    yield auth_file, sess_dir
    auth.LOGIN_ATTEMPTS.clear()
    auth.LOGIN_ATTEMPTS_IP.clear()
    auth.LOGIN_ATTEMPTS_PAIR.clear()


def _set_cookie_headers(resp) -> list[str]:
    return [v.decode() for k, v in resp.raw_headers if k == b"set-cookie"]


def test_wrong_old_password_400_and_counted(auth_env):
    req = _MockReq()
    with pytest.raises(HTTPException) as ei:
        auth.change_user_password("admin", "wrong-pass", NEW_PW, req)
    assert ei.value.status_code == 400
    assert "原密码错误" in ei.value.detail
    # 失败计入限速桶(username 维度),防拿到 session 后暴力试旧密码
    assert auth.LOGIN_ATTEMPTS[auth._rate_key("admin")]["count"] == 1


def test_new_password_too_short_400(auth_env):
    with pytest.raises(HTTPException) as ei:
        auth.change_user_password("admin", OLD_PW, "short-7", _MockReq())
    assert ei.value.status_code == 400
    assert "至少8位" in ei.value.detail


def test_new_same_as_old_400(auth_env):
    with pytest.raises(HTTPException) as ei:
        auth.change_user_password("admin", OLD_PW, OLD_PW, _MockReq())
    assert ei.value.status_code == 400
    assert "不能与原密码相同" in ei.value.detail


def test_success_rotates_hash_invalidates_sessions_deletes_cookies(auth_env):
    auth_file, sess_dir = auth_env
    # admin 两个会话(多端登录)+ 其他用户一个会话
    expires = time.time() + 3600
    auth._session_set("tok-a1", {"user": "admin", "csrf": "c1", "expires": expires})
    auth._session_set("tok-a2", {"user": "admin", "csrf": "c2", "expires": expires})
    auth._session_set("tok-b1", {"user": "other", "csrf": "c3", "expires": expires})

    resp = auth.change_user_password("admin", OLD_PW, NEW_PW, _MockReq("https"))

    body = json.loads(resp.body)
    assert body["ok"] is True
    # 新哈希落盘且可验、旧密码失效,格式为 bcrypt + sha256 prehash(与登录迁移目标一致)
    cfg = json.loads(auth_file.read_text(encoding="utf-8"))
    entry = cfg["users"]["admin"]
    assert entry["algo"] == "bcrypt" and entry["prehash"] == "sha256"
    assert auth._verify_password(NEW_PW, entry)
    assert not auth._verify_password(OLD_PW, entry)
    # admin 全部会话作废(全端强制重登),其他用户会话保留
    remaining = [json.loads(f.read_text(encoding="utf-8"))["user"] for f in sess_dir.glob("*.json")]
    assert remaining == ["other"]
    # 双 cookie 删除(Max-Age=0),https 下带 Secure(与 _set_login_cookies 属性匹配才真删得掉)
    cookies = _set_cookie_headers(resp)
    for name in ("fctoken", "fccsrf"):
        line = next(c for c in cookies if c.startswith(f"{name}="))
        assert "Max-Age=0" in line
        assert "Secure" in line


def test_rate_limited_429(auth_env):
    # 直接灌满「用户名 + IP」桶:达到 MAX_ATTEMPTS 后再调用应 429(连原密码校验都不进)
    auth.LOGIN_ATTEMPTS_PAIR[auth._pair_key(auth._rate_key("admin"), _MockReq().client.host)] = {
        "count": auth.MAX_ATTEMPTS,
        "first_ts": time.time(),
        "lockout_count": 0,
    }
    with pytest.raises(HTTPException) as ei:
        auth.change_user_password("admin", OLD_PW, NEW_PW, _MockReq())
    assert ei.value.status_code == 429


# ── v1.14.1:账号表「读 — 改 — 写」同持认证文件锁、锁内读取 ─────────────────────

def _plain_credentials(monkeypatch):
    """把 bcrypt 换成明文比对:下面的用例只关心读写次序,不关心哈希强度(也省掉每次约 250ms)。"""
    monkeypatch.setattr(auth, "_auth_entry", lambda password, role=auth.ROLE_ADMIN: {
        "hash": f"plain:{password}", "algo": "bcrypt", "prehash": "sha256", "role": role})
    monkeypatch.setattr(auth, "_verify_password",
                        lambda password, entry: entry.get("hash") == f"plain:{password}")


def test_two_accounts_changing_password_at_once_both_persist(auth_env, monkeypatch):
    """admin 读完账号表、正在校验旧密码的当口,alice 也来改密:两人的新密码都要留在盘上。

    修复前读取在锁外:alice 在这个当口读、改、写完,随后 admin 拿自己早先读到的旧表整表写回,
    alice 的新密码被盖回旧密码。修复后 alice 等 admin 放锁,再基于最新账号表改自己的条目。
    """
    auth_file, _ = auth_env
    _plain_credentials(monkeypatch)
    auth.save_auth_config(str(auth_file), {"users": {
        "admin": auth._auth_entry(OLD_PW, role=auth.ROLE_ADMIN),
        "alice": auth._auth_entry("alice-old-1", role=auth.ROLE_USER),
    }})
    plain_verify = auth._verify_password
    other = {}

    def _alice_changes():
        try:
            auth.change_user_password("alice", "alice-old-1", "alice-new-2", _MockReq(host="203.0.113.8"))
        except Exception as exc:  # noqa: BLE001 —— 记下来由主线程断言
            other["error"] = exc

    def _verify_while_alice_arrives(password, entry):
        if "thread" not in other:
            other["thread"] = threading.Thread(target=_alice_changes)
            other["thread"].start()
            other["thread"].join(timeout=0.5)   # 修复前她早已写完;修复后她在等锁,超时即继续
        return plain_verify(password, entry)

    monkeypatch.setattr(auth, "_verify_password", _verify_while_alice_arrives)
    auth.change_user_password("admin", OLD_PW, NEW_PW, _MockReq())
    other["thread"].join(timeout=10)
    assert not other["thread"].is_alive() and "error" not in other, other

    users = json.loads(auth_file.read_text(encoding="utf-8"))["users"]
    assert plain_verify(NEW_PW, users["admin"])
    assert plain_verify("alice-new-2", users["alice"])


def test_missing_admin_is_not_recreated_when_auth_file_exists(auth_env, monkeypatch):
    """v1.15.3(11-10 审查 P3):认证文件已存在但没有 admin 时不再自动补建随机密码的 admin,文件不变。"""
    auth_file, _ = auth_env
    _plain_credentials(monkeypatch)
    auth.save_auth_config(str(auth_file), {"users": {
        "alice": auth._auth_entry("alice-old-1", role=auth.ROLE_USER)}})
    before = auth_file.read_bytes()
    config = auth.load_auth_config()
    assert set(config["users"]) == {"alice"}
    assert auth_file.read_bytes() == before
    assert not auth.initial_password_file().exists()


def test_existing_admin_is_read_without_taking_the_lock(auth_env, monkeypatch):
    """常规路径(已有 admin)不取认证文件锁:登录以外的读取不该被改密 / 开户排队拖住。"""
    def _no_lock(_path):
        raise AssertionError("已有 admin 时不应取认证文件锁")

    monkeypatch.setattr(auth, "state_file_lock", _no_lock)
    assert "admin" in auth.load_auth_config()["users"]

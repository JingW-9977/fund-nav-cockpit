"""v1.15.3(11-10 审查 P2):登录限速三层 —— 同来源硬锁、单 IP 硬锁、用户名跨 IP 只放慢(最长 60 秒)。"""
import pytest
from fastapi import HTTPException

from web import auth


class _Client:
    def __init__(self, host):
        self.host = host


class _Req:
    def __init__(self, host):
        self.client = _Client(host)


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    for bucket in (auth.LOGIN_ATTEMPTS, auth.LOGIN_ATTEMPTS_IP, auth.LOGIN_ATTEMPTS_PAIR):
        bucket.clear()
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(auth.time, "time", lambda: clock["now"])
    yield clock
    for bucket in (auth.LOGIN_ATTEMPTS, auth.LOGIN_ATTEMPTS_IP, auth.LOGIN_ATTEMPTS_PAIR):
        bucket.clear()


def _fail(user, host):
    auth._check_rate_limit(user, _Req(host))
    auth._record_failed_attempt(user, _Req(host))


def test_same_source_hard_locks_but_other_ip_only_waits_briefly(clean):
    for _ in range(auth.MAX_ATTEMPTS):
        _fail("admin", "198.51.100.1")
    with pytest.raises(HTTPException) as ei:
        auth._check_rate_limit("admin", _Req("198.51.100.1"))
    assert ei.value.status_code == 429 and "登录尝试过多" in ei.value.detail
    # 别的 IP:只被放慢 1 秒,不被锁 5 分钟
    with pytest.raises(HTTPException) as ei:
        auth._check_rate_limit("admin", _Req("203.0.113.9"))
    assert "该账号近期失败较多" in ei.value.detail
    clean["now"] += 1.0
    auth._check_rate_limit("admin", _Req("203.0.113.9"))
    # 同来源仍在硬锁里
    with pytest.raises(HTTPException):
        auth._check_rate_limit("admin", _Req("198.51.100.1"))


def test_cross_ip_slowdown_grows_and_caps_at_60s(clean):
    for i in range(12):
        _fail("admin", f"192.0.2.{i}")
        clean["now"] += auth.SLOWDOWN_MAX
    record = auth.LOGIN_ATTEMPTS[auth._rate_key("admin")]
    assert record["count"] == 12
    assert record["next_ts"] - (clean["now"] - auth.SLOWDOWN_MAX) == auth.SLOWDOWN_MAX


def test_success_clears_user_and_pair_buckets(clean):
    for _ in range(3):
        _fail("admin", "198.51.100.1")
    auth._clear_rate_limit("admin", _Req("198.51.100.1"))
    assert not auth.LOGIN_ATTEMPTS and not auth.LOGIN_ATTEMPTS_PAIR
    assert auth.LOGIN_ATTEMPTS_IP["198.51.100.1"]["count"] == 3


def test_capacity_preserves_active_records_and_bounds_each_table(clean, monkeypatch):
    monkeypatch.setattr(auth, "_EXACT_ATTEMPT_LIMIT", 2)
    monkeypatch.setattr(auth, "_OVERFLOW_ATTEMPT_SLOTS", 1)
    for i in range(12):
        auth._record_failed_attempt(f"test{i}", _Req(f"192.0.2.{i}"))
    tables = (auth.LOGIN_ATTEMPTS, auth.LOGIN_ATTEMPTS_IP, auth.LOGIN_ATTEMPTS_PAIR)
    assert all(len(table) == 3 and table[0]["count"] == 10 for table in tables)
    auth._clear_rate_limit("test11", _Req("192.0.2.11"))
    assert all(table[0]["count"] == 10 for table in tables)
    with pytest.raises(HTTPException) as exc:
        auth._check_rate_limit("test11", _Req("192.0.2.11"))
    assert exc.value.status_code == 429
    clean["now"] += auth._OVERFLOW_DELAY
    auth._check_rate_limit("unrelated", _Req("192.0.2.99"))
    assert auth.LOGIN_ATTEMPTS["test0"]["count"] == 1
    clean["now"] += max(auth.USER_ATTEMPT_WINDOW, auth.LOCKOUT_BASE) + 1
    auth._check_rate_limit("new", _Req("192.0.2.20"))
    assert all(not table for table in tables)


def test_configured_account_keeps_independent_slowdown_at_capacity(clean, monkeypatch):
    monkeypatch.setattr(auth, "_EXACT_ATTEMPT_LIMIT", 1)
    auth._record_failed_attempt("unknown", _Req("192.0.2.1"))
    monkeypatch.setattr(auth, "load_auth_config", lambda: {"users": {"configured": {"role": "user"}}})
    monkeypatch.setattr(auth, "_verify_password", lambda *_: False)
    monkeypatch.setattr(auth, "audit", lambda *_a, **_kw: None)
    for i in range(12):
        clean["now"] += auth.SLOWDOWN_MAX
        with pytest.raises(HTTPException) as failure:
            auth._authenticate("configured", "test", _Req(f"192.0.2.{20 + i}"))
        assert failure.value.status_code == 401
    assert auth.LOGIN_ATTEMPTS["configured"]["next_ts"] == clean["now"] + auth.SLOWDOWN_MAX
    clean["now"] += auth._OVERFLOW_DELAY
    with pytest.raises(HTTPException) as failure:
        auth._check_rate_limit("configured", _Req("192.0.2.210"))
    assert failure.value.status_code == 429


def test_ip_enumeration_still_hard_locks_the_ip(clean):
    for i in range(auth.MAX_ATTEMPTS_IP):
        _fail(f"user{i}", "198.51.100.7")
    with pytest.raises(HTTPException) as ei:
        auth._check_rate_limit("someone", _Req("198.51.100.7"))
    assert "登录尝试过多" in ei.value.detail


def test_unknown_username_is_not_written_to_audit_verbatim(tmp_path, monkeypatch):
    """v1.15.3(11-10 审查 P3):不存在的用户名只记摘要,不原样进审计。"""
    monkeypatch.setattr(auth, "AUTH_FILE", tmp_path / ".fc_auth.json")
    cfg = {"users": {"admin": {"hash": auth._hash_password_bcrypt("right-password-1"), "algo": "bcrypt",
                               "prehash": "sha256"}}}
    auth.save_auth_config(str(tmp_path / ".fc_auth.json"), cfg)
    seen = []
    monkeypatch.setattr(auth, "audit", lambda user, action, **k: seen.append((user, action, k.get("ok"))))
    with pytest.raises(HTTPException):
        auth._authenticate("My$ecretPass", "x", _Req("198.51.100.1"))
    with pytest.raises(HTTPException):
        auth._authenticate("admin", "wrong-password", _Req("198.51.100.2"))
    assert seen[0][0].startswith("未知用户名#") and "Secret" not in seen[0][0] and "$" not in seen[0][0]
    assert seen[0][0] == auth._unknown_username_tag("my$ecretpass ")
    assert seen[1][0] == "admin"

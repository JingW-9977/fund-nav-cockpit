"""v1.15.3(11-10 审查 P2):admin 初始密码写进 0600 文件,控制台 / 日志不出现明文;改密后删除。"""
import pytest

from web import auth

from tests.test_change_password import _MockReq


@pytest.fixture()
def fresh_auth(tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "AUTH_FILE", tmp_path / ".fc_auth.json")
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path / "sessions")
    (tmp_path / "sessions").mkdir()
    monkeypatch.setattr(auth, "audit", lambda *a, **k: None)
    auth.LOGIN_ATTEMPTS.clear()
    auth.LOGIN_ATTEMPTS_IP.clear()
    auth.LOGIN_ATTEMPTS_PAIR.clear()
    yield tmp_path
    auth.LOGIN_ATTEMPTS.clear()
    auth.LOGIN_ATTEMPTS_IP.clear()
    auth.LOGIN_ATTEMPTS_PAIR.clear()


def _password_from_file(path):
    first = path.read_text(encoding="utf-8").splitlines()[0]
    return first.split(": ", 1)[1]


def test_bootstrap_writes_password_file_not_stderr(fresh_auth, capsys, caplog):
    cfg = auth.load_auth_config()
    assert "admin" in cfg["users"]
    pw_file = auth.initial_password_file()
    assert pw_file.parent == fresh_auth
    assert (pw_file.stat().st_mode & 0o777) == 0o600
    password = _password_from_file(pw_file)
    assert auth._verify_password(password, cfg["users"]["admin"])
    out = capsys.readouterr()
    assert password not in out.err and password not in out.out
    assert str(pw_file) in out.err
    assert all(password not in r.getMessage() for r in caplog.records)


def test_admin_password_change_removes_initial_file(fresh_auth):
    auth.load_auth_config()
    pw_file = auth.initial_password_file()
    password = _password_from_file(pw_file)
    auth.change_user_password("admin", password, "a-brand-new-pass", _MockReq())
    assert not pw_file.exists()


def test_delivery_failure_leaves_auth_file_untouched(fresh_auth, monkeypatch):
    def boom(*a, **k):
        raise OSError("磁盘写不进")
    monkeypatch.setattr(auth.os, "open", boom)
    with pytest.raises(OSError):
        auth.load_auth_config()
    assert not auth.AUTH_FILE.exists(), "密码没交付出去就不保存账号表,避免锁死"



def test_short_write_or_fsync_failure_does_not_deliver(fresh_auth, monkeypatch):
    """Review R1:密码没写全 / 没刷下盘不算交付,账号表不保存、不留残缺文件。"""
    def failing_fsync(fd):
        raise OSError("模拟刷盘失败")
    monkeypatch.setattr(auth.os, "fsync", failing_fsync)
    with pytest.raises(OSError):
        auth.load_auth_config()
    assert not auth.AUTH_FILE.exists()
    assert not auth.initial_password_file().exists()
    assert not list(fresh_auth.glob(".fc_initial_admin_password*"))

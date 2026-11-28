"""v1.9.0 scripts/create_user.py:slug 校验 / 大小写不敏感唯一 / 拒绝覆盖 / 建数据目录。"""
import pytest

from core import config
from core.config import load_auth_config, save_auth_config
from scripts import create_user


@pytest.fixture
def env(tmp_path, monkeypatch):
    auth_file = tmp_path / ".fc_auth.json"
    save_auth_config(str(auth_file), {"users": {"admin": {"hash": "h", "role": "admin"}}})
    monkeypatch.setattr(create_user, "AUTH_FILE", auth_file)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)  # UserStore 数据目录落 tmp
    monkeypatch.setenv("PW", "new-user-password-1")
    return auth_file, tmp_path


def test_creates_user_with_dir(env):
    auth_file, tmp_path = env
    assert create_user.main(["--user", "alice", "--password-env", "PW"]) == 0
    users = load_auth_config(str(auth_file), {})["users"]
    assert users["alice"]["role"] == "user"
    assert users["alice"]["algo"] == "bcrypt" and users["alice"]["prehash"] == "sha256"
    assert (tmp_path / "users" / "alice").is_dir()
    assert users["admin"]["role"] == "admin"  # 既有账号不动


def test_admin_role_flag(env):
    auth_file, _ = env
    assert create_user.main(["--user", "boss", "--role", "admin", "--password-env", "PW"]) == 0
    assert load_auth_config(str(auth_file), {})["users"]["boss"]["role"] == "admin"


def test_refuses_existing_account(env):
    with pytest.raises(SystemExit) as ei:
        create_user.main(["--user", "admin", "--password-env", "PW"])
    assert "拒绝覆盖" in str(ei.value)


def test_refuses_case_collision(env):
    with pytest.raises(SystemExit) as ei:
        create_user.main(["--user", "Admin", "--password-env", "PW"])
    assert "大小写" in str(ei.value)


@pytest.mark.parametrize("bad", ["a/b", "..", "含中文", "-lead", "x" * 33])
def test_refuses_unsafe_slug(env, bad):
    with pytest.raises(SystemExit):
        create_user.main(["--user", bad, "--password-env", "PW"])


def test_short_password_rejected(env, monkeypatch):
    monkeypatch.setenv("PW", "short")
    with pytest.raises(SystemExit) as ei:
        create_user.main(["--user", "alice", "--password-env", "PW"])
    assert "至少 8 位" in str(ei.value)


# ── v1.14.1:整表「读 — 改 — 写」持认证文件锁、锁内重读 ─────────────────────────

def _other_writer_during_password_entry(monkeypatch, auth_file, mutate):
    """模拟「管理员敲密码期间,另一个写者改了账号表」。"""
    real_read = create_user._read_password

    def _typing(env_name):
        current = load_auth_config(str(auth_file), {})
        mutate(current["users"])
        save_auth_config(str(auth_file), current)
        return real_read(env_name)

    monkeypatch.setattr(create_user, "_read_password", _typing)


def test_changes_made_while_typing_the_password_survive(env, monkeypatch):
    """敲密码期间网页端有人改了密码:开户不能拿敲密码前读到的旧表把它盖回去。"""
    auth_file, _ = env
    _other_writer_during_password_entry(
        monkeypatch, auth_file,
        lambda users: users.__setitem__("admin", {"hash": "changed-meanwhile", "role": "admin"}))

    assert create_user.main(["--user", "alice", "--password-env", "PW"]) == 0

    users = load_auth_config(str(auth_file), {})["users"]
    assert users["admin"]["hash"] == "changed-meanwhile"
    assert users["alice"]["role"] == "user"


def test_same_name_created_while_typing_the_password_is_not_overwritten(env, monkeypatch):
    """敲密码期间同名账号已在别处建好:锁内重新查重并拒绝,不覆盖对方建的账号。"""
    auth_file, _ = env
    elsewhere = {"hash": "created-elsewhere", "role": "admin"}
    _other_writer_during_password_entry(
        monkeypatch, auth_file, lambda users: users.__setitem__("alice", dict(elsewhere)))

    with pytest.raises(SystemExit) as ei:
        create_user.main(["--user", "alice", "--password-env", "PW"])

    assert "拒绝覆盖" in str(ei.value)
    assert load_auth_config(str(auth_file), {})["users"]["alice"] == elsewhere


@pytest.mark.parametrize("raw", ["{坏的 json", '["不是对象"]', '{"_auth_versions": {}}', '{"users": 5}'])
def test_refuses_corrupt_auth_file_without_rewriting(env, raw):
    """v1.15.3(11-10 审查 P2):认证文件读不出 / 结构异常时拒绝,不按空账号表整表写回。"""
    auth_file, _tmp = env
    auth_file.write_text(raw, encoding="utf-8")
    with pytest.raises(SystemExit) as ei:
        create_user.main(["--user", "alice", "--password-env", "PW"])
    assert "拒绝改写" in str(ei.value)
    assert auth_file.read_text(encoding="utf-8") == raw


def test_missing_auth_file_starts_empty(env):
    auth_file, _tmp = env
    auth_file.unlink()
    assert create_user.main(["--user", "alice", "--password-env", "PW"]) == 0
    assert set(load_auth_config(str(auth_file), {})["users"]) == {"alice"}

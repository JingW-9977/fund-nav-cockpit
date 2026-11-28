import os

import pytest

from core.config import load_auth_config, save_auth_config
from scripts import create_readonly_user


def test_refuses_to_overwrite_existing_admin(tmp_path, monkeypatch):
    auth_file = tmp_path / ".fc_auth.json"
    save_auth_config(str(auth_file), {
        "users": {
            "admin": {
                "hash": "hash",
                "algo": "bcrypt",
                "prehash": "sha256",
                "role": "admin",
            }
        }
    })
    monkeypatch.setattr(create_readonly_user, "AUTH_FILE", auth_file)
    monkeypatch.setenv("PW", "readonly-password-1")

    with pytest.raises(SystemExit) as ei:
        create_readonly_user.main(["--user", "admin", "--password-env", "PW"])

    assert "拒绝覆盖" in str(ei.value)
    assert load_auth_config(str(auth_file), {})["users"]["admin"]["role"] == "admin"


def test_updates_existing_readonly_user(tmp_path, monkeypatch):
    auth_file = tmp_path / ".fc_auth.json"
    save_auth_config(str(auth_file), {
        "users": {
            "readonly": {
                "hash": "old-hash",
                "algo": "bcrypt",
                "prehash": "sha256",
                "role": "read_only",
            }
        }
    })
    monkeypatch.setattr(create_readonly_user, "AUTH_FILE", auth_file)
    monkeypatch.setenv("PW", "readonly-password-2")

    assert create_readonly_user.main(["--user", "readonly", "--password-env", "PW"]) == 0

    entry = load_auth_config(str(auth_file), {})["users"]["readonly"]
    assert entry["role"] == "read_only"
    assert entry["hash"] != "old-hash"


def test_password_env_must_exist(monkeypatch):
    monkeypatch.delenv("MISSING_PW", raising=False)

    with pytest.raises(SystemExit) as ei:
        create_readonly_user._read_password("MISSING_PW")

    assert "未设置" in str(ei.value)
    assert os.environ.get("MISSING_PW") is None


def test_rejects_unsafe_slug_username(tmp_path, monkeypatch):
    # codex v1.9.0 P3:非法 slug 只读账号名(如 ro.bad)登录后 current_user_store 会 500,开号即拦
    auth_file = tmp_path / ".fc_auth.json"
    monkeypatch.setattr(create_readonly_user, "AUTH_FILE", auth_file)
    monkeypatch.setenv("PW", "readonly-password-1")
    with pytest.raises(SystemExit) as ei:
        create_readonly_user.main(["--user", "ro.bad", "--password-env", "PW"])
    assert "非法用户名" in str(ei.value)
    assert not auth_file.exists()


def test_rejects_unsafe_slug_owner(tmp_path, monkeypatch):
    auth_file = tmp_path / ".fc_auth.json"
    monkeypatch.setattr(create_readonly_user, "AUTH_FILE", auth_file)
    monkeypatch.setenv("PW", "readonly-password-1")
    with pytest.raises(SystemExit) as ei:
        create_readonly_user.main(["--user", "robot", "--owner", "bad/../name", "--password-env", "PW"])
    assert "非法用户名" in str(ei.value)
    assert not auth_file.exists()


# ── v1.14.1:整表「读 — 改 — 写」持认证文件锁、锁内重读 ─────────────────────────

def _auth_file_with_admin(tmp_path, monkeypatch):
    auth_file = tmp_path / ".fc_auth.json"
    save_auth_config(str(auth_file), {
        "users": {"admin": {"hash": "old", "algo": "bcrypt", "prehash": "sha256", "role": "admin"}}})
    monkeypatch.setattr(create_readonly_user, "AUTH_FILE", auth_file)
    monkeypatch.setenv("PW", "readonly-password-3")
    return auth_file


def _other_writer_during_hashing(monkeypatch, auth_file, mutate):
    """模拟「算密码哈希期间,另一个写者改了账号表」。"""
    def _hash(_password):
        current = load_auth_config(str(auth_file), {})
        mutate(current["users"])
        save_auth_config(str(auth_file), current)
        return "fake-hash"

    monkeypatch.setattr(create_readonly_user, "_hash_password", _hash)


def test_changes_made_while_hashing_survive(tmp_path, monkeypatch):
    auth_file = _auth_file_with_admin(tmp_path, monkeypatch)
    _other_writer_during_hashing(
        monkeypatch, auth_file, lambda users: users["admin"].__setitem__("hash", "changed-meanwhile"))

    assert create_readonly_user.main(["--user", "readonly", "--password-env", "PW"]) == 0

    users = load_auth_config(str(auth_file), {})["users"]
    assert users["admin"]["hash"] == "changed-meanwhile"
    assert users["readonly"]["role"] == "read_only" and users["readonly"]["hash"] == "fake-hash"


def test_account_created_as_normal_user_while_hashing_is_not_downgraded(tmp_path, monkeypatch):
    auth_file = _auth_file_with_admin(tmp_path, monkeypatch)
    elsewhere = {"hash": "created-elsewhere", "algo": "bcrypt", "prehash": "sha256", "role": "user"}
    _other_writer_during_hashing(
        monkeypatch, auth_file, lambda users: users.__setitem__("readonly", dict(elsewhere)))

    with pytest.raises(SystemExit) as ei:
        create_readonly_user.main(["--user", "readonly", "--password-env", "PW"])

    assert "拒绝覆盖" in str(ei.value)
    assert load_auth_config(str(auth_file), {})["users"]["readonly"] == elsewhere


def test_refuses_corrupt_auth_file_without_rewriting(tmp_path, monkeypatch):
    """v1.15.3(11-10 审查 P2):认证文件损坏时拒绝,不按空账号表整表写回。"""
    auth_file = tmp_path / ".fc_auth.json"
    auth_file.write_text("{坏的 json", encoding="utf-8")
    monkeypatch.setattr(create_readonly_user, "AUTH_FILE", auth_file)
    monkeypatch.setenv("PW", "readonly-password-1")
    with pytest.raises(SystemExit) as ei:
        create_readonly_user.main(["--user", "viewer", "--password-env", "PW"])
    assert "拒绝改写" in str(ei.value)
    assert auth_file.read_text(encoding="utf-8") == "{坏的 json"

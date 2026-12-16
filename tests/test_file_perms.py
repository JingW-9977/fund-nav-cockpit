"""v1.6.16(deep-audit)回归:敏感文件落盘权限收紧到 0600(POSIX)。

.fc_auth.json 存 bcrypt 哈希、session 文件存明文 csrf+用户名,旧实现只吃 umask(022 → 0644
世界可读)。收紧到 0600;目录 0700。
"""
import stat
from pathlib import Path

import pytest


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_session_file_is_0600(tmp_path, monkeypatch):
    from web import auth
    monkeypatch.setattr(auth, "SESSION_DIR", tmp_path)
    auth._session_set("tok-abc", {"expires": 9999999999, "user": "admin", "csrf": "secret"})
    files = list(tmp_path.glob("*.json"))
    assert len(files) == 1
    assert _mode(files[0]) == 0o600


def test_auth_config_file_is_0600(tmp_path):
    from core import config
    target = tmp_path / ".fc_auth.json"
    config.save_auth_config(str(target), {"password_hash": "x", "csrf": "y"})
    assert target.exists()
    assert _mode(target) == 0o600


def test_account_files_private_even_with_open_umask(tmp_path, monkeypatch):
    import os
    from core import config
    from core.user_store import UserStore
    from web.services import snapshot_service, ops_service

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    store = UserStore("probe")
    old = os.umask(0o022)
    try:
        with store.lock:
            for _ in range(3):
                store.save_funds([])
            store.save_user_cache({})
        snapshot_service._save_history([], store)
        assert _mode(store.root) == 0o700
        paths = (store.funds_file, store.user_cache_file, store.history_file,
                 store.root / "funds.json.bak", store.root / "funds.json.bak.1")
        assert all(_mode(path) == 0o600 for path in paths)
        ops_service.restore_from_uploaded_bytes("funds.json", store.funds_file.read_bytes(), store)
        assert all(_mode(path) == 0o600 for path in paths)
    finally:
        os.umask(old)


@pytest.mark.parametrize("restore", [False, True])
@pytest.mark.parametrize("failure", [PermissionError, NotImplementedError])
def test_backup_rotation_survives_chmod_failure(tmp_path, monkeypatch, caplog, restore, failure):
    from core import config
    from core.user_store import UserStore
    from web.services import ops_service

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    store = UserStore("probe")
    path = store.funds_file
    bak, older = (path.with_name(path.name + suffix) for suffix in (".bak", ".bak.1"))
    with store.lock:
        store.save_funds([])
        old_bytes = path.read_bytes()
        store.save_funds([{"code": "990886", "shares": "1", "cost": "1", "total_cost": "1"}])
        current_bytes = path.read_bytes()
    assert bak.read_bytes() == old_bytes != current_bytes
    chmod = Path.chmod

    def fail_backup_chmod(self, mode, *, follow_symlinks=True):
        if self in (bak, older):
            assert not follow_symlinks
            raise failure("simulated")
        return chmod(self, mode, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "chmod", fail_backup_chmod)
    if restore:
        ops_service.restore_from_uploaded_bytes("funds.json", old_bytes, store)
    else:
        with store.lock:
            store.save_funds([])
    assert store.load_funds() == []
    assert older.read_bytes() == old_bytes
    assert bak.read_bytes() == current_bytes
    assert _mode(bak) == _mode(path) == 0o600
    assert "备份权限" in caplog.text

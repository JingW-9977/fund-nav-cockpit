"""v1.6.16(deep-audit)回归:敏感文件落盘权限收紧到 0600(POSIX)。

.fc_auth.json 存 bcrypt 哈希、session 文件存明文 csrf+用户名,旧实现只吃 umask(022 → 0644
世界可读)。收紧到 0600;目录 0700。
"""
import stat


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

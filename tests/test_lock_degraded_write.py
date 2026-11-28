"""v1.15.3(11-10 审查 P2):用户资金锁拿不到跨进程文件锁时拒绝写资金与私有缓存。"""
import fcntl

import pytest

from core import config
from core.user_store import UserStore


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    s = UserStore("alice")
    s.ensure_dirs()
    return s


def _break_flock(monkeypatch):
    def boom(fd, op):
        if op & fcntl.LOCK_EX:
            raise OSError("模拟文件锁不可用")
    monkeypatch.setattr(fcntl, "flock", boom)


def test_degraded_lock_refuses_funds_and_cache_writes(store, monkeypatch):
    with store.lock:
        store.save_funds([])
    before = store.funds_file.read_bytes()
    _break_flock(monkeypatch)
    with store.lock:
        assert store.lock.degraded_for_current_thread()
        with pytest.raises(RuntimeError, match="跨进程文件锁没有拿到"):
            store.save_funds([{"code": "000001", "name": "x", "shares": "1", "cost": "1"}])
        with pytest.raises(RuntimeError, match="跨进程文件锁没有拿到"):
            store.save_user_cache({"000001": {}})
    assert store.funds_file.read_bytes() == before, "拒写后盘上文件不变"
    assert not store.user_cache_file.exists()


def test_normal_lock_writes_and_is_not_degraded(store):
    with store.lock:
        assert not store.lock.degraded_for_current_thread()
        store.save_funds([])
        store.save_user_cache({})
    assert store.funds_file.exists() and store.user_cache_file.exists()
    assert not store.lock.degraded_for_current_thread()


def test_new_user_first_write_creates_dir_and_takes_lock(monkeypatch, tmp_path):
    """新用户目录还没建:取锁时退化,写入时建目录补拿跨进程锁后照常写,不误拒。"""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    s = UserStore("bob")
    assert not s.root.exists()
    with s.lock:
        assert s.lock.degraded_for_current_thread()
        s.save_funds([])
        assert not s.lock.degraded_for_current_thread()
    assert s.funds_file.exists()


def test_not_holding_lock_keeps_legacy_behavior(store):
    """没持锁的调用方(测试替身等)不受影响:只拒绝「持锁却退化」的写。"""
    store.save_funds([])
    assert store.funds_file.exists()


# ── 私有缓存损坏:覆盖写前留存原件(11-10 审查 P2)────────────────────────────
def test_unreadable_user_cache_is_preserved_before_overwrite(store):
    store.user_cache_file.write_text("{坏的 json", encoding="utf-8")
    assert store.load_user_cache() == {}          # 读照旧按空处理
    with store.lock:
        store.save_user_cache({"000001": {}})
    kept = list(store.root.glob("user_cache.json.unreadable-*"))
    assert len(kept) == 1 and kept[0].read_text(encoding="utf-8") == "{坏的 json"
    assert store.load_user_cache() == {"000001": {}}


def test_missing_or_valid_user_cache_is_not_preserved(store):
    with store.lock:
        store.save_user_cache({})
        store.save_user_cache({"000001": {}})
    assert not list(store.root.glob("user_cache.json.unreadable-*"))


# ── 认证文件写入前收紧权限(11-10 审查 P2)──────────────────────────────────
def test_save_auth_config_tightens_temp_file_before_first_byte(monkeypatch, tmp_path):
    seen = []
    real = config._atomic_write_json

    def spy(file_path, data, *, mode=None):
        seen.append(mode)
        return real(file_path, data, mode=mode)

    monkeypatch.setattr(config, "_atomic_write_json", spy)
    target = tmp_path / ".fc_auth.json"
    config.save_auth_config(target, {"users": {"alice": {"role": "admin"}}})
    assert seen == [0o600]
    assert (target.stat().st_mode & 0o777) == 0o600

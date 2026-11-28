"""v1.9.0 多用户地基:UserStore 路径/锁/funds IO/user_cache 契约。

全部走 tmp_path + monkeypatch config.DATA_DIR,不碰真实 data/。
"""
from decimal import Decimal
import json
from pathlib import Path

import pytest

from core import config, user_store
from core.user_store import (
    InvalidUsernameError,
    UserStore,
    iter_user_stores,
    validate_username,
)


@pytest.fixture
def tmp_data(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    return tmp_path


class TestValidateUsername:
    @pytest.mark.parametrize("name", ["admin", "a", "A1", "jing_w", "user-2", "x" * 32, "9lives"])
    def test_accepts_path_safe_slugs(self, name):
        assert validate_username(name) == name

    @pytest.mark.parametrize(
        "name",
        ["", ".", "..", "a/b", "a\\b", "-lead", "_lead", "含中文", "a b", "x" * 33, None, 42, "a.b"],
    )
    def test_rejects_unsafe(self, name):
        with pytest.raises(InvalidUsernameError):
            validate_username(name)

    def test_store_ctor_validates(self, tmp_data):
        with pytest.raises(InvalidUsernameError):
            UserStore("../escape")


class TestPathsAndLocks:
    def test_paths_under_users_root(self, tmp_data):
        s = UserStore("admin")
        assert s.root == tmp_data / "users" / "admin"
        assert s.funds_file == s.root / "funds.json"
        assert s.history_file == s.root / ".fc_portfolio_history.json"
        assert s.user_cache_file == s.root / "user_cache.json"

    def test_lock_registry_same_path_same_object(self, tmp_data):
        a, b = UserStore("admin"), UserStore("admin")
        assert a.lock is b.lock  # RLock 重入语义跨实例成立的前提
        assert UserStore("other").lock is not a.lock

    def test_lock_reentrant(self, tmp_data):
        """v1.9.23 P2#6:原用例只有「不死锁即通过」,零断言 —— 换成锁死可观测不变量。

        深度计数与 flock 句柄是重入正确性的真身:内层退出**不**能提前放 flock(否则跨进程
        互斥在事务中途失效),外层退出必须彻底放干净(否则句柄泄漏,cron 进程永远等锁)。
        `_fh` 只断言"退出后为 None":非 POSIX 无 fcntl 时它全程为 None,断言仍成立。
        """
        s = UserStore("admin")
        s.ensure_dirs()
        assert s.lock._depth == 0
        with s.lock:
            assert s.lock._depth == 1
            with s.lock:                  # 同线程重入,不死锁
                assert s.lock._depth == 2
            assert s.lock._depth == 1     # 内层退出只减一层,flock 仍握着
        assert s.lock._depth == 0         # 出栈后彻底释放
        assert s.lock._fh is None         # 跨进程句柄没泄漏


class TestFundsIO:
    def test_roundtrip_decimal(self, tmp_data):
        s = UserStore("admin")
        with s.lock:
            s.save_funds([{"code": "005827", "name": "x", "shares": Decimal("100.00"),
                           "cost": Decimal("1.2345"), "total_cost": Decimal("123.45")}])
        fl = s.load_funds()
        assert fl[0]["shares"] == Decimal("100.00")
        assert isinstance(fl[0]["cost"], Decimal)

    def test_load_missing_returns_empty(self, tmp_data):
        assert UserStore("nobody").load_funds() == []
        assert not (tmp_data / "users" / "nobody").exists()  # 读不落目录

    def test_exists_flag(self, tmp_data):
        s = UserStore("admin")
        assert not s.exists()
        with s.lock:
            s.save_funds([])
        assert s.exists()

    def test_legacy_pending_sell_migrates_per_user(self, tmp_data):
        """pre-1.0 schema 迁移链对 per-user 路径同样生效(load_funds_at 复用同一实现)。"""
        s = UserStore("admin")
        s.ensure_dirs()
        config.save_json_file(
            s.funds_file,
            {"funds": [{"code": "005827", "name": "x", "shares": 1, "cost": 1, "pending_sell": {"sell_shares": 1}}]},
        )
        fl = s.load_funds()
        assert fl[0]["pending_sells"][0]["sell_shares"] == Decimal("1")
        assert "pending_sell" not in fl[0]
        # 1.1 资金迁移必须显式执行；业务读只做内存兼容投影，绝不改盘。
        assert fl[0]["total_cost"] == Decimal("1.00")
        reread = config.load_json_file(s.funds_file, {})
        assert "_schema_version" not in reread
        assert "total_cost" not in reread["funds"][0]
        with pytest.raises(config.FundsMigrationRequiredError):
            s.save_funds(fl)

    def test_total_cost_explicit_migration_is_dry_run_then_backed_up(self, tmp_data):
        from scripts import migrate_total_cost

        s = UserStore("admin")
        s.ensure_dirs()
        original = {
            "_schema_version": "1.0",
            "funds": [{"code": "005827", "name": "x", "shares": "3", "cost": "1.25"}],
        }
        config.save_json_file(s.funds_file, original)
        before = s.funds_file.read_bytes()

        assert migrate_total_cost.main([
            "--data-dir", str(tmp_data), "--user", "admin",
        ]) == 0
        assert s.funds_file.read_bytes() == before
        assert not list(s.root.glob("funds.json.pre-1.1-*.bak"))

        assert migrate_total_cost.main([
            "--data-dir", str(tmp_data), "--user", "admin", "--execute",
        ]) == 0
        migrated = json.loads(s.funds_file.read_text(encoding="utf-8"))
        assert migrated["_schema_version"] == "1.1"
        assert migrated["funds"][0]["total_cost"] == "3.75000000"
        backups = list(s.root.glob("funds.json.pre-1.1-*.bak"))
        assert len(backups) == 1 and backups[0].read_bytes() == before
        # 回读已迁移文件时幂等跳过，不产生第二份备份。
        assert migrate_total_cost.main([
            "--data-dir", str(tmp_data), "--user", "admin", "--execute",
        ]) == 0
        assert list(s.root.glob("funds.json.pre-1.1-*.bak")) == backups

    def test_total_cost_migration_handles_zero_tiny_and_realistic_rows(self, tmp_data):
        """零份额缺 cost 可迁；0E-8 回读与极小合法成本均使用落盘规范形态。"""
        from scripts import migrate_total_cost

        s = UserStore("admin")
        s.ensure_dirs()
        original = {
            "_schema_version": "1.0",
            "funds": [
                {"code": "000001", "name": "自选", "shares": "0", "history": []},
                {"code": "000002", "name": "清仓", "shares": "0", "cost": "0",
                 "created": "2026-01-01", "user_tags": ["观察"]},
                {"code": "000003", "name": "微仓", "shares": "0.001",
                 "cost": "0.00001", "history": [{"type": "buy", "shares": "0.001",
                                                    "nav": "0.00001", "date": "2026-01-01"}]},
            ],
        }
        config.save_json_file(s.funds_file, original)

        assert migrate_total_cost.main([
            "--data-dir", str(tmp_data), "--user", "admin", "--execute",
        ]) == 0
        rows = json.loads(s.funds_file.read_text(encoding="utf-8"))["funds"]
        assert [row["total_cost"] for row in rows] == [
            "0.00000000", "0.00000000", "0.00000001",
        ]
        assert "cost" not in rows[0]
        assert rows[1]["user_tags"] == ["观察"]

    def test_total_cost_migration_restores_original_after_verify_failure(
            self, tmp_data, monkeypatch):
        from scripts import migrate_total_cost

        s = UserStore("admin")
        s.ensure_dirs()
        original = {
            "_schema_version": "1.0",
            "funds": [{"code": "005827", "shares": "3", "cost": "1.25"}],
        }
        config.save_json_file(s.funds_file, original)
        before = s.funds_file.read_bytes()
        real_save = config.save_json_file

        def corrupt_after_write(path, payload):
            real_save(path, payload)
            path.write_text('{"_schema_version":"1.1","funds":[]}', encoding="utf-8")

        monkeypatch.setattr(config, "save_json_file", corrupt_after_write)
        assert migrate_total_cost.main([
            "--data-dir", str(tmp_data), "--user", "admin", "--execute",
        ]) == 1
        assert s.funds_file.read_bytes() == before
        backups = list(s.root.glob("funds.json.pre-1.1-*.bak"))
        assert len(backups) == 1 and backups[0].read_bytes() == before

    def test_save_rotates_backup(self, tmp_data):
        s = UserStore("admin")
        with s.lock:
            s.save_funds([{"code": "1", "name": "a", "shares": 1, "cost": 1, "total_cost": 1}])
            s.save_funds([{"code": "2", "name": "b", "shares": 1, "cost": 1, "total_cost": 1}])
        assert s.funds_file.with_name("funds.json.bak").exists()

    def test_isolation_between_users(self, tmp_data):
        a, b = UserStore("alice"), UserStore("bob")
        with a.lock:
            a.save_funds([{"code": "005827", "name": "x", "shares": 1, "cost": 1, "total_cost": 1}])
        assert b.load_funds() == []
        assert a.load_funds()[0]["code"] == "005827"


class TestUserCache:
    def test_roundtrip(self, tmp_data):
        s = UserStore("admin")
        with s.lock:
            s.save_user_cache({"005827": {"buy_ljjz_map": {"2026-01-01": 1.5}}})
        assert s.load_user_cache()["005827"]["buy_ljjz_map"]["2026-01-01"] == 1.5

    def test_missing_or_malformed_returns_empty(self, tmp_data):
        s = UserStore("admin")
        assert s.load_user_cache() == {}
        s.ensure_dirs()
        s.user_cache_file.write_text("[1,2]", encoding="utf-8")
        assert s.load_user_cache() == {}
        s.user_cache_file.write_text("{\"funds\": 3}", encoding="utf-8")
        assert s.load_user_cache() == {}

    def test_schema_version_written(self, tmp_data):
        s = UserStore("admin")
        with s.lock:
            s.save_user_cache({})
        raw = config.load_json_file(s.user_cache_file, {})
        assert raw["_schema_version"] == user_store.USER_CACHE_SCHEMA_VERSION


class TestIterUserStores:
    def test_empty_when_no_root(self, tmp_data):
        assert iter_user_stores() == []

    def test_sorted_and_skips_invalid(self, tmp_data):
        root = tmp_data / "users"
        for name in ("bob", "alice", ".hidden", "bad name"):
            (root / name).mkdir(parents=True)
        (root / "stray.txt").write_text("x", encoding="utf-8")
        stores = iter_user_stores()
        assert [s.username for s in stores] == ["alice", "bob"]


class TestLegacyGlobalsRemoved:
    """v1.10.18 T57:单用户时代的全局 load_funds / save_funds / load_funds_with_status 已删;
    FUNDS_FILE / FUNDS_LOCK 只留给迁移(migrate_multi_user)与 prune_orphan_cache;
    业务入口 store=None 一律 TypeError(require_store),不再有暗道读写实例级旧文件。"""

    def test_global_wrappers_gone_but_migration_surface_kept(self):
        for name in ("load_funds", "save_funds", "load_funds_with_status"):
            assert not hasattr(config, name), name
        assert isinstance(config.FUNDS_FILE, Path)
        assert isinstance(config.FUNDS_LOCK, config._InterProcessRLock)
        for name in ("load_funds_at", "save_funds_at", "load_funds_with_status_at",
                     "load_funds_raw_with_status_at"):
            assert callable(getattr(config, name)), name

    def test_require_store_fails_closed_on_none(self):
        from core.user_store import require_store
        with pytest.raises(TypeError, match="store 必传"):
            require_store(None)
        s = UserStore("alice")
        assert require_store(s) is s

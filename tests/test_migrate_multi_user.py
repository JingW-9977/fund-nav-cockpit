"""v1.9.0 单用户 → 多用户布局迁移(core/migrate_multi_user.py)契约。

全部走 tmp_path:monkeypatch config.DATA_DIR + CACHE_FILE + 重置 _mem_cache,
不碰真实 data/。
"""
import json
import time
from pathlib import Path

import pytest

from core import config
from core.migrate_multi_user import (
    LEGACY_BAK_SUFFIX,
    MIGRATION_JOURNAL_NAME,
    MigrationError,
    ensure_multi_user_layout,
    read_migration_journal,
)
from core.user_store import UserStore


@pytest.fixture
def tmp_data(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    return tmp_path


def _write_auth(tmp_path, users):
    (tmp_path / ".fc_auth.json").write_text(
        json.dumps({"users": users}), encoding="utf-8")


def _write_legacy_funds(tmp_path, items):
    (tmp_path / "funds.json").write_text(
        json.dumps({"_schema_version": "1.0", "funds": items}, ensure_ascii=False),
        encoding="utf-8")


LEGACY_ITEMS = [
    {"code": "005827", "name": "易方达蓝筹", "shares": "100.00", "cost": "1.2345",
     "strategy": {"anchor": "sh000300", "desc": "沪深300拟合"}},
    {"code": "009860", "name": "银行ETF联接", "shares": "50.00", "cost": "1.0",
     "dca": {"amount": 100, "freq": "weekly"}},
    {"code": "017192", "name": "有色ETF联接", "shares": "10", "cost": "2.0",
     "strategy": {"anchor": ""}},  # 畸形:无有效 anchor → 剥掉不登记
]


class TestNoop:
    def test_no_legacy_returns_none(self, tmp_data):
        assert ensure_multi_user_layout() is None
        assert not (tmp_data / "users").exists()  # 不留副作用

    def test_already_migrated_second_call_noop(self, tmp_data):
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        _write_legacy_funds(tmp_data, LEGACY_ITEMS)
        assert ensure_multi_user_layout() is not None
        assert ensure_multi_user_layout() is None  # legacy 已改名 → no-op


class TestAdminDetection:
    def test_single_admin_detected(self, tmp_data):
        _write_auth(tmp_data, {"admin": {"role": "admin"}, "ro": {"role": "read_only"}})
        _write_legacy_funds(tmp_data, [])
        store = ensure_multi_user_layout()
        assert store.username == "admin"

    def test_legacy_entry_without_role_is_admin(self, tmp_data):
        # 旧账号缺 role 字段 = admin(与 web.auth._normalize_role 同口径)
        _write_auth(tmp_data, {"jing": {"hash": "x"}})
        _write_legacy_funds(tmp_data, [])
        assert ensure_multi_user_layout().username == "jing"

    def test_zero_or_multi_admin_raises(self, tmp_data):
        _write_legacy_funds(tmp_data, [])
        _write_auth(tmp_data, {"a": {"role": "admin"}, "b": {"role": "admin"}})
        with pytest.raises(MigrationError):
            ensure_multi_user_layout()
        _write_auth(tmp_data, {"ro": {"role": "read_only"}})
        with pytest.raises(MigrationError):
            ensure_multi_user_layout()

    def test_missing_auth_file_raises(self, tmp_data):
        _write_legacy_funds(tmp_data, [])
        with pytest.raises(MigrationError):
            ensure_multi_user_layout()

    def test_explicit_username_bypasses_detection(self, tmp_data):
        _write_legacy_funds(tmp_data, [])
        store = ensure_multi_user_layout(username="jing")
        assert store.username == "jing"
        assert store.funds_file.exists()


class TestConflict:
    def test_both_layouts_present_raises(self, tmp_data):
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        _write_legacy_funds(tmp_data, LEGACY_ITEMS)
        s = UserStore("admin")
        s.ensure_dirs()
        s.funds_file.write_text('{"funds": []}', encoding="utf-8")
        with pytest.raises(MigrationError):
            ensure_multi_user_layout()
        # 冲突时绝不动数据
        assert (tmp_data / "funds.json").exists()


class TestFullMigration:
    @pytest.fixture
    def migrated(self, tmp_data):
        from core import anchor_overrides
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        _write_legacy_funds(tmp_data, LEGACY_ITEMS)
        # 组合历史
        (tmp_data / ".fc_portfolio_history.json").write_text(
            '[{"date": "2026-07-01", "total": 1000}]', encoding="utf-8")
        # 全局 cache:市场数据 + 三个用户私有字段
        (tmp_data / "quant_engine_cache.json").write_text(json.dumps({
            "_version": config.CACHE_VERSION,
            "005827": {
                "actual": {"rate": 0.5}, "actual_ts": time.time(),
                "error_history": [{"date": "2026-07-01", "diff": 0.1}],
                "buy_ljjz_map": {"2026-01-01": 1.5},
                "buy_ljjz_info": {"partial": False},
                "intraday_pnl_snapshot": {"date": "20260706", "est_rate": 0.4},
            },
            "009860": {"actual": {"rate": -0.2}},
        }), encoding="utf-8")
        # 既有 override 不被 legacy 覆盖
        anchor_overrides.set_override("017192", {"anchor": "sz399930"})
        store = ensure_multi_user_layout()
        return tmp_data, store, anchor_overrides

    def test_funds_moved_and_strategy_stripped(self, migrated):
        tmp_path, store, _ = migrated
        payload = json.loads(store.funds_file.read_text(encoding="utf-8"))
        codes = [f["code"] for f in payload["funds"]]
        assert codes == ["005827", "009860", "017192"]
        assert all("strategy" not in f for f in payload["funds"])
        assert payload["funds"][1]["dca"] == {"amount": 100, "freq": "weekly"}  # 其余字段原样
        # legacy 改名留底
        assert not (tmp_path / "funds.json").exists()
        assert (tmp_path / ("funds.json" + LEGACY_BAK_SUFFIX)).exists()

    def test_strategies_into_overrides(self, migrated):
        _, _, anchor_overrides = migrated
        table = anchor_overrides.load_overrides()
        assert table["005827"] == {"anchor": "sh000300", "desc": "沪深300拟合"}
        assert table["017192"] == {"anchor": "sz399930"}  # 既有 override 保留,不被 legacy 空锚覆盖
        assert "009860" not in table  # 无 strategy 的不登记

    def test_history_moved(self, migrated):
        tmp_path, store, _ = migrated
        assert json.loads(store.history_file.read_text(encoding="utf-8"))[0]["total"] == 1000
        assert not (tmp_path / ".fc_portfolio_history.json").exists()
        assert (tmp_path / (".fc_portfolio_history.json" + LEGACY_BAK_SUFFIX)).exists()

    def test_cache_private_fields_split(self, migrated):
        _, store, _ = migrated
        # user_cache 拿到三字段
        user_map = store.load_user_cache()
        assert user_map["005827"]["buy_ljjz_map"] == {"2026-01-01": 1.5}
        assert user_map["005827"]["buy_ljjz_info"] == {"partial": False}
        assert user_map["005827"]["intraday_pnl_snapshot"]["est_rate"] == 0.4
        assert "009860" not in user_map  # 无私有字段的不入 user_cache
        # 全局 cache 剥干净,市场数据保留
        cache = config.load_cache()
        assert "buy_ljjz_map" not in cache["005827"]
        assert "buy_ljjz_info" not in cache["005827"]
        assert "intraday_pnl_snapshot" not in cache["005827"]
        assert cache["005827"]["actual"] == {"rate": 0.5}
        assert cache["005827"]["error_history"][0]["diff"] == 0.1

    def test_lifespan_hook_wired(self):
        """web/main.py lifespan 挂了迁移(不真跑 —— TestClient 不带 with 不触发)。"""
        import web.main as m
        assert m.app.router.lifespan_context is not None
        assert "ensure_multi_user_layout" in m._lifespan.__wrapped__.__code__.co_names


# ── v1.10.18 T39:可验证的事务边界 ─────────────────────────────────────────

def _seed_full_legacy(tmp_path):
    """legacy 三件套:funds + 组合历史 + 带私有字段的全局 cache。"""
    _write_auth(tmp_path, {"admin": {"role": "admin"}})
    _write_legacy_funds(tmp_path, LEGACY_ITEMS)
    (tmp_path / ".fc_portfolio_history.json").write_text(
        '[{"date": "2026-07-01", "total": 1000}]', encoding="utf-8")
    (tmp_path / "quant_engine_cache.json").write_text(json.dumps({
        "_version": config.CACHE_VERSION,
        "005827": {"actual": {"rate": 0.5}, "buy_ljjz_map": {"2026-01-01": 1.5}},
    }), encoding="utf-8")


def _journal(tmp_path):
    return json.loads((tmp_path / MIGRATION_JOURNAL_NAME).read_text(encoding="utf-8"))


HISTORY_BAK = ".fc_portfolio_history.json" + LEGACY_BAK_SUFFIX


class TestTransactionBoundary:
    def test_full_run_writes_done_journal_with_verify_report(self, tmp_data):
        _seed_full_legacy(tmp_data)
        store = ensure_multi_user_layout()
        j = read_migration_journal()
        assert j["status"] == "done" and j["target_user"] == "admin" and j["attempts"] == 1
        assert j["verify"]["ok"] is True
        assert j["verify"]["checks"]["funds"] == {"ok": True, "count": 3, "expected": 3, "strategy_left": 0}
        assert j["verify"]["checks"]["history"]["state"] == "copied"
        assert j["verify"]["checks"]["cache"] == {
            "ok": True, "touched": 1, "global_untouched_version_mismatch": False,
            "leftover_in_global": [], "missing_in_user_cache": []}
        assert j["steps"]["cache"]["fields"] == {"005827": ["buy_ljjz_map"]}
        assert j["steps"]["funds"]["state"] == "written" and len(j["steps"]["funds"]["sha256"]) == 64
        assert len(j["steps"]["history"]["sha256"]) == 64
        assert j["steps"]["commit"]["funds"].endswith("funds.json" + LEGACY_BAK_SUFFIX)
        assert j["steps"]["commit"]["history"].endswith(HISTORY_BAK)
        assert not (tmp_data / "funds.json").exists()
        assert store.history_file.exists()
        assert "finalized_late" not in j

    def test_crash_before_commit_keeps_legacy_and_resumes(self, tmp_data, monkeypatch):
        """step3 炸 → legacy 两文件原样 + 日志 in_progress;重入续跑完成,三件套齐全。
        v1.9.0 版这里 legacy 已改名 → 重入 no-op,历史 / cache 永远补不上(DEEP_READ M14)。"""
        import core.migrate_multi_user as mod
        _seed_full_legacy(tmp_data)
        real_split = mod._split_user_private_cache

        def boom(store):
            raise RuntimeError("boom")

        monkeypatch.setattr(mod, "_split_user_private_cache", boom)
        with pytest.raises(RuntimeError):
            ensure_multi_user_layout()
        assert (tmp_data / "funds.json").exists()                     # 未提交
        assert (tmp_data / ".fc_portfolio_history.json").exists()
        assert UserStore("admin").funds_file.exists()                  # 目标侧未提交副本
        j = _journal(tmp_data)
        assert j["status"] == "in_progress" and j["attempts"] == 1
        assert j["steps"]["history"]["state"] == "copied" and "cache" not in j["steps"]

        monkeypatch.setattr(mod, "_split_user_private_cache", real_split)
        store = ensure_multi_user_layout()
        assert store is not None and store.username == "admin"
        j = _journal(tmp_data)
        assert j["status"] == "done" and j["attempts"] == 2 and j["verify"]["ok"] is True
        assert not (tmp_data / "funds.json").exists()
        assert not (tmp_data / ".fc_portfolio_history.json").exists()
        assert (tmp_data / HISTORY_BAK).exists()
        assert store.load_user_cache()["005827"]["buy_ljjz_map"] == {"2026-01-01": 1.5}
        assert "buy_ljjz_map" not in config.load_cache()["005827"]
        assert ensure_multi_user_layout() is None                      # 幂等
        assert _journal(tmp_data)["status"] == "done"

    def test_crash_between_history_rename_and_funds_rename_resumes(self, tmp_data, monkeypatch):
        """commit 中途:历史已改名、funds 改名前炸 → 续跑识别 committed 历史,只补 funds 改名。"""
        _seed_full_legacy(tmp_data)
        real_rename = Path.rename

        def flaky_rename(self, target):
            if self.name == "funds.json":
                raise OSError("simulated rename failure")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", flaky_rename)
        with pytest.raises(OSError):
            ensure_multi_user_layout()
        assert (tmp_data / "funds.json").exists()
        assert not (tmp_data / ".fc_portfolio_history.json").exists()
        assert (tmp_data / HISTORY_BAK).exists()
        j = _journal(tmp_data)
        assert j["status"] == "in_progress" and j["steps"]["commit"]["history"].endswith(HISTORY_BAK)
        assert "funds" not in j["steps"]["commit"]

        monkeypatch.setattr(Path, "rename", real_rename)
        store = ensure_multi_user_layout()
        j = _journal(tmp_data)
        assert j["status"] == "done" and j["verify"]["ok"] is True
        assert j["verify"]["checks"]["history"]["state"] == "committed"
        assert store.history_file.read_bytes() == (tmp_data / HISTORY_BAK).read_bytes()
        assert not (tmp_data / "funds.json").exists()
        assert (tmp_data / ("funds.json" + LEGACY_BAK_SUFFIX)).exists()
        assert j["steps"]["commit"]["history"].endswith(HISTORY_BAK)   # 上次的留底路径带进本次日志

    def test_history_recopied_from_bak_when_target_copy_lost(self, tmp_data, monkeypatch):
        """上次已把 legacy 历史改名、目标侧拷贝却丢了 → 续跑从留底重拷,不能当 skipped 直接提交。"""
        _seed_full_legacy(tmp_data)
        real_rename = Path.rename

        def flaky_rename(self, target):
            if self.name == "funds.json":
                raise OSError("simulated rename failure")
            return real_rename(self, target)

        monkeypatch.setattr(Path, "rename", flaky_rename)
        with pytest.raises(OSError):
            ensure_multi_user_layout()
        monkeypatch.setattr(Path, "rename", real_rename)
        UserStore("admin").history_file.unlink()
        store = ensure_multi_user_layout()
        j = _journal(tmp_data)
        assert j["status"] == "done" and j["verify"]["ok"] is True
        assert j["verify"]["checks"]["history"]["state"] == "committed"
        assert store.history_file.read_bytes() == (tmp_data / HISTORY_BAK).read_bytes()
        assert j["steps"]["commit"]["history"].endswith(HISTORY_BAK)

    def test_verify_failure_blocks_commit_then_resume_succeeds(self, tmp_data, monkeypatch):
        """全局 cache 拆分没落盘(save_cache 吞异常不抛)→ 校验不过 → 不 commit;修好后续跑成功。"""
        _seed_full_legacy(tmp_data)
        real_save = config.save_cache
        monkeypatch.setattr(config, "save_cache", lambda data: None)
        with pytest.raises(MigrationError, match="校验未通过"):
            ensure_multi_user_layout()
        assert (tmp_data / "funds.json").exists()                     # 未提交
        assert (tmp_data / ".fc_portfolio_history.json").exists()
        j = _journal(tmp_data)
        assert j["status"] == "in_progress" and j["verify"]["ok"] is False
        assert j["verify"]["checks"]["cache"]["leftover_in_global"] == ["005827"]
        assert j["verify"]["checks"]["funds"]["ok"] and j["verify"]["checks"]["history"]["ok"]

        monkeypatch.setattr(config, "save_cache", real_save)
        store = ensure_multi_user_layout()
        assert store is not None
        j = _journal(tmp_data)
        assert j["status"] == "done" and j["verify"]["ok"] is True and j["attempts"] == 2
        assert "buy_ljjz_map" not in json.loads(
            (tmp_data / "quant_engine_cache.json").read_text(encoding="utf-8"))["005827"]
        assert store.load_user_cache()["005827"]["buy_ljjz_map"] == {"2026-01-01": 1.5}

    def test_funds_non_list_refused_by_verify(self, tmp_data):
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        (tmp_data / "funds.json").write_text(
            json.dumps({"_schema_version": "1.0", "funds": 42}), encoding="utf-8")
        with pytest.raises(MigrationError, match="校验未通过"):
            ensure_multi_user_layout()
        assert (tmp_data / "funds.json").exists()
        assert _journal(tmp_data)["verify"]["checks"]["funds"] == {"ok": False, "reason": "目标 funds 非数组"}

    def test_corrupt_legacy_refused_without_touching_anything(self, tmp_data):
        """v1.9.0 版 load_json_file 把解码失败折叠成 {},损坏文件会被当空持仓搬走。"""
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        (tmp_data / "funds.json").write_text("{not json", encoding="utf-8")
        with pytest.raises(MigrationError, match="无法读取"):
            ensure_multi_user_layout()
        assert (tmp_data / "funds.json").read_text(encoding="utf-8") == "{not json"
        assert not (tmp_data / "users").exists()
        assert not (tmp_data / MIGRATION_JOURNAL_NAME).exists()
        (tmp_data / "funds.json").write_text("[1, 2]", encoding="utf-8")
        with pytest.raises(MigrationError, match="根不是对象"):
            ensure_multi_user_layout()

    def test_conflict_with_done_journal_still_raises(self, tmp_data):
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        _write_legacy_funds(tmp_data, LEGACY_ITEMS)
        s = UserStore("admin")
        s.ensure_dirs()
        s.funds_file.write_text('{"funds": []}', encoding="utf-8")
        (tmp_data / MIGRATION_JOURNAL_NAME).write_text(
            json.dumps({"schema": 1, "status": "done", "target_user": "admin"}), encoding="utf-8")
        with pytest.raises(MigrationError, match="布局冲突"):
            ensure_multi_user_layout()
        assert (tmp_data / "funds.json").exists()
        assert s.funds_file.read_text(encoding="utf-8") == '{"funds": []}'

    def test_in_progress_journal_for_other_user_raises(self, tmp_data):
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        _write_legacy_funds(tmp_data, LEGACY_ITEMS)
        (tmp_data / MIGRATION_JOURNAL_NAME).write_text(
            json.dumps({"schema": 1, "status": "in_progress", "target_user": "someone", "steps": {}}),
            encoding="utf-8")
        with pytest.raises(MigrationError, match="不一致"):
            ensure_multi_user_layout()
        assert not UserStore("admin").funds_file.exists()
        assert (tmp_data / "funds.json").exists()

    def test_corrupt_journal_treated_as_absent(self, tmp_data):
        """日志损坏 + 两布局并存 → 仍拒启(不猜);日志损坏 + 目标不存在 → 正常迁移并重写日志。"""
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        _write_legacy_funds(tmp_data, LEGACY_ITEMS)
        (tmp_data / MIGRATION_JOURNAL_NAME).write_text("garbage", encoding="utf-8")
        s = UserStore("admin")
        s.ensure_dirs()
        s.funds_file.write_text('{"funds": []}', encoding="utf-8")
        with pytest.raises(MigrationError, match="布局冲突"):
            ensure_multi_user_layout()
        s.funds_file.unlink()
        assert ensure_multi_user_layout() is not None
        assert _journal(tmp_data)["status"] == "done"

    def test_stale_in_progress_journal_finalized_on_next_start(self, tmp_data):
        """崩在 funds 改名之后、记 done 之前:legacy 已不在 → 快路径补记 done。"""
        (tmp_data / MIGRATION_JOURNAL_NAME).write_text(
            json.dumps({"schema": 1, "status": "in_progress", "target_user": "admin", "steps": {}}),
            encoding="utf-8")
        assert ensure_multi_user_layout() is None
        j = _journal(tmp_data)
        assert j["status"] == "done" and j["finalized_late"] is True and j["committed_at"]
        assert not (tmp_data / "users").exists()

    def test_preexisting_target_history_not_overwritten(self, tmp_data):
        """首跑时目标侧已有历史:与 v1.9.0 一致不覆盖、legacy 历史不动,日志如实记 skipped。"""
        _seed_full_legacy(tmp_data)
        s = UserStore("admin")
        s.ensure_dirs()
        s.history_file.write_text('[{"date": "2026-08-01", "total": 5}]', encoding="utf-8")
        store = ensure_multi_user_layout()
        assert store.history_file.read_text(encoding="utf-8") == '[{"date": "2026-08-01", "total": 5}]'
        assert (tmp_data / ".fc_portfolio_history.json").exists()
        j = _journal(tmp_data)
        assert j["status"] == "done" and j["steps"]["history"]["state"] == "skipped_target_exists"
        assert "history" not in j["steps"]["commit"]
        assert not (tmp_data / "funds.json").exists()

    def test_existing_bak_not_overwritten(self, tmp_data):
        _write_auth(tmp_data, {"admin": {"role": "admin"}})
        _write_legacy_funds(tmp_data, LEGACY_ITEMS)
        old_bak = tmp_data / ("funds.json" + LEGACY_BAK_SUFFIX)
        old_bak.write_text("old bak", encoding="utf-8")
        assert ensure_multi_user_layout() is not None
        assert old_bak.read_text(encoding="utf-8") == "old bak"
        bak = Path(_journal(tmp_data)["steps"]["commit"]["funds"])
        assert bak != old_bak and bak.exists() and bak.name.startswith("funds.json" + LEGACY_BAK_SUFFIX + ".")


# ── Review R1 P0:cache 拆分事务顺序;P2-1:目标副本指纹 ────────────────────────

class TestCacheSplitTransaction:
    def test_user_cache_write_failure_then_resume_keeps_private_fields(self, tmp_data, monkeypatch):
        """P0 复现:v1.9.0 顺序先剥全局再写 user_cache,user_cache 首写失败 → 续跑时全局已无字段 → 永久丢。
        现在先写 user_cache 并回读、再剥全局:首写失败时全局分毫未动,续跑照常搬走。"""
        _seed_full_legacy(tmp_data)
        real = UserStore.save_user_cache
        calls = {"n": 0}

        def flaky(self, funds_map):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
            return real(self, funds_map)

        monkeypatch.setattr(UserStore, "save_user_cache", flaky)
        with pytest.raises(OSError):
            ensure_multi_user_layout()
        global_raw = json.loads((tmp_data / "quant_engine_cache.json").read_text(encoding="utf-8"))
        assert global_raw["005827"]["buy_ljjz_map"] == {"2026-01-01": 1.5}     # 全局分毫未动
        assert (tmp_data / "funds.json").exists()                               # 未提交
        assert _journal(tmp_data)["status"] == "in_progress"

        store = ensure_multi_user_layout()
        j = _journal(tmp_data)
        assert j["status"] == "done" and j["verify"]["ok"] is True
        assert store.load_user_cache()["005827"]["buy_ljjz_map"] == {"2026-01-01": 1.5}
        global_raw = json.loads((tmp_data / "quant_engine_cache.json").read_text(encoding="utf-8"))
        assert "buy_ljjz_map" not in global_raw["005827"] and global_raw["005827"]["actual"] == {"rate": 0.5}
        assert j["steps"]["cache"]["fields"] == {"005827": ["buy_ljjz_map"]}

    def test_user_cache_readback_missing_field_aborts_before_touching_global(self, tmp_data, monkeypatch):
        _seed_full_legacy(tmp_data)
        monkeypatch.setattr(UserStore, "save_user_cache", lambda self, m: None)      # 静默不落盘
        with pytest.raises(MigrationError, match="回读缺私有字段"):
            ensure_multi_user_layout()
        global_raw = json.loads((tmp_data / "quant_engine_cache.json").read_text(encoding="utf-8"))
        assert "buy_ljjz_map" in global_raw["005827"]
        assert (tmp_data / "funds.json").exists()

    def test_old_version_global_cache_private_fields_still_migrated(self, tmp_data):
        """P0 同类:旧版本全局 cache 经 load_cache 会被清空成新版本空表 → 私有字段看不见、随后整体重建时丢。
        现在直接读原始文档:字段进 user_cache;全局文件不动(运行时对它整体丢弃)。"""
        _seed_full_legacy(tmp_data)
        (tmp_data / "quant_engine_cache.json").write_text(json.dumps({
            "_version": "0.1",
            "005827": {"actual": {"rate": 0.5}, "buy_ljjz_map": {"2026-01-01": 1.5},
                       "intraday_pnl_snapshot": {"date": "20260706", "est_rate": 0.4}},
        }), encoding="utf-8")
        before = (tmp_data / "quant_engine_cache.json").read_bytes()
        store = ensure_multi_user_layout()
        j = _journal(tmp_data)
        assert j["status"] == "done" and j["verify"]["ok"] is True
        assert j["verify"]["checks"]["cache"]["global_untouched_version_mismatch"] is True
        um = store.load_user_cache()["005827"]
        assert um["buy_ljjz_map"] == {"2026-01-01": 1.5} and um["intraday_pnl_snapshot"]["est_rate"] == 0.4
        assert (tmp_data / "quant_engine_cache.json").read_bytes() == before        # 全局文件原样

    def test_global_strip_failure_is_caught_by_verify_and_resume_completes(self, tmp_data, monkeypatch):
        """save_cache 吞异常:user_cache 已写好,全局没剥 → 校验拦下不提交;续跑再剥。"""
        _seed_full_legacy(tmp_data)
        real_save = config.save_cache
        monkeypatch.setattr(config, "save_cache", lambda data: None)
        with pytest.raises(MigrationError, match="校验未通过"):
            ensure_multi_user_layout()
        assert UserStore("admin").load_user_cache()["005827"]["buy_ljjz_map"] == {"2026-01-01": 1.5}
        monkeypatch.setattr(config, "save_cache", real_save)
        assert ensure_multi_user_layout() is not None
        assert "buy_ljjz_map" not in json.loads(
            (tmp_data / "quant_engine_cache.json").read_text(encoding="utf-8"))["005827"]


class TestTargetCopyFingerprint:
    def _crash_before_cache_step(self, monkeypatch):
        import core.migrate_multi_user as mod

        def boom(store):
            raise RuntimeError("boom")

        monkeypatch.setattr(mod, "_split_user_private_cache", boom)

    def test_resume_refuses_to_overwrite_manually_edited_target_funds(self, tmp_data, monkeypatch):
        """P2-1:半途拒启后运维手改了目标侧 funds.json → 续跑不得静默覆盖。"""
        import core.migrate_multi_user as mod
        _seed_full_legacy(tmp_data)
        real_split = mod._split_user_private_cache
        self._crash_before_cache_step(monkeypatch)
        with pytest.raises(RuntimeError):
            ensure_multi_user_layout()
        target = UserStore("admin").funds_file
        edited = json.loads(target.read_text(encoding="utf-8"))
        edited["funds"][0]["name"] = "人工改过"
        target.write_text(json.dumps(edited, ensure_ascii=False), encoding="utf-8")
        monkeypatch.setattr(mod, "_split_user_private_cache", real_split)
        with pytest.raises(MigrationError, match="与上次未提交副本不一致"):
            ensure_multi_user_layout()
        assert json.loads(target.read_text(encoding="utf-8"))["funds"][0]["name"] == "人工改过"   # 没被覆盖
        assert (tmp_data / "funds.json").exists()                                                 # legacy 原样

    def test_resume_overwrites_only_when_target_equals_last_copy(self, tmp_data, monkeypatch):
        import core.migrate_multi_user as mod
        _seed_full_legacy(tmp_data)
        real_split = mod._split_user_private_cache
        self._crash_before_cache_step(monkeypatch)
        with pytest.raises(RuntimeError):
            ensure_multi_user_layout()
        monkeypatch.setattr(mod, "_split_user_private_cache", real_split)
        store = ensure_multi_user_layout()
        assert store is not None and _journal(tmp_data)["status"] == "done"

    def test_resume_refuses_manually_edited_target_history(self, tmp_data, monkeypatch):
        import core.migrate_multi_user as mod
        _seed_full_legacy(tmp_data)
        real_split = mod._split_user_private_cache
        self._crash_before_cache_step(monkeypatch)
        with pytest.raises(RuntimeError):
            ensure_multi_user_layout()
        UserStore("admin").history_file.write_text('[{"date": "2026-07-01", "total": 999}]', encoding="utf-8")
        monkeypatch.setattr(mod, "_split_user_private_cache", real_split)
        with pytest.raises(MigrationError, match="与上次未提交副本不一致"):
            ensure_multi_user_layout()
        assert (tmp_data / ".fc_portfolio_history.json").exists()      # legacy 历史原样

    def test_refusal_keeps_journal_record_so_reverting_target_unblocks(self, tmp_data, monkeypatch):
        """指纹核对拒启时日志各步记录必须保留(续跑把上次 steps 带着走),人工还原目标文件后能继续。"""
        import core.migrate_multi_user as mod
        _seed_full_legacy(tmp_data)
        real_split = mod._split_user_private_cache
        self._crash_before_cache_step(monkeypatch)
        with pytest.raises(RuntimeError):
            ensure_multi_user_layout()
        target = UserStore("admin").funds_file
        original = target.read_bytes()
        target.write_text('{"funds": []}', encoding="utf-8")
        monkeypatch.setattr(mod, "_split_user_private_cache", real_split)
        with pytest.raises(MigrationError, match="不一致"):
            ensure_multi_user_layout()
        assert len(_journal(tmp_data)["steps"]["funds"]["sha256"]) == 64      # 记录没被抹掉
        target.write_bytes(original)                                           # 人工还原成上次副本
        assert ensure_multi_user_layout() is not None
        assert _journal(tmp_data)["status"] == "done"


class TestFinalConsistencyFixes:
    def test_funds_copy_written_as_hashed_bytes_no_crlf(self, tmp_data, monkeypatch):
        """P2-1:被哈希的字节 = 落盘的字节。文本模式在 Windows 会写成 CRLF,让指纹永远对不上、迁移恒拒启。
        Linux 文本模式本来就是 LF,所以再钉一条:funds 副本**不得**走 config.save_json_file(R4 P3-5)。"""
        import core.migrate_multi_user as mod
        _seed_full_legacy(tmp_data)
        real_save = config.save_json_file

        def guarded(path, data, **kwargs):
            assert Path(path).name != "funds.json", f"funds 副本不得走文本模式 save_json_file: {path}"
            return real_save(path, data, **kwargs)

        monkeypatch.setattr(config, "save_json_file", guarded)
        store = ensure_multi_user_layout()
        raw = store.funds_file.read_bytes()
        assert b"\r\n" not in raw
        j = _journal(tmp_data)
        assert mod._sha256_bytes(raw) == j["steps"]["funds"]["sha256"]
        payload = json.loads(raw.decode("utf-8"))
        assert [f["code"] for f in payload["funds"]] == ["005827", "009860", "017192"]
        assert all("strategy" not in f for f in payload["funds"])
        assert not store.funds_file.with_name("funds.json.migrating.tmp").exists()

    def test_second_migration_keeps_previous_done_journal(self, tmp_data):
        """P3-4:日志是可查证据 —— 再来一轮迁移(legacy 重新出现)时旧 done 日志加时间戳留底,不被覆盖。"""
        _seed_full_legacy(tmp_data)
        assert ensure_multi_user_layout() is not None
        first = _journal(tmp_data)
        assert first["status"] == "done"
        # 模拟「删了用户目录后 legacy 又冒出来」:目标侧清空 + 重放 legacy
        import shutil
        shutil.rmtree(tmp_data / "users")
        _write_legacy_funds(tmp_data, LEGACY_ITEMS)
        assert ensure_multi_user_layout() is not None
        kept = sorted(tmp_data.glob(MIGRATION_JOURNAL_NAME + LEGACY_BAK_SUFFIX + "*"))
        assert len(kept) == 1 and json.loads(kept[0].read_text(encoding="utf-8"))["committed_at"] == first["committed_at"]
        assert _journal(tmp_data)["status"] == "done" and _journal(tmp_data)["attempts"] == 1



def test_split_private_fields_from_layout_v6(tmp_data):
    _write_auth(tmp_data, {"admin": {"role": "admin"}})
    _write_legacy_funds(tmp_data, LEGACY_ITEMS)
    config.save_cache({"005827": {
        "actual": {"rate": 0.5},
        "buy_ljjz_map": {"2026-01-01": 1.5},
    }})
    assert not config.CACHE_FILE.exists()
    store = ensure_multi_user_layout()
    raw = config.read_cache_at(config.CACHE_FILE)
    assert raw["005827"]["actual"] == {"rate": 0.5}
    assert "buy_ljjz_map" not in raw["005827"]
    assert store.load_user_cache()["005827"]["buy_ljjz_map"] == {"2026-01-01": 1.5}

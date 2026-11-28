"""v1.9.0 全局手动锚覆盖表(core/anchor_overrides.py):
load 缺失/畸形回空表 + 坏 entry 过滤、set 往返/覆盖/校验、clear 真删/幂等、schema 版本落盘。

全部走 tmp_path + monkeypatch config.DATA_DIR,不碰真实 data/(overrides_file() 动态派生)。
"""
import json
import multiprocessing
from pathlib import Path
import time

import pytest

from core import anchor_overrides, config


def test_restore_auto_is_not_explicit_manual_override():
    sentinel = {"anchor": "__restore_auto__", "restore_auto": True, "request_token": "req-1"}
    assert anchor_overrides.is_restore_auto(sentinel) is True
    assert anchor_overrides.is_explicit_override(sentinel) is False
    assert anchor_overrides.is_explicit_override({"anchor": "sz399986"}) is True


def _concurrent_set_override(data_dir, code, anchor, barrier):
    """子进程写入口：把读盘窗口拉长，未加跨进程锁时两边必然互相覆盖。"""
    config.DATA_DIR = Path(data_dir)
    anchor_overrides._OVERRIDES_LOCKS.clear()
    real_read = anchor_overrides._read_document

    def slow_read(path):
        result = real_read(path)
        if path == anchor_overrides.overrides_file() and result[0] == "ok":
            time.sleep(0.15)
        return result

    anchor_overrides._read_document = slow_read
    barrier.wait(timeout=10)
    anchor_overrides.set_override(code, {"anchor": anchor})


@pytest.fixture
def tmp_data(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    anchor_overrides._WARNED_CORRUPT_PATHS.clear()
    anchor_overrides._WARNED_INCOMPATIBLE_PATHS.clear()
    return tmp_path


def _write_raw(payload):
    anchor_overrides.overrides_file().write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _read_raw():
    return json.loads(anchor_overrides.overrides_file().read_text(encoding="utf-8"))


class TestLoadOverrides:
    def test_missing_file_returns_empty(self, tmp_data):
        assert not anchor_overrides.overrides_file().exists()
        assert anchor_overrides.load_overrides() == {}

    def test_non_dict_root_returns_empty(self, tmp_data):
        _write_raw(["not", "a", "dict"])
        assert anchor_overrides.load_overrides() == {}

    def test_overrides_key_non_dict_returns_empty(self, tmp_data):
        _write_raw({"_schema_version": "1.0", "overrides": ["x"]})
        assert anchor_overrides.load_overrides() == {}
        _write_raw({"_schema_version": "1.0"})   # 缺 overrides 键
        assert anchor_overrides.load_overrides() == {}

    def test_bad_entries_filtered_good_kept(self, tmp_data):
        _write_raw({"_schema_version": "1.0", "overrides": {
            "009860": {"anchor": "sz399986", "desc": "中证银行"},
            "no_anchor": {"desc": "缺 anchor"},
            "empty_anchor": {"anchor": ""},
            "none_anchor": {"anchor": None},
            "not_dict": "sz399986",
        }})
        out = anchor_overrides.load_overrides()
        assert set(out) == {"009860"}   # 坏 entry 全被过滤,不炸
        assert out["009860"] == {"anchor": "sz399986", "desc": "中证银行"}

    def test_corrupt_primary_reads_last_good_backup(self, tmp_data):
        _write_raw({"_schema_version": "1.0", "overrides": {
            "009860": {"anchor": "sz399986"},
        }})
        anchor_overrides.set_override("007474", {"anchor": "sz399006"})
        anchor_overrides.overrides_file().write_text("{broken", encoding="utf-8")

        assert anchor_overrides.load_overrides() == {
            "009860": {"anchor": "sz399986"},
        }

    def test_corrupt_primary_without_backup_refuses_write(self, tmp_data):
        path = anchor_overrides.overrides_file()
        path.write_text("{broken", encoding="utf-8")
        before = path.read_bytes()

        with pytest.raises(anchor_overrides.AnchorOverridesStorageError):
            anchor_overrides.set_override("009860", {"anchor": "sz399986"})

        assert path.read_bytes() == before

    def test_corrupt_shape_without_backup_refuses_write(self, tmp_data):
        _write_raw({"_schema_version": "1.0", "overrides": []})
        before = anchor_overrides.overrides_file().read_bytes()

        with pytest.raises(anchor_overrides.AnchorOverridesStorageError):
            anchor_overrides.clear_override("009860")

        assert anchor_overrides.overrides_file().read_bytes() == before

    def test_incompatible_schema_degrades_reads_but_refuses_write_and_backup_recovery(
            self, tmp_data, caplog):
        _write_raw({"_schema_version": "2.0", "overrides": {
            "009860": {"anchor": "sz399986"},
        }})
        bak, _bak1 = anchor_overrides._backup_paths()
        bak.write_text(json.dumps({
            "_schema_version": anchor_overrides.OVERRIDES_SCHEMA_VERSION,
            "overrides": {"007474": {"anchor": "sz399006"}},
        }), encoding="utf-8")
        before = anchor_overrides.overrides_file().read_bytes()

        assert anchor_overrides.load_overrides() == {}
        assert "schema 版本不兼容" in caplog.text
        with pytest.raises(anchor_overrides.AnchorOverridesStorageError, match="须先执行显式迁移"):
            anchor_overrides.set_override("005827", {"anchor": "sh000300"})

        assert anchor_overrides.overrides_file().read_bytes() == before


class TestSetOverride:
    def test_roundtrip(self, tmp_data):
        anchor_overrides.set_override("009860", {"anchor": "sz399986", "desc": "中证银行"})
        assert anchor_overrides.load_overrides() == {
            "009860": {"anchor": "sz399986", "desc": "中证银行"}}
        assert anchor_overrides.get_override("009860") == {"anchor": "sz399986", "desc": "中证银行"}
        assert anchor_overrides.get_override("999999") is None

    def test_first_write_seeds_recoverable_backup(self, tmp_data):
        anchor_overrides.set_override("009860", {"anchor": "sz399986"})
        bak, _bak1 = anchor_overrides._backup_paths()
        assert json.loads(bak.read_text(encoding="utf-8")) == _read_raw()

    def test_update_overwrites_existing(self, tmp_data):
        anchor_overrides.set_override("009860", {"anchor": "sz399986"})
        anchor_overrides.set_override("009860", {"anchor": "sh000300", "desc": "沪深300"})
        assert anchor_overrides.load_overrides()["009860"] == {"anchor": "sh000300", "desc": "沪深300"}

    def test_entry_without_anchor_raises(self, tmp_data):
        for bad in ({"desc": "缺 anchor"}, {"anchor": ""}, {"anchor": None}, "sz399986", None):
            with pytest.raises(ValueError):
                anchor_overrides.set_override("009860", bad)
        assert anchor_overrides.load_overrides() == {}   # 拒收不落盘

    def test_write_recovers_backup_then_merges_new_entry(self, tmp_data):
        _write_raw({"_schema_version": "1.0", "overrides": {
            "009860": {"anchor": "sz399986"},
        }})
        anchor_overrides.set_override("007474", {"anchor": "sz399006"})
        anchor_overrides.overrides_file().write_text("{broken", encoding="utf-8")

        anchor_overrides.set_override("005827", {"anchor": "sh000300"})

        assert _read_raw()["overrides"] == {
            "009860": {"anchor": "sz399986"},
            "005827": {"anchor": "sh000300"},
        }

    def test_rotates_two_storage_level_backups(self, tmp_data):
        anchor_overrides.set_override("001", {"anchor": "sh000300"})
        anchor_overrides.set_override("002", {"anchor": "sh000905"})
        anchor_overrides.set_override("003", {"anchor": "sz399006"})

        bak, bak1 = anchor_overrides._backup_paths()
        assert json.loads(bak.read_text(encoding="utf-8"))["overrides"] == {
            "001": {"anchor": "sh000300"},
            "002": {"anchor": "sh000905"},
        }
        assert json.loads(bak1.read_text(encoding="utf-8"))["overrides"] == {
            "001": {"anchor": "sh000300"},
        }

    def test_identical_write_does_not_consume_backup_generation(self, tmp_data):
        anchor_overrides.set_override("001", {"anchor": "sh000300"})
        anchor_overrides.set_override("002", {"anchor": "sh000905"})
        bak, bak1 = anchor_overrides._backup_paths()
        before = (bak.read_bytes(), bak1.read_bytes())

        anchor_overrides.set_override("002", {"anchor": "sh000905"})

        assert (bak.read_bytes(), bak1.read_bytes()) == before

    def test_two_process_writers_do_not_lose_each_other(self, tmp_data):
        _write_raw({"_schema_version": "1.0", "overrides": {}})
        ctx = multiprocessing.get_context("spawn")
        barrier = ctx.Barrier(2)
        processes = [
            ctx.Process(
                target=_concurrent_set_override,
                args=(str(tmp_data), code, anchor, barrier),
            )
            for code, anchor in (("001", "sh000300"), ("002", "sh000905"))
        ]
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=15)
            assert process.exitcode == 0

        assert set(_read_raw()["overrides"]) == {"001", "002"}


class TestClearOverride:
    def test_existing_cleared_true_and_removed(self, tmp_data):
        anchor_overrides.set_override("009860", {"anchor": "sz399986"})
        anchor_overrides.set_override("007474", {"anchor": "sz399006"})
        assert anchor_overrides.clear_override("009860") is True
        assert anchor_overrides.load_overrides() == {"007474": {"anchor": "sz399006"}}
        assert _read_raw()["overrides"] == {"007474": {"anchor": "sz399006"}}   # 真删,文件无残留

    def test_missing_returns_false(self, tmp_data):
        assert anchor_overrides.clear_override("009860") is False   # 文件都不存在
        anchor_overrides.set_override("007474", {"anchor": "sz399006"})
        assert anchor_overrides.clear_override("009860") is False   # 有文件但无该 code
        assert anchor_overrides.load_overrides() == {"007474": {"anchor": "sz399006"}}


class TestFileSchema:
    def test_schema_version_written_on_set(self, tmp_data):
        anchor_overrides.set_override("009860", {"anchor": "sz399986"})
        assert _read_raw()["_schema_version"] == anchor_overrides.OVERRIDES_SCHEMA_VERSION

    def test_schema_version_written_on_clear(self, tmp_data):
        anchor_overrides.set_override("009860", {"anchor": "sz399986"})
        anchor_overrides.clear_override("009860")
        assert _read_raw()["_schema_version"] == anchor_overrides.OVERRIDES_SCHEMA_VERSION


class TestCanonicalIdentity:
    """★ v1.9.23 codex R10-P2#2:override 表全链统一到**规范身份**(strip)。

    此前写侧(admin API 传规范化 code)与读侧(monitor 拿 `item["code"]` 原样值 get)
    是两个身份域:磁盘行是 `" 005827 "` 时,接口把 override 写到 `"005827"`、返回成功,
    monitor 永远查不到 —— 手动锚静默不生效;clear 同理打空,恢复自动适配也不生效。
    """

    def test_load_normalizes_legacy_raw_keys(self, tmp_data):
        _write_raw({"_schema_version": "1.0",
                    "overrides": {" 005827 ": {"anchor": "sh000300"}}})
        out = anchor_overrides.load_overrides()
        assert out == {"005827": {"anchor": "sh000300"}}

    def test_canonical_key_wins_over_raw_twin(self, tmp_data):
        # 规范 key 是新写入口的产物(更新),孪生并存时必须赢 —— 与文件迭代序无关
        _write_raw({"_schema_version": "1.0", "overrides": {
            " 005827 ": {"anchor": "sh000300"},          # legacy 旧值在前
            "005827": {"anchor": "sz399986"},            # 新写入口的值在后
        }})
        assert anchor_overrides.load_overrides()["005827"]["anchor"] == "sz399986"
        _write_raw({"_schema_version": "1.0", "overrides": {
            "005827": {"anchor": "sz399986"},            # 反过来也一样
            " 005827 ": {"anchor": "sh000300"},
        }})
        assert anchor_overrides.load_overrides()["005827"]["anchor"] == "sz399986"

    def test_set_normalizes_key_and_removes_raw_twin(self, tmp_data):
        _write_raw({"_schema_version": "1.0",
                    "overrides": {" 005827 ": {"anchor": "sh000300"}}})
        anchor_overrides.set_override(" 005827 ", {"anchor": "sz399986"})
        raw = _read_raw()["overrides"]
        assert raw == {"005827": {"anchor": "sz399986"}}, "孪生 legacy key 必须被顺手清掉"

    def test_clear_removes_all_equivalent_keys(self, tmp_data):
        _write_raw({"_schema_version": "1.0", "overrides": {
            " 005827 ": {"anchor": "sh000300"},
            "005827": {"anchor": "sz399986"},
            "017193": {"anchor": "sh000905"},
        }})
        assert anchor_overrides.clear_override("005827") is True
        raw = _read_raw()["overrides"]
        assert raw == {"017193": {"anchor": "sh000905"}}
        assert anchor_overrides.clear_override("005827") is False  # 再清幂等

    def test_get_override_matches_by_canonical(self, tmp_data):
        anchor_overrides.set_override("005827", {"anchor": "sh000300"})
        assert anchor_overrides.get_override(" 005827 ")["anchor"] == "sh000300"
        assert anchor_overrides.get_override("005827")["anchor"] == "sh000300"

    def test_update_overrides_normalizes_batch(self, tmp_data):
        _write_raw({"_schema_version": "1.0",
                    "overrides": {" 005827 ": {"anchor": "sh000300"}}})
        anchor_overrides.update_overrides({" 005827 ": {"anchor": "sz399986"},
                                           "017193": {"anchor": "sh000905"}})
        raw = _read_raw()["overrides"]
        assert set(raw) == {"005827", "017193"}
        assert raw["005827"]["anchor"] == "sz399986"


class TestMonitorLookupFollowsCanonical:
    """monitor 侧读链:磁盘行 code 带空白时,override 与解析缓存 peek 都要能命中。"""

    def test_init_strategies_override_lookup_falls_back_to_canonical(self, tmp_data):
        from core.engine.monitor import LiveMonitorEngine
        anchor_overrides.set_override("005827", {"anchor": "sh000300", "desc": "沪深300"})
        eng = LiveMonitorEngine.__new__(LiveMonitorEngine)   # 只测 _init_strategies,不起引擎
        cache = {}
        item = {"code": " 005827 ", "name": "某沪深300指数A", "shares": "100", "cost": "1.0"}
        eng._init_strategies([item], cache)
        strat = cache[" 005827 "]["strategy"]
        assert strat["anchor"] == "sh000300" and strat["anchor_source"] == "manual"

    def test_peek_resolved_for_falls_back_to_canonical(self, monkeypatch, tmp_data):
        from core.engine import monitor as monitor_mod
        seen = []
        def fake_peek(code):
            seen.append(code)
            return {"anchor": "sz399986", "desc": "中证银行"} if code == "005827" else None
        monkeypatch.setattr(monitor_mod, "peek_resolved_anchor", fake_peek)
        item = {"code": " 005827 ", "name": "x", "shares": "1", "cost": "1"}
        out = monitor_mod.LiveMonitorEngine._peek_resolved_for(" 005827 ", item)
        assert out == {"anchor": "sz399986", "desc": "中证银行"}
        assert seen == [" 005827 ", "005827"], "先原样后规范,两个身份都要试"

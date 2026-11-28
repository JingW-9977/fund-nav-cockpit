"""save_cache 写盘语义测试(v0.5.59 引入)。

锁住:
- 整 entry 替换:invalidate_dependents 在内存里 pop 掉 actual / deviation 之后,
  save_cache 必须在磁盘上也真删,而不是被 {**existing, **value} 浅 merge 补回。
- 顶层 _ 前缀键(_version 等)按原值替换。
- 非 dict 顶层 value(理论上不应出现,防御)按原值替换,不爆。
"""
import json
import logging
import time

from core import cache_schema, config


def _setup_isolated_cache(tmp_path, monkeypatch, initial: dict):
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(json.dumps(initial), encoding="utf-8")
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    return cache_file


class TestStrategyInvalidateDeletesOnDisk:
    def test_invalidate_actual_and_deviation_truly_removed(self, tmp_path, monkeypatch):
        """重校准流程:写新 strategy 之前 invalidate_dependents 把 actual/deviation
        从 entry 弹出,save_cache 之后磁盘上这些字段也必须消失 — 否则下次 monitor
        会读到"新策略 + 旧 actual/deviation"的撕裂状态。
        """
        # ts 用 time.time() 避免 clean_expired_cache 在 load_cache 时清掉 actual/deviation
        now = time.time()
        initial = {
            "_version": config.CACHE_VERSION,
            "001": {
                "strategy": {"algo_id": "OLD"},
                "strategy_ts": now - 100,
                "actual": {"rate": 0.01, "nav": 1.5},
                "actual_ts": now,
                "deviation": {"fit_mae": 0.5, "max_err": 1.2},
                "deviation_ts": now,
            },
        }
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, initial)

        # 模拟 calibration_service 的 load → invalidate → mutate → save 序列
        cache = config.load_cache()
        entry = cache["001"]
        cache_schema.invalidate_dependents(entry, cache_schema.STRATEGY)
        # invalidate_dependents 已在内存里 pop
        assert "actual" not in entry
        assert "actual_ts" not in entry
        assert "deviation" not in entry
        assert "deviation_ts" not in entry
        entry["strategy"] = {"algo_id": "NEW"}
        entry["strategy_ts"] = 4000
        config.save_cache(cache)

        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        entry_disk = on_disk["001"]
        assert entry_disk["strategy"]["algo_id"] == "NEW"
        assert entry_disk["strategy_ts"] == 4000
        # 关键回归:磁盘上不应残留旧 actual / deviation
        assert "actual" not in entry_disk, "save_cache 浅 merge 让删除失效(v0.5.58 之前的 bug)"
        assert "actual_ts" not in entry_disk
        assert "deviation" not in entry_disk
        assert "deviation_ts" not in entry_disk

    def test_other_entries_untouched(self, tmp_path, monkeypatch):
        """对一只基金重校准不能影响另一只基金的 actual/deviation。"""
        now = time.time()
        initial = {
            "_version": config.CACHE_VERSION,
            "001": {
                "strategy": {"algo_id": "OLD"},
                "actual": {"rate": 0.01},
                "actual_ts": now,
            },
            "002": {
                "strategy": {"algo_id": "BOND"},
                "actual": {"rate": 0.03},
                "actual_ts": now,
                "deviation": {"fit_mae": 0.2},
                "deviation_ts": now,
            },
        }
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, initial)

        cache = config.load_cache()
        cache_schema.invalidate_dependents(cache["001"], cache_schema.STRATEGY)
        cache["001"]["strategy"] = {"algo_id": "NEW"}
        cache["001"]["strategy_ts"] = now + 1
        config.save_cache(cache)

        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert "actual" not in on_disk["001"]
        # 002 完全没动
        assert on_disk["002"]["strategy"]["algo_id"] == "BOND"
        assert on_disk["002"]["actual"]["rate"] == 0.03
        assert on_disk["002"]["actual_ts"] == now
        assert on_disk["002"]["deviation"]["fit_mae"] == 0.2


class TestSaveCacheSemantics:
    def test_underscore_keys_replaced(self, tmp_path, monkeypatch):
        """_version 等 _ 前缀键按原值替换(不进 dict 替换分支)。"""
        cache_file = _setup_isolated_cache(
            tmp_path, monkeypatch,
            {"_version": config.CACHE_VERSION, "001": {"strategy": {"x": 1}}},
        )
        # 直接 save 一个含 _version 的 cache,验证 _version 被强制写成当前 CACHE_VERSION
        config.save_cache({"_version": "stale", "002": {"strategy": {"y": 2}}})
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        # save_cache 末尾会强制 existing["_version"] = CACHE_VERSION,覆盖任何传入值
        assert on_disk["_version"] == config.CACHE_VERSION
        # 原 001 entry 仍在(只 merge 了 002)
        assert on_disk["001"]["strategy"] == {"x": 1}
        assert on_disk["002"]["strategy"] == {"y": 2}

    def test_existing_entry_completely_replaced_not_merged(self, tmp_path, monkeypatch):
        """新 entry 没有的字段(被显式删除的)必须从磁盘消失,即便 existing 上有。"""
        initial = {
            "_version": config.CACHE_VERSION,
            "001": {"a": 1, "b": 2, "c": 3},
        }
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, initial)
        cache = config.load_cache()
        # 模拟"删 b 写 d"
        del cache["001"]["b"]
        cache["001"]["d"] = 4
        config.save_cache(cache)
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        entry = on_disk["001"]
        assert entry == {"a": 1, "c": 3, "d": 4}

    def test_version_mismatch_replaces_whole_file_without_resurrecting_entries(
            self, tmp_path, monkeypatch):
        """版本升级时 load_cache 只返新版本空表；保存不得把旧 entry 再 merge 回来。"""
        cache_file = _setup_isolated_cache(
            tmp_path, monkeypatch,
            {
                "_version": "old-schema",
                "stale-user-a": {"actual": {"nav": 1.1}},
                "stale-user-b": {"strategy": {"algo_id": "INDEX"}},
            },
        )

        cache = config.load_cache()
        assert cache == {"_version": config.CACHE_VERSION}
        cache["fresh"] = {"strategy": {"algo_id": "BOND"}}
        config.save_cache(cache)

        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert on_disk == {
            "_version": config.CACHE_VERSION,
            "_entry_versions": {"fresh": 1},
            "fresh": {"strategy": {"algo_id": "BOND"}},
        }

    def test_direct_save_to_old_version_also_replaces_whole_file(self, tmp_path, monkeypatch):
        """维护脚本可能不先 load_cache；save_cache 自己也必须守住版本边界。"""
        cache_file = _setup_isolated_cache(
            tmp_path, monkeypatch,
            {"_version": "old-schema", "stale": {"x": 1}},
        )

        config.save_cache({"fresh": {"x": 2}})

        assert json.loads(cache_file.read_text(encoding="utf-8")) == {
            "_version": config.CACHE_VERSION,
            "_entry_versions": {"fresh": 1},
            "fresh": {"x": 2},
        }


class TestSaveCacheFailurePath:
    """v1.6.16(deep-audit)补缺口:save_cache 失败吞异常不 raise + 不污染 _mem_cache;损坏 JSON 重建。

    现行代码行为正确,这是把"未来回归"(如有人把 _mem_cache 赋值挪到 except 前)钉死的韧性测试。
    """

    def test_save_failure_keeps_old_mem_cache_and_no_raise(self, tmp_path, monkeypatch, caplog):
        _setup_isolated_cache(tmp_path, monkeypatch, {"_version": config.CACHE_VERSION})
        # 先成功写一次,_mem_cache 留存旧值
        config.save_cache({"001": {"strategy": {"algo_id": "OLD"}}})
        old = config._mem_cache["data"]
        assert old is not None and "001" in old

        # 之后让落盘失败(磁盘满/权限)
        def boom(*a, **k):
            raise OSError("disk full")

        monkeypatch.setattr(config, "save_json_file", boom)
        with caplog.at_level(logging.ERROR):
            config.save_cache({"002": {"strategy": {"algo_id": "NEW"}}})  # 关键:不应抛

        # _mem_cache 仍是旧对象(未被未落盘的 new 污染)
        assert config._mem_cache["data"] is old
        assert "002" not in config._mem_cache["data"]
        assert any("缓存写入失败" in r.message for r in caplog.records)

    def test_corrupt_cache_file_rebuilds(self, tmp_path, monkeypatch):
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, {})
        cache_file.write_text("{not valid json,,,", encoding="utf-8")
        config.save_cache({"003": {"x": 1}})  # 损坏 JSON → 重建,不应抛
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert "003" in on_disk
        assert config._mem_cache["data"]["003"] == {"x": 1}


class TestCacheRollingBackup:
    """v1.8.11:quant_engine_cache 滚动备份(.bak/.bak.1,每 ~20h 一轮)+ 损坏自恢复。

    误差四表是数月累积的择源/晋升燃料,旧行为「损坏即删除重建」= 全部重攒;
    锁住:轮换节流 / 损坏文件不进备份链 / load_cache 按 .bak → .bak.1 恢复并写回主文件。
    """

    def _entry(self, code="001"):
        return {code: {"error_history": [{"date": "2026-07-01", "diff": 0.1}]}}

    def test_first_save_creates_bak_with_presave_content(self, tmp_path, monkeypatch):
        initial = {"_version": config.CACHE_VERSION, **self._entry("001")}
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, initial)
        config.save_cache({"002": {"x": 1}})
        bak = cache_file.with_name(cache_file.name + ".bak")
        assert bak.exists()
        bak_data = json.loads(bak.read_text(encoding="utf-8"))
        assert "001" in bak_data and "002" not in bak_data  # .bak = 写前快照

    def test_rotation_throttled_within_interval(self, tmp_path, monkeypatch):
        initial = {"_version": config.CACHE_VERSION, **self._entry("001")}
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, initial)
        config.save_cache({"002": {"x": 1}})          # 第一轮:生成 .bak
        config._mem_cache["data"] = None              # 绕过内存缓存,强制走盘
        config.save_cache({"003": {"x": 2}})          # .bak 很新 → 不轮换
        bak = cache_file.with_name(cache_file.name + ".bak")
        bak1 = cache_file.with_name(cache_file.name + ".bak.1")
        bak_data = json.loads(bak.read_text(encoding="utf-8"))
        assert "002" not in bak_data                  # 仍是第一轮的写前快照
        assert not bak1.exists()

    def test_stale_bak_rotates_to_bak1(self, tmp_path, monkeypatch):
        import os as _os
        import time as _time
        initial = {"_version": config.CACHE_VERSION, **self._entry("001")}
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, initial)
        config.save_cache({"002": {"x": 1}})
        bak = cache_file.with_name(cache_file.name + ".bak")
        bak1 = cache_file.with_name(cache_file.name + ".bak.1")
        old = _time.time() - config._CACHE_BACKUP_ROTATE_SECONDS - 60
        _os.utime(bak, (old, old))                    # 把 .bak 做旧,越过节流
        config._mem_cache["data"] = None
        config.save_cache({"003": {"x": 2}})
        assert bak1.exists()
        bak1_data = json.loads(bak1.read_text(encoding="utf-8"))
        assert "001" in bak1_data and "002" not in bak1_data   # 旧 .bak 顺位成 .bak.1
        bak_data = json.loads(bak.read_text(encoding="utf-8"))
        assert "002" in bak_data                                # 新 .bak = 本次写前快照

    def test_corrupt_main_recovers_from_bak(self, tmp_path, monkeypatch):
        initial = {"_version": config.CACHE_VERSION, **self._entry("001")}
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, initial)
        bak = cache_file.with_name(cache_file.name + ".bak")
        bak.write_text(json.dumps(initial), encoding="utf-8")
        cache_file.write_text("{corrupted,,,", encoding="utf-8")
        result = config.load_cache()
        assert "001" in result                        # 误差历史保住
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert "001" in on_disk                       # 主文件已写回恢复

    def test_corrupt_main_and_bak_falls_to_bak1(self, tmp_path, monkeypatch):
        initial = {"_version": config.CACHE_VERSION, **self._entry("001")}
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, initial)
        bak = cache_file.with_name(cache_file.name + ".bak")
        bak1 = cache_file.with_name(cache_file.name + ".bak.1")
        bak.write_text("also {corrupted", encoding="utf-8")
        bak1.write_text(json.dumps(initial), encoding="utf-8")
        cache_file.write_text("{corrupted,,,", encoding="utf-8")
        result = config.load_cache()
        assert "001" in result

    def test_corrupt_everything_rebuilds(self, tmp_path, monkeypatch):
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, {})
        cache_file.write_text("{corrupted,,,", encoding="utf-8")
        assert config.load_cache() == {}              # 无备份 → 旧行为:删除重建
        assert not cache_file.exists()

    def test_corrupt_read_in_save_does_not_backup(self, tmp_path, monkeypatch):
        # 损坏文件绝不进备份链:save_cache 读到坏 JSON 时不轮换,.bak 保持不存在。
        cache_file = _setup_isolated_cache(tmp_path, monkeypatch, {})
        cache_file.write_text("{corrupted,,,", encoding="utf-8")
        config.save_cache({"003": {"x": 1}})
        bak = cache_file.with_name(cache_file.name + ".bak")
        assert not bak.exists()

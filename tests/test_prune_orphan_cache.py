"""全局 cache 精确删除 primitive(config.prune_cache_entries)+ 离线孤儿清理脚本。

背景:删基金只 pop 持仓列表、不碰全局 cache;clean_expired_cache 又只在 entry 全字段
过期变空时才丢弃,而 cache_schema 里绝大多数字段无 TTL → 孤儿 entry 永久驻留。

本测试锁死两件事:
1. **对照**:走 save_cache 的 `load → pop → save` 删不掉任何 entry(顶层 merge 语义),
   这正是我们绕开它另写 primitive 的理由 —— 哪天有人「简化」回 save_cache,这条会红。
2. primitive 真删磁盘上的点名 entry,未点名 entry 与 `_` 前缀顶层键原样保留,
   删不存在的 code 不抛。

全部用例隔离 DATA_DIR / CACHE_FILE / FUNDS_FILE 到 tmp_path,绝不碰真实 data/。
"""
import importlib.util
import json
import logging
import time
from pathlib import Path

from core import config

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "prune_orphan_cache.py"
_spec = importlib.util.spec_from_file_location("prune_orphan_cache", _SCRIPT)
prune_script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prune_script)


def _entry(anchor="sh000300", hist=2, pending=1):
    return {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "anchor_source": "f10"},
        "strategy_ts": time.time(),
        "error_history": [{"date": f"2026070{i + 1}", "diff": 0.1} for i in range(hist)],
        "pending_estimates": {f"2026072{i}": {"rate": 0.2} for i in range(pending)},
    }


def _setup_cache(tmp_path, monkeypatch, initial: dict):
    """隔离 DATA_DIR / CACHE_FILE / FUNDS_FILE + 清空进程内 _mem_cache。"""
    cache_file = tmp_path / "quant_engine_cache.json"
    cache_file.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    return cache_file


def _write_funds(path: Path, codes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"_schema_version": config.FUNDS_SCHEMA_VERSION,
                    "funds": [{"code": c, "name": f"fund-{c}", "shares": "100"} for c in codes]},
                   ensure_ascii=False),
        encoding="utf-8",
    )


def _write_raw_funds(path: Path, rows):
    """按原样落盘任意 funds 行(含脏行)——测判据用,绕开 save_funds 的正常形态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"_schema_version": config.FUNDS_SCHEMA_VERSION, "funds": rows},
                   ensure_ascii=False),
        encoding="utf-8",
    )


class TestPrimitive:
    def test_removes_target_entry_on_disk(self, tmp_path, monkeypatch):
        """真删磁盘(回读文件确认,不看内存返回值)。"""
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION,
            "001": _entry("sh000905"),
            "002": _entry("sz399006"),
        })
        removed = config.prune_cache_entries(["001"])
        assert removed == {"001"}
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert "001" not in on_disk

    def test_other_entries_and_underscore_keys_preserved(self, tmp_path, monkeypatch):
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION,
            "_custom": {"keep": True},
            "001": _entry("sh000905"),
            "002": _entry("sz399006", hist=3, pending=2),
        })
        config.prune_cache_entries(["001"])
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert on_disk["_version"] == config.CACHE_VERSION
        assert on_disk["_custom"] == {"keep": True}
        assert on_disk["002"]["strategy"]["anchor"] == "sz399006"
        assert len(on_disk["002"]["error_history"]) == 3
        assert len(on_disk["002"]["pending_estimates"]) == 2

    def test_missing_code_no_raise(self, tmp_path, monkeypatch):
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(),
        })
        before = cache_file.read_text(encoding="utf-8")
        assert config.prune_cache_entries(["999", "888"]) == set()
        assert cache_file.read_text(encoding="utf-8") == before   # 一个都没命中 → 不重写文件
        # 部分命中:只返回真删掉的那些
        assert config.prune_cache_entries(["001", "999"]) == {"001"}
        assert "001" not in json.loads(cache_file.read_text(encoding="utf-8"))

    def test_underscore_and_empty_input_are_noop(self, tmp_path, monkeypatch):
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(),
        })
        assert config.prune_cache_entries([]) == set()
        assert config.prune_cache_entries(["_version"]) == set()   # 下划线顶层键不可删
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert on_disk["_version"] == config.CACHE_VERSION and "001" in on_disk

    def test_string_arg_rejected(self, tmp_path, monkeypatch):
        """传单个字符串会被逐字符拆开,防呆直接抛。"""
        _setup_cache(tmp_path, monkeypatch, {"_version": config.CACHE_VERSION, "001": _entry()})
        try:
            config.prune_cache_entries("001")
        except TypeError:
            pass
        else:
            raise AssertionError("传字符串应抛 TypeError")

    def test_corrupt_cache_raises_not_rebuild(self, tmp_path, monkeypatch):
        """损坏文件上不执行删除(重建 = 清空全表),抛 ValueError 交人工按 .bak 恢复。"""
        cache_file = _setup_cache(tmp_path, monkeypatch, {"_version": config.CACHE_VERSION})
        cache_file.write_text("{corrupted,,,", encoding="utf-8")
        try:
            config.prune_cache_entries(["001"])
        except ValueError:
            pass
        else:
            raise AssertionError("损坏 cache 应抛 ValueError")
        assert cache_file.read_text(encoding="utf-8") == "{corrupted,,,"   # 原样不动

    def test_invalidates_mem_cache(self, tmp_path, monkeypatch):
        """删完 2s 内存窗口里也不能再读到已删 entry。"""
        _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(), "002": _entry(),
        })
        assert "001" in config.load_cache()          # 先把 _mem_cache 灌满
        config.prune_cache_entries(["001"])
        reloaded = config.load_cache()               # 同一 2s 窗口内
        assert "001" not in reloaded and "002" in reloaded


class TestSaveCachePopCannotDelete:
    """对照组:锁死「为什么不能用 save_cache 删」。"""

    def test_load_pop_save_is_noop(self, tmp_path, monkeypatch):
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry("sh000905"), "002": _entry(),
        })
        cache = config.load_cache()
        cache.pop("001")
        config.save_cache(cache)
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert "001" in on_disk, "save_cache 顶层 merge 语义变了?prune primitive 的理由要重审"

        # 同一份数据换 primitive 就真删掉 —— 两条路径的差异即本 PR 的存在理由
        config.prune_cache_entries(["001"])
        assert "001" not in json.loads(cache_file.read_text(encoding="utf-8"))


class TestScript:
    def test_dry_run_lists_orphans_without_writing(self, tmp_path, monkeypatch, caplog):
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION,
            "001": _entry("sh000905", hist=3, pending=2),
            "999": _entry("sz399006", hist=7, pending=1),
        })
        _write_funds(tmp_path / "funds.json", ["001"])
        before = cache_file.read_text(encoding="utf-8")
        with caplog.at_level(logging.INFO):
            assert prune_script.main([]) == 0
        assert cache_file.read_text(encoding="utf-8") == before      # dry-run 不写盘
        text = caplog.text
        assert "孤儿 1 个" in text
        assert "999" in text and "sz399006" in text and "hist=7" in text
        assert "pending=1" in text

    def test_apply_removes_orphans_and_backs_up(self, tmp_path, monkeypatch, caplog):
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION,
            "001": _entry("sh000905"),
            "999": _entry(),
            "998": _entry(),
        })
        _write_funds(tmp_path / "funds.json", ["001"])
        with caplog.at_level(logging.INFO):
            assert prune_script.main(["--apply"]) == 0
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert set(on_disk) == {"_entry_versions", "_version", "001"}
        baks = list(tmp_path.glob("quant_engine_cache.json.bak-*"))
        assert len(baks) == 1
        bak_data = json.loads(baks[0].read_text(encoding="utf-8"))
        assert {"001", "999", "998"} <= set(bak_data)                # 备份 = 删前全量

    def test_legacy_and_multi_user_funds_both_count(self, tmp_path, monkeypatch):
        """孤儿判定 = 全部用户 funds.json ∪ legacy data/funds.json 的并集。"""
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION,
            "L01": _entry(),   # 只在 legacy 里持有
            "U01": _entry(),   # 只在用户 alice 里持有
            "U02": _entry(),   # 只在用户 bob 里持有
            "999": _entry(),   # 谁都不持有 = 真孤儿
        })
        _write_funds(tmp_path / "funds.json", ["L01"])
        _write_funds(tmp_path / "users" / "alice" / "funds.json", ["U01"])
        _write_funds(tmp_path / "users" / "bob" / "funds.json", ["U02"])
        assert prune_script.main(["--apply"]) == 0
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert set(on_disk) == {"_entry_versions", "_version", "L01", "U01", "U02"}

    def test_aborts_when_no_funds_file(self, tmp_path, monkeypatch, caplog):
        """一份 funds.json 都找不到时全表都会算孤儿 → 守门中止,不写盘。"""
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(),
        })
        before = cache_file.read_text(encoding="utf-8")
        with caplog.at_level(logging.INFO):
            assert prune_script.main(["--apply"]) == 1
        assert cache_file.read_text(encoding="utf-8") == before
        assert not list(tmp_path.glob("quant_engine_cache.json.bak-*"))
        assert "基线守门" in caplog.text

    def test_aborts_when_a_funds_file_unreadable(self, tmp_path, monkeypatch, caplog):
        """某用户 funds.json 损坏 → 读不到他的持仓,宁可整轮中止也不误删。"""
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(), "999": _entry(),
        })
        _write_funds(tmp_path / "funds.json", ["001"])
        broken = tmp_path / "users" / "alice" / "funds.json"
        broken.parent.mkdir(parents=True, exist_ok=True)
        broken.write_text("{not json,,,", encoding="utf-8")
        before = cache_file.read_text(encoding="utf-8")
        with caplog.at_level(logging.INFO):
            assert prune_script.main(["--apply"]) == 1
        assert cache_file.read_text(encoding="utf-8") == before
        assert "中止" in caplog.text

    def test_dirty_row_aborts_the_whole_run(self, tmp_path, monkeypatch, caplog):
        """★ v1.9.23 R5 codex 第三轮 #4:非 dict / 坏 code 的行 → **整轮中止**,一个都不删。

        这行「持有什么」无从知晓,与既有的「某份 funds.json 读不出来就中止」是同一条理由。
        旧判据 `{str(f["code"]) for f in flist if isinstance(f, dict) and f.get("code")}`
        会把 `["002"]` 强转成 `"['002']"` 塞进 held:真 code `002` 从此缺席 → 它在 cache 里
        的 entry 被判成孤儿 → `--apply` 直接误删用户攒了几个月的 error_history / 锚。
        """
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(), "002": _entry(), "999": _entry(),
        })
        _write_raw_funds(tmp_path / "funds.json", [
            {"code": "001", "name": "fund-001", "shares": "100"},
            "我是脏数据",
            {"code": ["002"], "name": "code 是 list", "shares": "100"},
        ])
        before = cache_file.read_text(encoding="utf-8")
        with caplog.at_level(logging.INFO):
            assert prune_script.main(["--apply"]) == 1
        assert cache_file.read_text(encoding="utf-8") == before          # 一个 entry 都没动
        assert not list(tmp_path.glob("quant_engine_cache.json.bak-*"))  # 连备份都没走到
        text = caplog.text
        assert "中止" in text and "无法定位身份" in text
        assert "[1]not_dict" in text and "[2]bad_code" in text           # 点名原始下标 + 原因

    def test_dirty_row_aborts_dry_run_too(self, tmp_path, monkeypatch, caplog):
        'dry-run 也中止:孤儿明细本身就是人工核对的依据,基于失准的持仓集打印。'
        _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(), "999": _entry(),
        })
        _write_raw_funds(tmp_path / "funds.json", [{"name": "缺 code", "shares": "100"}])
        with caplog.at_level(logging.INFO):
            assert prune_script.main([]) == 1
        assert "中止" in caplog.text
        # 中止发生在统计之前:既不打「孤儿 N 个」也不打待删明细,没有错清单可供误用
        assert "cache 顶层 entry" not in caplog.text
        assert "待删孤儿明细" not in caplog.text

    def test_force_does_not_bypass_dirty_rows(self, tmp_path, monkeypatch, caplog):
        """`--force` 只放行「没找到任何 funds.json / 持仓并集为空」的基线守门,
        脏行中止走的是 ValueError 分支(在基线守门之前 return 1),它放不行。"""
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(), "999": _entry(),
        })
        _write_raw_funds(tmp_path / "funds.json", [{"code": "", "name": "空 code"}])
        before = cache_file.read_text(encoding="utf-8")
        with caplog.at_level(logging.INFO):
            assert prune_script.main(["--apply", "--force"]) == 1
        assert cache_file.read_text(encoding="utf-8") == before
        assert "中止" in caplog.text

    def test_missing_name_row_is_kept_as_held(self, tmp_path, monkeypatch):
        """缺 name 属 REPAIR_REASONS:身份完好 → code 照常算持有,不中止、不被误删。"""
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(), "002": _entry(), "999": _entry(),
        })
        _write_raw_funds(tmp_path / "funds.json", [
            {"code": "001", "name": "fund-001", "shares": "100"},
            {"code": "002", "shares": "100"},        # 没名字,但 code 可用
        ])
        assert prune_script.main(["--apply"]) == 0
        on_disk = json.loads(cache_file.read_text(encoding="utf-8"))
        assert set(on_disk) == {"_entry_versions", "_version", "001", "002"}   # 只删真孤儿 999

    def test_no_orphan_exits_clean(self, tmp_path, monkeypatch, caplog):
        cache_file = _setup_cache(tmp_path, monkeypatch, {
            "_version": config.CACHE_VERSION, "001": _entry(),
        })
        _write_funds(tmp_path / "funds.json", ["001"])
        before = cache_file.read_text(encoding="utf-8")
        with caplog.at_level(logging.INFO):
            assert prune_script.main(["--apply"]) == 0
        assert cache_file.read_text(encoding="utf-8") == before
        assert "无孤儿" in caplog.text


def test_sharded_prune_dry_run_and_apply(tmp_path, monkeypatch):
    from core import quant_cache_store
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(config, "FUNDS_FILE", tmp_path / "funds.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    config.save_cache({"000001": _entry(), "000002": _entry()})
    _write_funds(config.FUNDS_FILE, ["000001"])
    assert prune_script.main([]) == 0
    assert "000002" in config.read_cache_at(config.CACHE_FILE)
    assert prune_script.main(["--apply"]) == 0
    assert "000002" not in config.read_cache_at(config.CACHE_FILE)
    manifest = json.loads(quant_cache_store.manifest_path(config.CACHE_FILE).read_text())
    assert manifest["tombstones"]["000002"] > 0
    assert list(tmp_path.glob("quant_cache.pre-prune-*.bak"))

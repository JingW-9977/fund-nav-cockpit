"""v1.8.1:reresolve_anchors 重解析时**收割影子候选**(candidates/candidate_names 随重写一并落盘)
+ 沿用 v1.7.6 的限速 / dry-run 默认 / 只成功才写 / 不降级 语义。
"""
import importlib.util
import json

import pytest
from pathlib import Path

import core.config as cfg
import core.engine.anchor_resolver as ar

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "reresolve_anchors.py"
_spec = importlib.util.spec_from_file_location("reresolve_anchors", _SCRIPT)
reresolve = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reresolve)


def _funds(tmp_path, monkeypatch, items):
    '写测试 funds 注入 + 隔离 DATA_DIR。'
    monkeypatch.setattr(cfg, "DATA_DIR", str(tmp_path))
    (tmp_path / "funds.json").write_text(json.dumps({"funds": items}), encoding="utf-8")


def test_execute_harvests_candidate_fields(tmp_path, monkeypatch):
    # v1.8.1 核心:重解析写盘必须带 candidates + candidate_names(否则收割等于没跑)。
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "易方达中证银行", "shares": 100}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda code, name="": {
        "algo_id": "INDEX", "anchor": "sz399986", "desc": "中证银行指数跟踪",
        "anchor_source": "f10", "tracking": "中证银行指数",
        "candidates": ["sz399987", "sh000300"],
        "candidate_names": {"sz399987": "中证银行AH", "sh000300": "沪深300"},
    })
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    ent = ar._load()["009860"]
    assert ent["anchor"] == "sz399986"
    assert ent["candidates"] == ["sz399987", "sh000300"]
    assert ent["candidate_names"] == {"sz399987": "中证银行AH", "sh000300": "沪深300"}


def test_dry_run_does_not_write(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "x", "shares": 100}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda code, name="": {
        "anchor": "sz399986", "anchor_source": "f10", "candidates": ["sz399987"], "candidate_names": {"sz399987": "中证银行AH"}})
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "009860", "--delay", "0"])   # 无 --execute = 默认 dry
    assert reresolve.main() == 0
    assert ar._load() == {}   # dry-run 不写盘


def test_miss_preserves_existing_no_null(tmp_path, monkeypatch):
    # 解析 None → 保留现有(不写 null、不降级、不抹已有候选)
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    ar._save({"009860": {"anchor": "sz399986", "anchor_source": "f10", "candidates": ["sz399987"],
                         "candidate_names": {"sz399987": "中证银行AH"}, "ts": 1.0}})
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "x", "shares": 100}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda code, name="": None)   # 解析 miss
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    ent = ar._load()["009860"]
    assert ent["anchor"] == "sz399986"          # 旧锚保留
    assert ent["candidates"] == ["sz399987"]     # 候选不被抹


def test_execute_merges_concurrent_other_code_write(tmp_path, monkeypatch):
    """限速循环期间 web resolver 新写别的基金,脚本收尾不得用开跑快照整表覆盖。"""
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    monkeypatch.setattr(reresolve.time, "time", lambda: 100.0)
    ar._save({"old": {"anchor": "sh000300", "ts": 1.0}})
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "x", "shares": 100}])

    def _resolve_with_concurrent_write(_code, _name=""):
        with ar._resolve_lock():
            fresh = ar._load()
            fresh["newly-added"] = {"anchor": "sz399006", "ts": 2.0}
            # 同 code 的 web 刷新晚于脚本开跑,也应由较新 ts 胜出。
            fresh["009860"] = {"anchor": "sh000905", "ts": 200.0}
            ar._save(fresh)
        return {"anchor": "sz399986", "anchor_source": "f10"}

    monkeypatch.setattr(reresolve, "resolve_anchor", _resolve_with_concurrent_write)
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    final = ar._load()
    assert final["009860"]["anchor"] == "sh000905"
    assert final["newly-added"]["anchor"] == "sz399006"
    assert final["old"]["anchor"] == "sh000300"


def test_execute_overwrites_entry_with_dirty_ts(tmp_path, monkeypatch):
    """v1.9.24 round-8 codex P3:盘上条目 ts 是 Infinity(手改 / 写坏)时,原判据
    `float(current.get("ts") or 0) > float(entry["ts"])` 恒真 → 脚本判「盘上更新」而
    **拒绝覆盖**,那条脏缓存永远修不掉。改用 `_entry_ts` 同判据:脏值视为无更新,照常覆盖。

    (float(dict) 会抛 TypeError 被原 except 兜住,唯独非有限数溜过去 —— 所以只有它成 bug。)
    """
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    monkeypatch.setattr(reresolve.time, "time", lambda: 100.0)
    ar._save({"009860": {"anchor": "sh000300", "ts": float("inf")}})
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "x", "shares": 100}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda code, name="": {
        "anchor": "sz399986", "anchor_source": "f10", "tracking": "中证银行指数"})
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    ent = ar._load()["009860"]
    assert ent["anchor"] == "sz399986", "脏 ts 不得挡住重解析覆盖"
    assert ent["ts"] == 100.0


def test_execute_still_preserves_genuinely_newer_ts(tmp_path, monkeypatch):
    """反例:合法且确实更新的 ts 仍然胜出(锁住上一条没把并发保护一起削掉)。"""
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    monkeypatch.setattr(reresolve.time, "time", lambda: 100.0)
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "x", "shares": 100}])

    def _resolve_with_newer_write(_code, _name=""):
        with ar._resolve_lock():
            ar._save({"009860": {"anchor": "sh000905", "ts": 200.0}})
        return {"anchor": "sz399986", "anchor_source": "f10"}

    monkeypatch.setattr(reresolve, "resolve_anchor", _resolve_with_newer_write)
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    assert ar._load()["009860"]["anchor"] == "sh000905"


def test_codes_whitelist_filters_batch(tmp_path, monkeypatch):
    """v1.9.21:--codes 逐只点名 —— 只触网名单内基金(锚维护限速逐只,不整批刷)。"""
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [
        {"code": "562930", "name": "软件ETF", "shares": 100},
        {"code": "021894", "name": "半导体设备", "shares": 100},
        {"code": "009860", "name": "银行联接", "shares": 100},
    ])
    called = []

    def _resolve(code, name=""):
        called.append(code)
        return {"anchor": "sh512330", "anchor_source": "f10"}

    monkeypatch.setattr(reresolve, "resolve_anchor", _resolve)
    monkeypatch.setattr("sys.argv", [
        "reresolve", "--execute", "--delay", "0", "--codes", "562930,021894"])
    assert reresolve.main() == 0
    assert sorted(called) == ["021894", "562930"]   # 白名单外不触网
    cache = ar._load()
    assert set(cache) == {"562930", "021894"}       # 名单外(009860)未被触碰


def test_execute_requires_codes_before_read_or_network(monkeypatch):
    """空白名单执行在任何I/O之前拒绝。"""
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute"])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: pytest.fail("不应触网"))
    with pytest.raises(SystemExit) as exc:
        reresolve.main()
    assert exc.value.code == 2


@pytest.mark.parametrize("delay", ["nan", "inf", "-1"])
def test_delay_rejects_nonfinite_or_negative(delay, monkeypatch):
    monkeypatch.setattr("sys.argv", ["reresolve", "--delay", delay])
    with pytest.raises(SystemExit) as exc:
        reresolve.main()
    assert exc.value.code == 2


def test_unknown_code_refuses_entire_plan(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: pytest.fail("不应触网"))
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860,999999"])
    assert reresolve.main() == 1
    assert not ar._CACHE_FILE.exists()


def test_dry_run_creates_no_lock_or_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: {"anchor": "sz399986", "anchor_source": "f10"})
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "009860", "--delay", "0"])
    before = set(tmp_path.iterdir())
    assert reresolve.main() == 0
    assert set(tmp_path.iterdir()) == before


def test_backup_exact_bytes_before_write(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    original = b'{ "009860": {"anchor":"sh000300","ts":1} }\n'
    ar._CACHE_FILE.write_bytes(original)
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: {"anchor": "sz399986", "anchor_source": "f10"})
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    backups = list(tmp_path.glob("anchor.json.bak-reresolve-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original
    assert backups[0].stat().st_mode & 0o777 == 0o600


def test_backup_failure_keeps_original(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    ar._save({"009860": {"anchor": "sh000300", "ts": 1}})
    original = ar._CACHE_FILE.read_bytes()
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: {"anchor": "sz399986", "anchor_source": "f10"})
    def fail_backup():
        raise OSError("备份失败")
    monkeypatch.setattr(reresolve, "_backup_cache", fail_backup)
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 1
    assert ar._CACHE_FILE.read_bytes() == original


@pytest.mark.parametrize("bad", [[], {"anchor": "usINX", "anchor_source": "f10"}, {"anchor": "sz399986", "anchor_source": {}}, {"anchor": "sz399986", "anchor_source": "manual"}])
def test_invalid_result_refuses_write(bad, tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: bad)
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 1
    assert not ar._CACHE_FILE.exists()


def test_f10_not_downgraded_to_benchmark(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    ar._save({"009860": {"anchor": "sz399986", "anchor_source": "f10", "ts": 1}})
    original = ar._CACHE_FILE.read_bytes()
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: {"anchor": "sh000300", "anchor_source": "f10_benchmark"})
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    assert ar._CACHE_FILE.read_bytes() == original


def test_corrupt_cache_refuses_write(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    ar._CACHE_FILE.write_text("[]")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: pytest.fail("不应触网"))
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860"])
    assert reresolve.main() == 1
    assert ar._CACHE_FILE.read_text() == "[]"


def test_held_only_dedup_keeps_holding_owner(tmp_path, monkeypatch):

    from types import SimpleNamespace
    import core.user_store as user_store

    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    admin = tmp_path / "admin.json"
    user = tmp_path / "user.json"
    admin.write_text(json.dumps({"funds": [{"code": "009860", "name": "银行", "shares": "0"}]}))
    user.write_text(json.dumps({"funds": [{"code": "009860", "name": "银行", "shares": "2"}]}))
    monkeypatch.setattr(user_store, "iter_user_stores", lambda: [
        SimpleNamespace(funds_file=admin), SimpleNamespace(funds_file=user)])
    called = []
    def resolve(code, name):
        called.append(code)
        return {"anchor": "sz399986", "anchor_source": "f10"}
    monkeypatch.setattr(reresolve, "resolve_anchor", resolve)
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "009860", "--held-only", "--delay", "0"])
    assert reresolve.main() == 0
    assert called == ["009860"]
    assert not ar._CACHE_FILE.exists()


def test_existing_user_scope_does_not_fall_back_to_legacy_funds(tmp_path, monkeypatch):
    """存在用户布局时，遗留全局 funds 不得扩张当前账户作用域。"""
    from types import SimpleNamespace
    import core.user_store as user_store

    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    current = tmp_path / "current.json"
    current.write_text(json.dumps({"funds": [{"code": "000001", "name": "当前基金", "shares": "1"}]}))
    (tmp_path / "funds.json").write_text(
        json.dumps({"funds": [{"code": "009860", "name": "遗留基金", "shares": "1"}]})
    )
    monkeypatch.setattr(user_store, "iter_user_stores", lambda: [SimpleNamespace(funds_file=current)])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: pytest.fail("不应触网"))
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "009860", "--delay", "0"])

    assert reresolve.main() == 1
    assert not ar._CACHE_FILE.exists()


def test_no_user_stores_keeps_legacy_layout_compatibility(tmp_path, monkeypatch):
    """没有用户 store 的裸环境仍兼容旧 funds.json。"""
    import core.user_store as user_store

    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": "1"}])
    monkeypatch.setattr(user_store, "iter_user_stores", lambda: [])
    called = []

    def resolve(code, name):
        called.append((code, name))
        return {"anchor": "sz399986", "anchor_source": "f10"}

    monkeypatch.setattr(reresolve, "resolve_anchor", resolve)
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "009860", "--delay", "0"])

    assert reresolve.main() == 0
    assert called == [("009860", "银行")]
    assert not ar._CACHE_FILE.exists()


def test_dry_run_requires_network_whitelist(monkeypatch):
    monkeypatch.setattr("sys.argv", ["reresolve"])
    with pytest.raises(SystemExit) as exc:
        reresolve.main()
    assert exc.value.code == 2


def test_concurrent_same_code_dirty_timestamp_preserved(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    ar._save({"009860": {"anchor": "sh000300", "ts": 1}})
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    def resolve(*args):
        ar._save({"009860": {"anchor": "sh000905", "ts": "dirty"}})
        return {"anchor": "sz399986", "anchor_source": "f10"}
    monkeypatch.setattr(reresolve, "resolve_anchor", resolve)
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    assert ar._load()["009860"]["anchor"] == "sh000905"
    assert not list(tmp_path.glob("*.bak-reresolve-*"))


def test_untouched_nan_does_not_fail_readback(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    ar._save({"other": {"anchor": "sh000300", "ts": float("nan")}})
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: {"anchor": "sz399986", "anchor_source": "f10"})
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 0
    assert ar._load()["009860"]["anchor"] == "sz399986"


def test_non_dict_cache_entry_refuses_write(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    ar._CACHE_FILE.write_text('{"other": 123}')
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": 1}])
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "009860"])
    assert reresolve.main() == 1
    assert ar._CACHE_FILE.read_text() == '{"other": 123}'


def test_raw_list_cli_compat_is_read_only(tmp_path):
    path = tmp_path / "list.json"
    original = '[{"code":"009860","name":"银行","shares":"0"}]'
    path.write_text(original)
    assert reresolve._load_funds(path)[0]["code"] == "009860"
    assert path.read_text() == original


def _default_fixture(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    monkeypatch.setattr(cfg, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cfg, "CACHE_FILE", str(tmp_path / "quant_engine_cache.json"))
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": "0"}])
    entries = tmp_path / "quant_cache" / "entries"
    entries.mkdir(parents=True)
    (entries.parent / "_manifest.json").write_text(json.dumps({
        "layout": 6, "entry_schema": "5.1", "tombstones": {}}))
    entry_path = entries / "009860.json"
    entry_path.write_text(json.dumps({"version": 1, "entry": {
        "strategy": {"algo_id": "BASIC", "anchor": "sh000300", "anchor_source": "default"}}}))
    (tmp_path / "anchor_overrides.json").write_text(json.dumps({
        "_schema_version": "1.0", "overrides": {}}))
    ar._save({"009860": {"anchor": None, "anchor_source": None, "ts": 1}})
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: {"anchor": "sz399986", "anchor_source": "f10"})
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--default-only", "--codes", "009860", "--delay", "0"])
    return entry_path


def test_default_only_accepts_explicit_negative_cache(tmp_path, monkeypatch):
    entry = _default_fixture(tmp_path, monkeypatch)
    original = entry.read_bytes()
    assert reresolve.main() == 0
    assert ar._load()["009860"]["anchor"] == "sz399986"
    assert entry.read_bytes() == original


@pytest.mark.parametrize("drift", ["manual", "keyword", "f10", "anchor", "inferred", "override"])
def test_default_only_rejects_nondefault_scope(drift, tmp_path, monkeypatch):
    entry = _default_fixture(tmp_path, monkeypatch)
    raw = json.loads(entry.read_text())
    if drift == "override":
        (tmp_path / "anchor_overrides.json").write_text(json.dumps({
            "_schema_version": "1.0", "overrides": {"009860": {"anchor": "sh000905"}}}))
    elif drift == "anchor":
        raw["entry"]["strategy"]["anchor"] = "sh000905"
    elif drift == "inferred":
        raw["entry"]["strategy"]["_anchor_source_inferred"] = True
    else:
        raw["entry"]["strategy"]["anchor_source"] = drift
    entry.write_text(json.dumps(raw))
    original = ar._CACHE_FILE.read_bytes()
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: pytest.fail("不应触网"))
    assert reresolve.main() == 1
    assert ar._CACHE_FILE.read_bytes() == original


def test_default_only_rechecks_strategy_after_network(tmp_path, monkeypatch):
    entry = _default_fixture(tmp_path, monkeypatch)
    original = ar._CACHE_FILE.read_bytes()
    def resolve(*args):
        raw = json.loads(entry.read_text())
        raw["version"] = 2
        raw["entry"]["strategy"]["anchor_source"] = "manual"
        entry.write_text(json.dumps(raw))
        return {"anchor": "sz399986", "anchor_source": "f10"}
    monkeypatch.setattr(reresolve, "resolve_anchor", resolve)
    assert reresolve.main() == 1
    assert ar._CACHE_FILE.read_bytes() == original
    assert not list(tmp_path.glob("*.bak-reresolve-*"))


def test_default_only_final_recheck_holds_resolver_lock(tmp_path, monkeypatch):
    _default_fixture(tmp_path, monkeypatch)
    held = {"value": False}
    calls = {"count": 0}
    original_scope = reresolve._default_scope

    class ResolveLock:
        def __enter__(self):
            held["value"] = True

        def __exit__(self, *_args):
            held["value"] = False

    def checked_scope(codes):
        calls["count"] += 1
        if calls["count"] == 2:
            assert held["value"], "写前 default 复核必须持 resolver 真源锁"
        return original_scope(codes)

    monkeypatch.setattr(ar, "_resolve_lock", lambda: ResolveLock())
    monkeypatch.setattr(reresolve, "_default_scope", checked_scope)
    assert reresolve.main() == 0
    assert calls["count"] == 2


@pytest.mark.parametrize("value", ["NaN", "bad", None, False, {}])
def test_held_filter_refuses_unknown_shares(value, tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": value}])
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "009860", "--held-only"])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *args: pytest.fail("不应触网"))
    assert reresolve.main() == 1


def test_unrelated_dirty_shares_do_not_block_explicit_whitelist(tmp_path, monkeypatch):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    funds_path = tmp_path / "scope.json"
    funds_path.write_text(json.dumps({"funds": [
        {"code": "009860", "name": "目标银行", "shares": "0"},
        {"code": "999999", "name": "无关脏数据", "shares": "bad"},
    ]}), encoding="utf-8")
    called = []
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda code, _name: (
        called.append(code) or {"anchor": "sz399986", "anchor_source": "f10"}
    ))
    monkeypatch.setattr("sys.argv", [
        "reresolve", "--funds", str(funds_path), "--codes", "009860", "--delay", "0",
    ])
    assert reresolve.main() == 0
    assert called == ["009860"]


def test_writeback_mismatch_reports_possible_applied_state(tmp_path, monkeypatch, caplog):
    """实际写入后内容不符必须报失败，备份可查，不能宣称尚未写。 """
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    _funds(tmp_path, monkeypatch, [{"code": "009860", "name": "银行", "shares": "0"}])
    ar._save({"009860": {"anchor": None, "ts": 1}})
    original = ar._CACHE_FILE.read_bytes()
    save = ar._save

    def inconsistent_save(payload):
        save(payload)
        changed = json.loads(ar._CACHE_FILE.read_text())
        changed["009860"]["desc"] = "unexpected writer"
        save(changed)

    monkeypatch.setattr(ar, "_save", inconsistent_save)
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda *_: {
        "anchor": "sz399986", "anchor_source": "f10", "desc": "银行指数跟踪",
    })
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "009860", "--delay", "0"])
    assert reresolve.main() == 1
    assert "回读不一致" in caplog.text
    assert "可能已生效" in caplog.text
    assert json.loads(ar._CACHE_FILE.read_text())["009860"]["anchor"] == "sz399986"
    backups = list(tmp_path.glob("anchor.json.bak-reresolve-*"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == original


# ── v1.12.28 --clear-on-miss:解析器修复后清已证伪的误配缓存 ──────────────────────────────
def _clear_setup(tmp_path, monkeypatch, entry):
    monkeypatch.setattr(ar, "_CACHE_FILE", tmp_path / "anchor.json")
    ar._save({"021207": entry, "other": {"anchor": "sh000300", "anchor_source": "f10", "ts": 1.0}})
    _funds(tmp_path, monkeypatch, [{"code": "021207", "name": "易方达中证A50ETF联接发起式C", "shares": 0}])
    monkeypatch.setattr(reresolve, "resolve_anchor", lambda code, name="": None)


def test_clear_on_miss_writes_standard_miss_and_backup(tmp_path, monkeypatch):
    _clear_setup(tmp_path, monkeypatch, {"anchor": "sh000510", "anchor_source": "f10", "tracking": "中证A50指数",
                                         "candidates": ["sh000300"], "candidate_names": {"sh000300": "沪深300"}, "ts": 1.0})
    monkeypatch.setattr(reresolve.time, "time", lambda: 50.0)
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "021207", "--delay", "0", "--clear-on-miss"])
    assert reresolve.main() == 0
    cache = ar._load()
    assert cache["021207"] == {"anchor": None, "desc": None, "tracking": None, "anchor_source": None,
                               "candidates": [], "candidate_names": {}, "ts": 50.0}
    assert cache["other"]["anchor"] == "sh000300"           # 白名单外不动
    assert ar.peek_resolved_anchor("021207") is None
    assert len(list(tmp_path.glob("anchor.json.bak-reresolve-*"))) == 1


def test_clear_on_miss_dry_run_does_not_write(tmp_path, monkeypatch):
    _clear_setup(tmp_path, monkeypatch, {"anchor": "sh000510", "anchor_source": "f10", "ts": 1.0})
    before = (tmp_path / "anchor.json").read_bytes()
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "021207", "--delay", "0", "--clear-on-miss"])
    assert reresolve.main() == 0
    assert (tmp_path / "anchor.json").read_bytes() == before


def test_clear_on_miss_keeps_manual_cache_entry(tmp_path, monkeypatch):
    _clear_setup(tmp_path, monkeypatch, {"anchor": "sh000510", "anchor_source": "manual", "ts": 1.0})
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "021207", "--delay", "0", "--clear-on-miss"])
    assert reresolve.main() == 0
    assert ar._load()["021207"]["anchor"] == "sh000510"


def test_clear_on_miss_never_clears_on_lookup_failure(tmp_path, monkeypatch):
    """网络 / 上游失败抛异常 → 整轮不写，绝不因失败清掉旧锚。"""
    _clear_setup(tmp_path, monkeypatch, {"anchor": "sh000510", "anchor_source": "f10", "ts": 1.0})

    def _boom(code, name=""):
        raise ar.AnchorLookupUnavailable("offline")
    monkeypatch.setattr(reresolve, "resolve_anchor", _boom)
    before = (tmp_path / "anchor.json").read_bytes()
    monkeypatch.setattr("sys.argv", ["reresolve", "--execute", "--codes", "021207", "--delay", "0", "--clear-on-miss"])
    assert reresolve.main() == 1
    assert (tmp_path / "anchor.json").read_bytes() == before


def test_clear_on_miss_rejects_default_only_combo(monkeypatch):
    monkeypatch.setattr("sys.argv", ["reresolve", "--codes", "021207", "--clear-on-miss", "--default-only"])
    with pytest.raises(SystemExit):
        reresolve.main()

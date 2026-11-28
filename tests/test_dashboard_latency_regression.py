"""首页性能修复：校验缓存拒绝脏值、锁外投影快照隔离、阶段计时与配对一致性。"""
import copy
import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from core import config, stage_timing
from core.valuation import evidence_ledger as ledger
from web import fund_ops
from tests.store_helpers import FakeStore


@pytest.fixture(autouse=True)
def clear_validation_cache():
    with ledger._ROW_VALIDATION_CACHE_LOCK:
        ledger._ROW_VALIDATION_CACHE.clear()
    with ledger._STORE_VALIDATION_CACHE_LOCK:
        ledger._STORE_VALIDATION_CACHE.clear()
    yield
    with ledger._ROW_VALIDATION_CACHE_LOCK:
        ledger._ROW_VALIDATION_CACHE.clear()
    with ledger._STORE_VALIDATION_CACHE_LOCK:
        ledger._STORE_VALIDATION_CACHE.clear()


def observation(**overrides):
    values = dict(
        code="017730", candidate="holding_top10", formula_version="holding_v2",
        basket_fingerprint="basket-a", target_nav_date="2026-09-07", estimate=0.42,
        capture_phase=ledger.CAPTURE_PHASE_SESSION_CLOSED, session_family="us",
        eligible=True, display_policy_version="display_policy_v1",
        captured_at="2026-09-08T02:00:00Z",
    )
    values.update(overrides)
    row = ledger.make_observation_with_reasons(**values)[0]
    assert row is not None
    return row


def store_with(row):
    return {"_schema_version": 2, "funds": {"017730": {"pending": [row], "paired": []}}}


def test_unchanged_rows_skip_rebuild_but_same_id_changed_content_does_not(monkeypatch):
    calls = []
    original = ledger._validate_observation_uncached

    def counted(row, **kwargs):
        calls.append(copy.deepcopy(row))
        return original(row, **kwargs)

    monkeypatch.setattr(ledger, "_validate_observation_uncached", counted)
    raw = store_with(observation())
    ledger._validate_store(raw)
    ledger._validate_store(json.loads(json.dumps(raw)))
    assert len(calls) == 1
    row = raw["funds"]["017730"]["pending"][0]
    row["estimate"] = 0.52
    ledger._validate_store(raw)
    assert len(calls) == 2
    assert calls[0]["id"] == calls[1]["id"]


@pytest.mark.parametrize("field,value", [
    ("eligible", 1),
    ("input_lineage", ("holding_quotes",)),
    ("schema_version", 1),
    ("candidate_identity", "changed"),
    ("pipeline_health", {"unknown": "bad"}),
    ("estimate", float("nan")),
    ("unexpected", "bad"),
])
def test_warm_cache_never_accepts_corrupted_content(field, value):
    row = observation()
    ledger._validate_observation(row, code="017730")
    dirty = copy.deepcopy(row)
    dirty[field] = value
    with pytest.raises(ledger.LedgerError):
        ledger._validate_observation(dirty, code="017730")


def test_json_shape_coercion_does_not_reuse_valid_cache():
    row = observation()
    ledger._validate_observation(row, code="017730")
    dirty = copy.deepcopy(row)
    dirty["input_lineage"] = tuple(dirty["input_lineage"])
    assert json.dumps(dirty, sort_keys=True) == json.dumps(row, sort_keys=True)
    with pytest.raises(ledger.LedgerError):
        ledger._validate_observation(dirty, code="017730")
    with pytest.raises(ledger.LedgerError):
        ledger._validate_observation(row, code="000001")
    with pytest.raises(ledger.LedgerError):
        ledger._validate_observation(row, code="017730", paired=True)


def test_warm_rows_do_not_skip_global_structure_checks():
    row = observation()
    raw = store_with(row)
    ledger._validate_store(raw)
    raw["funds"]["017730"]["pending"].append(copy.deepcopy(row))
    with pytest.raises(ledger.LedgerError, match="重复"):
        ledger._validate_store(raw)
    raw["funds"]["017730"]["pending"].pop()
    raw["unknown_top"] = True
    with pytest.raises(ledger.LedgerError, match="未知字段"):
        ledger._validate_store(raw)


def test_validation_cache_is_bounded_and_returns_no_shared_object(monkeypatch):
    monkeypatch.setattr(ledger, "_ROW_VALIDATION_CACHE_LIMIT", 2)
    for estimate in (0.1, 0.2, 0.3):
        row = observation(estimate=estimate)
        assert ledger._validate_observation(row, code="017730") == row
    assert len(ledger._ROW_VALIDATION_CACHE) == 2
    returned = ledger._validate_observation(row, code="017730")
    assert returned is not row
    returned["estimate"] = 99
    assert ledger._validate_observation(row, code="017730")["estimate"] == 0.3


@pytest.mark.parametrize("count", [4000, 4200, 5000])
def test_full_scan_over_capacity_keeps_reusing_a_bounded_prefix(monkeypatch, count):
    raw = {"_schema_version": 2, "funds": {}}
    for index in range(count):
        code = f"{index:06d}"
        raw["funds"][code] = {"pending": [observation(code=code)], "paired": []}
    calls = 0
    original = ledger._validate_observation_uncached

    def counted(row, **kwargs):
        nonlocal calls
        calls += 1
        return original(row, **kwargs)

    monkeypatch.setattr(ledger, "_validate_observation_uncached", counted)
    ledger._validate_store(raw)
    assert calls == count
    retained = min(count, ledger._ROW_VALIDATION_CACHE_LIMIT)
    for cycle in range(1, 4):
        ledger._validate_store(raw)
        assert calls == count + cycle * (count - retained)
    assert len(ledger._ROW_VALIDATION_CACHE) == retained


def test_exact_ledger_bytes_reuse_full_validation_proof_without_shared_objects(monkeypatch):
    raw = {"_schema_version": 2, "funds": {
        "017730": {"pending": [observation()], "paired": []},
    }}
    payload = json.dumps(raw, ensure_ascii=False).encode("utf-8")
    calls = 0
    original = ledger._validate_store

    def counted(store):
        nonlocal calls
        calls += 1
        return original(store)

    monkeypatch.setattr(ledger, "_validate_store", counted)
    first, _ = ledger._store_from_bytes(payload)
    second, _ = ledger._store_from_bytes(payload)
    assert calls == 1
    assert first == second
    assert first is not second
    first["funds"]["017730"]["pending"][0]["estimate"] = 99
    assert second["funds"]["017730"]["pending"][0]["estimate"] == 0.42


def test_ledger_validation_proof_is_bound_to_exact_bytes(monkeypatch):
    raw = {"_schema_version": 2, "funds": {
        "017730": {"pending": [observation()], "paired": []},
    }}
    valid = json.dumps(raw, ensure_ascii=False).encode("utf-8")
    ledger._store_from_bytes(valid)
    dirty = json.loads(valid)
    dirty["funds"]["017730"]["pending"][0]["eligible"] = 1
    dirty_payload = json.dumps(dirty, ensure_ascii=False).encode("utf-8")
    with pytest.raises(ledger.LedgerError):
        ledger._store_from_bytes(dirty_payload)


def test_scan_admits_changed_rows_and_releases_protection_after_failure(monkeypatch):
    monkeypatch.setattr(ledger, "_ROW_VALIDATION_CACHE_LIMIT", 2)
    raw = {"_schema_version": 2, "funds": {
        code: {"pending": [observation(code=code)], "paired": []}
        for code in ("000001", "000002", "000003")
    }}
    ledger._validate_store(raw)
    raw["funds"]["000001"]["pending"][0]["estimate"] = 0.52
    ledger._validate_store(raw)
    changed = raw["funds"]["000001"]["pending"][0]
    assert ledger._row_validation_key(changed, "000001", False) in ledger._ROW_VALIDATION_CACHE
    assert ledger._ROW_VALIDATION_SCAN.get() is None
    changed["eligible"] = 1
    with pytest.raises(ledger.LedgerError):
        ledger._validate_store(raw)
    assert ledger._ROW_VALIDATION_SCAN.get() is None
    # 整表之外仍可正常淘汰旧键，不把失败扫描的保护泄漏给后续独立校验。
    fresh = observation(code="000004")
    ledger._validate_observation(fresh, code="000004")
    assert ledger._row_validation_key(fresh, "000004", False) in ledger._ROW_VALIDATION_CACHE
    assert len(ledger._ROW_VALIDATION_CACHE) == 2


def test_flush_detects_external_edit_even_when_file_size_and_mtime_are_unchanged(tmp_path):
    path = tmp_path / "ledger.json"
    row = observation()
    ledger.flush_observations([("017730", row)], {}, path=path)
    stamp = path.stat()
    # estimate 不参与身份哈希；改值后配对应使用外部新值，不能复用旧业务对象。
    content = path.read_text(encoding="utf-8")
    changed = content.replace('"estimate": 0.42', '"estimate": 0.52')
    assert changed != content and len(changed) == len(content)
    path.write_text(changed, encoding="utf-8")
    import os
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    ledger.flush_observations([], {"017730": {"2026-09-07": 0.4}}, path=path)
    paired = json.loads(path.read_text(encoding="utf-8"))["funds"]["017730"]["paired"]
    assert paired[0]["estimate"] == 0.52
    assert paired[0]["diff"] == 0.12
    # 同 ID 篡改 paired diff 也必须拒写，不能命中缓存后忽略。
    dirty = json.loads(path.read_text(encoding="utf-8"))
    dirty["funds"]["017730"]["paired"][0]["diff"] = 9.0
    path.write_text(json.dumps(dirty), encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(ledger.LedgerError):
        ledger.flush_observations([], {}, path=path)
    assert path.read_bytes() == before


def test_cached_flush_has_identical_pairing_and_bytes_to_uncached(tmp_path, monkeypatch):
    cached = tmp_path / "cached.json"
    uncached = tmp_path / "uncached.json"
    row = observation()
    official = {"017730": {"2026-09-07": 0.4}}

    def run(path):
        first = ledger.flush_observations(
            [("017730", row)], official, path=path, now="2026-09-08T02:01:00Z")
        second = ledger.flush_observations(
            [("017730", row)], official, path=path, now="2026-09-08T02:02:00Z")
        third = ledger.flush_observations(
            [("017730", row)], official, path=path, now="2026-09-08T02:03:00Z")
        return first, second, third

    results = run(cached)
    monkeypatch.setattr(ledger, "_validate_observation", ledger._validate_observation_uncached)
    assert run(uncached) == results
    assert results[0]["paired"] == 0
    assert results[1]["paired"] == 1
    assert results[2]["written"] is False
    assert cached.read_bytes() == uncached.read_bytes()


@pytest.mark.parametrize("endpoint", ["funds", "positions"])
def test_slow_projection_releases_cache_lock_and_keeps_own_snapshot(tmp_path, monkeypatch, endpoint):
    cache_file = tmp_path / "cache.json"
    cache_file.write_text(json.dumps({
        "_version": config.CACHE_VERSION,
        "000001": {"actual": {"nav": 2, "rate": 0}, "actual_ts": time.time()},
    }), encoding="utf-8")
    monkeypatch.setattr(config, "CACHE_FILE", cache_file)
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    funds = [{"code": "000001", "name": "测试基金", "shares": "100", "cost": "1"}]
    monkeypatch.setattr(fund_ops, "_fetch_ljjz_network", lambda need: {})
    entered, release = Event(), Event()

    def project(cache):
        entered.set()
        assert release.wait(5)
        return {"nav": cache["000001"]["actual"]["nav"]}

    if endpoint == "positions":
        monkeypatch.setattr(fund_ops, "_build_positions_from_cache", lambda cache, *args: project(cache))
    else:
        monkeypatch.setattr(fund_ops, "_weighted_buy_navs_details", lambda *args: (None, None, None))
        monkeypatch.setattr(fund_ops, "normalize_fund", lambda item, cache, *args: project(cache))

    store = FakeStore(funds)                                  # T57:投影入口 store 必传

    def build():
        if endpoint == "positions":
            return fund_ops.build_positions_payload({"fund_list": funds}, store=store)
        return fund_ops.build_funds_payload(funds, store=store)

    def concurrent_writer():
        view = config.load_cache()
        view["000001"]["actual"]["nav"] = 3
        config.save_cache(view)
        assert not view.commit_failed

    with ThreadPoolExecutor(max_workers=2) as pool:
        request = pool.submit(build)
        try:
            assert entered.wait(5), request.exception(timeout=1)
            # 投影主动阻塞时，另一请求仍能完成缓存读写，而旧视图不被原地修改。
            pool.submit(concurrent_writer).result(timeout=3)
        finally:
            release.set()
        result = request.result(timeout=3)
    assert result == ({"nav": 2} if endpoint == "positions" else {"funds": [{"nav": 2}]})
    assert config.load_cache()["000001"]["actual"]["nav"] == 3


def test_flush_records_breakdown_and_cpu_without_changing_pairing(tmp_path):
    path = tmp_path / "ledger.json"
    ledger.flush_observations([("017730", observation())], {}, path=path)
    stages = []
    with stage_timing.stage_sink(lambda name, ms: stages.append((name, ms))):
        result = ledger.flush_observations([], {"017730": {"2026-09-07": 0.4}}, path=path)
    assert result["paired"] == 1
    assert {name for name, _ in stages} >= {
        "ledger_lock_wait", "ledger_lock_hold", "ledger_read", "ledger_parse",
        "ledger_validate", "ledger_validate_cpu", "ledger_pair", "ledger_serialize", "ledger_persist",
    }
    assert all(ms >= 0 for _, ms in stages)


def test_cpu_timing_uses_current_thread_and_records_failure(monkeypatch):
    wall, cpu = iter([10, 12]), iter([20, 20.01])
    monkeypatch.setattr(stage_timing.time, "perf_counter", lambda: next(wall))
    monkeypatch.setattr(stage_timing.time, "thread_time", lambda: next(cpu))
    stages = []
    with stage_timing.stage_sink(lambda name, ms: stages.append((name, ms))):
        with pytest.raises(ValueError):
            with stage_timing.stage("ledger_validate", cpu_name="ledger_validate_cpu"):
                raise ValueError("校验失败")
    assert stages[0] == ("ledger_validate", 2000)
    assert stages[1][0] == "ledger_validate_cpu"
    assert stages[1][1] == pytest.approx(10)

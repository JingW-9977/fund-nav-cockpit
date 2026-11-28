"""证据账本 v3 分片、事务与显式迁移回归。"""
from __future__ import annotations

import json
import os
import time
from multiprocessing import get_context
from pathlib import Path

import pytest

from core.valuation import evidence_ledger as ledger
from core.valuation import ledger_v3
from scripts.migrate_valuation_ledger_v3 import migrate, resume, rollback


def _observation(code="017730", *, candidate="holding_top10", phase="session_closed", date="2026-08-03"):
    row, reasons = ledger.make_observation_with_reasons(
        code=code,
        candidate=candidate,
        formula_version="holding_v2",
        basket_fingerprint="basket-a",
        target_nav_date=date,
        estimate=0.42,
        capture_phase=phase,
        session_family="us",
        eligible=True,
        pipeline_health={"quote_coverage_ratio": 0.7},
        display_policy_version="display_policy_v1",
        captured_at="2026-08-03T20:00:00Z",
        **({"candidate_identity": "anchor:usNDX", "source_fingerprint": "anchor:usNDX:runtime_quote"}
           if candidate == "fit" else {}),
    )
    assert not reasons
    return row


def _flush_child(path, code, candidate):
    ledger.flush_observations(
        [(code, _observation(code, candidate=candidate))], {},
        path=Path(path), now="2026-08-04T00:00:00Z",
    )


def test_v3_generation_pair_duplicate_and_crash_before_pointer(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    row = _observation()
    assert ledger.flush_observations(
        [("017730", row)], {}, path=path, now="2026-08-04T00:00:00Z",
    )["observed"] == 1
    fund_dir = ledger_v3.fund_directory(root, "017730")
    first_pointer = (fund_dir / "CURRENT").read_bytes()

    original_write = ledger_v3._write_atomic

    def fail_current(target, payload):
        if target.name == "CURRENT":
            raise OSError("simulated crash")
        return original_write(target, payload)

    monkeypatch.setattr(ledger_v3, "_write_atomic", fail_current)
    with pytest.raises(OSError, match="simulated crash"):
        ledger.flush_observations(
            [("017730", _observation(candidate="fit"))], {},
            path=path, now="2026-08-04T01:00:00Z",
        )
    assert (fund_dir / "CURRENT").read_bytes() == first_pointer
    assert [item["id"] for item in ledger.read_store(path)["funds"]["017730"]["pending"]] == [row["id"]]
    monkeypatch.setattr(ledger_v3, "_write_atomic", original_write)

    official = {"017730": {"2026-08-03": 0.3}}
    assert ledger.flush_observations(
        [], official, path=path, now="2026-08-05T00:00:00Z",
    )["paired"] == 1
    assert ledger.flush_observations(
        [("017730", row)], {}, path=path, now="2026-08-06T00:00:00Z",
    ) == {"observed": 0, "paired": 0, "written": False}
    entry = ledger.read_store(path)["funds"]["017730"]
    assert entry["pending"] == []
    assert [item["id"] for item in entry["paired"]] == [row["id"]]


def test_v3_refuses_corrupt_existing_partition_before_pending_write(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    old = _observation()
    ledger.flush_observations([("017730", old)], {}, path=path)
    ledger.flush_observations([], {"017730": {"2026-08-03": 0.3}}, path=path)
    fund_dir = ledger_v3.fund_directory(root, "017730")
    current = json.loads((fund_dir / "CURRENT").read_text())
    paired = fund_dir / "generations" / current["generation"] / "paired_session_closed.json"
    paired.write_text('{"rows":[{"bad":true}]}', encoding="utf-8")
    before = (fund_dir / "CURRENT").read_bytes()
    with pytest.raises(ledger.LedgerError, match="摘要不符"):
        ledger.flush_observations(
            [("017730", _observation(candidate="fit"))], {}, path=path,
        )
    assert (fund_dir / "CURRENT").read_bytes() == before


def test_v3_different_funds_and_same_fund_concurrent_writers(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    ledger_v3.initialize(ledger_v3.directory(path))
    ctx = get_context("fork")
    workers = [
        ctx.Process(target=_flush_child, args=(str(path), "017730", "holding_top10")),
        ctx.Process(target=_flush_child, args=(str(path), "999999", "holding_top10")),
        ctx.Process(target=_flush_child, args=(str(path), "017730", "fit")),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
        assert worker.exitcode == 0
    funds = ledger.read_store(path)["funds"]
    assert set(funds) == {"017730", "999999"}
    assert {row["candidate"] for row in funds["017730"]["pending"]} == {"holding_top10", "fit"}


def test_v2_migration_retains_every_row_and_archives_v3_on_rollback(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    closed = _observation()
    progress = _observation(phase="in_progress")
    for row in (closed, progress):
        row.update({"official": 0.3, "diff": 0.12, "paired_at": "2026-08-05T00:00:00Z"})
    store = {
        "_schema_version": 2,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [], "paired": [progress, closed]}},
    }
    ledger._validate_store(store)
    path.write_text(json.dumps(store, ensure_ascii=False), encoding="utf-8")
    dry = migrate(path)
    assert dry["phase_counts"]["017730"] == {
        "pending": 0, "paired_session_closed": 1, "paired_in_progress": 1,
    }
    assert not ledger_v3.directory(path).exists()
    done = migrate(path, execute=True)
    assert ledger.read_store(path) == store
    assert Path(done["backup"]).exists()
    assert Path(done["archived_v2"]).exists()
    restored = rollback(path, archived_v2=Path(done["archived_v2"]), execute=True)
    assert Path(restored["archived_v3"]).exists()
    assert ledger.read_store(path) == store


def test_v3_migration_rejects_v1_source(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    path.write_text('{"_schema_version":1,"funds":{}}', encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="只接受 schema-v2"):
        migrate(path)


def _read_child(path, stop, failures, ready, pause, paused):
    while not stop.is_set():
        if pause.is_set():
            paused.set()
            stop.wait(0.005)
            continue
        paused.clear()
        try:
            ledger.read_store(Path(path))
            ready.set()
        except Exception as exc:
            failures.put(repr(exc))
            return


def test_v3_generation_reclamation_is_bounded_and_safe_for_readers(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    ctx = get_context("fork")
    stop = ctx.Event()
    failures = ctx.Queue()
    ready, pause, paused = ctx.Event(), ctx.Event(), ctx.Event()
    reader = ctx.Process(target=_read_child, args=(str(path), stop, failures, ready, pause, paused))
    reader.start()
    reclaimed_while_reader_alive = 0
    try:
        assert ready.wait(5)
        for day in range(3, 14):
            row = _observation(date=f"2026-08-{day:02d}")
            ledger.flush_observations(
                [("017730", row)], {}, path=path,
                now=f"2026-08-{day:02d}T21:00:00Z",
            )
            fund_dir = ledger_v3.fund_directory(root, "017730")
            # 确定性给维护一次锁空隙，子进程仍存活；恢复后再读回收后的账本。
            if day == 6:
                pause.set()
                assert paused.wait(5) and reader.is_alive()
            before = len(list((fund_dir / "generations").iterdir()))
            result = ledger_v3.collect_garbage(path, budget_seconds=10)
            assert 0 <= result["removed"] <= 4
            after = len(list((fund_dir / "generations").iterdir()))
            assert after == before - result["removed"]
            if day == 6:
                assert result["removed"] > 0
                reclaimed_while_reader_alive += result["removed"]
                ready.clear()
                pause.clear()
                assert ready.wait(5)
        assert len(ledger.read_store(path)["funds"]["017730"]["pending"]) == 11
    finally:
        stop.set()
        reader.join(timeout=10)
    assert reader.exitcode == 0
    assert failures.empty()
    assert reclaimed_while_reader_alive > 0
    for _ in range(3):
        ledger_v3.collect_garbage(path, budget_seconds=10)
    assert len(list((fund_dir / "generations").iterdir())) == 3
    assert len(ledger.read_store(path)["funds"]["017730"]["pending"]) == 11


def test_v3_reclamation_failure_does_not_undo_commit(tmp_path, monkeypatch, caplog):
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    for day in range(3, 6):
        ledger.flush_observations(
            [("017730", _observation(date=f"2026-08-{day:02d}"))], {},
            path=path,
        )

    def fail_reclaim(_path):
        raise OSError("simulated reclaim failure")

    monkeypatch.setattr(ledger_v3.shutil, "rmtree", fail_reclaim)
    row = _observation(date="2026-08-06")
    result = ledger.flush_observations([("017730", row)], {}, path=path)
    assert result["written"] is True
    assert row["id"] in {item["id"] for item in ledger.read_store(path)["funds"]["017730"]["pending"]}
    assert ledger_v3.collect_garbage(path, budget_seconds=10)["failed"] == 1
    assert "账本旧代次回收失败" in caplog.text


def test_v3_pair_cap_is_shared_across_phases_and_prefers_closed(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    monkeypatch.setattr(ledger, "PAIR_CAP_PER_CANDIDATE", 2)
    old_closed = _observation(date="2026-08-03")
    old_progress = _observation(phase="in_progress", date="2026-08-04")
    pending = _observation(date="2026-08-05")
    for row in (old_closed, old_progress):
        row.update({"official": 0.3, "diff": 0.12, "paired_at": "2026-08-06T00:00:00Z"})
    ledger_v3.write_fund(
        root, "017730",
        {"pending": [pending], "paired": [old_progress, old_closed]},
        paired_loaded=True,
    )
    result = ledger.flush_observations(
        [], {"017730": {"2026-08-05": 0.3}}, path=path,
        now="2026-08-07T00:00:00Z",
    )
    assert result["paired"] == 1
    paired = ledger.read_store(path)["funds"]["017730"]["paired"]
    assert len(paired) == 2
    assert {row["capture_phase"] for row in paired} == {"session_closed"}
    assert {row["id"] for row in paired} == {old_closed["id"], pending["id"]}


def test_v3_pending_only_flush_does_not_parse_paired_partitions(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    ledger_v3.initialize(ledger_v3.directory(path))
    row = _observation()
    ledger.flush_observations([("017730", row)], {}, path=path)
    ledger.flush_observations([], {"017730": {"2026-08-03": 0.3}}, path=path)
    original_read = Path.read_bytes

    def reject_paired_read(target):
        if target.name in {"paired_session_closed.json", "paired_in_progress.json"}:
            raise AssertionError("hot flush read paired partition")
        return original_read(target)

    monkeypatch.setattr(Path, "read_bytes", reject_paired_read)
    result = ledger.flush_observations(
        [("017730", _observation(date="2026-08-04"))], {}, path=path,
    )
    assert result["observed"] == 1
    assert result["written"] is True


def _meta_child(root, timestamp, start, diagnostics):
    ledger_v3.update_meta(
        Path(root), timestamp=timestamp, start_collector=start,
        has_observations=False, producer_diagnostics=diagnostics,
    )


def test_v3_metadata_writers_keep_each_others_fields(tmp_path):
    root = ledger_v3.directory(tmp_path / "valuation_replay_ledger.json")
    ledger_v3.initialize(root)
    diagnostics = {
        "attempted": 1, "accepted": 1, "discarded": 0,
        "discard_reasons": {},
    }
    ctx = get_context("fork")
    workers = [
        ctx.Process(target=_meta_child, args=(str(root), "2026-08-01T00:00:00Z", True, None)),
        ctx.Process(target=_meta_child, args=(str(root), "2026-08-01T00:01:00Z", False, diagnostics)),
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=10)
        assert worker.exitcode == 0
    meta = ledger_v3.read_meta(root)
    assert meta["collector_started_at"] == "2026-08-01T00:00:00Z"
    assert meta["producer_diagnostics"]["attempted"] == 1


def test_v3_mixed_layout_refuses_read_write_until_resume(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    row = _observation()
    store = {"_schema_version": 2, "funds": {
        "017730": {"pending": [row], "paired": []},
    }}
    path.write_text(json.dumps(store), encoding="utf-8")
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    ledger_v3.write_fund(root, "017730", store["funds"]["017730"], paired_loaded=True)
    with pytest.raises(ledger.LedgerError, match="新旧证据账本同时存在"):
        ledger.read_store(path)
    with pytest.raises(ledger.LedgerError, match="新旧证据账本同时存在"):
        ledger.flush_observations([("017730", row)], {}, path=path)
    assert resume(path)["fund_count"] == 1
    result = resume(path, execute=True)
    assert Path(result["archived_v2"]).exists()
    assert ledger.read_store(path) == store


def test_v3_migration_cli_requires_writers_stopped_flag(tmp_path):
    import subprocess
    import sys

    path = tmp_path / "valuation_replay_ledger.json"
    path.write_text('{"_schema_version":2,"funds":{}}', encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "scripts/migrate_valuation_ledger_v3.py",
         "--path", str(path), "--execute"],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 2
    assert "--writers-stopped" in result.stderr
    assert path.exists()
    assert not ledger_v3.directory(path).exists()



def test_v3_partition_read_rejects_replacement_between_stat_and_open(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    row = _observation()
    ledger.flush_observations([("017730", row)], {}, path=path)
    fund_dir = ledger_v3.fund_directory(root, "017730")
    current = json.loads((fund_dir / "CURRENT").read_text())
    target = fund_dir / "generations" / current["generation"] / "pending.json"
    assert ledger_v3._partition(current, fund_dir, "pending", load=True) == [row]
    original_open = os.open
    swapped = False

    def swap_before_open(file, flags, *args, **kwargs):
        nonlocal swapped
        if str(file) == str(target) and not swapped:
            swapped = True
            alternate = target.with_name("alternate.json")
            alternate.write_bytes(b'{"rows":[]}')
            os.replace(alternate, target)
        return original_open(file, flags, *args, **kwargs)

    monkeypatch.setattr(ledger_v3.os, "open", swap_before_open)
    with pytest.raises(ledger.LedgerError, match="身份变化|摘要不符"):
        ledger_v3._partition(current, fund_dir, "pending", load=True, use_cache=False)
    assert swapped


def test_v3_partition_read_rejects_change_after_read(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    row = _observation()
    ledger.flush_observations([("017730", row)], {}, path=path)
    fund_dir = ledger_v3.fund_directory(root, "017730")
    current = json.loads((fund_dir / "CURRENT").read_text())
    target = fund_dir / "generations" / current["generation"] / "pending.json"
    original_fstat = os.fstat
    calls = 0

    def change_after_read(fd):
        nonlocal calls
        result = original_fstat(fd)
        calls += 1
        if calls == 2:
            alternate = target.with_name("alternate.json")
            alternate.write_bytes(b'{"rows":[]}')
            os.replace(alternate, target)
        return result

    monkeypatch.setattr(ledger_v3.os, "fstat", change_after_read)
    with pytest.raises(ledger.LedgerError, match="身份变化"):
        ledger_v3._partition(current, fund_dir, "pending", load=True)
    assert calls >= 2


def test_rollback_recovers_after_second_rename_failure(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    row = _observation()
    store = {"_schema_version": 2, "funds": {
        "017730": {"pending": [row], "paired": []},
    }}
    path.write_text(json.dumps(store), encoding="utf-8")
    migrated = migrate(path, execute=True)
    archived_v2 = Path(migrated["archived_v2"])
    from scripts import migrate_valuation_ledger_v3 as migration

    original_replace = os.replace

    def fail_second(source, target):
        if Path(source) == archived_v2 and Path(target) == path:
            raise OSError("second rename failed")
        return original_replace(source, target)

    monkeypatch.setattr(migration.os, "replace", fail_second)
    with pytest.raises(OSError, match="second rename failed"):
        rollback(path, archived_v2=archived_v2, execute=True)
    marker = ledger_v3.rollback_state_path(path)
    assert marker.is_file()
    assert not path.exists()
    assert not ledger_v3.directory(path).exists()
    assert archived_v2.is_file()
    with pytest.raises(ledger.LedgerError, match="回滚未完成"):
        ledger.read_store(path)
    with pytest.raises(ledger.LedgerError, match="回滚未完成"):
        ledger.flush_observations([], {}, path=path)
    with pytest.raises(ledger.LedgerError, match="回滚未完成"):
        ledger.flush_observations([("017730", _observation(date="2026-08-04"))], {}, path=path)
    assert rollback(path, archived_v2=archived_v2)["recovery_required"]
    monkeypatch.setattr(migration.os, "replace", original_replace)
    restored = rollback(path, archived_v2=archived_v2, execute=True)
    assert not marker.exists()
    assert Path(restored["archived_v3"]).is_dir()
    assert ledger.read_store(path) == store


def test_rollback_recovers_after_final_validation_failure(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    store = {"_schema_version": 2, "funds": {}}
    path.write_text(json.dumps(store), encoding="utf-8")
    migrated = migrate(path, execute=True)
    archived_v2 = Path(migrated["archived_v2"])
    from scripts import migrate_valuation_ledger_v3 as migration

    original_locations = migration._rollback_locations
    calls = 0

    def fail_final(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise OSError("final validation interrupted")
        return original_locations(*args)

    monkeypatch.setattr(migration, "_rollback_locations", fail_final)
    with pytest.raises(OSError, match="final validation interrupted"):
        rollback(path, archived_v2=archived_v2, execute=True)
    assert ledger_v3.rollback_state_path(path).is_file()
    assert path.is_file()
    assert not archived_v2.exists()
    for operation in (migration.migrate, migration.resume):
        for execute in (False, True):
            with pytest.raises(ledger.LedgerError, match="回滚未完成"):
                operation(path, execute=execute)
    assert path.is_file()
    assert not ledger_v3.directory(path).exists()
    monkeypatch.setattr(migration, "_rollback_locations", original_locations)
    restored = rollback(path, archived_v2=archived_v2, execute=True)
    assert Path(restored["archived_v3"]).is_dir()
    assert ledger.read_store(path) == store



def test_structural_memo_refuses_identity_changed_after_digest(tmp_path):
    target = tmp_path / "paired_session_closed.json"
    payload = b'{"rows":[]}'
    target.write_bytes(payload)
    import hashlib
    digest = hashlib.sha256(payload).hexdigest()
    ledger_v3._verified_payload(target, digest, load=False)
    target.write_bytes(b'{"rows":[1]}')
    with pytest.raises(ledger.LedgerError, match="身份与已校验"):
        ledger_v3._mark_structural(target, digest)


def test_new_fund_recovers_empty_directory_and_cleans_failed_staging(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    fund = ledger_v3.fund_directory(root, "017730")
    fund.mkdir()
    row = _observation()
    original_write = ledger_v3._write_atomic
    def fail_current(target, payload):
        if target.name == "CURRENT":
            raise OSError("new fund interrupted")
        return original_write(target, payload)
    monkeypatch.setattr(ledger_v3, "_write_atomic", fail_current)
    with pytest.raises(OSError, match="new fund interrupted"):
        ledger.flush_observations([("017730", row)], {}, path=path)
    assert list(fund.iterdir()) == []
    assert not list(root.glob(".*.staging"))
    monkeypatch.setattr(ledger_v3, "_write_atomic", original_write)
    ledger.flush_observations([("017730", row)], {}, path=path)
    assert ledger.read_store(path)["funds"]["017730"]["pending"] == [row]
    assert not list(root.glob(".*.staging"))


def test_new_fund_never_overwrites_nonempty_directory(tmp_path):
    root = ledger_v3.directory(tmp_path / "valuation_replay_ledger.json")
    ledger_v3.initialize(root)
    fund = ledger_v3.fund_directory(root, "017730")
    fund.mkdir()
    sentinel = fund / "unknown.json"
    sentinel.write_bytes(b"original evidence")
    with pytest.raises(ledger.LedgerError, match="拒绝覆盖"):
        ledger_v3.write_fund(root, "017730", {"pending": [_observation()], "paired": []},
                             paired_loaded=True)
    assert sentinel.read_bytes() == b"original evidence"
    assert not list(root.glob(".*.staging"))


def test_v3_timing_distinguishes_cold_read_noop_and_pairing(tmp_path, monkeypatch):
    """冷读补验、热读不写与下一轮官净配对均有独立观测。"""
    from collections import Counter
    from core import stage_timing
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    row = _observation()
    official = {"017730": {"2026-08-03": 0.3}}
    first = ledger.flush_observations([("017730", row)], official, path=path)
    assert first["paired"] == 0
    monkeypatch.setattr(ledger_v3, "_VERIFIED", {})
    monkeypatch.setattr(ledger_v3, "_STRUCTURAL", {})
    seen = []
    with stage_timing.stage_sink(lambda name, ms: seen.append((name, ms))):
        result = ledger.flush_observations([("017730", row)], {}, path=path)
    assert result == {"observed": 0, "paired": 0, "written": False}
    counts = Counter(name for name, _ in seen)
    assert counts["ledger_v3_load"] == counts["ledger_v3_full_load"] == 1
    assert counts["ledger_v3_read"] > 0
    assert counts["ledger_v3_file_fsync"] == counts["ledger_v3_write"] == 0
    assert all(ms >= 0 for _, ms in seen)
    seen.clear()
    with stage_timing.stage_sink(lambda name, ms: seen.append((name, ms))):
        result = ledger.flush_observations([("017730", row)], {}, path=path)
    assert not result["written"]
    assert "ledger_v3_full_load" not in dict(seen)
    seen.clear()
    with stage_timing.stage_sink(lambda name, ms: seen.append((name, ms))):
        paired = ledger.flush_observations([], official, path=path)
    assert paired["paired"] == 1
    counts = Counter(name for name, _ in seen)
    assert counts["ledger_v3_pair"] == counts["ledger_v3_pair_load"] == 1
    assert counts["ledger_v3_write"] == 1
    assert counts["ledger_v3_file_fsync"] > 0
    assert counts["ledger_v3_dir_fsync"] > 0
    assert len(ledger.read_store(path)["funds"]["017730"]["paired"]) == 1


def test_v3_failed_fsync_is_timed_and_current_is_preserved(tmp_path, monkeypatch):
    """账本强制 fsync 的异常继续抛出，旧 CURRENT 与证据保持完整。"""
    from core import stage_timing
    path = tmp_path / "valuation_replay_ledger.json"
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    ledger.flush_observations([("017730", _observation())], {}, path=path)
    pointer = ledger_v3.fund_directory(root, "017730") / "CURRENT"
    previous = pointer.read_bytes()
    ticks = [10.0]
    monkeypatch.setattr(stage_timing.time, "perf_counter", lambda: ticks[0])
    def fail_fsync(_fd):
        ticks[0] += 0.25
        raise OSError("fsync failed")
    monkeypatch.setattr(ledger_v3.os, "fsync", fail_fsync)
    seen = []
    with stage_timing.stage_sink(lambda name, ms: seen.append((name, ms))):
        with pytest.raises(OSError, match="fsync failed"):
            ledger.flush_observations([("017730", _observation(candidate="fit"))], {}, path=path)
    assert dict(seen)["ledger_v3_file_fsync"] == 250
    assert "ledger_v3_write" in dict(seen)
    assert pointer.read_bytes() == previous
    assert len(ledger.read_store(path)["funds"]["017730"]["pending"]) == 1


def _multiple_generations(path, *, code="017730", count=8):
    root = ledger_v3.directory(path)
    ledger_v3.initialize(root)
    for day in range(3, 3 + count):
        ledger.flush_observations(
            [(code, _observation(code, date=f"2026-08-{day:02d}"))], {}, path=path,
        )
    return root, ledger_v3.fund_directory(root, code)


def test_warm_bytes_cache_eliminates_reads_without_sharing_rows(tmp_path):
    """稳态命中只复用字节，返回结果的嵌套修改不能污染下次读取。"""
    from collections import Counter
    from core import stage_timing
    from core.valuation import ledger_bytes
    ledger_bytes.clear()
    path = tmp_path / "valuation_replay_ledger.json"
    root, _fund = _multiple_generations(path, count=1)
    expected, _, _ = ledger_v3.load_fund(root, "017730")
    seen = []
    with stage_timing.stage_sink(lambda name, ms: seen.append(name)):
        actual, _, _ = ledger_v3.load_fund(root, "017730")
    assert actual == expected
    assert Counter(seen)["ledger_v3_cache_hit"] == 2
    assert Counter(seen)["ledger_v3_read"] == 1  # 固定路径 CURRENT 每次重新打开
    actual["pending"][0]["pipeline_health"]["quote_coverage_ratio"] = 0.01
    assert ledger_v3.load_fund(root, "017730")[0] == expected
    seen.clear()
    with stage_timing.stage_sink(lambda name, ms: seen.append(name)):
        ledger_v3.load_fund(root, "017730", paired=True)
    assert Counter(seen)["ledger_v3_read"] == 5
    assert "ledger_v3_cache_hit" not in seen


def test_cached_partition_rejects_same_size_rewrite_and_restored_mtime(tmp_path):
    """mtime 和长度相同也不能掩盖 ctime 改变后的摘要损坏。"""
    path = tmp_path / "valuation_replay_ledger.json"
    root, fund = _multiple_generations(path, count=1)
    current = ledger_v3._current(fund)
    ledger_v3._partition(current, fund, "pending", load=True)
    target = fund / "generations" / current["generation"] / "pending.json"
    before = target.stat()
    raw = target.read_bytes()
    changed = raw.replace(b'"estimate":0.42', b'"estimate":0.43')
    assert changed != raw and len(changed) == len(raw)
    time.sleep(0.02)  # Make the documented ctime-change precondition real on coarse clocks.
    target.write_bytes(changed)
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert target.stat().st_ctime_ns != before.st_ctime_ns
    with pytest.raises(ledger.LedgerError, match="摘要不符"):
        ledger_v3._partition(current, fund, "pending", load=True)


def test_cached_partition_rejects_symlink_and_hit_identity_race(tmp_path, monkeypatch):
    """缓存命中也核对两侧身份，不跟随新换入的符号链接。"""
    from core.valuation import ledger_bytes
    path = tmp_path / "valuation_replay_ledger.json"
    root, fund = _multiple_generations(path, count=1)
    current = ledger_v3._current(fund)
    target = fund / "generations" / current["generation"] / "pending.json"
    ledger_v3._partition(current, fund, "pending", load=True)
    original = ledger_bytes.get

    def race(key, stamp):
        value = original(key, stamp)
        if key[0] == str(target):
            target.write_bytes(target.read_bytes() + b" ")
        return value

    monkeypatch.setattr(ledger_bytes, "get", race)
    with pytest.raises(ledger.LedgerError, match="身份变化"):
        ledger_v3._partition(current, fund, "pending", load=True)
    monkeypatch.setattr(ledger_bytes, "get", original)
    outside = tmp_path / "outside.json"
    outside.write_bytes(target.read_bytes())
    target.unlink()
    target.symlink_to(outside)
    with pytest.raises(ledger.LedgerError, match="不是常规文件"):
        ledger_v3._partition(current, fund, "pending", load=True)


def test_bytes_cache_bounds_and_hardlink_invalidation(tmp_path, monkeypatch):
    """总字节/条目双上限生效，硬链接 ctime 变化使旧命中失效。"""
    from collections import Counter
    from core import stage_timing
    from core.valuation import ledger_bytes
    ledger_bytes.clear()
    monkeypatch.setattr(ledger_bytes, "MAX_BYTES", 5)
    monkeypatch.setattr(ledger_bytes, "MAX_ENTRIES", 2)
    stamp = (1, 2, 3, 4, 5)
    ledger_bytes.put(("a", None), stamp, b"aa")
    ledger_bytes.put(("b", None), stamp, b"bb")
    assert ledger_bytes.get(("a", None), stamp) == b"aa"
    ledger_bytes.put(("c", None), stamp, b"ccc")
    assert ledger_bytes.get(("b", None), stamp) is None
    assert ledger_bytes._size <= 5 and len(ledger_bytes._entries) <= 2
    ledger_bytes.put(("large", None), stamp, b"xxxxxx")
    assert ledger_bytes.get(("large", None), stamp) is None
    monkeypatch.setattr(ledger_bytes, "MAX_BYTES", 32 * 1024 * 1024)
    path = tmp_path / "valuation_replay_ledger.json"
    root, fund = _multiple_generations(path, count=1)
    current = ledger_v3._current(fund)
    target = fund / "generations" / current["generation"] / "pending.json"
    expected = ledger_v3._partition(current, fund, "pending", load=True)
    # Linux may give write/link the same coarse clock tick: test a real ctime change.
    before_link_ctime = target.stat().st_ctime_ns
    time.sleep(0.02)
    os.link(target, tmp_path / "extra-link")
    assert target.stat().st_ctime_ns != before_link_ctime
    seen = []
    with stage_timing.stage_sink(lambda name, ms: seen.append(name)):
        assert ledger_v3._partition(current, fund, "pending", load=True) == expected
    assert Counter(seen)["ledger_v3_read"] == 1
    assert "ledger_v3_cache_hit" not in seen


def test_current_always_reopens_even_when_stat_identity_is_reused(tmp_path, monkeypatch):
    """CURRENT 固定路径即使出现 stat 身份复用，也不能回退到旧代次。"""
    from core.valuation import ledger_bytes
    path = tmp_path / "valuation_replay_ledger.json"
    root, fund = _multiple_generations(path, count=1)
    pointer = fund / "CURRENT"
    old = ledger_v3._current(fund)
    old_bytes = pointer.read_bytes()
    ledger.flush_observations([("017730", _observation(date="2026-08-04"))], {}, path=path)
    newest = ledger_v3._current(fund)
    assert newest["generation"] != old["generation"]
    stamp = (1, 2, 3, 4, len(old_bytes))
    monkeypatch.setattr(ledger_v3, "_identity", lambda _info: stamp)
    ledger_bytes.put((str(pointer), None), stamp, old_bytes)
    assert ledger_v3._current(fund)["generation"] == newest["generation"]
    assert len(ledger_v3.load_fund(root, "017730")[0]["pending"]) == 2


def test_foreground_flush_never_reclaims_and_maintenance_is_bounded(tmp_path, monkeypatch):
    """写者只发布事实；维护另持锁、有界删除并保留 CURRENT 引用。"""
    path = tmp_path / "valuation_replay_ledger.json"
    with monkeypatch.context() as patch:
        patch.setattr(ledger_v3, "_collect_old_generations",
                      lambda *args, **kwargs: pytest.fail("刷新主链执行了回收"))
        root, fund = _multiple_generations(path, count=8)
    assert len(list((fund / "generations").iterdir())) == 8
    current = ledger_v3._current(fund)
    pointer = (fund / "CURRENT").read_bytes()
    expected = ledger.read_store(path)
    keep = {current["generation"], *current["previous"]}
    result = ledger_v3.collect_garbage(path, max_generations=2, budget_seconds=10)
    assert result["removed"] == 2 and result["backlog"] == 3
    assert keep <= {p.name for p in (fund / "generations").iterdir()}
    for _ in range(2):
        ledger_v3.collect_garbage(path, max_generations=2, budget_seconds=10)
    assert {p.name for p in (fund / "generations").iterdir()} == keep
    assert (fund / "CURRENT").read_bytes() == pointer
    assert ledger.read_store(path) == expected
    assert len(ledger_v3.load_fund(root, "017730")[0]["pending"]) == 8


def test_maintenance_yields_to_reader_and_layout_writer(tmp_path):
    """有共享读者或迁移独占锁时维护立即跳过，不能阻塞业务。"""
    import fcntl
    path = tmp_path / "valuation_replay_ledger.json"
    _root, fund = _multiple_generations(path, count=6)
    with ledger_v3.shared_lock(fund.with_suffix(".lock")):
        result = ledger_v3.collect_garbage(path, budget_seconds=10)
    assert result["skipped"] == 1 and result["removed"] == 0
    with path.with_name(path.name + ".lock").open("rb") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        result = ledger_v3.collect_garbage(path, budget_seconds=10)
    assert result["skipped"] == 1 and result["scanned"] == 0
    assert ledger_v3.collect_garbage(path, budget_seconds=10)["removed"] == 3


def test_maintenance_cursor_and_stop_budget(tmp_path):
    """有限范围轮转不饿死后续基金，停止后不开始新分片。"""
    path = tmp_path / "valuation_replay_ledger.json"
    for code in ("017730", "000001", "000002"):
        _multiple_generations(path, code=code, count=4)
    cursors = []
    cursor = ""
    for _ in range(3):
        result = ledger_v3.collect_garbage(path, cursor=cursor, max_funds=1, budget_seconds=10)
        cursor = result["cursor"]
        cursors.append(cursor)
        assert result["scanned"] == result["removed"] == 1
    assert len(set(cursors)) == 3
    assert ledger_v3.collect_garbage(path, stop=lambda: True)["scanned"] == 0
    assert ledger_v3.collect_garbage(path, budget_seconds=0)["scanned"] == 0


def test_maintenance_refuses_symlink_and_does_not_invent_structure_proof(tmp_path):
    """不跟随旧代次链接，也不为冷启动尚未验过的当前分区补签证明。"""
    path = tmp_path / "valuation_replay_ledger.json"
    root, fund = _multiple_generations(path, count=6)
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "keep"
    sentinel.write_text("unchanged")
    bad = fund / "generations" / ("0" * 32)
    bad.symlink_to(outside, target_is_directory=True)
    assert ledger_v3.collect_garbage(path, budget_seconds=10)["failed"] == 1
    assert sentinel.read_text() == "unchanged"
    bad.unlink()
    ledger_v3._STRUCTURAL.clear()
    assert ledger_v3.collect_garbage(path, budget_seconds=10)["removed"] == 3
    current = ledger_v3._current(fund)
    active = fund / "generations" / current["generation"]
    assert not ledger_v3._structural_valid(active / "paired_ids.json", current["digests"]["paired_ids"])
    assert len(ledger_v3.load_fund(root, "017730")[0]["pending"]) == 6


def _bytes_cache_child(result):
    from core.valuation import ledger_bytes
    result.put((len(ledger_bytes._entries), ledger_bytes._size))


def test_fork_drops_inherited_bytes_cache():
    """子进程不用父进程的字节或缓存锁，父进程自己的缓存保持不变。"""
    from core.valuation import ledger_bytes
    ledger_bytes.clear()
    ledger_bytes.put(("synthetic", None), (1, 2, 3, 4, 5), b"bytes")
    ctx = get_context("fork")
    result = ctx.Queue()
    child = ctx.Process(target=_bytes_cache_child, args=(result,))
    child.start()
    child.join(timeout=5)
    assert child.exitcode == 0
    assert result.get(timeout=1) == (0, 0)
    assert ledger_bytes.get(("synthetic", None), (1, 2, 3, 4, 5)) == b"bytes"
    ledger_bytes.clear()


@pytest.mark.parametrize("damage", ["previous-list", "previous-dict", "surrogate-code"])
def test_maintenance_isolates_unexpected_shard_errors(tmp_path, damage):
    """JSON 类型/编码损坏只影响该分片，不阻断后续分片回收和游标推进。"""
    path = tmp_path / "valuation_replay_ledger.json"
    funds = []
    for code in ("017730", "000001"):
        _root, fund = _multiple_generations(path, code=code, count=4)
        funds.append(fund)
    broken, healthy = sorted(funds)
    pointer = broken / "CURRENT"
    current = json.loads(pointer.read_bytes())
    if damage == "surrogate-code":
        current["code"] = "\ud800"
    else:
        current["previous"] = [[]] if damage == "previous-list" else [{}]
    pointer.write_text(json.dumps(current), encoding="utf-8")
    result = ledger_v3.collect_garbage(path, budget_seconds=10)
    assert result["failed"] == 1 and result["scanned"] == 2
    assert result["cursor"] == healthy.name and result["removed"] == 1
    assert len(list((healthy / "generations").iterdir())) == 3
    assert len(list((broken / "generations").iterdir())) == 4


def test_proof_cache_refreshes_recently_used_entries(tmp_path, monkeypatch):
    """接近容量时重验/命中的证明优先保留，维护不能先淘汰刚续期的旧键。"""
    import hashlib
    monkeypatch.setattr(ledger_v3, "_VERIFIED", {})
    monkeypatch.setattr(ledger_v3, "_STRUCTURAL", {})
    monkeypatch.setattr(ledger_v3, "_VERIFIED_LIMIT", 2)
    files = []
    for name in ("a", "b", "c"):
        path = tmp_path / name
        path.write_bytes(name.encode())
        files.append((path, hashlib.sha256(name.encode()).hexdigest()))
    for path, digest in files[:2]:
        ledger_v3._verified_payload(path, digest, load=False)
        ledger_v3._mark_structural(path, digest)
    path, digest = files[0]
    ledger_v3._verified_payload(path, digest, load=False)
    assert ledger_v3._structural_valid(path, digest)
    path, digest = files[2]
    ledger_v3._verified_payload(path, digest, load=False)
    ledger_v3._mark_structural(path, digest)
    assert (str(files[0][0]), files[0][1]) in ledger_v3._VERIFIED
    assert (str(files[1][0]), files[1][1]) not in ledger_v3._VERIFIED
    assert str(files[0][0]) in ledger_v3._STRUCTURAL
    assert str(files[1][0]) not in ledger_v3._STRUCTURAL

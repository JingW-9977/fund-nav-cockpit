#!/usr/bin/env python3
"""用临时合成数据复现首页存储热路径、旧布局开销与同进程争用。"""

from __future__ import annotations

import argparse
from itertools import count
import json
import logging
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from threading import Barrier

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config, nav_confirm_log, quant_cache_store  # noqa: E402
from core.user_store import UserStore, overlay_user_cache  # noqa: E402
from core.valuation import evidence_ledger, ledger_v3  # noqa: E402


LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
logger = logging.getLogger("dashboard_storage_benchmark")


@dataclass(frozen=True)
class Fixture:
    normal_store: UserStore
    admin_store: UserStore
    ledger_path: Path
    legacy_cache_path: Path
    legacy_ledger_path: Path
    pending_by_code: dict[str, dict]
    global_cache_count: int
    ledger_fund_count: int


@contextmanager
def _isolated_storage(root: Path):
    """把热路径可能读取的全局文件全部重定向到临时目录。"""
    old_data_dir = config.DATA_DIR
    old_cache_file = config.CACHE_FILE
    old_nav_file = nav_confirm_log._LOG_FILE
    data_dir = root / "data"
    data_dir.mkdir(parents=True)
    config.DATA_DIR = data_dir
    config.CACHE_FILE = data_dir / "quant_engine_cache.json"
    nav_confirm_log._LOG_FILE = data_dir / "nav_confirm_log.json"
    nav_confirm_log._reset_mem_cache()
    try:
        # web.services 会在 import 时打开审计日志，须先隔离 DATA_DIR。
        global fund_ops, sanitize_fund_list, returns_service
        from web import fund_ops
        from web.fund_sanitizer import sanitize_fund_list
        from web.services import portfolio_returns_service as returns_service

        yield data_dir
    finally:
        nav_confirm_log._reset_mem_cache()
        returns_service._reset_returns_nav_cache_memo()
        nav_confirm_log._LOG_FILE = old_nav_file
        config.CACHE_FILE = old_cache_file
        config.DATA_DIR = old_data_dir


def _fund_row(index: int) -> dict:
    code = f"{index + 1:06d}"
    shares = Decimal("1000") + Decimal(index % 17)
    cost = Decimal("1.1000") + Decimal(index % 13) / Decimal("10000")
    return {
        "code": code,
        "name": f"合成基金{code}",
        "shares": shares,
        "cost": cost,
        "total_cost": (shares * cost).quantize(Decimal("0.00000001")),
        "created": "2026-01-05",
        "history": [],
        "pending_sells": [],
        "failed_pending": [],
        "pending_buys": [],
    }


def _cache_entry(index: int) -> dict:
    nav = Decimal("1.2000") + Decimal(index % 19) / Decimal("10000")
    return {
        "actual": {
            "date": "2026-09-30",
            "nav": str(nav),
            "base_nav": str(nav - Decimal("0.0012")),
            "rate": 0.1,
            "dwjz": str(nav),
            "ljjz": str(nav + Decimal("0.0800")),
        },
        "last_est": {"date": "2026-10-01", "rate": 0.16, "source": "合成离线样本"},
        "error_history": [
            {
                "date": (date(2026, 9, 30) - timedelta(days=day)).isoformat(),
                "diff": round(((index + day) % 9 - 4) / 100, 4),
                "diff_display": round(((index + day) % 7 - 3) / 100, 4),
                "display_policy_version": "display_policy_v1",
            }
            for day in range(15)
        ],
        "candidate_errors": {
            candidate: [
                {
                    "date": (date(2026, 9, 30) - timedelta(days=day)).isoformat(),
                    "diff": round(((index + day + offset) % 11 - 5) / 100, 4),
                }
                for day in range(10)
            ]
            for offset, candidate in enumerate(("hybrid", "gsz", "fit"))
        },
    }


def _pending_observation(code: str) -> dict:
    row, reasons = evidence_ledger.make_observation_with_reasons(
        code=code,
        candidate="holding_top10",
        formula_version="holding_v2",
        basket_fingerprint=f"synthetic-{code}",
        target_nav_date="2026-10-01",
        estimate=0.42,
        capture_phase=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="us",
        eligible=True,
        pipeline_health={"quote_coverage_ratio": 0.9},
        display_policy_version="display_policy_v1",
        captured_at="2026-10-01T20:00:00Z",
    )
    if row is None or reasons:
        raise RuntimeError(f"合成 pending 行构造失败:{reasons}")
    return row


def _paired_observation(code: str, day: int) -> dict:
    target = date(2026, 9, 30) - timedelta(days=day)
    row, reasons = evidence_ledger.make_observation_with_reasons(
        code=code,
        candidate="holding_top10",
        formula_version="holding_v2",
        basket_fingerprint=f"synthetic-{code}",
        target_nav_date=target.isoformat(),
        estimate=round(0.42 + day / 1000, 6),
        capture_phase=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="us",
        eligible=True,
        pipeline_health={"quote_coverage_ratio": 0.9},
        display_policy_version="display_policy_v1",
        captured_at=f"{target.isoformat()}T20:00:00Z",
    )
    if row is None or reasons:
        raise RuntimeError(f"合成 paired 行构造失败:{reasons}")
    official = round(0.40 + day / 1000, 6)
    row.update({
        "official": official,
        "diff": round(row["estimate"] - official, 6),
        "paired_at": "2026-10-01T23:00:00Z",
    })
    return row


def _write_account(store: UserStore, funds: list[dict]) -> None:
    safe_funds = sanitize_fund_list(
        funds, consumer="benchmark_fixture", scope=store.username,
    )
    with store.lock:
        store.save_funds(safe_funds)
        store.save_user_cache({
            item.get("code"): {
                "buy_ljjz_map": {
                    item.get("created"): {"ljjz": "1.1000", "dwjz": "1.1000"},
                },
            }
            for item in safe_funds
        })


def _nav_records(count: int) -> list[dict]:
    latest = date(2026, 9, 30)
    return [
        {
            "FSRQ": (latest - timedelta(days=index)).isoformat(),
            "DWJZ": f"{1 + index / 100000:.6f}",
            "JZZZL": "0.01",
            "FHFCZ": "",
            "FHFCBZ": "",
        }
        for index in range(count)
    ]


def _write_returns_fixture(store: UserStore, fund_count: int, record_count: int) -> Path:
    records = _nav_records(record_count)
    now = time.time() - 1
    max_pages = min(250, max(2, (record_count + 19) // 20))
    funds = {
        f"{index + 1:06d}": returns_service._make_nav_cache_entry(
            f"{index + 1:06d}", records, now, now, max_pages,
        )
        for index in range(fund_count)
    }
    path = returns_service._returns_nav_cache_path(store)
    path.write_text(
        json.dumps(
            {"schema": returns_service._NAV_DISK_CACHE_SCHEMA, "funds": funds},
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )
    return path


def _write_fixture(
    data_dir: Path,
    *,
    global_cache_count: int,
    ledger_fund_count: int,
    normal_count: int,
    admin_count: int,
    paired_rows: int,
    returns_funds: int,
    returns_records: int,
) -> Fixture:
    """用正式分片写契约构造全局集，并另存旧单文件布局作 CPU 对照。"""
    all_funds = sanitize_fund_list(
        [_fund_row(index) for index in range(global_cache_count)],
        consumer="benchmark_fixture",
        scope="synthetic_global",
    )
    normal_store = UserStore(f"normal_{global_cache_count}")
    admin_store = UserStore(f"admin_{global_cache_count}")
    _write_account(normal_store, all_funds[:normal_count])
    _write_account(admin_store, all_funds[:admin_count])

    cache = {
        item.get("code"): _cache_entry(index)
        for index, item in enumerate(all_funds)
    }
    quant_cache_store.ensure_manifest(
        config.CACHE_FILE, config.CACHE_VERSION, config.save_json_file,
    )
    quant_cache_store.save(
        config.CACHE_FILE,
        config.CACHE_VERSION,
        cache,
        config.CacheSnapshot,
        config.save_json_file,
        config.state_file_lock,
    )
    legacy_cache_path = data_dir / "legacy_quant_engine_cache.json"
    config.save_json_file(legacy_cache_path, {
        "_version": config.CACHE_VERSION,
        "_entry_versions": {code: 1 for code in cache},
        **cache,
    })

    ledger_path = data_dir / "valuation_replay_ledger.json"
    ledger_root = ledger_v3.directory(ledger_path)
    ledger_v3.initialize(ledger_root)
    pending_by_code = {}
    legacy_funds = {}
    for item in all_funds[:ledger_fund_count]:
        code = item.get("code")
        pending = _pending_observation(code)
        paired = [_paired_observation(code, day) for day in range(paired_rows)]
        entry = {"pending": [pending], "paired": paired}
        ledger_v3.write_fund(ledger_root, code, entry, paired_loaded=True)
        pending_by_code[code] = pending
        legacy_funds[code] = entry
    ledger_v3.update_meta(
        ledger_root,
        timestamp="2026-10-01T23:00:00Z",
        start_collector=False,
        has_observations=True,
    )
    legacy_ledger_path = data_dir / "legacy_valuation_replay_ledger.json"
    config.save_json_file(legacy_ledger_path, {
        "_schema_version": evidence_ledger.SCHEMA_VERSION,
        "funds": legacy_funds,
    })

    nav_confirm_log.log_file_path().write_text("{}", encoding="utf-8")
    _write_returns_fixture(normal_store, returns_funds, returns_records)
    return Fixture(
        normal_store=normal_store,
        admin_store=admin_store,
        ledger_path=ledger_path,
        legacy_cache_path=legacy_cache_path,
        legacy_ledger_path=legacy_ledger_path,
        pending_by_code=pending_by_code,
        global_cache_count=global_cache_count,
        ledger_fund_count=ledger_fund_count,
    )


def _monitor_data(funds: list[dict]) -> dict:
    safe_funds = sanitize_fund_list(
        funds, consumer="benchmark_monitor", scope="synthetic",
    )
    return {
        "fund_list": safe_funds,
        "results": [
            {
                "code": item.get("code"),
                "name": item.get("name"),
                "success": True,
                "est_rate": 0.16,
                "is_today_real": True,
                "region": "A",
            }
            for item in safe_funds
        ],
    }


def _thread_timed(callable_) -> dict:
    wall_started = time.perf_counter()
    cpu_started = time.thread_time()
    value = callable_()
    wall_ms = (time.perf_counter() - wall_started) * 1000
    cpu_ms = (time.thread_time() - cpu_started) * 1000
    return {
        "value": value,
        "wall_ms": wall_ms,
        "cpu_ms": cpu_ms,
        "wait_ms": max(0.0, wall_ms - cpu_ms),
    }


def _scoped_projection(store: UserStore) -> dict:
    total_started = time.perf_counter()
    total_cpu_started = time.thread_time()

    def load_inputs():
        funds = sanitize_fund_list(
            store.load_funds(), consumer="benchmark_load", scope=store.username,
        )
        codes = tuple(item.get("code") for item in funds)
        cache = dict(config.load_cache_readonly_view(codes))
        overlay_user_cache(cache, store.load_user_cache())
        return funds, cache

    loaded = _thread_timed(load_inputs)
    funds, cache = loaded["value"]
    projected = _thread_timed(
        lambda: fund_ops._build_positions_from_cache(cache, funds, _monitor_data(funds)),
    )
    total_wall_ms = (time.perf_counter() - total_started) * 1000
    total_cpu_ms = (time.thread_time() - total_cpu_started) * 1000
    return {
        "load_wall_ms": loaded["wall_ms"],
        "load_cpu_ms": loaded["cpu_ms"],
        "project_wall_ms": projected["wall_ms"],
        "project_cpu_ms": projected["cpu_ms"],
        "total_wall_ms": total_wall_ms,
        "total_cpu_ms": total_cpu_ms,
        "wait_ms": max(0.0, total_wall_ms - total_cpu_ms),
        "positions": len(projected["value"]["positions"]),
    }


def _reset_cache_memos() -> None:
    quant_cache_store._memo.clear()
    nav_confirm_log._reset_mem_cache()


def _reset_ledger_memos() -> None:
    with evidence_ledger._ROW_VALIDATION_CACHE_LOCK:
        evidence_ledger._ROW_VALIDATION_CACHE.clear()
    with evidence_ledger._STORE_VALIDATION_CACHE_LOCK:
        evidence_ledger._STORE_VALIDATION_CACHE.clear()
    with ledger_v3._VERIFIED_GUARD:
        ledger_v3._VERIFIED.clear()
        ledger_v3._STRUCTURAL.clear()


def _median_runs(callable_, iterations: int) -> dict:
    samples = [callable_() for _index in range(iterations)]
    numeric = (
        "load_wall_ms", "load_cpu_ms", "project_wall_ms", "project_cpu_ms",
        "total_wall_ms", "total_cpu_ms", "wait_ms",
    )
    result = {
        key: statistics.median(sample[key] for sample in samples)
        for key in numeric
    }
    result["positions"] = samples[-1]["positions"]
    return result


def _log_projection(label: str, result: dict) -> None:
    logger.info(
        "%s positions=%d load_wall_ms=%.2f load_thread_cpu_ms=%.2f "
        "project_wall_ms=%.2f project_thread_cpu_ms=%.2f total_wall_ms=%.2f "
        "total_thread_cpu_ms=%.2f wait_ms=%.2f",
        label,
        result["positions"], result["load_wall_ms"], result["load_cpu_ms"],
        result["project_wall_ms"], result["project_cpu_ms"], result["total_wall_ms"],
        result["total_cpu_ms"], result["wait_ms"],
    )


def _pending_variant(row: dict, sequence: int) -> dict:
    """保持 observation ID 不变，只模拟下一轮估值数值发生变化。"""
    updated = dict(row)
    updated["estimate"] = round(0.42 + sequence / 1_000_000, 6)
    if updated.get("id") != row.get("id"):
        raise RuntimeError("合成 pending 更新意外改变 observation ID")
    return updated


def _flush_pending(
    fixture: Fixture,
    store: UserStore,
    *,
    update_sequence: int | None = None,
) -> dict:
    funds = sanitize_fund_list(
        store.load_funds(), consumer="benchmark_ledger", scope=store.username,
    )
    observations = [
        (
            item.get("code"),
            (_pending_variant(fixture.pending_by_code[item.get("code")], update_sequence)
             if update_sequence is not None
             else fixture.pending_by_code[item.get("code")]),
        )
        for item in funds
        if item.get("code") in fixture.pending_by_code
    ]
    return evidence_ledger.flush_observations(
        observations, {}, path=fixture.ledger_path, now="2026-10-01T23:30:00Z",
    )


def _benchmark_pending_writes(
    fixture: Fixture,
    store: UserStore,
    *,
    scope_name: str,
    start_sequence: int,
    iterations: int,
) -> int:
    """预热一次后测同 ID pending 更新；每轮都须真实写盘且不得发生配对。"""
    expected = {"observed": 0, "paired": 0, "written": True}
    primed = _flush_pending(
        fixture,
        store,
        update_sequence=start_sequence,
    )
    if primed != expected:
        raise RuntimeError(f"{scope_name} pending 写预热未真实落盘:{primed}")
    samples = []
    for offset in range(1, iterations + 1):
        sequence = start_sequence + offset
        sample = _thread_timed(lambda sequence=sequence: _flush_pending(
            fixture,
            store,
            update_sequence=sequence,
        ))
        if sample["value"] != expected:
            raise RuntimeError(f"{scope_name} pending 更新未真实落盘:{sample['value']}")
        samples.append(sample)
    logger.info(
        "ledger_pending_write scope=%s iterations=%d wall_p50_ms=%.2f "
        "thread_cpu_p50_ms=%.2f wait_p50_ms=%.2f written=true paired=0 observed=0 "
        "paired_guard=sha256_recheck_without_json_parse",
        scope_name,
        iterations,
        statistics.median(item["wall_ms"] for item in samples),
        statistics.median(item["cpu_ms"] for item in samples),
        statistics.median(item["wait_ms"] for item in samples),
    )
    return start_sequence + iterations


def _assert_history_retained(
    fixture: Fixture,
    store: UserStore,
    *,
    paired_rows: int,
) -> None:
    """写基准后逐基金回读，确认 pending 更新没有删除 paired 历史。"""
    funds = sanitize_fund_list(
        store.load_funds(), consumer="benchmark_ledger_verify", scope=store.username,
    )
    ledger_root = ledger_v3.directory(fixture.ledger_path)
    for item in funds:
        code = item.get("code")
        entry, _paired_ids, _current = ledger_v3.load_fund(
            ledger_root, code, paired=True,
        )
        if len(entry["pending"]) != 1 or len(entry["paired"]) != paired_rows:
            raise RuntimeError(
                f"pending 更新后历史行数变化:{code} "
                f"pending={len(entry['pending'])} paired={len(entry['paired'])}",
            )


def _legacy_cycle(fixture: Fixture, store: UserStore) -> dict:
    funds = sanitize_fund_list(
        store.load_funds(), consumer="benchmark_legacy", scope=store.username,
    )
    codes = tuple(item.get("code") for item in funds)
    cache_load = _thread_timed(lambda: config.read_cache_at(fixture.legacy_cache_path, codes))
    cache = cache_load["value"]
    overlay_user_cache(cache, store.load_user_cache())
    projected = _thread_timed(
        lambda: fund_ops._build_positions_from_cache(cache, funds, _monitor_data(funds)),
    )
    ledger_reads = _thread_timed(lambda: (
        evidence_ledger.read_store(fixture.legacy_ledger_path),
        evidence_ledger.read_store(fixture.legacy_ledger_path),
    ))
    return {
        "cache_wall_ms": cache_load["wall_ms"],
        "cache_cpu_ms": cache_load["cpu_ms"],
        "project_wall_ms": projected["wall_ms"],
        "project_cpu_ms": projected["cpu_ms"],
        "ledger2_wall_ms": ledger_reads["wall_ms"],
        "ledger2_cpu_ms": ledger_reads["cpu_ms"],
        "positions": len(projected["value"]["positions"]),
    }


def _returns_read(store: UserStore, codes: tuple[str, ...]) -> int:
    return len(returns_service._load_returns_nav_cache(store, codes))


def _admin_refresh_storage(fixture: Fixture, update_sequence: int) -> dict:
    flush_result = _flush_pending(
        fixture,
        fixture.admin_store,
        update_sequence=update_sequence,
    )
    if flush_result != {"observed": 0, "paired": 0, "written": True}:
        raise RuntimeError(f"admin pending 更新未真实落盘:{flush_result}")
    return _scoped_projection(fixture.admin_store)


def _run_concurrent(tasks: dict[str, object]) -> dict:
    barrier = Barrier(len(tasks) + 1)

    def run_one(callable_):
        barrier.wait()
        return _thread_timed(callable_)

    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        futures = {name: pool.submit(run_one, callable_) for name, callable_ in tasks.items()}
        started = time.perf_counter()
        barrier.wait()
        results = {name: future.result() for name, future in futures.items()}
        wall_ms = (time.perf_counter() - started) * 1000
    return {"wall_ms": wall_ms, "tasks": results}


def _log_task(label: str, result: dict) -> None:
    logger.info(
        "%s wall_ms=%.2f thread_cpu_ms=%.2f wait_ms=%.2f",
        label, result["wall_ms"], result["cpu_ms"], result["wait_ms"],
    )


def _contention_benchmark(
    fixture: Fixture,
    iterations: int,
    *,
    start_sequence: int,
) -> None:
    normal_funds = sanitize_fund_list(
        fixture.normal_store.load_funds(),
        consumer="benchmark_contention",
        scope=fixture.normal_store.username,
    )
    normal_codes = tuple(item.get("code") for item in normal_funds)
    update_sequences = count(start_sequence)
    tasks = {
        "normal_projection": lambda: _scoped_projection(fixture.normal_store),
        "returns_read": lambda: _returns_read(fixture.normal_store, normal_codes),
        "admin_refresh": lambda: _admin_refresh_storage(
            fixture, next(update_sequences),
        ),
    }

    _reset_cache_memos()
    cold_normal = _thread_timed(tasks["normal_projection"])
    returns_service._reset_returns_nav_cache_memo()
    cold_returns = _thread_timed(tasks["returns_read"])
    _reset_cache_memos()
    cold_admin = _thread_timed(tasks["admin_refresh"])
    for name, result in (
        ("cold_baseline.normal", cold_normal),
        ("cold_baseline.returns", cold_returns),
        ("cold_baseline.admin", cold_admin),
    ):
        _log_task(name, result)

    _reset_cache_memos()
    returns_service._reset_returns_nav_cache_memo()
    cold_combined = _run_concurrent(tasks)
    logger.info("cold_combined wall_ms=%.2f", cold_combined["wall_ms"])
    for name, result in cold_combined["tasks"].items():
        _log_task(f"cold_combined.{name}", result)

    for callable_ in tasks.values():
        callable_()
    warm_samples = [_run_concurrent(tasks) for _index in range(iterations)]
    logger.info(
        "warm_combined iterations=%d wall_p50_ms=%.2f",
        iterations,
        statistics.median(sample["wall_ms"] for sample in warm_samples),
    )
    for name in tasks:
        medians = {
            key: statistics.median(sample["tasks"][name][key] for sample in warm_samples)
            for key in ("wall_ms", "cpu_ms", "wait_ms")
        }
        _log_task(f"warm_combined.{name}", medians)


def _tree_bytes(path: Path) -> int:
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _benchmark_fixture(fixture: Fixture, args: argparse.Namespace) -> None:
    cache_bytes = _tree_bytes(quant_cache_store.directory(config.CACHE_FILE))
    ledger_bytes = _tree_bytes(ledger_v3.directory(fixture.ledger_path))
    returns_bytes = returns_service._returns_nav_cache_path(fixture.normal_store).stat().st_size
    logger.info(
        "fixture global_cache=%d ledger_funds=%d cache_mib=%.2f ledger_mib=%.2f "
        "legacy_cache_mib=%.2f legacy_ledger_mib=%.2f returns_mib=%.2f",
        fixture.global_cache_count,
        fixture.ledger_fund_count,
        cache_bytes / 1024 / 1024,
        ledger_bytes / 1024 / 1024,
        fixture.legacy_cache_path.stat().st_size / 1024 / 1024,
        fixture.legacy_ledger_path.stat().st_size / 1024 / 1024,
        returns_bytes / 1024 / 1024,
    )

    _reset_ledger_memos()
    cold_flush = _thread_timed(lambda: _flush_pending(fixture, fixture.admin_store))
    hot_flushes = [
        _thread_timed(lambda: _flush_pending(fixture, fixture.admin_store))
        for _index in range(args.iterations)
    ]
    cold_result = cold_flush["value"]
    if cold_result["observed"] or cold_result["paired"]:
        raise RuntimeError(f"账本 cold 重复观测改变样本:{cold_result}")
    if any(item["value"] != {"observed": 0, "paired": 0, "written": False}
           for item in hot_flushes):
        raise RuntimeError("账本 hot 重复观测发生写入或配对")
    logger.info(
        "ledger_flush admin_scope=%d cold_wall_ms=%.2f cold_thread_cpu_ms=%.2f "
        "cold_written=%s hot_wall_p50_ms=%.2f hot_thread_cpu_p50_ms=%.2f",
        args.admin_funds,
        cold_flush["wall_ms"],
        cold_flush["cpu_ms"],
        cold_result["written"],
        statistics.median(item["wall_ms"] for item in hot_flushes),
        statistics.median(item["cpu_ms"] for item in hot_flushes),
    )

    normal_last_sequence = _benchmark_pending_writes(
        fixture,
        fixture.normal_store,
        scope_name=f"normal:{args.normal_funds}",
        start_sequence=100,
        iterations=args.iterations,
    )
    admin_last_sequence = _benchmark_pending_writes(
        fixture,
        fixture.admin_store,
        scope_name=f"admin:{args.admin_funds}",
        start_sequence=normal_last_sequence + 100,
        iterations=args.iterations,
    )
    _assert_history_retained(
        fixture,
        fixture.admin_store,
        paired_rows=args.paired_rows,
    )

    for label, store in (("normal", fixture.normal_store), ("admin", fixture.admin_store)):
        _reset_cache_memos()
        cold = _scoped_projection(store)
        warm = _median_runs(lambda: _scoped_projection(store), args.iterations)
        _log_projection(f"scoped_cold.{label}", cold)
        _log_projection(f"scoped_warm.{label}", warm)

        _reset_ledger_memos()
        legacy = _legacy_cycle(fixture, store)
        logger.info(
            "legacy_model.%s positions=%d full_cache_wall_ms=%.2f "
            "full_cache_thread_cpu_ms=%.2f project_wall_ms=%.2f "
            "project_thread_cpu_ms=%.2f ledger_public_read2x_wall_ms=%.2f "
            "ledger_public_read2x_thread_cpu_ms=%.2f",
            label,
            legacy["positions"],
            legacy["cache_wall_ms"],
            legacy["cache_cpu_ms"],
            legacy["project_wall_ms"],
            legacy["project_cpu_ms"],
            legacy["ledger2_wall_ms"],
            legacy["ledger2_cpu_ms"],
        )

    # legacy 对照会清正式 v3 的结构 memo；争用验收前显式恢复 scheduled refresh 的热读状态。
    warmed_flush = _flush_pending(
        fixture,
        fixture.admin_store,
        update_sequence=admin_last_sequence,
    )
    if warmed_flush != {"observed": 0, "paired": 0, "written": False}:
        raise RuntimeError(f"争用前账本预热意外写入:{warmed_flush}")
    _contention_benchmark(
        fixture,
        args.iterations,
        start_sequence=admin_last_sequence + 1,
    )


def run(args: argparse.Namespace) -> int:
    logger.info(
        "scope=scoped_cache+positions+ledger_pending_flush+contention "
        "legacy_model=full_cache+ledger_public_read2x "
        "contention_admin=real_pending_write+scoped_cache+positions "
        "excludes=network,monitor_math,page_assembly,first_http data=temporary_synthetic "
        "iterations=%d paired_rows=%d",
        args.iterations,
        args.paired_rows,
    )
    with tempfile.TemporaryDirectory(prefix="fund-dashboard-storage-") as temp_dir:
        benchmark_root = Path(temp_dir)
        for global_count in args.global_cache:
            fixture_root = benchmark_root / str(global_count)
            fixture_root.mkdir()
            ledger_count = global_count * args.current_ledger_funds // args.current_cache_funds
            with _isolated_storage(fixture_root) as data_dir:
                fixture = _write_fixture(
                    data_dir,
                    global_cache_count=global_count,
                    ledger_fund_count=ledger_count,
                    normal_count=args.normal_funds,
                    admin_count=args.admin_funds,
                    paired_rows=args.paired_rows,
                    returns_funds=args.returns_funds,
                    returns_records=args.returns_records,
                )
                _benchmark_fixture(fixture, args)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--global-cache", type=int, nargs="+", default=[450, 900])
    parser.add_argument("--current-cache-funds", type=int, default=450)
    parser.add_argument("--current-ledger-funds", type=int, default=418)
    parser.add_argument("--normal-funds", type=int, default=48)
    parser.add_argument("--admin-funds", type=int, default=406)
    parser.add_argument("--paired-rows", type=int, default=21)
    parser.add_argument("--returns-funds", type=int, default=450)
    parser.add_argument("--returns-records", type=int, default=200)
    parser.add_argument("--iterations", type=int, default=3)
    args = parser.parse_args()
    positive = (
        *args.global_cache,
        args.current_cache_funds,
        args.current_ledger_funds,
        args.normal_funds,
        args.admin_funds,
        args.paired_rows,
        args.returns_funds,
        args.returns_records,
        args.iterations,
    )
    if min(positive) < 1:
        parser.error("所有规模与迭代参数必须为正整数")
    if max(args.normal_funds, args.admin_funds) > min(args.global_cache):
        parser.error("账户基金数不能超过最小全局 cache 规模")
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    try:
        return run(args)
    except Exception:  # noqa: BLE001 - 离线诊断入口统一记录错误并返回非零。
        logger.exception("首页存储与争用基准失败")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

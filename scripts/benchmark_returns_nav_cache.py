#!/usr/bin/env python3
"""用临时合成官净文件复现收益缓存 parse/hash/deepcopy 成本。"""

from __future__ import annotations

import argparse
import json
import logging
import math
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from web.services import portfolio_returns_service as returns_service  # noqa: E402


LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
logger = logging.getLogger("returns_nav_cache_benchmark")


def _percentile(values: list[float], percentile: float) -> float:
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * percentile) - 1)
    return ordered[index]


def _records(count: int) -> list[dict]:
    """生成日期唯一、可通过真实复权校验的官净行。"""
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


def _write_fixture(root: Path, fund_count: int, records_per_fund: int) -> SimpleNamespace:
    store = SimpleNamespace(username="synthetic", root=root)
    now = time.time() - 1
    records = _records(records_per_fund)
    max_pages = min(250, max(2, math.ceil(records_per_fund / 20)))
    funds = {
        f"{index:06d}": returns_service._make_nav_cache_entry(
            f"{index:06d}", records, now, now, max_pages,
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
    return store


def _measure(callable_) -> tuple[float, float]:
    wall_start = time.perf_counter()
    cpu_start = time.process_time()
    callable_()
    return (
        (time.perf_counter() - wall_start) * 1000,
        (time.process_time() - cpu_start) * 1000,
    )


def run(args: argparse.Namespace) -> int:
    with tempfile.TemporaryDirectory(prefix="fund-returns-nav-") as temp_dir:
        store = _write_fixture(Path(temp_dir), args.funds, args.records)
        path = returns_service._returns_nav_cache_path(store)
        selected = [f"{index:06d}" for index in range(min(args.selected, args.funds))]

        returns_service._reset_returns_nav_cache_memo()
        cold_wall, cold_cpu = _measure(
            lambda: returns_service._load_returns_nav_cache(store, selected),
        )
        warm = [
            _measure(lambda: returns_service._load_returns_nav_cache(store, selected))
            for _index in range(args.iterations)
        ]
        full_wall, full_cpu = _measure(
            lambda: returns_service._load_returns_nav_cache(store),
        )

        returns_service._reset_returns_nav_cache_memo()
        cold_concurrent_start = time.perf_counter()
        cold_concurrent_cpu_start = time.process_time()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            cold_counts = list(pool.map(
                lambda _index: len(returns_service._load_returns_nav_cache(store, selected)),
                range(args.workers),
            ))
        cold_concurrent_wall = (time.perf_counter() - cold_concurrent_start) * 1000
        cold_concurrent_cpu = (time.process_time() - cold_concurrent_cpu_start) * 1000

        concurrent_start = time.perf_counter()
        concurrent_cpu_start = time.process_time()
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            counts = list(pool.map(
                lambda _index: len(returns_service._load_returns_nav_cache(store, selected)),
                range(args.workers),
            ))
        concurrent_wall = (time.perf_counter() - concurrent_start) * 1000
        concurrent_cpu = (time.process_time() - concurrent_cpu_start) * 1000

        warm_wall = [item[0] for item in warm]
        warm_cpu = [item[1] for item in warm]
        logger.info(
            "fixture size_mib=%.2f funds=%d records_per_fund=%d selected=%d",
            path.stat().st_size / 1024 / 1024,
            args.funds,
            args.records,
            len(selected),
        )
        logger.info("cold scoped wall_ms=%.2f cpu_ms=%.2f", cold_wall, cold_cpu)
        logger.info(
            "warm scoped iterations=%d wall_p50_ms=%.2f wall_p95_ms=%.2f "
            "cpu_p50_ms=%.2f",
            args.iterations,
            statistics.median(warm_wall),
            _percentile(warm_wall, 0.95),
            statistics.median(warm_cpu),
        )
        logger.info("warm full wall_ms=%.2f cpu_ms=%.2f", full_wall, full_cpu)
        logger.info(
            "cold concurrent workers=%d wall_ms=%.2f cpu_ms=%.2f counts=%s",
            args.workers,
            cold_concurrent_wall,
            cold_concurrent_cpu,
            cold_counts,
        )
        logger.info(
            "warm concurrent workers=%d wall_ms=%.2f cpu_ms=%.2f counts=%s",
            args.workers,
            concurrent_wall,
            concurrent_cpu,
            counts,
        )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--funds", type=int, default=450)
    parser.add_argument("--records", type=int, default=200)
    parser.add_argument("--selected", type=int, default=48)
    parser.add_argument("--iterations", type=int, default=8)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    if min(args.funds, args.records, args.selected, args.iterations, args.workers) < 1:
        parser.error("所有参数必须为正整数")
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)
    try:
        return run(args)
    except Exception:  # noqa: BLE001 - 离线诊断入口统一记录错误并返回非零。
        logger.exception("收益官净缓存压测失败")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

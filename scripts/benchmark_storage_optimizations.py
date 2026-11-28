"""只用合成文件，对照 main 基线与当前存储实现；不读生产数据或请求网络。"""
import argparse
import ast
from collections import Counter, defaultdict
from contextlib import nullcontext
from datetime import date, timedelta
from decimal import Decimal
import json
import logging
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import types

BASE_REVISION = "1474382514bbb15a5148fd9dfd0feb0baaf303e8"
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from core import config, quant_cache_store, stage_timing  # noqa: E402
from core.valuation import evidence_ledger, ledger_v3  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
log = logging.getLogger("storage_optimization_benchmark")


def baseline_source(path):
    """回放需要诊断基线历史，缺提交时给出明确的本地前置条件。"""
    try:
        return subprocess.check_output(["git", "show", BASE_REVISION + ":" + path],
                                       cwd=ROOT, text=True, stderr=subprocess.PIPE)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise RuntimeError("合成对照需要 Git 历史包含基线 " + BASE_REVISION
                           + "；浅克隆请先补齐该提交历史") from exc


def old_module(path, name):
    module = types.ModuleType(name)
    module.__file__ = str(ROOT / path)
    # 固定 SHA 的本仓库存储代码，等价导入受信版本；不接受命令行源码/远端内容。
    exec(compile(baseline_source(path), str(ROOT / path), "exec"), module.__dict__)  # nosec B102
    return module


def measure(operation, *, observe=True):
    values, calls = defaultdict(float), Counter()
    def sink(name, ms):
        values[name] += ms
        calls[name] += 1
    started, cpu = time.perf_counter(), time.thread_time()
    with stage_timing.stage_sink(sink) if observe else nullcontext():
        returned = operation()
    return {"wall_ms": (time.perf_counter() - started) * 1000,
            "cpu_ms": (time.thread_time() - cpu) * 1000,
            "stages_ms": dict(values), "calls": dict(calls), "result": returned}


def snapshot(module, path):
    identities = {}
    data = module.load(path, config.CACHE_VERSION, identities=identities, clean_expired=False)
    view = config.CacheSnapshot(data)
    view.file_identities = identities
    return view


def cache_case(root, module, writer, count, rounds, *, optimized):
    root.mkdir()
    path = root / "quant_engine_cache.json"
    module.ensure_manifest(path, config.CACHE_VERSION, writer)
    data = {f"{index + 1:06d}": _cache_entry(index) for index in range(count)}
    module.save(path, config.CACHE_VERSION, data, config.CacheSnapshot, writer, config.state_file_lock)
    records = []
    for sequence in range(rounds + 1):
        view = snapshot(module, path)
        for entry in view.values():
            if isinstance(entry, dict) and "last_est" in entry:
                entry["last_est"]["rate"] = 0.2 + sequence / 100
        def save():
            plan = module.prepare_save(view, config.CacheSnapshot, encode=config._encode_quant_json) if optimized else None
            with config.CACHE_LOCK, config.state_file_lock(path):
                with stage_timing.stage("qcache_lock_hold", cpu_name="qcache_lock_cpu"):
                    kwargs = {"prepared": plan} if optimized else {}
                    conflicts = module.save(path, config.CACHE_VERSION, view, config.CacheSnapshot,
                                            writer, config.state_file_lock, **kwargs)
                    if conflicts:
                        raise RuntimeError("合成缓存写入出现非预期 CAS 冲突")
        record = measure(save)
        if sequence:
            records.append(record)
    return records


def ledger_case(root, module, count, rounds):
    root.mkdir()
    path = root / "valuation_replay_ledger.json"
    store = module.directory(path)
    module.initialize(store)
    rows = [(f"{index + 1:06d}", _pending_observation(f"{index + 1:06d}")) for index in range(count)]
    for code, row in rows:
        module.write_fund(store, code, {"pending": [row], "paired": [
            _paired_observation(code, day) for day in range(21)
        ]}, paired_loaded=True)
    def flush(clean):
        with module.layout_guard(path):
            return module.flush(store, clean, {}, timestamp="2026-10-23T07:00:00Z",
                                start_collector=False, producer_diagnostics=None)
    flush(rows)
    result = {}
    for observed in (True, False):
        result["steady_sink" if observed else "steady_no_sink"] = [
            measure(lambda: flush(rows), observe=observed) for _ in range(rounds)
        ]
    writes = []
    for sequence in range(rounds + 1):
        changed = [(code, dict(row, estimate=0.5 + sequence / 100,
                               captured_at=f"2026-10-01T20:{sequence + 1:02d}:00Z")) for code, row in rows]
        record = measure(lambda: flush(changed))
        if sequence:
            writes.append(record)
    result["writes"] = writes
    if module is ledger_v3:
        result["maintenance"] = [measure(lambda: module.collect_garbage(
            path, max_funds=count, max_generations=max(4, rounds), budget_seconds=120)) for _ in range(2)]
        maintained = result["maintenance"][0]["result"]
        if maintained["removed"] != count * max(0, rounds - 1) or maintained["failed"] or maintained["backlog"]:
            raise RuntimeError("合成维护未完成预期回收，拒绝把空跑或失败当成测量结果")
    return result


def compact(records):
    keys = sorted({k for record in records for k in record["stages_ms"]})
    return {"wall_ms": round(statistics.median(r["wall_ms"] for r in records), 3),
            "cpu_ms": round(statistics.median(r["cpu_ms"] for r in records), 3),
            "stages_ms": {key: round(statistics.median(r["stages_ms"].get(key, 0) for r in records), 3) for key in keys},
            "calls": dict(records[-1]["calls"])}


def main():
    global _cache_entry, _pending_observation, _paired_observation
    parser = argparse.ArgumentParser()
    parser.add_argument("--funds", type=int, default=406)
    parser.add_argument("--rounds", type=int, default=3)
    args = parser.parse_args()
    if not 1 <= args.funds <= 1000 or not 1 <= args.rounds <= 10:
        parser.error("funds 取1—1000，rounds取1—10")
    fixtures = ast.parse((ROOT / "scripts/benchmark_dashboard_storage.py").read_text())
    names = {"_cache_entry", "_pending_observation", "_paired_observation"}
    code = ast.Module(body=[node for node in fixtures.body if isinstance(node, ast.FunctionDef) and node.name in names], type_ignores=[])
    # 仅取纯 fixture 定义，避免导入原回放脚本的业务模块；日期/Decimal/ledger 供其执行使用。
    namespace = {"date": date, "timedelta": timedelta, "Decimal": Decimal,
                 "evidence_ledger": evidence_ledger}
    # 仅执行本仓库上述三个明确命名的纯函数定义；不执行原脚本顶层业务入口。
    exec(compile(code, "<synthetic fixtures>", "exec"), namespace)  # nosec B102
    _cache_entry = namespace["_cache_entry"]
    _pending_observation = namespace["_pending_observation"]
    _paired_observation = namespace["_paired_observation"]
    baseline_quant = old_module("core/quant_cache_store.py", "baseline_quant")
    baseline_ledger = old_module("core/valuation/ledger_v3.py", "baseline_ledger")
    old_config = ast.parse(baseline_source("core/config.py"))
    old_writer_node = next(node for node in old_config.body if isinstance(node, ast.FunctionDef) and node.name == "_save_quant_json_file")
    namespace = dict(vars(config))
    # 固定 SHA 仅抽旧写入函数定义，供相同合成输入对照；不加载旧配置顶层。
    exec(compile(ast.Module(body=[old_writer_node], type_ignores=[]), "<baseline writer>", "exec"), namespace)  # nosec B102
    report = {"base": BASE_REVISION, "funds": args.funds, "rounds": args.rounds}
    (ROOT / "logs").mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="storage-opt-bench-", dir=ROOT / "logs") as temporary:
        workspace = Path(temporary)
        for label, quant, ledger, writer in [
            ("baseline", baseline_quant, baseline_ledger, namespace["_save_quant_json_file"]),
            ("optimized", quant_cache_store, ledger_v3, config._save_quant_json_file),
        ]:
            log.info("开始 %s 合成ext4回放，基金数=%d", label, args.funds)
            report[label] = {"cache": cache_case(workspace / (label + "-cache"), quant, writer,
                                                args.funds, args.rounds, optimized=label == "optimized"),
                             "ledger": ledger_case(workspace / (label + "-ledger"), ledger, args.funds, args.rounds)}
            log.info("%s cache=%s", label, json.dumps(compact(report[label]["cache"])))
            for phase, records in report[label]["ledger"].items():
                log.info("%s ledger.%s=%s", label, phase, json.dumps(compact(records if phase != "maintenance" else records[:1])))
    output = ROOT / "logs" / f"storage-opt-benchmark-{args.funds}-{time.time_ns()}.json"
    with output.open("x") as handle:
        json.dump(report, handle, ensure_ascii=False, indent=2)
    if json.loads(output.read_text()) != report:
        raise RuntimeError("合成报告回读不一致")
    log.info("合成回放结果已保存 %s", output)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        log.exception("合成回放失败")
        raise SystemExit(1)

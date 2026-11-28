#!/usr/bin/env python3


import argparse
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).resolve().parent
DEFAULT_LOCK_DIR = ROOT / "data" / "a1_shadow_runner_locks"
PREFLIGHT_SCRIPT = SCRIPTS_DIR / "a1_shadow_preflight.py"

SCHEMA_VERSION = "a1_shadow_runner_v1"
CONFIG_VERSION = "a1_shadow_config_v1"
CONFIG_VERSION_ENV = "FC_A1_SHADOW_CONFIG_VERSION"
PREFLIGHT_BACKUP_ENV = "FC_VALUATION_LEDGER_V1_BACKUP"
PREFLIGHT_USER_ENV = "FC_A1_SHADOW_PREFLIGHT_USER"
PREFLIGHT_TIMEOUT_SECONDS = 60
MIGRATION_IDENTITY_ENV = "FC_VALUATION_LEDGER_V1_IDENTITY"
MIGRATION_IDENTITY_RE = re.compile(r"valuation-ledger-v1-identity-v1:[0-9a-f]{64}")

# 注册表:name → (环境开关, 子进程脚本, 额外参数)。固定收益两条独立命令,禁止 all。
PRODUCERS = (
    ("factor", "FC_A1_SHADOW_FACTOR", "factor_pool_shadow.py", ()),
    ("convertible", "FC_A1_SHADOW_CONVERTIBLE", "fixed_income_shadow.py",
     ("--producer", "convertible")),
    ("bond_mean", "FC_A1_SHADOW_BOND_MEAN", "fixed_income_shadow.py",
     ("--producer", "bond_mean")),
)
PRODUCER_NAMES = tuple(name for name, _env, _script, _extra in PRODUCERS)


PRODUCER_SKIP_EXIT_CODES: dict = {}


PRODUCER_TIMEOUT_SECONDS = {
    "factor": 900,       # 26 次请求 + 0.3s pacing + 官净逐只
    "convertible": 600,  # 17 次请求 + 0.3s pacing
    "bond_mean": 120,    # 2 次请求
}
TIMEOUT_CEILING_SECONDS = 900

SWITCH_ENABLED = "enabled"
SWITCH_DISABLED = "disabled"
SWITCH_INVALID = "invalid"

STATUS_OK = "ok"

STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"
STATUS_TIMEOUT = "timeout"
STATUS_LOCK_BUSY = "lock_busy"
STATUS_LOCK_ERROR = "lock_error"
STATUS_SPAWN_ERROR = "spawn_error"
STATUS_DISABLED = "disabled"
STATUS_INVALID_SWITCH = "invalid_switch"
STATUS_PREFLIGHT_FAILED = "preflight_failed"

PREFLIGHT_OK = "ok"
PREFLIGHT_NOT_REQUIRED = "not_required"
PREFLIGHT_INVALID_CONFIG = "invalid_config"
PREFLIGHT_FAILED = "failed"
PREFLIGHT_TIMEOUT = "timeout"
PREFLIGHT_SPAWN_ERROR = "spawn_error"


def resolve_switch(raw):
    """严格开关:仅 "1" 开、"0"/未设置/空串关;其余一律 invalid(fail-closed)。"""
    if raw is None or raw == "":
        return SWITCH_DISABLED
    if raw == "1":
        return SWITCH_ENABLED
    if raw == "0":
        return SWITCH_DISABLED
    return SWITCH_INVALID


def resolve_switches(environ=None):
    environ = os.environ if environ is None else environ
    return {
        name: resolve_switch(environ.get(env_name))
        for name, env_name, _script, _extra in PRODUCERS
    }


def build_command(name, *, execute):
    """子进程命令行;--execute 只在 runner 显式 execute 时透传(双门)。"""
    for producer, _env, script, extra in PRODUCERS:
        if producer == name:
            command = [sys.executable, str(SCRIPTS_DIR / script), *extra]
            if execute:
                command.append("--execute")
            return command
    raise ValueError(f"unregistered shadow producer: {name}")


def resolve_preflight_config(environ=None):
    """Resolve the versioned deployment template without reading any ledger."""
    environ = os.environ if environ is None else environ
    version = environ.get(CONFIG_VERSION_ENV)
    backup_raw = environ.get(PREFLIGHT_BACKUP_ENV)
    user_raw = environ.get(PREFLIGHT_USER_ENV)
    backup = Path(backup_raw) if isinstance(backup_raw, str) and backup_raw else None
    user = user_raw.strip() if isinstance(user_raw, str) and user_raw.strip() else None
    valid = bool(
        version == CONFIG_VERSION
        and backup is not None
        and backup.is_absolute()
    )
    return {
        "valid": valid,
        "backup": backup,
        "user": user,
    }


def build_preflight_command(config):
    if not config.get("valid"):
        raise ValueError("invalid A1 preflight configuration")
    command = [
        sys.executable,
        str(PREFLIGHT_SCRIPT),
        "--backup",
        str(config["backup"]),
        "--summary-json",
        "--write-attestation",
        "--print-identity-fingerprint",
    ]
    if config.get("user"):
        command.extend(("--user", config["user"]))
    return command


def _preflight_result(status, exit_code=None, duration_ms=0.0):
    return {
        "status": status,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "identity_fingerprint": None,
        "migration_required": None,
    }


def run_preflight(config, *, runner=None):
    """Run isolated preflight; v1 success may write only its bounded attestation."""
    if not config.get("valid"):
        return _preflight_result(PREFLIGHT_INVALID_CONFIG)
    runner = subprocess.run if runner is None else runner
    started = time.monotonic()
    try:
        completed = runner(
            build_preflight_command(config),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=PREFLIGHT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return _preflight_result(
            PREFLIGHT_TIMEOUT,
            duration_ms=round((time.monotonic() - started) * 1000, 1),
        )
    except OSError:
        return _preflight_result(PREFLIGHT_SPAWN_ERROR)
    duration_ms = round((time.monotonic() - started) * 1000, 1)
    exit_code = completed.returncode
    result = _preflight_result(
        PREFLIGHT_OK if exit_code == 0 else PREFLIGHT_FAILED,
        exit_code=exit_code,
        duration_ms=duration_ms,
    )
    if result["status"] != PREFLIGHT_OK:
        return result
    try:
        payload = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError):
        result["status"] = PREFLIGHT_FAILED
        return result
    if not isinstance(payload, dict) or payload.get("schema") != "a1_shadow_preflight_v1":
        result["status"] = PREFLIGHT_FAILED
        return result
    if payload.get("ready") is not True:
        result["status"] = PREFLIGHT_FAILED
        return result
    migration_required = payload.get("migration_required")


    if not isinstance(migration_required, bool):
        result["status"] = PREFLIGHT_FAILED
        return result
    result["migration_required"] = migration_required
    fingerprint = payload.get("migration_identity_fingerprint")
    if migration_required:
        if (
            not isinstance(fingerprint, str)
            or MIGRATION_IDENTITY_RE.fullmatch(fingerprint) is None
        ):
            result["status"] = PREFLIGHT_FAILED
            return result
        result["identity_fingerprint"] = fingerprint
    elif fingerprint is not None:
        result["status"] = PREFLIGHT_FAILED
        return result
    return result


def _acquire_lock(lock_dir, name):
    """非阻塞独立锁;锁忙返回 None(跳过本轮,不排队等待)。仅 execute 调用。"""
    lock_dir = Path(lock_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    handle = open(lock_dir / f"a1_shadow_{name}.lock", "w", encoding="utf-8")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        handle.close()
        return None
    except BaseException:
        # 非锁忙路径(含 KeyboardInterrupt/SystemExit)也不泄漏句柄,异常原样上抛。
        handle.close()
        raise
    return handle


def _release_lock(handle):
    try:
        fcntl.flock(handle, fcntl.LOCK_UN)
    finally:
        handle.close()


def _result(status, exit_code=None, duration_ms=0.0):
    return {"status": status, "exit_code": exit_code, "duration_ms": duration_ms}


def run_one(name, *, execute, lock_dir, runner=None, child_env=None):

    runner = subprocess.run if runner is None else runner
    timeout = min(PRODUCER_TIMEOUT_SECONDS[name], TIMEOUT_CEILING_SECONDS)
    lock_handle = None
    if execute:
        try:
            lock_handle = _acquire_lock(lock_dir, name)
        except OSError:
            return _result(STATUS_SPAWN_ERROR)
        if lock_handle is None:
            return _result(STATUS_LOCK_BUSY)
    release_failed = False
    try:
        started = time.monotonic()
        try:
            kwargs = {
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "timeout": timeout,
                "check": False,
            }
            if child_env is not None:
                kwargs["env"] = child_env
            completed = runner(build_command(name, execute=execute), **kwargs)
        except subprocess.TimeoutExpired:
            result = _result(
                STATUS_TIMEOUT,
                duration_ms=round((time.monotonic() - started) * 1000, 1),
            )
        except OSError:
            result = _result(STATUS_SPAWN_ERROR)
        else:
            duration_ms = round((time.monotonic() - started) * 1000, 1)
            exit_code = completed.returncode
            if exit_code == 0:
                status = STATUS_OK
            elif exit_code == PRODUCER_SKIP_EXIT_CODES.get(name):
                status = STATUS_SKIPPED
            else:
                status = STATUS_FAILED
            result = _result(status, exit_code=exit_code, duration_ms=duration_ms)
    finally:
        if lock_handle is not None:


            try:
                _release_lock(lock_handle)
            except OSError:
                release_failed = True
    if release_failed:
        return _result(
            STATUS_LOCK_ERROR,
            exit_code=result["exit_code"],
            duration_ms=result["duration_ms"],
        )
    return result


def run_producers(switches, *, execute, lock_dir, runner=None, child_env=None):
    '按注册顺序串行调度。'
    results = {}
    for name in PRODUCER_NAMES:
        state = switches.get(name, SWITCH_INVALID)
        if state == SWITCH_DISABLED:
            results[name] = _result(STATUS_DISABLED)
        elif state == SWITCH_INVALID:
            results[name] = _result(STATUS_INVALID_SWITCH)
        else:
            producer_env = child_env if name in {"convertible", "bond_mean"} else None
            results[name] = run_one(
                name,
                execute=execute,
                lock_dir=lock_dir,
                runner=runner,
                child_env=producer_env,
            )
    return results


def run_with_preflight(
    switches,
    *,
    execute,
    lock_dir,
    producer_runner=None,
    preflight_runner=None,
    environ=None,
):
    """CLI orchestration: global preflight gate precedes every execute child."""
    enabled = [name for name, state in switches.items() if state == SWITCH_ENABLED]
    if not execute or not enabled:
        preflight = _preflight_result(PREFLIGHT_NOT_REQUIRED)
        return run_producers(
            switches,
            execute=execute,
            lock_dir=lock_dir,
            runner=producer_runner,
        ), preflight

    config = resolve_preflight_config(environ)
    preflight = run_preflight(config, runner=preflight_runner)
    if preflight["status"] == PREFLIGHT_OK:
        child_env = dict(os.environ if environ is None else environ)
        child_env.pop(MIGRATION_IDENTITY_ENV, None)
        if preflight["migration_required"]:
            child_env[MIGRATION_IDENTITY_ENV] = preflight["identity_fingerprint"]
        return run_producers(
            switches,
            execute=True,
            lock_dir=lock_dir,
            runner=producer_runner,
            child_env=child_env,
        ), preflight

    results = {}
    for name in PRODUCER_NAMES:
        state = switches.get(name, SWITCH_INVALID)
        if state == SWITCH_DISABLED:
            results[name] = _result(STATUS_DISABLED)
        elif state == SWITCH_INVALID:
            results[name] = _result(STATUS_INVALID_SWITCH)
        else:
            results[name] = _result(STATUS_PREFLIGHT_FAILED)
    return results, preflight


def overall_health(results):
    """disabled 不计入;无 bad 时全部 skipped → idle、否则 ok;有 bad 时部分 → degraded、全部 → failed。

    v1.12.8(T29):skipped 不算 bad,但仍计入 active,degraded/failed 判式不变。
    """
    active = [row for row in results.values() if row["status"] != STATUS_DISABLED]
    if not active:
        return "idle"
    bad = [row for row in active if row["status"] not in (STATUS_OK, STATUS_SKIPPED)]
    if not bad:
        if all(row["status"] == STATUS_SKIPPED for row in active):
            return "idle"
        return "ok"
    return "degraded" if len(bad) < len(active) else "failed"


def build_summary(results, *, execute, preflight=None):
    """cron-safe 聚合:allowlist 直接构造,逐键投影,杜绝任何透传字段。"""
    preflight = preflight or _preflight_result(PREFLIGHT_NOT_REQUIRED)
    return {
        "schema": SCHEMA_VERSION,
        "mode": "execute" if execute else "dry_run",
        "preflight": {
            "status": preflight["status"],
            "exit_code": preflight["exit_code"],
            "duration_ms": preflight["duration_ms"],
        },
        "producers": {
            name: {
                "status": results[name]["status"],
                "exit_code": results[name]["exit_code"],
                "duration_ms": results[name]["duration_ms"],
            }
            for name in PRODUCER_NAMES
        },
        "health": overall_health(results),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="A1 shadow 生产者 cron 调度入口;默认 dry-run,双门放行 --execute。",
    )
    parser.add_argument("--execute", action="store_true",
                        help="把 --execute 透传给子进程(默认 dry-run 双门)")
    parser.add_argument("--summary-json", action="store_true",
                        help="单行输出不含基金身份/子进程输出的聚合 allowlist")
    parser.add_argument("--lock-dir", type=Path, default=DEFAULT_LOCK_DIR)
    args = parser.parse_args(argv)

    results, preflight = run_with_preflight(
        resolve_switches(),
        execute=args.execute,
        lock_dir=args.lock_dir,
    )
    summary = build_summary(results, execute=args.execute, preflight=preflight)
    if args.summary_json:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    else:
        print(f"A1 shadow runner | mode={summary['mode']} | health={summary['health']}")
        for name in PRODUCER_NAMES:
            row = summary["producers"][name]
            print(
                f"  - {name}: {row['status']}"
                f" (exit={row['exit_code']}, {row['duration_ms']}ms)"
            )
    return 0 if summary["health"] in ("ok", "idle") else 1


if __name__ == "__main__":
    sys.exit(main())

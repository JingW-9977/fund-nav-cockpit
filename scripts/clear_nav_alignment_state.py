#!/usr/bin/env python3
"""定向清理净值日模式变更影响的估值派生状态（默认 dry-run）。"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import logging
import os
import secrets
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config, quant_cache_store  # noqa: E402
from core.valuation import nav_alignment  # noqa: E402
from core.valuation.constants import _ANCHOR_CURRENCY  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("clear_nav_alignment_state")

RESET_FIELDS = (
    "error_offset", "pending_estimates", "deviation", "intraday_carry",
    "intraday_pnl_snapshot", "multi_session_diag",
    "pending_orphan_diag", "pending_missing_diag",
)
SHIFTED_METHOD = "fit"
BACKUP_TAG = "pre-nav-alignment"


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _codes(values) -> set[str]:
    result = set()
    for value in values or ():
        for code in value.split(","):
            code = code.strip()
            if not (len(code) == 6 and code.isdigit()):
                raise ValueError(f"基金代码非法: {code!r}")
            result.add(code)
    return result


def _method_from_source(source) -> str | None:
    if not isinstance(source, str) or not source:
        return None
    if source.startswith("拟合"):
        return "fit"
    if source.startswith("混合"):
        return "hybrid"
    if source.startswith("实时"):
        return "gsz"
    return None


def build_plan(payload: dict, *, main_codes: set[str]) -> tuple[dict, list[dict]]:
    """构造精确清理后的 payload 与摘要；输入不合格时 fail-closed。"""
    if not isinstance(payload, dict):
        raise ValueError("cache 根节点不是对象")
    missing = sorted(code for code in main_codes if not isinstance(payload.get(code), dict))
    if missing:
        raise ValueError(f"cache 缺少基金 entry: {','.join(missing)}")

    updated = copy.deepcopy(payload)
    summaries = []
    for code in sorted(main_codes):
        if nav_alignment.has_explicit_us_nav_day_config(code):
            raise ValueError(f"{code} 有逐基金净值日配置，不受默认值迁移影响")
        entry = updated[code]
        strategy = entry.get("strategy")
        if not isinstance(strategy, dict):
            raise ValueError(f"{code} 缺合法 strategy")
        anchor = strategy.get("anchor")
        if not isinstance(anchor, str) or anchor not in _ANCHOR_CURRENCY:
            raise ValueError(f"{code} 主锚不是已知真外盘锚，拒绝清理")

        removed_fields = []
        removed_rows = {}
        history = entry.get("error_history")
        if history is not None and not isinstance(history, list):
            raise ValueError(f"{code} error_history 不是数组")
        kept_history = []
        for row in history or ():
            if not isinstance(row, dict):
                raise ValueError(f"{code} error_history 含非对象行")
            method = _method_from_source(row.get("source"))
            if method is None:
                raise ValueError(f"{code} error_history 来源无法判定")
            if method == SHIFTED_METHOD:
                removed_rows["error_history"] = removed_rows.get("error_history", 0) + 1
            else:
                raise ValueError(f"{code} error_history 含非 fit 证据，须另行人工复核")
        if history is not None and len(kept_history) != len(history):
            if kept_history:
                entry["error_history"] = kept_history
            else:
                entry.pop("error_history", None)

        tables = entry.get("candidate_errors")
        if tables is not None and not isinstance(tables, dict):
            raise ValueError(f"{code} candidate_errors 不是对象")
        if isinstance(tables, dict):
            kept_tables = dict(tables)
            for method, rows in tables.items():
                if not isinstance(rows, list):
                    raise ValueError(f"{code} candidate_errors.{method} 不是数组")
                if method != SHIFTED_METHOD and rows:
                    raise ValueError(f"{code} candidate_errors.{method} 非空，须另行人工复核")
            rows = kept_tables.pop(SHIFTED_METHOD, None)
            if rows is not None:
                removed_rows["candidate_errors.fit"] = len(rows)
            if kept_tables:
                entry["candidate_errors"] = kept_tables
            else:
                entry.pop("candidate_errors", None)

        shadow_errors = entry.get("shadow_errors")
        if shadow_errors is not None and not isinstance(shadow_errors, dict):
            raise ValueError(f"{code} shadow_errors 不是对象")
        if shadow_errors:
            raise ValueError(f"{code} shadow_errors 非空，须另行人工复核")
        pending = entry.get("pending_estimates")
        if pending is not None and not isinstance(pending, dict):
            raise ValueError(f"{code} pending_estimates 不是对象")
        for slot in (pending or {}).values():
            if not isinstance(slot, dict):
                raise ValueError(f"{code} pending_estimates 含非对象槽")
            shadow = slot.get("shadow")
            if shadow is not None and not isinstance(shadow, dict):
                raise ValueError(f"{code} pending.shadow 不是对象")
            if shadow:
                raise ValueError(f"{code} pending.shadow 非空，须另行人工复核")

        for field in RESET_FIELDS:
            if field in entry:
                entry.pop(field)
                removed_fields.append(field)
        summaries.append({
            "code": code,
            "anchor": anchor,
            "anchor_source": strategy.get("anchor_source") or "unknown",
            "mode_source": "default",
            "removed_fields": removed_fields,
            "removed_rows": removed_rows,
        })

    versions = updated.get("_entry_versions")
    if versions is not None and not isinstance(versions, dict):
        raise ValueError("_entry_versions 不是对象")
    versions = dict(versions or {})
    for summary in summaries:
        if summary["removed_fields"] or summary["removed_rows"]:
            old = versions.get(summary["code"], 0)
            if not isinstance(old, int) or isinstance(old, bool) or old < 0:
                raise ValueError(f"{summary['code']} entry version 非法")
            versions[summary["code"]] = old + 1
    updated["_entry_versions"] = versions
    return updated, summaries


def _plan(payload: dict, main_codes: set[str], plan_fn) -> tuple[dict, list[dict]]:
    """锁内重算计划；其它维护脚本可传入自己的 plan_fn 复用同一套 CAS / 备份 / 回滚执行器。"""
    if plan_fn is None:
        return build_plan(payload, main_codes=main_codes)
    return plan_fn(payload)


def _write_backup(path: Path, raw: bytes, stamp: str, backup_tag: str = BACKUP_TAG) -> Path:
    backup = path.with_name(f"{path.name}.{backup_tag}-{stamp}.bak")
    with backup.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    shutil.copystat(path, backup)
    if backup.read_bytes() != raw:
        raise RuntimeError("备份回读校验失败")
    return backup


def _restore_raw(path: Path, raw: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.rollback.tmp")
    try:
        with temporary.open("xb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        config._replace_with_retry(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    if path.read_bytes() != raw:
        raise RuntimeError("自动恢复后回读仍不一致")


def _raw_view_bytes(path: Path, main_codes: set[str]) -> bytes:
    """分片 dry-run 对指定代码取原始内容，摘要不包含其他基金。"""
    view = config.read_cache_at(path, codes=main_codes)
    return json.dumps(view, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")).encode("utf-8")


def _execute_sharded_plan(path: Path, *, expected_digest: str,
                          main_codes: set[str], stamp: str, plan_fn=None,
                          backup_tag: str = BACKUP_TAG) -> tuple[Path, list[dict]]:
    """分片布局锁内对账、备份、CAS 提交及逐项回滚。"""
    layout = quant_cache_store.directory(path)
    backup = layout.with_name(f"{layout.name}.{backup_tag}-{stamp}.bak")
    with config.CACHE_LOCK, config.state_file_lock(path):
        current = _raw_view_bytes(path, main_codes)
        if _digest(current) != expected_digest:
            raise RuntimeError("计划后 cache 已变化，拒绝执行")
        payload = json.loads(current.decode("utf-8"))
        identities = {}
        checked = quant_cache_store.load(path, config.CACHE_VERSION, main_codes,
                                         identities=identities, clean_expired=False)
        if checked != payload:
            raise RuntimeError("分片身份读取期间变化，拒绝执行")
        updated, summaries = _plan(payload, main_codes, plan_fn)
        shutil.copytree(layout, backup)
        for code in main_codes:
            original = quant_cache_store.entry_path(path, code)
            copied = backup / "entries" / original.name
            if _digest(original.read_bytes()) != _digest(copied.read_bytes()):
                raise RuntimeError("分片备份回读校验失败")
        snapshot = config.CacheSnapshot(payload)
        snapshot.scope_codes = tuple(main_codes)
        snapshot.file_identities = identities
        for code in main_codes:
            snapshot[code] = updated[code]
        try:
            conflicts = quant_cache_store.save(
                path, config.CACHE_VERSION, snapshot, config.CacheSnapshot,
                config._save_quant_json_file, config.state_file_lock,
            )
            if snapshot.commit_failed or conflicts:
                raise RuntimeError("分片 CAS 提交失败或版本冲突")
            verify = config.read_cache_at(path, codes=main_codes)
            if any(verify.get(code) != updated.get(code) for code in main_codes):
                raise RuntimeError("清理后 entry 内容回读不一致")
            if any(verify.get("_entry_versions", {}).get(code, 0)
                   != updated.get("_entry_versions", {}).get(code, 0)
                   for code in main_codes):
                raise RuntimeError("清理后 entry 版本回读不一致")
        except Exception as exc:
            try:
                for code in main_codes:
                    original = quant_cache_store.entry_path(path, code)
                    copied = backup / "entries" / original.name
                    before = json.loads(copied.read_text(encoding="utf-8"))
                    now = json.loads(original.read_text(encoding="utf-8"))
                    if now == before:
                        continue
                    expected = {
                        "version": updated.get("_entry_versions", {}).get(code, 0),
                        "entry": updated[code],
                    }
                    if now != expected:
                        raise RuntimeError(f"{code} 出现并发外写，拒绝覆盖")
                    config._save_quant_json_file(original, before)
                    quant_cache_store.invalidate(original)
                if _raw_view_bytes(path, main_codes) != current:
                    raise RuntimeError("自动恢复后回读不一致")
            except Exception as restore_exc:
                raise RuntimeError(f"清理失败且自动恢复失败，请用 {backup.name} 恢复") from restore_exc
            raise RuntimeError("清理写后校验失败，已恢复执行前分片") from exc
        return backup, summaries


def execute_plan(path: Path, *, expected_digest: str, main_codes: set[str],
                 stamp: str, plan_fn=None,
                 backup_tag: str = BACKUP_TAG) -> tuple[Path, list[dict]]:
    """锁内 CAS、备份、原子写与回读；失败时恢复执行前字节。"""
    if not path.exists() and quant_cache_store.manifest_path(path).exists():
        return _execute_sharded_plan(path, expected_digest=expected_digest,
                                     main_codes=main_codes, stamp=stamp,
                                     plan_fn=plan_fn, backup_tag=backup_tag)
    with config.CACHE_LOCK, config.state_file_lock(path):
        current = path.read_bytes()
        if _digest(current) != expected_digest:
            raise RuntimeError("计划后 cache 已变化，拒绝执行")
        payload = json.loads(current.decode("utf-8"))
        updated, summaries = _plan(payload, main_codes, plan_fn)
        backup = _write_backup(path, current, stamp, backup_tag)
        try:
            config.save_json_file(path, updated)
            verify = json.loads(path.read_text(encoding="utf-8"))
            if verify != updated:
                raise RuntimeError("清理后内容回读不一致")
        except Exception as exc:
            try:
                _restore_raw(path, current)
            except Exception as restore_exc:
                raise RuntimeError(f"清理失败且自动恢复失败，请用 {backup.name} 恢复") from restore_exc
            raise RuntimeError("清理写后校验失败，已恢复执行前文件") from exc
        config._mem_cache.update({"data": None, "ts": 0, "stamp": None})
        return backup, summaries


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--main-code", action="append", default=[], help="默认模式下真外盘主锚基金，可重复/逗号分隔")
    parser.add_argument("--execute", action="store_true", help="实际写入；省略时只输出计划")
    parser.add_argument("--cache-file", type=Path, help="覆盖 cache 路径（仅测试/离线演练）")
    args = parser.parse_args(argv)
    try:
        main_codes = _codes(args.main_code)
        if not main_codes:
            raise ValueError("至少指定一个 --main-code")
        path = (args.cache_file or config.CACHE_FILE).resolve()
        if path.exists():
            raw = path.read_bytes()
        elif quant_cache_store.manifest_path(path).exists():
            raw = _raw_view_bytes(path, main_codes)
        else:
            raise FileNotFoundError(path)
        payload = json.loads(raw.decode("utf-8"))
        _updated, summaries = build_plan(payload, main_codes=main_codes)
        for summary in summaries:
            logger.info("PLAN code=%s anchor=%s anchor_source=%s mode_source=%s fields=%s rows=%s",
                        summary["code"], summary["anchor"], summary["anchor_source"],
                        summary["mode_source"], ",".join(summary["removed_fields"]) or "-",
                        json.dumps(summary["removed_rows"], ensure_ascii=False, sort_keys=True))
        if not args.execute:
            logger.info("DRY-RUN cache=%s sha256=%s", path, _digest(raw)[:12])
            return 0
        stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
        backup, done = execute_plan(
            path, expected_digest=_digest(raw), main_codes=main_codes,
            stamp=stamp,
        )
        logger.info("DONE codes=%s backup=%s", len(done), backup.name)
        return 0
    except Exception as exc:
        logger.error("FAIL reason=%s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

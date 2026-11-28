"""显式迁移估值证据账本 v2 单文件到 v3 分片目录。"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import secrets
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.valuation import evidence_ledger as ledger
from core.valuation import ledger_v3


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_v2(path: Path):
    try:
        payload = path.read_bytes()
    except OSError as exc:
        raise ledger.LedgerError(f"账本 {path} 不可读:{exc}") from exc
    store, info = ledger._store_from_bytes(payload, label=f"账本 {path} ")
    if info["migrated"] or store["_schema_version"] != ledger.SCHEMA_VERSION:
        raise ledger.LedgerError("v3 迁移只接受 schema-v2 单文件")
    return store, payload


def _phase_counts(store):
    return {
        code: {
            "pending": len(entry.get("pending", [])),
            "paired_session_closed": sum(
                row["capture_phase"] == ledger.CAPTURE_PHASE_SESSION_CLOSED for row in entry.get("paired", [])
            ),
            "paired_in_progress": sum(
                row["capture_phase"] == ledger.CAPTURE_PHASE_IN_PROGRESS for row in entry.get("paired", [])
            ),
        }
        for code, entry in sorted(store["funds"].items())
    }


def _phase_bytes(store):
    return {
        code: {
            "pending": len(ledger_v3._compact({"rows": entry.get("pending", [])})),
            "paired_session_closed": len(ledger_v3._compact({"rows": [
                row for row in entry.get("paired", [])
                if row["capture_phase"] == ledger.CAPTURE_PHASE_SESSION_CLOSED
            ]})),
            "paired_in_progress": len(ledger_v3._compact({"rows": [
                row for row in entry.get("paired", [])
                if row["capture_phase"] == ledger.CAPTURE_PHASE_IN_PROGRESS
            ]})),
        }
        for code, entry in sorted(store["funds"].items())
    }


def _audit_equal(before, after) -> None:
    if before != after:
        raise ledger.LedgerError("迁移逐基金逐行内容或 meta 对账失败")
    if _phase_counts(before) != _phase_counts(after):
        raise ledger.LedgerError("迁移分区行数对账失败")
    for code, original in before["funds"].items():
        result = after["funds"][code]
        for field in ("pending", "paired"):
            original_ids = Counter(row["id"] for row in original[field])
            result_ids = Counter(row["id"] for row in result[field])
            if original_ids != result_ids:
                raise ledger.LedgerError(f"迁移 {code}.{field} id 对账失败")
            for row in result[field]:
                ledger._validate_observation(row, code=code, paired=field == "paired")
    for field in ("collector_started_at", "producer_diagnostics"):
        if before.get(field) != after.get(field):
            raise ledger.LedgerError(f"迁移 meta.{field} 对账失败")


def _build_stage(stage: Path, store: dict) -> None:
    ledger_v3.initialize(stage)
    meta = {"_schema_version": ledger_v3.LAYOUT_VERSION}
    meta.update({key: value for key, value in store.items()
                 if key in {"collector_started_at", "producer_diagnostics"}})
    ledger_v3._validate_meta(meta)
    ledger_v3._write_atomic(stage / "_meta.json", ledger_v3._compact(meta))
    for code, entry in sorted(store["funds"].items()):
        ledger_v3.write_fund(stage, code, entry, paired_loaded=True)
    _audit_equal(store, ledger_v3.read_store(stage))
    ledger_v3._fsync_directory(stage)


def _require_no_rollback(path: Path):
    """回滚中断只允许原 rollback 命令续跑，不能重新迁移改动恢复位置。"""
    if ledger_v3.rollback_state_path(path).exists():
        raise ledger.LedgerError("账本回滚未完成；使用原 --rollback --archived-v2 命令续跑")


def migrate(path: Path, *, execute=False):
    _require_no_rollback(path)
    root = ledger_v3.directory(path)
    if not execute:
        store, payload = _read_v2(path)
        if root.exists():
            raise ledger.LedgerError(f"v3 目录已存在:{root}")
        return {
            "source_sha256": hashlib.sha256(payload).hexdigest(),
            "source_bytes": len(payload),
            "fund_count": len(store["funds"]),
            "phase_counts": _phase_counts(store),
            "phase_bytes": _phase_bytes(store),
            "target": str(root),
        }
    with ledger._transaction_lock(path):
        _require_no_rollback(path)
        store, payload = _read_v2(path)
        if root.exists():
            raise ledger.LedgerError(f"v3 目录已存在:{root}")
        stamp = _stamp()
        backup = path.with_name(f"{path.name}.pre-v3-{stamp}-{secrets.token_hex(4)}.bak")
        fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if backup.read_bytes() != payload or _sha256(backup) != hashlib.sha256(payload).hexdigest():
            raise ledger.LedgerError("v2 备份 hash 校验失败")
        ledger_v3._fsync_directory(backup.parent)
        stage = root.with_name(f".{root.name}.{stamp}.{secrets.token_hex(4)}.staging")
        _build_stage(stage, store)
        if _sha256(path) != hashlib.sha256(payload).hexdigest():
            raise ledger.LedgerError("迁移期间旧账本字节变化,拒绝切换")
        os.replace(stage, root)
        ledger_v3._fsync_directory(root.parent)
        _audit_equal(store, ledger_v3.read_store(root))
        archived = path.with_name(f"{path.name}.migrated-{stamp}-{secrets.token_hex(4)}")
        os.replace(path, archived)
        ledger_v3._fsync_directory(path.parent)
        if _sha256(archived) != hashlib.sha256(payload).hexdigest():
            raise ledger.LedgerError("归档 v2 字节摘要对账失败")
        return {
            "backup": str(backup),
            "backup_sha256": _sha256(backup),
            "archived_v2": str(archived),
            "target": str(root),
            "fund_count": len(store["funds"]),
            "phase_counts": _phase_counts(store),
        }


def resume(path: Path, *, execute=False):
    """仅恢复「v3 已就位、旧 v2 尚未归档」的中断窗口。"""
    _require_no_rollback(path)
    root = ledger_v3.directory(path)
    if not root.is_dir() or not path.is_file():
        raise ledger.LedgerError("resume 需要 v3 目录与原 v2 文件同时存在")
    if not execute:
        old_store, payload = _read_v2(path)
        _audit_equal(old_store, ledger_v3.read_store(root))
        return {"source_sha256": hashlib.sha256(payload).hexdigest(),
                "fund_count": len(old_store["funds"]), "target": str(root)}
    with ledger._transaction_lock(path):
        _require_no_rollback(path)
        old_store, payload = _read_v2(path)
        _audit_equal(old_store, ledger_v3.read_store(root))
        archived = path.with_name(f"{path.name}.migrated-{_stamp()}-{secrets.token_hex(4)}")
        os.replace(path, archived)
        ledger_v3._fsync_directory(path.parent)
        if _sha256(archived) != hashlib.sha256(payload).hexdigest():
            raise ledger.LedgerError("resume 归档 v2 字节摘要对账失败")
        return {"archived_v2": str(archived), "target": str(root),
                "fund_count": len(old_store["funds"])}


def _rollback_state(path: Path, archived_v2: Path):
    marker = ledger_v3.rollback_state_path(path)
    if not marker.exists():
        return None
    state = ledger_v3._read_json(marker)[0]
    root = ledger_v3.directory(path)
    archive_name = state.get("archived_v3") if isinstance(state, dict) else None
    if (not isinstance(state, dict) or set(state) != {
            "version", "path", "archived_v2", "archived_v3", "v2_sha256"
        } or state["version"] != 1
            or state["path"] != str(path.absolute())
            or state["archived_v2"] != str(archived_v2.absolute())
            or not isinstance(archive_name, str)
            or not Path(archive_name).name.startswith(root.name + ".rollback-")
            or Path(archive_name).parent != root.parent.absolute()
            or not isinstance(state["v2_sha256"], str)
            or len(state["v2_sha256"]) != 64):
        raise ledger.LedgerError(f"账本回滚状态非法或参数不符:{marker}")
    return state


def _rollback_locations(path: Path, archived_v2: Path, state: dict):
    """按持久状态检查每一步，任何意外共存或双缺失都拒绝推进。"""
    root = ledger_v3.directory(path)
    archive = Path(state["archived_v3"])
    if root.exists() == archive.exists():
        raise ledger.LedgerError("回滚 v3 原址/归档状态非法")
    if path.exists() == archived_v2.exists():
        raise ledger.LedgerError("回滚 v2 原址/归档状态非法")
    if root.exists():
        ledger_v3.read_store(root)
    else:
        ledger_v3.read_store(archive)
    source = path if path.exists() else archived_v2
    old_store, payload = _read_v2(source)
    if hashlib.sha256(payload).hexdigest() != state["v2_sha256"]:
        raise ledger.LedgerError("回滚 v2 字节摘要与中断状态不符")
    return archive, old_store


def rollback(path: Path, *, archived_v2: Path, execute=False):
    """回滚先持久标记，之后可用同一命令幂等完成中断步骤。"""
    root = ledger_v3.directory(path)
    marker = ledger_v3.rollback_state_path(path)
    state = _rollback_state(path, archived_v2)
    if state is None:
        if not root.is_dir():
            raise ledger.LedgerError("v3 目录不存在")
        if path.exists():
            raise ledger.LedgerError("旧账本路径已存在,拒绝回滚覆盖")
        old_store, payload = _read_v2(archived_v2)
        ledger_v3.read_store(root)
        if not execute:
            return {"archived_v2": str(archived_v2), "v3": str(root),
                    "fund_count": len(old_store["funds"])}
    elif not execute:
        archive, old_store = _rollback_locations(path, archived_v2, state)
        return {"archived_v2": str(archived_v2), "v3": str(root),
                "archived_v3": str(archive), "fund_count": len(old_store["funds"]),
                "recovery_required": True}
    with ledger._transaction_lock(path):
        state = _rollback_state(path, archived_v2)
        if state is None:
            if not root.is_dir() or path.exists():
                raise ledger.LedgerError("回滚布局已变化,拒绝覆盖")
            old_store, payload = _read_v2(archived_v2)
            ledger_v3.read_store(root)
            archive = root.with_name(f"{root.name}.rollback-{_stamp()}-{secrets.token_hex(4)}")
            if archive.exists():
                raise ledger.LedgerError(f"v3 回滚归档路径已存在:{archive}")
            state = {
                "version": 1,
                "path": str(path.absolute()),
                "archived_v2": str(archived_v2.absolute()),
                "archived_v3": str(archive.absolute()),
                "v2_sha256": hashlib.sha256(payload).hexdigest(),
            }
            ledger_v3._write_atomic(marker, ledger_v3._compact(state))
        archive, old_store = _rollback_locations(path, archived_v2, state)
        if root.exists():
            os.replace(root, archive)
            ledger_v3._fsync_directory(root.parent)
        if archived_v2.exists():
            os.replace(archived_v2, path)
            ledger_v3._fsync_directory(path.parent)
        _rollback_locations(path, archived_v2, state)
        marker.unlink()
        ledger_v3._fsync_directory(marker.parent)
        return {"restored_v2": str(path), "archived_v3": str(archive),
                "fund_count": len(old_store["funds"])}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", type=Path, default=ledger.DEFAULT_PATH)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--rollback", action="store_true")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--writers-stopped", action="store_true",
                        help="确认已停旧服务、cron、shadow 与维护 writer")
    parser.add_argument("--archived-v2", type=Path)
    args = parser.parse_args()
    if args.rollback and args.resume:
        parser.error("--rollback 与 --resume 不能同时使用")
    if (args.execute or args.rollback) and not args.writers_stopped:
        parser.error("执行/回滚前需停所有旧服务、cron、shadow、维护 writer，并传 --writers-stopped")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    try:
        if args.rollback:
            if args.archived_v2 is None:
                parser.error("--rollback 需要 --archived-v2")
            result = rollback(args.path, archived_v2=args.archived_v2, execute=args.execute)
        elif args.resume:
            result = resume(args.path, execute=args.execute)
        else:
            result = migrate(args.path, execute=args.execute)
        logging.getLogger(__name__).info("%s", json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (ledger.LedgerError, OSError) as exc:
        parser.exit(1, f"迁移失败:{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())

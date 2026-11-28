#!/usr/bin/env python3
"""显式迁移 funds.json 1.0 → 1.1（默认只读，--execute 才落盘）。"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import shutil
import sys
from datetime import datetime
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import config  # noqa: E402
from core.user_store import UserStore, validate_username  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("migrate_total_cost")


def _digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical_json_value(value):
    """按实际落盘规则把 Decimal 转成定点字符串，供回读逐值比较。"""
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, dict):
        return {key: _canonical_json_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_canonical_json_value(item) for item in value]
    return value


def _read_candidate(path: Path) -> tuple[bytes, dict | None]:
    raw = path.read_bytes()
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("根节点不是对象")
    if payload.get("_schema_version") == config.FUNDS_SCHEMA_VERSION:
        return raw, None
    return raw, config.build_total_cost_migration(payload)


def _restore_original(path: Path, raw: bytes) -> None:
    """迁移写后校验失败时原子恢复执行前字节。"""
    temporary = path.with_name(f".{path.name}.migration-rollback.tmp")
    try:
        with temporary.open("wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        config._replace_with_retry(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    if path.read_bytes() != raw:
        raise RuntimeError("自动恢复后回读仍不一致，资金文件可能已变更")


def migrate_one(store: UserStore, *, execute: bool, stamp: str) -> str:
    path = store.funds_file
    raw, migrated = _read_candidate(path)
    if migrated is None:
        return f"SKIP user={store.username} reason=already_{config.FUNDS_SCHEMA_VERSION}"
    count = len(migrated["funds"])
    if not execute:
        return f"PLAN user={store.username} rows={count} sha256={_digest(raw)[:12]}"

    with store.lock:
        current = path.read_bytes()
        if _digest(current) != _digest(raw):
            raise RuntimeError("计划后文件已变化，拒绝迁移")
        # 锁内重建一次，确保实际写入内容来自刚核验的当前文件。
        current_payload = json.loads(current.decode("utf-8"))
        migrated = config.build_total_cost_migration(current_payload)
        backup = path.with_name(f"{path.name}.pre-1.1-{stamp}.bak")
        if backup.exists():
            raise RuntimeError(f"备份已存在: {backup.name}")
        shutil.copy2(path, backup)
        if _digest(backup.read_bytes()) != _digest(current):
            raise RuntimeError("备份回读校验失败")
        try:
            config.save_json_file(path, migrated)
            verify = json.loads(path.read_text(encoding="utf-8"))
            if verify.get("_schema_version") != config.FUNDS_SCHEMA_VERSION:
                raise RuntimeError("迁移后版本回读失败")
            expected = config.build_total_cost_migration(current_payload)
            if verify != _canonical_json_value(expected):
                raise RuntimeError("迁移后内容回读不一致")
        except Exception as exc:
            try:
                _restore_original(path, current)
            except Exception as restore_exc:
                raise RuntimeError(
                    "迁移写后校验失败且自动恢复失败，资金文件可能已变更；"
                    f"请使用已校验备份 {backup.name} 人工恢复"
                ) from restore_exc
            raise RuntimeError("迁移写后校验失败，已自动恢复执行前文件") from exc
    return f"DONE user={store.username} rows={count} backup={backup.name}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="实际写入；省略时只输出计划")
    parser.add_argument("--user", action="append", help="只迁移指定用户，可重复")
    parser.add_argument("--data-dir", type=Path, help="覆盖数据目录（仅测试/离线演练）")
    args = parser.parse_args(argv)
    if args.data_dir is not None:
        config.DATA_DIR = args.data_dir.resolve()
    root = Path(config.DATA_DIR) / "users"
    names = args.user or (sorted(p.name for p in root.iterdir() if p.is_dir()) if root.exists() else [])
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    failed = 0
    for name in names:
        try:
            validate_username(name)
            store = UserStore(name)
            if not store.funds_file.is_file():
                logger.info("SKIP user=%s reason=no_funds_file", name)
                continue
            logger.info(migrate_one(store, execute=args.execute, stamp=stamp))
        except Exception as exc:
            failed += 1
            logger.error("FAIL user=%s reason=%s", name, exc)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

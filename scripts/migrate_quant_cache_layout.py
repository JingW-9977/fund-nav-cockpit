"""显式迁移估值缓存单文件到布局 v6；默认仅打印计划。"""
import argparse
import hashlib
import json
import logging
import os
import shutil
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from core import config, quant_cache_store as store

logger = logging.getLogger(__name__)


def digest(path):
    """流式校验文件 SHA-256。"""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def read_source(path):
    """严格读取旧布局；数据不完整时拒迁移。"""
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict) or data.get("_version") != config.CACHE_VERSION:
        raise ValueError("旧缓存 schema 不匹配")
    versions = data.get("_entry_versions", {})
    if not isinstance(versions, dict):
        raise ValueError("旧缓存版本表无效")
    # 旧布局下划线键通常是元数据；只把版本表登记过的键当作基金身份。
    unexpected = {key for key in data if key.startswith("_")
                  and key not in {"_version", "_entry_versions"} and key not in versions}
    if unexpected:
        raise ValueError("旧缓存含布局 v6 无法保留的顶层元数据")
    entries = {key: value for key, value in data.items()
               if key not in {"_version", "_entry_versions"}}
    for code, version in versions.items():
        store.entry_path(path, code)
        if type(version) is not int or version < 0:
            raise ValueError(f"旧 entry 版本无效: {code}")
    for code, entry in entries.items():
        store.entry_path(path, code)
        if not isinstance(entry, dict):
            raise ValueError(f"旧 entry 类型无效: {code}")
    return entries, versions


def plan(path):
    """只读计划，不输出 entry 内容。"""
    entries, versions = read_source(path)
    return {"entries": len(entries), "bytes": path.stat().st_size,
            "versioned": sum(1 for code in entries if versions.get(code, 0) > 0)}


def _paths(path, stamp):
    target = store.directory(path)
    return (
        target.with_name(target.name + f".staging-{stamp}"),
        path.with_name(path.name + f".pre-layout6-{stamp}.bak"),
        path.with_name(path.name + f".pre-layout6-{stamp}.migrated"),
    )


def _verify_layout(layout, entries, versions, *, expected_manifest=None):
    """逐项核对内容、版本、墓碑与条目全集。"""
    if layout.is_symlink() or (layout / "entries").is_symlink() or (layout / "_manifest.json").is_symlink():
        raise ValueError("分片布局含符号链接")
    with (layout / "_manifest.json").open("r", encoding="utf-8") as handle:
        manifest = json.load(handle)
    if expected_manifest is None:
        # 单文件迁移只生成缺失 entry 的墓碑；离线备份保留源 manifest 全貌。
        tombstones = {code: version for code, version in versions.items()
                      if code not in entries and version > 0}
        expected_manifest = {"layout": 6, "entry_schema": config.CACHE_VERSION,
                             "tombstones": tombstones}
    if manifest != expected_manifest:
        raise ValueError("manifest 对账失败")
    for code in entries:
        if versions.get(code, 0) <= manifest["tombstones"].get(code, -1):
            raise ValueError(f"存活分片版本未超过墓碑: {code}")
    files = {item.name for item in (layout / "entries").glob("*.json")}
    expected_files = {store.entry_path(layout.parent / "quant_engine_cache.json", code).name
                      for code in entries}
    if files != expected_files or len(expected_files) != len(entries):
        raise ValueError("分片代码全集对账失败")
    for code, entry in entries.items():
        name = store.entry_path(layout.parent / "quant_engine_cache.json", code).name
        item = layout / "entries" / name
        if item.is_symlink():
            raise ValueError(f"迁移分片含符号链接: {name}")
        with item.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        expected = {"version": versions.get(code, 0), "entry": entry}
        if name.startswith("__code_"):
            expected["code"] = code
        if payload != expected or store._code_from_payload(layout / "entries" / name, payload) != code:
            raise ValueError(f"迁移对账失败: {code}")


def migrate(path):
    """持旧文件锁备份并切换；故障状态保留标识供显式续跑。"""
    target = store.directory(path)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    marker = target.with_name(target.name + ".migrating")
    staging, backup, migrated = _paths(path, stamp)
    with config.state_file_lock(path):
        if marker.exists() or target.exists():
            raise FileExistsError("已有迁移状态或目标目录，请用 --resume/--rollback 核对")
        entries, versions = read_source(path)
        marker.write_text(stamp, encoding="ascii")
        os.chmod(marker, 0o600)
        shutil.copy2(path, backup)
        os.chmod(backup, 0o600)
        if digest(backup) != digest(path):
            raise ValueError("旧文件备份 hash 校验失败")
        staging_entries = staging / "entries"
        staging_entries.mkdir(parents=True, mode=0o700)
        os.chmod(staging, 0o700)
        config._save_quant_json_file(staging / "_manifest.json", {
            "layout": 6, "entry_schema": config.CACHE_VERSION,
            "tombstones": {code: version for code, version in versions.items()
                           if code not in entries and version > 0},
        }, mode=0o600)
        for code, entry in entries.items():
            name = store.entry_path(path, code).name
            payload = {"version": versions.get(code, 0), "entry": entry}
            if name.startswith("__code_"):
                payload["code"] = code
            config._save_quant_json_file(staging_entries / name, payload, mode=0o600)
        _verify_layout(staging, entries, versions)
        if digest(backup) != digest(path):
            raise ValueError("迁移期间旧文件变化，拒绝就位")
        os.replace(staging, target)
        os.replace(path, migrated)
        os.chmod(migrated, 0o600)
        marker.unlink()
        logger.info("迁移完成: %d entries, backup=%s, old=%s",
                    len(entries), backup, migrated)


def resume(path):
    """仅在旧源与备份 hash、目标逐项一致时完成被打断的切换。"""
    target = store.directory(path)
    marker = target.with_name(target.name + ".migrating")
    with config.state_file_lock(path):
        stamp = marker.read_text(encoding="ascii").strip()
        staging, backup, migrated = _paths(path, stamp)
        source = path if path.exists() else migrated
        if not source.exists() or not backup.exists() or digest(source) != digest(backup):
            raise ValueError("迁移源与备份不一致，拒绝续跑")
        entries, versions = read_source(source)
        layout = target if target.exists() else staging
        if not layout.exists():
            raise FileNotFoundError("迁移分片目录不存在，保留标识供人工核查")
        _verify_layout(layout, entries, versions)
        if layout == staging:
            os.replace(staging, target)
        if path.exists():
            if migrated.exists():
                raise FileExistsError("已迁移旧文件也存在，拒绝覆盖")
            os.replace(path, migrated)
            os.chmod(migrated, 0o600)
        marker.unlink()
        logger.info("迁移续跑完成: %d entries, old=%s", len(entries), migrated)


def backup_layout(path):
    """离线任务复制分片快照；请求写路径不复制整目录。"""
    target = store.directory(path)
    backup = target.with_name(target.name + ".bak")
    backup_older = target.with_name(target.name + ".bak.1")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    staging = target.with_name(target.name + f".bak.staging-{stamp}")
    with config.state_file_lock(path):
        manifest = store.read_manifest(path, config.CACHE_VERSION, mutable=True)
        if path.exists() or not target.exists():
            raise ValueError("仅对已完成迁移的分片布局备份")
        if any(item.is_symlink() for item in target.rglob("*")) or backup.is_symlink() or backup_older.is_symlink():
            raise ValueError("分片备份路径含符号链接")
        if backup.exists() and time.time() - backup.stat().st_mtime < config._CACHE_BACKUP_ROTATE_SECONDS:
            logger.info("备份间隔未到，本次跳过")
            return
        try:
            source = store.load(path, config.CACHE_VERSION, clean_expired=False)
            entries = {code: entry for code, entry in source.items()
                       if code not in {"_version", "_entry_versions"}}
            shutil.copytree(target, staging)
            _verify_layout(staging, entries, source["_entry_versions"],
                           expected_manifest=manifest)
            if backup_older.exists():
                shutil.rmtree(backup_older)
            if backup.exists():
                os.replace(backup, backup_older)
            os.replace(staging, backup)
            os.utime(backup, None)
            logger.info("分片备份完成: %s", backup)
        finally:
            if staging.exists():
                shutil.rmtree(staging)


def rollback(path):
    """归档新目录并恢复旧文件；中断后按 rollback 标识续跑。"""
    target = store.directory(path)
    migration_marker = target.with_name(target.name + ".migrating")
    rollback_marker = target.with_name(target.name + ".rollbacking")
    with config.state_file_lock(path):
        if rollback_marker.exists():
            archive = Path(rollback_marker.read_text(encoding="utf-8").strip())
            if archive.parent.resolve() != target.parent.resolve() or not archive.name.startswith(target.name + ".rollback-"):
                raise ValueError("回滚归档标识路径无效")
        else:
            if not target.exists() and not migration_marker.exists():
                raise FileNotFoundError("缺少待回滚分片目录")
            if path.exists() and not migration_marker.exists():
                raise FileExistsError("新旧布局共存且无迁移标识，拒绝猜测回滚方向")
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            archive = target.with_name(target.name + f".rollback-{stamp}")
            rollback_marker.write_text(str(archive.resolve()), encoding="utf-8")
            os.chmod(rollback_marker, 0o600)
        if migration_marker.exists() and path.exists():
            stamp = migration_marker.read_text(encoding="ascii").strip()
            staging, backup, _migrated = _paths(path, stamp)
            if target.exists() and (not backup.exists() or digest(path) != digest(backup)):
                raise ValueError("中断迁移的旧源与备份不一致")
            if target.exists():
                entries, versions = read_source(path)
                _verify_layout(target, entries, versions)
            if staging.exists():
                candidate = archive.with_name(archive.name + ".staging")
                os.replace(staging, candidate)
        if target.exists():
            if archive.exists():
                raise FileExistsError("回滚归档目标已存在，拒绝覆盖")
            os.replace(target, archive)
        elif not archive.exists() and not migration_marker.exists():
            raise FileNotFoundError("缺少待归档分片目录")
        if not path.exists():
            candidates = sorted(path.parent.glob(path.name + ".pre-layout6-*.migrated"))
            if not candidates:
                raise FileNotFoundError("缺少已迁移旧文件")
            old = candidates[-1]
            backup = Path(str(old).replace(".migrated", ".bak"))
            if backup.exists() and digest(backup) != digest(old):
                raise ValueError("旧文件与迁移备份 hash 不一致")
            os.replace(old, path)
        migration_marker.unlink(missing_ok=True)
        rollback_marker.unlink(missing_ok=True)
        logger.info("回滚完成: 新目录归档=%s, 旧文件=%s", archive, path)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-file", type=Path, default=config.CACHE_FILE)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--execute", action="store_true")
    action.add_argument("--rollback", action="store_true")
    action.add_argument("--resume", action="store_true")
    action.add_argument("--backup", action="store_true",
                        help="离线轮换分片快照，默认 20 小时间隔")
    parser.add_argument("--writers-stopped", action="store_true",
                        help="确认所有服务、cron 和旧二进制写者已停止")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    try:
        if args.backup:
            backup_layout(args.cache_file)
        elif args.execute or args.rollback or args.resume:
            if not args.writers_stopped:
                parser.error("执行迁移或回滚须先停全部写者并加 --writers-stopped")
            if args.execute:
                migrate(args.cache_file)
            elif args.resume:
                resume(args.cache_file)
            else:
                rollback(args.cache_file)
        else:
            info = plan(args.cache_file)
            logger.info("dry-run: entries=%d bytes=%d versioned=%d",
                        info["entries"], info["bytes"], info["versioned"])
    except (OSError, ValueError, RuntimeError) as exc:
        logger.error("缓存迁移失败: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

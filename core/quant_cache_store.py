"""估值缓存 v6 分片存储。"""
import copy
import hashlib
import json
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from pathlib import Path
from dataclasses import dataclass
from core import cache_schema, money_fact_memo, stage_timing
from core.money import same_persisted

logger = logging.getLogger(__name__)
# 读盘副本只在 _MEMO_TTL 秒内复用(同一分片在一轮里被反复读时省掉重复解析)。过期副本不会再被用到，
# 每次读盘时从最旧的一头清掉，不能让读过的每个分片都在进程里一直留一份(全表读一次就是整份缓存)。
_MEMO_TTL = 2.0
_memo = OrderedDict()   # str(path) -> (文件身份, 存入时刻, 副本);按存入时刻从旧到新排
_memo_lock = threading.Lock()
_manifest_memo = {}
ENTRY_SCHEMA = "5.1"
_CODE = re.compile(r"[A-Za-z0-9_-]+\Z")
_HASHED = re.compile(r"__code_([0-9a-f]{64})\Z")
_RESERVED = {"_version", "_entry_versions"}


def _code_name(code):
    """原始代码是身份；只把磁盘文件名编码为安全地址。"""
    if not isinstance(code, str) or not code or code in _RESERVED:
        raise ValueError(f"无效基金代码: {code!r}")
    if _CODE.fullmatch(code) and not code.startswith("_") and len(code.encode("utf-8")) <= 240:
        return code
    digest = hashlib.sha256(code.encode("utf-8", "surrogatepass")).hexdigest()
    return f"__code_{digest}"


def _code_from_payload(path, payload):
    """全表扫描时校验文件名与 payload 的原始身份绑定。"""
    name = path.stem
    if _HASHED.fullmatch(name):
        code = payload.get("code")
        if not isinstance(code, str) or _code_name(code) != name:
            raise ValueError(f"缓存分片代码绑定无效: {path}")
        return code
    if not _CODE.fullmatch(name) or name.startswith("_") or _code_name(name) != name:
        raise ValueError(f"缓存分片文件名无效: {path}")
    if payload.get("code", name) != name:
        raise ValueError(f"缓存分片代码绑定无效: {path}")
    return name

def directory(cache_file):
    """从动态 CACHE_FILE 推导目录。"""
    return Path(cache_file).with_name("quant_cache")

def manifest_path(cache_file):
    root = directory(cache_file)
    path = root / "_manifest.json"
    if root.is_symlink() or path.is_symlink():
        raise ValueError(f"缓存 manifest 路径为符号链接: {path}")
    return path

def entry_path(cache_file, code):
    root = directory(cache_file)
    entries = root / "entries"
    path = entries / f"{_code_name(code)}.json"
    if root.is_symlink() or entries.is_symlink() or path.is_symlink():
        raise ValueError(f"缓存分片路径为符号链接: {path}")
    return path

def identity(path):
    """每次 stat 完整文件身份，TTL 内也能发现外部写入。"""
    try:
        stat = Path(path).stat()
    except FileNotFoundError:
        return None
    return stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size

def invalidate(path):
    with _memo_lock:
        _memo.pop(str(path), None)
    _manifest_memo.pop(str(path), None)

def _prune_memo(now):
    """从最旧的一头摘下过期副本并返回;调用方持 `_memo_lock`,出锁后再丢弃返回值(成批释放不占着锁)。

    存入时都排到末尾，所以遇到第一条未过期的就停。"""
    expired = []
    while _memo:
        stored_at = next(iter(_memo.values()))[1]
        if now - stored_at < _MEMO_TTL:
            break
        expired.append(_memo.popitem(last=False))
    return expired

def read_json(path):
    path = Path(path)
    key = str(path)
    stamp = identity(path)
    if stamp is None:
        invalidate(path)
        return None
    with _memo_lock:
        expired = _prune_memo(time.monotonic())
        cached = _memo.get(key)
    del expired
    if cached and cached[0] == stamp and time.monotonic() - cached[1] < _MEMO_TTL:
        return copy.deepcopy(cached[2])
    with path.open("r", encoding="utf-8") as handle:
        value = json.load(handle)
    frozen = copy.deepcopy(value)
    with _memo_lock:
        # 放进副本表前再核一次文件身份：读盘期间文件被改写或删除(随后作废)时本次读到的已是旧版，
        # 不放进表，也不顶掉别的线程读到新版后放进去的副本;身份没变时本次的副本就是当前版本。
        if identity(path) == stamp:
            _memo.pop(key, None)
            _memo[key] = stamp, time.monotonic(), frozen
    return value

def read_manifest(cache_file, schema, *, mutable=False):
    """以完整文件身份缓存已校验 manifest；修改方显式取副本。"""
    path = manifest_path(cache_file)
    stamp = identity(path)
    cached = _manifest_memo.get(str(path))
    if cached is not None and cached[0] == stamp:
        return copy.deepcopy(cached[1]) if mutable else cached[1]
    value = read_json(path)
    if stamp != identity(path):
        stamp = identity(path)
        value = read_json(path)
        if stamp != identity(path):
            raise RuntimeError(f"缓存 manifest 读取期间变化: {path}")
    if value is None:
        if directory(cache_file).exists():
            raise ValueError(f"分片目录缺少 manifest: {path}")
        value = {"layout": 6, "entry_schema": schema, "tombstones": {}}
    if not isinstance(value, dict) or value.get("layout") != 6 or value.get("entry_schema") != schema or not isinstance(value.get("tombstones"), dict):
        raise ValueError(f"缓存 manifest 无效: {path}")
    if any(not isinstance(code, str) or not code or code in _RESERVED
           or type(version) is not int or version < 0
           for code, version in value["tombstones"].items()):
        raise ValueError(f"缓存 manifest 墓碑无效: {path}")
    _manifest_memo[str(path)] = stamp, value
    return copy.deepcopy(value) if mutable else value

def ensure_manifest(cache_file, schema, save_json):
    path = manifest_path(cache_file)
    if not path.exists():
        directory(cache_file).mkdir(parents=True, exist_ok=True, mode=0o700)
        save_json(path, {"layout": 6, "entry_schema": schema, "tombstones": {}},
                  mode=0o600)
        invalidate(path)
    return read_manifest(cache_file, schema)

def _valid_payload(payload, code, path):
    return (isinstance(payload, dict)
            and type(payload.get("version")) is int
            and payload["version"] >= 0
            and isinstance(payload.get("entry"), dict)
            and _code_from_payload(path, payload) == code)


def read_entry(cache_file, code, tombstones):
    """权威原件损坏时拒绝使用备份作在线基线，留给停写维护。"""
    path = entry_path(cache_file, code)
    try:
        payload = read_json(path)
        if payload is not None and not _valid_payload(payload, code, path):
            raise ValueError("entry 结构无效")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        backup = directory(cache_file).with_name(directory(cache_file).name + ".bak") / "entries" / path.name
        logger.error("基金缓存 %s 权威原件损坏，拒绝在线恢复；备份路径 %s: %s",
                     code, backup, exc)
        return None, True
    if payload is None or payload["version"] <= tombstones.get(code, -1):
        return None, False
    return payload, False


def load(cache_file, schema, codes=None, *, identities=None, clean_expired=True):
    """按 codes 读取，None 表示全表；任一原件损坏即拒绝视图。"""
    manifest = read_manifest(cache_file, schema)
    entries_dir = directory(cache_file) / "entries"
    if entries_dir.is_symlink():
        raise ValueError(f"缓存分片目录为符号链接: {entries_dir}")
    if codes is None:
        codes = set(manifest["tombstones"])
        if entries_dir.exists():
            for path in entries_dir.glob("*.json"):
                try:
                    if path.is_symlink():
                        raise ValueError("entry 路径为符号链接")
                    name = path.stem
                    if _HASHED.fullmatch(name):
                        payload = read_json(path)
                        if payload is None or not isinstance(payload, dict):
                            raise ValueError("entry 结构无效")
                        codes.add(_code_from_payload(path, payload))
                    elif _CODE.fullmatch(name) and not name.startswith("_") and _code_name(name) == name:
                        codes.add(name)
                    else:
                        raise ValueError("entry 文件名无效")
                except (OSError, ValueError, json.JSONDecodeError) as exc:
                    raise ValueError(f"基金缓存损坏: {path}") from exc
    result = {"_version": schema, "_entry_versions": {}}
    for code in dict.fromkeys(str(code) for code in codes):
        if code in _RESERVED:
            if identities is not None:
                identities[code] = (None, 0)
            continue
        path = entry_path(cache_file, code)
        for _ in range(2):
            before = identity(path)
            payload, corrupted = read_entry(cache_file, code, manifest["tombstones"])
            after = identity(path)
            if before == after:
                break
        else:
            raise RuntimeError(f"基金缓存读取期间变化: {path}")
        if corrupted:
            raise ValueError(f"基金缓存损坏: {path}")
        if identities is not None:
            identities[code] = (after, manifest["tombstones"].get(code, 0))
        if payload is None:
            if code in manifest["tombstones"]:
                result["_entry_versions"][code] = manifest["tombstones"][code]
            continue
        entry = copy.deepcopy(payload["entry"])
        if clean_expired:
            cache_schema.clean_expired_entry(entry, time.time())
        if entry or not clean_expired:
            result[code] = entry
        result["_entry_versions"][code] = payload["version"]
    return result

def _backup_entry(cache_file, code, payload, save_json):
    """每项写前保存已验证旧版；20 小时轮换，损坏原件绝不进备份。"""
    if payload is None:
        return
    root = directory(cache_file)
    name = entry_path(cache_file, code).name
    backup_root = root.with_name(root.name + ".bak")
    older_root = root.with_name(root.name + ".bak.1")
    backup = backup_root / "entries" / name
    older = older_root / "entries" / name
    if any(path.is_symlink() for path in (
        backup_root, backup.parent, backup, older_root, older.parent, older
    )):
        raise ValueError("缓存分片备份路径为符号链接")
    if backup.exists() and time.time() - backup.stat().st_mtime < 20 * 3600:
        return
    backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if backup.exists():
        older.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(backup, older)
    with stage_timing.stage("qcache_backup_write"):
        save_json(backup, payload, mode=0o600)
    invalidate(backup)


@dataclass
class SavePlan:
    """本轮独立准备的写入内容；提交时仍验证权威版本、墓碑和文件身份。"""
    source: dict
    entries: list
    versions: dict | None
    identities: dict
    baseline_codes: set


def prepare_save(data, snapshot_type, *, encode=None):
    """比较、复制及可确定版本的编码在取得全局存储锁之前完成。"""
    snapshot = isinstance(data, snapshot_type)
    versions = dict(data.versions) if snapshot else None
    identities = dict(data.file_identities) if snapshot else {}
    baseline_codes = set(data.baseline) if snapshot else set()
    entries = []
    for code, value in list(data.items()):
        if code in _RESERVED:
            continue
        with stage_timing.stage("qcache_compare", cpu_name="qcache_compare_cpu"):
            unchanged = snapshot and code in data.baseline and same_persisted(value, data.baseline[code])
        if unchanged:
            continue
        with stage_timing.stage("qcache_copy"):
            frozen = copy.deepcopy(value)
        encoded = None
        if snapshot and encode is not None:
            payload = {"version": versions.get(code, 0) + 1, "entry": frozen}
            if _HASHED.fullmatch(_code_name(code)):
                payload["code"] = code
            encoded = encode(payload)
        entries.append((code, frozen, encoded))
    return SavePlan(data, entries, versions, identities, baseline_codes)


def save(cache_file, schema, data, snapshot_type, save_json, state_file_lock, *, prepared=None):
    """只提交变化 entry，版本、墓碑与读取时完整文件身份共同 CAS。"""
    with stage_timing.stage("qcache_manifest"):
        manifest = ensure_manifest(cache_file, schema, save_json)
    plan = prepare_save(data, snapshot_type) if prepared is None else prepared
    if plan.source is not data:
        raise ValueError("缓存准备计划不属于本次视图")
    accepted, conflicts = {}, set()
    for code, value, encoded in plan.entries:
        path = entry_path(cache_file, code)
        lock_started = time.perf_counter()
        with state_file_lock(path):
            stage_timing.record_stage("qcache_entry_lock_wait", (time.perf_counter() - lock_started) * 1000)
            with stage_timing.stage("qcache_entry_read", cpu_name="qcache_entry_read_cpu"):
                path.parent.chmod(0o700)
                path.with_name(path.name + ".lock").chmod(0o600)
                before = identity(path)
                current, corrupted = read_entry(cache_file, code, manifest["tombstones"])
            if corrupted or identity(path) != before:
                raise ValueError(f"权威 entry 损坏或读取期间变化，拒绝覆盖: {path}")
            tombstone = manifest["tombstones"].get(code, 0)
            version = max(current["version"] if current else 0, tombstone)
            if isinstance(data, snapshot_type):
                expected = plan.identities.get(code)
                if (expected is None and code not in plan.baseline_codes
                        and code not in plan.versions):
                    # 全表视图新增代码：读取时未枚举该 code，只允许原件和墓碑仍为空。
                    expected = (None, 0)
                if current is None and code in plan.baseline_codes:
                    conflicts.add(code)
                    data.deleted_conflicts.add(code)
                    continue
                if plan.versions.get(code, 0) != version or expected != (before, tombstone):
                    conflicts.add(code)
                    if current is None and (before is not None or tombstone):
                        data.deleted_conflicts.add(code)
                    continue
            if not isinstance(value, dict):
                raise ValueError(f"entry 须为 dict: {code}")
            if identity(path) != before:
                raise RuntimeError(f"权威 entry 提交前变化: {path}")
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with stage_timing.stage("qcache_backup_check"):
                _backup_entry(cache_file, code, current, save_json)
            payload = {"version": version + 1, "entry": value}
            if _HASHED.fullmatch(path.stem):
                payload["code"] = code
            with stage_timing.stage("qcache_entry_write"):
                if encoded is None:
                    save_json(path, payload, mode=0o600)
                else:
                    save_json(path, payload, mode=0o600, encoded=encoded)
            invalidate(path)
            # v1.12.53:仍持有该分片写锁，落盘确实换了文件身份才登记 (新身份 → 官净事实)。
            after = identity(path)
            money_fact_memo.note_entry(cache_file, code, (after, tombstone) if after != before else None, value)
            accepted[code] = (version + 1, value)
    if isinstance(data, snapshot_type):
        for code, (version, value) in accepted.items():
            with stage_timing.stage("qcache_baseline_copy"):
                data.baseline[code] = value
            data.versions[code] = version
            data.file_identities[code] = (identity(entry_path(cache_file, code)),
                                          manifest["tombstones"].get(code, 0))
        data.conflicts.update(conflicts)
    return conflicts

def prune(cache_file, schema, codes, save_json, state_file_lock):
    manifest = read_manifest(cache_file, schema, mutable=True)
    removed = set()
    for code in codes:
        path = entry_path(cache_file, code)
        with state_file_lock(path):
            path.parent.chmod(0o700)
            path.with_name(path.name + ".lock").chmod(0o600)
            payload, corrupted = read_entry(cache_file, code, manifest["tombstones"])
            if corrupted:
                raise ValueError(f"entry 损坏，拒绝删除: {path}")
            if payload is None:
                continue
            manifest["tombstones"][code] = payload["version"] + 1
            save_json(manifest_path(cache_file), manifest, mode=0o600)
            invalidate(manifest_path(cache_file))
            path.unlink()
            invalidate(path)
            removed.add(code)
    return removed



def read_cache_at(path, codes=None, *, active_cache_file=None):
    """按显式路径纯读取旧 JSON 或 v6，不载入运行时配置与环境。"""
    requested = Path(path)
    cache_file = (requested.parent / "quant_engine_cache.json"
                  if requested.is_dir() and requested.name == "quant_cache" else requested)
    manifest = manifest_path(cache_file)
    if requested.is_file():
        active = active_cache_file is not None and requested.resolve() == Path(active_cache_file).resolve()
        if manifest.exists() and (active or requested.name == "quant_engine_cache.json"):
            raise RuntimeError("新旧缓存同时存在，拒绝混合读取")
        with requested.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError(f"缓存根节点不是对象: {requested}")
        if codes is None:
            return data
        selected = {str(code) for code in codes}
        versions = data.get("_entry_versions", {})
        return {
            "_version": data.get("_version"),
            "_entry_versions": {code: version for code, version in versions.items()
                                if code in selected} if isinstance(versions, dict) else versions,
            **{code: data[code] for code in selected if code in data},
        }
    if manifest.exists():
        if cache_file.exists():
            raise RuntimeError("新旧缓存同时存在，拒绝混合读取")
        return load(cache_file, ENTRY_SCHEMA, codes, clean_expired=False)
    raise FileNotFoundError(f"缓存不存在: {requested}")

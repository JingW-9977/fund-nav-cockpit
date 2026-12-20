"""证据账本 v3 的基金级不可变代次存储。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from threading import RLock

from core import stage_timing
from core.valuation import evidence_ledger as ledger
from core.valuation import ledger_bytes

logger = logging.getLogger(__name__)
LAYOUT_VERSION = 3
PARTITIONS = ("pending", "paired_session_closed", "paired_in_progress", "paired_ids")
_PROCESS_LOCKS: dict[str, RLock] = {}
_LOCK_GUARD = RLock()
_VERIFIED: dict[tuple[str, str], tuple[int, int, int, int, int]] = {}
_VERIFIED_GUARD = RLock()
# 当前及两代保留分区也各占证明槽，覆盖当前和两倍规模时不被旧代次挤出。
_VERIFIED_LIMIT = 32768
_STRUCTURAL: dict[str, tuple[int, int, int, int, int, str]] = {}


def directory(path: Path) -> Path:
    return path.with_name("valuation_ledger" if path.name == "valuation_replay_ledger.json" else f"{path.stem}_v3")


def rollback_state_path(path: Path) -> Path:
    """回滚中断标记与目标 v3 目录同级，防止双路径缺失被误判为空安装。"""
    root = directory(path)
    return root.with_name(f"{root.name}.rollback-state.json")


def fund_directory(root: Path, code: str) -> Path:
    return root / "funds" / hashlib.sha256(code.encode("utf-8")).hexdigest()


@stage_timing.stage("ledger_v3_serialize", cpu_name="ledger_v3_serialize_cpu")
def _compact(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


@stage_timing.stage("ledger_v3_dir_fsync")
def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_atomic(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            with stage_timing.stage("ledger_v3_file_write"):
                handle.write(payload)
                handle.flush()
            with stage_timing.stage("ledger_v3_file_fsync"):
                os.fsync(handle.fileno())
        with stage_timing.stage("ledger_v3_replace"):
            os.replace(temp, path)
        _fsync_directory(path.parent)
    finally:
        temp.unlink(missing_ok=True)


@contextmanager
def layout_guard(path: Path):
    """迁移独占旧账本锁；v3 writer 持共享锁仍可按基金并行。"""
    started = time.perf_counter()
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        stage_timing.record_stage("ledger_v3_layout_wait", (time.perf_counter() - started) * 1000)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def shared_lock(path: Path):
    """读取一只基金期间阻止其旧代次回收。"""
    try:
        handle = path.open("rb")
    except OSError as exc:
        raise ledger.LedgerError(f"账本基金锁不存在/损坏:{path}") from exc
    with handle:
        import fcntl
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


@contextmanager
def lock(path: Path):
    started = time.perf_counter()
    key = str(path)
    with _LOCK_GUARD:
        local = _PROCESS_LOCKS.setdefault(key, RLock())
    with local:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        with os.fdopen(fd, "a+b") as handle:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            stage_timing.record_stage("ledger_v3_lock_wait", (time.perf_counter() - started) * 1000)
            try:
                with stage_timing.stage("ledger_v3_lock_hold"):
                    yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_json(path: Path, *, cached=None):
    try:
        if cached is not None:
            payload, _identity = _checked_payload(path, None, use_cache=cached)
        else:
            with stage_timing.stage("ledger_v3_read"):
                payload = path.read_bytes()
        with stage_timing.stage("ledger_v3_parse", cpu_name="ledger_v3_parse_cpu"):
            return json.loads(payload.decode("utf-8")), payload
    except (OSError, UnicodeError, ValueError, RecursionError) as exc:
        if cached is not None:
            ledger_bytes.discard((str(path), None))
        raise ledger.LedgerError(f"账本 {path} 不可读/损坏,拒绝覆盖:{exc}") from exc


def _validate_meta(raw):
    if not isinstance(raw, dict) or raw.get("_schema_version") != LAYOUT_VERSION:
        raise ledger.LedgerError("账本 v3 meta schema 不兼容")
    if set(raw) - {"_schema_version", "collector_started_at", "producer_diagnostics"}:
        raise ledger.LedgerError("账本 v3 meta 含未知字段")
    probe = {"_schema_version": ledger.SCHEMA_VERSION, "funds": {}}
    probe.update({k: v for k, v in raw.items() if k != "_schema_version"})
    ledger._validate_store(probe)
    return raw


def read_meta(root: Path, *, missing_ok=False):
    path = root / "_meta.json"
    if not path.exists():
        if missing_ok and not root.exists():
            return {"_schema_version": LAYOUT_VERSION}
        raise ledger.LedgerError(f"账本 {path} 不存在/损坏,拒绝覆盖")
    return _validate_meta(_read_json(path)[0])


def update_meta(root: Path, *, timestamp: str, start_collector: bool,
                has_observations: bool, producer_diagnostics=None) -> bool:
    with lock(root / "_meta.lock"):
        meta = read_meta(root, missing_ok=True)
        changed = False
        if (has_observations or start_collector) and not meta.get("collector_started_at"):
            meta["collector_started_at"] = timestamp
            changed = True
        if producer_diagnostics is not None:
            incoming = ledger._canonical_producer_diagnostics(producer_diagnostics, observed_at=timestamp)
            if ledger._producer_diagnostics_update_due(meta.get("producer_diagnostics"), incoming):
                meta["producer_diagnostics"] = incoming
                changed = True
        if changed or not (root / "_meta.json").exists():
            _validate_meta(meta)
            _write_atomic(root / "_meta.json", _compact(meta))
        return changed


@stage_timing.stage("ledger_v3_current", cpu_name="ledger_v3_current_cpu")
def _current(fund_dir: Path):
    if fund_dir.is_symlink() or fund_dir.parent.is_symlink():
        raise ledger.LedgerError("账本基金分片目录不允许符号链接")
    pointer = fund_dir / "CURRENT"
    if not pointer.exists():
        if fund_dir.exists() and any(fund_dir.iterdir()):
            raise ledger.LedgerError(f"账本 {fund_dir} 缺少 CURRENT,拒绝覆盖")
        return None
    # CURRENT 路径可反复替换，锁内每次重新打开，不能靠 stat 身份复用旧指针。
    current = _read_json(pointer, cached=False)[0]
    if not isinstance(current, dict) or set(current) != {"generation", "code", "digests", "previous", "pending_count"}:
        raise ledger.LedgerError("账本 CURRENT 非法")
    generation, code, digests = current["generation"], current["code"], current["digests"]
    previous = current["previous"]
    pending_count = current["pending_count"]
    if (not isinstance(pending_count, int) or isinstance(pending_count, bool)
            or pending_count < 0 or pending_count > ledger.PENDING_CAP_PER_FUND
            or not isinstance(generation, str) or not re.fullmatch(r"[0-9a-f]{32}", generation)
            or not isinstance(code, str) or not code or len(code) > 32 or "|" in code or code.strip() != code
            or not isinstance(digests, dict) or set(digests) != set(PARTITIONS)
            or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
                   for value in digests.values())
            or not isinstance(previous, list) or len(previous) > 2
            or len(previous) != len(set(previous))
            or any(not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value)
                   or value == generation for value in previous)):
        raise ledger.LedgerError("账本 CURRENT 字段非法")
    if fund_directory(fund_dir.parent.parent, code) != fund_dir:
        raise ledger.LedgerError("账本 CURRENT 基金身份不符")
    generations = fund_dir / "generations"
    active = generations / generation
    if generations.is_symlink() or active.is_symlink() or not active.is_dir():
        raise ledger.LedgerError("账本 CURRENT 指向缺失/非法代次")
    return current


def _identity(info):
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns, info.st_size


def _file_stamp(path: Path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ledger.LedgerError(f"账本 {path} 不是常规文件,拒绝覆盖")
    return _identity(info)


def _checked_payload(path: Path, digest: str | None, *, use_cache: bool):
    """身份未变时复用已验字节；未命中仍同次打开、核身份与摘要。"""
    key = (str(path), digest)
    try:
        before = _file_stamp(path)
        if use_cache:
            payload = ledger_bytes.get(key, before)
            if payload is not None:
                if _file_stamp(path) != before:
                    raise ledger.LedgerError(f"账本 {path} 读取期间身份变化,拒绝覆盖")
                stage_timing.record_stage("ledger_v3_cache_hit", 0.0)
                return payload, before
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or _identity(opened) != before:
                raise ledger.LedgerError(f"账本 {path} 读取期间身份变化,拒绝覆盖")
            with stage_timing.stage("ledger_v3_read"):
                payload = handle.read()
            after = os.fstat(handle.fileno())
        if _identity(after) != before or _file_stamp(path) != before:
            raise ledger.LedgerError(f"账本 {path} 读取期间身份变化,拒绝覆盖")
        if digest is not None:
            with stage_timing.stage("ledger_v3_hash", cpu_name="ledger_v3_hash_cpu"):
                if hashlib.sha256(payload).hexdigest() != digest:
                    raise ledger.LedgerError(f"账本 {path} 摘要不符,拒绝覆盖")
        if use_cache:
            ledger_bytes.put(key, before, payload)
        return payload, before
    except (OSError, ledger.LedgerError) as exc:
        ledger_bytes.discard(key)
        if isinstance(exc, ledger.LedgerError):
            raise
        raise ledger.LedgerError(f"账本 {path} 不可读/损坏,拒绝覆盖:{exc}") from exc


def _stamp(path: Path, digest: str):
    try:
        return (*_file_stamp(path), digest)
    except OSError as exc:
        raise ledger.LedgerError(f"账本 {path} 不可读/损坏,拒绝覆盖:{exc}") from exc


def _remember_proof(table, key, value):
    """调用方持证明锁；命中/续期移到末尾，淘汰真正最久未用的证明。"""
    table.pop(key, None)
    table[key] = value
    if len(table) > _VERIFIED_LIMIT:
        table.pop(next(iter(table)))


def _structural_valid(path: Path, digest: str) -> bool:
    with _VERIFIED_GUARD:
        stamp = _stamp(path, digest)
        if _STRUCTURAL.get(str(path)) != stamp:
            return False
        _remember_proof(_STRUCTURAL, str(path), stamp)
        return True


@stage_timing.stage("ledger_v3_proof")
def _mark_structural(path: Path, digest: str, *, source: Path | None = None) -> None:
    """结构证明只能继承已核验的同一身份，不能替新身份补签。"""
    with _VERIFIED_GUARD:
        proof = _stamp(path, digest)
        source_key = (str(source if source is not None else path), digest)
        if _VERIFIED.get(source_key) != proof[:5]:
            raise ledger.LedgerError(f"账本 {path} 身份与已校验分区不符,拒绝覆盖")
        _remember_proof(_STRUCTURAL, str(path), proof)
        _remember_proof(_VERIFIED, (str(path), digest), proof[:5])


@stage_timing.stage("ledger_v3_verify", cpu_name="ledger_v3_verify_cpu")
def _verified_payload(path: Path, digest: str, *, load: bool, use_cache=True) -> bytes | None:
    """常规稳态读可复用身份未变的已验字节；完整配对读仍重新打开核验。"""
    key = (str(path), digest)
    if not load:
        try:
            stamp = _file_stamp(path)
        except OSError as exc:
            ledger_bytes.discard(key)
            raise ledger.LedgerError(f"账本 {path} 不可读/损坏,拒绝覆盖:{exc}") from exc
        with _VERIFIED_GUARD:
            if _VERIFIED.get(key) == stamp:
                _remember_proof(_VERIFIED, key, stamp)
                return None
    payload, stamp = _checked_payload(path, digest, use_cache=load and use_cache)
    with _VERIFIED_GUARD:
        _remember_proof(_VERIFIED, key, stamp)
    return payload


def _partition(current, fund_dir: Path, field: str, *, load: bool, use_cache=True):
    path = fund_dir / "generations" / current["generation"] / f"{field}.json"
    payload = _verified_payload(path, current["digests"][field], load=load, use_cache=use_cache)
    if not load:
        return None
    try:
        with stage_timing.stage("ledger_v3_parse", cpu_name="ledger_v3_parse_cpu"):
            raw = json.loads(payload.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError) as exc:
        ledger_bytes.discard((str(path), current["digests"][field]))
        raise ledger.LedgerError(f"账本 {path} 不可读/损坏,拒绝覆盖:{exc}") from exc
    if not isinstance(raw, dict) or set(raw) != {"rows"} or not isinstance(raw["rows"], list):
        ledger_bytes.discard((str(path), current["digests"][field]))
        raise ledger.LedgerError(f"账本 {path} 分区结构非法")
    return raw["rows"]

def load_fund(root: Path, code: str, *, paired=False):
    fund_dir = fund_directory(root, code)
    current = _current(fund_dir)
    if current is None:
        return {"pending": [], "paired": []}, set(), None
    if current["code"] != code:
        raise ledger.LedgerError("账本基金代码与 CURRENT 不符")
    if not paired:
        generation_dir = fund_dir / "generations" / current["generation"]
        if not all(_structural_valid(generation_dir / f"{field}.json", current["digests"][field])
                   for field in ("paired_session_closed", "paired_in_progress")):
            with stage_timing.stage("ledger_v3_full_load", cpu_name="ledger_v3_full_load_cpu"):
                full_entry, ids, current = load_fund(root, code, paired=True)
            return {"pending": full_entry["pending"], "paired": []}, ids, current
    for field in ("paired_session_closed", "paired_in_progress"):
        if not paired:
            _partition(current, fund_dir, field, load=False)
    pending = _partition(current, fund_dir, "pending", load=True, use_cache=not paired)
    if len(pending) != current["pending_count"]:
        raise ledger.LedgerError("账本 CURRENT pending_count 与分区不符")
    ids = _partition(current, fund_dir, "paired_ids", load=True, use_cache=not paired)
    if any(not isinstance(value, str) for value in ids) or len(ids) != len(set(ids)):
        raise ledger.LedgerError("账本 paired_ids 索引非法")
    closed = _partition(current, fund_dir, "paired_session_closed", load=True, use_cache=False) if paired else []
    progress = _partition(current, fund_dir, "paired_in_progress", load=True, use_cache=False) if paired else []
    if paired:
        by_id = {row.get("id"): row for row in closed + progress if isinstance(row, dict)}
        if len(by_id) != len(closed) + len(progress) or set(by_id) != set(ids):
            raise ledger.LedgerError("账本 paired_ids 索引与分区不符")
        paired_rows = [by_id[row_id] for row_id in ids]
    else:
        paired_rows = []
    entry = {"pending": pending, "paired": paired_rows}
    if paired:
        ledger._validate_store({"_schema_version": ledger.SCHEMA_VERSION, "funds": {code: entry}})
        if set(ids) != {row["id"] for row in entry["paired"]}:
            raise ledger.LedgerError("账本 paired_ids 索引与分区不符")
        for field in PARTITIONS:
            _mark_structural(fund_dir / "generations" / current["generation"] / f"{field}.json",
                             current["digests"][field])
    else:
        for row in pending:
            ledger._validate_observation(row, code=code, paired=False)
        if len(pending) > ledger.PENDING_CAP_PER_FUND or set(ids) & {row["id"] for row in pending}:
            raise ledger.LedgerError("账本 pending 与 paired_ids 冲突")
    return entry, set(ids), current


def write_fund(root: Path, code: str, entry: dict, current=None, *, paired_loaded: bool) -> None:
    """只发布完整基金目录，异常时清理本调用未发布的暂存内容。"""
    fund_dir = fund_directory(root, code)
    if current is not None:
        return _write_fund(root, code, entry, current, paired_loaded=paired_loaded,
                           work_dir=fund_dir)
    with tempfile.TemporaryDirectory(prefix=f".{fund_dir.name}.", suffix=".staging",
                                     dir=root) as temporary:
        return _write_fund(root, code, entry, current, paired_loaded=paired_loaded,
                           work_dir=Path(temporary) / "fund")


def _write_fund(root: Path, code: str, entry: dict, current, *,
                paired_loaded: bool, work_dir: Path) -> None:
    fund_dir = fund_directory(root, code)
    if paired_loaded:
        ledger._validate_store({"_schema_version": ledger.SCHEMA_VERSION, "funds": {code: entry}})
    else:
        if current is None and entry["paired"]:
            raise ledger.LedgerError("账本未加载配对分区")
        if len(entry["pending"]) > ledger.PENDING_CAP_PER_FUND:
            raise ledger.LedgerError("账本 pending 超出容量上限")
        for row in entry["pending"]:
            ledger._validate_observation(row, code=code, paired=False)
    is_new = current is None
    work_dir.mkdir(parents=True, exist_ok=False if is_new else True, mode=0o700)
    generation = secrets.token_hex(16)
    generation_dir = work_dir / "generations" / generation
    generation_dir.mkdir(parents=True, mode=0o700)
    parts = {"pending": entry["pending"]}
    if paired_loaded or is_new:
        closed = [row for row in entry["paired"] if row["capture_phase"] == ledger.CAPTURE_PHASE_SESSION_CLOSED]
        progress = [row for row in entry["paired"] if row["capture_phase"] == ledger.CAPTURE_PHASE_IN_PROGRESS]
        parts.update({"paired_session_closed": closed, "paired_in_progress": progress,
                      "paired_ids": [row["id"] for row in entry["paired"]]})
    digests = {}
    for field in PARTITIONS:
        target = generation_dir / f"{field}.json"
        if field not in parts:
            digests[field] = current["digests"][field]
            source = fund_dir / "generations" / current["generation"] / f"{field}.json"
            was_valid = _structural_valid(source, digests[field])
            with stage_timing.stage("ledger_v3_link"):
                os.link(source, target)
            if was_valid:
                # hardlink 会改变 inode 的 ctime；重新核验目标摘要后才能登记新身份。
                _verified_payload(target, digests[field], load=False)
                _mark_structural(target, digests[field])
            continue
        payload = _compact({"rows": parts[field]})
        digests[field] = hashlib.sha256(payload).hexdigest()
        if current is not None and current["digests"][field] == digests[field]:
            source = fund_dir / "generations" / current["generation"] / f"{field}.json"
            was_valid = _structural_valid(source, digests[field])
            with stage_timing.stage("ledger_v3_link"):
                os.link(source, target)
            if was_valid:
                # hardlink 会改变 inode 的 ctime；重新核验目标摘要后才能登记新身份。
                _verified_payload(target, digests[field], load=False)
                _mark_structural(target, digests[field])
        else:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as handle:
                with stage_timing.stage("ledger_v3_file_write"):
                    handle.write(payload)
                    handle.flush()
                with stage_timing.stage("ledger_v3_file_fsync"):
                    os.fsync(handle.fileno())
            _verified_payload(target, digests[field], load=False)
    _fsync_directory(generation_dir)
    _fsync_directory(generation_dir.parent)
    previous = [] if current is None else [current["generation"], *current["previous"][:1]]
    pointer = _compact({"generation": generation, "code": code,
                        "digests": digests, "previous": previous,
                        "pending_count": len(entry["pending"])})
    _write_atomic(work_dir / "CURRENT", pointer)
    for field in PARTITIONS:
        target = generation_dir / f"{field}.json"
        _verified_payload(target, digests[field], load=False)
        _mark_structural(target, digests[field])
    if is_new:
        root.joinpath("funds").mkdir(parents=True, exist_ok=True, mode=0o700)
        lock_file = fund_dir.with_suffix(".lock")
        fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        os.close(fd)
        if fund_dir.is_symlink() or (fund_dir.exists() and (
                not fund_dir.is_dir() or any(fund_dir.iterdir()))):
            raise ledger.LedgerError("账本基金目录意外出现,拒绝覆盖")
        os.replace(work_dir, fund_dir)
        _fsync_directory(fund_dir.parent)
        for field in PARTITIONS:
            target = fund_dir / "generations" / generation / f"{field}.json"
            _verified_payload(target, digests[field], load=False)
            _mark_structural(target, digests[field])


@stage_timing.stage("ledger_v3_reclaim")
def _collect_old_generations(fund_dir: Path, keep: set[str], *, limit=4):
    """只清理本基金 CURRENT 未引用的 v3 代次，至多 limit 个（默认四个）。"""
    generations = fund_dir / "generations"
    removed = 0
    stale = []
    try:
        base = generations.resolve(strict=True)
        stale = sorted(
            child for child in generations.iterdir()
            if re.fullmatch(r"[0-9a-f]{32}", child.name) and child.name not in keep
        )
        for child in stale[:limit]:
            if child.is_symlink() or not child.is_dir() or child.resolve(strict=True).parent != base:
                raise ledger.LedgerError(f"旧代次路径非法:{child}")
            shutil.rmtree(child)
            removed += 1
        if removed:
            _fsync_directory(generations)
        return removed, len(stale) - removed, False
    except (OSError, ledger.LedgerError) as exc:
        logger.warning("账本旧代次回收失败:%s", exc)
        return removed, len(stale) - removed, True



@contextmanager
def _maintenance_lock(path: Path, *, exclusive):
    """维护只尝试取得既有锁，遇 writer/reader 或迁移立即让行。"""
    import fcntl
    local = None
    fd = None
    if exclusive:
        with _LOCK_GUARD:
            local = _PROCESS_LOCKS.setdefault(str(path), RLock())
        if not local.acquire(blocking=False):
            yield False
            return
    try:
        try:
            fd = os.open(path, os.O_RDWR | getattr(os, "O_NOFOLLOW", 0))
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ledger.LedgerError("账本维护锁不是常规文件")
            fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except (BlockingIOError, FileNotFoundError):
            yield False
            return
        yield True
    finally:
        if fd is not None:
            os.close(fd)
        if local is not None:
            local.release()


def collect_garbage(path: Path, *, cursor="", max_funds=32, max_generations=4,
                    budget_seconds=0.25, stop=None):
    """刷新外有界回收；每只重读 CURRENT，继续保护当前及两代历史。"""
    root = directory(path)
    result = {"cursor": cursor, "scanned": 0, "removed": 0, "backlog": 0,
              "skipped": 0, "failed": 0}
    if max_funds <= 0 or max_generations <= 0 or budget_seconds <= 0 or not root.exists():
        return result
    deadline = time.monotonic() + budget_seconds
    try:
        with _maintenance_lock(path.with_name(path.name + ".lock"), exclusive=False) as layout_locked:
            if not layout_locked:
                result["skipped"] += 1
                return result
            if path.exists() or rollback_state_path(path).exists() or root.is_symlink():
                raise ledger.LedgerError("账本维护遇布局冲突或回滚，拒绝回收")
            read_meta(root)
            funds = root / "funds"
            if funds.is_symlink() or not funds.is_dir():
                raise ledger.LedgerError("账本维护遇非法基金目录")
            candidates = sorted(child for child in funds.iterdir()
                                if re.fullmatch(r"[0-9a-f]{64}", child.name))
            ordered = [child for child in candidates if child.name > cursor]
            if not ordered:
                ordered = candidates
            for fund_dir in ordered:
                if (result["scanned"] >= max_funds or time.monotonic() >= deadline
                        or (stop is not None and stop())):
                    break
                result["scanned"] += 1
                result["cursor"] = fund_dir.name
                try:
                    with _maintenance_lock(fund_dir.with_suffix(".lock"), exclusive=True) as locked:
                        if not locked:
                            result["skipped"] += 1
                            continue
                        current = _current(fund_dir)
                        if current is None:
                            continue
                        active = fund_dir / "generations" / current["generation"]
                        proofs = {field: _structural_valid(active / f"{field}.json", current["digests"][field])
                                  for field in PARTITIONS}
                        removed, backlog, failed = _collect_old_generations(
                            fund_dir, {current["generation"], *current["previous"]}, limit=max_generations,
                        )
                        result["removed"] += removed
                        result["backlog"] += backlog
                        result["failed"] += int(failed)
                        if removed:
                            # unlink 硬链接会变 ctime，只给先前已有结构证明的当前分区续签。
                            for field, proven in proofs.items():
                                if proven:
                                    target = active / f"{field}.json"
                                    _verified_payload(target, current["digests"][field], load=False)
                                    _mark_structural(target, current["digests"][field])
                except Exception:
                    # 损坏 JSON 的类型/编码异常也只隔离本分片，游标已推进，不能饿死后续基金。
                    result["failed"] += 1
                    logger.warning("账本维护跳过异常分片", exc_info=True)
    except (OSError, ledger.LedgerError):
        result["failed"] += 1
        logger.warning("账本维护本轮退出", exc_info=True)
    return result


def read_store(root: Path):
    meta = read_meta(root)
    store = {"_schema_version": ledger.SCHEMA_VERSION, "funds": {}}
    store.update({key: value for key, value in meta.items() if key != "_schema_version"})
    funds_dir = root / "funds"
    if funds_dir.is_symlink() or not funds_dir.is_dir():
        raise ledger.LedgerError("账本 v3 funds 目录不存在/损坏")
    if funds_dir.exists():
        for fund_dir in funds_dir.iterdir():
            if fund_dir.is_file() and fund_dir.name.endswith(".lock"):
                continue
            if not fund_dir.is_dir() or not re.fullmatch(r"[0-9a-f]{64}", fund_dir.name):
                raise ledger.LedgerError("账本 funds 目录含非法分片")
            with shared_lock(fund_dir.with_suffix(".lock")):
                current = _current(fund_dir)
                if current is None:
                    continue
                code = current["code"]
                entry, _ids, _pointer = load_fund(root, code, paired=True)
                store["funds"][code] = entry
    return ledger._validate_store(store)

def _require_layout(root: Path) -> None:
    # 元数据或 funds 目录损坏时先停写，避免分片提交后才发现全局损坏。
    with stage_timing.stage("ledger_v3_meta"):
        read_meta(root)
    if (root / "funds").is_symlink() or not (root / "funds").is_dir():
        raise ledger.LedgerError("账本 v3 funds 目录不存在/损坏")


def _apply_funds(root: Path, clean: list[tuple[str, dict]], official_rates, *,
                 timestamp: str, pair_candidates=None, known_official_dates=None) -> dict:
    """逐基金锁内：先用给定官方值配对旧 pending,再并入本批观测(配对在前，同轮观测不会被同轮官净配上)。

    ``known_official_dates`` 不为 ``None`` 时(只追加、不配对的写权周期)按锁外已读的盘上官净日做迟到核对，
    未读盘且本批会改动账本的基金整只跳过、列入 ``needs_probe``,锁内绝不读缓存。
    """
    scope = None if pair_candidates is None else frozenset(
        candidate for candidate in pair_candidates if isinstance(candidate, str) and candidate
    )
    by_code: dict[str, list[dict]] = {}
    for code, row in clean:
        by_code.setdefault(code, []).append(row)
    official_codes = set(official_rates) if isinstance(official_rates, dict) else set()
    touched = sorted(set(by_code) | official_codes)
    added = paired_count = late = unverified = 0
    needs_probe: list[str] = []
    fund_changed = False
    for code in touched:
        if not isinstance(code, str) or not code or len(code) > 32 or "|" in code or code.strip() != code:
            continue
        fund_dir = fund_directory(root, code)
        if code not in by_code and not (fund_dir / "CURRENT").exists():
            continue
        with lock(fund_dir.with_suffix(".lock")):
            if code not in by_code:
                current_marker = _current(fund_dir)
                if current_marker is None or current_marker["pending_count"] == 0:
                    continue
            with stage_timing.stage("ledger_v3_load", cpu_name="ledger_v3_load_cpu"):
                entry, paired_ids, current = load_fund(root, code, paired=False)
            rows = by_code.get(code, [])
            if known_official_dates is not None and rows:
                screened, deferred, dropped_late, dropped_unverified = ledger._screen_late_observations(
                    [(code, row) for row in rows], known_official_dates,
                    lambda _code: (entry["pending"], paired_ids),
                )
                late += dropped_late
                unverified += dropped_unverified
                if deferred:
                    needs_probe.extend(deferred)
                    continue
                rows = [row for _code, row in screened]
            rates = official_rates.get(code) if isinstance(official_rates, dict) else None
            rates = rates if isinstance(rates, dict) else {}
            can_pair = any(
                row.get("official_known_at_capture") is False
                and (scope is None or row.get("candidate") in scope)
                and ledger._finite_or_none(rates.get(row.get("target_nav_date"))) is not None
                for row in entry["pending"]
            )
            if can_pair:
                with stage_timing.stage("ledger_v3_pair_load"):
                    entry, paired_ids, current = load_fund(root, code, paired=True)
            original_pending = list(entry["pending"])
            original_paired = list(entry["paired"])
            if can_pair:
                one = {"_schema_version": ledger.SCHEMA_VERSION, "funds": {code: entry}}
                with stage_timing.stage("ledger_v3_pair", cpu_name="ledger_v3_pair_cpu"):
                    paired_count += ledger._pair_loaded_pending(
                        one, {code: rates}, timestamp, candidate_scope=scope,
                    )
                paired_ids = {row["id"] for row in entry["paired"]}
            for row in rows:
                if ledger._merge_observation(entry, row, paired_ids) == "added":
                    added += 1
            if entry["pending"] != original_pending or entry["paired"] != original_paired:
                with stage_timing.stage("ledger_v3_write", cpu_name="ledger_v3_write_cpu"):
                    write_fund(root, code, entry, current, paired_loaded=can_pair or current is None)
                fund_changed = True
    return {"added": added, "paired": paired_count, "fund_changed": fund_changed,
            "needs_probe": needs_probe, "late_dropped": late, "unverified_dropped": unverified}


def flush(root: Path, clean: list[tuple[str, dict]], official_rates, *,
          timestamp: str, start_collector: bool, producer_diagnostics,
          pair_candidates=None, known_official_dates=None) -> dict:
    _require_layout(root)
    applied = _apply_funds(root, clean, official_rates, timestamp=timestamp,
                           pair_candidates=pair_candidates,
                           known_official_dates=known_official_dates)
    with stage_timing.stage("ledger_v3_meta"):
        meta_changed = update_meta(root, timestamp=timestamp, start_collector=start_collector,
                                   has_observations=bool(clean), producer_diagnostics=producer_diagnostics)
    result = {"observed": applied["added"], "paired": applied["paired"],
              "written": bool(applied["fund_changed"] or meta_changed)}
    if known_official_dates is not None:
        result.update(needs_probe=applied["needs_probe"], late_dropped=applied["late_dropped"],
                      unverified_dropped=applied["unverified_dropped"])
    return result


def pair(root: Path, official_rates, *, timestamp: str, pair_candidates=None) -> dict:
    """官净流专用：只用已提交的官方值配对既有 pending,不并入观测、不改 meta。按基金原子提交。"""
    _require_layout(root)
    applied = _apply_funds(root, [], official_rates, timestamp=timestamp,
                           pair_candidates=pair_candidates)
    return {"paired": applied["paired"], "written": bool(applied["fund_changed"])}


def initialize(root: Path) -> None:
    """仅用于空安装；已有旧文件的显式迁移由专用脚本处理。"""
    marker = root.with_name(f"{root.name}.rollback-state.json")
    if marker.exists():
        raise ledger.LedgerError(f"账本回滚未完成:{marker}")
    if root.exists():
        read_store(root)
        return
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=f".{root.name}.init-",
                                     dir=root.parent) as temporary:
        stage = Path(temporary)
        (stage / "funds").mkdir(mode=0o700)
        _write_atomic(stage / "_meta.json", _compact({"_schema_version": LAYOUT_VERSION}))
        _fsync_directory(stage)
        os.replace(stage, root)
        _fsync_directory(root.parent)

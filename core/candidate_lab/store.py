"""候选记账台的文件布局与参数快照存取。

``data/candidate_lab/`` 下:
- ``ledger/``:只追加的记录层(采样批次、逐基金预测、净值观察、配对、参数快照登记、缺口);
- ``params/gen-NNNNNN.json.gz`` + ``params/current.json``:参数快照,单写者、原子发布、带代次;
- ``nav_history.json`` / ``factor_history.json``:训练用的历史,可由记录层与行情重建;
- ``.job.lock``:写任务互斥。
另存的链头在 ``data/candidate_lab_head.json``(记录目录之外)。
"""
from __future__ import annotations

import fcntl
import gzip
import json
import os
import re
import secrets
from contextlib import contextmanager
from pathlib import Path

from core.candidate_lab import contract
from core.candidate_lab.chainlog import ChainLog, format_ts, parse_ts

SNAPSHOT_SCHEMA = 1
HISTORY_SCHEMA = 1
HISTORY_MAX_DAYS = 400


class StoreError(RuntimeError):
    """文件损坏或结构不对。调用方不得按空数据继续写。"""


class JobBusy(RuntimeError):
    """另一个写任务正在运行。"""


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if tmp.exists():
            tmp.unlink()


def _dump(value) -> bytes:
    return (contract.canonical_json(value) + "\n").encode("utf-8")


def _is_timestamp(value) -> bool:
    try:
        parse_ts(value)
    except ValueError:
        return False
    return True


DEFAULT_NAME = "candidate_lab"
_NAME_RE = re.compile(r"^candidate_lab(_[a-z]{2,8})?$")


class LabStore:
    """一个记账台实例的全部文件。``name`` 是 data/ 下的目录名:缺省是境内实例,海外的两个截面各用一个。"""

    def __init__(self, data_dir, name: str = DEFAULT_NAME):
        if not _NAME_RE.match(name):
            raise ValueError(f"记账台目录名不合法: {name!r}")
        self.data_dir = Path(data_dir)
        self.name = name
        self.root = self.data_dir / name
        self.params_dir = self.root / "params"
        self.nav_history_path = self.root / "nav_history.json"
        self.factor_history_path = self.root / "factor_history.json"
        self.second_source_path = self.root / "second_source.json"
        self.local_backfill_path = self.root / "local_backfill.json"
        self.job_lock_path = self.root / ".job.lock"

    def ledger(self) -> ChainLog:
        return ChainLog(self.root / "ledger", mirror=self.data_dir / f"{self.name}_head.json")

    @contextmanager
    def job_lock(self):
        """写任务互斥(采样、每晚任务、回填)。拿不到锁立刻报 JobBusy,不排队。"""
        self.root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.job_lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise JobBusy("另一个候选记账任务正在运行") from exc
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    # ── 历史(训练输入) ───────────────────────────────────────────────
    def _load_history(self, path: Path, key: str, *, with_cursor=False):
        try:
            with path.open("r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except FileNotFoundError:
            return ({}, 0) if with_cursor else {}
        except (OSError, ValueError) as exc:
            raise StoreError(f"{path.name} 读不出: {exc}") from exc
        series = raw.get(key) if isinstance(raw, dict) else None
        if not isinstance(raw, dict) or raw.get("schema") != HISTORY_SCHEMA or not isinstance(series, dict):
            raise StoreError(f"{path.name} 结构不对")
        for code, rows in series.items():
            if not isinstance(rows, dict):
                raise StoreError(f"{path.name} 里 {code} 不是对象")
        if with_cursor:
            if "observed_through" not in raw:
                return series, None  # 旧文件没有进度，不能假定全部观察都没处理
            cursor = raw["observed_through"]
            if type(cursor) is not int or cursor < 0:
                raise StoreError(f"{path.name} 里的观察序号无效")
            return series, cursor
        return series

    def _save_history(self, path: Path, key: str, series: dict, now, *, observed_through=None) -> None:
        trimmed = {
            str(code): {day: rows[day] for day in sorted(rows)[-HISTORY_MAX_DAYS:]}
            for code, rows in sorted(series.items()) if rows
        }
        payload = {"schema": HISTORY_SCHEMA, "updated_at": format_ts(now), key: trimmed}
        if observed_through is not None:
            payload["observed_through"] = observed_through
        _atomic_write_bytes(path, _dump(payload))

    def load_nav_history(self) -> dict:
        return self._load_history(self.nav_history_path, "funds")

    def load_nav_checkpoint(self):
        return self._load_history(self.nav_history_path, "funds", with_cursor=True)

    def save_nav_history(self, series: dict, now, *, observed_through=None) -> None:
        self._save_history(self.nav_history_path, "funds", series, now, observed_through=observed_through)

    def load_factor_history(self) -> dict:
        return self._load_history(self.factor_history_path, "factors")

    def save_factor_history(self, series: dict, now) -> None:
        self._save_history(self.factor_history_path, "factors", series, now)

    def load_local_backfill(self):
        """调用方持实例任务锁。读不出时保留原件，不能清空后重领当天额度。"""
        from core.candidate_lab import local_backfill
        try:
            state = json.loads(self.local_backfill_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as exc:
            raise StoreError(f"本币回填记录读不出: {exc}") from exc
        if not local_backfill.valid(state):
            raise StoreError("本币回填记录结构不对")
        return state

    def save_local_backfill(self, state):
        _atomic_write_bytes(self.local_backfill_path, _dump(state))

    # ── 第二来源交叉核对的状态(哪个因子核到哪天、哪些日子对不上) ──────────
    def load_second_source(self) -> dict:
        """读状态;不存在返回空白。读不出或结构不对抛 StoreError(不在看不懂的状态上继续遮训练输入)。"""
        from core.candidate_lab import second_source
        try:
            with self.second_source_path.open("r", encoding="utf-8") as handle:
                state = json.load(handle)
        except FileNotFoundError:
            return second_source.empty_state()
        except (OSError, ValueError) as exc:
            raise StoreError(f"{self.second_source_path.name} 读不出: {exc}") from exc
        if not second_source.valid_state(state):
            raise StoreError(f"{self.second_source_path.name} 结构不对")
        return state

    def save_second_source(self, state: dict, now) -> None:
        _atomic_write_bytes(self.second_source_path, _dump({**state, "updated_at": format_ts(now)}))

    # ── 参数快照 ──────────────────────────────────────────────────────
    def _generation_path(self, generation: int) -> Path:
        return self.params_dir / f"gen-{generation:06d}.json.gz"

    def _read_generation(self, generation: int) -> dict:
        path = self._generation_path(generation)
        try:
            with gzip.open(path, "rb") as handle:
                snapshot = json.loads(handle.read().decode("utf-8"))
        except (OSError, ValueError, EOFError) as exc:
            raise StoreError(f"{path.name} 读不出: {exc}") from exc
        if (
            not isinstance(snapshot, dict)
            or snapshot.get("schema") != SNAPSHOT_SCHEMA
            or snapshot.get("generation") != generation
            or not isinstance(snapshot.get("funds"), dict)
            or not isinstance(snapshot.get("train_cutoff"), str)
            or not isinstance(snapshot.get("digest"), str)
            or not isinstance(snapshot.get("contract_digest"), str)
            or not _is_timestamp(snapshot.get("created_at"))
        ):
            raise StoreError(f"{path.name} 结构不对")
        body = {key: value for key, value in snapshot.items() if key != "digest"}
        if contract.digest(body) != snapshot["digest"]:
            raise StoreError(f"{path.name} 摘要不对")
        return snapshot

    def read_generation(self, generation: int) -> dict:
        """按代次读一份参数快照(按记录重算预测时用);读不出或摘要不对抛 StoreError。"""
        if type(generation) is not int or generation < 1:
            raise StoreError(f"代次不合法: {generation!r}")
        return self._read_generation(generation)

    def current_pointer(self):
        """``current.json`` 的内容(``{generation, digest, created_at}``);没有返回 None,读不出抛 StoreError。"""
        return self._read_current()

    def generations_on_disk(self) -> list[int]:
        """params 目录里实际存在的代次(按文件名)。"""
        if not self.params_dir.is_dir():
            return []
        found = []
        for path in self.params_dir.glob("gen-*.json.gz"):
            digits = path.name[len("gen-"):-len(".json.gz")]
            if digits.isdigit():
                found.append(int(digits))
        return sorted(found)

    def set_aside_generation(self, generation: int) -> str:
        """把一个没发布完的代次文件另存出去(改名,不删),返回新文件名。

        发布的提交点是 current.json 的切换:代次文件已经落盘、指针还没切过去,这份参数就没有发布过。
        """
        source = self._generation_path(generation)
        target = self.params_dir / f"orphan-gen-{generation:06d}-{secrets.token_hex(4)}.json.gz"
        os.replace(source, target)
        fd = os.open(self.params_dir, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        return target.name

    def _read_current(self):
        path = self.params_dir / "current.json"
        try:
            with path.open("r", encoding="utf-8") as handle:
                current = json.load(handle)
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            raise StoreError(f"current.json 读不出: {exc}") from exc
        if (
            not isinstance(current, dict)
            or type(current.get("generation")) is not int or current["generation"] < 1
            or not isinstance(current.get("digest"), str)
        ):
            raise StoreError("current.json 结构不对")
        return current

    def load_snapshot(self):
        """读当前参数快照 → ``(snapshot | None, 说明)``。

        当前这份读不出、损坏或代次不一致时沿用上一份(说明里写明),上一份也不可用才返回 None。
        """
        try:
            current = self._read_current()
        except StoreError as exc:
            return None, f"unreadable:{exc}"
        if current is None:
            return None, "missing"
        generation = current["generation"]
        try:
            snapshot = self._read_generation(generation)
            if snapshot["digest"] != current["digest"]:
                raise StoreError("快照摘要与 current.json 不一致")
            return snapshot, "current"
        except StoreError as first:
            if generation > 1:
                try:
                    return self._read_generation(generation - 1), f"fallback_previous:{first}"
                except StoreError:
                    pass
            return None, f"unreadable:{first}"

    def publish_snapshot(self, body: dict, now, *, contract_digest=None, candidates_digest=None,
                         contract_version=None) -> dict:
        """发布新一代参数快照(调用方须持有 job_lock)。先落代次文件,再原子切换 current.json。

        合同版本与两个摘要缺省取境内实例的合同;海外实例传自己的。
        """
        current = self._read_current()
        generation = 1 if current is None else current["generation"] + 1
        snapshot = {
            "schema": SNAPSHOT_SCHEMA,
            "generation": generation,
            "created_at": format_ts(now),
            "contract_version": contract.CONTRACT_VERSION if contract_version is None else contract_version,
            "contract_digest": contract.contract_digest() if contract_digest is None else contract_digest,
            "candidates_digest": contract.candidates_digest() if candidates_digest is None else candidates_digest,
            **body,
        }
        snapshot["digest"] = contract.digest(snapshot)
        path = self._generation_path(generation)
        if path.exists():
            raise StoreError(f"{path.name} 已存在,拒绝覆盖")
        _atomic_write_bytes(path, gzip.compress(_dump(snapshot), mtime=0))
        _atomic_write_bytes(
            self.params_dir / "current.json",
            _dump({"generation": generation, "digest": snapshot["digest"], "created_at": snapshot["created_at"]}),
        )
        return snapshot

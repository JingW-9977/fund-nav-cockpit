"""只追加的记录层:按月分段的 JSONL,每条带前一条的校验值,另存一份链头。

**提交点是链头**:一次追加先把全部记录写进段文件并刷盘,再原子替换链头,最后原子替换另存的链头。
链头指到哪里,哪里之前的内容才算提交过;链头之后多出来的字节一律是没提交的内容。
新写入采样批次后,两份链头的 ``batch_hash`` 都指向最近一批的记录摘要;旧链头可没有此项。

能发现的:某一条被改、中间被删、已提交的尾部被截断、文件损坏、链头与另存的那份对不上。
发现后拒绝写入,不改动已提交的内容。
发现不了的:有人把整条链、链头和另存的链头三处一起重算。所以另存的链头放在本目录之外,
定时任务每次运行还会把链头打进自己的日志。

``recover`` 只处理两种「上次写入没收尾」的情况,前提都是已提交的部分完整无误、另存的链头是这条链上的一个点:
- 链头之后多出字节或多出段文件(记录写了一部分或全部,链头还没更新):这些内容没有提交过,
  原样另存成 ``orphan-*.bin`` 后从段文件里拿掉。不把它们当成已提交的记录接进来 —— 一次追加可能只落盘了
  前几条,接进来就会把半批记录当成完整的一批;
- 链头已更新、另存的链头还停在前一个点:把另存的那份补到链头。
其它任何不一致都报错,等人处理。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import secrets
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase
from pathlib import Path

GENESIS = "0" * 64
HEAD_SCHEMA = 1
_BEIJING = timezone(timedelta(hours=8))
_TAIL_CHUNK = 1 << 20


class ChainError(RuntimeError):
    """记录层不一致。调用方必须停止写入,不得改动已提交的内容。"""


def _canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")


def record_hash(seq: int, prev: str, ts: str, kind: str, body: dict) -> str:
    return hashlib.sha256(_canonical({"seq": seq, "prev": prev, "ts": ts, "kind": kind, "body": body})).hexdigest()


_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def format_ts(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise ValueError("时间必须带时区")
    return moment.astimezone(timezone.utc).strftime(_TS_FORMAT)


def parse_ts(text) -> datetime:
    """``format_ts`` 的逆运算;不是这个格式的字符串抛 ValueError。"""
    if not isinstance(text, str):
        raise ValueError("时间必须是字符串")
    return datetime.strptime(text, _TS_FORMAT).replace(tzinfo=timezone.utc)


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        _fsync_dir(path.parent)
    finally:
        if tmp.exists():
            tmp.unlink()


def _atomic_write_json(path: Path, payload: dict) -> None:
    _atomic_write_bytes(path, _canonical(payload) + b"\n")


def _read_json(path: Path):
    try:
        with path.open("rb") as handle:
            value = json.loads(handle.read().decode("utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ChainError(f"{path.name} 读不出: {exc}") from exc
    if not isinstance(value, dict):
        raise ChainError(f"{path.name} 不是对象")
    return value


def _valid_head(value, label: str) -> dict:
    if (
        not isinstance(value, dict)
        or value.get("schema") != HEAD_SCHEMA
        or type(value.get("seq")) is not int or value["seq"] < 1
        or not isinstance(value.get("hash"), str) or len(value["hash"]) != 64
        or not isinstance(value.get("ts"), str)
        or not isinstance(value.get("segment"), str)
        or type(value.get("offset")) is not int or value["offset"] < 1
    ):
        raise ChainError(f"{label} 结构不对")
    return value


def _parse_row(raw: bytes, name: str) -> dict:
    try:
        row = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise ChainError(f"{name} 有一行不是 JSON") from exc
    if (
        not isinstance(row, dict)
        or type(row.get("seq")) is not int
        or not isinstance(row.get("prev"), str)
        or not isinstance(row.get("ts"), str)
        or not isinstance(row.get("kind"), str)
        or not isinstance(row.get("body"), dict)
        or not isinstance(row.get("hash"), str)
    ):
        raise ChainError(f"{name} 有一行结构不对")
    return row


class ChainLog:
    def __init__(self, directory, *, mirror, name: str = "ledger"):
        self.directory = Path(directory)
        self.mirror = Path(mirror)
        self.name = name
        self.head_path = self.directory / "head.json"
        self.lock_path = self.directory / ".lock"
        if self.mirror.resolve().parent == self.directory.resolve():
            raise ValueError("另存的链头必须放在记录目录之外")

    # ── 路径与锁 ──────────────────────────────────────────────────────
    def _segment_name(self, moment: datetime) -> str:
        return f"{self.name}-{moment.astimezone(_BEIJING):%Y%m}.jsonl"

    def segments(self) -> list[Path]:
        try:
            names = os.listdir(self.directory)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise ChainError(f"记录目录列不出来: {exc}") from exc
        pattern = f"{self.name}-" + "[0-9]" * 6 + ".jsonl"
        return sorted(self.directory / name for name in names if fnmatchcase(name, pattern))

    def orphans(self) -> list[Path]:
        if not self.directory.is_dir():
            return []
        return sorted(self.directory.glob("orphan-*.bin"))

    @contextmanager
    def _locked(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    # ── 读 ────────────────────────────────────────────────────────────
    def assert_empty(self) -> None:
        """没有链头时确认确实还没有记录:有段文件或另存的链头就报错(``verify`` 的同一条规则)。

        给只读方区分「还没有记录」与「链头不见了」用。列目录、读另存的链头出错照常报错,不当成没有。
        """
        if self.segments() or self.read_mirror() is not None:
            raise ChainError("有记录文件或另存的链头,但没有链头")

    def read_head(self):
        value = _read_json(self.head_path)
        return None if value is None else _valid_head(value, "链头")

    def read_mirror(self):
        value = _read_json(self.mirror)
        return None if value is None else _valid_head(value, "另存的链头")

    def _committed(self, head: dict):
        """按顺序读出链头以内的记录并逐条核对;读到头时必须正好停在链头上。

        链头之后多出来的字节和段文件不读(那是没提交的内容);已提交的部分短了、断了、改了都报错。
        """
        seq, prev, last_ts = 0, GENESIS, ""
        batch_hash = None
        for path in self.segments():
            if path.name > head["segment"]:
                break
            limit = head["offset"] if path.name == head["segment"] else None
            with path.open("rb") as handle:
                data = handle.read() if limit is None else handle.read(limit)
            if limit is not None and len(data) < limit:
                raise ChainError(f"{path.name} 比链头记的短(已提交的尾部被截断)")
            if data and not data.endswith(b"\n"):
                raise ChainError(f"{path.name} 已提交的部分末尾不是完整的一行")
            for raw in data.split(b"\n"):
                if not raw:
                    continue
                row = _parse_row(raw, path.name)
                if row["seq"] != seq + 1 or row["prev"] != prev:
                    raise ChainError(f"{path.name} 第 {row['seq']} 条接不上前一条")
                if record_hash(row["seq"], row["prev"], row["ts"], row["kind"], row["body"]) != row["hash"]:
                    raise ChainError(f"{path.name} 第 {row['seq']} 条校验值不对")
                if row["ts"] < last_ts:
                    raise ChainError(f"{path.name} 第 {row['seq']} 条时间倒退")
                seq, prev, last_ts = row["seq"], row["hash"], row["ts"]
                if row["kind"] == "batch":
                    batch_hash = row["hash"]
                yield path, row
        if "batch_hash" in head and head["batch_hash"] != batch_hash:
            raise ChainError("链头的最近采样批次与记录不一致")
        if seq != head["seq"] or prev != head["hash"]:
            raise ChainError("链头与最后一条已提交的记录对不上")

    def iter_records(self, kinds=None):
        """读出链头以内的全部记录(边读边核校验链;读完时核对正好停在链头上)。"""
        head = self.read_head()
        if head is None:
            if self.segments() or self.read_mirror() is not None:
                raise ChainError("有记录文件或另存的链头,但没有链头")
            return
        wanted = None if kinds is None else frozenset(kinds)
        for _, row in self._committed(head):
            if wanted is None or row["kind"] in wanted:
                yield row

    # ── 核对 ──────────────────────────────────────────────────────────
    def _uncommitted(self, head: dict) -> list[str]:
        """链头之后多出来的东西(没有就是空列表)。已提交的段文件比链头短则报错。"""
        path = self.directory / head["segment"]
        if not path.is_file():
            raise ChainError("链头指向的记录文件不见了")
        size = path.stat().st_size
        if size < head["offset"]:
            raise ChainError("记录文件比链头记的短(已提交的尾部被截断)")
        extra = [f"{path.name}+{size - head['offset']}"] if size > head["offset"] else []
        extra += [later.name for later in self.segments() if later.name > head["segment"]]
        return extra

    def verify(self) -> dict:
        """完整核对:校验链、链头、另存的链头三者一致,且没有没提交的尾巴。不一致抛 ChainError。"""
        head = self.read_head()
        mirror = self.read_mirror()
        if head is None:
            if self.segments() or mirror is not None:
                raise ChainError("有记录文件或另存的链头,但没有链头")
            return {"records": 0, "seq": 0, "hash": GENESIS, "segments": 0}
        count = sum(1 for _ in self._committed(head))
        extra = self._uncommitted(head)
        if extra:
            raise ChainError(f"链头之后有没提交的内容: {', '.join(extra)}")
        if mirror is None:
            raise ChainError("另存的链头不见了")
        if mirror != head:
            raise ChainError("另存的链头与链头对不上")
        return {"records": count, "seq": head["seq"], "hash": head["hash"], "segments": len(self.segments())}

    def _tail_row(self, head: dict) -> dict:
        """链头指向的最后一条已提交记录(只读文件尾部,不重算整条链)。"""
        path = self.directory / head["segment"]
        chunk = _TAIL_CHUNK
        with path.open("rb") as handle:
            while True:
                start = max(0, head["offset"] - chunk)
                handle.seek(start)
                data = handle.read(head["offset"] - start)
                if not data.endswith(b"\n"):
                    raise ChainError("链头指向的位置不是一行的末尾")
                cut = data.rfind(b"\n", 0, len(data) - 1)
                if cut != -1 or start == 0:
                    return _parse_row(data[cut + 1:-1], path.name)
                chunk *= 2

    def tail_records(self, max_bytes: int = 4 * _TAIL_CHUNK):
        """从最新一条往前读已提交的记录(只读尾部最多 ``max_bytes`` 字节,不重算整条链)。

        最新一条必须正是链头指到的那一条;往前每一条都核自己的校验值、并且接得上后一条(``seq`` 连续、
        后一条的 ``prev`` 等于它的校验值)。读到窗口开头就停,所以拿到的是「最近的一段」,不保证更早的内容完好。
        给只需要最近一批的只读方用(主服务取最近一批冻结预测);完整核对仍是 ``iter_records`` / ``verify``。
        不拿写锁:链头是原子替换的,读到哪一版链头就只读它之前的内容。
        窗口没用完、段文件却读完了,而最早读到的还不是第一条记录:更早的段文件没列出来(目录一时列不全或
        文件缺失),报错——悄悄读完会让调用方把「没读全」当成「就这么多」。没有链头而有段文件或另存的链头
        同样报错(``assert_empty``)。所以不报错而一条都没给只有两种情形:确实还没有记录,或者窗口比最新一条
        记录还短。
        """
        head = self.read_head()
        if head is None:
            self.assert_empty()
            return
        expect_seq, expect_hash, budget = head["seq"], head["hash"], max(1, int(max_bytes))
        for path in reversed([item for item in self.segments() if item.name <= head["segment"]]):
            limit = head["offset"] if path.name == head["segment"] else path.stat().st_size
            start = max(0, limit - budget)
            probe = max(0, start - 1)                   # 多读前一个字节,看窗口是不是正好从一行的开头起
            with path.open("rb") as handle:
                handle.seek(probe)
                data = handle.read(limit - probe)
            if len(data) < limit - probe:
                raise ChainError(f"{path.name} 比链头记的短(已提交的尾部被截断)")
            if data and not data.endswith(b"\n"):
                raise ChainError(f"{path.name} 已提交的部分末尾不是完整的一行")
            lines = data.split(b"\n")
            if start > 0:
                # 第一段要么是前一行的尾巴(窗口切在一行中间),要么是空串(窗口正好从行首起):都不要
                lines = lines[1:]
            for raw in reversed(lines):
                if not raw:
                    continue
                row = _parse_row(raw, path.name)
                if (
                    row["seq"] != expect_seq or row["hash"] != expect_hash
                    or record_hash(row["seq"], row["prev"], row["ts"], row["kind"], row["body"]) != row["hash"]
                ):
                    raise ChainError(f"{path.name} 第 {row['seq']} 条接不上后一条或校验值不对")
                expect_seq, expect_hash = row["seq"] - 1, row["prev"]
                yield row
            budget -= limit - start
            if start > 0 or budget <= 0:
                return
        if expect_seq != 0:
            raise ChainError(f"第 {expect_seq} 条及更早的记录没读到(段文件没列全或缺失)")

    def _quick_check(self):
        """写入前的快速检查:链头、文件长度、最后一条记录、另存的链头。不重算整条链。"""
        head = self.read_head()
        mirror = self.read_mirror()
        if head is None:
            if self.segments() or mirror is not None:
                raise ChainError("有记录文件或另存的链头,但没有链头")
            return None
        extra = self._uncommitted(head)
        if extra:
            raise ChainError(f"链头之后有没提交的内容(上次写入没收尾): {', '.join(extra)}")
        row = self._tail_row(head)
        if (
            row["seq"] != head["seq"] or row["hash"] != head["hash"]
            or record_hash(row["seq"], row["prev"], row["ts"], row["kind"], row["body"]) != row["hash"]
        ):
            raise ChainError("链头与最后一条已提交的记录对不上")
        if mirror != head:
            raise ChainError("另存的链头与链头对不上")
        return head

    # ── 写 ────────────────────────────────────────────────────────────
    def append(self, entries, *, now: datetime) -> list[dict]:
        """追加若干条 ``(kind, body)``,返回带序号与校验值的记录。

        链头更新成功才算提交;中途崩溃留下的内容由 ``recover`` 另存拿掉,不会被当成已提交的记录。
        调用方应当在一批写入之前先做一次完整核对(``verify``),这里只做快速检查。
        """
        entries = list(entries)
        if not entries:
            return []
        ts = format_ts(now)
        with self._locked():
            head = self._quick_check()
            segment = self._segment_name(now)
            if head is None:
                seq, prev = 0, GENESIS
            else:
                if ts < head["ts"] or segment < head["segment"]:
                    raise ChainError("时间倒退,拒绝写入")
                seq, prev = head["seq"], head["hash"]
            # 新批次的摘要与链头一起原子提交。旧链头没有这个可选字段,直到下一批采样才补上。
            batch_hash = head.get("batch_hash") if head is not None else None
            rows, payload = [], bytearray()
            for kind, body in entries:
                if not isinstance(kind, str) or not kind or not isinstance(body, dict):
                    raise ValueError("记录必须是 (kind, body)")
                seq += 1
                row = {"seq": seq, "prev": prev, "ts": ts, "kind": kind, "body": body}
                row["hash"] = record_hash(seq, prev, ts, kind, body)
                prev = row["hash"]
                if kind == "batch":
                    batch_hash = prev
                rows.append(row)
                payload += _canonical(row) + b"\n"
            path = self.directory / segment
            with path.open("ab") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
                offset = handle.tell()
            _fsync_dir(self.directory)
            new_head = {"schema": HEAD_SCHEMA, "seq": seq, "hash": prev, "ts": ts,
                        "segment": segment, "offset": offset}
            if batch_hash is not None:
                new_head["batch_hash"] = batch_hash
            _atomic_write_json(self.head_path, new_head)
            _atomic_write_json(self.mirror, new_head)
            return rows

    def _orphan_path(self, source: str) -> Path:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        return self.directory / f"orphan-{stamp}-{secrets.token_hex(3)}-{source}.bin"

    def recover(self) -> dict:
        """上次写入没收尾时收拾现场(见模块说明)。已提交的内容有任何不一致都报错,不动文件。"""
        with self._locked():
            head = self.read_head()
            mirror = self.read_mirror()
            if head is None:
                if self.segments() or mirror is not None:
                    raise ChainError("没有链头,无法自动恢复")
                return {"action": "empty", "orphans": [], "seq": 0, "hash": GENESIS}
            if mirror is None:
                raise ChainError("另存的链头不见了,无法自动恢复")
            anchored = False
            for _, row in self._committed(head):
                if row["seq"] == mirror["seq"]:
                    anchored = row["hash"] == mirror["hash"]
            if not anchored:
                raise ChainError("另存的链头不在这条链上,无法自动恢复")
            orphans = []
            path = self.directory / head["segment"]
            size = path.stat().st_size
            if size > head["offset"]:
                with path.open("rb") as handle:
                    handle.seek(head["offset"])
                    tail = handle.read()
                target = self._orphan_path(path.name)
                _atomic_write_bytes(target, tail)
                with path.open("r+b") as handle:
                    handle.truncate(head["offset"])
                    handle.flush()
                    os.fsync(handle.fileno())
                _fsync_dir(self.directory)
                orphans.append(target.name)
            for later in self.segments():
                if later.name > head["segment"]:
                    target = self._orphan_path(later.name)
                    os.replace(later, target)
                    _fsync_dir(self.directory)
                    orphans.append(target.name)
            mirror_behind = mirror != head
            if mirror_behind:
                _atomic_write_json(self.mirror, head)
            action = "discarded_uncommitted" if orphans else ("mirror_updated" if mirror_behind else "consistent")
            return {"action": action, "orphans": orphans, "seq": head["seq"], "hash": head["hash"]}

    def ensure_consistent(self) -> dict:
        """写入前调用:一致就返回链头摘要;不一致先按 ``recover`` 收拾,收拾不了抛 ChainError。

        ``recovered`` 为真表示这次收拾过现场,``orphans`` 是另存出去的没提交内容,调用方应当报出来。
        """
        recovered, orphans = False, []
        try:
            with self._locked():
                head = self._quick_check()
        except ChainError:
            orphans = self.recover()["orphans"]
            recovered = True
            with self._locked():
                head = self._quick_check()
        if head is None:
            return {"seq": 0, "hash": GENESIS, "recovered": recovered, "orphans": orphans}
        return {"seq": head["seq"], "hash": head["hash"], "recovered": recovered, "orphans": orphans}

"""首页金额依据的进程内事实记忆(v1.12.53):完整文件身份 → 其中金额事实的落盘口径文本。

`web.dashboard_identity.money_basis` 只哈希官净 `actual`、`buy_ljjz_map` / `buy_ljjz_info` / `div_events` 与入账 `booked`,
承载它们的缓存分片与 user_cache 却在盘中每轮被估值槽、汇率留痕、盘中快照重写(prod 2026-10-26:分片约每秒
10 次版本前进，user_cache 每 10~20 s 整文件替换),按整组文件身份记忆的摘要几乎每次失效、按全部基金重读正文。

这里按完整文件身份记下金额事实：同进程写入方在持有该文件写锁时、确认落盘改变了文件身份后登记;读取方
稳定读到的也记一份。读取方当前身份与记录一致即复用文本，不再读正文；不一致一律回到读正文。只存不可变
文本(`persisted_form` 落盘口径),不共享解析后的对象。身份相同即内容相同的假设与现有缓存记忆同一把尺。

`FC_MONEY_BASIS_FACT_MEMO=0` 关闭登记与复用：每次身份变化都读正文，读取次数与收敛判据同 v1.12.52。
"""
import os
from collections import OrderedDict
from pathlib import Path
from threading import RLock

from core.money import persisted_form

USER_MONEY_FIELDS = ("buy_ljjz_map", "buy_ljjz_info", "div_events")
ENTRY_LIMIT = 8192
FILE_LIMIT = 64
# user_cache / 入账日志文本可达百 KB~MB 级(本机副本:入账日志 1.27 MB),条数之外再限总字符数。按字符计:
# 含非 Latin-1 字符的文本在 CPython 中每字符占 2~4 字节;`web.dashboard_identity._DIGEST_MEMO`(32 项)另持有
# 同批文本引用(通常与这里是同一对象),实际内存上界须合并估算。
FILE_MAX_CHARS = 32 * 1024 * 1024
_guard = RLock()
_entries = OrderedDict()   # (缓存文件, 代码) -> (分片身份, actual 文本)
_files = OrderedDict()     # (类别, 解析后路径, 附加键) -> (文件身份, 文本)
_file_chars = 0
# 进程隔离(web/services/build_jobs.py):builder 子进程把本进程的登记单向转发给主进程，主进程经
# apply_forwarded 写入自己的表。身份核对规则不变，转发晚到或丢失只会造成未命中、回到读正文。
_FORWARD = None


def enabled() -> bool:
    return os.environ.get("FC_MONEY_BASIS_FACT_MEMO", "1") != "0"


def file_identity(path):
    """每次 stat 完整文件身份；不在 TTL 内忽略其他进程的原子写入。"""
    try:
        value = Path(path).stat()
    except FileNotFoundError:
        return None
    return (str(Path(path).resolve()), value.st_dev, value.st_ino,
            value.st_mtime_ns, value.st_ctime_ns, value.st_size)


def actual_text(entry) -> str:
    """分片官净块的落盘口径文本；分片缺失或没有 `actual` 都是 "null"。"""
    return persisted_form(entry.get("actual") if isinstance(entry, dict) else None)


def user_money_text(user_map) -> str:
    """user_cache 里只取金额依据字段(`USER_MONEY_FIELDS`)的落盘口径文本；非 dict 的行与缺字段同按缺失。"""
    funds = user_map if isinstance(user_map, dict) else {}
    return persisted_form({
        code: {key: fields[key] for key in USER_MONEY_FIELDS if key in fields}
        for code, fields in funds.items() if isinstance(fields, dict)
    })


def _trim(table, limit):
    while len(table) > limit:
        table.popitem(last=False)


def note_entry(cache_file, code, identity, entry) -> None:
    """登记 (分片身份 → actual 文本)。身份为空或文本无法生成时剔除旧记录，不登记。"""
    if not enabled():
        return
    try:
        text = actual_text(entry) if identity is not None and identity[0] is not None else None
    except (TypeError, ValueError):
        text = None
    _put_entry(str(cache_file), str(code), identity, text)
    _forward(("entry", str(cache_file), str(code), identity, text))


def _put_entry(cache_file, code, identity, text) -> None:
    key = (cache_file, code)
    with _guard:
        if text is None:
            _entries.pop(key, None)
            return
        _entries[key] = (identity, text)
        _entries.move_to_end(key)
        _trim(_entries, ENTRY_LIMIT)


def entry_text(cache_file, code, identity):
    """身份与记录一致才返回文本，否则 None(调用方读正文)。"""
    if not enabled() or identity is None:
        return None
    key = (str(cache_file), str(code))
    with _guard:
        hit = _entries.get(key)
        if hit is None or hit[0] != identity:
            return None
        _entries.move_to_end(key)
        return hit[1]


def _file_key(kind, path, extra):
    return kind, str(Path(path).resolve()), extra


def _drop_file(key) -> None:
    global _file_chars
    old = _files.pop(key, None)
    if old is not None:
        _file_chars -= len(old[1])


def note_file(kind, path, identity, text, *, extra=None) -> None:
    """登记整文件事实文本；条数与总字符数双上限按最近使用淘汰，超上限的单份文本不登记。"""
    if not enabled():
        return
    key = _file_key(kind, path, extra)
    _put_file(key, identity, text)
    _forward(("file", *key, identity, text))


def _put_file(key, identity, text) -> None:
    global _file_chars
    with _guard:
        _drop_file(key)
        if identity is None or text is None or len(text) > FILE_MAX_CHARS:
            return
        while _files and (len(_files) >= FILE_LIMIT or _file_chars + len(text) > FILE_MAX_CHARS):
            _old_key, old = _files.popitem(last=False)
            _file_chars -= len(old[1])
        _files[key] = (identity, text)
        _file_chars += len(text)


def file_text(kind, path, identity, *, extra=None):
    if not enabled() or identity is None:
        return None
    key = _file_key(kind, path, extra)
    with _guard:
        hit = _files.get(key)
        if hit is None or hit[0] != identity:
            return None
        _files.move_to_end(key)
        return hit[1]


def _forward(record) -> None:
    hook = _FORWARD
    if hook is None:
        return
    try:
        hook(record)
    except Exception:  # noqa: BLE001 — 转发失败只让主进程少一条记录
        pass


def apply_forwarded(record) -> None:
    """主进程应用 builder 转发的登记(`("entry", 缓存文件, 代码, 身份, 文本)` 或
    `("file", 类别, 解析后路径, 附加键, 身份, 文本)`)。"""
    if not enabled() or not isinstance(record, tuple) or not record:
        return
    if record[0] == "entry" and len(record) == 5:
        _put_entry(record[1], record[2], record[3], record[4])
    elif record[0] == "file" and len(record) == 6:
        _put_file((record[1], record[2], record[3]), record[4], record[5])


def note_user_cache_written(path, before, funds_map) -> None:
    """user_cache 落盘后(调用方仍持有该用户写锁)登记；身份未变说明本次没有替换文件，不登记。"""
    if not enabled():
        return
    after = file_identity(path)
    if after is None or after == before or not isinstance(funds_map, dict):
        note_file("user_cache", path, None, None)
        return
    try:
        text = user_money_text(funds_map)
    except (TypeError, ValueError):
        text = None
    note_file("user_cache", path, after if text is not None else None, text)


def clear() -> None:
    global _file_chars
    with _guard:
        _entries.clear()
        _files.clear()
        _file_chars = 0


def _after_fork():
    """子进程重新建锁并丢弃继承的记录，避免继承其他线程持有的锁。"""
    global _guard, _file_chars
    _guard = RLock()
    _entries.clear()
    _files.clear()
    _file_chars = 0


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)

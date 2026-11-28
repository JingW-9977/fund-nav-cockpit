"""写请求去重(v1.14.3):买入 / 卖出带稳定标识(`Idempotency-Key`)时,同一笔提交重试不重复记账。

浏览器超时、断网或网关 / 服务端 5xx 时,服务端可能已经把这笔写进 funds.json,客户端却没收到回应;按提示
重提会再记一笔。客户端每次打开买卖弹窗生成一个标识,重试沿用;服务端在该用户资金锁内按下面的顺序处理:

    replayed()  查记录
    校验并在内存里改持仓(4xx 在这里抛出,不留记录)
    claim()     登记「进行中」+ 写前 funds.json 摘要
    funds.json 落盘
    finish()    改记「已完成」+ 原结果摘要

- 已完成、内容相同:不再写,返回原结果摘要(调用方按当前持仓重新投影整行,并核对那笔还在)。
- 已完成、内容不同:409。上一次已经记账,这次改过的内容不提交。
- 进行中(上次在 claim 与 finish 之间中断:进程被杀 / funds.json 落盘抛异常 / finish 落盘失败):funds.json
  摘要与登记时相同 = 上次没写进去,按新请求处理;不同 = 无法确认是不是这笔写的,409,不替用户猜。
- 已清掉(过期、被挤出,或 funds.json 被上传恢复整体替换):只留标识本身;同一标识再来 409,不当作新的一笔。
- 查不到记录:照常写入。例外 —— 客户端标明这个标识此前已经发过、结果未知(`Idempotency-Retry: 1`),而记录文件
  此刻读不出、或 `TTL_DAYS` 天内因读不出重建过(`lost_at`):那次有没有写进去已经无从核对,409,不当作新的一笔。

记录放 `data/users/<username>/.fc_write_requests.json`(0600):运行元数据,不进备份 zip,不影响资金数据。文件读不出
(内容损坏 / 结构不对)时整表作废、下一次登记时重建(原文件先另存为 `.fc_write_requests.unreadable`,只留最近一份;
另存不成就不重建,这笔不写),首次提交照常写入,带 `Idempotency-Retry` 的重试在保留期内一律 409 —— 记录丢了以后,服务端只能靠这个标记分出
「重提」和「新的一笔」,同一标识不带标记再来会被当作新的一笔。文件被整个删掉则无从察觉,旧标识失去保护。
完整记录只保留 `TTL_DAYS` 天内最近 `MAX_ENTRIES` 条,清掉的标识另留最近 `FORGOTTEN_MAX` 个。不带标识的请求
(旧客户端 / 脚本)完全不经过本模块。所有读写须持有该用户资金锁。
"""
import hashlib
import json
import logging
import os
import re
import secrets
from datetime import datetime, timedelta
from decimal import Decimal
from typing import NamedTuple

from fastapi import HTTPException

from core import config
from core.timeutil import now_bjt
from core.user_store import require_store

logger = logging.getLogger(__name__)

HEADER = "Idempotency-Key"
# 客户端在「这个标识此前已经发出过、结果未知」时带 `Idempotency-Retry: 1`(同一弹窗内再点、刷新或重开后原样重提)。
RETRY_HEADER = "Idempotency-Retry"
KEY_RE = re.compile(r"[A-Za-z0-9_-]{16,64}")
SCHEMA_VERSION = 1
MAX_ENTRIES = 200
TTL_DAYS = 7
FORGOTTEN_MAX = 2000
STATE_PENDING = "pending"
STATE_DONE = "done"

# 三种「上次那笔去核对流水」的 409 都以「上一次提交」开头:前端据此不再沿用这个标识(components/tradeSubmit.ts)。
DETAIL_INVALID_KEY = "请求标识格式不正确"
DETAIL_CONTENT_CHANGED = "上一次提交已经记账，这次内容不同、没有再提交；请关闭弹窗，刷新后核对流水"
DETAIL_UNCERTAIN = "上一次提交的结果无法确认；请关闭弹窗，刷新后核对流水，确认没有记账再重新提交"
DETAIL_FORGOTTEN = "上一次提交的记录已经清掉，无法核对是否已记账；请关闭弹窗，刷新后核对流水，确认没有记账再重新提交"
MESSAGE_REPLAYED = "这笔此前已记录，未重复记账"


def normalize_key(key):
    """None = 不带标识(不去重);其余必须是 16～64 位字母 / 数字 / `_` / `-`,否则 400。"""
    if key is None:
        return None
    if not isinstance(key, str) or KEY_RE.fullmatch(key) is None:
        raise HTTPException(status_code=400, detail=DETAIL_INVALID_KEY)
    return key


def fingerprint(action: str, code: str, payload) -> str:
    """这笔提交的内容摘要:动作 + 基金代码 + 请求体(去掉未填字段)。同一标识换了内容即视为另一笔。"""
    body = payload.model_dump(mode="json", exclude_none=True)
    raw = json.dumps([action, code, body], ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _funds_digest(store) -> str:
    try:
        return hashlib.sha256(store.funds_file.read_bytes()).hexdigest()
    except FileNotFoundError:
        return ""


class _Ledger(NamedTuple):
    entries: dict            # {标识: 记录}
    forgotten: list          # 已清掉的标识,旧在前
    lost_at: str | None      # 记录读不出、整表重建的时刻(ISO);没丢过为 None
    unreadable: bool         # 文件在,但此刻读不出 / 结构不对


def _read(store) -> _Ledger:
    """读记录文件。不存在 = 空表;存在却读不出(损坏 / 不是 UTF-8 / 结构不对,哪怕只有一条记录不是对象)= 整表作废,
    由下一次登记重建并记下 `lost_at`。"""
    try:
        raw_bytes = store.write_requests_file.read_bytes()
    except FileNotFoundError:
        return _Ledger({}, [], None, False)
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except ValueError:      # JSONDecodeError / UnicodeDecodeError
        logger.warning("写请求去重记录读不出,整表作废", exc_info=True)
        return _Ledger({}, [], None, True)
    requests = raw.get("requests") if isinstance(raw, dict) else None
    forgotten = raw.get("forgotten", []) if isinstance(raw, dict) else None
    intact = (isinstance(requests, dict)
              and all(isinstance(key, str) and isinstance(value, dict) for key, value in requests.items())
              and isinstance(forgotten, list) and all(isinstance(key, str) for key in forgotten))
    if not intact:
        logger.warning("写请求去重记录结构不对,整表作废")
        return _Ledger({}, [], None, True)
    if "lost_at" in raw and _lost_time(raw["lost_at"], now_bjt()) is None:
        # `lost_at` 这个键在、值却读不出(null / 不是字符串 / 不是带时区的时刻 / 比现在晚一天以上):本模块只在丢过
        # 记录时才写这个键,而且写的一定是时刻 —— 不能当作「没丢过」放行重试,按整表读不出处理
        logger.warning("写请求去重记录的 lost_at 读不出,整表作废")
        return _Ledger({}, [], None, True)
    return _Ledger(dict(requests), list(forgotten), raw.get("lost_at"), False)


def _lost_time(lost_at, now: datetime):
    """`lost_at` → 带时区的时刻;不是字符串 / 解析不出 / 不带时区 / 比现在晚一天以上 → None。"""
    if not isinstance(lost_at, str):
        return None
    try:
        at = datetime.fromisoformat(lost_at)
    except ValueError:
        return None
    if at.tzinfo is None or at - now > timedelta(days=1):
        return None
    return at


def _lost_recently(lost_at, now: datetime) -> bool:
    """记录在 TTL_DAYS 天内丢过:客户端最多把一个标识记这么久,过了这段时间不会再有丢失之前发出的标识回来。"""
    at = _lost_time(lost_at, now) if lost_at is not None else None
    return at is not None and now - at < timedelta(days=TTL_DAYS)


def _carried_lost_at(ledger: _Ledger, now: datetime):
    """写回时要带上的 `lost_at`:此刻读不出 → 现在;此前丢过且还在保留期内 → 原值;否则不带。"""
    if ledger.unreadable:
        return now.isoformat(timespec="seconds")
    return ledger.lost_at if _lost_recently(ledger.lost_at, now) else None


def _save(store, entries: dict, forgotten: list, lost_at=None) -> None:
    store.ensure_dirs()
    payload = {"_schema_version": SCHEMA_VERSION, "requests": entries, "forgotten": _capped(forgotten)}
    if lost_at:
        payload["lost_at"] = lost_at
    config.save_json_file(store.write_requests_file, payload, mode=0o600)


def _keep_unreadable_copy(store) -> None:
    """记录文件读不出、即将被重建覆盖:先把原文件另存为 `.fc_write_requests.unreadable`(0600,只留最近一份),
    事后还能核对损坏之前登记过什么。先另存、后重建 —— 中途中断时原文件还在,对重试的拦截不丢。
    另存不成即抛出(OSError):调用方不重建,读不出的原文件原样留着 —— 它是损坏之前那些登记的唯一一份。
    「另存成了」包括这份副本的内容已经确认落盘:同步落盘(fsync)报错同样算不成。全库的原子写对这个错误是放行的
    (写的是新内容,盘上还有旧文件兜着),这里不能照搬 —— 副本没确认落盘就重建,原件被盖掉之后只剩一份靠不住的。"""
    target = store.write_requests_unreadable_file
    temp = target.with_name(f"{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        raw = store.write_requests_file.read_bytes()
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def _write_back(store, ledger: _Ledger, entries: dict, forgotten: list, now: datetime) -> None:
    """把记录写回文件。读进来的那份读不出(这次写回就是重建)时先另存原件;另存不成即抛出、不重建:
    `claim` 因此不写这笔(与登记落盘失败同样处理),`forget_all` / `finish` 只记日志,原文件都原样留着。"""
    if ledger.unreadable:
        _keep_unreadable_copy(store)
    _save(store, entries, forgotten, _carried_lost_at(ledger, now))


def _capped(forgotten: list) -> list:
    """去重后只留最近 FORGOTTEN_MAX 个已清掉的标识(旧在前)。"""
    return list(dict.fromkeys(forgotten))[-FORGOTTEN_MAX:]


def _entry_time(entry):
    try:
        return datetime.fromisoformat(entry.get("at"))
    except (TypeError, ValueError):
        return None


def _pruned(entries: dict, now: datetime, keep: str) -> tuple[dict, list]:
    """→ (留下的记录, 清掉的标识)。去掉过期与读不出时间的记录,再只留最近 MAX_ENTRIES 条;`keep` 这条恒保留。"""
    cutoff = now - timedelta(days=TTL_DAYS)
    dated = []
    for key, entry in entries.items():
        at = _entry_time(entry)
        if key == keep:
            dated.append((now, key))
        elif at is not None and at.tzinfo is not None and at >= cutoff:
            dated.append((at, key))
    dated.sort(key=lambda pair: pair[0], reverse=True)
    kept = {key: entries[key] for _at, key in dated[:MAX_ENTRIES]}
    return kept, [key for key in entries if key not in kept]


def forget_all(store) -> None:
    """funds.json 被整体替换(上传备份恢复)之后调用:现有记录指向的写入未必还在,全部改记为「已清掉」——
    同一标识再来得到 409,既不当作已记录、也不当作新的一笔。须持有资金锁;失败只记日志(恢复已经完成)。"""
    try:
        store = require_store(store)
        ledger = _read(store)
        if ledger.entries or ledger.unreadable:
            _write_back(store, ledger, {}, [*ledger.forgotten, *ledger.entries], now_bjt())
    except Exception:  # noqa: BLE001 — 恢复已落盘,这里失败不能让恢复变成失败
        logger.warning("写请求去重记录作废失败", exc_info=True)


def restore_result(result: dict) -> dict:
    """把落盘的结果摘要还原成响应字段:金额类字段落盘时是定点字符串,还原成 Decimal 后与首次响应同一编码。"""
    out = dict(result)
    pnl = out.get("pnl")
    if isinstance(pnl, str):
        try:
            out["pnl"] = Decimal(pnl)
        except ArithmeticError:
            out["pnl"] = None
    return out


class WriteRequest:
    """一笔带标识的写请求。`key` 为 None 时三个方法都是空操作。除构造外都须在该用户资金锁内调用。"""

    def __init__(self, store, key, *, action: str, code: str, payload, retry: bool = False):
        self.key = normalize_key(key)
        self._action = action
        self._code = code
        self._retry = bool(retry)      # 客户端标明这个标识此前已经发过、结果未知
        self._store = require_store(store) if self.key is not None else None
        self._fingerprint = fingerprint(action, code, payload) if self.key is not None else None

    def replayed(self):
        """已完成且内容相同 → 原结果摘要(dict);可以照常写入 → None;其余 409。"""
        if self.key is None:
            return None
        ledger = _read(self._store)
        entry = ledger.entries.get(self.key)
        if entry is None:
            if self.key in ledger.forgotten:
                raise HTTPException(status_code=409, detail=DETAIL_FORGOTTEN)
            if self._retry and (ledger.unreadable or _lost_recently(ledger.lost_at, now_bjt())):
                # 这个标识此前发过,而记录丢了:那次有没有写进去无从核对,不当作新的一笔
                raise HTTPException(status_code=409, detail=DETAIL_UNCERTAIN)
            return None
        if entry.get("state") == STATE_DONE:
            if entry.get("fp") != self._fingerprint:
                raise HTTPException(status_code=409, detail=DETAIL_CONTENT_CHANGED)
            result = entry.get("result")
            return restore_result(result) if isinstance(result, dict) else {}
        if entry.get("funds_before") == _funds_digest(self._store):
            return None     # 上次登记后 funds.json 没变:那次没写进去
        raise HTTPException(status_code=409, detail=DETAIL_UNCERTAIN)

    def claim(self) -> None:
        """funds.json 落盘之前登记「进行中」。登记失败即抛出:记不下来就不写这笔。"""
        if self.key is None:
            return
        now = now_bjt()
        ledger = _read(self._store)
        entries, forgotten = ledger.entries, ledger.forgotten
        entries[self.key] = {
            "fp": self._fingerprint, "state": STATE_PENDING, "at": now.isoformat(timespec="seconds"),
            "action": self._action, "code": self._code, "funds_before": _funds_digest(self._store),
        }
        kept, dropped = _pruned(entries, now, self.key)
        _write_back(self._store, ledger, kept, [*forgotten, *dropped], now)

    def finish(self, result: dict) -> None:
        """funds.json 落盘之后改记「已完成」。失败只记日志:这笔已经写进去,记录留在「进行中」,
        同一标识重试得到 409(无法确认)而不是重复记账。"""
        if self.key is None:
            return
        try:
            ledger = _read(self._store)
            entries, forgotten = ledger.entries, ledger.forgotten
            entry = entries.get(self.key) or {
                "fp": self._fingerprint, "at": now_bjt().isoformat(timespec="seconds"),
                "action": self._action, "code": self._code,
            }
            entry.pop("funds_before", None)
            entry["state"] = STATE_DONE
            entry["result"] = result
            entries[self.key] = entry
            _write_back(self._store, ledger, entries, forgotten, now_bjt())
        except Exception:  # noqa: BLE001 — 资金写入已落盘,收尾失败不能让这次请求变成失败
            logger.warning("写请求去重记录收尾失败,同一标识重试将按无法确认处理", exc_info=True)

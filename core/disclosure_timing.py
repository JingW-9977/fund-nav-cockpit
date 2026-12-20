"""净值更新档位(当天 / T+1 / T+2):查入账历史与官方数据定档,不从头攒样本。

「档位」= 一只基金的净值在净值日之后第几个交易日入账。三个来源,前者优先
(v1.16.0;定位与回测见 docs/DISCLOSURE_TIMING.md):

1. **入账账本**(``core/nav_confirm_log.py``)里「净值日 → 入账日」的实际记录,保留期内最近若干条;
2. **看一眼**:取到官方最新净值时,若当时没有基金正在公布(稳定时段),最新净值日期落后「上一个已过完的交易日」
   几个交易日就是档位。每只基金只记一次,落盘在 ``data/disclosure_lag.json``;
3. **起步档**:正式基金类型给的初值(境内当天;海外按市场白天 / 夜里收盘;基金中基金不给),前两者都没有时才用。

账本只保留 45 天:账本自己定出来的档位在写入路径上另存一份(``disclosure_lag.json`` 的 ``ledger`` 记录),
长时间停机或暂停跟踪、账本记录过期之后仍以它为准,不退回更早的「看一眼」——哪怕那次看一眼后来被账本纠正过。

只用**今天之前**入账的记录,所以同一天内账本新增事件不改变结论,改档自然从下一天生效。
官净流按「首次具备入账条件的北京日期」归属入账日,跨零点或重启后补写的一笔入账日早于写入当天;
这类事件带 ``written_date``,从写入的次日起才计入(见 ``nav_confirm_log.booking_pairs_from``),上面的结论不变。
本模块只决定「预计今天入账哪个净值日」,不改行情归属的净值日、官净入账、估值样本或任何影子账本。

重启不丢样本:依据全部在盘上(入账账本、``disclosure_lag.json``、正式资料),本模块不靠进程内存记「上次看到什么」;
进程内只有按文件身份失效的只读缓存。多进程写 ``disclosure_lag.json`` 走文件锁,同一只基金先写的看一眼为准。
读盘暂时失败(I/O 错误)与文件内容损坏分开处理:前者不重建、不隔离、不缓存空结果,下一次再读;后者才隔离重建。
"""
from __future__ import annotations

import copy
import json
import logging
import os
import time
import uuid
from collections import Counter, OrderedDict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from pathlib import Path
from threading import RLock

from core import config, trading_calendar
from core.mutual_identity import is_mutual

logger = logging.getLogger(__name__)
CN = timezone(timedelta(hours=8))
SCHEMA = 1
LAGS = (0, 1, 2)
LEDGER_WINDOW = 20          # 入账账本最多看最近这么多条
MIN_FULL = 10               # 满这么多条:九成落在同一档,或最近 5 条全在同一档
MIN_SMALL = 5               # 满这么多条且全部同一档:账本单独定档
MIN_EARLY = 3               # 满这么多条、全部同一档且与已存档位 / 看一眼 / 起步档不同:提前以账本为准(没有别的依据时不单独定档)
RECENT_RUN = 5              # 最近这么多条全在同一档 = 节奏已经换了
# 稳定时段的边界(北京时间,分钟):交易日 13:30 以前没有任何一档在公布,22:30 以后当天档已公布完。
# 取自 2026-11-10～11-16 的首次看到时刻(当天档 18:25～21:47、T+1 档 14:27～20:29、T+2 档 15:44～20:04),两头留了余量。
PUBLISH_FROM = 13 * 60 + 30
STABLE_FROM = 22 * 60 + 30
MAX_GAP_DAYS = 3            # 参照交易日距今超过这么多个自然日(长假)时不看:假期里可能有基金补公布
MAX_FUNDS = 5000            # disclosure_lag.json 的行数上限,超出时丢最早看的
# 海外基金里「白天收盘、当天出净值」的市场(港股、日本、韩国)在名称 / 跟踪指数里的字样;其余海外按夜里收盘。
_DAYTIME_MARKET_TOKENS = ("港", "恒生", "香港", "H股", "日经", "日本", "东证", "韩")
_DOMESTIC_TYPE_HEADS = frozenset({"指数型", "股票型", "混合型", "债券型", "商品"})

_LOCK = RLock()
_STATE_MEMO = {"stamp": None, "data": None}
_OFFICIAL_MEMO = {"stamp": None, "facts": None}
_PROFILE_MEMO = OrderedDict()
# 文件在、这一次却读不出来(I/O 错误)时的文件身份:带着它的结论一律不缓存,下一次重读。
_UNREADABLE = object()


class ProfileSnapshotChanged(ValueError):
    """只读期间档位依据正常换版,不是文件损坏或业务错误。"""


def _reset_memo() -> None:
    """测试辅助:清进程内只读缓存(相当于换了一个进程)。"""
    with _LOCK:
        _STATE_MEMO.update(stamp=None, data=None)
        _OFFICIAL_MEMO.update(stamp=None, facts=None)
        _PROFILE_MEMO.clear()


# ── 开关与日历 ────────────────────────────────────────────────────────────────

@lru_cache(maxsize=8)
def _warn_invalid_mode(value: str) -> None:
    """配置错误只告警一次,不输出可能含敏感信息的原始配置值。"""
    logger.warning("FC_DISCLOSURE_TIMING 配置无效,已关闭更新档位识别与适配")


def mode() -> str:
    """默认只观察;auto 才改变收益预览,0 完全关闭。"""
    value = os.environ.get("FC_DISCLOSURE_TIMING", "observe")
    if value in {"0", "observe", "auto"}:
        return value
    _warn_invalid_mode(value)
    return "0"


def instant(value) -> datetime:
    """时间戳要求带时区,统一转换北京时间。"""
    if isinstance(value, bool):
        raise ValueError("时间戳非法")
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, CN)
        stamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("时间戳缺少时区")
        return stamp.astimezone(CN)
    except (OverflowError, OSError) as exc:
        raise ValueError("时间戳超出范围") from exc


def _open_day(day: date, mutual: bool) -> bool:
    """互认份额的学习、回溯和预测使用同一共同交易日日历，缺年份不猜。"""
    if not mutual:
        return trading_calendar.is_trading_day(day)
    from core.valuation.regions import is_mutual_dealing_day
    result = is_mutual_dealing_day(day)
    if result is None:
        raise NotImplementedError(day.year)
    return result


def trading_lag(nav_day: str, observed_day: str, *, mutual=False) -> int:
    """交易日间隔:净值日之后到观察日(含)有几个交易日。"""
    start, end = date.fromisoformat(nav_day), date.fromisoformat(observed_day)
    if end < start or (end - start).days > 800:
        raise ValueError("净值日期范围非法")
    return sum(_open_day(start + timedelta(days=i), mutual)
               for i in range(1, (end - start).days + 1))


@lru_cache(maxsize=8)
def warn_calendar_unavailable(year: int) -> None:
    """每年最多告警一次;日历缺年不猜交易日也不刷堆栈。"""
    logger.warning("更新档位所需交易日历未覆盖 %s 年附近,暂停相关日期推算", year)


def next_trading_day(day: date, *, mutual=False) -> date:
    """使用完整交易日历,未覆盖年份拒绝推算。"""
    for offset in range(1, 40):
        candidate = day + timedelta(days=offset)
        if _open_day(candidate, mutual):
            return candidate
    raise ValueError("找不到下一交易日")


def previous_trading_day(day: date, *, mutual=False) -> date:
    """``day`` 之前(不含)最近的交易日;未覆盖年份拒绝推算。"""
    for offset in range(1, 40):
        candidate = day - timedelta(days=offset)
        if _open_day(candidate, mutual):
            return candidate
    raise ValueError("找不到上一交易日")


def target_day(day: date, lag: int, *, mutual=False) -> str | None:
    """更新滞后从北京业务日推算一次,不改行情场次的净值日映射。"""
    if type(lag) is not int or lag not in LAGS:
        return None
    if not _open_day(day, mutual):
        return None
    candidate = day
    while lag:
        candidate -= timedelta(days=1)
        if _open_day(candidate, mutual):
            lag -= 1
    return candidate.isoformat()


# ── 三个来源各自的纯计算 ──────────────────────────────────────────────────────

def snapshot_lag(nav_day: str, at, *, mutual=False) -> dict | None:
    """看一眼:``at`` 时刻官方最新净值日期是 ``nav_day``,能不能当场定档。

    稳定时段(交易日 22:30 以后;交易日 13:30 以前;非交易日)返回
    ``{"lag", "window", "ref_day"}``,其中 ``ref_day`` 是「上一个已过完的交易日」。
    公布时段(交易日 13:30～22:30)只有最新净值日期已经是今天才能定(当天档),其余返回 None。
    落后超过两个交易日、参照日距今太久(长假)、净值日期晚于参照日的,一律返回 None(不猜)。
    日历未覆盖抛 ``NotImplementedError``。
    """
    moment = instant(at)
    today, latest = moment.date(), date.fromisoformat(nav_day)
    if latest > today:
        return None
    minutes = moment.hour * 60 + moment.minute
    if mutual and not _open_day(latest, True):
        return None
    trading = _open_day(today, mutual)
    if trading and PUBLISH_FROM <= minutes < STABLE_FROM:
        if latest == today:
            return {"lag": 0, "window": "same_day", "ref_day": today.isoformat()}
        return None
    if trading and minutes >= STABLE_FROM:
        ref, window = today, "night"
    else:
        ref, window = previous_trading_day(today, mutual=mutual), "morning" if trading else "closed_day"
        if (today - ref).days > MAX_GAP_DAYS:
            return None
    if latest > ref:
        return None
    lag = trading_lag(nav_day, ref.isoformat(), mutual=mutual)
    if lag not in LAGS:
        return None
    return {"lag": lag, "window": window, "ref_day": ref.isoformat()}


def ledger_lags(pairs, *, mutual=False) -> list:
    """入账账本的 ``(净值日, 入账日)`` 序列 → 交易日间隔序列(保持入账先后,最多 ``LEDGER_WINDOW`` 条)。

    非交易日入账的、净值日晚于入账日的、日历没覆盖的不计。
    """
    lags = []
    for nav_day, booked in pairs or ():
        try:
            if nav_day > booked or not _open_day(date.fromisoformat(booked), mutual):
                continue
            if mutual and not _open_day(date.fromisoformat(nav_day), True):
                continue
            lags.append(trading_lag(nav_day, booked, mutual=mutual))
        except (NotImplementedError, TypeError, ValueError):
            continue
    return lags[-LEDGER_WINDOW:]


def official_prior(ftype, names="") -> int | None:
    '起步档:正式基金类型(天天基金 FTYPE)→ 0 / 1。'
    ftype = ftype.strip() if isinstance(ftype, str) else ""
    if not ftype or "FOF" in ftype.upper():
        return None
    head = ftype.partition("-")[0]
    if head == "QDII" or "海外" in ftype:
        names = names if isinstance(names, str) else ""
        return 0 if any(token in names for token in _DAYTIME_MARKET_TOKENS) else 1
    return 0 if head in _DOMESTIC_TYPE_HEADS else None


def resolve(lags, snapshot=None, prior=None, confirmed=None) -> dict:
    """各个来源 → 一只基金的档位。

    - 账本满 ``MIN_FULL`` 条:最近 ``RECENT_RUN`` 条全在同一档 → 那一档(节奏换了也跟着换);否则九成以上在同一档 →
      那一档;都不满足 → 不稳定。
    - 账本 ``MIN_SMALL``～``MIN_FULL`` 条:全部同一档 → 那一档。
    - 其余取一个基准:先看 ``confirmed``(账本以前定出来、另存下来的档位,来源记 ``ledger_saved``),没有再看
      「看一眼」,再没有才看起步档。账本已有 ``MIN_EARLY`` 条、全部同一档且与基准不同 → 以账本为准;
      账本满 ``MIN_SMALL`` 条且有两条以上与基准不同 → 不稳定;否则用基准。
    - 没有任何基准 → 识别中(账本不满 ``MIN_SMALL`` 条不单独定档)。
    """
    lags = [lag for lag in lags or () if type(lag) is int]
    count = len(lags)
    counts = Counter(lags)
    out = {"lag": None, "status": "learning", "source": None, "sample_count": count,
           "counts": {str(key): value for key, value in sorted(counts.items())},
           "effective_date": None, "pending": None}

    def decided(lag, source):
        out.update(lag=lag, status="identified", source=source)
        return out

    def unstable():
        out.update(status="unstable", source="ledger")
        return out

    top = hits = None
    if count:
        top, hits = max(counts.items(), key=lambda item: (item[1], -item[0]))
    if count >= MIN_FULL:
        recent = lags[-RECENT_RUN:]
        if recent[0] in LAGS and all(lag == recent[0] for lag in recent):
            return decided(recent[0], "ledger")
        if top in LAGS and hits * 10 >= count * 9:
            return decided(top, "ledger")
        return unstable()
    uniform = count >= MIN_EARLY and hits == count and top in LAGS
    if uniform and count >= MIN_SMALL:
        return decided(top, "ledger")
    base = source = None
    if isinstance(confirmed, dict) and type(confirmed.get("lag")) is int and confirmed["lag"] in LAGS:
        base, source = confirmed["lag"], "ledger_saved"
    elif isinstance(snapshot, dict) and type(snapshot.get("lag")) is int and snapshot["lag"] in LAGS:
        base, source = snapshot["lag"], "snapshot"
    elif type(prior) is int and prior in LAGS:
        base, source = prior, "official_type"
    if base is None:
        return out
    if uniform and top != base:
        return decided(top, "ledger")
    if count >= MIN_SMALL and sum(1 for lag in lags if lag != base) > 1:
        return unstable()
    return decided(base, source)


# ── 看一眼与正式类型的落盘(data/disclosure_lag.json)──────────────────────────

def state_path() -> Path:
    """按当前 DATA_DIR 动态取(测试改 DATA_DIR 时跟着走)。"""
    return Path(config.DATA_DIR) / "disclosure_lag.json"


def _check_code(code) -> str:
    if not isinstance(code, str) or not code or len(code) > 64:
        raise ValueError("基金代码非法")
    return code


def _stamp(path: Path):
    try:
        info = path.stat()
    except OSError:
        return None
    return (str(path), info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _empty_state() -> dict:
    return {"schema": SCHEMA, "funds": {}}


def _valid_state(data) -> dict:
    """损坏的文件不能被悄悄当成可用依据。"""
    if (not isinstance(data, dict) or data.get("schema") != SCHEMA or isinstance(data.get("schema"), bool)
            or not isinstance(data.get("funds"), dict)):
        raise ValueError("更新档位文件格式错误")
    for code, row in data["funds"].items():
        _check_code(code)
        if not isinstance(row, dict) or not set(row) <= {"snapshot", "official", "ledger"}:
            raise ValueError("更新档位记录格式错误")
        saved = row.get("ledger")
        if saved is not None:
            if (not isinstance(saved, dict) or type(saved.get("lag")) is not int or saved["lag"] not in LAGS
                    or type(saved.get("sample_count")) is not int or saved["sample_count"] < 0
                    or not isinstance(saved.get("confirmed_on"), str)):
                raise ValueError("账本定档记录格式错误")
            if date.fromisoformat(saved["confirmed_on"]).isoformat() != saved["confirmed_on"]:
                raise ValueError("账本定档记录日期格式错误")
        snapshot = row.get("snapshot")
        if snapshot is not None:
            if (not isinstance(snapshot, dict) or type(snapshot.get("lag")) is not int or snapshot["lag"] not in LAGS
                    or not isinstance(snapshot.get("window"), str) or not isinstance(snapshot.get("observed_at"), str)):
                raise ValueError("看一眼记录格式错误")
            date.fromisoformat(snapshot["nav_date"])
            date.fromisoformat(snapshot["ref_day"])
            instant(snapshot["observed_at"])
        official = row.get("official")
        if official is not None:
            if (not isinstance(official, dict) or not isinstance(official.get("ftype"), str)
                    or not isinstance(official.get("names"), str) or not isinstance(official.get("fetched_at"), str)):
                raise ValueError("正式类型记录格式错误")
            instant(official["fetched_at"])
    return data


def _load_state() -> dict:
    return _load_state_stamped()[0]


def _load_state_stamped() -> tuple:
    """只读加载并按文件身份复用,返回 ``(内容, 文件身份)``;绝不写回。

    内容读不懂(损坏)→ 按空处理并记错误,结论跟着这份文件身份缓存(文件不变,结果也不会变)。
    文件在、这一次读不出来(I/O 错误)→ 这一次按空处理,身份给 ``_UNREADABLE``:不进缓存,下一次重读。
    """
    path = state_path()
    stamp = _stamp(path)
    with _LOCK:
        if _STATE_MEMO["data"] is not None and _STATE_MEMO["stamp"] == stamp:
            return _STATE_MEMO["data"], stamp
    if stamp is None:
        data = _empty_state()
    else:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            data = _empty_state()
        except OSError:
            logger.warning("更新档位文件这一次读不出来,本次按没有记录处理,下次重读")
            return _empty_state(), _UNREADABLE
        else:
            try:
                data = _valid_state(json.loads(raw.decode("utf-8")))
            except (TypeError, ValueError, KeyError):
                logger.error("更新档位文件读不懂,本次按没有看一眼记录处理")
                data = _empty_state()
    with _LOCK:
        _STATE_MEMO.update(stamp=stamp, data=data)
    return data, stamp


def _update_state(code: str, key: str, value, *, keep_existing: bool) -> bool:
    """文件锁内读改写一行;内容损坏的文件先留原始字节再重建。返回是否写了盘。

    ``value`` 可以是函数 ``value(盘上现有的这一项, 整份状态) -> 要写的内容 | None``,在文件锁内、按盘上最新内容调用;
    返回 None 就不写。「要不要写、写什么」取决于别的进程可能刚写下的内容时用它 —— 在锁外算好再进来写,
    晚到的旧结论会盖掉较新的记录(文件锁只保证写得完整,不保证新旧次序)。

    文件在、这一次读不出来(I/O 错误)不算损坏:不隔离、不重建、不写,原文件原样留着,下一次再来。
    """
    path = state_path()
    with config.state_file_lock(path):
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            data = _empty_state()
        except OSError:
            logger.warning("更新档位文件这一次读不出来,本次不写,原文件保留")
            return False
        else:
            try:
                data = _valid_state(json.loads(raw.decode("utf-8")))
            except (TypeError, ValueError, KeyError):
                path.rename(path.with_name(path.name + ".invalid-" + uuid.uuid4().hex))
                logger.error("更新档位文件损坏,已隔离并重新记录")
                data = _empty_state()
        row = dict(data["funds"].get(code) or {})
        if callable(value):
            value = value(row.get(key), data)
            if value is None:
                return False
        if row.get(key) is not None and (keep_existing or row[key] == value):
            return False
        row[key] = value
        funds = {**data["funds"], code: row}
        if len(funds) > MAX_FUNDS:
            def age(item):
                snapshot = item[1].get("snapshot") or {}
                official = item[1].get("official") or {}
                saved = item[1].get("ledger") or {}
                return (snapshot.get("observed_at") or official.get("fetched_at")
                        or saved.get("confirmed_on") or "")
            for old, _row in sorted(funds.items(), key=age)[:len(funds) - MAX_FUNDS]:
                if old != code:
                    funds.pop(old)
        config.save_json_file(path, _valid_state({"schema": SCHEMA, "funds": funds}), mode=0o600)
    return True


def _latest_nav_day(rows) -> str | None:
    """净值列表里最新的净值日期;第一行(最新一行)读不懂就整份不用。"""
    days = []
    for index, row in enumerate(rows[:64] if isinstance(rows, list) else ()):
        try:
            if not isinstance(row, dict) or isinstance(row.get("DWJZ"), bool):
                raise ValueError("净值行格式错误")
            nav = Decimal(str(row.get("DWJZ")))
            value = row.get("FSRQ")
            if not nav.is_finite() or nav <= 0 or value != date.fromisoformat(value).isoformat():
                raise ValueError("净值行无效")
        except (TypeError, ValueError, InvalidOperation):
            if index == 0:
                return None
            continue
        days.append(value)
    return max(days) if days else None


def _ledger_verdict(code: str, day: date, state: dict, facts: dict):
    """入账账本在 ``day`` 这天对这只基金的结论 ``(档位, 条数)``;账本没有定出档位返回 None。

    「定出档位」有两种:账本自己就能定档;或者条数还不够、但已经否掉了现有依据(满 ``MIN_EARLY`` 条、全部同一档
    且与它不同)。``state`` / ``facts`` 是现有依据(看一眼、已存档位、起步档)的来源。
    """
    from core import nav_confirm_log
    pairs, _identity = nav_confirm_log.booking_pairs(day.isoformat())
    row = state["funds"].get(code) or {}
    found = resolve(ledger_lags(pairs.get(code), mutual=is_mutual(code)), row.get("snapshot"), _prior_for(code, state, facts),
                    row.get("ledger"))
    if found["status"] == "identified" and found["source"] == "ledger":
        return found["lag"], found["sample_count"]
    return None


def _now() -> datetime:
    """此刻(北京时间)。文件锁内判新旧一律以进锁那一刻为准,不用任务自己带来的时间。"""
    return datetime.now(CN)


def _remember_ledger(code: str) -> bool:
    """把入账账本此刻定出的档位另存一份(档位变了才写盘)。账本记录 45 天后过期,这份结论不跟着过期。

    写什么完全在文件锁内判定,不用任务在锁外算好的结论,也不用任务当初按哪一天算的:
    拿进锁那一刻的日期、盘上当前的账本和依据重新判一遍,账本此刻不定档、或档位与存档相同 → 不写。
    这样一个算完旧结论后挂起很久才回来的任务,写下的也只会是账本「现在」的结论——哪怕期间别的任务
    复核过、因为档位没变而没有留下任何痕迹。盘上存档的日期比此刻还晚(时钟异常)时不动它。
    """
    written = {}

    def decide(saved, state):
        today = _now().date()
        if isinstance(saved, dict) and saved["confirmed_on"] > today.isoformat():
            return None
        verdict = _ledger_verdict(code, today, state, _official_facts()[0])
        if verdict is None or (isinstance(saved, dict) and saved["lag"] == verdict[0]):
            return None
        written.update(lag=verdict[0], sample_count=verdict[1], confirmed_on=today.isoformat())
        return dict(written)

    wrote = _update_state(code, "ledger", decide, keep_existing=False)
    if wrote:
        logger.info("基金 %s 更新档位按入账记录定为 T+%d(%d 条),已存档",
                    code, written["lag"], written["sample_count"])
    return wrote


def observe(code, rows, started, finished=None) -> bool:
    """取到官方净值列表时调用(``core/data.py::get_nav_raw``),档位依据只在这里落盘。

    - 入账账本定出了档位的基金——账本自己就能定档,或者条数还不够、但已经否掉了现有依据(满 ``MIN_EARLY`` 条、
      全部同一档且与它不同):把这个结论另存一份(档位没变不写盘),不看一眼;
    - 其余基金:还没有看一眼记录时,在稳定时段看一眼并落盘;请求开始与结束必须落在同一个判定里
      (跨过时段边界的不记)。
    任何异常都不影响取数。返回是否写了盘。
    """
    try:
        if mode() == "0":
            return False
        _check_code(code)
        latest = _latest_nav_day(rows)
        if latest is None:
            return False
        end = time.time() if finished is None else finished
        moment = instant(end)
        state = _load_state()
        row = state["funds"].get(code) or {}
        # 账本定出了档位(含条数还不够、但已经否掉现有依据的情形):存档——否则这些记录过期之后,
        # 已定的档位会消失,被否掉的那次看一眼会重新生效。这里只是先看一眼要不要进文件锁,
        # 真正写什么由 _remember_ledger 在锁内按进锁那一刻的日期与盘上最新内容重新判定。
        verdict = _ledger_verdict(code, moment.date(), state, _official_facts()[0])
        if verdict is not None:
            saved = row.get("ledger")
            if isinstance(saved, dict) and saved.get("lag") == verdict[0]:
                return False
            return _remember_ledger(code)
        if row.get("snapshot"):
            return False
        verdict = snapshot_lag(latest, end, mutual=is_mutual(code))
        if verdict is None or verdict != snapshot_lag(latest, started, mutual=is_mutual(code)):
            return False
        record = {**verdict, "nav_date": latest, "observed_at": moment.isoformat(timespec="seconds")}
        wrote = _update_state(code, "snapshot", record, keep_existing=True)
        if wrote:
            logger.info("基金 %s 更新档位按官方最新净值日期定为 T+%d(%s)", code, record["lag"], record["window"])
        return wrote
    except NotImplementedError:
        warn_calendar_unavailable(datetime.now(CN).year)
        return False
    except Exception:  # noqa: BLE001 — 旁路失败不能影响官净取数。
        logger.debug("更新档位看一眼失败", exc_info=True)
        return False


def record_official(code, ftype, names="") -> bool:
    """记下刚抓到的正式基金类型(起步档用)。类型为空不记。返回是否写了盘。

    ``fetched_at`` 记的是「最近一次抓到并确认这份内容」的时刻:内容没变也推进它(只在加基金时调用,
    多写一次无妨)。新旧在文件锁内按它判——盘上那条的时刻不早于这一次 → 这一次是晚到的旧资料,放弃。
    只在内容变化时才动时刻的话,一次「内容没变」的新确认不留痕迹,更早抓到的旧资料晚到时就挡不住。
    """
    ftype = ftype.strip() if isinstance(ftype, str) else ""
    if mode() == "0" or not ftype:
        return False
    _check_code(code)
    names = names.strip()[:200] if isinstance(names, str) else ""
    value = {"ftype": ftype[:80], "names": names, "fetched_at": _now().isoformat(timespec="seconds")}

    def decide(saved, _state):
        if isinstance(saved, dict) and instant(saved["fetched_at"]) >= instant(value["fetched_at"]):
            return None
        return value

    return _update_state(code, "official", decide, keep_existing=False)


def adapt_new_fund(code, name, fetcher) -> None:
    """加基金后的后台任务:拉一次官方最新净值(经 ``observe`` 看一眼)和正式基金类型(起步档)。

    共两个请求,请求里只有基金代码;失败只记日志,不影响加基金。关闭(``0``)时什么都不做。
    """
    if mode() == "0":
        return
    try:
        fetcher.get_nav_raw(code, page_size=3)
    except Exception:  # noqa: BLE001
        logger.warning("基金 %s 加入后取官方最新净值失败,更新档位稍后再定", code, exc_info=True)
    try:
        for item in fetcher.search_funds(code, limit=5):
            if isinstance(item, dict) and item.get("code") == code:
                record_official(code, item.get("category"), item.get("name") or name)
                break
    except Exception:  # noqa: BLE001
        logger.warning("基金 %s 加入后取正式基金类型失败,起步档暂缺", code, exc_info=True)


# ── 读:入账账本 + 看一眼 + 正式类型 → 档位 ─────────────────────────────────────

def _official_facts() -> tuple:
    """正式分类资料里的 ``({代码: (基金类型, 名称 + 官方简称 + 跟踪指数)}, 文件身份)``;文件没有或读不懂是空表。

    文件在、这一次读不出来(I/O 错误)→ 空表配 ``_UNREADABLE``,不进缓存。
    """
    path = Path(config.DATA_DIR) / "valuation_profile.json"
    stamp = _stamp(path)
    with _LOCK:
        if _OFFICIAL_MEMO["facts"] is not None and _OFFICIAL_MEMO["stamp"] == stamp:
            return _OFFICIAL_MEMO["facts"], stamp
    facts = {}
    if stamp is not None:
        funds = None
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raw = None
        except OSError:
            logger.warning("正式分类资料这一次读不出来,本次不用起步档,下次重读")
            return {}, _UNREADABLE
        if raw is not None:
            try:
                funds = json.loads(raw.decode("utf-8")).get("funds")
            except (ValueError, AttributeError):
                funds = None
        for code, row in (funds.items() if isinstance(funds, dict) else ()):
            body = row.get("facts") if isinstance(row, dict) else None
            if not isinstance(code, str) or not isinstance(body, dict) or not isinstance(body.get("ftype"), str):
                continue
            names = " ".join(value for value in (row.get("name"), body.get("short_name"), body.get("index_name"))
                             if isinstance(value, str))
            facts[code] = (body["ftype"], names)
    with _LOCK:
        _OFFICIAL_MEMO.update(stamp=stamp, facts=facts)
    return facts, stamp


def _prior_for(code: str, state: dict, facts: dict) -> int | None:
    """起步档:先用加基金时记下的正式类型,没有再用正式分类资料。"""
    if is_mutual(code):
        return None  # 名称与注册地不能确定互认披露节奏
    official = (state["funds"].get(code) or {}).get("official")
    if isinstance(official, dict):
        prior = official_prior(official.get("ftype"), official.get("names"))
        if prior is not None:
            return prior
    known = facts.get(code)
    return official_prior(*known) if known else None


def _profiles_for(codes, day: date) -> dict:
    """按 (日期, 账本身份, 档位文件身份, 正式资料身份) 缓存各基金的结论;三份依据各自与它的身份成对取得。"""
    from core import nav_confirm_log
    pairs, ledger_identity = nav_confirm_log.booking_pairs(day.isoformat())
    state, state_stamp = _load_state_stamped()
    facts, facts_stamp = _official_facts()
    # 账本读不出(身份为 None)、档位文件或正式资料这一次读不出来时不缓存:下一次再读,不把空结论钉住。
    unreadable = ledger_identity is None or state_stamp is _UNREADABLE or facts_stamp is _UNREADABLE
    key = None if unreadable else (day.isoformat(), ledger_identity, state_stamp, facts_stamp)
    table = {}
    if key is not None:
        with _LOCK:
            table = _PROFILE_MEMO.get(key)
            if table is None:
                table = _PROFILE_MEMO[key] = {}
                while len(_PROFILE_MEMO) > 4:
                    _PROFILE_MEMO.popitem(last=False)
            _PROFILE_MEMO.move_to_end(key)
    out = {}
    for code in codes:
        with _LOCK:
            found = table.get(code)
        if found is None:
            _check_code(code)
            row = state["funds"].get(code) or {}
            found = resolve(ledger_lags(pairs.get(code), mutual=is_mutual(code)), row.get("snapshot"), _prior_for(code, state, facts),
                            row.get("ledger"))
            with _LOCK:
                found = table.setdefault(code, found)
        out[code] = found
    return out


_UNAVAILABLE = {"lag": None, "status": "unavailable", "source": None, "sample_count": 0,
                "counts": {}, "effective_date": None, "pending": None}


def read_profiles(codes, day: date) -> dict:
    """各基金当天的档位;读取失败保守为不可用,不影响原有持仓和入账计算。"""
    codes = tuple(codes)
    try:
        found = _profiles_for(codes, day)
        return {code: copy.deepcopy(found[code]) for code in codes}
    except Exception:  # noqa: BLE001 — 旁路读取失败只让预览留缺。
        logger.warning("更新档位资料不可用", exc_info=True)
        return {code: copy.deepcopy(_UNAVAILABLE) for code in codes}


def file_identities(codes) -> tuple:
    """各基金当前档位的身份 ``((代码, (档位, 状态, 来源)), ...)``;页面和基底用同一份裁决档位是否仍有效。

    身份只在档位结论变化时变化:入账账本当天新增事件(含归属到前几天的补写)、别的基金被看一眼,都不让它变。
    """
    from core.timeutil import today_bjt
    ordered = tuple(sorted(set(codes)))
    profiles = read_profiles(ordered, today_bjt())
    return tuple((code, (profiles[code].get("lag"), profiles[code].get("status"), profiles[code].get("source")))
                 for code in ordered)


def capture_profiles(codes, day: date) -> dict:
    """只读取得同一版档位快照,供冷构建和缺少附带快照的稳定化路径使用。"""
    codes = tuple(sorted(set(codes)))
    before = file_identities(codes)
    profiles = read_profiles(codes, day)
    if file_identities(codes) != before:
        raise ProfileSnapshotChanged("更新档位读取期间发生变化")
    return {"identity": before, "profiles": profiles}


def offline_tables(data_dir, day: date) -> dict:
    """离线脚本用:直接读 ``data_dir`` 下的入账账本与 ``disclosure_lag.json``(各读一次),交给 ``offline_lag`` 逐只判。

    读不出的那一份按空处理;不加锁、不写文件、不动进程内缓存。
    """
    from core import nav_confirm_log
    root = Path(data_dir)
    try:
        ledger = json.loads((root / "nav_confirm_log.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        ledger = {}
    try:
        state = _valid_state(json.loads((root / "disclosure_lag.json").read_text(encoding="utf-8")))
    except (OSError, TypeError, ValueError, KeyError):
        state = _empty_state()
    return {"pairs": nav_confirm_log.booking_pairs_from(ledger, day.isoformat()), "state": state}


def offline_lag(tables: dict, code: str, *, ftype="", names="") -> int | None:
    """``offline_tables`` 的结果 → 一只基金的档位 0 / 1 / 2;没定出来返回 None。

    ``ftype`` / ``names`` 是调用方手上的正式类型与名称,只在加基金时没记下正式类型时用作起步档。
    """
    row = tables["state"]["funds"].get(code) or {}
    official = row.get("official") or {}
    prior = official_prior(official.get("ftype"), official.get("names"))
    if prior is None:
        prior = official_prior(ftype, names)
    if is_mutual(code):
        prior = None
    found = resolve(ledger_lags(tables["pairs"].get(code), mutual=is_mutual(code)),
                    row.get("snapshot"), prior, row.get("ledger"))
    return found["lag"] if found["status"] == "identified" else None

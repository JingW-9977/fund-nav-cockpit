'净值披露入账账本。'
from __future__ import annotations

import copy
import datetime as _dt
import json
import logging
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from threading import Lock

from core import config
from core.mutual_identity import (
    MUTUAL_ASOF_KEY, MUTUAL_DAYS_KEY, OFFICIAL_DIVIDEND_KEY, is_mutual, price_only,
)
from core.config import DATA_DIR, load_json_file, save_json_file
from core.timeutil import today_bjt
from core.valuation.official_sanity import official_per_share_delta, pnl_rate_basis
from core.valuation.official_window import OFFICIAL_WINDOW_KEY, PREV_EVENT_KEY, pairable_rates

logger = logging.getLogger(__name__)

_LOG_FILE = DATA_DIR / "nav_confirm_log.json"

# 事件保留窗口(自然日)。入账口径只看「最新入账日」,45 天已远超展示需要,
# 留余量是给将来「入账流水」类视图;超窗在写路径顺手剪,文件恒小。
_RETENTION_DAYS = 45

# 单基金事件上限(硬兜底,防上游 date 抖动刷屏;正常一天最多 1-2 条)。
_EVENTS_PER_FUND_MAX = 90

# 跨零点补写的事件(入账归属日早于实际写入那天)另记写入当天。只有这类事件带它,其余事件结构逐字不变;
# 更新档位只在写入的次日起才计入这类事件(见 `booking_pairs_from`)。
WRITTEN_DATE_KEY = "written_date"

# 进程内 last_seen 镜像:code -> 最近观测 act.date。仅加速「无前进」快路径,
# 真源永远是磁盘文件(锁内 load 后仍会逐 code 复核)。
_MEM_GUARD = Lock()
_MEM_LAST_SEEN: dict[str, str] = {}

# 聚合展示会在同一轮页面构建中重复读取账本。按完整文件身份保存已解析快照，
# 既识别原子替换，也识别同 inode 的原地覆写；调用方始终拿独立副本，不能污染 memo。
_LOG_MEMO_GUARD = Lock()
_LOG_MEMO_MAX_ENTRIES = 8
_LOG_MEMO: "OrderedDict[tuple, dict]" = OrderedDict()

_LOCKS_GUARD = Lock()
_LOCKS: dict[str, config._InterProcessRLock] = {}


def log_file_path():
    """返回净值确认账本真源路径，供跨模块事实身份校验复用。"""
    return _LOG_FILE


def _log_lock() -> config._InterProcessRLock:
    """按动态 _LOG_FILE 路径注册事务锁(测试 monkeypatch _LOG_FILE 时锁文件同落 tmp)。"""
    lock_path = _LOG_FILE.with_name(_LOG_FILE.name + ".lock")
    key = str(lock_path.resolve())
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = config._InterProcessRLock(lock_path)
            _LOCKS[key] = lock
        return lock


def _log_file_identity(path: Path) -> tuple:
    """返回能识别原子替换与同尺寸覆写的账本文件身份。"""
    try:
        stat = path.stat()
    except FileNotFoundError:
        return ("missing",)
    except OSError:
        return ("unreadable",)
    return (
        "file",
        stat.st_dev,
        stat.st_ino,
        stat.st_mtime_ns,
        stat.st_ctime_ns,
        stat.st_size,
    )


def _invalidate_log_memo(path: Path) -> None:
    """删除指定路径的旧快照；写后内存对象含 Decimal，不能冒充 JSON 回读形态。"""
    path_key = str(path.resolve())
    with _LOG_MEMO_GUARD:
        stale = [key for key in _LOG_MEMO if key[0] == path_key]
        for key in stale:
            _LOG_MEMO.pop(key, None)


class LogUnreadable(RuntimeError):
    """账本文件在、却读不出来或内容损坏(不是「还没有账本」)。"""


def _entry_problem(code, entry) -> str | None:
    """一只基金的账本项结构坏在哪里，没坏返回 None。写事务与严格读取共用同一判据，不能一边拒写、一边照常采信。"""
    if not isinstance(entry, dict):
        return f"基金项结构损坏({code}: {type(entry).__name__})"
    if "events" in entry and not isinstance(entry["events"], list):
        return f" events 结构损坏({code}: {type(entry['events']).__name__})"
    return None


def _load_log_snapshot(*, strict: bool = False) -> tuple[dict, tuple | None]:
    """读取并 memo 完整账本，返回内部只读快照及其身份。

    读不出或内容损坏时身份为 None、返回空表,且不进缓存:一次 I/O 错误不能在文件恢复后仍被当成空账本。
    `strict`:这种情况改抛 `LogUnreadable`,供要区分「没入账」与「账本坏了」的调用方使用。"""
    path = Path(_LOG_FILE)
    path_key = str(path.resolve())
    problem = "读取期间反复变化"
    for _attempt in range(3):
        before = _log_file_identity(path)
        if before[0] != "file":
            # 缺失、权限变化或损坏后的身份绝不能退回旧快照。
            _invalidate_log_memo(path)
            if before[0] == "missing":
                return {}, None
            problem = "取不到文件状态"
            break
        memo_key = (path_key, *before[1:])
        with _LOG_MEMO_GUARD:
            cached = _LOG_MEMO.get(memo_key)
            if cached is not None:
                _LOG_MEMO.move_to_end(memo_key)
                return cached, memo_key
        try:
            data = load_json_file(path, None)
            problem = "内容不是合法的账本"
        except (OSError, UnicodeError, ValueError, TypeError, RecursionError) as exc:
            data = None
            problem = type(exc).__name__
        after = _log_file_identity(path)
        if before != after:
            continue
        if not isinstance(data, dict) or not isinstance(data.get("funds", {}), dict):
            _invalidate_log_memo(path)
            break
        with _LOG_MEMO_GUARD:
            # 同一路径只保留当前身份；其余槽给测试 monkeypatch 路径和并行账户使用。
            stale = [key for key in _LOG_MEMO if key[0] == path_key and key != memo_key]
            for key in stale:
                _LOG_MEMO.pop(key, None)
            _LOG_MEMO[memo_key] = data
            _LOG_MEMO.move_to_end(memo_key)
            while len(_LOG_MEMO) > _LOG_MEMO_MAX_ENTRIES:
                _LOG_MEMO.popitem(last=False)
            return _LOG_MEMO[memo_key], memo_key
    if strict:
        raise LogUnreadable(f"净值入账账本读不出来: {problem}")
    return {}, None


def load_log() -> dict:
    """只读加载完整账本；同一文件身份只解析一次，返回独立副本。"""
    data, _identity = _load_log_snapshot()
    return copy.deepcopy(data)


def load_log_view(codes, *, strict: bool = False) -> dict:
    """只复制指定基金的账本视图，保留其余顶层元数据。

    `strict` 时账本读不出、或指定的基金项结构损坏都抛 `LogUnreadable`(命中内存缓存也照查);没有这只基金、合法的空
    记录都不算损坏，别的基金坏了也不影响这几只。"""
    data, _identity = _load_log_snapshot(strict=strict)
    requested = {code for code in codes if isinstance(code, str)}
    view = {
        key: copy.deepcopy(value)
        for key, value in data.items()
        if key != "funds"
    }
    funds = data.get("funds")
    view["funds"] = {
        code: copy.deepcopy(entry)
        for code, entry in (funds.items() if isinstance(funds, dict) else ())
        if code in requested
    }
    if strict:
        for code, entry in view["funds"].items():
            problem = _entry_problem(code, entry)
            if problem:
                raise LogUnreadable(f"净值入账账本{problem}")
    return view


_SETTLEMENT_MEMO: dict = {"identity": None, "index": {}}


def _canceled_days(entry):
    """保留期内已纯冲销且没有有效入账的日期。"""
    events = entry.get("events")
    if not isinstance(events, list):
        return {}
    canceled = {}
    for event in events:
        if not isinstance(event, dict):
            continue
        day = event.get("nav_date")
        old = event.get("replaces")
        if (_canonical_day(day) and event.get("revision_of") == day and isinstance(old, dict)
                and "nav" not in event and "base_nav" not in event and _positive_decimal(old.get("nav"))):
            canceled[day] = (event.get("booked_date"), str(old["nav"]))
    if canceled:
        valid_events = [e for e in events if isinstance(e, dict) and
                        (not e.get("gap_from") or _canonical_day(e["gap_from"]))]
        for day, _gap in _booked_states(valid_events):
            canceled.pop(day, None)
    return canceled


def withdrawn_days(entry):
    """重新披露的平盘日也能恢复结算，即使没有金额变动、无需补记收益。"""
    canceled = _canceled_days(entry)
    restored = entry.get("reissued_days")
    if isinstance(restored, list):
        for day in restored:
            if _canonical_day(day):
                canceled.pop(day, None)
    return canceled


def _update_reissued_days(ent, act):
    """仅针对尚无有效入账的冲销日，单独留存重新披露证据。旧响应、缺值不能解除保护。"""
    date, base = act["date"], act.get("base_date")
    if (date != ent.get("last_seen_date") or not _canonical_day(base) or base >= date
            or not _positive_decimal(act.get("nav")) or not _positive_decimal(act.get("base_nav"))):
        return False
    canceled = _canceled_days(ent)
    prior = ent.get("reissued_days", [])
    if not canceled and not prior:
        return False
    # 明确列作前值，或出现在更早的可核实历史里，都能证明重新披露。
    # 若最新两条之间再次跳过该日，撤回保护重新生效。窗口滚动移出不算再次撤回。
    history = pairable_rates(act)
    restored = sorted(day for day in canceled if day == base or (
        day < base and (day.replace("-", "") in history or (isinstance(prior, list) and day in prior))
    ))
    if restored == prior:
        return False
    if restored:
        ent["reissued_days"] = restored
    else:
        ent.pop("reissued_days", None)
    return True


def settlement_index(*, strict=False):
    """按账本身份缓存只读的日期下限与撤回证据，避免每个账户反复扫描整份事件。"""
    data, identity = _load_log_snapshot(strict=strict)
    if identity is None:
        return {}
    with _LOG_MEMO_GUARD:
        if _SETTLEMENT_MEMO["identity"] == identity:
            return _SETTLEMENT_MEMO["index"]
    index = {}
    for code, entry in data.get("funds", {}).items():
        if _entry_problem(code, entry):
            continue
        day = entry.get("last_seen_date")
        floor = day if _canonical_day(day) and _positive_decimal(entry.get("last_seen_nav")) else None
        index[code] = (floor, withdrawn_days(entry))
    with _LOG_MEMO_GUARD:
        _SETTLEMENT_MEMO.update(identity=identity, index=index)
    return index


_PAIRS_MEMO: dict = {"key": None, "pairs": {}}


def booking_pairs(today: str) -> tuple[dict, tuple | None]:
    """只读:当前账本的 ``booking_pairs_from`` 结果与账本身份;同一账本身份、同一天只算一次。

    返回的表是共享的只读缓存,调用方不得修改。账本缺失或读不出时身份为 None、返回空表(不缓存)。
    """
    data, identity = _load_log_snapshot()
    if identity is None:
        return {}, None
    key = (identity, today)
    with _LOG_MEMO_GUARD:
        if _PAIRS_MEMO["key"] == key:
            return _PAIRS_MEMO["pairs"], identity
    pairs = booking_pairs_from(data, today)
    with _LOG_MEMO_GUARD:
        _PAIRS_MEMO.update(key=key, pairs=pairs)
    return pairs, identity


def booking_pairs_from(data, today: str) -> dict:
    """纯函数:账本内容 → 各基金在保留期内、早于 ``today`` 入账的普通事件 ``{code: [(净值日, 入账日), ...]}``。

    更新档位(``core/disclosure_timing.py``)用它回算「净值日之后第几个交易日入账」。不含修订 / 冲销
    (``revision_of``)与跨多日补记(``gap_from``);列表按 (入账日, 净值日) 升序。保留期下限与 ``_prune`` 同一算法,
    所以账本剪掉旧事件不会改变这里的结果;只看早于 ``today`` 入账、**且早于 ``today`` 写入**的事件,所以同一天内
    账本新增事件也不改变结果。官净流按「首次具备入账条件的北京日期」归属入账日,停机重启或跨零点后补写的事件
    入账日早于写入当天(带 ``written_date``):间隔仍按入账日算(更接近真实披露节奏),但要等写入的次日才计入,
    否则白天任何时刻补写一笔都可能让当天的档位中途改变。``written_date`` 存在却读不懂的事件不计(写入日不明)。
    ``today`` 不是合法日期或内容不是账本结构时返回空表。
    """
    try:
        floor = (_dt.date.fromisoformat(today) - _dt.timedelta(days=_RETENTION_DAYS)).isoformat()
    except (TypeError, ValueError):
        return {}
    funds = data.get("funds") if isinstance(data, dict) else None
    out = {}
    for code, ent in (funds.items() if isinstance(funds, dict) else ()):
        events = ent.get("events") if isinstance(ent, dict) else None
        if not isinstance(code, str) or not isinstance(events, list):
            continue
        pairs = []
        for event in events:
            if (not isinstance(event, dict) or "revision_of" in event or event.get("gap_from")
                    or event.get("catchup")):
                continue        # 互认份额核实后补记的一笔反映的是核实时间，不是披露时间
            nav_date, booked = event.get("nav_date"), event.get("booked_date")
            written = event.get(WRITTEN_DATE_KEY, booked)
            if not (_valid_date(nav_date) and _valid_date(booked) and _valid_date(written)):
                continue
            if floor <= booked < today and written < today:
                pairs.append((nav_date, booked))
        if pairs:
            out[code] = sorted(pairs, key=lambda pair: (pair[1], pair[0]))
    return out


def _load_log_for_update(codes=None) -> dict:
    """写事务专用严格读取；已有文件损坏时拒绝拿空账本覆盖原文件。

    `codes`:只核这几只的账本项(官净流逐只入账用)。别的基金项坏了由它自己的事件报错重试，这里原样写回，不连累这几只;
    缺省整本都要合法。"""
    if not _LOG_FILE.exists():
        return {}
    try:
        with _LOG_FILE.open("r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"净值入账账本无法读取，已拒绝覆盖: {_LOG_FILE}") from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"净值入账账本结构损坏({type(data).__name__})，已拒绝覆盖: {_LOG_FILE}"
        )
    if "funds" in data and not isinstance(data["funds"], dict):
        raise RuntimeError(
            f"净值入账账本 funds 结构损坏({type(data['funds']).__name__})，已拒绝覆盖: {_LOG_FILE}"
        )
    for code, entry in data.get("funds", {}).items():
        if codes is not None and code not in codes:
            continue
        problem = _entry_problem(code, entry)
        if problem:
            raise RuntimeError(f"净值入账账本{problem}，已拒绝覆盖: {_LOG_FILE}")
    return data


def _valid_date(s) -> bool:
    """真日历校验(codex round-4 P2):形状合法但日历非法(9999-99-99)的上游脏值
    若推进 baseline,后续一切真实日期都比它小 → 该基金账本被永久毒化。"""
    if not (isinstance(s, str) and len(s) == 10):
        return False
    try:
        _dt.date.fromisoformat(s)
    except ValueError:
        return False
    return True


def _canonical_day(s) -> bool:
    """严格的 ``YYYY-MM-DD``:新入口按字典序比较、夹取日期,不接受 ISO 周日期等同长度的其它写法。"""
    if not _valid_date(s):
        return False
    return _dt.date.fromisoformat(s).isoformat() == s


def _booked_days_arg(booked_days) -> dict:
    """校验 ``booked_days``({基金代码: 首次具备入账条件的北京日期})。

    传了就必须每一项都可用:读不懂的归属日不能静默退回「写入当天」,那会把跨零点的一笔记到错的一天。"""
    if booked_days is None:
        return {}
    if not isinstance(booked_days, Mapping):
        raise TypeError("booked_days 必须是 {基金代码: 北京日期} 映射")
    out = {}
    for code, day in booked_days.items():
        if not isinstance(code, str) or not _canonical_day(day):
            raise ValueError(f"入账归属日非法: {code!r}")
        out[code] = day
    return out


def _attribution_day(day: str, nav_date: str, today: str) -> str:
    """入账归属日夹到 [这次观测的净值日, 写入当天]:晚于今天按今天,早于净值日按净值日。"""
    return max(min(day, today), nav_date)


def _stamp_booked(events: list, day: str, today: str) -> None:
    """把本次新产生的事件改记到归属日;早于写入当天时另记写入日(这些事件都是本次新建的字典,改它不碰传入账本)。"""
    for event in events:
        event["booked_date"] = day
        if day < today:
            event[WRITTEN_DATE_KEY] = today


def _reset_mem_cache() -> None:
    """测试辅助:清进程内 last_seen 镜像(monkeypatch _LOG_FILE 后必须调)。"""
    with _MEM_GUARD:
        _MEM_LAST_SEEN.clear()
    with _LOG_MEMO_GUARD:
        _LOG_MEMO.clear()
        _PAIRS_MEMO.update(key=None, pairs={})
        _SETTLEMENT_MEMO.update(identity=None, index={})


@dataclass(frozen=True)
class PlanResult:
    """`plan_events` 的产出(纯数据,不含任何 IO 句柄)。

    - `events_by_code`:每只基金本次**新增**的入账事件(按追加顺序;只含有新增事件的基金);
    - `baseline`:本次有改动的基金的**完整新账本项**(首见基线、`last_seen_*` 推进 / 修订、事件追加
      都体现在这里),调用方逐 code 整项替换即与旧版就地修改逐字节等价;
    - `appended`:新增事件总数(= 旧 `observe_batch` 返回值,剪枝前)。
    """

    events_by_code: dict = field(default_factory=dict)
    baseline: dict = field(default_factory=dict)
    appended: int = 0


def plan_events(funds: dict, acts: dict, today: str, *,
                booked_days: Mapping[str, str] | None = None) -> PlanResult:
    """纯函数:给定账本 `funds` 视图与一批最新 act,算出「如果现在写账本,会写什么」。

    v1.13.9 C1 从 `_observe_batch_inner` 抽出,判据一字未改(首见只记基线、回退跳过、同日修订、
    前进 + 桥接 / 冲销、未来日期与要素缺失跳过)。**不就地修改** `funds`:每只要处理的基金先做
    顶层浅拷贝 + events 列表拷贝(循环体只改顶层键、只向列表追加,见 `_plan_existing`),变更经
    `PlanResult.baseline` 输出。`today` 非法日期时返回空结果。不做剪枝(`_prune` 仍由写路径做)。

    `booked_days`(只限关键字,缺省 None = 原行为,入账日一律记 `today`):官净流给出的
    {基金代码: 首次具备入账条件的北京日期}。列在其中的基金,本次为它产生的**全部**新事件(主事件、
    跨日桥接、前值对齐、修订 / 冲销、互认份额逐日入账)都记到同一个归属日:夹到 [这次观测的净值日, today]
    —— 晚于今天按今天,早于净值日按净值日;本次各事件的净值日都不晚于这次观测的净值日,所以每笔都满足
    「净值日 ≤ 入账日 ≤ 今天」,且同一基金同一批事件归属同一天。修订 / 冲销用的是这次(修订后那一笔)
    自己的首次可入账日,不沿用被修订那笔的入账日。归属日早于 `today` 的事件另记 `written_date = today`。
    未来日期判断、互认份额首见日与待核记录、剪枝仍一律按 `today`(写入当天)。`booked_days` 不是映射或
    任一项读不懂时抛 ValueError / TypeError(不静默退回写入当天)。
    """
    result = PlanResult()
    days = _booked_days_arg(booked_days)
    if not isinstance(funds, dict) or not isinstance(acts, dict) or not _valid_date(today):
        return result
    appended = 0
    for code, act in acts.items():
        if not isinstance(act, dict) or price_only(code, act):
            continue        # 互认份额只有单价时没有可入账的日收益
        date = act.get("date")
        if not _valid_date(date):
            continue
        if date > today:
            continue  # round-4 P2 补闸:净值日不可能晚于观测日,未来日期=上游脏值
        original = funds.get(code)
        if is_mutual(code):
            ent, added = _plan_mutual(original, act, today)
            if ent is not None:
                result.baseline[code] = ent
            if added:
                result.events_by_code[code] = added
                appended += len(added)
            continue
        stored_events = original.get("events") if isinstance(original, dict) else None
        basis = pnl_rate_basis(act)
        if (basis == "unknown" and isinstance(original, dict) and original.get("last_seen_date") == date
                and not _nav_changed(original.get("last_seen_nav"), act.get("nav"))):
            # 上游暂缺证据，不能让已排除的涨幅经缺值沿用路径再次生效。
            basis = original.get("last_seen_basis") or basis
        act = {**act, "rate_basis": basis}
        if not isinstance(original, dict):
            # 首见:只记 baseline(date + nav),不产事件(防部署首日存量净值全量入账)。
            # baseline nav 供后续跨多日批量披露的桥接事件(round-3 P1-a)算中间段 Δ。
            result.baseline[code] = {"last_seen_date": date, "last_seen_nav": act.get("nav"),
                                     "last_seen_rate": act.get("rate"), "events": [],
                                     **({"last_seen_basis": basis} if basis != "unknown" else {})}
            continue
        ent = dict(original)
        events = original.get("events")
        before = len(stored_events) if isinstance(stored_events, list) else 0
        if isinstance(events, list):
            ent["events"] = list(events)
        added, dirty = _plan_existing(ent, act, today)
        if _update_reissued_days(ent, act):
            dirty = True
        appended += added
        if not dirty:
            continue
        result.baseline[code] = ent
        new_events = ent.get("events")
        if isinstance(new_events, list) and len(new_events) > before:
            result.events_by_code[code] = list(new_events[before:])
    for code, added in result.events_by_code.items():
        if code in days:
            # 能产生事件的 act 必是净值日合法且不晚于 today 的字典(见上面的闸)。
            _stamp_booked(added, _attribution_day(days[code], acts[code]["date"], today), today)
    return PlanResult(result.events_by_code, result.baseline, appended)


_MUTUAL_STATES = ("verified", "dividend", "coverage", "boundary")
_RATE_PLACES = Decimal("0.0001")


def mutual_booking_days(act) -> dict:
    """互认份额官方记录里的逐日事实 {净值日: {nav, base_date, base_nav, state, dividend}}。

    任何一项读不懂就整批不用：逐日对账会改已入账的金额，证据必须完整可信。
    """
    raw = act.get(MUTUAL_DAYS_KEY)
    if not isinstance(raw, dict) or not raw:
        return {}
    days = {}
    for day, info in raw.items():
        if not _valid_date(day) or not isinstance(info, dict) or info.get("state") not in _MUTUAL_STATES:
            return {}
        if _positive_decimal(info.get("nav")) is None:
            return {}
        base_date, base_nav = info.get("base_date"), info.get("base_nav")
        if (base_date is None) != (base_nav is None):
            return {}
        if base_date is not None and not (_valid_date(base_date) and base_date < day
                                          and _positive_decimal(base_nav) is not None):
            return {}
        if info["state"] == "verified":
            cash = _finite_decimal(info.get("dividend"))
            if base_date is None or cash is None or cash < 0:
                return {}
        days[day] = info
    # 入账与结算共用：窗口缺最新一天时没有可供核对的入账依据。
    return days if act.get("date") == max(days) else {}


def _mutual_fact(info: dict) -> dict:
    """已核实的一天 → 入账的一笔。金额只用净值、前值和核实过的每份分红；涨幅仅作留痕。"""
    nav, base, cash = Decimal(str(info["nav"])), Decimal(str(info["base_nav"])), Decimal(str(info["dividend"]))
    growth = ((nav + cash) / base - 1) * 100
    return {"nav": info["nav"], "base_nav": info["base_nav"], "base_date": info["base_date"],
            "rate": format(growth.quantize(_RATE_PLACES), "f"),
            "rate_basis": "event" if cash > 0 else "nav", OFFICIAL_DIVIDEND_KEY: info["dividend"]}


def _mutual_same(state: dict, info: dict) -> bool:
    """账上的一笔与这天已核实的事实是否一致（净值、前值、每份分红按数值比）。"""
    return (state.get("base_date", info["base_date"]) == info["base_date"]
            and not _nav_changed(state.get("nav"), info["nav"])
            and not _nav_changed(state.get("base_nav"), info["base_nav"])
            and _finite_decimal(state.get(OFFICIAL_DIVIDEND_KEY)) == _finite_decimal(info["dividend"]))


def _mutual_rechecks(original, booked, days, listed, today):
    """撤日、补回或单价修订都可能影响相邻多笔。新段完整核实后才整体更正原有的完整段。

    原链以事件中的前值日为准，重启后能沿原来的净值日逐笔回溯。没有原链、端点已变或已收到
    与旧账矛盾的分红公告时不借旧账填缺口。待核标记只作追溯，决定只看当前证据与有效原账。
    """
    first = listed[0]
    cutoff = (_dt.date.fromisoformat(today) - _dt.timedelta(days=_RETENTION_DAYS)).isoformat()
    saved = original.get("mutual_rechecks")
    pending = {end: item for end, item in (saved if isinstance(saved, dict) else {}).items()
               if isinstance(item, dict) and _valid_date(item.get("observed")) and item["observed"] >= cutoff}
    for end, item in list(pending.items()):
        start = item.get("base_date")
        if (end in days and _valid_date(start) and first <= start < end
                and all(days[d]["state"] == "verified" for d in listed if start < d <= end)):
            pending.pop(end)
    held = set()
    # 从后往前找终点。即使没有撤日，改价两侧的旧记录也要在同一段里，
    # 不能先冲销其中一侧，等另一侧滚到窗口边界才发现无从补证。
    for end in reversed(listed[1:]):
        last = booked.get((end, None))
        if end in held or not last or not _valid_date(last.get("base_date")):
            continue
        prior = last["base_date"]
        if prior == days[end].get("base_date") and not _nav_changed(last["base_nav"], days[end].get("base_nav")):
            continue
        old = [end]
        while prior >= first:
            prev_price = booked[old[-1], None]["base_nav"]
            if prior in days and not _nav_changed(prev_price, days[prior]["nav"]):
                break
            prev = booked.get((prior, None))
            if (not prev or not _valid_date(prev.get("base_date")) or prev["base_date"] >= prior
                    or _nav_changed(prev["nav"], prev_price)):
                break
            old.append(prior)
            prior = prev["base_date"]
        current = [day for day in listed if prior < day <= end]
        if not current:
            continue
        if all(days[day]["state"] == "verified" for day in current):
            continue
        base = booked[old[-1], None]
        complete = (prior < first or (prior in days and not _nav_changed(base["base_nav"], days[prior]["nav"])))
        announced = sum((_finite_decimal(days[d].get("reported_dividend", days[d].get("dividend")))
                         or Decimal(0) for d in current), Decimal(0))
        booked_cash = sum((_finite_decimal(booked[d, None].get(OFFICIAL_DIVIDEND_KEY))
                           or Decimal(0) for d in old), Decimal(0))
        keep = (complete and not _nav_changed(last["nav"], days[end]["nav"])
                and not (announced and announced != booked_cash))
        if keep:
            held.update(old)
            held.update(current)
        pending[end] = {"observed": today, "base_date": prior, "booked": sorted(old),
                        "listed": current, "held": keep}
    return held, pending


def _plan_mutual(original, act: dict, today: str) -> tuple[dict | None, list]:
    """互认份额逐日对账 → (新账本项；没有改动时为 None, 本次新增的事件)。

    含息涨幅要主源分红表和副源累计净值两处对上才算核实，证据可能迟到、暂缺，也可能只是被窗口边界挡住。
    所以不按「日期前进」记账，而是每次拿官方窗口里每个净值日的事实和账本逐日核对：

    - 已入账、证据已核实且事实不同 → 更正（新旧两笔各带自己的净值、前值和每份分红，不从涨幅反推）；
    - 纯改价暂未核实 → 留原账。改价影响前后两笔时，完整的原段先一起保留，避免其中一笔
      先被冲销或更正，而另一笔滚到窗口边缘再也无法核实。核实后才记更正，不从新单价推算收益。
    - 撤日与后继日、恢复日与原合并记录同样成组核对。缺完整原段或公告明确推翻旧分红时，
      仍按原规则处理撤日及前值日改变的记录。待核关系记在 mutual_rechecks，随保留期剪枝。
    - 未入账、晚于首见日、已核实 → 入账。不是作为最新一天入账的带 ``catchup``；
    - 未入账、未核实 → 留缺口。

    首见只记基线（``mutual_floor``）：不拿部署当天的存量净值补记历史。不再产生跨日桥接事件，
    中间每个净值日各记各的，没核实的日子不会被净值差一笔带过。比账本处理过的证据更旧的记录
    （另一个进程手里的旧缓存）整笔忽略，免得把新结论改回去。
    """
    date = act["date"]
    days = mutual_booking_days(act)
    if not days:
        return None, []         # 没有逐日事实的旧记录不能作入账依据（仅单价的记录调用方已剔除）
    asof = _finite_decimal(act.get(MUTUAL_ASOF_KEY)) or Decimal(0)
    stored_events = original.get("events") if isinstance(original, dict) else None
    events = list(stored_events) if isinstance(stored_events, list) else []
    if not isinstance(original, dict) or not _valid_date(original.get("mutual_floor")):
        ent = dict(original) if isinstance(original, dict) else {}
        ent.pop("last_seen_basis", None)
        ent.update(last_seen_date=date, last_seen_nav=act.get("nav"), last_seen_rate=act.get("rate"),
                   mutual_floor=date, events=events)
        ent[MUTUAL_ASOF_KEY] = format(asof, "f")
        return ent, []
    last = original.get("last_seen_date")
    seen = _finite_decimal(original.get(MUTUAL_ASOF_KEY)) or Decimal(0)
    if (_valid_date(last) and date < last) or asof < seen:
        return None, []
    floor = original["mutual_floor"]
    listed = sorted(days)
    first = listed[0]
    edge = set(listed[:2])              # 最早两天：这次取到的证据不可能再把它们核实出来
    added = []
    booked = _booked_states(events)
    held, rechecks = _mutual_rechecks(original, booked, days, listed, today)
    for (day, gap_from), state in sorted(booked.items(), key=lambda item: item[0][0]):
        if day in held:
            continue
        if gap_from is not None:
            continue            # 旧版本留下的桥接记录不逐日对账
        info = days.get(day)
        if info is None:
            # 撤日时，相邻日期仍需整体核实的旧账已由 held 保留。其余撤销后按新前值处理。
            if first < day < date and not day < listed[1]:
                added.append(_revision_event(day, today, None, state))
            continue
        if info["state"] == "verified":
            if not _mutual_same(state, info):
                added.append(_revision_event(day, today, _mutual_fact(info), state))
        elif (day not in edge and state.get("base_date", info.get("base_date")) != info.get("base_date")
              and (_nav_changed(state["nav"], info["nav"]) or _nav_changed(state["base_nav"], info.get("base_nav")))):
            # 只有前值日已变、且没有完整原段可以保留时才撤销失效的旧笔。纯改价不在这里冲销。
            added.append(_revision_event(day, today, None, state))
    live = _booked_states([*events, *added])
    for day in sorted(days):
        info = days[day]
        if day in held or info["state"] != "verified" or not floor < day <= today:
            continue
        if any(key[0] == day if key[1] is None else key[1] < day <= key[0] for key in live):
            continue            # 已入账，或被旧版本的桥接记录覆盖
        event = {"nav_date": day, "booked_date": today, **_mutual_fact(info)}
        if day != date:
            event["catchup"] = True
        added.append(event)
    seen_now = {"last_seen_date": date, "last_seen_nav": act.get("nav"), "last_seen_rate": act.get("rate")}
    if (not added and rechecks == (original.get("mutual_rechecks") or {})
            and all(_seen_equal(value, original.get(key)) for key, value in seen_now.items())):
        return None, []         # 结论没变就不重写账本；证据时间只随结论一起推进
    ent = dict(original)
    ent.pop("last_seen_basis", None)
    ent.update(seen_now, events=[*events, *added])
    if rechecks:
        ent["mutual_rechecks"] = rechecks
    else:
        ent.pop("mutual_rechecks", None)
    ent[MUTUAL_ASOF_KEY] = format(max(asof, seen), "f")
    return ent, added


def _seen_equal(left, right) -> bool:
    """水位字段写盘后 Decimal 变成字符串：按数值比，免得每轮都当成有改动重写账本。"""
    a, b = _finite_decimal(left), _finite_decimal(right)
    return a == b if a is not None and b is not None else left == right


def _plan_existing(ent: dict, act: dict, today: str) -> tuple[int, bool]:
    """已有账本项的一次观测:在 `ent`(调用方给的**副本**)上就地推进,返回 `(新增事件数, 是否有改动)`。

    逻辑逐字取自 v1.13.8 `_observe_batch_inner` 的循环体(首见分支之后);`continue` 换成提前返回。
    只改 `ent` 顶层键与 `ent["events"]` 列表(追加),不改任何既有事件字典 —— 调用方据此只做
    「顶层浅拷贝 + events 列表拷贝」即可保证传入的账本不被改动。"""
    date = act["date"]
    appended = 0
    dirty = False
    last = ent.get("last_seen_date")
    if _valid_date(last) and date < last:
        return appended, dirty  # 回退(上游抖动返旧净值):不产事件不回退 baseline
    if _valid_date(last) and date == last:
        # v1.12.44:同一净值日再次观测到不同净值 / 涨幅(上游修订,或临时冒出的占位行撤回后真值发布)
        # → 记修订事件。否则先看到的那一笔会永久顶替真实净值入账(10-21 实案:018147 凌晨冒出一行与
        # 前一日同值的 10-19,撤回后真值再来时 `date <= last` 直接跳过,当日收益漏记)。
        # Review R1:修订事件存「当初入账的那一笔」(replaces)与修订后的完整一笔,聚合端两笔同用
        # `_official_per_share_delta`(含分红修正)、同一净值日份额再相减。
        # 前值变了:v1.12.47 起前值那天能和上游对上时(上次入账之后新插入的一行按桥接补记,或正是上次入账那天
        # 被改则修订),本日改用新前值(见 `_realign_predecessor`);对不上(撤回等)才保持 v1.12.44 的「只修本日」:
        # 前值沿用当初那笔、涨幅改用净值差 best-effort,合计守恒。
        nav, base_nav, rate = act.get("nav"), act.get("base_nav"), act.get("rate")
        if nav is None or base_nav is None:
            return appended, dirty  # 要素不全:不动基线,下轮完整观测再判
        booked = _booked_states(ent.get("events"))
        old = booked.get((date, None))
        if old is not None:
            # Review R3:缺涨幅时沿用的是「上次看到的」净值 / 涨幅(last_seen_*),不是当初入账那一笔 ——
            # 入账 Δ 不变的观测(占位 0 元 → 真值除息复权 0)不产事件,入账那笔仍是占位值,拿它比会把
            # 之后的 "--" 抖动误判成净值变了、记出假亏损。
            seen_rate = _observed_rate(ent, old)
            carried = _carry_rate(rate, ent.get("last_seen_nav"), seen_rate, nav)
            base_moved = _nav_changed(old["base_nav"], base_nav)
            realigned = _realign_predecessor(booked, act, today, old) if base_moved else None
            if realigned is not None:
                # Review P1(v1.12.47):不能只修本日 —— 本日留着旧前值、涨幅置空,下次前进核对「前一净值日
                # 就是上次看到的那天」时会拿该行自己的涨幅配旧前值,背离被当成分红,补记的金额又被冲回。
                new = {"nav": nav, "base_nav": base_nav, "rate": carried, "rate_basis": act["rate_basis"]}
                events = _events_of(ent)
                events.extend(realigned)
                events.append(_revision_event(date, today, new, old))
                dirty = True
                appended += len(realigned) + 1
            else:
                new = {"nav": nav, "base_nav": old["base_nav"], "rate": None if base_moved else carried,
                       "rate_basis": act["rate_basis"]}
                if _state_changed(old, new):
                    _events_of(ent).append(_revision_event(date, today, new, old))
                    dirty = True
                    appended += 1
        # 入账 Δ 变没变都记下这次看到的净值 / 涨幅(首见基线从未入账:只换基线、不产事件)。
        if (ent.get("last_seen_basis") == "nav" and act["rate_basis"] != "nav"
                and _finite_decimal(rate) is None):
            ent["last_seen_rate"] = None
        if ent.get("last_seen_basis", "unknown") != act["rate_basis"]:
            ent["last_seen_basis"] = act["rate_basis"]
            dirty = True
        if _update_seen(ent, nav, rate, old):
            dirty = True
        return appended, dirty
    # date 前进:落入账事件。codex round-10 P1:金额要素(nav/base_nav)缺失时
    # **不推进 baseline** —— 若先推进再跳过,同日补全的观测会被 `date <= last`
    # 拒掉,该日入账永久丢失;保持 baseline 让下轮完整观测正常入账(重试语义)。
    nav, base_nav, rate = act.get("nav"), act.get("base_nav"), act.get("rate")
    if nav is None or base_nav is None:
        return appended, dirty
    prev_seen_nav = ent.get("last_seen_nav")
    booked = _booked_states(ent.get("events"))
    # 查询上次涨幅时仍须用上次的事件判据，不能用今天的普通净值误冲昨日分红。
    prev_seen_rate = _observed_rate(ent, booked.get((last, None)) if _valid_date(last) else None)
    prev_basis = ent.get("last_seen_basis")
    if act["rate_basis"] == "unknown":
        ent.pop("last_seen_basis", None)
    else:
        ent["last_seen_basis"] = act["rate_basis"]
    ent["last_seen_date"] = date
    ent["last_seen_nav"] = nav
    ent["last_seen_rate"] = rate
    dirty = True
    events = _events_of(ent)
    base_date = act.get("base_date")
    # v1.12.44:新净值显示上次看到的那天(last)及之前已入账的日子被改了 / 被撤回 → 先记修订事件再记主事件:
    # - base_date == last 且该日当初入账的那一笔净值或涨幅变了:修订成 {nav: base_nav, 前值沿用当初那笔,
    #   rate: prev_rate} —— prev_rate 是上游该行自己的涨幅,与主事件直接用 act.rate 同一口径(不做反推
    #   核对:除息日的复权涨幅本就反推不回前净值,核对会把分红修正丢掉);
    # - base_date < last(这些日子已不在上游列表里):(base_date, last] 内每一笔仍有效的入账都按各自净值日
    #   原样冲销(Review R1:同一净值日、同一份额,桥接冲销带同一 gap_from、聚合端同一缺口闸);跨过撤回点的
    #   桥接,前半段 (gap_from, base_date] 是真实的,冲销后按桥接口径补回。主事件再从 base_nav 记起。
    if _valid_date(base_date) and _valid_date(last):
        if base_date == last:
            old_last = booked.get((last, None))
            if old_last is not None:
                revised = {
                    "nav": base_nav,
                    "base_nav": old_last["base_nav"],
                    "rate_basis": _previous_basis(act, prev_seen_nav, prev_basis or old_last.get("rate_basis")),
                    "rate": _carry_rate(act.get("prev_rate"), prev_seen_nav, prev_seen_rate, base_nav),
                }
                if _state_changed(old_last, revised):
                    events.append(_revision_event(last, today, revised, old_last))
                    appended += 1
        elif base_date < last:
            for key in sorted((k for k in booked if base_date < k[0] <= last),
                              key=lambda k: (k[0], k[1] or "")):
                state = booked[key]
                events.append(_revision_event(key[0], today, None, state))
                appended += 1
                gap_from = state.get("gap_from")
                if gap_from and gap_from < base_date:
                    events.append({
                        "nav_date": base_date,
                        "booked_date": today,
                        "nav": base_nav,
                        "base_nav": state["base_nav"],
                        "rate": None,
                        "gap_from": gap_from,
                    })
                    appended += 1
    # codex round-3 P1-a:一次前进跨多个净值日(FOF/QDII 批量补披露、实例停机后
    # 追净值)时,主事件 Δ=nav−base_nav 只覆盖最后一天;中间段(last_seen→base_date]
    # 用桥接事件补 Δ=base_nav−prev_seen_nav,两段合计=nav−prev_seen_nav 全额不漏。
    # prev_seen_nav 缺失(老账本升级)/base_date 无效 → 无法桥接,只记主事件。
    if (_valid_date(base_date) and _valid_date(last)
            and last < base_date < date and prev_seen_nav is not None):
        # codex round-6 P2-a:桥接段若恰是**单个披露步**(act.prev_rate 反推的
        # 前净值 ≈ last_seen_nav,±0.5%),把 base_date 当日的复权日涨幅带上 ——
        # 聚合端分红背离判定得以生效,缺口撞除息日不再记假亏损。反推不吻合
        # (缺口跨多个披露步)→ rate=None 维持净值差 best-effort(残留误差见 §十.12)。
        events.append({
            "nav_date": base_date,
            "booked_date": today,
            "nav": base_nav,
            "base_nav": prev_seen_nav,
            **_basis_field({"rate_basis": _previous_basis(act)}),
            "rate": _single_step_rate(act.get("prev_rate"), prev_seen_nav, base_nav),
            "gap_from": last,
        })
        appended += 1
    events.append({
        "nav_date": date,
        "booked_date": today,
        # Decimal 经 _json_default 落成定点字符串,聚合端 D() 回读。
        "nav": nav,
        "base_nav": base_nav,
        "rate": rate,
        **_basis_field(act),
    })
    appended += 1
    return appended, dirty


@dataclass(frozen=True)
class ObserveResult:
    """`observe_codes` 的结果:本次写入后**仍留在账本里**的新增事件。

    - `appended`:新增事件数(不含同一事务里因入账日已超出保留期而被剪掉的);
    - `events_by_code`:每只基金新增的事件(独立副本,按追加顺序,只含有新增事件的基金;金额字段是内存里的
      Decimal / 原值,落盘后读回为字符串)。
    """

    appended: int = 0
    events_by_code: dict = field(default_factory=dict)


def observe_batch(acts: dict, today_iso: str | None = None) -> int:
    """观测一批最新 act,把 date 前进的记为入账事件。返回新增事件数。

    acts: {code: act_dict};act_dict 至少含 date/nav/base_nav/rate(缺任一跳过,
    不半记)。today_iso 缺省取北京时间今天(测试可注入)。任何异常只 log 不上抛
    —— 本函数挂在 monitor 主取数尾部,绝不能拖垮估值主路径。
    """
    try:
        return _observe_batch_inner(acts, today_iso)
    except Exception as e:  # noqa: BLE001 — 旁路账本,任何失败不影响主取数
        logger.warning("入账账本写入异常(忽略,下轮重试): %s", e)
        return 0


def observe_codes(acts: Mapping[str, Mapping], *, today_iso: str,
                  booked_days: Mapping[str, str]) -> ObserveResult:
    """官净流正式入账的严格入口:与 `observe_batch` 同一把锁、同一套 读 → `plan_events` → 剪枝 → 原子写。

    - 每只基金的入账日取调用方持久化的「首次具备入账条件的北京日期」(`booked_days`,夹取规则见
      `plan_events`);例:23:32 已可入账、次日 00:05 才写入,入账日仍是前一天。`acts` 里每只基金都必须给出
      归属日,`today_iso` 必须显式给出(写入当天,北京日期);
    - 不走进程内快路径,每次都在锁内按盘上账本重判:同一净值重复到达不产事件,重启后重放同一批 act 是幂等的;
    - 只核 `acts` 这几只的账本项:别的基金项结构损坏时原样保留、不改不删，也不挡住这几只入账;
    - 任何失败(参数非法、账本损坏、写盘失败)一律上抛,不吞:调用方据此保留未完成任务、稍后重试。
      写盘是原子替换,失败时原文件原样保留,不会留下半份账本;
    - 写完清掉这些基金在 `observe_batch` 快路径里的镜像,切回旧流程后第一次观测一定按盘上账本重判。

    `observe_batch` 的签名与「失败只记日志」语义不变,旧流程照旧用它。
    """
    if not _canonical_day(today_iso):
        raise ValueError("today_iso 必须是 YYYY-MM-DD 北京日期")
    if not isinstance(acts, Mapping):
        raise TypeError("acts 必须是 {基金代码: 官净记录} 映射")
    batch = {}
    for code, act in acts.items():
        if not isinstance(code, str) or not isinstance(act, Mapping):
            raise ValueError(f"官净记录非法: {code!r}")
        batch[code] = dict(act)
    days = _booked_days_arg(booked_days)
    missing = sorted(set(batch) - set(days))
    if missing:
        raise ValueError(f"缺少入账归属日: {missing}")
    if not batch:
        return ObserveResult()
    plan, funds = _commit(batch, today_iso, days, only=set(batch))
    with _MEM_GUARD:
        for code in batch:
            _MEM_LAST_SEEN.pop(code, None)
    kept = {}
    for code, added in plan.events_by_code.items():
        ent = funds.get(code)
        stored = ent.get("events") if isinstance(ent, dict) else None
        on_disk = {id(event) for event in stored} if isinstance(stored, list) else set()
        survived = [copy.deepcopy(event) for event in added if id(event) in on_disk]
        if survived:
            kept[code] = survived
    return ObserveResult(sum(len(events) for events in kept.values()), kept)


def _commit(acts: dict, today: str, booked_days: Mapping[str, str] | None = None, *,
            only=None) -> tuple[PlanResult, dict]:
    """账本写事务:锁内严格读 → `plan_events` → 整项替换 → 剪枝 → 有改动才原子写。返回 (本次计划, 写后的 funds)。

    任何异常原样上抛(`observe_batch` 在外层吞掉,`observe_codes` 交给调用方重试)。"""
    with _log_lock():
        data = _load_log_for_update(only)
        funds = data.setdefault("funds", {})
        if not isinstance(funds, dict):
            funds = {}
            data["funds"] = funds
        # v1.13.9 C1:先纯函数算出要写什么,再整项替换落到账本(与旧版就地修改逐字节等价)。
        plan = plan_events(funds, acts, today, booked_days=booked_days)
        for code, ent in plan.baseline.items():
            funds[code] = ent
        dirty = bool(plan.baseline)
        if _prune(funds, today):
            dirty = True
        if dirty:
            save_json_file(_LOG_FILE, data)
            _invalidate_log_memo(Path(_LOG_FILE))
    return plan, funds


def _observe_batch_inner(acts: dict, today_iso: str | None) -> int:
    if not isinstance(acts, dict) or not acts:
        return 0
    acts = {code: act for code, act in acts.items() if not price_only(code, act)}
    if not acts:
        return 0
    # 快路径:全部 code 的 date 与进程内镜像一致 → 零磁盘 IO 直接返回。
    with _MEM_GUARD:
        mem_known = all(
            _valid_date((act or {}).get("date")) and _MEM_LAST_SEEN.get(code) == _mem_key(act)
            for code, act in acts.items()
        ) and bool(_MEM_LAST_SEEN)
    if mem_known:
        return 0
    today = today_iso or today_bjt().strftime("%Y-%m-%d")
    if not _valid_date(today):
        return 0
    plan, _funds = _commit(acts, today)
    appended = plan.appended
    with _MEM_GUARD:
        for code, act in acts.items():
            # codex round-9 P2:只缓存**被接受**(≤今天)的日期 —— 未来日期若进 mem,
            # 等那天真到来时快路径会按"已见过"跳过,该披露被永久漏记直到重启/再前进。
            # round-10:要素不全(nav/base_nav 缺)的观测同样不进 mem —— baseline 未推进,
            # 缓存它会让快路径挡掉下轮补全观测的重试。被拒观测每轮走慢路径重新评估。
            # v1.12.44:镜像带净值(按数值)—— 同日净值变化必须走慢路径,才能补记修订事件。
            if (isinstance(act, dict) and _valid_date(act.get("date"))
                    and act["date"] <= today and act.get("nav") is not None
                    and (act.get("base_nav") is not None or isinstance(act.get(MUTUAL_DAYS_KEY), dict))):
                _MEM_LAST_SEEN[code] = _mem_key(act)
    return appended


def _positive_decimal(value):
    """净值转 Decimal;非数 / 非有限 / 非正一律 None(基金净值恒正,0 与负只能是坏数据)。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() and parsed > 0 else None


def _nav_changed(previous, current) -> bool:
    """同一净值日的两次观测按**数值**是否不同(2.085 与 2.0850 相同);任一不可用 → False(不补记)。"""
    prev_d, cur_d = _positive_decimal(previous), _positive_decimal(current)
    return prev_d is not None and cur_d is not None and prev_d != cur_d


def _finite_decimal(value):
    """涨幅转 Decimal;None / bool / 非数 / 非有限 → None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


# 账本、持仓以及卖出补差共用同一份除息判断。
_per_share_delta = official_per_share_delta


def _carry_rate(new_rate, seen_nav, seen_rate, new_nav):
    """新观测缺涨幅(上游 "--" 抖动)且净值与**上次看到的**相同时,沿用上次看到的涨幅,不因缺失把分红修正
    降级成净值差。净值变了就不沿用 —— 旧涨幅描述的是旧净值(如凌晨冒出的同值占位行涨幅 0,沿用会把真值的
    涨跌当成「除息、复权 0」吞掉);此时按净值差记,涨幅补全后再按「从缺到有」修订。"""
    if _finite_decimal(new_rate) is not None:
        return new_rate
    if _positive_decimal(seen_nav) is not None and not _nav_changed(seen_nav, new_nav):
        return seen_rate
    return new_rate


def _observed_rate(ent: dict, booked):
    """上次看到的涨幅。老账本(v1.12.44 前)没有 last_seen_rate:当初入账那一笔与上次看到的净值一致时借它的涨幅,
    否则未知(None)。"""
    # 明确没有净值事件时，原始涨幅仅供追溯。不得把它借给后补的分红记录。
    if ent.get("last_seen_basis") == "nav":
        return None
    if "last_seen_rate" in ent:
        return ent.get("last_seen_rate")
    if isinstance(booked, dict) and _positive_decimal(booked.get("nav")) is not None \
            and not _nav_changed(booked.get("nav"), ent.get("last_seen_nav")):
        return booked.get("rate")
    return None


def _update_seen(ent: dict, nav, rate, booked) -> bool:
    """同一净值日的新观测写进「上次看到的」净值 / 涨幅,返回是否有改动:
    - 净值变了(或老账本缺基线净值):两者都换成这次看到的 —— 涨幅缺也照记缺,旧涨幅描述旧净值,不能留给后续沿用;
    - 净值没变:只在新涨幅有效且与上次看到的不同时换涨幅,"--" 抖动不覆盖。"""
    seen_nav = ent.get("last_seen_nav")
    if seen_nav is None or _nav_changed(seen_nav, nav):
        if _positive_decimal(nav) is None:
            return False
        ent["last_seen_nav"] = nav
        ent["last_seen_rate"] = rate
        return True
    new_rate = _finite_decimal(rate)
    if new_rate is not None and new_rate != _finite_decimal(ent.get("last_seen_rate")):
        ent["last_seen_rate"] = rate
        return True
    if "last_seen_rate" not in ent:
        # 老账本首次补记涨幅(净值未变、新观测也缺涨幅):按借来的值落盘,之后不再依赖当初那一笔。
        ent["last_seen_rate"] = _observed_rate(ent, booked)
        return True
    return False


def _single_step_rate(rate, prev_nav, nav):
    """上游一行自己的涨幅是否正好描述 prev_nav → nav 这一步(按涨幅反推的前净值与 prev_nav 相差 <0.5%):
    是则返回该涨幅(聚合端可据它做除息复权修正),否则 None(跨了不止一个披露步,按净值差记)。"""
    if rate is None:
        return None
    try:
        prev_d = Decimal(str(prev_nav))
        implied_prev = Decimal(str(nav)) / (Decimal("1") + Decimal(str(rate)) / Decimal("100"))
        if prev_d > 0 and abs(implied_prev - prev_d) / prev_d < Decimal("0.005"):
            return rate
    except (ArithmeticError, TypeError, ValueError):
        return None
    return None


def _previous_basis(act, old_nav=None, old_basis=None):
    """只沿用同一净值的判据。占位净值被修订时，优先使用新响应里前一行自己的证据。"""
    marker = act.get(PREV_EVENT_KEY)
    if isinstance(marker, bool):
        return "event" if marker else "nav"
    if old_basis and not _nav_changed(old_nav, act.get("base_nav")):
        return old_basis
    return "unknown"


def _realign_predecessor(booked: dict, act: dict, today: str, old: dict):
    """同一净值日再观测到前值变了(v1.12.47):返回把前值那天对齐上游的事件列表;对不上返回 None。

    - 前值那天晚于上次入账的日子、账本从未记过 → 上游新插入的一行(10-22 实案:012571 的 10-20 行涨幅为空,
      旧版取官净时整行剔除,10-21 曾按 10-16 当前值入账)→ 补记一笔桥接 (上次入账的日子, 前值那天],前值沿用本日
      当初那笔。这段可能跨多日,与前进时的桥接同口径:带 gap_from,聚合端缺口内有买卖则整段不入账(Review R2 P1);
    - 前值那天正是上次入账的日子、记的是主事件 → 那天被上游改了 → 修订成 {新净值, 前值沿用当初那笔};
    - 前值日期缺失 / 不早于本日、早于上次入账的日子(撤回)、那天只记过桥接,或本日之前只有首见基线(缺口起点不明)
      → None,调用方保持只修本日。
    涨幅只在正好描述这一步时带上(`_single_step_rate` / `_carry_rate`),否则按净值差记。
    """
    base_date, base_nav, date = act.get("base_date"), act.get("base_nav"), act.get("date")
    if not (_valid_date(base_date) and base_date < date):
        return None
    earlier = [key[0] for key in booked if key[0] < date]
    latest = max(earlier) if earlier else None
    if latest is not None and base_date < latest:
        return None
    prev = booked.get((base_date, None))
    if prev is None:
        if latest is None or latest == base_date:
            return None                      # 缺口起点不明,或那天只有桥接记录:份额归属不清,不在这里拆
        return [{
            "nav_date": base_date,
            "booked_date": today,
            "nav": base_nav,
            "base_nav": old["base_nav"],
            **_basis_field({"rate_basis": _previous_basis(act)}),
            "rate": _single_step_rate(act.get("prev_rate"), old["base_nav"], base_nav),
            "gap_from": latest,
        }]
    revised = {
        "nav": base_nav,
        "base_nav": prev["base_nav"],
        "rate_basis": _previous_basis(act, prev.get("nav"), prev.get("rate_basis")),
        "rate": _carry_rate(act.get("prev_rate"), prev.get("nav"), prev.get("rate"), base_nav),
    }
    return [_revision_event(base_date, today, revised, prev)] if _state_changed(prev, revised) else []


def _state_changed(old: dict, new: dict) -> bool:
    """同一净值日的入账一笔是否被上游改了:比的是两笔的单份 Δ(与聚合端同算式),不是逐字段 ——
    净值改了、或补全 / 改了涨幅且影响分红修正才算(Review R2:涨幅从缺到有、真值是除息日时必须修订);
    只是涨幅数字变而 Δ 不变,不产 0 元修订事件。任一笔要素不可用 → 不算(不补记)。"""
    old_delta, new_delta = _per_share_delta(old), _per_share_delta(new)
    return old_delta is not None and new_delta is not None and old_delta != new_delta


def _basis_field(state: dict) -> dict:
    """旧账及其冲销保留原结构；新账在重建与修订时不能丢失原判据。"""
    # 没有证据时缺字段即为未知，保持旧格式逐字节兼容。
    return {"rate_basis": state["rate_basis"]} if state.get("rate_basis") in ("nav", "event") else {}


def _dividend_field(state: dict) -> dict:
    """互认份额的一笔带核实过的每份现金分红；普通基金没有这个键，结构逐字不变。"""
    return ({OFFICIAL_DIVIDEND_KEY: state[OFFICIAL_DIVIDEND_KEY]}
            if state.get(OFFICIAL_DIVIDEND_KEY) is not None else {})


def _booked_states(events) -> dict:
    """按 (净值日, gap_from) 归并出当前仍有效的入账一笔 {nav, base_nav, rate, gap_from}:主事件(gap_from=None)、
    桥接事件,或修订后的完整一笔;纯冲销把对应一笔清掉。从未入账(首见基线)的日子不在其中。"""
    states = {}
    for event in events if isinstance(events, list) else ():
        if not isinstance(event, dict) or not _valid_date(event.get("nav_date")):
            continue
        gap_from = event.get("gap_from") or None
        key = (event["nav_date"], gap_from)
        if event.get("nav") is None or event.get("base_nav") is None:
            if "replaces" in event:
                states.pop(key, None)  # 纯冲销
            continue
        states[key] = {
            "nav": event["nav"],
            "base_nav": event["base_nav"],
            **({"base_date": event["base_date"]} if "base_date" in event else {}),
            "rate": event.get("rate"),
            **_basis_field(event),
            **_dividend_field(event),
            "gap_from": gap_from,
        }
    return states


def _revision_event(nav_date, today, new, old) -> dict:
    """v1.12.44 修订 / 冲销事件。`replaces` = 当初入账的那一笔;顶层 nav / base_nav / rate = 修订后的完整一笔
    (纯冲销时不带)。聚合端:Δ = 新一笔 − 旧一笔,两笔都走同一分红修正、同一净值日份额;冲销桥接时带
    同一 gap_from,聚合端同一缺口闸(当初没入账的冲销也不入账)。"""
    event = {
        "nav_date": nav_date,
        "booked_date": today,
        "revision_of": nav_date,
        "replaces": {"nav": old["nav"], "base_nav": old["base_nav"], "rate": old.get("rate"),
                     **({"base_date": old["base_date"]} if "base_date" in old else {}),
                     **_basis_field(old), **_dividend_field(old)},
    }
    if old.get("gap_from"):
        event["gap_from"] = old["gap_from"]
    if new is not None:
        event.update({"nav": new["nav"], "base_nav": new["base_nav"], "rate": new.get("rate"),
                      **({"base_date": new["base_date"]} if "base_date" in new else {}),
                      **_basis_field(new), **_dividend_field(new)})
    return event


def _events_of(ent: dict) -> list:
    events = ent.get("events")
    if not isinstance(events, list):
        events = []
        ent["events"] = events
    return events


def _mem_key(act: dict) -> tuple:
    """快路径镜像键:(净值日, 净值数值, 涨幅数值, 前值数值);不可用的分量为 None(仍可与同形观测相等)。
    净值、涨幅或前值任一变化都必须走慢路径,修订事件才不会被快路径挡掉(v1.12.47 加前值:上游补出缺的
    一个净值日时,本日净值与涨幅都不变、只有前值变)。"""
    days = act.get(MUTUAL_DAYS_KEY)
    # 互认份额：窗口里任何一天的事实或核实状态变了都要走慢路径，哪怕最新两天没变（迟到的分红证据）。
    evidence = json.dumps(days, sort_keys=True, default=str) if isinstance(days, dict) else None
    # 历史窗口补回旧日期也要重新核对撤回状态，即使最近两日未变。
    history = tuple(pairable_rates(act)) if isinstance(act.get(OFFICIAL_WINDOW_KEY), Mapping) else ()
    return (act.get("date"), _positive_decimal(act.get("nav")), _finite_decimal(act.get("rate")),
            _positive_decimal(act.get("base_nav")), pnl_rate_basis(act), act.get("base_date"),
            _finite_decimal(act.get("prev_rate")), act.get(PREV_EVENT_KEY), evidence, history)


def _prune(funds: dict, today: str) -> bool:
    """剪超窗事件(booked_date 距今 > _RETENTION_DAYS 天)+ 单基金条数硬顶。
    返回是否有删剪(调用方据此决定要不要写盘,无变更不空写)。"""
    try:
        floor = (_dt.date.fromisoformat(today) - _dt.timedelta(days=_RETENTION_DAYS)).isoformat()
    except ValueError:
        return False
    changed = False
    for ent in funds.values():
        if not isinstance(ent, dict):
            continue
        events = ent.get("events")
        if not isinstance(events, list):
            continue
        checks = ent.get("mutual_rechecks")
        if isinstance(checks, dict):
            live = {d: item for d, item in checks.items()
                    if isinstance(item, dict) and str(item.get("observed") or "") >= floor}
            if len(live) != len(checks):
                if live:
                    ent["mutual_rechecks"] = live
                else:
                    ent.pop("mutual_rechecks")
                changed = True
        kept = [e for e in events if isinstance(e, dict) and str(e.get("booked_date") or "") >= floor]
        if len(kept) > _EVENTS_PER_FUND_MAX:
            kept = kept[-_EVENTS_PER_FUND_MAX:]
        if len(kept) != len(events):
            ent["events"] = kept
            if "reissued_days" in ent:
                canceled = _canceled_days(ent)
                prior = ent.pop("reissued_days")
                if isinstance(prior, list) and (live_days := [day for day in canceled if day in prior]):
                    ent["reissued_days"] = sorted(live_days)
            changed = True
    return changed

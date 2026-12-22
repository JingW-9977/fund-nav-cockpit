"""天天基金香港互认基金的人民币份额：目录、单位净值、分红判据和官方记录整理。

目录按内地份额代码绑定香港编号和币种。最新官方记录随 monitor 的 actual 事务续接：
单位净值由主源分页核验身份、副源核同日价格；相邻净值日的含息涨幅只在主源分红表与
副源累计净值两边都说得通时才给出，判据不足的日子只给单价。已核实的逐日事实按份额落盘，
副源暂缺或滚到窗口边界时，事实没变的日子沿用落盘结论，重启后照样续接。走势图按份额保存完整分页结果，
保留上游滚动窗口以前的历史，窗口内撤日需二次确认。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from bisect import bisect_left
from collections import Counter
from datetime import date
from itertools import permutations
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock

import requests

from core import config
from core.mutual_identity import (
    _day, _nav, entry_price_only, is_mutual, share_class, verified_actual as verified_actual,
)
from core.timeutil import today_bjt
from core.valuation.constants import _ANCHOR_CURRENCY

logger = logging.getLogger(__name__)
_URL = "https://overseas.1234567.com.cn/overseasapi/OpenApiHander.ashx"
_SECONDARY_URL = "https://stock.finance.sina.com.cn/fundInfo/api/openapi.php/CaihuiFundInfoService.getNav"
_HEADERS = {**config.HEADERS, "Referer": "https://overseas.1234567.com.cn/"}
_PAGE = 500
_CATALOG_TTL = 900
_HISTORY_TTL = 300
_RETRY_SECONDS = 60
# 分红表变化很慢。六小时内复用；取数失败时最多沿用三天，超期就不再据此判断有无分红。
_DIVIDEND_TTL = 6 * 3600
_DIVIDEND_MAX_AGE = 3 * 86400
# 主轮每次取到的副源窗口落盘，官净流影子在这段时间内直接复用，不另发请求。
# 窗口按净值日记账，旧一点只会缺最新几天（按未核实处理），不会给出错的涨幅。主流程在周末和长假
# 可能好几天不取数，放到两周，避免影子对同一个已核实净值日读出不同结果。
_SECONDARY_SHARED = 14 * 86400
# 副源的累计净值只有四位小数，主源每份分红有五位。两者相差在这个范围内视为同一笔。
_DIVIDEND_MATCH = Decimal("0.0001")
# 副源记账日可能是权益登记日（比除息净值日早一个净值日），也可能晚几天才补上。
_DIVIDEND_MATCH_AFTER = 6
_RATE_PLACES = Decimal("0.0001")
# 官方记录窗口：多取一个净值日作基准，整理后正好给出 20 个带涨幅的日子。
_LATEST_ROWS = 21
# 连通块里的分红超过这么多笔就不再枚举，整块按对不上处理。
_MATCH_BLOCK_MAX = 6
# 已核实结论落盘保留的净值日数：覆盖主源窗口及其滚出后的一段，足够跨长假续接。
_EVIDENCE_DAYS = 60
_catalog_lock = Lock()
_catalog_memory = None
_catalog_retry = None
_history_locks = tuple(Lock() for _ in range(32))
_history_retry: dict[str, tuple[Path, float]] = {}
_dividend_retry: dict[str, tuple[Path, float]] = {}
_ERRORS = (requests.RequestException, ValueError, OSError, RuntimeError, ArithmeticError)


class RequestDenied(ValueError):
    """本地限速没放行，请求没有发出去:不是上游故障，不进失败退避。"""


def _fetch(session, params, on_request=None):
    if on_request is not None and not on_request():
        raise RequestDenied("本轮无请求额度")
    response = session.get(_URL, params={"api": "HKFDApi", **params}, headers=_HEADERS,
                           timeout=5, allow_redirects=False)
    if response.status_code != 200 or len(response.content) > 1024 * 1024:
        raise ValueError("香港基金接口响应异常")
    data = response.json(parse_float=str)
    if not isinstance(data, dict) or str(data.get("Code")) != "1":
        raise ValueError("香港基金接口报错")
    rows, n = data.get("Data"), data.get("TotalCount")
    if not isinstance(rows, list):
        raise ValueError("香港基金列表格式错误")
    if not re.fullmatch(r"[0-9]{1,6}", str(n)) or not len(rows) <= int(n) <= 10000:
        raise ValueError("香港基金记录总数异常")
    return rows, int(n)


def _snapshot(path: Path):
    data = config.load_json_file(path, {})
    if not isinstance(data, dict) or not isinstance(data.get("ts"), (int, float)) or isinstance(data["ts"], bool):
        return {"ts": 0}
    if not 0 <= data["ts"] <= time.time():
        return {"ts": 0}
    return data


def _checked_prices(snap, code, key):
    """读盘和写入前使用同一判据。损坏的快照不能阻止完整响应替换它。"""
    rows = snap.get("rows")
    if snap.get("code") != code or snap.get("key") != key or not isinstance(rows, dict):
        return {}
    try:
        return dict(sorted((_day(day), _nav(value)) for day, value in rows.items()))
    except ValueError:
        logger.warning("互认基金 %s 的历史快照损坏，等待重新抓取", code)
        return {}


def _save(path, started, rows, **identity):
    # 文件锁仅守读改写。较晚发出的有效响应或撤日观察优先。
    with config.state_file_lock(path):
        previous = _snapshot(path)
        if previous["ts"] > started:
            return previous
        old = _checked_prices(previous, **identity) if identity else {}
        if old:
            pending = previous.get("pending")
            observed = pending.get("ts") if isinstance(pending, dict) else None
            if not isinstance(observed, (int, float)) or not 0 < observed <= time.time():
                observed = 0
            if observed > started:
                return previous
            if not rows or max(rows) < max(old) or not old.keys() & rows.keys():
                raise ValueError("历史净值回退或无交集")
            # 只在新响应覆盖的窗口内判断撤日。上游保留期缩短时不删除此前已核验的前缀；
            # 同日更正取新价，只有窗口内部缺日才要等待下一次独立确认。
            first = min(rows)
            if first > min(old):
                rows = {**{d: v for d, v in old.items() if d < first}, **rows}
            removed = old.keys() - rows.keys()
            if removed:
                digest = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
                if not observed or pending.get("digest") != digest:
                    previous["pending"] = {"ts": started, "digest": digest}
                    config.save_json_file(path, previous, mode=0o600)
                    return previous
                if started - observed < _RETRY_SECONDS:
                    return previous
                logger.warning("互认基金 %s 两次完整历史一致，确认撤回 %s", identity["code"], sorted(removed))
        result = {"ts": started, "rows": rows, **identity}
        config.save_json_file(path, result, mode=0o600)
        return result


def _catalog_rows(rows):
    # 编号冲突的各方均不可用；不把其他份额或无关的外币坏行一起隔离。
    if not isinstance(rows, list):
        return {}
    valid = [r for r in rows if isinstance(r, dict)]
    codes = Counter(r["FCODE"].strip() for r in valid if isinstance(r.get("FCODE"), str))
    keys = Counter(r["HKFCODE"].strip() for r in valid if isinstance(r.get("HKFCODE"), str))
    result = {}
    for row in valid:
        code, key, name = row.get("FCODE"), row.get("HKFCODE"), row.get("SHORTNAME")
        if (row.get("CURRENCY") != "人民币" or not is_mutual(code) or code != code.strip()
                or not isinstance(key, str) or not re.fullmatch(r"[0-9]{10}", key)
                or codes[code] != 1 or keys[key] != 1
                or not isinstance(name, str) or not 0 < len(name.strip()) <= 100
                or any(ord(ch) < 32 or ch in "<>" for ch in name)):
            continue
        result[code] = row
    return result


def _local_catalog(path, now):
    snap = _snapshot(path)
    age = now - snap["ts"]
    return (_catalog_rows(snap.get("rows")) if 0 <= age < 86400 else {}), age


def catalog(session, on_request=None):
    """不同进程共享目录快照。进程内合并并发请求，失败退避时仍检查其他进程的新快照。"""
    global _catalog_memory, _catalog_retry
    path = config.DATA_DIR / "hk_mutual" / "catalog.json"
    with _catalog_lock:
        started = time.time()
        cached = {}
        try:
            if _catalog_memory is not None:
                saved_path, saved_ts, rows = _catalog_memory
                if path == saved_path and 0 <= started - saved_ts < _CATALOG_TTL:
                    return rows
            cached, age = _local_catalog(path, started)
            if cached and age < _CATALOG_TTL:
                _catalog_memory = (path, started - age, cached)
                return cached
            if _catalog_retry and _catalog_retry[0] == path and started < _catalog_retry[1]:
                return cached if _catalog_retry[2] else {}
            if on_request is not None and not on_request():
                return {}
            day = today_bjt().isoformat()
            rows, total = _fetch(session, dict(m="MethodFundList", action=1, pageindex=0, pagesize=5000,
                                              dy=1, date1=day, date2=day, sortfield="Y", sorttype=-1, isbuy=0))
            if not rows or total != len(rows):
                raise ValueError("目录不完整")
            accepted = _catalog_rows(rows)
            if not accepted:
                _catalog_retry = (path, started + _RETRY_SECONDS, False)
                return {}
            snap = _save(path, started, list(accepted.values()))
            current = _catalog_rows(snap["rows"])
            _catalog_memory = (path, snap["ts"], current)
            _catalog_retry = None
            return current
        except _ERRORS as exc:
            _catalog_retry = (path, time.time() + _RETRY_SECONDS, True)
            logger.warning("香港基金目录暂不可用 (%s)", type(exc).__name__)
            return cached


def catalog_query(keyword):
    return bool(re.fullmatch(r"968[0-9]{0,3}", keyword)) or keyword in ("香港互认", "互认基金", "香港互认基金")


def search_page(session, keyword, limit, offset=0):
    rows = catalog(session)
    codes = [c for c in sorted(rows) if not keyword.isdigit() or c.startswith(keyword)]
    return [search_item(rows[c]) for c in codes[offset:offset + limit]], len(codes)


def profile(row) -> dict:
    """目录行里能核实的份额身份。名称没有写明的对冲方式和分派方式保持 unknown。"""
    full = row.get("FULLNAME") if isinstance(row.get("FULLNAME"), str) else ""
    return {"hk_code": row["HKFCODE"], "currency": "CNY", **share_class(row["SHORTNAME"], full)}


def local_profile(code) -> dict | None:
    """只读落盘目录，不联网。目录缺失、过期或没有这只份额时返回 None。"""
    if not is_mutual(code) or code != code.strip():
        return None
    path = config.DATA_DIR / "hk_mutual" / "catalog.json"
    memory = _catalog_memory
    if memory is not None and memory[0] == path:
        rows = memory[2]        # 估值每轮都会读：优先用进程内已核验的目录，不反复解析文件
    else:
        rows, _ = _local_catalog(path, time.time())
    row = rows.get(code)
    return profile(row) if row else None


def daily_excluded(entry, code) -> bool:
    """互认份额此刻是否不参与今日预估与入账汇总。普通基金恒为 False。

    参与要同时满足两条：有完整的官方记录（不是只有单价），并且登记了核实过的参照指数。
    缺任一条时金额和成本分母都不计入，页面单列未纳入只数并说明原因，不稀释其它基金的比例。
    """
    if not is_mutual(code):
        return False
    if entry_price_only(entry, code):
        return True
    return not strategy_ready(entry.get("strategy") if isinstance(entry, dict) else None)


def strategy_ready(strategy) -> bool:
    """互认份额的参照指数登记是否可用：读取和登记同一判据。

    境内参照和均值须带新登记的共同开市日标记，不接受旧缓存里猜测的境内指数。
    """
    from core.valuation.mutual_sessions import JOINT, MEAN

    if not isinstance(strategy, dict) or strategy.get("anchor_source") != "manual":
        return False
    anchor = strategy.get("anchor")
    if strategy.get("mutual_alignment") == JOINT and "fx_hedged" not in strategy:
        if anchor == MEAN:
            return strategy.get("algo_id") == "BOND"
        return strategy.get("algo_id") == "INDEX" and config.is_domestic_qt(anchor)
    return ("mutual_alignment" not in strategy and strategy.get("algo_id") == "INDEX"
            and isinstance(strategy.get("fx_hedged"), bool)
            and isinstance(anchor, str) and anchor in _ANCHOR_CURRENCY and config.is_valid_anchor(anchor))


def search_item(row):
    if not row or row.get("CURRENCY") != "人民币":
        return None
    item = {"code": row["FCODE"], "name": row["SHORTNAME"].strip(), "category": "香港互认基金 · 人民币",
            "share_class": profile(row)}
    try:
        item.update(nav_date=_day(row.get("JZRQ")), nav=_nav(row.get("NAV")))
    except ValueError:
        # 目录新收录的份额可能还没有净值，不能拿空值或 0 折算份额。
        pass
    return item


def _same_price(price, other):
    # 副源有些高单价份额只保留三位小数。仅允许三位舍入误差，始终保留主源精度。
    return price == other or (other == other.quantize(Decimal("0.001")) and abs(price - other) <= Decimal("0.0005"))


def _secondary_window(session, code, first, last, on_request):
    """副源同一份额在 [first, last] 内每个净值日的 (单位净值, 累计净值)。

    取不到、分页不全或内容自相矛盾时返回 None，由上层按「副源没有覆盖」处理，不替换主源。
    累计净值缺失或无效的日子只留单价。
    """
    if on_request is not None and not on_request():
        return None
    try:
        response = session.get(
            # 一页最多 40 行，足够覆盖主源一次返回的 20 个净值日；超出就按没有覆盖处理。
            _SECONDARY_URL, params={"symbol": code, "datefrom": first, "dateto": last, "page": 1, "num": 40},
            headers={**config.HEADERS, "Referer": "https://stock.finance.sina.com.cn/"},
            timeout=2, allow_redirects=False,
        )
        if response.status_code != 200 or len(response.content) > 65536:
            return None
        result = response.json(parse_float=str)["result"]
        status = result["status"]["code"]
        if isinstance(status, bool) or status not in (0, "0"):
            return None
        data = result["data"]
        rows = data["data"]
        if not isinstance(rows, list) or str(data["total_num"]) != str(len(rows)):
            return None
        window = {}
        for item in rows:
            stamp = item["fbrq"]
            day = stamp[:10] if isinstance(stamp, str) else ""
            if stamp not in (day, day + " 00:00:00") or day in window or not first <= _day(day) <= last:
                return None
            total = None
            try:
                total = Decimal(_nav(item.get("ljjz")))
            except ValueError:
                pass
            window[day] = (Decimal(_nav(item["jjjz"])), total)
        return window
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError, AttributeError):
        return None


def _secondary_path(row):
    return config.DATA_DIR / "hk_mutual" / f"{row['FCODE']}.secondary.json"


def _read_secondary(row, now, snap):
    """只认同一份额、有效期内且内容完整的副源快照。"""
    rows = snap.get("rows")
    if (snap.get("code") != row["FCODE"] or snap.get("key") != row["HKFCODE"]
            or not isinstance(rows, dict) or not 0 <= now - snap["ts"] < _SECONDARY_SHARED):
        return None
    try:
        return {_day(day): (Decimal(_nav(item[0])), None if item[1] is None else Decimal(_nav(item[1])))
                for day, item in rows.items()}
    except (ValueError, TypeError, IndexError, KeyError):
        return None


def _secondary_nav(session, code, day, on_request):
    """副源只核同一份额同一净值日。缺数据不替换主源，冲突时上层保留上次可信快照。"""
    window = _secondary_window(session, code, day, day, on_request)
    return window[day][0] if window and len(window) == 1 and day in window else None


def _check_latest(session, code, prices, on_request):
    day = max(prices)
    other = _secondary_nav(session, code, day, on_request)
    if other is None or _same_price(Decimal(prices[day]), other):
        return
    logger.warning("香港基金同日单位净值不一致 %s %s", code, day)
    raise ValueError("同日单位净值冲突")


def _prices(session, row, *, history=False, on_request=None, secondary=True):
    size = _PAGE if history else _LATEST_ROWS
    prices = {}
    count = None
    previous = None
    deadline = time.monotonic() + 15
    for page in range(20):
        if time.monotonic() > deadline:
            raise ValueError("历史查询超时")
        rows, total = _fetch(session, dict(m="MethodJZ", action=2, hkfcode=row["HKFCODE"],
                                          pageindex=page, pagesize=size, date1="", date2=""), on_request)
        if not rows or len(rows) != min(size, total - page * size) or count not in (None, total):
            raise ValueError("净值分页不完整")
        count = total
        for raw in rows:
            if (not isinstance(raw, dict) or raw.get("FCODE") != row["FCODE"] or raw.get("HKFCODE") != row["HKFCODE"]
                    or raw.get("CURRENCY") not in ("元", "人民币")):
                raise ValueError("净值身份或币种不符")
            day = _day(raw.get("PDATE"))
            if previous and day >= previous:
                raise ValueError("净值日期重复或乱序")
            prices[day] = _nav(raw.get("NAV"))
            previous = day
        if not history or len(prices) == count:
            if secondary:
                _check_latest(session, row["FCODE"], prices, on_request)
            return prices
    raise ValueError("净值超出分页限制")


# ── 分红判据 ─────────────────────────────────────────────────────────────────

def _event_day(value, *, required):
    """登记日、发放日可能缺失，除息日和发放日还可能晚于今天（已公告未到）。只核格式。"""
    if value in (None, ""):
        if required:
            raise ValueError("分红日期缺失")
        return ""
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("分红日期格式错误")
    date.fromisoformat(value)
    return value


def _amount(value):
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError("每份分红无效") from None
    if isinstance(value, bool) or not amount.is_finite() or not 0 <= amount < 1000000:
        raise ValueError("每份分红无效")
    return format(amount, "f")


def _dividend_rows(rows, row):
    """主源分红表逐行核身份和币种 → [[登记日, 除息日, 发放日, 每份金额], ...]，按除息日升序。"""
    merged = {}
    seen = set()
    for raw in rows:
        # 份额身份必须逐行相符。上游个别分红行的币种留空：同一份额的分红只会是人民币，留空可接受；
        # 明确写了别的币种才整表拒收。
        if (not isinstance(raw, dict) or raw.get("FCODE") != row["FCODE"] or raw.get("HKFCODE") != row["HKFCODE"]
                or raw.get("CURRENCY") not in ("元", "人民币", "", None)):
            raise ValueError("分红身份或币种不符")
        ident = raw.get("EID") or raw.get("_id")
        if ident is not None:
            if ident in seen:
                continue    # 同一条记录重复返回
            seen.add(ident)
        if raw.get("EXDDATE") in (None, ""):
            continue        # 没有除息日的行放不到任何一天：跳过，副源若有对应台阶会让那几天存疑
        ex = _event_day(raw.get("EXDDATE"), required=True)
        amount = Decimal(_amount(raw.get("BONUS")))
        if amount <= 0:
            continue
        reg = _event_day(raw.get("REGDATE"), required=False)
        pay = _event_day(raw.get("ISSDATE"), required=False)
        if ex in merged:
            # 同一除息日的两条不同记录按两笔分派合计，登记日与发放日取先出现的一条。
            merged[ex][3] += amount
        else:
            merged[ex] = [reg, ex, pay, amount]
    return [[reg, ex, pay, format(amount, "f")] for reg, ex, pay, amount in (merged[k] for k in sorted(merged))]


def _checked_dividends(snap, row):
    """读盘判据与写入前相同。身份不符或内容损坏按没有缓存处理。"""
    events = snap.get("events")
    if snap.get("code") != row["FCODE"] or snap.get("key") != row["HKFCODE"] or not isinstance(events, list):
        return None
    checked = []
    try:
        for item in events:
            if not isinstance(item, list) or len(item) != 4 or not all(isinstance(v, str) for v in item):
                return None
            reg, ex, pay, amount = item
            if Decimal(_amount(amount)) <= 0:
                return None
            checked.append([_event_day(reg, required=False), _event_day(ex, required=True),
                            _event_day(pay, required=False), amount])
    except ValueError:
        return None
    days = [item[1] for item in checked]
    return checked if days == sorted(set(days)) else None


def _save_dividends(path, started, events, row):
    """较晚发出的响应优先。已核实的分红事件消失时等第二次独立取数一致才撤回。"""
    with config.state_file_lock(path):
        previous = _snapshot(path)
        if previous["ts"] > started:
            return _checked_dividends(previous, row)
        old = _checked_dividends(previous, row)
        result = {"ts": started, "code": row["FCODE"], "key": row["HKFCODE"], "events": events}
        removed = {item[1] for item in old or ()} - {item[1] for item in events}
        if removed:
            digest = hashlib.sha256(json.dumps(events, sort_keys=True).encode()).hexdigest()
            pending = previous.get("pending")
            observed = pending.get("ts") if isinstance(pending, dict) else None
            if not isinstance(observed, (int, float)) or not 0 < observed <= time.time():
                observed = 0
            if not observed or pending.get("digest") != digest or started - observed < _RETRY_SECONDS:
                if not observed or pending.get("digest") != digest:
                    previous["pending"] = {"ts": started, "digest": digest}
                    config.save_json_file(path, previous, mode=0o600)
                return old
            logger.warning("互认基金 %s 两次分红表一致，确认撤回 %s", row["FCODE"], sorted(removed))
        config.save_json_file(path, result, mode=0o600)
        return events


def dividends(session, row, on_request=None, *, refresh=True):
    """主源分红表，按份额落盘、跨进程共用。

    返回 [[登记日, 除息日, 发放日, 每份金额], ...]；从未取到或缓存超过保质期时返回 None，
    表示「无法判断有无分红」，与确实没有分红的空列表不同。``refresh=False`` 只读落盘结果。
    """
    code = row["FCODE"]
    path = config.DATA_DIR / "hk_mutual" / f"{code}.dividends.json"
    now = time.time()
    snap = _snapshot(path)
    cached = _checked_dividends(snap, row)
    age = now - snap["ts"]
    if cached is not None and not snap.get("pending") and age < _DIVIDEND_TTL:
        return cached
    usable = cached if cached is not None and age < _DIVIDEND_MAX_AGE else None
    retry = _dividend_retry.get(code)
    if not refresh or (retry and retry[0] == path and time.monotonic() < retry[1]):
        return usable
    try:
        rows, total = _fetch(session, dict(m="MethodJZ", action=3, hkfcode=row["HKFCODE"],
                                          pageindex=0, pagesize=_PAGE), on_request)
        if total != len(rows):
            raise ValueError("分红记录不完整")
        saved = _save_dividends(path, now, _dividend_rows(rows, row), row)
        if _snapshot(path).get("pending"):
            _dividend_retry[code] = (path, time.monotonic() + _RETRY_SECONDS)
        return saved
    except _ERRORS as exc:
        _dividend_retry[code] = (path, time.monotonic() + _RETRY_SECONDS)
        logger.warning("香港基金分红记录暂不可用 %s (%s)", code, type(exc).__name__)
        return usable


def _reading_unit(total):
    # 读数末尾的零可能被上游省掉：最粗按四位小数算，宁可多存疑也不放宽抵消。
    return Decimal(1).scaleb(min(total.as_tuple().exponent, -4))


def _dividend_judgement(days, gap, bonus, *, table=True, registrations=None):
    """对照两处来源 → (两边对得上的除息净值日集合, 存疑的净值日集合)。

    ``gap`` 为 {净值日: (副源累计净值 − 单价, 读数最小单位)}。
    台阶 = 副源累计分红在相邻两个**有读数**的净值日之间的变化；中间副源缺数的日子并进同一段，
    不让台阶藏在缺口里。累计分红不会减少：负台阶只有在舍入噪声幅度内（不超过读数最小单位的
    两倍）才是噪声，并抵消三个净值日内等幅的正台阶；超过这个幅度是异常，它和成对的正台阶都解释不了。
    主源分红与副源台阶按「可行配对」（金额相符；台阶不早于除息日前一个净值日、不晚于其后若干日）
    分成连通块：块内分红数与台阶数相等且能一一配上才算核实，否则块内分红都不认、台阶都解释不了，
    不在证据不足时替上游挑一个日期。
    解释不了的台阶说明有一笔主源没有的分红：除息日可能在台阶之前（副源晚记）到台阶次日
    （副源记在登记日）之间，这一整段都存疑。主源分红表不可用（``table=False``）时无从判断
    正台阶是否有对应分红，只把异常的负台阶计入存疑。
    """
    known = [index for index, day in enumerate(days) if day in gap]
    steps = []      # (台阶落定的净值日序号, 台阶大小, 上一个有读数的净值日序号, 噪声上限)
    for earlier, later in zip(known, known[1:]):
        (before, unit_a), (after, unit_b) = gap[days[earlier]], gap[days[later]]
        if after != before:
            steps.append((later, after - before, earlier, 2 * max(unit_a, unit_b)))
    taken, unexplained = set(), []
    for index, (later, size, _earlier, limit) in enumerate(steps):
        if size > 0 or index in taken:
            continue
        taken.add(index)
        partners = [other for other, step in enumerate(steps)
                    if other not in taken and step[1] == -size and abs(step[0] - later) <= 3]
        partner = min(partners, key=lambda other: abs(steps[other][0] - later), default=None)
        if partner is not None:
            taken.add(partner)
        if -size > limit:
            unexplained += [steps[i] for i in (index, partner) if i is not None]
    rises = [step for index, step in enumerate(steps) if index not in taken]
    matched = set()
    if table:
        def fits(day, step):
            target = days.index(day)
            later, size, earlier, _limit = step
            # 走势图有逐笔登记日期时，允许副源恰好记在更早的登记日。绝不改变现金归属日。
            registered = (registrations or {}).get(day)
            return ((later >= target - 1 or days[later] == registered)
                    and earlier < target + _DIVIDEND_MATCH_AFTER
                    and abs(size - bonus[day]) <= _DIVIDEND_MATCH)

        free_days, free_steps = set(bonus), set(range(len(rises)))
        while free_days or free_steps:
            # 逐个连通块：从一笔分红或一个台阶出发，把能互相配上的都收进来。
            frontier = [("day", free_days.pop())] if free_days else [("step", free_steps.pop())]
            block_days, block_steps = [], []
            while frontier:
                kind, item = frontier.pop()
                if kind == "day":
                    block_days.append(item)
                    found = [s for s in free_steps if fits(item, rises[s])]
                    free_steps.difference_update(found)
                    frontier += [("step", s) for s in found]
                else:
                    block_steps.append(item)
                    found = [d for d in free_days if fits(d, rises[item])]
                    free_days.difference_update(found)
                    frontier += [("day", d) for d in found]
            if len(block_days) == len(block_steps) <= _MATCH_BLOCK_MAX and any(
                    all(fits(day, rises[s]) for day, s in zip(block_days, order))
                    for order in permutations(block_steps)):
                matched.update(block_days)
            else:
                unexplained += [rises[s] for s in block_steps]
    doubtful = set()
    for later, _size, earlier, _limit in unexplained:
        first = max(0, earlier + 1 - _DIVIDEND_MATCH_AFTER)
        doubtful.update(days[first:later + 2])
    return matched, doubtful


def _judge(prices, events, secondary, *, registrations=None, inception=False, confirmed=()):
    """本次取到的证据逐日给出的新鲜结论 → (净值日升序, 主源每日分红, {净值日: 状态})。纯函数。

    状态按优先级：同日单价两处不一致（当天或前一天）或落在存疑范围 → dividend；主源分红表不可用或
    副源这天、前一天没有读数 → coverage；主源有分红却没配上 → 窗口最早两天（对应台阶可能落在窗口外）
    记 boundary，否则 dividend；只因是窗口最早两天 → boundary；其余 verified。最早一天恒为 boundary。
    """
    days = sorted(prices)
    bonus = {}
    for ex, amount in events or ():
        if days[0] < ex <= days[-1]:
            target = days[bisect_left(days, ex)]
            bonus[target] = bonus.get(target, Decimal(0)) + Decimal(amount)
    gap, conflict = {}, set()
    for day in days:
        item = (secondary or {}).get(day)
        if item is None:
            continue
        other, total = item
        if not _same_price(Decimal(prices[day]), other):
            conflict.add(day)
        elif total is not None:
            gap[day] = (total - other, _reading_unit(total))
    matched, doubtful = _dividend_judgement(days, gap, bonus, table=events is not None,
                                             registrations=registrations)
    states = {days[0]: "boundary"}
    for index in range(1, len(days)):
        day, previous = days[index], days[index - 1]
        if day in conflict or previous in conflict or day in doubtful:
            states[day] = "dividend"
        elif events is None or day not in gap or previous not in gap:
            # 副源这天或前一天没有读数时，主源分红配不上台阶也不算矛盾：台阶可能就藏在缺数里。
            states[day] = "coverage"
        elif day in bonus and day not in matched and day not in confirmed:
            states[day] = "boundary" if index <= 1 else "dividend"
        else:
            # 完整成立历史的首对单价没有更早台阶，双方齐备、分红已匹配才可用。
            states[day] = "boundary" if index <= 1 and not inception else "verified"
    return days, bonus, states


def _fact(days, prices, bonus, index):
    """某个净值日的可核对事实 [净值, 前值日, 前值, 每份分红]，全部是规范化字符串。"""
    day, previous = days[index], days[index - 1]
    paid = bonus.get(day)
    return [prices[day], previous, prices[previous], "0" if paid is None else format(paid, "f")]


def _same_fact(saved, fact, events) -> bool:
    """落盘结论说的还是不是本次取到的这笔事实：净值、前值日、前值都没变，主源分红金额也一致（分红表不可用时不比）。"""
    return saved[:3] == fact[:3] and (events is None or Decimal(saved[3]) == Decimal(fact[3]))


def official_rows(prices, events, secondary, known=None, *, registrations=None, inception=False, confirmed=()):
    """把核过身份的单位净值整理成与普通基金净值接口同形的记录（新 → 旧）。纯函数。

    ``prices`` 为 {净值日: 单位净值}；``events`` 为主源分红 [(除息日, 每份金额)]，无法判断时传
    None；``secondary`` 为副源 {净值日: (单位净值, 累计净值)}，没有覆盖时传 None；``known`` 为
    落盘的已核实结论 {净值日: [净值, 前值日, 前值, 每份分红]}。

    - ``DWJZ`` 始终来自主源。``LJJZ`` 留空：上游没有可靠的累计净值，不拿推算值冒充。
    - ``JZZZL`` 是含息涨幅 = (当日单价 + 当日除息的每份分红) ÷ 前一净值日单价 − 1，只在两处来源都
      说得通时给出（判据见 ``_judge``）。``FHFCZ`` / ``FHFCBZ`` 与普通基金同义：有值是当日每份现金分红，
      空串是核实过没有分红，缺键是没有证据。
    - 涨幅留空的记录带 ``PENDING``：``dividend`` 两处来源对不上，``coverage`` 证据没取全，
      ``boundary`` 只是被窗口边界挡住。后两种若落盘里同一天的净值、前值日、前值都没变，
      本次主源分红金额也与落盘一致（分红表不可用时不比），就按落盘结论给出已核实的行；
      ``dividend`` 的日子不沿用。窗口最早一天没有前值，始终作为最后一行只给单价。
    只有一个净值日时退回只含单价的记录，由调用方按仅单价处理。
    """
    days = sorted(prices)
    if len(days) < 2:
        return [{"FSRQ": day, "DWJZ": prices[day]} for day in reversed(days)]
    days, bonus, states = _judge(prices, events, secondary, registrations=registrations, inception=inception, confirmed=confirmed)
    rows = []
    for index in range(len(days) - 1, -1, -1):
        day, state = days[index], states[days[index]]
        record = {"FSRQ": day, "DWJZ": prices[day], "LJJZ": "", "JZZZL": ""}
        fact = _fact(days, prices, bonus, index) if index else None
        saved = (known or {}).get(day)
        if fact and state in ("coverage", "boundary") and saved is not None and _same_fact(saved, fact, events):
            state, fact = "verified", saved
        if state == "verified":
            nav, _base_day, base, paid = fact
            growth = ((Decimal(nav) + Decimal(paid)) / Decimal(base) - 1) * 100
            record["JZZZL"] = format(growth.quantize(_RATE_PLACES), "f")
            record["FHFCZ"] = "" if Decimal(paid) == 0 else paid
            record["FHFCBZ"] = ""
        else:
            record["PENDING"] = state
            if day in bonus:
                # 仅用于识别旧账已被明确推翻，未核实金额绝不作收益或学习标签。
                record["PENDING_BONUS"] = format(bonus[day], "f")
        rows.append(record)
    return rows


def evidence_after(known, prices, events, secondary):
    """本次新鲜判断更新后的已核实结论。纯函数，供主流程落盘。

    verified 的日子写入或覆盖，dividend 的日子作废。其余（证据不足、窗口边界）的日子，落盘结论和本次取到的事实
    仍是同一笔就不动；已经对不上的（净值或前值被修订，或主源分红表这次给出了不同的金额）同样作废：
    这一轮它本来就不会被沿用，留着的话，以后分红表过期、没法再比金额时会被重新拿出来，给出一笔已被推翻的涨幅。
    官方把某个净值日从列表里撤掉时（它晚于列表最早一天，却不在列表里），那一天的结论也作废：撤掉期间没法拿它和
    新的证据比，日后它回到列表要由两处来源重新核实，不能凭撤掉之前的结论直接给涨幅。比列表最早一天更早的是
    正常滚出去的历史，照旧保留。只留最近若干个净值日。
    """
    result = dict(known or {})
    if len(prices) >= 2:
        days, bonus, states = _judge(prices, events, secondary)
        for index, day in enumerate(days):
            if states[day] == "verified":
                result[day] = _fact(days, prices, bonus, index)
            elif states[day] == "dividend":
                result.pop(day, None)
            elif index and day in result and not _same_fact(result[day], _fact(days, prices, bonus, index), events):
                result.pop(day, None)
        listed = set(days)
        for day in [day for day in result if day > days[0] and day not in listed]:
            result.pop(day)
    return dict(sorted(result.items())[-_EVIDENCE_DAYS:])


def _evidence_path(row):
    return config.DATA_DIR / "hk_mutual" / f"{row['FCODE']}.evidence.json"


def _checked_evidence(snap, row):
    """读盘判据与写入前相同。身份不符或任何一项损坏都按没有落盘处理。"""
    days = snap.get("days")
    if snap.get("code") != row["FCODE"] or snap.get("key") != row["HKFCODE"] or not isinstance(days, dict):
        return {}
    try:
        for day, fact in days.items():
            if not isinstance(fact, list) or len(fact) != 4 or not all(isinstance(v, str) for v in fact):
                return {}
            nav, base_day, base, paid = fact
            if (_nav(nav) != nav or _nav(base) != base or _amount(paid) != paid
                    or not _day(base_day) < _day(day)):
                return {}
    except ValueError:
        return {}
    return dict(sorted(days.items()))


def _generation(snap):
    return snap.get("ts", 0), snap.get("seq", 0)


class _CommitReadError(ValueError):
    """仅包含本地文件名和固定原因，可供主流程和影子直接记录。"""


def _read_commit(path, now):
    """顺序记录只有确实不存在时才按空处理，读取失败不覆盖原件。"""
    try:
        with path.open("r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return {}
    except (ValueError, RecursionError) as exc:
        raise _CommitReadError(f"{path.name} 的 JSON 损坏，需核对备份") from exc
    except OSError as exc:
        raise _CommitReadError(f"{path.name} 读取失败（{type(exc).__name__}）") from exc
    if not isinstance(raw, dict):
        raise _CommitReadError(f"{path.name} 的顺序记录格式异常，需核对备份")
    ts, seq = _generation(raw)
    if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not 0 < ts < float("inf"):
        raise _CommitReadError(f"{path.name} 时间戳无效，需核对备份")
    if type(seq) is not int or seq < 0:
        raise _CommitReadError(f"{path.name} 取数序号无效，需核对备份")
    if ts > now:
        raise _CommitReadError(f"{path.name} 时间戳晚于当前时钟，待时钟追上后重试")
    return raw


def _begin_fetch(row):
    """短暂持有同一把跨进程锁登记取数顺序。新请求已开始时旧请求不能抢先提交，网络在锁外。"""
    path = _evidence_path(row)
    ticket = path.with_suffix(".request.json")
    with config.state_file_lock(path):
        now = time.time()
        latest = max(_generation(_read_commit(p, now)) for p in (ticket, path, _secondary_path(row)))
        seq = latest[1] + 1 if now == latest[0] else 0
        config.save_json_file(ticket, {"ts": now, "seq": seq}, mode=0o600)
        return now, seq


def _committed_days(row, evidence, secondary, now):
    # 副源文件内同时保存这次的逐日结论。它先原子落盘；若结论文件写失败或中途重启，
    # 读到较新的完整一组，不能从旧文件里复活被作废的记录。旧版副源文件只含 rows。
    if ("days" in secondary and _generation(secondary) > _generation(evidence)
            and (evidence.get("ts") or now - secondary["ts"] < _SECONDARY_SHARED)):
        return _checked_evidence(secondary, row)
    return _checked_evidence(evidence, row)


def _update_evidence(row, prices, events, window, generation):
    """同一份额的两个文件共用一个提交顺序；过期请求不得写其中任何一个。"""
    path = _evidence_path(row)
    with config.state_file_lock(path):
        now = time.time()
        ticket = _read_commit(path.with_suffix(".request.json"), now)
        snap = _read_commit(path, now)
        secondary = _read_commit(_secondary_path(row), now)
        if (generation != _generation(ticket)
                or generation <= max(_generation(snap), _generation(secondary))):
            raise ValueError("较晚的取数已开始，忽略旧响应")
        known = _committed_days(row, snap, secondary, now)
        days = evidence_after(known, prices, events, window)
        record = {"ts": generation[0], "seq": generation[1], "code": row["FCODE"],
                  "key": row["HKFCODE"], "days": days}
        # 随同一代证据保留滚出短窗口的逐日分红事实，不放回实时核验窗口。
        from core.mutual_cash import archive_before
        archive = archive_before(row, snap, secondary, known, days, prices, events)
        if archive:
            record["cash_archive"] = archive
        if window or days != known:
            # 空窗口不刷新副源有效期。没有新读数却作废了结论时，旧窗口也不能再替影子作证。
            rows = {day: [format(nav, "f"), None if total is None else format(total, "f")]
                    for day, (nav, total) in sorted((window or {}).items())}
            try:
                config.save_json_file(_secondary_path(row), {**record, "rows": rows}, mode=0o600)
            except OSError:
                # 一个文件不可写时另一个仍能记下撤销，影子不再读已经过时的副源。
                config.save_json_file(path, {**record, "discard_secondary": True}, mode=0o600)
                raise
        elif snap.get("discard_secondary") and _generation(snap) >= _generation(secondary):
            record["discard_secondary"] = True
        config.save_json_file(path, record, mode=0o600)
    return known


def _official(session, row, on_request, *, shadow=False):
    generation = None if shadow else _begin_fetch(row)
    prices = _prices(session, row, on_request=on_request, secondary=False)
    days = sorted(prices)
    if shadow:
        # 先读结论再读副源。并发提交时，副源中的同批结论可以完整接替旧版本。
        now = time.time()
        snap = _read_commit(_evidence_path(row), time.time())
        secondary = _read_commit(_secondary_path(row), time.time())
        if snap.get("discard_secondary") and _generation(snap) >= _generation(secondary):
            secondary = {}
        window = _read_secondary(row, now, secondary)
        known = _committed_days(row, snap, secondary, now)
    else:
        window = _secondary_window(session, row["FCODE"], days[0], days[-1], on_request)
    latest_other = (window or {}).get(days[-1])
    if latest_other is not None and not _same_price(Decimal(prices[days[-1]]), latest_other[0]):
        logger.warning("香港基金同日单位净值不一致 %s %s", row["FCODE"], days[-1])
        raise ValueError("同日单位净值冲突")
    events = dividends(session, row, on_request, refresh=not shadow)
    events = None if events is None else [(item[1], item[3]) for item in events]
    if not shadow:
        known = _update_evidence(row, prices, events, window, generation)
    return official_rows(prices, events, window, known)


def latest(session, code, on_request=None):
    row = catalog(session, on_request).get(code)
    if not row:
        return []
    try:
        return _official(session, row, on_request)
    except _CommitReadError as exc:
        logger.warning("香港基金 %s 暂停本次取数，%s", code, exc)
        return []
    except _ERRORS as exc:
        logger.warning("香港基金单位净值暂不可用 %s (%s)", code, type(exc).__name__)
        return []


def shadow_latest(session, code, on_request):
    """影子每枚令牌只访问主源一次。目录、副源窗口和分红表都读主轮落盘的结果，缺了或过期就只给单价。"""
    try:
        rows, _ = _local_catalog(config.DATA_DIR / "hk_mutual" / "catalog.json", time.time())
        if code not in rows:
            return []
        return _official(session, rows[code], on_request, shadow=True)
    except _CommitReadError as exc:
        logger.warning("香港基金 %s 影子核对中断，%s", code, exc)
        return []
    except _ERRORS:
        return []


def shadow_settlement_price(session, code, day, on_request):
    """影子不推进正式历史的撤日计数、不改重试退避。缺少新鲜快照时单独限速抓取。"""
    try:
        now = time.time()
        directory = config.DATA_DIR / "hk_mutual"
        rows, _ = _local_catalog(directory / "catalog.json", now)
        if code not in rows:
            return None
        row = rows[code]
        snap = _snapshot(directory / f"{code}.json")
        if snap.get("pending"):
            return None
        if 0 <= now - snap["ts"] < _HISTORY_TTL:
            prices = _checked_prices(snap, code, row["HKFCODE"])
        else:
            prices = _prices(session, row, history=True, on_request=on_request)
        return Decimal(prices[day]) if day in prices else None
    except _ERRORS:
        return None


def history(session, code, expected_date=None, expected_nav=None, *, on_request=None):
    """按份额合并查询。客户传入的校验值仅用于对照，不能连续触发全量请求。"""
    if not is_mutual(code) or code != code.strip():
        return {}, True
    rows = catalog(session, on_request) if on_request else catalog(session)
    if rows and code not in rows:
        return {}, True
    with _history_locks[int(code) % len(_history_locks)]:
        return _history(session, code, rows.get(code), expected_date, expected_nav, on_request=on_request)


def _history(session, code, row, expected_date, expected_nav, *, on_request=None):
    path = config.DATA_DIR / "hk_mutual" / f"{code}.json"
    prices = {}
    started = time.time()

    try:
        snap = _snapshot(path)
        key = row["HKFCODE"] if row else snap.get("key")
        if not isinstance(key, str) or not re.fullmatch(r"[0-9]{10}", key):
            return {}, True
        prices = _checked_prices(snap, code, key)
        if not row:
            # 目录过期且不可用。只读此前已逐行核验的同一份额，不用于新增、折算或刷新。
            disk = _snapshot(path.with_name("catalog.json"))
            known = _catalog_rows(disk.get("rows")).get(code)
            if disk.get("rows") and (not known or known["HKFCODE"] != key):
                return {}, True
            return prices, True
        age = started - snap["ts"]
        if prices and not snap.get("pending") and age < _HISTORY_TTL:
            if matches(prices, expected_date, expected_nav):
                return prices, False
            if age < _RETRY_SECONDS:
                return prices, True
        retry = _history_retry.get(code)
        if retry and retry[0] == path and time.monotonic() < retry[1]:
            return prices, True
        fresh = _prices(session, row, history=True, on_request=on_request)
        # 来源、份额和币种已由 _prices 核实。客户端版本只决定本次是否匹配，
        # 不得拒存完整新历史，也不得让其他用户的正常请求进入失败退避。
        saved = _save(path, started, fresh, code=code, key=key)
        prices = _checked_prices(saved, code, key)
        if saved.get("pending"):
            _history_retry[code] = (path, time.monotonic() + _RETRY_SECONDS)
            return prices, True
        return prices, not prices or not matches(prices, expected_date, expected_nav)
    except _ERRORS as exc:
        if not isinstance(exc, RequestDenied):
            _history_retry[code] = (path, time.monotonic() + _RETRY_SECONDS)
        logger.warning("香港基金历史净值暂不可用 %s (%s)", code, type(exc).__name__)
        return prices, True


def snapshot_prices(session, code, through):
    """资产历史只用已核实、无待确认撤日的单价。已覆盖目标日时复用落盘历史。"""
    if not is_mutual(code) or code != code.strip():
        return {}
    directory = config.DATA_DIR / "hk_mutual"
    rows, _ = _local_catalog(directory / "catalog.json", time.time())
    if code in rows:
        snap = _snapshot(directory / f"{code}.json")
        if not snap.get("pending"):
            prices = _checked_prices(snap, code, rows[code]["HKFCODE"])
            if prices and max(prices) >= through:
                return prices
    prices, stale = history(session, code)
    return {} if stale else prices


def matches(prices, day, nav):
    if not day or not nav:
        return True
    try:
        return day in prices and Decimal(prices[day]) == Decimal(_nav(nav))
    except ValueError:
        return False

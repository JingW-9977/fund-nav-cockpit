"""天天基金香港互认基金。仅接人民币份额的单位净值，不提供复权收益或结算证据。

目录按内地份额代码绑定香港编号和币种。最新官净随 monitor 的 actual 事务续接，
走势图按份额保存完整分页结果，保留上游滚动窗口以前的历史，窗口内撤日需二次确认。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path
from threading import Lock

import requests

from core import config
from core.mutual_identity import _day, _nav, is_mutual, verified_actual as verified_actual
from core.timeutil import today_bjt

logger = logging.getLogger(__name__)
_URL = "https://overseas.1234567.com.cn/overseasapi/OpenApiHander.ashx"
_HEADERS = {**config.HEADERS, "Referer": "https://overseas.1234567.com.cn/"}
_PAGE = 500
_CATALOG_TTL = 900
_HISTORY_TTL = 300
_RETRY_SECONDS = 60
_catalog_lock = Lock()
_catalog_memory = None
_catalog_retry = None
_history_locks = tuple(Lock() for _ in range(32))
_history_retry: dict[str, tuple[Path, float]] = {}
_ERRORS = (requests.RequestException, ValueError, OSError, RuntimeError, ArithmeticError)


def _fetch(session, params, on_request=None):
    if on_request is not None and not on_request():
        raise ValueError("本轮无请求额度")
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




def search_item(row):
    if not row or row.get("CURRENCY") != "人民币":
        return None
    item = {"code": row["FCODE"], "name": row["SHORTNAME"].strip(), "category": "香港互认基金 · 人民币"}
    try:
        item.update(nav_date=_day(row.get("JZRQ")), nav=_nav(row.get("NAV")))
    except ValueError:
        # 目录新收录的份额可能还没有净值，不能拿空值或 0 折算份额。
        pass
    return item


def _secondary_nav(session, code, day, on_request):
    """新浪只核同一份额同一净值日。缺数据不替换主源，冲突时上层保留上次可信快照。"""
    if on_request is not None and not on_request():
        return None
    try:
        response = session.get(
            "https://stock.finance.sina.com.cn/fundInfo/api/openapi.php/CaihuiFundInfoService.getNav",
            params={"symbol": code, "datefrom": day, "dateto": day, "page": 1},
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
        if str(data["total_num"]) != "1" or len(data["data"]) != 1:
            return None
        item = data["data"][0]
        if item["fbrq"] not in (day, day + " 00:00:00"):
            return None
        return Decimal(_nav(item["jjjz"]))
    except (requests.RequestException, ValueError, KeyError, TypeError, IndexError):
        return None


def _check_latest(session, code, prices, on_request):
    day = max(prices)
    price = Decimal(prices[day])
    other = _secondary_nav(session, code, day, on_request)
    if other is None:
        return
    # 对方有些高单价份额只保留三位小数。仅允许三位舍入误差，始终保留主源精度。
    if price == other or (other == other.quantize(Decimal("0.001")) and abs(price - other) <= Decimal("0.0005")):
        return
    logger.warning("香港基金同日单位净值不一致 %s %s", code, day)
    raise ValueError("同日单位净值冲突")


def _prices(session, row, *, history=False, on_request=None, secondary=True):
    size = _PAGE if history else 20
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


def latest(session, code, on_request=None):
    row = catalog(session, on_request).get(code)
    if not row:
        return []
    try:
        prices = _prices(session, row, on_request=on_request)
        # NAVCHGRT 在不同份额上有时含息、有时除息。只把已验证的单价交给官净流。
        return [{"FSRQ": day, "DWJZ": nav} for day, nav in prices.items()]
    except _ERRORS as exc:
        logger.warning("香港基金单位净值暂不可用 %s (%s)", code, type(exc).__name__)
        return []


def shadow_latest(session, code, on_request):
    """影子每枚令牌最多访问一次主源，目录未预热或过期就跳过。"""
    try:
        rows, _ = _local_catalog(config.DATA_DIR / "hk_mutual" / "catalog.json", time.time())
        if code not in rows:
            return []
        prices = _prices(session, rows[code], on_request=on_request, secondary=False)
        return [{"FSRQ": day, "DWJZ": nav} for day, nav in prices.items()]
    except _ERRORS:
        return []


def history(session, code, expected_date=None, expected_nav=None):
    """按份额合并查询。客户传入的校验值仅用于对照，不能连续触发全量请求。"""
    if not is_mutual(code) or code != code.strip():
        return {}, True
    rows = catalog(session)
    if rows and code not in rows:
        return {}, True
    with _history_locks[int(code) % len(_history_locks)]:
        return _history(session, code, rows.get(code), expected_date, expected_nav)


def _history(session, code, row, expected_date, expected_nav):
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
        fresh = _prices(session, row, history=True)
        # 来源、份额和币种已由 _prices 核实。客户端版本只决定本次是否匹配，
        # 不得拒存完整新历史，也不得让其他用户的正常请求进入失败退避。
        saved = _save(path, started, fresh, code=code, key=key)
        prices = _checked_prices(saved, code, key)
        if saved.get("pending"):
            _history_retry[code] = (path, time.monotonic() + _RETRY_SECONDS)
            return prices, True
        return prices, not prices or not matches(prices, expected_date, expected_nav)
    except _ERRORS as exc:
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

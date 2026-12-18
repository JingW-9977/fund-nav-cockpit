"""天天基金香港互认基金。仅接人民币份额的单位净值，不提供复权收益或结算证据。

目录按内地份额代码绑定香港编号和币种。最新官净随 monitor 的 actual 事务续接，
走势图另存完整分页快照；只在同一编号、没有丢日且请求未被更新请求超越时替换。
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping
from datetime import date
from decimal import Decimal
from pathlib import Path

import requests

from core import config
from core.timeutil import today_bjt

logger = logging.getLogger(__name__)
_URL = "https://overseas.1234567.com.cn/overseasapi/OpenApiHander.ashx"
_HEADERS = {**config.HEADERS, "Referer": "https://overseas.1234567.com.cn/"}
_PAGE = 500
_CATALOG_TTL = 900
_HISTORY_TTL = 300
_ERRORS = (requests.RequestException, ValueError, OSError, RuntimeError, ArithmeticError)


def is_mutual(code) -> bool:
    """前缀只用来分流。是否人民币必须另查目录。"""
    return isinstance(code, str) and re.fullmatch(r"968[0-9]{3}", code.strip()) is not None


def verified_actual(code, actual):
    """互认份额只用新取数路径核验过身份的价格；旧缓存留存但不用于计算。"""
    if not is_mutual(code):
        return actual
    if not isinstance(actual, Mapping) or actual.get("nav_only") is not True:
        return None
    try:
        _day(actual.get("date"))
        _nav(actual.get("nav"))
    except ValueError:
        return None
    return actual


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("净值日格式错误")
    if not date(1990, 1, 1) <= date.fromisoformat(value) <= today_bjt():
        raise ValueError("净值日越界")
    return value


def _nav(value):
    raw = str(value)
    if not re.fullmatch(r"[0-9]{1,8}(?:\.[0-9]{1,10})?", raw) or Decimal(raw) <= 0:
        raise ValueError("单位净值无效")
    return raw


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
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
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


def _save(path, started, rows, **identity):
    # 不持文件锁等待网络。晚返回的旧请求绝不覆盖先落盘的新结果。
    with config.state_file_lock(path):
        previous = _snapshot(path)
        if previous["ts"] > started:
            return previous
        old = previous.get("rows")
        if identity and isinstance(old, dict) and all(previous.get(k) == v for k, v in identity.items()):
            if old.keys() - rows.keys():
                raise ValueError("历史快照缺少原有净值日")
        result = {"ts": started, "rows": rows, **identity}
        config.save_json_file(path, result, mode=0o600)
        return result


def _catalog_rows(rows):
    seen = set()
    result = {}
    if not isinstance(rows, list):
        raise ValueError("目录结构错误")
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("目录行错误")
        code, key = row.get("FCODE"), row.get("HKFCODE")
        if not is_mutual(code) or code != code.strip() or not isinstance(key, str) or not re.fullmatch(r"[0-9]{10}", key):
            raise ValueError("互认份额编号错误")
        if key in seen or code in result:
            raise ValueError("互认份额编号重复")
        seen.add(key)
        name = row.get("SHORTNAME")
        if not isinstance(name, str) or not 0 < len(name.strip()) <= 100 or re.search(r"[\x00-\x1f<>]", name):
            raise ValueError("互认份额名称错误")
        result[code] = row
    return {code: row for code, row in result.items() if row.get("CURRENCY") == "人民币"}


def catalog(session, on_request=None):
    """目录失败不放行未知币种。已保存的目录可短时续用，净值仍须另核双编号。"""
    path = config.DATA_DIR / "hk_mutual" / "catalog.json"
    cached = {}
    started = time.time()
    try:
        snap = _snapshot(path)
        age = started - snap["ts"]
        if age < 86400 and snap.get("rows"):
            cached = _catalog_rows(snap["rows"])
            if age < _CATALOG_TTL:
                return cached
        day = today_bjt().isoformat()
        rows, total = _fetch(session, dict(m="MethodFundList", action=1, pageindex=0, pagesize=5000,
                                          dy=1, date1=day, date2=day, sortfield="Y", sorttype=-1, isbuy=0),
                            on_request)
        if not rows or total != len(rows) or not _catalog_rows(rows):
            raise ValueError("目录不完整")
        return _catalog_rows(_save(path, started, rows)["rows"])
    except _ERRORS as exc:
        logger.warning("香港基金目录暂不可用 (%s)", type(exc).__name__)
        return cached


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


def _prices(session, row, *, history=False, on_request=None):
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
            if (raw.get("FCODE") != row["FCODE"] or raw.get("HKFCODE") != row["HKFCODE"]
                    or raw.get("CURRENCY") not in ("元", "人民币")):
                raise ValueError("净值身份或币种不符")
            day = _day(raw.get("PDATE"))
            if previous and day >= previous:
                raise ValueError("净值日期重复或乱序")
            prices[day] = _nav(raw.get("NAV"))
            previous = day
        if not history or len(prices) == count:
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


def history(session, code, expected_date=None, expected_nav=None):
    """返回升序单位净值、是否刷新失败。没有完整的新快照时只回读同一份额的历史。"""
    row = catalog(session).get(code)
    if not row:
        return {}, True
    key = row["HKFCODE"]
    path = config.DATA_DIR / "hk_mutual" / f"{code}.json"
    prices = {}
    started = time.time()

    def checked(snap):
        if snap.get("code") != code or snap.get("key") != key or not isinstance(snap.get("rows"), dict):
            return {}
        return dict(sorted((_day(day), _nav(value)) for day, value in snap["rows"].items()))

    try:
        snap = _snapshot(path)
        prices = checked(snap)
        age = started - snap["ts"]
        if prices and age < _HISTORY_TTL and (
            age < 60 or matches(prices, expected_date, expected_nav)
        ):
            return prices, False
        fresh = _prices(session, row, history=True)
        if not matches(fresh, expected_date, expected_nav):
            return prices or dict(sorted(fresh.items())), True
        return checked(_save(path, started, fresh, code=code, key=key)), False
    except _ERRORS as exc:
        logger.warning("香港基金历史净值暂不可用 %s (%s)", code, type(exc).__name__)
        return prices, True


def matches(prices, day, nav):
    if not day or not nav:
        return True
    try:
        return day in prices and Decimal(prices[day]) == Decimal(_nav(nav))
    except ValueError:
        return False

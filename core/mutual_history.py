"""互认人民币份额的历史含息收益。与实时净值共用分红判据，不把待核单价差当收益。

主源历史仍按份额、香港编号和币种核验。副源每页最多四十条，按自然月分片，
先取最近月份；预算用完时保留已完成分片，后续请求（含重启后）继续取未覆盖的月份。
历史请求不改动实时流程的证据文件或入账状态。实收分红另由账户凭据确认。
"""
from __future__ import annotations

import logging
import time
from bisect import bisect_left
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from threading import Lock

from core import config, hk_mutual as hk
from core.valuation.regions import is_mutual_dealing_day

logger = logging.getLogger(__name__)
_locks = tuple(Lock() for _ in range(32))
_retry = {}  # 仅限流，分片本身跨进程持久化



def _month_window(session, row, days, deadline, cache_only):
    """只在发请求前后读写一次分片，先发后到的响应不能盖掉新证据。"""
    code = row["FCODE"]
    month = days[0][:7]
    path = config.DATA_DIR / "hk_mutual" / f"{code}.returns.{month}.json"
    started = time.time()
    previous = hk._snapshot(path)
    cached = hk._read_secondary(row, started, previous)
    recent = (hk.today_bjt() - date.fromisoformat(days[-1])).days <= 45
    ttl = hk._HISTORY_TTL if recent else 7 * 86400
    if cached is not None and not all(day in cached and cached[day][1] is not None for day in days):
        ttl = hk._RETRY_SECONDS
    if (cache_only or time.monotonic() >= deadline or time.monotonic() < _retry.get(path, 0)
            or cached is not None and started - previous["ts"] < ttl):
        return (cached or {}), previous["ts"]
    fresh = hk._secondary_window(session, code, days[0], days[-1], None)
    if not fresh:
        _retry[path] = time.monotonic() + hk._RETRY_SECONDS
        return (cached or {}), previous["ts"]
    _retry.pop(path, None)
    payload = {
        "code": code, "key": row["HKFCODE"], "ts": started,
        "rows": {d: [format(nav, "f"), None if total is None else format(total, "f")]
                 for d, (nav, total) in fresh.items()},
    }
    try:
        with config.state_file_lock(path):
            latest = hk._snapshot(path)
            if latest["ts"] >= started:
                return (hk._read_secondary(row, time.time(), latest) or {}), latest["ts"]
            config.save_json_file(path, payload, mode=0o600)
    except OSError as exc:
        logger.warning("互认历史副源缓存写入失败 %s %s (%s)", code, month, type(exc).__name__)
    return fresh, started


def _skipped_day(before, after):
    """相邻单价之间若缺了已知的互认交易日，则不把整段变化挂到后一日。"""
    day = date.fromisoformat(before) + timedelta(days=1)
    end = date.fromisoformat(after)
    while day < end:
        if is_mutual_dealing_day(day) is True:
            return True
        day += timedelta(days=1)
    return False


def _assemble(session, row, prices, start, cache_only, deadline):
    days = sorted(prices)
    if len(days) < 3:
        return []
    # 起点前保留完整月份和判据所需上下文，以免窄窗口覆盖宽窗口的已取分片。
    offset = max(0, bisect_left(days, start) - hk._DIVIDEND_MATCH_AFTER - 3) if start else 0
    selected = {day: prices[day] for day in days if day[:7] >= days[offset][:7]}
    code = row["FCODE"]
    months = defaultdict(list)
    for day in selected:
        months[day[:7]].append(day)
    window, timestamps = {}, {}
    for month in reversed(months):
        part, timestamps[month] = _month_window(session, row, months[month], deadline, cache_only)
        window.update(part)
    events = hk.dividends(session, row, refresh=not cache_only and time.monotonic() < deadline)
    cash = None if events is None else [(item[1], item[3]) for item in events]
    # 不从历史取数反写主流程。新鲜实时窗口内，较新证据优先；明确作废的副源不得复活。
    now = time.time()
    evidence = hk._read_commit(hk._evidence_path(row), now)
    secondary = hk._read_commit(hk._secondary_path(row), time.time())
    known = hk._committed_days(row, evidence, secondary, now)
    if evidence.get("discard_secondary") and hk._generation(evidence) >= hk._generation(secondary):
        return []
    recent = hk._read_secondary(row, time.time(), secondary)
    if recent is not None:
        # 主流程近期证据可能已经推翻旧结论。按请求开始时刻选择同一份额较新的一侧。
        # 覆盖区间内未返回的日期也不能再从旧副本补回。
        floor = min(recent) if recent else days[-hk._LATEST_ROWS:][0]
        for day in selected:
            if day >= floor and timestamps[day[:7]] <= secondary["ts"]:
                if day in recent:
                    window[day] = recent[day]
                else:
                    window.pop(day, None)
    rows = hk.official_rows(selected, cash, window, known)
    for current, previous in zip(rows, rows[1:]):
        if _skipped_day(previous["FSRQ"], current["FSRQ"]):
            current.update(PENDING="coverage", JZZZL="")
            current.pop("FHFCZ", None)
            current.pop("FHFCBZ", None)
    for item in rows:
        item["_mutual_code"] = code
        item.pop("PENDING_BONUS", None)
    return rows


def records(session, code, *, start=None, expected_date=None, expected_nav=None, cache_only=False, deadline=None):
    """按净值日降序返回含息事实及待核标记；不接受旧版的普通基金历史缓存。"""
    if not hk.is_mutual(code) or code != code.strip():
        return []
    if isinstance(start, date):
        start = start.isoformat()
    if deadline is None:
        deadline = time.monotonic() + 8
    directory = config.DATA_DIR / "hk_mutual"
    try:
        if not cache_only:
            if time.monotonic() >= deadline:
                return []
            prices, stale = hk.history(session, code, expected_date, expected_nav,
                                       on_request=lambda: time.monotonic() < deadline)
            if stale or not prices:
                return []
        rows, _ = hk._local_catalog(directory / "catalog.json", time.time())
        row = rows.get(code)
        if not row:
            return []
        snap = hk._snapshot(directory / f"{code}.json")
        saved = hk._checked_prices(snap, code, row["HKFCODE"])
        if not saved or snap.get("pending") or not hk.matches(saved, expected_date, expected_nav):
            return []
        if not cache_only and saved != prices:
            return []
        if cache_only:
            data = _assemble(session, row, saved, start, True, deadline)
        else:
            with _locks[int(code) % len(_locks)]:
                data = _assemble(session, row, saved, start, False, deadline)
        # 历史可能在等待副源时被另一进程修订；前值和分红不能来自两个版本。
        current, _ = hk._local_catalog(directory / "catalog.json", time.time())
        if (hk._snapshot(directory / f"{code}.json") != snap
                or current.get(code, {}).get("HKFCODE") != row["HKFCODE"]):
            return []
        return data
    except hk._ERRORS as exc:
        logger.warning("互认历史收益暂不可用 %s (%s)", code, type(exc).__name__)
        return []


def verified_dividends(session, code, since, through, *, cache_only=True, expected_nav=None):
    """返回 (since, through] 内逐净值日已核实的每份分红；缺端点或待核返回 None。"""
    if (not isinstance(since, str) or not isinstance(through, str) or since > through):
        return None
    rows = records(session, code, start=since, cache_only=cache_only)
    days = {r["FSRQ"]: r["DWJZ"] for r in rows}
    if since not in days or through not in days:
        return None
    if expected_nav is not None:
        try:
            if Decimal(days[through]) != Decimal(hk._nav(expected_nav)):
                return None
        except (ValueError, ArithmeticError, TypeError):
            return None
    cash = {}
    for r in rows:
        if since < r["FSRQ"] <= through:
            if "FHFCZ" not in r or r.get("PENDING"):
                return None
            cash[r["FSRQ"]] = Decimal(r["FHFCZ"] or "0")
    return cash


def total_return_series(rows, code):
    """分段复权。每个待核日保留单价作为下一段起点，段与段之间不能做比值。"""
    if not hk.is_mutual(code) or any(r.get("_mutual_code") != code for r in rows):
        return []
    result = []
    wealth = Decimal(1)
    prior = None
    segment = 0
    try:
        for r in sorted(rows, key=lambda r: r["FSRQ"]):
            day = hk._day(r["FSRQ"])
            nav = Decimal(hk._nav(r["DWJZ"]))
            if result and day <= result[-1]["date"]:
                return []
            cash = rate = None
            if prior is not None:
                if "FHFCZ" not in r or r.get("PENDING") or not r.get("JZZZL"):
                    segment += 1
                    wealth = Decimal(1)
                else:
                    cash = Decimal(hk._amount(r["FHFCZ"] or "0"))
                    factor = (nav + cash) / prior
                    rate = (factor - 1) * 100
                    if rate.quantize(hk._RATE_PLACES) != Decimal(r["JZZZL"]):
                        return []
                    wealth *= factor
            result.append({
                "date": day, "nav": nav, "_nav_decimal": nav, "wealth": wealth,
                "daily_return_pct": round(rate, 6) if rate is not None else None,
                "_event": "cash_dividend" if cash else None, "_cash_dividend": cash,
                "_share_multiplier": None, "_segment": segment,
            })
            prior = nav
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return []
    return result


def chart_view(rows, code, points, target):
    """保留整段单价和各日独立含息涨幅，累计曲线仅画最新一段连续事实。"""
    series = total_return_series(rows, code)
    if not series:
        return None
    in_range = [p for p in series if p["date"] >= points[0]["date"]]
    if [(p["date"], p["nav"]) for p in in_range] != [(p["date"], p["nav"]) for p in points]:
        return None
    raw = [{"date": p["date"], "nav": p["nav"], "daily_return_pct": p["daily_return_pct"]} for p in in_range]
    last = next((i for i in range(len(in_range) - 1, 0, -1)
                 if in_range[i]["daily_return_pct"] is not None), None)
    if last is None:
        return None
    segment = in_range[last]["_segment"]
    selected = [p for p in in_range if p["_segment"] == segment]
    first = selected[0]
    start, end = first["date"], selected[-1]["date"]
    result = []
    for p in selected:
        growth = (p["wealth"] / first["wealth"] - 1) * 100
        result.append({"date": p["date"], "nav": p["nav"],
                       "daily_return_pct": p["daily_return_pct"] if result else None,
                       "return_pct": round(float(growth), 6)})
    return {
        "nav_only": False, "raw_nav_list": raw, "nav_list": result, "count": len(result),
        "date_range": f"{start} ~ {end}", "history_refresh_failed": False,
        "official_revision_matched": True,
        "unverified_count": sum(p["daily_return_pct"] is None for p in in_range[1:]),
        "period_complete": len(selected) == len(in_range) and (not target or start <= target.isoformat()),
    }


_REFERENCE_NAMES = {
    "usNDX": "纳斯达克 100", "usINX": "标普 500", "usIXIC": "纳斯达克综合", "usDJI": "道琼斯工业",
    "hkHSI": "恒生指数", "hkHSTECH": "恒生科技", "hkHSCEI": "恒生国企", "hkHSF": "恒生金融",
}


def reference_history(session, code, start, end):
    """登记的价格参照，仅供同日比较；均值、撤销或未知标的不画对照线。"""
    from core import anchor_overrides
    from core.valuation.mutual_sessions import JOINT

    entry = anchor_overrides.get_override(code) or {}
    anchor = entry.get("anchor")
    if not config.is_valid_anchor(anchor) or anchor_overrides.is_restore_auto(entry):
        return None
    if config.is_domestic_qt(anchor):
        if entry.get("mutual_alignment") != JOINT:
            return None
        name = f"登记参照 {anchor}"
    elif anchor in _REFERENCE_NAMES:
        name = _REFERENCE_NAMES[anchor]
    else:
        return None
    symbol = "us." + anchor[2:] if anchor.startswith("us") else anchor
    points = {}
    deadline = time.monotonic() + 6
    try:
        for year in range(int(start[:4]), int(end[:4]) + 1, 2):
            if time.monotonic() >= deadline:
                return None
            lo, hi = max(start, f"{year}-01-01"), min(end, f"{year + 1}-12-31")
            response = session.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                                   params={"param": f"{symbol},day,{lo},{hi},640,qfq"},
                                   timeout=3, allow_redirects=False)
            if response.status_code != 200 or len(response.content) > 512 * 1024:
                return None
            data = response.json(parse_float=str)["data"][symbol]
            raw = data.get("day") or data.get("qfqday")
            if not isinstance(raw, list) or len(raw) > 640:
                return None
            for item in raw:
                day = hk._day(item[0])
                if lo <= day <= hi:
                    if day in points:
                        return None
                    points[day] = Decimal(hk._nav(item[2]))
    except (hk.requests.RequestException, ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError):
        return None
    if len(points) < 2:
        return None
    return {"code": anchor, "name": name,
            "points": [{"date": day, "close": points[day]} for day in sorted(points)]}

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
from decimal import Decimal, ROUND_HALF_UP
from threading import Lock

from core import config, hk_mutual as hk, mutual_chart_reports
from core.valuation.regions import is_mutual_dealing_day

logger = logging.getLogger(__name__)
_locks = tuple(Lock() for _ in range(32))
_retry = {}  # 仅限流，分片本身跨进程持久化



def _month_window(session, row, days, deadline, cache_only, progress=None):
    """只在发请求前后读写一次分片，先发后到的响应不能盖掉新证据。"""
    code = row["FCODE"]
    month = days[0][:7]
    path = config.DATA_DIR / "hk_mutual" / f"{code}.returns.{month}.json"
    started = time.time()
    previous = hk._snapshot(path)
    cached = hk._read_secondary(row, started, previous)
    recent = (hk.today_bjt() - date.fromisoformat(days[-1])).days <= 45
    ttl = hk._HISTORY_TTL if recent else 7 * 86400
    # 已成功查过但缺数据的老月份每天再核，近期按五分钟复核。只给走势延长间隔。
    gap_ttl = hk._HISTORY_TTL if recent else 86400
    empty = previous.get("chart_empty")
    if (progress is not None and isinstance(empty, dict) and empty.get("code") == code
            and empty.get("key") == row["HKFCODE"] and empty.get("days") == days
            and isinstance(empty.get("ts"), (int, float)) and 0 <= started - empty["ts"] < gap_ttl):
        return (cached or {}), previous["ts"]
    if cached is not None and not all(day in cached and cached[day][1] is not None for day in days):
        queried = previous.get("chart_days") == days or all(day in cached for day in days)
        ttl = gap_ttl if progress is not None and queried else hk._RETRY_SECONDS
    if (cache_only or time.monotonic() < _retry.get(path, 0)
            or cached is not None and started - previous["ts"] < ttl):
        return (cached or {}), previous["ts"]
    if time.monotonic() >= deadline or (progress is not None and progress["months"] >= 10):
        if progress is not None:
            progress["remaining"] += 1
            progress["pending_months"] = progress.get("pending_months", 0) + 1
        return (cached or {}), previous["ts"]
    if progress is not None:
        # 取数前先在跨进程锁内预约。失败、进程退出都只等一分钟，旧分片原样保留。
        with config.state_file_lock(path):
            latest = hk._snapshot(path)
            if latest != previous:
                return (hk._read_secondary(row, time.time(), latest) or {}), latest["ts"]
            attempt = latest.get("chart_attempt")
            if (isinstance(attempt, (float, int)) and 0 <= started - attempt < hk._RETRY_SECONDS
                    and latest.get("chart_key") == row["HKFCODE"]):
                return (cached or {}), previous["ts"]
            config.save_json_file(path, {**latest, "chart_attempt": started, "chart_key": row["HKFCODE"]},
                                  mode=0o600)
        progress["months"] += 1
    fresh = hk._secondary_window(session, code, days[0], days[-1], None)
    if fresh is None or (not fresh and progress is None):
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
            if latest["ts"] >= started or (isinstance(latest.get("chart_attempt"), (int, float))
                                            and latest["chart_attempt"] > started):
                return (hk._read_secondary(row, time.time(), latest) or {}), latest["ts"]
            if progress is not None:
                if not fresh:
                    # 已核身份的完整空响应不等于网络失败，也不能抹掉旧分片或给旧数据续期。
                    marker = dict(code=code, key=row["HKFCODE"], days=days, ts=started)
                    config.save_json_file(path, {**latest, "chart_empty": marker}, mode=0o600)
                    return (cached or {}), previous["ts"]
                payload["chart_days"] = days
            config.save_json_file(path, payload, mode=0o600)
    except OSError as exc:
        logger.warning("互认历史副源缓存写入失败 %s %s (%s)", code, month, type(exc).__name__)
    return (fresh, started) if fresh else (cached or {}, previous["ts"])


def _skipped_day(before, after, secondary=None):
    """相邻单价之间若缺了已知的互认交易日，则不把整段变化挂到后一日。"""
    day = date.fromisoformat(before) + timedelta(days=1)
    end = date.fromisoformat(after)
    while day < end:
        trading = is_mutual_dealing_day(day)
        if trading is True or (trading is None and secondary and day.isoformat() in secondary):
            return True
        day += timedelta(days=1)
    return False


def _chart_precision(days, prices, window):
    """仅修复明确的三位单价舍入。两边原始差额必须完全一致，中间累计净值也要逐位吻合。"""
    checked = dict(window)
    for before, day, after in zip(days, days[1:], days[2:]):
        value = window.get(day)
        if not value or value[1] is None:
            continue
        nav, total = value
        primary = Decimal(prices[day])
        if nav == primary or nav != primary.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP):
            continue
        for neighbour in (before, after):
            pair = window.get(neighbour)
            if (not pair or pair[1] is None or pair[0] != Decimal(prices[neighbour])
                    or pair[1] - pair[0] != total - primary):
                break
        else:
            checked[day] = (primary, total)
    return checked


def _chart_rows(session, row, prices, events, window, known, inception, deadline, progress):
    """只在历史图内交叉核对。新补的除息记录不能进入实时学习、持有收益或账户账本。"""
    days = sorted(prices)
    window = _chart_precision(days, prices, window)
    primary = {ex: amount for _, ex, _, amount in events}
    registrations = {}
    for reg, ex, _, _ in events:
        if reg and reg in prices and reg < ex <= days[-1]:
            registrations[days[bisect_left(days, ex)]] = reg
    options = dict(registrations=registrations, inception=inception)
    rows = hk.official_rows(prices, primary.items(), window, known, **options)
    # 副源台阶很小也可能是真分红。主表无记录时再查年报，仍要通过原来的金额和日期配对。
    doubtful = {r["FSRQ"] for r in rows if r.get("PENDING") == "dividend"}
    years = {int(day[:4]) for day in doubtful}
    reports = {}
    for year in sorted(years, reverse=True):
        reports.update(mutual_chart_reports.payments(session, row, year, deadline, progress))
    if not reports:
        return rows

    conflicts, confirmed = set(), set()
    for ex, amount in reports.items():
        if not days[0] < ex <= days[-1]:
            continue
        target = days[bisect_left(days, ex)]
        if ex not in primary:
            # 年报里的其他日期（例如报告更正前的旧日期）不能凭空再增加一笔。
            if target in doubtful:
                primary[ex] = amount
        elif Decimal(primary[ex]) != Decimal(amount):
            conflicts.add(target)
        else:
            # 年报与主表逐笔相同，副源可能漏记。只有相邻单价一致、累计差不变时才补足该日。
            prior = days[bisect_left(days, ex) - 1]
            a, b = window.get(prior), window.get(target)
            if a and b and a[1] is not None and b[1] is not None and a[1] - a[0] == b[1] - b[0]:
                confirmed.add(target)
    rows = hk.official_rows(prices, primary.items(), window, known, confirmed=confirmed, **options)
    for item in rows:
        if item["FSRQ"] in conflicts:
            item.update(PENDING="dividend", JZZZL="")
            item.pop("FHFCZ", None)
            item.pop("FHFCBZ", None)
    return rows


def _assemble(session, row, prices, start, cache_only, deadline, progress=None):
    days = sorted(prices)
    if len(days) < (2 if progress is not None else 3):
        return []
    # 起点前保留完整月份和判据所需上下文，以免窄窗口覆盖宽窗口的已取分片。
    offset = max(0, bisect_left(days, start) - hk._DIVIDEND_MATCH_AFTER - 3) if start else 0
    selected = {day: prices[day] for day in days if day[:7] >= days[offset][:7]}
    code = row["FCODE"]
    months = defaultdict(list)
    for day in selected:
        months[day[:7]].append(day)
    window, timestamps = {}, {}
    order = list(reversed(months))
    if progress is not None:
        # 优先从未尝试过的月份，避免反复重试永久缺数的近期月份而饿死远期。
        directory = config.DATA_DIR / "hk_mutual"
        order.sort(key=lambda month: (directory / f"{code}.returns.{month}.json").exists())
        events = hk.dividends(session, row, refresh=time.monotonic() < deadline)
    for month in order:
        part, timestamps[month] = _month_window(session, row, months[month], deadline, cache_only, progress)
        window.update(part)
    if progress is None:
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
    if progress is not None and events is not None:
        rows = _chart_rows(session, row, selected, events, window, known, days[0] in selected, deadline, progress)
    else:
        rows = hk.official_rows(selected, cash, window, known)
    for current, previous in zip(rows, rows[1:]):
        if _skipped_day(previous["FSRQ"], current["FSRQ"], window if progress is not None else None):
            current.update(PENDING="coverage", JZZZL="")
            current.pop("FHFCZ", None)
            current.pop("FHFCBZ", None)
    for item in rows:
        item["_mutual_code"] = code
        item.pop("PENDING_BONUS", None)
    return rows


def records(session, code, *, start=None, expected_date=None, expected_nav=None, cache_only=False,
            deadline=None, chart_progress=None):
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
                data = _assemble(session, row, saved, start, False, deadline, chart_progress)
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
    """整段保留时间轴。断点后的首笔单价只作新基数，孤立净值没有可展示的收益。"""
    series = total_return_series(rows, code)
    if not series or not points:
        return None
    selected = [p for p in series if p["date"] >= points[0]["date"]]
    if [(p["date"], p["nav"]) for p in selected] != [(p["date"], p["nav"]) for p in points]:
        return None
    raw, result = [], []
    first = None
    missing = 0
    for i, p in enumerate(selected):
        raw.append({"date": p["date"], "nav": p["nav"], "daily_return_pct": p["daily_return_pct"]})
        if first is None or p["_segment"] != first["_segment"]:
            first = p
            missing += int(i > 0)
        paired = p is not first or i + 1 < len(selected) and selected[i + 1]["_segment"] == p["_segment"]
        growth = (p["wealth"] / first["wealth"] - 1) * 100 if paired else None
        result.append({
            "date": p["date"], "nav": p["nav"], "segment_start": first["date"],
            "daily_return_pct": p["daily_return_pct"] if i else None,
            "return_pct": round(float(growth), 6) if growth is not None else None,
        })
    if missing == len(selected) - 1:
        return None
    start, end = selected[0]["date"], selected[-1]["date"]
    return {
        "nav_only": False, "raw_nav_list": raw, "nav_list": result, "count": len(result),
        "date_range": f"{start} ~ {end}", "history_refresh_failed": False,
        "official_revision_matched": True,
        "target_date": target.isoformat() if target else None,
        "unverified_count": missing,
        "period_complete": not missing and (not target or start <= target.isoformat()),
    }


_REFERENCE_NAMES = {
    "usNDX": "纳斯达克 100", "usINX": "标普 500", "usIXIC": "纳斯达克综合", "usDJI": "道琼斯工业",
    "hkHSI": "恒生指数", "hkHSTECH": "恒生科技", "hkHSCEI": "恒生国企", "hkHSF": "恒生金融",
}


def _reference_part(session, symbol, lo, hi):
    """按指数、两个自然年分片。只缓存源收盘值，切换窗口时按新的同日起点重新计算。"""
    path = config.DATA_DIR / "hk_mutual" / f"reference.{symbol}.{lo[:4]}.json"
    now = time.time()
    snap = hk._snapshot(path)
    rows = snap.get("rows")
    if (snap.get("symbol") == symbol and isinstance(rows, dict) and rows
            and snap.get("lo", "z") <= lo and snap.get("hi", "") >= hi
            and now - snap["ts"] < hk._HISTORY_TTL):
        try:
            return {hk._day(day): Decimal(hk._nav(value)) for day, value in rows.items() if lo <= day <= hi}
        except ValueError:
            pass
    response = session.get("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get",
                           params={"param": f"{symbol},day,{lo},{hi},640,qfq"},
                           timeout=3, allow_redirects=False)
    if response.status_code != 200 or len(response.content) > 512 * 1024:
        raise ValueError("指数响应不可用")
    data = response.json(parse_float=str)["data"][symbol]
    raw = data.get("day") or data.get("qfqday")
    if not isinstance(raw, list) or not raw or len(raw) > 640:
        raise ValueError("参照行情缺失")
    values = {}
    for item in raw:
        day = hk._day(item[0])
        if lo <= day <= hi:
            if day in values:
                raise ValueError("参照日期重复")
            values[day] = hk._nav(item[2])
    if values:
        with config.state_file_lock(path):
            if hk._snapshot(path)["ts"] < now:
                config.save_json_file(path, dict(symbol=symbol, ts=now, lo=lo, hi=hi, rows=values), mode=0o600)
    return {day: Decimal(value) for day, value in values.items()}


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
        first = int(start[:4])
        for year in range(first - first % 2, int(end[:4]) + 1, 2):
            if time.monotonic() >= deadline:
                return None
            lo, hi = max(start, f"{year}-01-01"), min(end, f"{year + 1}-12-31")
            points.update(_reference_part(session, symbol, lo, hi))
    except (*hk._ERRORS, KeyError, TypeError, IndexError, AttributeError):
        return None
    if len(points) < 2:
        return None
    return {"code": anchor, "name": name,
            "points": [{"date": day, "close": points[day]} for day in sorted(points)]}

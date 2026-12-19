#!/usr/bin/env python3
"""香港互认份额参照指数回测（只读）：登记参照指数之前，用历史数据说明该用哪个指数、要不要叠加汇率。

算式与页面估值相同：每场行情的估算 = 这一场指数涨跌 + 同一天汇率涨跌（直接相加；对冲份额不叠汇率，
对应 no_fx 这一组），一个净值日对应多场时按场次复利。某场行情归到「不早于它的第一个净值日」，净值日
取自份额自己的历史。估算只用到当天及以前的行情，没有需要训练的参数，所以不存在用未来数据的问题。

读数的边界：
- 缺行情不拿上一笔收盘价顶替。交易所日历说开市却没有这一场的，受影响的净值日不出估算，计入
  「行情缺失」；日历没有覆盖、分不清是休市还是缺数的，计入「日历未知」，同样不出估算。
- 官方含息涨幅与运行时同一判据逐日核对：主源分红表和副源累计净值两边说得通的净值日才计入。主源分红表
  停更或是空表的份额，副源台阶对不上的除息日前后会被剔除并单独计数，不按没加回分红的净值跌幅算进误差。
- 分红表或副源取不到、统计区间里副源一天读数都没有、或没有一天两处来源对得上时，不能按没有分红算：
  默认直接退出（退出码 3）；加 --allow-missing-dividends 才继续，这时不做上面的核对，结果标明只能初筛。
- 行情、汇率接口返回错误或空数据都算取不到：不重试、不拿空表顶替，相关候选写明没有读数；
  分段取行情时某一段空着，写明是哪一段。
- 退出码：0 有可用读数（结果里的 status 为 ok，或明确要求下的 screening）；2 参数或份额不对；
  3 没有可用读数或运行失败。参数解析后遇到意外错误时，尝试将 --json 指定的报告替换为 probe_failed。
  若失败报告也写不进去，标准错误会提示旧报告可能仍在。读取结果前要核对本次退出码。
- 各候选与两个简单基准另给一组「共同净值日」上的读数，候选之间只在这组读数上比较。
- 港股指数作参照时页面估值只带最新一场，多场日的读数与页面不可比，看「单场日」那一组。

另出两项「净值归属日」证据，说明这只份额是否适用运行时的同日规则（mutual_same_day）：
- 净值日与运行时日历（沪深与香港都开市才有净值）逐日对照，对不上的日子逐条列出；
- 同一候选按「净值日当天那一场」和「前一场」两种归属各算一遍误差，当天那一场更小才算对上。

用法（联网，只读；目录、净值和分红表缓存写在数据目录的 hk_mutual/ 下，可用 --data-dir 另指一处）：
    .venv/bin/python scripts/mutual_anchor_probe.py 968998 --since 2025-01-01
    .venv/bin/python scripts/mutual_anchor_probe.py 968998 --candidates usNDX,usINX --json out.json

输出每个候选（指数 × 是否叠加汇率）的样本数、覆盖率、平均绝对误差、偏差、九成分位、最大误差，
以及「当作没涨没跌」「沿用上一日官方涨幅」两个简单基准的读数。结果只是登记依据，
登记本身由管理员在页面的参照指数入口逐只完成（批量换参照指数的脚本不支持互认份额）。
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from bisect import bisect_left
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 行情池里的真外盘指数在日线接口上的写法；境内与港股指数两边写法相同。
KLINE_SYMBOL = {"usINX": "us.INX", "usNDX": "us.NDX", "usDJI": "us.DJI", "usIXIC": "us.IXIC"}
FX_SECID = {"USDCNH": "133.USDCNH", "HKDCNH": "133.HKDCNH"}
DEFAULT_CANDIDATES = ("usNDX", "usINX", "usIXIC", "hkHSI", "hkHSTECH", "sh000300")

# 净值日不出估算的原因。
MISSING_QUOTE = "missing_quote"          # 交易所开市，却没有这一场行情
CALENDAR_UNKNOWN = "calendar_unknown"    # 没有行情的工作日，日历没有覆盖，分不清休市还是缺数
FX_MISSING = "fx_missing"                # 这一场当天没有汇率，或汇率前一笔不是上一个工作日
NO_QUOTE = "no_quote"                    # 行情序列还没开始
FX_UNAVAILABLE = "fx_unavailable"        # 这个候选要叠的汇率整段没取到

# 结果的 status：这次回测算不算数。
STATUS_OK = "ok"                              # 分红逐日核对过，有候选出数
STATUS_FAILED = "probe_failed"                # 意外计算、序列化或写入错误
STATUS_SCREENING = "screening"                # 没做分红核对（明确要求下才继续），只能初筛
STATUS_NO_NAV_DAYS = "no_nav_days"            # 统计区间里没有净值日
STATUS_NO_SECONDARY = "no_secondary_in_range"  # 统计区间里副源一天读数都没有，无从核对
STATUS_NO_VERIFIED = "no_verified_days"       # 副源有读数，但没有一天两处来源对得上
STATUS_NO_CANDIDATES = "no_candidates"        # 没有一个候选出得了数（行情都没取到等）
_STATUS_TEXT = {
    STATUS_NO_NAV_DAYS: "统计区间里没有净值日",
    STATUS_NO_SECONDARY: "统计区间里副源累计净值一天读数都没有，无法核对分红",
    STATUS_NO_VERIFIED: "统计区间里没有一天两处来源对得上",
    STATUS_NO_CANDIDATES: "没有一个候选出得了数",
}
# 两种归属各自的单场样本少于这个数时不下「哪种更小」的结论。
_ALIGN_MIN_SAMPLES = 20


class ProbeDataError(ValueError):
    """接口给不出这一段数据；说明文字直接写进结果的「取不到」。"""


def official_returns(prices: dict, events) -> dict:
    """{净值日: 含息涨幅 %}。除息日把当日每份分红加回；第一个净值日没有前值，不出数。"""
    days = sorted(prices)
    bonus: dict = {}
    for ex, amount in events or ():
        index = bisect_left(days, ex)
        if 0 < index < len(days):
            bonus[days[index]] = bonus.get(days[index], Decimal(0)) + Decimal(str(amount))
    out = {}
    for previous, day in zip(days, days[1:]):
        base = Decimal(str(prices[previous]))
        out[day] = float(((Decimal(str(prices[day])) + bonus.get(day, 0)) / base - 1) * 100)
    return out


def checked_returns(prices: dict, events, secondary) -> tuple[dict, dict]:
    """与运行时同一判据逐日核对 → ({净值日: 含息涨幅 %}, {净值日: 没核实的原因})。

    判据就是运行时那一个（``core.hk_mutual._judge``）：主源分红表与副源累计净值的台阶两边说得通才算核实。
    没核实的原因：``dividend`` 两处来源在分红上对不上（含同日单价不一致），``coverage`` 副源这一天或前一天
    没有读数，``boundary`` 历史最早两天。运行时按 21 个净值日的滚动窗口判，这里对整段历史判一次，
    窗口边界只落在最早两天。
    """
    from core import hk_mutual

    if len(prices) < 2:
        return {}, {}
    normal = {day: str(value) for day, value in prices.items()}
    days, bonus, states = hk_mutual._judge(normal, events, secondary)
    official, unverified = {}, {}
    for previous, day in zip(days, days[1:]):
        if states[day] != "verified":
            unverified[day] = states[day]
            continue
        base = Decimal(normal[previous])
        official[day] = float(((Decimal(normal[day]) + bonus.get(day, 0)) / base - 1) * 100)
    return official, unverified


def anchor_family(anchor: str) -> str:
    """参照指数所在的交易所日历：us / hk，其余按沪深。"""
    return "us" if anchor.startswith("us") else "hk" if anchor.startswith("hk") else "cn"


def session_open(family: str, day: str):
    """这家交易所这一天有没有开市：True / False；日历没有覆盖这一年返回 None。"""
    from core import trading_calendar
    from core.valuation import session_schedule

    if family == "cn":
        try:
            return bool(trading_calendar.is_trading_day(date.fromisoformat(day)))
        except NotImplementedError:
            return None
    return session_schedule.is_session_day(family, day.replace("-", ""))


def _between(start: str, end: str):
    """(start, end) 之间的日历日，两端都不含。"""
    day = date.fromisoformat(start) + timedelta(days=1)
    last = date.fromisoformat(end)
    while day < last:
        yield day.isoformat()
        day += timedelta(days=1)


def _gap_reason(family, have, start: str, end: str):
    """(start, end) 之间没有行情的工作日里，最要紧的那个原因；都是休市返回 None。"""
    reason = None
    for day in _between(start, end):
        if day in have or date.fromisoformat(day).weekday() >= 5:
            continue
        opened = session_open(family, day) if family else None
        if opened:
            return MISSING_QUOTE
        if opened is None:
            reason = CALENDAR_UNKNOWN
    return reason


def _price(value):
    """脏值保留其日期，避免删除后跨过坏行情计算下一日涨跌。"""
    if isinstance(value, bool):
        return None
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return n if math.isfinite(n) and n > 0 else None


def _change(previous, current):
    base, value = _price(previous), _price(current)
    if base is None or value is None:
        return None
    change = (value / base - 1) * 100
    return change if math.isfinite(change) else None


def session_changes(closes: dict, family: str | None = None) -> tuple[dict, dict]:
    """逐场涨跌 ({行情日: %}, {行情日: 不可用的原因})。

    每场的涨跌相对上一笔行情计算。两笔之间夹着开市日却没有行情（或分不清）时，这个涨跌跨了不止一场，
    不能当一场用，记入第二个返回值。第一笔没有前值。``family`` 不给时不查日历，只认序列自己的相邻两笔。
    """
    ordered = sorted(closes)
    changes, broken = {}, {}
    for previous, day in zip(ordered, ordered[1:]):
        change = _change(closes[previous], closes[day])
        if change is None:
            broken[day] = MISSING_QUOTE
            continue
        reason = _gap_reason(family, closes, previous, day) if family else None
        if reason:
            broken[day] = reason
            continue
        changes[day] = change
    if ordered:
        broken[ordered[0]] = NO_QUOTE
    return changes, broken


def fx_changes(fx: dict) -> dict:
    """汇率逐日涨跌 {日期: %}。

    汇率每个工作日都有报价：前一笔不是上一个工作日时，这个涨跌跨了不止一天，不出数
    （元旦等少数没有报价的日子之后那一天因此也不出数，宁可少一天）。
    """
    ordered = sorted(fx)
    out = {}
    for previous, day in zip(ordered, ordered[1:]):
        skipped = any(date.fromisoformat(item).weekday() < 5 for item in _between(previous, day))
        change = _change(fx[previous], fx[day])
        if change is not None and not skipped:
            out[day] = change
    return out


def session_estimates(nav_days, closes: dict, fx: dict | None = None, *, family: str | None = None,
                      lag: int = 0, problems: dict | None = None) -> dict:
    """{净值日: (估算涨幅 %, 场次数)}，算式与页面估值相同。

    每场行情归到不早于它的第一个净值日；``lag=1`` 改成归到晚于它的第一个净值日（只用来对照归属）。
    每场 = 指数涨跌 + 当天汇率涨跌（``fx`` 为 {日期: 汇率}，不给就不叠），多场按场次复利。
    两个相邻净值日之间交易所确实休市时估算为 0、场次数 0。缺行情、缺汇率、日历分不清的净值日不出数，
    原因写进 ``problems``（{净值日: 原因}）。
    """
    nav_days = sorted(nav_days)
    sessions = sorted(closes)
    changes, broken = session_changes(closes, family)
    fx_rates = fx_changes(fx) if fx else None
    if problems is None:
        problems = {}
    out = {}
    for previous, day in zip(nav_days, nav_days[1:]):
        if not sessions or previous < sessions[0]:
            problems[day] = NO_QUOTE
            continue
        if lag:
            rows = [s for s in sessions if previous <= s < day]
            span = ((date.fromisoformat(previous) - timedelta(days=1)).isoformat(), day)
        else:
            rows = [s for s in sessions if previous < s <= day]
            span = (previous, (date.fromisoformat(day) + timedelta(days=1)).isoformat())
        reason = next((broken[s] for s in rows if s in broken), None)
        if reason is None and family:
            reason = _gap_reason(family, closes, *span)
        growth = 1.0
        for session in rows if reason is None else ():
            rate = changes[session]
            if fx_rates is not None:
                if session not in fx_rates:
                    reason = FX_MISSING
                    break
                rate += fx_rates[session]
            growth *= 1 + rate / 100
        if reason:
            problems[day] = reason
            continue
        estimate = (growth - 1) * 100
        if not math.isfinite(estimate):
            problems[day] = MISSING_QUOTE
            continue
        out[day] = (estimate, len(rows))
    return out


def nav_day_evidence(nav_days, since: str | None = None) -> dict:
    """净值日与运行时日历逐日对照（评审第 12 项）。

    运行时的同日规则假定这类份额只在沪深与香港都开市的日子出净值。日历覆盖到的日子里，不该有净值却出了
    净值、该有却没有的，逐条列出；``consistent`` 为真才说明这只份额的净值日与运行时日历对得上。
    日历没有覆盖的工作日只计数，不能当成对上或对不上。
    """
    from core.valuation import regions

    have = set(nav_days)
    ordered = sorted(have)
    out = {"checked": 0, "calendar_unknown": 0, "nav_on_closed_day": [], "open_day_without_nav": [],
           "consistent": None}
    if len(ordered) < 2:
        return out
    day = date.fromisoformat(max(ordered[0], since) if since else ordered[0])
    last = date.fromisoformat(ordered[-1])
    while day <= last:
        iso = day.isoformat()
        dealing = regions.is_mutual_dealing_day(day)
        if dealing is None:
            out["calendar_unknown"] += day.weekday() < 5
        else:
            out["checked"] += day.weekday() < 5
            if iso in have and not dealing:
                out["nav_on_closed_day"].append(iso)
            elif dealing and iso not in have:
                out["open_day_without_nav"].append(iso)
        day += timedelta(days=1)
    if out["checked"]:
        out["consistent"] = not out["nav_on_closed_day"] and not out["open_day_without_nav"]
    return out


def summarize(pairs) -> dict | None:
    """pairs = [(净值日, 估算, 官方)] → 样本数、平均绝对误差、偏差、九成分位和最大误差。"""
    errors = [(day, estimate - official) for day, estimate, official in pairs
              if math.isfinite(estimate) and math.isfinite(official) and math.isfinite(estimate - official)]
    if not errors:
        return None
    ordered = sorted(abs(diff) for _day, diff in errors)
    worst = sorted(errors, key=lambda item: -abs(item[1]))[:5]
    return {
        "n": len(errors), "first": errors[0][0], "last": errors[-1][0],
        "mae": round(math.fsum(x / len(ordered) for x in ordered), 4),
        "bias": round(math.fsum(diff / len(errors) for _day, diff in errors), 4),
        "p90": round(ordered[min(len(ordered) - 1, int(round(0.9 * (len(ordered) - 1))))], 4),
        "max": round(ordered[-1], 4),
        "worst": [{"date": day, "error": round(diff, 4)} for day, diff in worst],
    }


def _brief(pairs) -> dict:
    return {key: (summarize(pairs) or {}).get(key) for key in ("n", "mae", "bias")}


def _alignment(official, days, same, shifted) -> dict:
    """同一批单场净值日上，「当天那一场」与「前一场」两种归属的平均绝对误差。"""
    both = [day for day in days if same.get(day, (0, 0))[1] == 1 and shifted.get(day, (0, 0))[1] == 1]
    same_mae = _brief([(day, same[day][0], official[day]) for day in both])["mae"]
    shifted_mae = _brief([(day, shifted[day][0], official[day]) for day in both])["mae"]
    enough = len(both) >= _ALIGN_MIN_SAMPLES
    return {"n": len(both), "same_day_mae": same_mae, "previous_day_mae": shifted_mae,
            "same_day_better": same_mae < shifted_mae if enough else None}


def evaluate(prices, events, closes_by_anchor, fx_by_pair, *, since=None, secondary=None,
             cross_check=False) -> dict:
    """纯计算入口：各候选与两个简单基准的读数，另给共同净值日上的读数与净值归属日证据。

    ``cross_check`` 为真时官方含息涨幅先按运行时的判据对照副源（``secondary``）逐日核对，没核实的净值日
    不计入任何读数，按原因计数写在 ``dividend_check`` 里；为假时只按主源分红表加回，结果只能初筛。
    """
    from core.valuation.constants import _ANCHOR_CURRENCY

    in_range = [day for day in sorted(prices)[1:] if since is None or day >= since]
    if cross_check:
        official, unverified = checked_returns(prices, events, secondary)
    else:
        official, unverified = official_returns(prices, events), {}
    days = [day for day in in_range if day in official]
    reasons: dict = {}
    for day in in_range:
        if day in unverified:
            reasons[unverified[day]] = reasons.get(unverified[day], 0) + 1
    report = {"nav_days": len(days), "nav_days_total": len(in_range), "candidates": {}, "baselines": {},
              "skipped": {}, "common_days": 0, "nav_day_evidence": nav_day_evidence(sorted(prices), since),
              "dividend_check": {"cross_checked": bool(cross_check), "unverified": reasons,
                                 "disputed_days": [day for day in in_range if unverified.get(day) == "dividend"]}}
    check = report["dividend_check"]
    check["secondary_days_in_range"] = sum(1 for day in in_range if day in (secondary or {}))
    if not in_range:
        report["status"] = STATUS_NO_NAV_DAYS
    elif cross_check and not check["secondary_days_in_range"]:
        report["status"] = STATUS_NO_SECONDARY
    elif cross_check and not days:
        report["status"] = STATUS_NO_VERIFIED
    else:
        report["status"] = STATUS_OK if cross_check else STATUS_SCREENING
    if not days:
        return report
    nav_order = sorted(prices)
    before = dict(zip(nav_order[1:], nav_order))
    baselines = {
        "zero": {day: 0.0 for day in days},
        # 上一日基准用紧挨着的前一个净值日的官方涨幅。前一天的涨幅没核实（被剔除）或它是历史第一天时留缺口，
        # 不越过它去拿更早一天的。
        "previous_official": {day: official[before[day]] for day in days if before.get(day) in official},
    }
    estimates_by_name = {}
    for anchor, closes in closes_by_anchor.items():
        family = anchor_family(anchor)
        pair = _ANCHOR_CURRENCY.get(anchor)
        variants = {"no_fx": None}
        if pair and fx_by_pair.get(pair):
            variants["with_fx"] = fx_by_pair[pair]
        elif pair:
            # 要叠的汇率没取到：写明这个候选没有读数，不让它悄悄从结果里消失。
            report["skipped"][f"{anchor}:with_fx"] = {FX_UNAVAILABLE: len(days)}
        for label, fx in variants.items():
            name = f"{anchor}:{label}"
            problems: dict = {}
            estimates = session_estimates(sorted(prices), closes, fx, family=family, problems=problems)
            pairs = [(day, estimates[day][0], official[day]) for day in days if day in estimates]
            excluded: dict = {}
            for day in days:
                if day in problems:
                    excluded[problems[day]] = excluded.get(problems[day], 0) + 1
            entry = summarize(pairs)
            if entry is None:
                report["skipped"][name] = excluded
                continue
            entry["coverage"] = round(len(pairs) / len(days), 4)
            entry["excluded"] = excluded
            entry["single_session"] = _brief([p for p in pairs if estimates[p[0]][1] == 1])
            entry["multi_session_days"] = sum(1 for day, _e, _o in pairs if estimates[day][1] > 1)
            entry["alignment"] = _alignment(
                official, days, estimates, session_estimates(sorted(prices), closes, fx, family=family, lag=1))
            report["candidates"][name] = entry
            estimates_by_name[name] = {day: rate for day, (rate, _count) in estimates.items()}
    # 共同净值日：每个出得了数的候选和两个基准都有读数的日子。候选之间只在这组读数上比。
    common = set(days)
    for series in (*estimates_by_name.values(), *baselines.values()):
        common &= set(series)
    ordered = sorted(common)
    report["common_days"] = len(ordered)
    for name, series in baselines.items():
        own = [(day, series[day], official[day]) for day in days if day in series]
        report["baselines"][name] = summarize(own)
        if report["baselines"][name]:
            report["baselines"][name]["common"] = _brief([(day, series[day], official[day]) for day in ordered])
    for name, series in estimates_by_name.items():
        report["candidates"][name]["common"] = _brief([(day, series[day], official[day]) for day in ordered])
    if not report["candidates"]:
        report["status"] = STATUS_NO_CANDIDATES
    return report


def _plain_session():
    """回测自己的会话：不自动重试。接口限流、断连时重试只会雪上加霜，取不到就写明取不到。"""
    import requests

    from core import config

    session = requests.Session()
    session.headers.update(config.HEADERS)
    for prefix in ("https://", "http://"):
        session.mount(prefix, requests.adapters.HTTPAdapter(max_retries=0))
    return session


def _quote_range(days, since, family):
    """从统计首日的前一净值日再往前取一场，供前一场归属对照和汇率计算。"""
    index = bisect_left(days, since) if since else 0
    previous = date.fromisoformat(days[max(0, index - 1)])
    cursor = previous - timedelta(days=1)
    while cursor.isoformat() > days[0] and (
            cursor.weekday() >= 5 or session_open(family, cursor.isoformat()) is False):
        cursor -= timedelta(days=1)
    return max(days[0], cursor.isoformat()), days[-1]


def _has_possible_session(family, lo, hi):
    cursor, last = date.fromisoformat(lo), date.fromisoformat(hi)
    while cursor <= last:
        if cursor.weekday() < 5 and session_open(family, cursor.isoformat()) is not False:
            return True
        cursor += timedelta(days=1)
    return False


def _fetch_kline(session, symbol, start, end, *, gaps=None):
    """分段取数。调用方收集缺段时继续后续请求，逐日计算会把受影响的场次排除。"""
    closes = {}
    family = anchor_family(symbol)
    for year in range(int(start[:4]), int(end[:4]) + 1, 2):
        lo, hi = max(start, f"{year}-01-01"), min(end, f"{year + 1}-12-31")
        if not _has_possible_session(family, lo, hi):
            continue
        url = ("https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param="
               f"{symbol},day,{lo},{hi},640,qfq")
        try:
            response = session.get(url, timeout=10)
            response.raise_for_status()
            data = (response.json().get("data") or {}).get(symbol) or {}
            rows = data.get("day") or data.get("qfqday") or []
            segment = {row[0]: _price(row[2]) for row in rows if lo <= row[0] <= hi}
            if not segment:
                raise ProbeDataError(f"{lo}～{hi} 没有数据")
            closes.update(segment)
        except Exception as exc:  # noqa: BLE001 — 单个接口分段失败，其余分段仍可能覆盖有效样本
            if gaps is None:
                raise
            gaps.append(str(exc) if isinstance(exc, ProbeDataError) else f"{lo}～{hi} {type(exc).__name__}")
        finally:
            time.sleep(0.4)
    if not any(value is not None for value in closes.values()):
        raise ProbeDataError("、".join(gaps or ()) or f"{start}～{end} 没有数据")
    return closes


def _fetch_fx(session, secid, start, end):
    """汇率日线 {日期: 汇率}。限流时接口可能回 200 却不带数据：同样抛错，不当成「这段时间没有汇率」。"""
    url = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    params = {"secid": secid, "klt": 101, "fqt": 0, "beg": start.replace("-", ""), "end": end.replace("-", ""),
              "lmt": 4000, "fields1": "f1,f2,f3", "fields2": "f51,f53"}
    response = session.get(url, params=params, headers={"Referer": "https://quote.eastmoney.com/"}, timeout=10)
    response.raise_for_status()
    rows = (response.json().get("data") or {}).get("klines") or []
    if not rows:
        raise ProbeDataError(f"{start}～{end} 没有数据")
    fx = {line.split(",")[0]: _price(line.split(",")[1]) for line in rows}
    if not any(value is not None for value in fx.values()):
        raise ProbeDataError(f"{start}～{end} 没有有效汇率")
    return fx


def _fetch_secondary(session, code, days, *, span=28, pause=0.3) -> tuple[dict, int]:
    """副源在整段历史上每个净值日的 (单位净值, 累计净值)，四周一段地取 → (窗口, 没取到的段数)。

    取数与校验用运行时同一个函数；某一段取不到就缺着，那些日子在核对时按证据不全剔除。
    """
    from core import hk_mutual

    window, failed = {}, 0
    cursor, last = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    while cursor <= last:
        end = min(cursor + timedelta(days=span - 1), last)
        part = hk_mutual._secondary_window(session, code, cursor.isoformat(), end.isoformat(), None)
        if part is None:
            failed += 1
        else:
            window.update(part)
        cursor = end + timedelta(days=1)
        time.sleep(pause)
    return window, failed


def _mae_text(value) -> str:
    return "—" if value is None else f"{value:.4f}"


def print_report(report) -> None:
    print(f"{report['code']} 净值日 {report['nav_days']} 个，分红事件 {report['dividend_events']} 次，"
          f"共同净值日 {report['common_days']} 个")
    if not report["dividend_table_available"]:
        print("  ★ 分红表取不到：除息日的官方涨幅没有加回分红，下面的读数只能初筛，不能作登记依据")
    check = report["dividend_check"]
    if not check["cross_checked"]:
        why = _STATUS_TEXT.get(check.get("fallback_from"))
        print("  ★ 没有对照副源累计净值核对分红" + (f"（{why}）" if why else "")
              + "：主源分红表不全的份额，除息日会被算成净值下跌。只能初筛")
    else:
        left = check["unverified"]
        print(f"  分红核对：{report['nav_days']} / {report['nav_days_total']} 个净值日两处来源对得上；剔除"
              f" 分红对不上 {left.get('dividend', 0)} 天、证据不全 {left.get('coverage', 0)} 天、"
              f"历史最早 {left.get('boundary', 0)} 天（统计区间内副源有 {check['secondary_days_in_range']} 天读数，"
              f"整段历史 {check['secondary_days']} 天，{check['secondary_failed_chunks']} 段没取到）")
        if check["disputed_days"]:
            shown = check["disputed_days"]
            print(f"    分红对不上的净值日：{', '.join(shown[:10])}{' …' if len(shown) > 10 else ''}")
    if report.get("unavailable"):
        print(f"  ★ 取不到：{'；'.join(report['unavailable'])}。相关候选没有读数，不代表它们不合适")
    evidence = report["nav_day_evidence"]
    verdict = {True: "对得上", False: "对不上", None: "日历没有覆盖，无法判断"}[evidence["consistent"]]
    print(f"  净值日与运行时日历：{verdict}（核对 {evidence['checked']} 天，日历未覆盖的工作日 "
          f"{evidence['calendar_unknown']} 天）")
    for key, label in (("nav_on_closed_day", "不该有净值却出了净值"), ("open_day_without_nav", "该有净值却没有")):
        if evidence[key]:
            print(f"    {label}：{', '.join(evidence[key][:10])}{' …' if len(evidence[key]) > 10 else ''}")
    for name, entry in report["baselines"].items():
        if entry:
            print(f"  基准 {name:<18} n={entry['n']:<5} 平均绝对误差 {entry['mae']:.4f} 偏差 {entry['bias']:+.4f} "
                  f"共同日 {_mae_text(entry['common']['mae'])}")
    ranked = sorted(report["candidates"].items(),
                    key=lambda item: (item[1]["common"]["mae"] is None, item[1]["common"]["mae"] or 0.0))
    for name, entry in ranked:
        align = entry["alignment"]
        better = {True: "当天那一场更小", False: "前一场更小", None: "样本不足"}[align["same_day_better"]]
        excluded = "、".join(f"{key} {count}" for key, count in sorted(entry["excluded"].items())) or "无"
        print(f"  候选 {name:<18} 共同日 {_mae_text(entry['common']['mae'])} · 自身 n={entry['n']:<5} "
              f"覆盖 {entry['coverage']:.1%} 平均绝对误差 {entry['mae']:.4f} 偏差 {entry['bias']:+.4f} "
              f"九成分位 {entry['p90']:.4f} 最大 {entry['max']:.4f} 多场日 {entry['multi_session_days']}")
        print(f"       单场日 n={entry['single_session']['n']} 平均绝对误差 {_mae_text(entry['single_session']['mae'])}"
              f" · 归属对照（{align['n']} 天）当天 {_mae_text(align['same_day_mae'])} / 前一场 "
              f"{_mae_text(align['previous_day_mae'])}：{better} · 不出估算：{excluded}")
    for name, excluded in sorted(report["skipped"].items()):
        print(f"  候选 {name:<18} 没有可比的净值日：{excluded}")


def _write_report(args, report):
    """完整报告和最小失败报告共用原子写入口。"""
    if args.json:
        from core import config

        # 最小兜底报告只含基础字段，不能再次走可能正是故障源的完整报告预检。
        if report.get("status") != STATUS_FAILED:
            json.dumps(report, allow_nan=False)
        config.save_json_file(Path(args.json), report, mode=0o600)


def _failure(args, status, reason, rc=3):
    _write_report(args, {"code": args.code, "since": args.since, "status": status, "reason": reason,
                         "candidates": {}, "nav_days": 0, "common_days": 0})
    print(reason, file=sys.stderr)
    return rc


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("code")
    parser.add_argument("--candidates", default=",".join(DEFAULT_CANDIDATES))
    parser.add_argument("--since", default=None, help="只统计这一天及以后的净值日 YYYY-MM-DD")
    parser.add_argument("--json", default=None, help="把完整结果写到这个文件")
    parser.add_argument("--data-dir", default=None, help="目录与净值缓存改放这里，不碰运行中的数据目录")
    parser.add_argument("--allow-missing-dividends", action="store_true",
                        help="分红表或副源累计净值取不到、统计区间内没有可核对的读数时仍然继续："
                             "不核对分红，除息日读数会偏，结果只能初筛")
    args = parser.parse_args(argv)
    try:
        return _run(args)
    except Exception as exc:  # noqa: BLE001 — CLI 边界，不能让旧成功报告被误当作本次结果
        reason = f"无法完成回测或写出报告（{type(exc).__name__}）"
        try:
            return _failure(args, STATUS_FAILED, reason)
        except Exception as write_exc:  # noqa: BLE001 — 只尝试写一次失败报告，不递归
            print(f"{reason}，失败报告也未写入（{type(write_exc).__name__}），旧报告可能仍在，不能使用",
                  file=sys.stderr)
            return 3


def _run(args) -> int:
    from core import config, hk_mutual

    if args.data_dir:
        config.DATA_DIR = Path(args.data_dir)
    from core.data import FETCHER
    from core.valuation.constants import _ANCHOR_CURRENCY

    anchors = [item.strip() for item in args.candidates.split(",") if item.strip()]
    bad = [item for item in anchors if not config.is_valid_anchor(item)]
    if bad or not anchors:
        return _failure(args, "invalid_candidates", f"候选为空或不在行情池里：{bad}", 2)
    if args.since is not None:
        try:
            if date.fromisoformat(args.since).isoformat() != args.since:
                raise ValueError
        except ValueError:
            return _failure(args, "invalid_since", "统计起点应为有效日期 YYYY-MM-DD", 2)
    session = FETCHER.mutual_session
    row = hk_mutual.catalog(session).get(args.code)
    if not row:
        return _failure(args, "unknown_share", "目录里没有这只人民币互认份额，或目录暂不可用", 2)
    prices, stale = hk_mutual.history(session, args.code)
    if stale or len(prices) < 3:
        return _failure(args, "history_unavailable", "历史净值不完整，稍后重试")
    days = sorted(prices)
    if args.since and args.since > days[-1]:
        return _failure(args, STATUS_NO_NAV_DAYS, _STATUS_TEXT[STATUS_NO_NAV_DAYS])
    events = hk_mutual.dividends(session, row)
    if events is None and not args.allow_missing_dividends:
        return _failure(args, "dividends_unavailable",
                        "分红表取不到：无法判断哪些天有分红，不出读数。稍后重试，或加 --allow-missing-dividends 只做初筛")
    plain = _plain_session()
    # 与运行时同一判据核对分红：主源分红表之外还要副源的累计净值。分红表取不到时无从核对。
    secondary, failed_chunks = ({}, 0) if events is None else _fetch_secondary(plain, args.code, sorted(prices))
    cross_check = bool(secondary)
    if events is not None and not cross_check and not args.allow_missing_dividends:
        return _failure(args, STATUS_NO_SECONDARY,
                        "副源累计净值取不到：无法核对分红，不出读数。稍后重试，或加 --allow-missing-dividends 只做初筛")
    closes, fx, unavailable, missing_segments = {}, {}, [], {}
    ranges = {a: _quote_range(days, args.since, anchor_family(a)) for a in anchors}
    for anchor in anchors:
        gaps = []
        try:
            start, end = ranges[anchor]
            closes[anchor] = _fetch_kline(plain, KLINE_SYMBOL.get(anchor, anchor), start, end, gaps=gaps)
        except Exception as exc:  # noqa: BLE001 — 单个候选取数失败不连累其它候选
            unavailable.append(f"{anchor} 行情（{_why(exc)}）")
        if gaps:
            missing_segments[anchor] = gaps
    for pair in sorted({pair for anchor in closes if (pair := _ANCHOR_CURRENCY.get(anchor)) in FX_SECID}):
        try:
            start = min(ranges[a][0] for a in closes if _ANCHOR_CURRENCY.get(a) == pair)
            fx[pair] = _fetch_fx(plain, FX_SECID[pair], start, days[-1])
        except Exception as exc:  # noqa: BLE001
            unavailable.append(f"{pair} 汇率（{_why(exc)}）")
    for anchor, gaps in missing_segments.items():
        print(f"{anchor} 行情缺段：{'、'.join(gaps)}", file=sys.stderr)
    for item in unavailable:
        print(f"取不到 {item}：相关候选不出数", file=sys.stderr)
    pairs = None if events is None else [(item[1], item[3]) for item in events]
    report = evaluate(prices, pairs, closes, fx, since=args.since, secondary=secondary, cross_check=cross_check)
    fallback_from = None
    if report["status"] in (STATUS_NO_SECONDARY, STATUS_NO_VERIFIED) and args.allow_missing_dividends:
        # 核对不出一天：明确要求只做初筛时退回不核对的算法，结果照样标明。
        fallback_from = report["status"]
        report = evaluate(prices, pairs, closes, fx, since=args.since, secondary=secondary, cross_check=False)
        report["dividend_check"]["fallback_from"] = fallback_from
    report["dividend_check"].update(secondary_days=len(secondary), secondary_failed_chunks=failed_chunks)
    report.update(code=args.code, share_class=hk_mutual.profile(row), since=args.since,
                  dividend_events=len(events or ()), dividend_table_available=events is not None,
                  unavailable=unavailable, missing_segments=missing_segments)
    if report["status"] not in (STATUS_OK, STATUS_SCREENING):
        report["reason"] = _STATUS_TEXT[report["status"]]
    _write_report(args, report)
    if "reason" in report:
        hint = "。稍后重试，或加 --allow-missing-dividends 只做初筛" if report["status"] in (
            STATUS_NO_SECONDARY, STATUS_NO_VERIFIED) else ""
        print(f"{_STATUS_TEXT[report['status']]}：不出读数{hint}", file=sys.stderr)
        return 3
    print_report(report)
    return 0


def _why(exc) -> str:
    """取不到的原因：接口给不出数据时写明是哪一段，其余只写异常类别（不带上游返回的内容）。"""
    return str(exc) if isinstance(exc, ProbeDataError) else type(exc).__name__


if __name__ == "__main__":
    raise SystemExit(main())

"""官方净值记录整理(阶段 C 官净流第一批 C1 子步抽取):lsjz 原始 records → actual 字典。

职责与边界:
- 纯函数、零 IO、不 import web:只把 `FETCHER.get_nav_raw` 返回的原始记录整理成 monitor 口径的
  `actual`(rate / nav / ljjz / date / base_nav / base_date / prev_rate / 分红事件键 / prev_ljjz /
  `official_window`),外加官净窗口的诊断 `win_diag`。
- 逻辑从 `LiveMonitorEngine.get_actual_nav` 逐字搬出(v1.13.9),行为不变:缓存 / TTL / 去重日志 /
  `_NAV_SOURCE` 来源标记 / 磁盘回退仍留在原函数,顺序不变。抽出来是为了让周期取数与后台官净流
  (`core/engine/official_stream.py`)共用同一份整理逻辑,而不是各抄一份。
- 记录内金额字段非法(如 `DWJZ` 缺失 / 不可解析)时照旧抛异常,由调用方按原口径接住
  (`get_actual_nav` 记 WARNING 后回退磁盘值;官净流影子记一次抓取失败)。
- v1.15.3:单位净值(最新行与前一行)必须是正的有限数,累计净值有值时同样如此;空串、`--`、0、
  负数和非数字一律抛 `ValueError`,不再经 `D()` 变成 0 —— 0 净值会被当成真实官净写回缓存,
  持有收益和当日收益都会算成大幅亏损。拒绝后调用方保留上一份可信值。
"""
from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

from core import dividend_events
from core.timeutil import today_bjt
from core.money import D, usable_decimal
from core.valuation import official_sanity, official_window


RATE_PENDING_GRACE_SECONDS = 30 * 60
RATE_PENDING_RETRY_SECONDS = 5 * 60


def is_rate_pending(actual) -> bool:
    """最新行有日期和两份可用净值，但涨跌幅还不能作标签。真实的零涨幅可直接采用。"""
    return (isinstance(actual, Mapping)
            and isinstance(actual.get("date"), str) and bool(actual["date"].strip())
            and official_window._rate(actual.get("rate")) is None
            and usable_decimal(actual.get("nav"), positive=True) is not None
            and usable_decimal(actual.get("base_nav"), positive=True) is not None)


def same_nav_with_rate(previous, pending) -> bool:
    """前一份完整记录是否属于这次待补的同一笔净值。净值或基准有修订时须重新采用。"""
    if not isinstance(previous, Mapping) or official_window._rate(previous.get("rate")) is None:
        return False
    if (previous.get("date") != pending.get("date") or not pending.get("base_date")
            or previous.get("base_date") != pending["base_date"]):
        return False
    for key in ("nav", "base_nav", "ljjz", "prev_ljjz"):
        if usable_decimal(previous.get(key), positive=True) != usable_decimal(pending.get(key), positive=True):
            return False
    return previous.get(official_sanity.NAV_EVENT_KEY) is pending.get(official_sanity.NAV_EVENT_KEY)


def covers_published_history(candidate, disk) -> bool:
    """缓存响应是否覆盖盘上所有已知历史涨幅。整窗择一，日期集合始终来自同一次抓取。"""
    latest = official_window.compact_ymd(candidate["date"])
    rates = official_window.pairable_rates(candidate)
    return all(day == latest or rates.get(day) == rate
               for day, rate in official_window.pairable_rates(disk).items())


def rate_retry_at(deadline_m: float | None, now_m: float) -> float:
    """等待中最晚在期限到达时再抓。届时若网络仍失败，继续每五分钟重试。"""
    next_m = now_m + RATE_PENDING_RETRY_SECONDS
    return min(next_m, deadline_m) if deadline_m is not None and now_m < deadline_m else next_m


def _strict_nav(raw, field: str) -> Decimal:
    """官方金额字段 → 正的有限 Decimal;其余抛 `ValueError`(不吞成 0)。"""
    if raw is None or isinstance(raw, bool):
        raise ValueError(f"{field} 缺失")
    try:
        value = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field} 不是数字") from None
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{field} 不是正数")
    return value


def _event_evidence(record) -> bool | None:
    """净值接口漏给分红金额时不能断言没有分红。两天使用同一判据。

    仅有事件类型为零不排除现金分红，金额为空且类型缺失时也没有证据。
    明确的现金金额、折算或接口正常给出的空字段仍按官方记录解析。
    """
    value = record.get("FHFCZ")
    if value is None or (value in ("", "--") and record.get("FHFCBZ") is None):
        return None
    return dividend_events.record_has_event(record)


def parse_official_records(records, *, today=None, nav_only=False) -> tuple[dict | None, dict]:
    """原始净值记录 → `(result, win_diag)`；仅单价模式只需 1 条，普通基金至少 2 条。

    分红字段缺失时不写无事件标志；内部前日判据与最新行同源。其余字段沿用原缓存格式
    (v1.15.3 起单位 / 累计净值非法的记录整份拒绝,见模块说明);
    `win_diag` 是 `official_window.build_official_window` 的诊断(含 `unusable` 日期列表),
    供调用方决定要不要打「不可配对日期」日志。
    """
    if nav_only:
        if not records or not isinstance(records[0], Mapping):
            return None, {}
        # 互认份额没有可靠的含息涨幅或累计净值。缺前值时也能展示单价；
        # 不给出 base_nav，以免入账链把除息日价差当作日收益。
        latest = records[0]
        day = official_window.compact_ymd(latest.get("FSRQ"))
        if not day or day > (today or today_bjt()).strftime("%Y%m%d"):
            return None, {"invalid_dates": True}
        return {"date": latest["FSRQ"], "nav": _strict_nav(latest.get("DWJZ"), "DWJZ"),
                "rate": None, "ljjz": None, "nav_only": True}, {"unusable": []}
    if len(records) < 2:
        return None, {}
    # 日期缺失不能当作跳过该净值日的证据，否则会错误清理待配槽。
    limit = (today or today_bjt()).strftime("%Y%m%d")
    days = [official_window.compact_ymd(row.get("FSRQ")) if isinstance(row, Mapping) else ""
            for row in records]
    if not all(days) or max(days) > limit or days[0] != max(days):
        return None, {"invalid_dates": True}
    window, win_diag = official_window.build_official_window(records)
    # 最新两日用于快照与金额计算。前一日只有涨幅冲突时仍可使用一致的单位净值。
    # 原始窗口仍保留全部日期与诊断，不能因去重选中了某一行而掩盖冲突。
    latest = official_window.compact_ymd(records[0].get("FSRQ"))
    distinct = []
    seen = {}
    for row in records:
        day = official_window.compact_ymd(row.get("FSRQ"))
        if day and day in seen:
            first = seen[day]
            values_conflict = any(
                first.get(key) != row.get(key) for key in ("DWJZ", "LJJZ", "FHFCZ", "FHFCBZ")
            )
            if values_conflict or (day == latest and official_window._rate(first.get("JZZZL"))
                                   != official_window._rate(row.get("JZZZL"))):
                win_diag["unusable"] = sorted(set(win_diag["unusable"]) | {day})
                return None, win_diag
            continue
        if len(distinct) < 2 and day:
            seen[day] = row
        distinct.append(row)
    if len(distinct) < 2:
        return None, win_diag
    records = distinct
    if official_window.compact_ymd(records[1]["FSRQ"]) != max(d for d in days if d != latest):
        return None, {**win_diag, "invalid_dates": True}
    nav = _strict_nav(records[0]["DWJZ"], "DWJZ")
    ljjz_raw = records[0].get("LJJZ")
    # 累计净值缺失 / 空串仍按旧口径用单位净值兜底;有值但非法(含 `--`)整份拒绝,
    # 不拿单位净值冒充 —— 有过分红的基金两者不同,冒充会让分红判断失真。
    ljjz = nav if ljjz_raw in (None, "") else _strict_nav(ljjz_raw, "LJJZ")
    base_nav = _strict_nav(records[1]["DWJZ"], "DWJZ(前一行)")


    result = {
        "rate": official_window._rate(records[0].get("JZZZL")),
        "nav": D(nav),
        "ljjz": D(ljjz),
        "date": records[0]["FSRQ"],
        "base_nav": D(base_nav),
        # v1.6.16:base_nav 对应的发布日。结算时据此判断 base_nav 是否恰好是
        # sell_date 的净值(仅"紧邻下一发布日"时成立);多日 gap 下 base_date != sell_date,
        # 不能再盲取 base_nav(deep-audit:多日 gap 结算价错)。
        "base_date": records[1].get("FSRQ") or "",
    }
    if len(records) >= 3:
        base = official_window.compact_ymd(result["base_date"])
        result["prev_rate"] = window.get(base) if base else official_window._rate(records[1].get("JZZZL"))
    # v1.12.59 B2:最新那条记录的官方分红 / 折算标记(与 core.dividend_events 同一判据)直接给出当天
    # 有无净值事件。份额折算过的基金累计净值按折算前口径延续，累计净值差几乎每天都偏，不能拿来判事件;
    # 标记读不出时不写，回退下面累计净值差的旧判据。
    event = _event_evidence(records[0])
    if event is not None:
        result[official_sanity.NAV_EVENT_KEY] = event
    # 相邻行补发或更正时，不能套用今天的分红判据。没有明确字段就不伪造证据。
    previous_event = _event_evidence(records[1])
    if previous_event is not None:
        result[official_window.PREV_EVENT_KEY] = previous_event
    # D 批 B2:base_date 那行的累计净值,用于识别分红 / 拆分(单位净值跳变、累计净值平滑)
    prev_ljjz_raw = records[1].get("LJJZ")
    if prev_ljjz_raw not in (None, "", "--"):
        # v1.15.3(Review R1):有值就必须是正的有限数,非法整份拒绝(同最新行);原先 D() 把「坏值」变成 0,
        # 当前行分红标记也读不出时会被误判成净值事件、跳过涨幅与净值的一致性检查。
        previous = D(_strict_nav(prev_ljjz_raw, "LJJZ(前一行)"))
        # 最新累计净值用单位净值兜底时，不得据此计算两日累计差。
        if ljjz_raw not in (None, ""):
            result["prev_ljjz"] = previous
    # A 批(方案 §3.1):同一响应整理成有界「净值日 → 官方涨幅」窗口,挂在 actual
    # 内部键下随 NAV 缓存 / 全局 cache 回退 / TTL 一起走;不为 pending 另发请求。
    # 公开 payload 在 result row 处经 official_window.public_actual 剥离。
    result[official_window.OFFICIAL_WINDOW_KEY] = window
    return result, win_diag

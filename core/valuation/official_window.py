"""官净多日窗口(方案 A 批,`docs/LOGIC.md` §3)。

NAV 接口(lsjz)一次返回约 20 条历史官净,旧链路只消费最新一条 `rate/date` 与相邻
`base_date/prev_rate`,批量披露(QDII / FOF 一次补多日)时中间日期的 pending 槽永远配不上。
本模块把响应整理成**有界**的「净值日 → 官方涨幅」窗口,挂在 `cache[code]["actual"]` 的
`OFFICIAL_WINDOW_KEY` 下,随 actual 一起走 NAV 内存缓存、全局 cache 回退、TTL 与 CAS 提交。

窗口值域:`{YYYYMMDD: float | None}`
  - float:该日官方涨幅可信,可用于 pending 补配(合法 0 保留);
  - None :该日官净**已出现**(上游有该日记录)但涨幅不可用 —— 同日多条记录涨幅冲突、
          或涨幅非有限 / 非数值。它只表达「结果已知」,用于阻止再开估值槽与 0B 事前证据,
          绝不拿来当学习标签,也不任意选一条(方案 §3.1.2 / §3.2)。

纯函数、零 IO、不依赖 engine;monitor(补配 / 开槽守门)与 evidence_ledger(已知日期集合)
共用。公开 payload 经 `public_actual` 剥离,不把上游响应无筛选塞进接口。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import timedelta
from core.mutual_identity import MUTUAL_ASOF_KEY, MUTUAL_DAYS_KEY
from core.safe_num import safe_finite
from core.timeutil import parse_ymd
from core.valuation import nav_alignment, session_schedule

OFFICIAL_WINDOW_KEY = "official_window"
PREV_EVENT_KEY = "_prev_nav_event"
# 与 `FETCHER.get_nav_raw` 实际请求的 pageSize(max(page_size, 20))对齐;不分页、不为
# pending 单独发请求(方案 §3.1.1)。
OFFICIAL_WINDOW_MAX_DATES = 20
# 同日多条记录判「一致」的容差:上游 JZZZL 是两位小数字符串,同串转换结果逐位相同,
# 容差只为吸收 round-trip 浮点噪声,不放宽到能把真冲突当一致。
_SAME_RATE_EPS = 1e-9


def compact_ymd(value) -> str:
    """任意日期值 → `YYYYMMDD`;解析不出(含非 str / 伪日期)返回 ""。"""
    day = parse_ymd(value) if isinstance(value, str) else None
    return day.strftime("%Y%m%d") if day is not None else ""


def _rate(value):
    """官方涨幅 → 有限 float;None / bool / 空串 / 非有限 → None。

    `safe_finite` 按其职责边界放行 bool(True → 1.0),标签口径这里显式拒绝(方案 §3.1.2
    「空值、布尔值、非有限涨幅不可作为标签」)。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and not value.strip():
        return None
    return safe_finite(value)


def build_official_window(records, *, max_dates=OFFICIAL_WINDOW_MAX_DATES):
    """lsjz 原始记录 → `(window, diag)`。

    - 日期走 `parse_ymd` 真日历归一化,伪日期整行跳过(无法归属任何一天);
    - 同日完全一致的重复记录去重;同日涨幅冲突、或同日含不可用涨幅 → 该日记 None
      (已知、不可配对),不选最后一条;
    - 按日期降序只保留最近 `max_dates` 个独立日期;返回的 window 按日期升序排好。
    diag 只有计数与日期列表,不含上游原始行。
    """
    buckets: dict[str, list] = {}
    rows = 0
    unparsable = 0
    if isinstance(records, (list, tuple)):
        for rec in records:
            if not isinstance(rec, Mapping):
                unparsable += 1
                continue
            rows += 1
            day = compact_ymd(rec.get("FSRQ"))
            if not day:
                unparsable += 1
                continue
            buckets.setdefault(day, []).append(_rate(rec.get("JZZZL")))
    window: dict[str, float | None] = {}
    unusable: list[str] = []
    for day, vals in buckets.items():
        finite = [v for v in vals if v is not None]
        consistent = (
            len(finite) == len(vals)
            and all(abs(v - finite[0]) <= _SAME_RATE_EPS for v in finite)
        )
        if consistent:
            window[day] = finite[0]
        else:
            window[day] = None
            unusable.append(day)
    keep = sorted(window, reverse=True)[:max_dates]
    bounded = {day: window[day] for day in sorted(keep)}
    diag = {
        "rows": rows,
        "dates": len(buckets),
        "kept": len(bounded),
        "unparsable": unparsable,
        "unusable": sorted(d for d in unusable if d in bounded),
    }
    return bounded, diag


def window_from_actual(act) -> dict[str, float | None]:
    """从 actual 读可信窗口 `{YYYYMMDD: float | None}`;结构不合法的条目逐条丢弃。

    旧形态(落盘于本模块之前、无窗口键)→ 由 `date/rate` + `base_date/prev_rate` 合成
    相邻一日兼容窗口(方案 §3.1.5);`base_date` 缺 `prev_rate` 时记 None(已知、不可配对,
    方案 §3.2「缺涨幅不编造」)。有窗口键时只信窗口,不再与 legacy 字段合并 —— 窗口里被判
    冲突的日期不能被同源的 `rate` 字段悄悄加回来。
    """
    if not isinstance(act, Mapping):
        return {}
    raw = act.get(OFFICIAL_WINDOW_KEY)
    if isinstance(raw, Mapping):
        out: dict[str, float | None] = {}
        for key, value in raw.items():
            if not (isinstance(key, str) and len(key) == 8 and key.isdigit()):
                continue
            if parse_ymd(key) is None:
                continue
            out[key] = None if value is None else _rate(value)
        return dict(sorted(out.items()))
    legacy: dict[str, float | None] = {}
    latest = compact_ymd(act.get("date"))
    latest_rate = _rate(act.get("rate"))
    if latest and latest_rate is not None:
        legacy[latest] = latest_rate
    base = compact_ymd(act.get("base_date"))
    if base and base != latest:
        legacy[base] = _rate(act.get("prev_rate"))
    return dict(sorted(legacy.items()))


def pairable_rates(act) -> dict[str, float]:
    """窗口中可用于 pending 补配的 `{YYYYMMDD: rate}`(剔除 None)。"""
    return {day: rate for day, rate in window_from_actual(act).items() if rate is not None}


def learning_block_for_date(act, nav_date: str, *, us_nav_day_mode=None) -> str | None:
    """按基金已核定的美股场次映射判断官净涨幅是否跨过多个 session。

    仅在调用方已证实基金跟随美股且传入 per-fund mode 时启用。不能用 A 股相邻交易日
    代替海外场次：美国休市、中国长假和 same/next-day 模式都会令两套日历分叉。
    日历或映射无法证明时保守返回 unknown，避免把不可比标签写进误差表。
    """
    target = compact_ymd(nav_date)
    if not target:
        return None
    raw_window = act.get(OFFICIAL_WINDOW_KEY) if isinstance(act, Mapping) else None
    window = window_from_actual(act)
    # 只有同一批 lsjz 原始窗口能证明「上一披露日」；legacy date/base_date
    # 来自不同抓取时点，不能据此推导跨披露缺口。
    if not isinstance(raw_window, Mapping):
        return None
    if target not in window:
        return "official_nav_gap_unknown"
    earlier = [day for day in window if day < target]
    if not earlier:
        return None
    previous_disclosed = max(earlier)
    if us_nav_day_mode not in nav_alignment.NAV_DAY_MODES:
        return None
    previous = parse_ymd(previous_disclosed)
    target_day = parse_ymd(target)
    if previous is None or target_day is None:
        return None
    # next-day 下，前一官净日当天乃至更早的 US session 也可能因中国休市映射到后续
    # 净值日；不能从 previous_disclosed + 1 起扫。以目标日前 62 天反推，再只按映射
    # 结果落在 (previous, target] 筛选。窗口跨度超过界限则无法证明可比，保守阻止学习。
    if (target_day - previous).days > 62:
        return "official_nav_gap_unknown"
    cursor = target_day - timedelta(days=62)
    mapped_sessions = []
    while cursor <= target_day:
        session_day = cursor.strftime("%Y%m%d")
        is_open = session_schedule.is_us_session_day(session_day)
        if is_open is None:
            return "official_nav_gap_unknown"
        if is_open:
            mapped = nav_alignment.us_session_nav_date(session_day, us_nav_day_mode)
            if previous_disclosed < mapped <= target:
                mapped_sessions.append(session_day)
        cursor += timedelta(days=1)
    if len(mapped_sessions) > 1:
        return "official_nav_gap"
    return None


def orphaned_pending_days(act, pending) -> tuple[str, ...]:
    """找出官净窗口已经越过且明确未披露的旧槽，不猜窗口外历史。"""
    raw_window = act.get(OFFICIAL_WINDOW_KEY) if isinstance(act, Mapping) else None
    if not isinstance(pending, Mapping) or not isinstance(raw_window, Mapping):
        return ()
    known = known_dates(act)
    if not known:
        return ()
    window = window_from_actual(act)
    if not window:
        return ()
    earliest = min(window)
    latest = max(known)
    return tuple(sorted(
        day for day in pending
        if compact_ymd(day) == day and earliest < day < latest and day not in known
    ))


def known_dates(act) -> frozenset[str]:
    """该 actual 已证实「官净已出现」的日期集合(`YYYYMMDD`):窗口全部键 ∪ `date` ∪ `base_date`。

    `base_date` 即使没有 `prev_rate` 也算已知 —— `base_nav` 本身就是那天的官方净值。
    用于开槽守门与 0B 事前证据判定,不表示这些日期都有可配对涨幅。
    """
    if not isinstance(act, Mapping):
        return frozenset()
    dates = set(window_from_actual(act))
    for key in ("date", "base_date"):
        day = compact_ymd(act.get(key))
        if day:
            dates.add(day)
    return frozenset(dates)


def daily_conclusions(act):
    """互认份额官方记录里每个净值日的结论 → {YYYYMMDD: {"rate": 涨跌幅或 None, "base_nav": 前值或 None}}。

    ``rate`` 只在这一天已核实时给出；None 表示净值已出、涨跌幅还在核实。记录里没有逐日事实（普通基金、
    只有单价的份额）返回 None。展示账本据此逐日留样、补配，共享证据闸据此核对调用方带来的是不是盘上这一份。
    """
    facts = act.get(MUTUAL_DAYS_KEY) if isinstance(act, Mapping) else None
    if not isinstance(facts, Mapping):
        return None
    window = {}
    for day, rate in window_from_actual(act).items():
        fact = facts.get(f"{day[:4]}-{day[4:6]}-{day[6:]}")
        if not isinstance(fact, Mapping):
            continue
        base_nav = fact.get("base_nav")
        window[day] = {"rate": rate if fact.get("state") == "verified" else None,
                       "base_nav": base_nav if isinstance(base_nav, str) else None}
    return window


_INTERNAL_KEYS = (OFFICIAL_WINDOW_KEY, PREV_EVENT_KEY, MUTUAL_DAYS_KEY, MUTUAL_ASOF_KEY)


def public_actual(act):
    """公开 payload 用的 actual:剥离内部窗口、前日事件判据和互认份额逐日证据;无内部字段时原对象返回(形状逐字不变)。"""
    if not isinstance(act, Mapping) or not any(key in act for key in _INTERNAL_KEYS):
        return act
    return {key: value for key, value in act.items() if key not in _INTERNAL_KEYS}

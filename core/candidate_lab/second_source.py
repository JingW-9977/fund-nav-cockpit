"""因子历史的第二来源交叉核对(v1.15.2,统一估值系统分支三;合同 CANDIDATE_LAB.md 第 3.8 节)。

训练用的因子涨跌幅主要来自腾讯(收盘采样的报价、日线)。这里用另一家的日线(新浪)把最近的涨跌幅再核一遍:
两边对不上的那一天,这个因子不进训练并记下两边的数;之后再核时两边对上了,就恢复使用。
只在每晚任务里做(进程外、可以联网),热路径不加网络;采样批次的报价仍是单来源。

纯函数:解析第二来源的日线、算容差、比对、把对不上的日子从训练输入里遮掉。取数与落盘在
``scripts/candidate_lab.py``。

**覆盖范围**:沪、深、北交所的指数与 ETF(``sh`` / ``sz`` / ``bj`` 加六位数字),三个实例里用到的都核——海外两个实例的
境内因子由 ``scripts/candidate_lab_ov.py`` 调境内入口的同一段。美股指数与 ETF、港股指数见文末「外盘因子」;
找不到第二来源的外盘因子照旧单来源运行并标注。

**怎么比**:两家各用自己的收盘价算「上一个交易日收盘 → 当天收盘」的涨跌幅,比的是涨跌幅,不直接比价格——
腾讯的 ETF 日线是前复权的,历史价格与另一家不复权的价格本来就不同。容差按报价精度定:两家的价格都报到三位小数,
一分钱不到的舍入在低价 ETF 上能造成零点几个百分点的涨跌幅差,所以容差是「固定的 0.02 个百分点 + 两个价格各一个最小
报价单位折成的百分点」。ETF 除息日两家的涨跌幅会差出一个分红率(一家复权、一家不复权),按对不上处理:那一天不进训练,
这是偏保守的一侧。
"""
from __future__ import annotations

import math
import re

import json

from core.candidate_lab import factors

SOURCE_NAME = "sina_daily_bars"
URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"
REFERER = "https://finance.sina.com.cn/"
BAR_COUNT = 30                       # 每次取最近多少根日线
CHECK_BUDGET = 60                    # 每晚最多核多少个因子(从最久没核的开始)
TOLERANCE_BASE_PP = 0.02             # 固定容差(百分点)
PRICE_TICK = 0.001                   # 两家报价的最小单位
STATE_SCHEMA = 1
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def symbol(code) -> str | None:
    """第二来源认不认这个因子代码;认就返回它那边的代码(与腾讯的写法相同)。

    「是不是境内代码」只用全库唯一的那个判据(``factors.is_domestic_code``),这里不另写一份。
    """
    return code if isinstance(code, str) and factors.is_domestic_code(code) else None


def params(code: str) -> dict:
    return {"symbol": code, "scale": "240", "ma": "no", "datalen": str(BAR_COUNT)}


def _positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def parse_bars(payload) -> dict:
    """第二来源的日线 → ``{日期: 收盘价}``。结构不对、日期重复、价格不是正数,整份不要(返回空)。"""
    if not isinstance(payload, list) or not payload:
        return {}
    closes = {}
    for row in payload:
        if not isinstance(row, dict):
            return {}
        day, close = row.get("day"), _positive(row.get("close"))
        if not isinstance(day, str) or not _DAY_RE.match(day) or close is None or day in closes:
            return {}
        closes[day] = close
    return closes


def tolerance_pp(prev_close: float, close: float) -> float:
    """两家涨跌幅允许差多少(百分点):固定部分 + 两个价格各一个最小报价单位的影响。"""
    return TOLERANCE_BASE_PP + 100.0 * (PRICE_TICK / prev_close + PRICE_TICK / close)


def compare(rates: dict, closes: dict, prev_trading_day) -> dict:
    """本机的因子涨跌幅对第二来源的日线 → ``{"checked": [日期], "mismatched": {日期: {"primary", "secondary"}}}``。

    只比两边都有数、且第二来源里上一根日线正是上一个 A 股交易日的那些天(中间缺了行的不比,
    那样算出来的是几天的累计)。``prev_trading_day(日期)`` 返回上一个交易日。
    """
    checked, mismatched = [], {}
    days = sorted(closes)
    for index in range(1, len(days)):
        day, before = days[index], days[index - 1]
        primary = rates.get(day) if isinstance(rates, dict) else None
        if primary is None or isinstance(primary, bool) or not isinstance(primary, (int, float)):
            continue
        if prev_trading_day(day) != before:
            continue
        secondary = (closes[day] / closes[before] - 1.0) * 100.0
        checked.append(day)
        if abs(float(primary) - secondary) > tolerance_pp(closes[before], closes[day]):
            mismatched[day] = {"primary": round(float(primary), 4), "secondary": round(secondary, 4)}
    return {"checked": checked, "mismatched": mismatched}


def empty_state() -> dict:
    return {"schema": STATE_SCHEMA, "source": SOURCE_NAME, "checked": {}, "excluded": {}}


def valid_state(state) -> bool:
    if not isinstance(state, dict) or state.get("schema") != STATE_SCHEMA:
        return False
    checked, excluded = state.get("checked"), state.get("excluded")
    if not isinstance(checked, dict) or not isinstance(excluded, dict):
        return False
    if not all(isinstance(code, str) and isinstance(day, str) for code, day in checked.items()):
        return False
    if not all(isinstance(code, str) and isinstance(days, dict) and all(isinstance(day, str) for day in days)
               for code, days in excluded.items()):
        return False
    # 可选:攒下的第二来源收盘(港股指数,见 ``remember_closes``)
    closes = state.get("closes", {})
    return isinstance(closes, dict) and all(
        isinstance(code, str) and isinstance(rows, dict)
        and all(isinstance(day, str) and _DAY_RE.match(day) and not isinstance(value, bool)
                and _positive(value) is not None for day, value in rows.items())
        for code, rows in closes.items())


def due_codes(codes, state: dict, budget: int = CHECK_BUDGET) -> list[str]:
    """这一晚核哪些因子:第二来源覆盖的代码里,从没核过的在前,然后按上次核的日期从旧到新,最多 ``budget`` 个。"""
    covered = sorted({code for code in codes if symbol(code)})
    covered.sort(key=lambda code: (state["checked"].get(code, ""), code))
    return covered[:max(0, budget)]


def record(state: dict, code: str, result: dict, today: str) -> None:
    """把一次比对的结果记进状态:核过的日子里,对不上的记下来,以前对不上、这次对上的拿掉。"""
    state["checked"][code] = today
    kept = {day: detail for day, detail in (state["excluded"].get(code) or {}).items()
            if day not in result["checked"]}
    kept.update(result["mismatched"])
    if kept:
        state["excluded"][code] = dict(sorted(kept.items()))
    else:
        state["excluded"].pop(code, None)


class MaskedSeries(dict):
    """只在训练输入携带第二来源排除日。普通缺数、坏值仍走原有缺列规则。"""

    def __init__(self, rows, days):
        self.excluded = frozenset(days).intersection(rows)
        super().__init__((day, None if day in self.excluded else rate) for day, rate in rows.items())


def masked(history: dict, state: dict) -> dict:
    """训练用的因子历史:把第二来源对不上的那些天标成空(不进训练)。不改传入的历史。"""
    excluded = state.get("excluded") if isinstance(state, dict) else None
    if not excluded:
        return history
    out = dict(history)
    for code, days in excluded.items():
        for series in (code, "local:" + code):
            rows = history.get(series)
            if isinstance(rows, dict) and any(day in rows for day in days):
                out[series] = MaskedSeries(rows, days)
    return out


def uncovered(codes) -> list[str]:
    """第二来源不覆盖、只能单来源运行的因子。"""
    return sorted({code for code in codes if not symbol(code)})


# ── 外盘因子(v1.15.2 补做):美股指数与 ETF、港股指数 ──────────────────────────────
#
# 外盘因子的日线两家都是**不复权的原始收盘价**(2026-11-12 实测:XLK 2025-12-05 拆股那天两家都是 291.07 → 146.60),
# 所以直接比收盘价本身,不比涨跌幅——分红、拆并怎么还原是记账台自己的事,与来源无关。
#
# - 美股指数与 ETF:新浪的美股日线(整段历史一次返回),比最近 ``BAR_COUNT`` 场。
# - 港股指数:v1.16.0 起先用东方财富的历史日线(一次返回一段,生产服务器可达;2026-11-17 实测四个指数最近 39 场与
#   腾讯逐场一致,最大差 0.002)。取不到、或东方财富没有登记这只指数时,退回新浪的实时行情——收盘之后它给的是
#   「这一场的收盘与上一场的收盘」,每晚只能核最新的这两场(新浪实时行情对生产服务器返回 Forbidden,本机可用)。
# - 找不到第二来源的外盘因子单来源运行,在每晚的汇总里列出(代码形状不认的进 ``uncovered``,新浪没有这只港股指数
#   行情的每晚进 ``unavailable``),属外部依赖(方案第 5 节)。
US_SOURCE_NAME = "sina_us_daily_bars"
US_URL = "https://stock.finance.sina.com.cn/usstock/api/jsonp_v2.php/var%20_x=/US_MinKService.getDailyK"
HK_SOURCE_NAME = "sina_hk_realtime_quote"
HK_URL = "https://hq.sinajs.cn/list="
HK_BARS_SOURCE_NAME = "eastmoney_hk_daily_bars"
HK_BARS_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
HK_BARS_REFERER = "https://quote.eastmoney.com/"
# 港股指数因子 → 东方财富的行情代码(市场编号.指数代码)。没登记的指数没有日线来源,退回实时行情。
_HK_BARS_SECIDS = {"hkHSI": "100.HSI", "hkHSCEI": "100.HSCEI", "hkHSTECH": "124.HSTECH", "hkHSF": "124.HSF"}
OVERSEAS_CHECK_BUDGET = 12           # 每晚最多核多少个美股因子(整段历史一次约 0.6 MB,不宜多)
HK_HISTORY_KEEP = 45                 # 港股指数的第二来源每晚只有最新两场:记进状态,攒成一段再比
HK_FINAL_HHMM = "1630"               # 北京时间这之后,当天港股那一场的收盘算定稿(收市竞价 16:10 结束)
CLOSE_TOLERANCE_ABS = 0.011          # 两家报价的小数位数不同(ETF 到分,指数多几位):四舍五入差不超过半分多一点
CLOSE_TOLERANCE_REL = 1e-5
_JSONP_RE = re.compile(r"\((\[.*\])\)\s*;?\s*$", re.S)
_HQ_RE = re.compile(r'var hq_str_rt_(hk[A-Za-z0-9]+)="([^"]*)";')


def us_symbol(code) -> str | None:
    """美股因子代码 → 新浪美股日线的代码:指数带点(``usINX`` → ``.inx``),ETF 是小写的代码(``usXLK`` → ``xlk``)。"""
    if not isinstance(code, str) or not re.fullmatch(r"us[A-Z]{1,6}", code):
        return None
    ticker = code[2:].lower()
    return "." + ticker if code in _US_INDEX_CODES else ticker


_US_INDEX_CODES = frozenset({"usINX", "usNDX", "usDJI", "usIXIC"})


def us_params(symbol: str) -> dict:
    return {"symbol": symbol, "___qn": "3"}


def parse_us_bars(text) -> dict:
    """新浪美股日线(JSONP)→ ``{日期: 收盘价}``。结构不对、日期重复、价格不是正数,整份不要(返回空)。"""
    if not isinstance(text, str):
        return {}
    found = _JSONP_RE.search(text.strip())
    if not found:
        return {}
    try:
        rows = json.loads(found.group(1))
    except ValueError:
        return {}
    closes = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict):
            return {}
        day, close = row.get("d"), _positive(row.get("c"))
        if not isinstance(day, str) or not _DAY_RE.match(day) or close is None or day in closes:
            return {}
        closes[day] = close
    return closes


def hk_bars_params(code) -> dict | None:
    """港股指数因子 → 东方财富历史日线的查询参数;没登记这只指数返回 None。只要日期与不复权收盘两列。"""
    secid = _HK_BARS_SECIDS.get(code) if isinstance(code, str) else None
    if secid is None:
        return None
    return {"secid": secid, "fields1": "f1,f2,f3", "fields2": "f51,f53", "klt": "101", "fqt": "0",
            "end": "20500101", "lmt": str(BAR_COUNT + 5)}


def parse_hk_bars(body, code) -> dict:
    """东方财富港股指数日线 → ``{场次日: 收盘价}``。

    返回的指数代码必须就是问的那一只;结构不对、日期重复、价格不是正数,整份不要(返回空)。
    """
    secid = _HK_BARS_SECIDS.get(code) if isinstance(code, str) else None
    if secid is None:
        return {}
    try:
        payload = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else body)
    except (AttributeError, TypeError, ValueError):
        return {}
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or payload.get("rc") != 0 or data.get("code") != secid.partition(".")[2]:
        return {}
    rows = data.get("klines")
    if not isinstance(rows, list) or not rows:
        return {}
    closes = {}
    for row in rows:
        day, _sep, close = row.partition(",") if isinstance(row, str) else ("", "", "")
        value = _positive(close)
        if not _DAY_RE.match(day) or value is None or day in closes:
            return {}
        closes[day] = value
    return closes


def hk_symbols(codes) -> str:
    """港股指数因子 → 实时行情接口的代码串(``rt_hkHSI,rt_hkHSTECH``)。"""
    return ",".join("rt_" + code for code in sorted(set(codes))
                    if isinstance(code, str) and re.fullmatch(r"hk[A-Z0-9]{2,8}", code))


def parse_hk_quotes(text) -> dict:
    """新浪港股实时行情 → ``{因子代码: {"day", "close", "prev_close"}}``;字段不全、数不是正数的那一条不要。"""
    out = {}
    for code, body in _HQ_RE.findall(text if isinstance(text, str) else ""):
        fields = body.split(",")
        if len(fields) < 19:
            continue
        prev_close, close = _positive(fields[3]), _positive(fields[6])
        day = fields[17].strip().replace("/", "-")
        if prev_close is None or close is None or not _DAY_RE.match(day):
            continue
        out[code] = {"day": day, "close": close, "prev_close": prev_close}
    return out


def close_tolerance(close: float) -> float:
    return CLOSE_TOLERANCE_ABS + CLOSE_TOLERANCE_REL * abs(close)


def compare_closes(local: dict, second: dict) -> dict:
    """两家的原始收盘价逐场比 → ``{"checked": [场次日], "mismatched": {场次日: {"primary", "secondary"}}}``。

    只比两边都有的场次;``local`` 是记账台今晚取到的日线(``{场次日: 收盘}``),``second`` 是第二来源的。
    """
    checked, mismatched = [], {}
    for day in sorted(set(local) & set(second)):
        primary, secondary = _positive(local[day]), _positive(second[day])
        if primary is None or secondary is None:
            continue
        checked.append(day)
        if abs(primary - secondary) > close_tolerance(primary):
            mismatched[day] = {"primary": round(primary, 4), "secondary": round(secondary, 4)}
    return {"checked": checked, "mismatched": mismatched}


def nav_day_result(sessions: dict, legs: dict) -> dict:
    """场次的比对结果换成净值日的 → ``record`` 认的形状。

    ``sessions`` 是 ``compare_closes`` 的结果;``legs`` 是 ``{净值日: (这一天取的场次, 它的上一场)}``——这个净值日的
    涨跌是「这一场的收盘 ÷ 上一场的收盘」,两场都核过才算这一天核过,任一场对不上这一天就对不上。
    """
    checked_sessions, bad = set(sessions["checked"]), sessions["mismatched"]
    checked, mismatched = [], {}
    for nav_day, (leg_day, prev_day) in sorted(legs.items()):
        if leg_day not in checked_sessions or prev_day not in checked_sessions:
            continue
        checked.append(nav_day)
        hit = next((day for day in (leg_day, prev_day) if day in bad), None)
        if hit is not None:
            mismatched[nav_day] = {"session": hit, **bad[hit]}
    return {"checked": checked, "mismatched": mismatched}


def remember_closes(state: dict, code: str, closes: dict, keep: int = HK_HISTORY_KEEP) -> dict:
    """这一晚取到的第二来源收盘并进状态里这个因子的那段历史(同一场以新取到的为准),只留最近 ``keep`` 场
    → 合并后的历史。港股指数的第二来源只有最新两场,靠它攒出能覆盖目标净值日的一段。"""
    store = state.setdefault("closes", {})
    merged = dict(store.get(code) or {})
    for day, close in closes.items():
        value = _positive(close)
        if isinstance(day, str) and _DAY_RE.match(day) and value is not None:
            merged[day] = value
    kept = dict(sorted(merged.items())[-max(1, keep):])
    store[code] = kept
    return dict(kept)


def overseas_kind(code) -> str:
    """外盘因子的第二来源是哪一种:``us``(整段日线)/ ``hk``(只有最新两场)/ 空串(没有)。"""
    if us_symbol(code) is not None:
        return "us"
    if isinstance(code, str) and re.fullmatch(r"hk[A-Z0-9]{2,8}", code):
        return "hk"
    return ""


def due_overseas(codes, state: dict, budget: int = OVERSEAS_CHECK_BUDGET) -> list[str]:
    """这一晚核哪些美股因子:从没核过的在前,然后按上次核的日期从旧到新,最多 ``budget`` 个。"""
    covered = sorted({code for code in codes if overseas_kind(code) == "us"})
    covered.sort(key=lambda code: (state["checked"].get(code, ""), code))
    return covered[:max(0, budget)]

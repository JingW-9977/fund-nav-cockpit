"""漂移检测与区间反馈(v1.15.2,统一估值系统分支三;方案第 8.4、9 节,合同第 7 节)。纯函数,只出报告,不自动改任何东西。

**漂移检测**:一只基金当前冠军的误差最近是不是明显变大了。用的是候选记账台的长历史(合格配对样本),
不是估值缓存里那 30 行。先排除别的解释,再判定是不是这只基金自己变了:

1. 最近 ``RECENT_N`` 个样本的平均误差,比之前 ``REFERENCE_N`` 个样本的平均误差大到 ``RATIO`` 倍以上、
   且绝对增加不少于 ``MIN_INCREASE_PP`` 个百分点,才算「疑似」。样本不够不判。之前的误差是零(原来很准)时
   倍数算不出来,只看绝对增加。
2. 同一组的别的基金(同实例、同一类算法)**同期**也普遍变大 → 全市场的事(``market_wide``)。同行只算在这只基金
   两个窗口的日子里都有足够样本的;同期的同行不够就是证据不足,不往「全市场」上判。
3. 这只基金同期的净值波动本身就大了很多 → 波动放大带来的(``high_volatility``)。
4. 都不是 → 这只基金自己变了(``fund_specific``),列进每周报告请人看。

只凭「误差翻倍」不缩短训练窗口、不换算法:这里只报告,结构级的调整只出建议(方案 8.5)。

**区间反馈**:按算法类别统计估值区间的覆盖率、宽度、缺样率(有展示误差却没有区间的比例)。
不允许靠放宽区间完成覆盖率指标,所以三项一起看。
"""
from __future__ import annotations

RECENT_N = 10
REFERENCE_N = 40
MIN_REFERENCE_N = 20
RATIO = 2.0
MIN_INCREASE_PP = 0.10
PEER_RATIO = 1.5
MIN_PEERS = 5
PEER_MIN_RECENT = 5                 # 同行在目标基金「最近窗口」那段日子里至少要有几个样本
PEER_MIN_REFERENCE = 10             # 在「参照窗口」那段日子里至少要有几个
_ZERO = 1e-12
VOLATILITY_RATIO = 1.5
VERDICT_FUND = "fund_specific"
VERDICT_MARKET = "market_wide"
VERDICT_VOLATILITY = "high_volatility"
CLASS_CURRENT = "current"           # 现行算法展示的日子


def _mean_abs(values):
    return sum(abs(value) for value in values) / len(values)


def _median(values):
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def windows(errors):
    """按净值日升序的一列误差 → ``(最近窗口, 参照窗口)``;样本不够返回 None。"""
    if len(errors) < RECENT_N + MIN_REFERENCE_N:
        return None
    recent = errors[-RECENT_N:]
    reference = errors[-(RECENT_N + REFERENCE_N):-RECENT_N]
    return recent, reference


def _ratio(errors):
    picked = windows(errors)
    if picked is None:
        return None
    recent, reference = picked
    base = _mean_abs(reference)
    return (_mean_abs(recent), base, _mean_abs(recent) / base if base > _ZERO else None)


def _spans(rows):
    """一只基金的两个窗口各自起止的净值日 → ``((最近起, 最近止), (参照起, 参照止))``。"""
    recent = rows[-RECENT_N:]
    reference = rows[-(RECENT_N + REFERENCE_N):-RECENT_N]
    return (recent[0][0], recent[-1][0]), (reference[0][0], reference[-1][0])


def _peer_ratio(rows, recent_span, reference_span):
    """同行在**目标基金那两段日子里**的误差倍数;那两段里它的样本不够(或参照期误差为零)返回 None。

    同行各取各的「最近 10 个样本」不行:它的样本可能是几个月前的,拿来证明「大家同期都变大了」是错的。
    """
    recent = [row[1] for row in rows if recent_span[0] <= row[0] <= recent_span[1]]
    reference = [row[1] for row in rows if reference_span[0] <= row[0] <= reference_span[1]]
    if len(recent) < PEER_MIN_RECENT or len(reference) < PEER_MIN_REFERENCE:
        return None
    base = _mean_abs(reference)
    return _mean_abs(recent) / base if base > _ZERO else None


def detect(series: dict, groups: dict, *, portfolio_of: dict | None = None) -> list[dict]:
    """``series``:``{代码: [(净值日, 冠军的误差, 当日官方涨跌幅 | None), …]}``(按净值日升序);
    ``groups``:``{代码: 所在的组}``(同组的互为同类)。返回疑似漂移的基金及判定,按代码排序。

    疑似:最近窗口的平均误差比参照窗口多出 ``MIN_INCREASE_PP`` 以上,并且达到 ``RATIO`` 倍——参照窗口的误差是零
    (原来很准)时倍数算不出来,只看绝对增加。归因里的同行只算同期的:同组、在这只基金两个窗口的日子里都有
    足够样本的才算一个同行;同行不够 ``MIN_PEERS`` 个就是「同行证据不足」,不拿来判成全市场的事。
    ``portfolio_of``(``{代码: 所属组合的代表代码}``,正式分类里的份额关系)给了的话,同行按独立组合计:
    同一组合的其它份额不算同行,一个组合只算一个同行(取代码最小、样本够的那只)。
    """
    portfolio_of = portfolio_of or {}
    stats = {}
    for code, rows in series.items():
        found = _ratio([row[1] for row in rows])
        if found is not None:
            stats[code] = found
    alerts = []
    for code in sorted(stats):
        recent, reference, ratio = stats[code]
        if recent - reference < MIN_INCREASE_PP or (ratio is not None and ratio < RATIO):
            continue
        recent_span, reference_span = _spans(series[code])
        own, by_portfolio = portfolio_of.get(code, code), {}
        for other in sorted(series):
            key = portfolio_of.get(other, other)
            if other == code or key == own or key in by_portfolio or groups.get(other) != groups.get(code):
                continue
            value = _peer_ratio(series[other], recent_span, reference_span)
            if value is not None:
                by_portfolio[key] = value
        peers = list(by_portfolio.values())
        peer_median = _median(peers) if len(peers) >= MIN_PEERS else None
        moves = [row[2] for row in series[code] if row[2] is not None]
        vol = _ratio(moves) if len(moves) == len(series[code]) else None
        if peer_median is not None and peer_median >= PEER_RATIO:
            verdict = VERDICT_MARKET
        elif vol is not None and vol[2] is not None and vol[2] >= VOLATILITY_RATIO:
            verdict = VERDICT_VOLATILITY
        else:
            verdict = VERDICT_FUND
        alerts.append({
            "code": code, "group": groups.get(code, ""), "verdict": verdict,
            "recent_mae": round(recent, 4), "reference_mae": round(reference, 4),
            "ratio": round(ratio, 3) if ratio is not None else None,
            "reference_zero": ratio is None,
            "peer_median_ratio": round(peer_median, 3) if peer_median is not None else None,
            "peers": len(peers),
            "peer_evidence": "ok" if len(peers) >= MIN_PEERS else "insufficient",
            "volatility_ratio": round(vol[2], 3) if vol is not None and vol[2] is not None else None,
            "window": [recent_span[0], recent_span[1]],
        })
    return alerts


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if value == value and abs(value) != float("inf") else None


def interval_stats(histories: dict, classify_row, *, portfolio_of: dict | None = None) -> dict:
    """``histories``:``{代码: 误差表}``;``classify_row(row)`` 返回这一行属于哪个算法类别(None = 不计)。
    ``portfolio_of`` 给了的话,同一组合的各份额在同一天、同一类别只算一次(代码最小的那只先算)。

    → ``{类别: {"rows", "with_band", "missing_rate", "covered", "coverage", "mean_width"}}``。
    只数有展示误差的行;区间取随展示章盖进去的下界与上界,官方涨跌幅落在其中算覆盖。
    """
    portfolio_of = portfolio_of or {}
    out, seen = {}, set()
    for code in sorted(histories):
        rows = histories[code]
        for row in rows if isinstance(rows, list) else ():
            if not isinstance(row, dict) or _finite(row.get("diff_display")) is None:
                continue
            official = _finite(row.get("official"))
            name = classify_row(row)
            if name is None or official is None:
                continue
            day = row.get("date")
            if isinstance(day, str) and day:
                key = (portfolio_of.get(code, code), day, name)
                if key in seen:
                    continue
                seen.add(key)
            bucket = out.setdefault(name, {"rows": 0, "with_band": 0, "covered": 0, "width_sum": 0.0})
            bucket["rows"] += 1
            low, high = _finite(row.get("display_band_low")), _finite(row.get("display_band_high"))
            if low is None or high is None or high < low:
                continue
            bucket["with_band"] += 1
            bucket["width_sum"] += high - low
            bucket["covered"] += low <= official <= high
    report = {}
    for name, bucket in sorted(out.items()):
        banded = bucket["with_band"]
        report[name] = {
            "rows": bucket["rows"], "with_band": banded,
            "missing_rate": round(1.0 - banded / bucket["rows"], 4),
            "covered": bucket["covered"],
            "coverage": round(bucket["covered"] / banded, 4) if banded else None,
            "mean_width": round(bucket["width_sum"] / banded, 4) if banded else None,
        }
    return report

"""每周报告里的「建议」(v1.15.2,统一估值系统分支三;方案 8.1、8.5,合同第 7.3 节)。纯函数,只出建议。

方案 8.5:结构级的调整——换锚、净值日模式、类型、因子增删——**只出建议**,不自动改。这里把各种建议的判据集中在一处,
每周报告(``scripts/valuation_weekly.py``)只负责取数和落盘。建议不改任何状态,也不是阻断:看不看、采不采纳由人定。

每条建议是一个字典,``kind`` 说明是哪一种,其余字段是它的依据。
"""
from __future__ import annotations

from core.valuation import profile

# 净值日模式复核:把同一条预测挪到相邻净值日去比,误差明显变小才提
NAV_SHIFT_MIN_SAMPLES = 15
NAV_SHIFT_MAX_RATIO = 0.6            # 挪一天之后的平均误差不超过原来的六成
NAV_SHIFT_MIN_GAIN_PP = 0.15         # 且至少少 0.15 个百分点
# 因子增删:参数里有这个候选的基金不少于这么多只才判(太少看不出规律)
FACTOR_MIN_FUNDS = 10
FACTOR_WIDE_SHARE = 0.2              # 扩展池独有的因子在两成以上的基金里都用到了 → 建议看看要不要并进核心池
FACTOR_LIST_MAX = 30                 # 一条建议里最多列这么多个因子
_WEAK_ANCHOR_SOURCES = ("default", "keyword")
_INDEX_PREFIXES = ("sh000", "sz399", "bj899")
_ETF_PREFIXES = ("sh51", "sh56", "sh58", "sz15", "sz16")


def champion_family(funds_state: dict, decisions: dict, family_of, candidate_families, *,
                    overseas_tracking=frozenset()) -> list[dict]:
    """冠军的算法类别与最新分类不一致(分类变了、或冠军是分类出来之前定的)。"""
    out = []
    for code, state in sorted(funds_state.items()):
        if not state.get("champion"):
            continue
        family = family_of(state.get("lab"), state["champion"])
        allowed = decisions.get(code, "")
        if code in overseas_tracking and profile.tracking_extension(
                code, state.get("lab"), state["champion"], family, allowed):
            continue
        if allowed not in candidate_families or family != allowed:
            out.append({"code": code, "kind": "champion_family_differs_from_profile", "champion": state["champion"],
                        "champion_family": family, "profile": allowed or "unclassified"})
    return out


def _strategy(cache: dict, code: str) -> dict:
    entry = cache.get(code) if isinstance(cache, dict) else None
    strategy = entry.get("strategy") if isinstance(entry, dict) else None
    return strategy if isinstance(strategy, dict) else {}


def anchor_review(decisions: dict, facts: dict, cache: dict, anchored_decisions) -> list[dict]:
    """类型与锚复核:分成跟踪型 / 组合型的基金,锚是不是站得住。

    - 锚是兜底来的(关键字、默认值);
    - 联接基金正式披露的目标 ETF 与现在挂的 ETF 锚不是同一只;
    - 正式的跟踪标的是沪深北能直接取行情的指数,而现在挂的指数锚不是它。

    后两条只在两边「同一类代码」时才比(ETF 对 ETF、指数对指数):挂 ETF 跟踪某个指数、挂指数代替 ETF 都是正常做法,不提。
    """
    out = []
    for code, decision in sorted(decisions.items()):
        if decision not in anchored_decisions:
            continue
        strategy = _strategy(cache, code)
        anchor = strategy.get("anchor") if isinstance(strategy.get("anchor"), str) else ""
        source = strategy.get("anchor_source")
        if source in _WEAK_ANCHOR_SOURCES:
            out.append({"code": code, "kind": "weak_anchor_for_" + decision, "anchor_source": source, "anchor": anchor})
        fund_facts = facts.get(code) if isinstance(facts.get(code), dict) else {}
        holdings = fund_facts.get("holdings") if isinstance(fund_facts.get("holdings"), dict) else {}
        etf = holdings.get("etf_code") if isinstance(holdings.get("etf_code"), str) else ""
        if etf and anchor.startswith(_ETF_PREFIXES) and anchor[2:] != etf:
            out.append({"code": code, "kind": "anchor_differs_from_target_etf", "anchor": anchor, "target_etf": etf})
        index = fund_facts.get("index_code") if isinstance(fund_facts.get("index_code"), str) else ""
        if (
            len(index) == 6 and index.isdigit() and index[:3] in ("000", "399", "899")
            and anchor.startswith(_INDEX_PREFIXES) and anchor[2:] != index
        ):
            out.append({"code": code, "kind": "anchor_differs_from_tracked_index", "anchor": anchor,
                        "tracked_index": index, "tracked_index_name": fund_facts.get("index_name") or ""})
    return out


def switch_review(decisions: dict, switches: dict, *, none_decision: str, constant_decision: str,
                  none_mode: str, pin_mode: str, constant_candidate: str) -> list[dict]:
    """「不估」「净值恒定型」只能逐只设展示开关(类型变化只出建议):分类与开关对不上的列出来。

    ``switches`` 是开关文件里的 ``{代码: 条目}``(原样的字典)。
    """
    out = []
    for code, decision in sorted(decisions.items()):
        raw = switches.get(code) if isinstance(switches.get(code), dict) else {}
        mode = raw.get("mode")
        if decision == none_decision and mode != none_mode:
            out.append({"code": code, "kind": "profile_none_without_switch", "switch": mode or "absent"})
        if decision == constant_decision and not (mode == pin_mode and raw.get("candidate") == constant_candidate):
            out.append({"code": code, "kind": "profile_constant_without_switch", "switch": mode or "absent"})
    for code, raw in sorted(switches.items()):
        if not isinstance(raw, dict):
            continue
        decision = decisions.get(code, "")
        if raw.get("mode") == none_mode and decision != none_decision:
            out.append({"code": code, "kind": "switch_none_but_profile_differs", "profile": decision or "unclassified"})
        if raw.get("mode") == pin_mode and raw.get("candidate") == constant_candidate and decision != constant_decision:
            out.append({"code": code, "kind": "switch_constant_but_profile_differs",
                        "profile": decision or "unclassified"})
    return out


def share_class_review(groups: dict, decisions: dict, funds_state: dict) -> list[dict]:
    """同一组合的各份额,分类结果或冠军不一样的组。它们是同一个投资组合,理应一致(费用、币种不同的另算)。"""
    out = []
    for key, codes in sorted(groups.items()):
        found = {code: decisions.get(code, "") for code in codes}
        champions = {code: (funds_state.get(code) or {}).get("champion", "") for code in codes}
        if len(set(found.values())) > 1:
            out.append({"kind": "share_classes_classified_differently", "share_key": key, "decisions": found})
        if len(set(champions.values())) > 1:
            out.append({"kind": "share_classes_have_different_champions", "share_key": key, "champions": champions})
    return out


def _mean_abs(values):
    return sum(abs(value) for value in values) / len(values)


def nav_day_shift(rows, nav_rates: dict):
    """净值日模式复核的依据:把每条预测挪到相邻的净值日去比。

    ``rows``:``[(净值日, 这一天的误差, 这一天的官方涨跌幅), …]``(预测值 = 官方涨跌幅 + 误差);
    ``nav_rates``:这只基金全部净值日的官方涨跌幅。返回 ``{"shift", "n", "mae", "shifted_mae"}``——
    挪一个净值日(``+1`` 后一个、``-1`` 前一个)之后误差明显更小的那个方向;没有就返回 None。
    只说明「这只基金的预测与相邻净值日更合拍」,值得人去核净值日模式的配置,不代表配置一定错了。
    """
    days = sorted(day for day, rate in nav_rates.items() if isinstance(rate, (int, float)) and not isinstance(rate, bool))
    position = {day: index for index, day in enumerate(days)}
    best = None
    for shift in (1, -1):
        base, moved = [], []
        for day, error, official in rows:
            index = position.get(day)
            if index is None or official is None or not 0 <= index + shift < len(days):
                continue
            prediction = official + error
            base.append(error)
            moved.append(prediction - nav_rates[days[index + shift]])
        if len(base) < NAV_SHIFT_MIN_SAMPLES:
            continue
        mae, shifted = _mean_abs(base), _mean_abs(moved)
        if shifted <= NAV_SHIFT_MAX_RATIO * mae and mae - shifted >= NAV_SHIFT_MIN_GAIN_PP:
            if best is None or shifted < best["shifted_mae"]:
                best = {"shift": shift, "n": len(base), "mae": round(mae, 4), "shifted_mae": round(shifted, 4)}
    return best


def factor_usage(snapshot_funds: dict, candidate: str, leg_weight: float) -> tuple[int, dict]:
    """参数快照里某个候选的因子使用情况 → ``(有这个候选参数的基金数, {因子: 权重达到门槛的基金数})``。"""
    funds, counts = 0, {}
    for fund in snapshot_funds.values() if isinstance(snapshot_funds, dict) else ():
        params = fund.get(candidate) if isinstance(fund, dict) else None
        weights = params.get("weights") if isinstance(params, dict) else None
        if not isinstance(weights, dict):
            continue
        funds += 1
        for code, weight in weights.items():
            if isinstance(weight, (int, float)) and not isinstance(weight, bool) and weight >= leg_weight > 0:
                counts[code] = counts.get(code, 0) + 1
    return funds, counts


def factor_review(lab: str, candidate: str, pool, funds: int, counts: dict, *, core_pool=None) -> list[dict]:
    """因子增删的建议(清单是代码常量,增删走 Review;这里只列依据):

    - ``factor_never_used``:池子里这些因子,在所有基金的参数里权重都没到门槛;
    - ``factor_candidate_for_core``(给了 ``core_pool`` 才判):只在扩展池里的因子,两成以上的基金都用到了。
    """
    if funds < FACTOR_MIN_FUNDS:
        return []
    out = []
    unused = [code for code in pool if not counts.get(code)]
    if unused:
        out.append({"kind": "factor_never_used", "lab": lab, "candidate": candidate, "funds": funds,
                    "count": len(unused), "factors": unused[:FACTOR_LIST_MAX]})
    if core_pool is not None:
        core = set(core_pool)
        wide = sorted(((counts[code], code) for code in pool if code not in core
                       and counts.get(code, 0) >= FACTOR_WIDE_SHARE * funds), reverse=True)
        if wide:
            out.append({"kind": "factor_candidate_for_core", "lab": lab, "candidate": candidate, "funds": funds,
                        "factors": [{"code": code, "funds": used} for used, code in wide[:FACTOR_LIST_MAX]]})
    return out

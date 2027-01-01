"""离线验证:整套重放、封存验证、误报率试验(v1.15.2,统一估值系统分支三;方案 12.4,合同第 8 节)。

只在离线工具 ``scripts/valuation_offline.py`` 里用,不进定时任务、不进主服务;训练调用记账台的同一套函数
(numpy / scipy)。这里的数都是**事后重放**,不是前向样本:只用来检验「晋升流程本身会不会乱晋升」和看方向,
不能当成上线后的准确度,更不能拿来给某只基金晋升候选。

**整套重放**(``walk_forward``):对历史上的每个净值日,只用这一天之前的净值与因子历史按每晚任务的同一个函数训练,
再用这一天的因子涨跌幅预测、与当天的官方涨跌幅比。与真实记账的差别:

- 因子用的是日线口径的收盘涨跌幅,不是收盘采样的报价;跟踪型的锚不用参考净值。
- 「现行算法」没有长历史可重放,用代理:有锚的基金取「锚的涨跌 × 1」,没有锚的固收基金取「此前 20 个净值日涨跌的均值」
  (互认的均值份额取此前五个连续共同开市日)。代理不含现行算法的偏移与校准。
- 可以每隔几天才重学一次参数(``retrain_every``),省时间;缺省每天重学,与每晚任务一致。

**误报率试验**(``false_promotion_trial``,协议 ``false_promotion_trial``):在重放出来的误差上人为制造「挑战者其实没有优势」
的情形,把冠军管理的**正式流程原样联合跑一遍**——全部候选在同一遍里参评,共用每只基金的冠军状态、冷却、重试预算,
每周全部检验一起做整批控制——看有多少没有优势的挑战者过关:

- 同等准确:把 A 股交易日历(不是「有样本的日子」)切成每 5 个交易日一块,每块掷一次硬币;正面那一块的日子上,
  每一次检验里挑战者与冠军的误差对调(``champion.common_errors`` 的 ``swap_days``)。同一枚硬币管全部基金、全部候选。
  只有一个候选时,这就是协议写的「候选误差与对照误差对调」;几个候选共用一个对照时,没有一份「整体对调后的数据」
  可言,所以对调落在每一对比较上——每一次检验各自面对的,仍是协议要的那种「两边可以互换」的数据。
- 明显更差:全部候选的预测一起换成各自错后 1～5 个**交易日**(按日历数)的预测;错后的那一天这只基金没有预测,
  这一天就缺样,不拿更早的顶替。

过关的挑战者包括晋升的候选,也包括回退成功的上一任冠军(协议把回退定义为「旧冠军对新冠军的一次晋升」):
``share`` = (晋升数 + 回退数) ÷ 全部检验数;另单独报新候选的晋升率 ``promotion_share`` = 晋升数 ÷ 晋升检验数。

**封存验证**(``sealed_summary``):只统计候选定义冻结之后的日子。冻结之前的日子是定公式时看过的,不算封存。

**三个实例**:境内实例如上。港股、美股截面(``lab="hk"`` / ``"us"``)的训练历史本来就是按净值日存的人民币口径
涨跌，互认对冲份额用另存的本币涨跌。训练与预测调各自实例的函数(``overseas.train`` /
``overseas.predict_fund``);对照的代理同样是「锚的涨跌 × 1」。净值日都是 A 股交易日,分块、错后用同一份日历。
"""
from __future__ import annotations

import random
from datetime import date, timedelta

from core.candidate_lab import capture, contract, nightly, overseas, second_source, universe
from core.valuation import champion, mutual_sessions

BASELINE_MEAN_WINDOW = 20            # 没有锚的固收基金:现行均值法 = 此前 20 个净值日涨跌的均值
BLOCK_TRADING_DAYS = 5
TRIAL_EQUAL = "equal_skill"
TRIAL_WORSE = "clearly_worse"
# 候选定义冻结的日子(各实例第一批合格样本之前):封存验证只认这一天及之后。
FREEZE_DATE = {"cn": "2026-11-12", "hk": "2026-11-12", "us": "2026-11-12"}


def _before(series: dict, day: str) -> dict:
    result = {}
    for code, rows in series.items():
        past = {d: value for d, value in rows.items() if d < day}
        result[code] = (second_source.MaskedSeries(past, rows.excluded)
                        if isinstance(rows, second_source.MaskedSeries) else past)
    return result


def _pseudo_quote(rate: float) -> dict:
    """把一天的涨跌幅(百分点)包成预测函数认的报价形状(指数口径:现价 ÷ 昨收)。"""
    return {"sec_type": "ZS", "price": 100.0 * (1.0 + rate / 100.0), "prev_close": 100.0}


def _baseline_proxy(prof: dict, nav_rows: dict, anchor_rate, day: str):
    """现行算法的代理:有锚取锚的涨跌;没有锚取此前 20 个净值日涨跌的均值;都没有返回 None。"""
    if prof["anchor"]:
        return anchor_rate
    if universe.mean_profile(prof):
        recent = []
        for _ in range(5):
            previous = mutual_sessions.preceding_joint(day)
            if not previous or nav_rows.get(previous.isoformat()) is None:
                return None
            day = previous.isoformat()
            recent.append(nav_rows[day])
        return round(sum(recent) / len(recent), 4)
    earlier = [nav_rows[d] for d in sorted(d for d in nav_rows if d < day and nav_rows[d] is not None)]
    earlier = earlier[-BASELINE_MEAN_WINDOW:]
    if len(earlier) < BASELINE_MEAN_WINDOW:
        return None
    return sum(earlier) / len(earlier)


_USABLE_SNAPSHOT = {"usable": True, "reason": "", "generation": 0}


def _predict_domestic(prof: dict, rates: dict, day: str, fund_params) -> dict:
    """境内实例:一只基金这一天各候选的预测(记账台采样用的同一个函数)。"""
    anchor = prof["anchor"]
    anchor_rate = rates.get(anchor) if anchor else None
    names = [spec.name for spec in universe.applicable(prof)]
    quotes = {anchor: _pseudo_quote(anchor_rate)} if anchor_rate is not None else {}
    _source, _rate, preds, _skipped = capture.predict_fund(
        anchor=anchor, candidates=names, quotes=quotes, problems={leg: "" for leg in rates}, rates=rates,
        snap=_USABLE_SNAPSHOT, fund_params=fund_params,
    )
    return preds


def lab_functions(lab: str):
    """一个实例重放用的训练与预测函数 → ``(train(profiles, nav, factors, previous), predict(prof, rates, day, params))``。"""
    if lab == "cn":
        return nightly.train, _predict_domestic
    spec = overseas.LABS[lab]

    def train(profiles, nav_history, factor_history, previous):
        return overseas.train(spec, profiles, nav_history, factor_history, previous)

    def predict(prof, rates, day, fund_params):
        names = [item.name for item in overseas.applicable(prof, spec)]
        _anchor_rate, preds, _skipped, _legs = overseas.predict_fund(
            anchor=prof["anchor"], candidates=names, rates=rates, snap=_USABLE_SNAPSHOT, fund_params=fund_params,
            target_iso=day,
        )
        return preds

    return train, predict


def walk_forward(profiles: dict, nav_history: dict, factor_history: dict, *, days, retrain_every: int = 1,
                 train=None, lab: str = "cn") -> dict:
    """整套重放 → ``{"panel": {代码: [{"day", "official", "baseline", "preds"}…]}, "days", "retrained"}``。

    ``days`` 是要重放的净值日(升序)。每一天只用它之前的历史训练;``retrain_every`` > 1 时沿用最近一次学出的参数。
    ``lab`` 决定用哪个实例的训练与预测函数;``train`` 给了就用给的(测试用)。
    """
    nav_history = {code: universe.training_nav(profiles.get(code, {}), rows)
                   for code, rows in nav_history.items()}
    lab_train, predict = lab_functions(lab)
    train = lab_train if train is None else train
    panel: dict = {}
    body, retrained = None, 0
    for step, day in enumerate(sorted(days)):
        if body is None or step % max(1, retrain_every) == 0:
            body = train(profiles, _before(nav_history, day), _before(factor_history, day), body)
            retrained += 1
        rates = {code: rows[day] for code, rows in factor_history.items() if rows.get(day) is not None}
        for code in sorted(profiles):
            prof = profiles[code]
            official = (nav_history.get(code) or {}).get(day)
            if official is None:
                continue
            anchor = prof["anchor"]
            inputs = overseas.factor_inputs(prof, rates)
            anchor_rate = inputs.get(anchor) if anchor else None
            preds = predict(prof, inputs, day, body["funds"].get(code))
            baseline = _baseline_proxy(prof, nav_history.get(code) or {}, anchor_rate, day)
            if baseline is None or not preds:
                continue
            panel.setdefault(code, []).append({
                "day": day, "official": float(official), "baseline": round(float(baseline), contract.RATE_DIGITS),
                "preds": preds,
            })
    return {"panel": panel, "days": len(days), "retrained": retrained}


def candidate_names(panel: dict) -> list[str]:
    names = {name for rows in panel.values() for row in rows for name in row["preds"]}
    order = {spec.name: index for index, spec in enumerate((*contract.CANDIDATES, *overseas.CANDIDATES))}
    return sorted(names, key=lambda name: (order.get(name, len(order)), name))


def summary(panel: dict, *, since: str = "", portfolio_of: dict | None = None) -> dict:
    """各候选在重放里的平均绝对误差,与同一批日子上代理对照的平均绝对误差。

    ``portfolio_of``(``{代码: 所属组合的代表代码}``,正式分类里的份额关系)给了的话,同一组合的各份额在同一天
    只算一次(方案 4.1:误差样本按「组合 + 日期」去重)——它们是同一个投资组合,不是几份独立的证据。
    """
    out = {}
    portfolio_of = portfolio_of or {}
    for name in candidate_names(panel):
        cand, base, seen = [], [], set()
        for code in sorted(panel):
            for row in panel[code]:
                key = (portfolio_of.get(code, code), row["day"])
                if row["day"] >= since and name in row["preds"] and key in seen:
                    continue
                if row["day"] >= since and name in row["preds"]:
                    seen.add(key)
                    cand.append(abs(row["preds"][name] - row["official"]))
                    base.append(abs(row["baseline"] - row["official"]))
        if cand:
            out[name] = {"n": len(cand), "candidate_mae": round(sum(cand) / len(cand), 4),
                         "baseline_mae": round(sum(base) / len(base), 4)}
    return out


def sealed_summary(panel: dict, lab: str, *, portfolio_of: dict | None = None) -> dict:
    """封存验证:只统计候选定义冻结之后的日子。"""
    freeze = FREEZE_DATE[lab]
    days = sorted({row["day"] for rows in panel.values() for row in rows if row["day"] >= freeze})
    return {"freeze_date": freeze, "sealed_days": len(days),
            "candidates": summary(panel, since=freeze, portfolio_of=portfolio_of)}


def _trading_days(panel: dict) -> list[str]:
    return sorted({row["day"] for rows in panel.values() for row in rows})


def trading_calendar_between(first: str, last: str, is_trading_day) -> list[str]:
    """``first`` 到 ``last``(含两端)之间的全部 A 股交易日。分块、错后都按它数,不按「有样本的日子」数。"""
    out, cursor, end = [], date.fromisoformat(first), date.fromisoformat(last)
    while cursor <= end:
        if is_trading_day(cursor):
            out.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return out


def calendar_blocks(calendar: list[str]) -> list[list[str]]:
    """把交易日历切成每 ``BLOCK_TRADING_DAYS`` 个交易日一块(最后一块可以不满)。"""
    return [calendar[index:index + BLOCK_TRADING_DAYS] for index in range(0, len(calendar), BLOCK_TRADING_DAYS)]


def _evaluation_days(first: str, last: str, is_trading_day) -> list[date]:
    """重放区间里每一周的第一个交易日(评价日);最后一个评价日是最后一个样本之后的那一周。"""
    out, cursor = [], date.fromisoformat(first)
    end = date.fromisoformat(last) + timedelta(days=7)
    seen = set()
    while cursor <= end:
        day = champion.first_trading_day_of_week(cursor, is_trading_day)
        if day is not None and day not in seen and day > date.fromisoformat(first):
            seen.add(day)
            out.append(day)
        cursor += timedelta(days=7)
    return out


def joint_samples(panel: dict, *, lag: int = 0, calendar: list[str] | None = None) -> dict:
    """重放结果 → 冠军管理认的样本,**每只基金的全部候选在同一份样本里**(正式流程就是这样喂的)。

    ``lag`` > 0:每个候选的预测换成它 ``lag`` 个交易日之前的预测(按 ``calendar`` 数,必须给)。那一天不在日历里、
    或者这只基金那一天没有这个候选的预测,这个候选在这一天就没有误差(缺样),不拿更早的顶替。
    没有任何候选误差的日子不要。
    """
    if lag and calendar is None:
        raise ValueError("lag needs the trading calendar")
    position = {day: index for index, day in enumerate(calendar or ())}
    out = {}
    for code, rows in panel.items():
        by_day = {row["day"]: row for row in rows}
        picked = []
        for row in rows:
            source = row
            if lag:
                index = position.get(row["day"])
                source = by_day.get(calendar[index - lag]) if index is not None and index >= lag else None
            if source is None:
                continue
            errors = {name: value - row["official"] for name, value in source["preds"].items()}
            if errors:
                picked.append(champion.Sample(row["day"], errors, row["baseline"] - row["official"], row["official"]))
        if picked:
            out[code] = picked
    return out


_COUNT_KEYS = ("tests", "promotion_tests", "rollback_tests", "promotions", "rollbacks", "batches")


def promotion_run(samples: dict, *, lab: str, is_trading_day, swap_days=frozenset()) -> dict:
    """在一份样本上把每周的批次从头跑到尾(冠军状态逐周传下去,全部候选一起)→ 各项计数。

    ``tests`` 是全部检验;按种类分成 ``promotion_tests``(新候选挑战)与 ``rollback_tests``(上一任冠军挑战现任)。
    ``promotions`` / ``rollbacks`` 是过关并真的换了冠军的次数。
    """
    counts = dict.fromkeys(_COUNT_KEYS, 0)
    days = sorted({sample.day for rows in samples.values() for sample in rows})
    if not days:
        return counts
    funds = {}
    for as_of in _evaluation_days(days[0], days[-1], is_trading_day):
        cutoff = as_of.isoformat()
        visible = {code: [s for s in rows if s.day < cutoff] for code, rows in samples.items()}
        visible = {code: rows for code, rows in visible.items() if rows}
        if not visible:
            continue
        result = champion.evaluate_batch(as_of=as_of, samples_by_lab={lab: visible}, funds=funds,
                                         is_trading_day=is_trading_day, swap_days=swap_days)
        funds.update(result["funds_after"])
        counts["batches"] += 1
        counts["tests"] += len(result["tests"])
        counts["rollback_tests"] += sum(1 for item in result["tests"] if item["kind"] == champion.ACTION_ROLLBACK)
        counts["promotions"] += sum(1 for item in result["decisions"] if item["action"] == champion.ACTION_PROMOTE)
        counts["rollbacks"] += sum(1 for item in result["decisions"] if item["action"] == champion.ACTION_ROLLBACK)
    counts["promotion_tests"] = counts["tests"] - counts["rollback_tests"]
    return counts


def _mean(values):
    return sum(values) / len(values) if values else None


def false_promotion_trial(panel: dict, kind: str, *, lab: str, is_trading_day, replications: int | None = None,
                          protocol: dict | None = None) -> dict:
    """协议里的误报率试验 → ``{"share", "promotion_share", "promotions_per_batch", "acceptance", "passed", …}``。

    ``share`` 是「没有优势的挑战者过关的检验(晋升 + 回退)占全部检验的比例」在各次重复上的平均,验收看它;
    ``promotion_share`` 是「新候选晋升数 ÷ 晋升检验数」的平均,只作参考。一次检验都没有的重复不计入平均。
    """
    protocol = contract.load_protocol() if protocol is None else protocol
    trial = protocol["false_promotion_trial"]
    days = _trading_days(panel)
    names = candidate_names(panel)
    calendar = trading_calendar_between(days[0], days[-1], is_trading_day) if days else []
    if kind == TRIAL_EQUAL:
        spec = trial[TRIAL_EQUAL]
        runs = spec["replications"] if replications is None else replications
        blocks = calendar_blocks(calendar)
        plain = joint_samples(panel)
        plans = []
        for rep in range(runs):
            rng = random.Random(spec["seed"] + rep)             # nosec B311  统计试验,不是安全用途
            heads = frozenset(day for block in blocks if rng.random() < 0.5 for day in block)
            plans.append((plain, heads))
        acceptance = 0.05
    elif kind == TRIAL_WORSE:
        runs = BLOCK_TRADING_DAYS if replications is None else min(replications, BLOCK_TRADING_DAYS)
        plans = [(joint_samples(panel, lag=lag, calendar=calendar), frozenset()) for lag in range(1, runs + 1)]
        acceptance = 0.01
    else:
        raise ValueError(f"unknown trial: {kind!r}")
    shares, promotion_shares, per_batch = [], [], []
    totals = dict.fromkeys(_COUNT_KEYS, 0)
    per_replication = []
    for samples, heads in plans:
        counts = promotion_run(samples, lab=lab, is_trading_day=is_trading_day, swap_days=heads)
        per_replication.append(counts)
        for key in totals:
            totals[key] += counts[key]
        if counts["tests"]:
            shares.append((counts["promotions"] + counts["rollbacks"]) / counts["tests"])
        if counts["promotion_tests"]:
            promotion_shares.append(counts["promotions"] / counts["promotion_tests"])
        if counts["batches"]:
            per_batch.append(counts["promotions"] / counts["batches"])
    share, promotion_share = _mean(shares), _mean(promotion_shares)
    ordered = sorted(shares)
    return {
        "kind": kind, "replications": len(plans), "candidates": names, "funds": len(panel), "days": len(days),
        "calendar_days": len(calendar), **totals,
        "share": round(share, 6) if share is not None else None,
        "promotion_share": round(promotion_share, 6) if promotion_share is not None else None,
        "promotions_per_batch": round(_mean(per_batch), 4) if per_batch else None,
        # 分布要和平均值一起看:各次重复的比例里的中位数、最大值、超过验收线的次数
        "share_median": round(ordered[len(ordered) // 2], 6) if ordered else None,
        "share_max": round(ordered[-1], 6) if ordered else None,
        "replications_over_acceptance": sum(1 for value in shares if value > acceptance),
        "acceptance": acceptance, "passed": bool(share is not None and share <= acceptance),
        "per_replication": per_replication,
    }

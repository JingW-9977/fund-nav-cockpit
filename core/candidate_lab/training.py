"""每晚学习参数的纯函数:只吃「净值日 → 涨跌幅」的字典,不做任何 IO。

训练只用调用方传进来的历史。调用方负责保证这些历史在生成参数快照那一刻都已经可得
(方案 6.6:还没公布的净值不能进训练窗口)。

数值与离线回放(evidence/backtest_cn.py、backtest_bond.py)一致;组合型另加方案 6.2 的四个上限。
"""
from __future__ import annotations

import math

import numpy as np
from scipy.optimize import nnls

from core.candidate_lab import contract as c
from core.candidate_lab.second_source import MaskedSeries


def _excluded_days(factor_rates, codes):
    """只从当前池（含池外锚）取异常日，先删训练行再向前补足窗口。"""
    return {day for code in codes if isinstance(rows := factor_rates.get(code), MaskedSeries)
            for day in rows.excluded}


def _clean(series, limit):
    out = {}
    if not isinstance(series, dict):
        return out
    for day, value in series.items():
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and abs(number) < limit:
            out[str(day)] = number
    return out


def _round(value) -> float:
    return round(float(value), c.PARAM_DIGITS)


def tracking_prior(fund_name: str) -> float:
    """跟踪型系数的先验:名称像被动产品的取 0.95,其余取 1。只影响收缩的方向,权重很小。"""
    name = str(fund_name or "")
    passive = any(token in name for token in ("联接", "指数", "ETF", "LOF")) and "增强" not in name
    return c.TRACK_PRIOR_PASSIVE if passive else c.TRACK_PRIOR_DEFAULT


def fit_tracking(nav, anchor, *, prior):
    """跟踪型系数 → ``{beta, n, first, last}``;共同样本不足返回 None。"""
    y = _clean(nav, c.OUTLIER_RATE_EQUITY)
    a = _clean(anchor, c.OUTLIER_RATE_EQUITY)
    days = sorted(set(y) & set(a))[-c.TRAIN_WINDOW:]
    if len(days) < c.TRAIN_MIN_ROWS:
        return None
    yv = np.array([y[d] for d in days])
    av = np.array([a[d] for d in days])
    beta = (float(av @ yv) + c.TRACK_RIDGE * prior) / (float(av @ av) + c.TRACK_RIDGE)
    beta = min(c.TRACK_BETA_MAX, max(c.TRACK_BETA_MIN, beta))
    return {"beta": _round(beta), "n": len(days), "first": days[0], "last": days[-1]}


def _nnls_with_prior(matrix, target, prior, ridge):
    k = matrix.shape[1]
    stacked = np.vstack([matrix, math.sqrt(ridge) * np.eye(k)])
    rhs = np.concatenate([target, math.sqrt(ridge) * prior])
    weights, _ = nnls(stacked, rhs, maxiter=max(2000, 10 * k))
    return weights


def _static_target(matrix, target, codes, anchor, prior):
    """不看上一份参数的目标权重:满足有效因子个数、单因子权重、按波动折算的总暴露三个上限。"""
    prior_vec = np.zeros(len(codes))
    anchor_index = codes.index(anchor)
    prior_vec[anchor_index] = prior
    weights = _nnls_with_prior(matrix, target, prior_vec, c.COMBO_RIDGE)
    capped = []
    # ① 有效因子个数上限(锚算在内):按「权重 × 该因子波动」留下贡献最大的,再拟合一次。
    active = [int(i) for i in np.where(weights >= c.COMBO_ACTIVE_WEIGHT)[0]]
    if len(active) > c.COMBO_MAX_ACTIVE_FACTORS:
        contribution = weights * matrix.std(axis=0)
        others = sorted((i for i in active if i != anchor_index), key=lambda i: -contribution[i])
        cols = sorted(set(others[:c.COMBO_MAX_ACTIVE_FACTORS - 1]) | {anchor_index})
        sub = _nnls_with_prior(matrix[:, cols], target, prior_vec[cols], c.COMBO_RIDGE)
        weights = np.zeros(len(codes))
        weights[cols] = sub
        capped.append("active_factors")
    weights[weights < c.COMBO_LEG_WEIGHT] = 0.0
    # ② 单因子权重上限。
    if (weights > c.COMBO_MAX_SINGLE_WEIGHT).any():
        weights = np.minimum(weights, c.COMBO_MAX_SINGLE_WEIGHT)
        capped.append("single_weight")
    # ③ 按波动折算的总暴露上限:预测的波动不超过基金自身波动的固定倍数。只会把权重按比例缩小。
    fund_vol = float(target.std())
    pred_vol = float((matrix @ weights).std())
    if pred_vol > c.COMBO_MAX_VOL_RATIO * fund_vol:
        weights = weights * (c.COMBO_MAX_VOL_RATIO * fund_vol / pred_vol) if pred_vol > 0 else np.zeros(len(codes))
        capped.append("vol_ratio")
    return {code: float(w) for code, w in zip(codes, weights) if w > 0}, capped


def _finalize_weights(weights: dict) -> dict:
    """定稿的权重:六位小数,低于最小权重的清零。上限一律对这份定稿的权重核对。"""
    out = {}
    for code, weight in sorted(weights.items()):
        value = _round(weight)
        if value >= c.COMBO_LEG_WEIGHT:
            out[code] = value
    return out


def combination_violations(weights: dict, *, codes, matrix, target, previous=None) -> list[str]:
    """定稿的权重违反了哪些上限(空列表 = 全部满足)。

    ``codes`` / ``matrix`` 是当前训练窗口里可用的因子及其涨跌幅;``previous`` 是上一份权重(没有传 None)。
    """
    problems = []
    index = {code: i for i, code in enumerate(codes)}
    if any(code not in index for code in weights):
        problems.append("unusable_factor")
    if sum(1 for w in weights.values() if w >= c.COMBO_ACTIVE_WEIGHT) > c.COMBO_MAX_ACTIVE_FACTORS:
        problems.append("active_factors")
    if any(w > c.COMBO_MAX_SINGLE_WEIGHT + 1e-9 for w in weights.values()):
        problems.append("single_weight")
    vector = np.zeros(len(codes))
    for code, weight in weights.items():
        if code in index:
            vector[index[code]] = weight
    if float((matrix @ vector).std()) > c.COMBO_MAX_VOL_RATIO * float(target.std()) + 1e-6:
        problems.append("vol_ratio")
    if previous is not None:                        # 空字典是「上一份权重全为 0」,同样受变动上限约束
        moved = sum(abs(weights.get(code, 0.0) - previous.get(code, 0.0)) for code in set(weights) | set(previous))
        if moved > c.COMBO_MAX_NIGHTLY_CHANGE + 1e-6:
            problems.append("nightly_change")
    return problems


def fit_combination(nav, factor_rates, pool_codes, *, anchor, prior, previous=None):
    """组合型权重。返回三种之一:

    - ``{weights, n, first, last, anchor, stats}``:定稿的权重同时满足四个上限;
    - ``{rejected, n, first, last, anchor}``:四个上限不能同时满足,这一晚不发这个候选的参数;
    - ``None``:样本不足。

    ``previous`` 是上一份快照里这只基金同一公式版本、同一个锚的结果(没有就传 None),可以是参数,也可以是拒发记录:
    - 上一份是拒发记录:训练窗口没变就保持拒发(同一晚重跑不能把拒发跑没了);窗口变了才按「没有上一份」
      重新起步;
    - 训练窗口(起止日与行数)和上一份完全相同时,原样沿用上一份,不重算。否则同一晚重跑、
      或周末没有新净值时再跑,权重会朝目标多挪一步,绕过相邻两晚的变动上限;
    - 窗口变了才重新拟合:先算不看上一份的目标权重,再从上一份朝目标挪,挪多远以「定稿的权重
      四个上限全部满足」为准,逐级缩短步子,直到不挪;连不挪都不满足(例如上一份里的因子在新窗口
      缺了数、必须退出,而退出的量已经超过变动上限)就拒发。拒发之后下一晚没有上一份可比,按目标权重发。
    """
    y = _clean(nav, c.OUTLIER_RATE_EQUITY)
    series = {code: _clean(factor_rates.get(code), c.OUTLIER_RATE_EQUITY) for code in pool_codes}
    if anchor not in series:
        series[anchor] = _clean(factor_rates.get(anchor), c.OUTLIER_RATE_EQUITY)
    anchor_series = series[anchor]
    excluded = _excluded_days(factor_rates, series)
    days = sorted((set(y) & set(anchor_series)) - excluded)[-c.TRAIN_WINDOW:]
    if len(days) < c.TRAIN_MIN_ROWS:
        return None
    # 起止和行数相同也可能替换了中间的遮挡日，恢复训练时也要识别。
    omitted = sorted(day for day in excluded if day in y and days[0] <= day <= max(y))
    same_window = isinstance(previous, dict) and previous.get("excluded_days", []) == omitted and (
        previous.get("first"), previous.get("last"), previous.get("n")) == (days[0], days[-1], len(days))
    if isinstance(previous, dict) and isinstance(previous.get("rejected"), list) and "weights" not in previous:
        if same_window:
            return {key: previous[key] for key in ("rejected", "n", "first", "last", "anchor", "excluded_days") if key in previous}
        previous = None                                 # 拒发过的那个窗口已经过去:重新起步
    previous = previous if isinstance(previous, dict) and isinstance(previous.get("weights"), dict) else None
    if previous is not None and same_window:
        return {key: previous[key] for key in ("weights", "n", "first", "last", "anchor", "stats", "excluded_days") if key in previous}
    # 去掉第二来源异常日后仍有普通缺口的因子整列不用;锚所在的列在这些日子上必然齐全。
    codes = [code for code in series if all(day in series[code] for day in days)]
    target = np.array([y[d] for d in days])
    matrix = np.array([[series[code][d] for code in codes] for d in days])
    window = {"n": len(days), "first": days[0], "last": days[-1], "anchor": anchor}
    if omitted:
        window["excluded_days"] = omitted
    goal, capped = _static_target(matrix, target, codes, anchor, prior)
    before = {str(code): float(w) for code, w in previous["weights"].items()} if previous is not None else None

    def check(weights):
        return combination_violations(weights, codes=codes, matrix=matrix, target=target, previous=before)

    final, step = None, 1.0
    if before is None:
        final = _finalize_weights(goal)
        problems = check(final)
    else:
        usable = set(codes)
        base = {code: w for code, w in before.items() if code in usable}      # 新窗口里缺数的因子必须退出
        forced = sum(w for code, w in before.items() if code not in usable)
        distance = sum(abs(goal.get(code, 0.0) - base.get(code, 0.0)) for code in set(goal) | set(base))
        longest = 1.0 if distance <= 0 else min(1.0, max(0.0, (c.COMBO_MAX_NIGHTLY_CHANGE - forced) / distance))
        problems = []
        for fraction in (1.0, 0.75, 0.5, 0.25, 0.1, 0.0):
            step = longest * fraction
            trial = _finalize_weights({
                code: base.get(code, 0.0) + step * (goal.get(code, 0.0) - base.get(code, 0.0))
                for code in set(goal) | set(base)
            })
            problems = check(trial)
            if not problems:
                final = trial
                break
        if final is not None and step < 1.0:
            capped.append("nightly_change")
    if final is None or problems:
        return {"rejected": problems, **window}
    index = {code: i for i, code in enumerate(codes)}
    vector = np.zeros(len(codes))
    for code, weight in final.items():
        vector[index[code]] = weight
    fund_vol = float(target.std())
    return {
        "weights": final,
        **window,
        "stats": {
            "weight_sum": _round(sum(final.values())),
            "active": sum(1 for w in final.values() if w >= c.COMBO_ACTIVE_WEIGHT),
            "vol_ratio": _round(float((matrix @ vector).std()) / fund_vol) if fund_vol > 0 else None,
            "step": _round(step),
            "capped": capped,
        },
    }


def fit_fixed_income(nav, factor_rates, pool_codes, *, intercept_mode):
    """固收型:截距 + 非负因子权重 → ``{intercept, weights, n, first, last}``;样本不足返回 None。

    截距是「扣掉因子之后的残差中心」(中位数或均值),不代表票息。
    """
    if intercept_mode not in ("median", "mean"):
        raise ValueError("intercept_mode 只能是 median 或 mean")
    y = _clean(nav, c.OUTLIER_RATE_FI_NAV)
    days = sorted(set(y) - _excluded_days(factor_rates, pool_codes))[-c.TRAIN_WINDOW:]
    if len(days) < c.TRAIN_MIN_ROWS:
        return None
    series = {code: _clean(factor_rates.get(code), c.OUTLIER_RATE_FI_FACTOR) for code in pool_codes}
    codes = [code for code in pool_codes if all(day in series[code] for day in days)]
    target = np.array([y[d] for d in days])
    center = np.median if intercept_mode == "median" else np.mean
    if codes:
        matrix = np.array([[series[code][d] for code in codes] for d in days])
        centered = matrix - matrix.mean(axis=0)
        k = len(codes)
        coef, _ = nnls(
            np.vstack([centered, math.sqrt(c.FI_RIDGE) * np.eye(k)]),
            np.concatenate([target - target.mean(), np.zeros(k)]),
            maxiter=max(2000, 10 * k),
        )
        coef[coef < c.FI_LEG_WEIGHT] = 0.0
        intercept = float(center(target - matrix @ coef))
        weights = {code: _round(w) for code, w in zip(codes, coef) if _round(w) > 0}
    else:
        intercept = float(center(target))
        weights = {}
    return {
        "intercept": _round(intercept),
        "weights": dict(sorted(weights.items())),
        "n": len(days),
        "first": days[0],
        "last": days[-1],
    }

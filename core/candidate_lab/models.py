"""四种算法的预测函数。全部是纯函数:输入参数与当轮行情,输出涨跌幅(百分点)。

以后把候选接进注册表、走展示路径时,必须调用这同一批函数,样本才算同一个候选的证据。
"""
from __future__ import annotations

import math

from core.candidate_lab.contract import RATE_DIGITS


def finite(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def predict_tracking(beta, anchor_rate):
    """跟踪型:系数 × 锚的涨跌。任何一个输入不可用返回 None。"""
    b, a = finite(beta), finite(anchor_rate)
    if b is None or a is None:
        return None
    return round(b * a, RATE_DIGITS)


def predict_weighted(weights, rates, *, intercept=0.0, leg_weight=0.0):
    """组合型 / 固收型:截距 + Σ 权重 × 因子涨跌 → ``(涨跌幅 | None, 缺腿列表)``。

    权重达到 ``leg_weight`` 的因子缺行情就是缺腿:不临时改权重,这个候选当天不出预测。
    """
    base = finite(intercept)
    if base is None or not isinstance(weights, dict) or not isinstance(rates, dict):
        return None, []
    total, missing = base, []
    for code in sorted(weights):
        weight = finite(weights[code])
        if weight is None or weight < 0:
            return None, []
        if weight < leg_weight or weight == 0:
            continue
        rate = finite(rates.get(code))
        if rate is None:
            missing.append(code)
            continue
        total += weight * rate
    if missing:
        return None, missing
    return round(total, RATE_DIGITS), []


def predict_constant():
    """净值恒定型:只限摊余成本法货币基金,单位净值不变。"""
    return 0.0

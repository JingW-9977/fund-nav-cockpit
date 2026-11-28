"""最小评价协议里「一个评分窗口怎么算」的参考实现。纯函数,数值全部取自 eval_protocol_v1.json。

这里只把会改变晋升结果的算法定死:窗口统计、P90 的取法、四道晋升闸、单侧配对 t 检验、
Benjamini–Hochberg 过程、同一只基金多个候选过关时选谁。每周怎么组批、重试计数、冷却、
切换与回退的执行在分支三,届时必须调用这里的函数。
"""
from __future__ import annotations

import math

from core.candidate_lab import contract


def _protocol() -> dict:
    return contract.load_protocol()


def p90(values) -> float:
    """最近秩法:升序排列后取第 max(1, ceil(0.9 × n)) 个(从 1 数起)。"""
    ordered = sorted(abs(float(value)) for value in values)
    if not ordered:
        raise ValueError("没有样本")
    return ordered[max(1, math.ceil(0.9 * len(ordered))) - 1]


def window(candidate_errors, baseline_errors):
    """取评分窗口:按净值日升序传入的两列共同样本,留最近 length 个;不足 min_samples 返回 None。"""
    protocol = _protocol()
    if len(candidate_errors) != len(baseline_errors):
        raise ValueError("两列误差必须是同一批净值日")
    length = protocol["scoring_window"]["length"]
    cand = [float(value) for value in candidate_errors][-length:]
    base = [float(value) for value in baseline_errors][-length:]
    if len(cand) < protocol["promotion"]["min_samples"]:
        return None
    return cand, base


def metrics(candidate_errors, baseline_errors):
    """一个评分窗口的统计量;样本不足返回 None。"""
    picked = window(candidate_errors, baseline_errors)
    if picked is None:
        return None
    cand, base = picked
    count = len(cand)
    cand_mae = sum(abs(value) for value in cand) / count
    base_mae = sum(abs(value) for value in base) / count
    gains = [abs(b) - abs(c) for c, b in zip(cand, base)]
    split = count // 2
    tolerance = _protocol()["statistics"]["tolerance"]
    return {
        "n": count,
        "candidate_mae": cand_mae,
        "baseline_mae": base_mae,
        "gain_pp": base_mae - cand_mae,
        "relative_gain": (base_mae - cand_mae) / base_mae if base_mae > tolerance else 0.0,
        "candidate_bias": sum(cand) / count,
        "baseline_bias": sum(base) / count,
        "candidate_p90": p90(cand),
        "baseline_p90": p90(base),
        "early_gain_pp": sum(gains[:split]) / split,
        "late_gain_pp": sum(gains[split:]) / (count - split),
    }


def promotion_gates(stats: dict) -> dict:
    """四道晋升闸各自是否通过,以及是否全部通过。"""
    protocol = _protocol()
    rule, tolerance = protocol["promotion"], protocol["statistics"]["tolerance"]
    gates = {
        "value": stats["gain_pp"] >= rule["min_absolute_gain_pp"] or stats["relative_gain"] >= rule["min_relative_gain"],
        "bias": abs(stats["candidate_bias"]) <= abs(stats["baseline_bias"]) + tolerance,
        "p90": stats["candidate_p90"] <= stats["baseline_p90"] * (1.0 + rule["p90_max_degradation"]) + tolerance,
        "stability": stats["early_gain_pp"] >= -tolerance and stats["late_gain_pp"] >= -tolerance,
    }
    gates["passed"] = all(gates.values())
    return gates


def paired_p_value(candidate_errors, baseline_errors) -> float:
    """单侧配对 t 检验:d = |基准误差| − |候选误差|,备择假设是 d 的均值大于 0。样本不足抛 ValueError。"""
    picked = window(candidate_errors, baseline_errors)
    if picked is None:
        raise ValueError("样本不足")
    cand, base = picked
    gains = [abs(b) - abs(c) for c, b in zip(cand, base)]
    count = len(gains)
    mean = sum(gains) / count
    variance = sum((value - mean) ** 2 for value in gains) / (count - 1)
    if variance <= 0:
        return 0.0 if mean > 0 else 1.0
    from scipy.stats import t as student_t

    return float(student_t.sf(mean / math.sqrt(variance / count), count - 1))


def adjusted_p_value(p_value: float, attempt: int) -> float:
    """跨周重试:第几次参评,p 值就乘几,封顶 1。"""
    if attempt < 1:
        raise ValueError("参评次数从 1 数起")
    return min(1.0, p_value * attempt)


def benjamini_hochberg(p_values) -> list[bool]:
    """整批控制:返回与输入同序的「是否通过」。p 值相同的一并通过或一并不通过。"""
    q = _protocol()["batch_control"]["q"]
    total = len(p_values)
    order = sorted(range(total), key=lambda index: (p_values[index], index))
    cutoff = 0
    for rank, index in enumerate(order, start=1):
        if p_values[index] <= rank / total * q:
            cutoff = rank
    passed = [False] * total
    for index in order[:cutoff]:
        passed[index] = True
    return passed


def pick_winner(passing: dict, order: dict | None = None):
    """同一只基金有多个候选全部过关时选谁:误差下降最多的;再比候选自身的平均误差;再按候选全集里的先后。

    ``passing`` 是 ``{候选名: metrics()}``;没有候选返回 None。``order`` 是「候选全集里的先后」
    (名字 → 序号),缺省取境内实例的候选全集;海外实例与冠军管理(回退检验里的上一任冠军也要排)传自己的。
    """
    if order is None:
        order = {spec.name: index for index, spec in enumerate(contract.CANDIDATES)}
    names = sorted(passing, key=lambda name: (-passing[name]["gain_pp"], passing[name]["candidate_mae"], order[name]))
    return names[0] if names else None

"""离线审计共享的纯标准库统计推断（scripts 层；不 import core / numpy / scipy，无 IO）。

供只读巡检与离线工具并列输出「描述性」统计：前向展示归档巡检、replay 时间块 bootstrap、
影子锚晋升 dry-run 显著性审计、换源原因报表的滞回反事实。**本模块不做任何判定**：
复评触发、晋升、切换的口径一律另行拍板，调用方只能把这里的数字当描述/诊断。

约定（所有公开函数一致）：
- 损失差 ``delta = |基线误差| − |候选误差|``，正数 = 候选更准；单侧检验的 H1 都是
  「候选（挑战者）更准」，即 E[delta] > 0。
- 样本不足（n < ``MIN_T_SAMPLES``）、常数序列（方差为 0）、含 bool / 非数 / 非有限值时
  返回 None，由调用方附原因；绝不抛到调用方的持久化或导出路径。
- 随机重抽一律使用调用方给定种子的独立 ``random.Random`` 实例，不触碰全局随机流，
  也不与调用方已有的重抽流共享状态（固定种子只为可复现，不是密码学用途）。
"""
from __future__ import annotations

import math
import random
from collections.abc import Mapping

# 配对 t / HAC 的最小样本：n≤3 时自由度过小、t 分布尾部极厚，结论无意义，直接不出值。
MIN_T_SAMPLES = 4
_BETACF_MAX_ITER = 300
_BETACF_EPS = 3e-16
_BETACF_TINY = 1e-300


def finite_values(values):
    """全部是有限实数（拒绝 bool / None / 字符串 / NaN / inf）才返回 float 列表，否则 None。"""
    if values is None or isinstance(values, (str, bytes, Mapping)):
        return None
    out = []
    try:
        iterator = iter(values)
    except TypeError:
        return None
    for value in iterator:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            number = float(value)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        out.append(number)
    return out


def _mean(values):
    return math.fsum(values) / len(values)


def _sample_sd(values, mean):
    if len(values) < 2:
        return None
    variance = math.fsum((v - mean) ** 2 for v in values) / (len(values) - 1)
    if not math.isfinite(variance) or variance <= 0:
        return None
    return math.sqrt(variance)


def _betacf(a, b, x):
    """不完全 beta 函数的连分式（Lentz 法），供 ``betai`` 调用。"""
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < _BETACF_TINY:
        d = _BETACF_TINY
    d = 1.0 / d
    h = d
    for m in range(1, _BETACF_MAX_ITER + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        d = _BETACF_TINY if abs(d) < _BETACF_TINY else d
        c = 1.0 + aa / c
        c = _BETACF_TINY if abs(c) < _BETACF_TINY else c
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        d = _BETACF_TINY if abs(d) < _BETACF_TINY else d
        c = 1.0 + aa / c
        c = _BETACF_TINY if abs(c) < _BETACF_TINY else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < _BETACF_EPS:
            break
    return h


def betai(a, b, x):
    """正则化不完全 beta 函数 I_x(a, b)；参数非法返回 None。"""
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
               for v in (a, b, x)) or a <= 0 or b <= 0:
        return None
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    front = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b)
                     + a * math.log(x) + b * math.log1p(-x))
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _betacf(a, b, x) / a
    return 1.0 - front * _betacf(b, a, 1.0 - x) / b


def t_sf(t, df):
    """Student t 分布右尾概率 P(T_df > t)；参数非法返回 None。"""
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
               for v in (t, df)) or df <= 0:
        return None
    tail = betai(df / 2.0, 0.5, df / (df + t * t))
    if tail is None:
        return None
    half = 0.5 * tail
    return half if t > 0 else 1.0 - half


def paired_t_one_sided(delta, *, min_n=MIN_T_SAMPLES):
    """配对单侧 t：H0 E[delta]≤0，H1 E[delta]>0（候选更准）。

    与预测精度检验 DM（Diebold-Mariano）加 HLN 小样本修正、h=1 时恒等（见
    ``dm_hln_one_sided``）。前提是损失差序列本身不相关；有自相关时看 ``hac_t_one_sided``。
    返回 ``{"n", "mean", "sd", "t", "df", "p"}`` 或 None。
    """
    values = finite_values(delta)
    if values is None or len(values) < max(2, int(min_n)):
        return None
    mean = _mean(values)
    sd = _sample_sd(values, mean)
    if sd is None:
        return None
    t = mean / (sd / math.sqrt(len(values)))
    df = len(values) - 1
    p = t_sf(t, df) if math.isfinite(t) else None
    if p is None:
        return None
    return {"n": len(values), "mean": mean, "sd": sd, "t": t, "df": df, "p": p}


def _autocovariance(values, mean, lag):
    n = len(values)
    return math.fsum((values[i] - mean) * (values[i - lag] - mean) for i in range(lag, n)) / n


def dm_hln_one_sided(delta, *, horizon=1, min_n=MIN_T_SAMPLES):
    """DM 检验（矩形核、h−1 阶自协方差）加 HLN 小样本修正，df=n−1 的 t 尾概率。

    ``horizon=1`` 时与 ``paired_t_one_sided`` 恒等（HLN 因子 sqrt((n−1)/n) 恰好抵消
    总体方差与样本方差之差），这里保留通用形态只为让恒等关系可被测试钉住。
    返回 ``{"n", "dm", "dm_hln", "df", "p", "horizon"}`` 或 None。
    """
    values = finite_values(delta)
    if (values is None or not isinstance(horizon, int) or isinstance(horizon, bool)
            or horizon < 1 or len(values) < max(2, int(min_n), horizon + 1)):
        return None
    n = len(values)
    mean = _mean(values)
    variance = _autocovariance(values, mean, 0)
    variance += 2.0 * math.fsum(_autocovariance(values, mean, k) for k in range(1, horizon))
    if not math.isfinite(variance) or variance <= 0:
        return None
    dm = mean / math.sqrt(variance / n)
    factor = (n + 1 - 2 * horizon + horizon * (horizon - 1) / n) / n
    if factor <= 0:
        return None
    dm_hln = dm * math.sqrt(factor)
    p = t_sf(dm_hln, n - 1) if math.isfinite(dm_hln) else None
    if p is None:
        return None
    return {"n": n, "dm": dm, "dm_hln": dm_hln, "df": n - 1, "p": p, "horizon": horizon}


def lag1_autocorr(values):
    """一阶自相关 r1 = Σ(x_t−m)(x_{t−1}−m) / Σ(x_t−m)²；n<3、常数或非有限返回 None。"""
    data = finite_values(values)
    if data is None or len(data) < 3:
        return None
    mean = _mean(data)
    denominator = math.fsum((v - mean) ** 2 for v in data)
    if not math.isfinite(denominator) or denominator <= 0:
        return None
    numerator = math.fsum((data[i] - mean) * (data[i - 1] - mean) for i in range(1, len(data)))
    result = numerator / denominator
    return result if math.isfinite(result) else None


def default_hac_lag(n):
    """Newey-West（1994）带宽经验式 floor(4·(n/100)^(2/9))，至少 1。"""
    if not isinstance(n, int) or isinstance(n, bool) or n < 2:
        return 1
    return max(1, int(math.floor(4.0 * (n / 100.0) ** (2.0 / 9.0))))


def hac_t_one_sided(delta, *, lag=None, min_n=MIN_T_SAMPLES):
    """Newey-West（Bartlett 核）长期方差下的单侧 t：H1 E[delta]>0。

    尾概率按 df=n−1 的 t 分布取（比正态近似保守）。lag 缺省走 ``default_hac_lag``，
    且不超过 n−1。返回 ``{"n", "t", "df", "p", "lag", "long_run_variance"}`` 或 None。
    """
    values = finite_values(delta)
    if values is None or len(values) < max(2, int(min_n)):
        return None
    n = len(values)
    if lag is None:
        lag = default_hac_lag(n)
    if not isinstance(lag, int) or isinstance(lag, bool) or lag < 0:
        return None
    lag = min(lag, n - 1)
    mean = _mean(values)
    long_run = _autocovariance(values, mean, 0)
    for k in range(1, lag + 1):
        long_run += 2.0 * (1.0 - k / (lag + 1.0)) * _autocovariance(values, mean, k)
    if not math.isfinite(long_run) or long_run <= 0:
        return None
    t = mean / math.sqrt(long_run / n)
    p = t_sf(t, n - 1) if math.isfinite(t) else None
    if p is None:
        return None
    return {"n": n, "t": t, "df": n - 1, "p": p, "lag": lag, "long_run_variance": long_run}


def _percentile_bounds(sorted_values, level):
    """与归档 iid bootstrap 同一取位法：B=2000、95% 时取第 49 / 第 1949 个（0 起）。"""
    count = len(sorted_values)
    tail = (1.0 - level) / 2.0
    low = max(0, math.ceil(round(count * tail, 9)) - 1)
    high = min(count - 1, math.ceil(round(count * (1.0 - tail), 9)) - 1)
    return [sorted_values[low], sorted_values[high]]


def circular_block_bootstrap_ci(values, block_length, *, resamples=2000, seed, level=0.95):
    """均值的循环块 bootstrap 百分位区间（Politis-Romano circular block）。

    每次重抽 ceil(n/L) 个起点，各取 L 个首尾相接的连续元素，截到 n 个再求均值。
    L>n 时退化为 L=n（整段循环平移）。只用传入种子的独立 ``random.Random``。
    n<2、L<1、resamples<1、level 不在 (0,1) 或含非有限值返回 None。
    """
    data = finite_values(values)
    if (data is None or len(data) < 2 or not isinstance(block_length, int)
            or isinstance(block_length, bool) or block_length < 1
            or not isinstance(resamples, int) or isinstance(resamples, bool) or resamples < 1
            or not isinstance(level, float) or not 0.0 < level < 1.0):
        return None
    n = len(data)
    length = min(block_length, n)
    blocks = math.ceil(n / length)
    rng = random.Random(seed)  # nosec B311 — 固定种子只为离线复现，非安全用途
    means = []
    for _ in range(resamples):
        draw = []
        for _block in range(blocks):
            start = rng.randrange(n)
            draw.extend(data[(start + j) % n] for j in range(length))
        means.append(math.fsum(draw[:n]) / n)
    means.sort()
    bounds = _percentile_bounds(means, level)
    return bounds if all(math.isfinite(v) for v in bounds) else None


def _p_items(pvalues):
    if isinstance(pvalues, Mapping):
        items = list(pvalues.items())
    else:
        items = list(enumerate(pvalues))
    for _key, value in items:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or not 0.0 <= value <= 1.0):
            return None
    return items


def _shape_like(pvalues, adjusted):
    if isinstance(pvalues, Mapping):
        return dict(adjusted)
    return [adjusted[i] for i in range(len(adjusted))]


def holm_adjust(pvalues):
    """Holm 逐步下降校正后的 p（单调、封顶 1）；输入 dict 或序列，输出同形。非法返回 None。"""
    items = _p_items(pvalues)
    if items is None:
        return None
    k = len(items)
    order = sorted(range(k), key=lambda i: (items[i][1], i))
    adjusted = {}
    running = 0.0
    for rank, index in enumerate(order):
        running = max(running, min(1.0, (k - rank) * items[index][1]))
        adjusted[items[index][0]] = running
    return _shape_like(pvalues, adjusted)


def bonferroni_adjust(pvalues):
    """Bonferroni 校正后的 p（min(1, k·p)）；输入 dict 或序列，输出同形。非法返回 None。"""
    items = _p_items(pvalues)
    if items is None:
        return None
    k = len(items)
    return _shape_like(pvalues, {key: min(1.0, k * value) for key, value in items})


def hysteresis_decision(incumbent_errors, challenger_errors, *, alpha=0.10, min_n=MIN_T_SAMPLES):
    """滞回反事实：挑战者对现任的单侧配对 t p<alpha 才切换（仅供离线审计，不接运行时）。

    两个参数是**同日对齐**的有符号误差序列（调用方负责只取共同日期、且只用决策日之前的
    样本）。返回 ``{"status": "switch"|"stay"|"insufficient", "n", "p", "alpha"}``；
    数据不足 / 常数 / 非有限一律 ``insufficient``，不替调用方猜方向。
    """
    incumbent = finite_values(incumbent_errors)
    challenger = finite_values(challenger_errors)
    if incumbent is None or challenger is None or len(incumbent) != len(challenger):
        return {"status": "insufficient", "n": 0, "p": None, "alpha": alpha}
    delta = [abs(a) - abs(b) for a, b in zip(incumbent, challenger)]
    test = paired_t_one_sided(delta, min_n=min_n)
    if test is None:
        return {"status": "insufficient", "n": len(delta), "p": None, "alpha": alpha}
    status = "switch" if test["p"] < alpha else "stay"
    return {"status": status, "n": test["n"], "p": test["p"], "alpha": alpha}

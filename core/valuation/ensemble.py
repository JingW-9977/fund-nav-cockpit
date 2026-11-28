"""候选择源(v1.0 重构)。

- select_error_driven_details(M3 / v0.6.2):误差驱动择源 —— 读 per-candidate 误差表,候选样本够就
  按共同配对日窗的滚动前序校正后 MAE 选择;不够返 None 让调用方回退现状阶梯。详见 docs/LOGIC.md §十.6。

v1.16.0:基础候选只剩 fit(gsz / hybrid 随天天基金盘中估值下线而退役),引擎里用到本模块的只有
「持仓穿透挑战现役 fit」这一处(methods 显式给出)。此前的混合权重 `calc_gsz_weight` 与盘后失真守门
`reverted_winner_rate` 都要靠 gsz 才成立,已删除。
现状阶梯 _resolve_estimated_rate 留在 LiveMonitorEngine。
"""
from __future__ import annotations

from dataclasses import dataclass

from core.safe_num import finite_mean, safe_finite
from core.valuation import evaluation, registry
from core.valuation.constants import (
    _BIAS_CLAMP_BASE,
    _BIAS_CLAMP_MAE_SLOPE,
    _BIAS_CLAMP_MAX,
    _CANDIDATE_ERROR_MIN_SAMPLES,
    _PROMOTE_STALE_MAX_LAG_DAYS,
    _ROLLING_CORR_MIN_PRIOR,
)

# 误差驱动选源平手时的优先级:基础候选在前(现役,平手最保守、不改变行为),不在名单里的候选(持仓穿透)在后。
# 仅 MAE 完全相等且 |bias| 也相等时才用到。
_SELECT_TIEBREAK = registry.select_tiebreak()


@dataclass(frozen=True)
class ErrorDrivenSelection:
    """误差驱动中选结果及其证据窗口。

    monitor 需要同一窗口继续计算 band 与可信度时使用本结构，避免重新从候选全表猜测
    一套不同的近窗(历史三元组兼容入口 ``select_error_driven`` 已于 2026-10 删除)。
    """

    method: str
    rate: float
    correction: float
    raw_mae: float
    bias: float
    rolling_corrected_mae: float
    residual_mae: float
    dated_diffs: tuple[tuple[str, float], ...]


def rolling_corrected_dated_diffs(
    seq,
    *,
    prior_n: int | None = None,
) -> tuple[tuple[str, float], ...] | None:
    """Replay the additive bias correction with prior observations only.

    ``seq`` must be chronological ``(date, raw_diff)`` pairs.  The first
    ``_ROLLING_CORR_MIN_PRIOR`` rows are warm-up and are not returned.  ``prior_n`` limits the
    correction evidence to the latest N earlier rows; ``None`` preserves the selector's
    historical whole-sequence behaviour.  ``None`` return means a non-finite input or aggregate.
    """
    if prior_n is not None and (
        isinstance(prior_n, bool) or not isinstance(prior_n, int) or prior_n <= 0
    ):
        raise ValueError("prior_n must be a positive integer or None")
    normalized = []
    for date_value, diff in seq:
        diff_f = safe_finite(diff)
        if diff_f is None:
            return None
        normalized.append((date_value, diff_f))

    corrected = []
    for index, (date_value, diff) in enumerate(normalized):
        prior = normalized[:index]
        if prior_n is not None:
            prior = prior[-prior_n:]
        if len(prior) < _ROLLING_CORR_MIN_PRIOR:
            continue
        prior_sum = safe_finite(sum(value for _date, value in prior))
        prior_abs = safe_finite(sum(abs(value) for _date, value in prior))
        if prior_sum is None or prior_abs is None:
            return None
        mean_prior = prior_sum / len(prior)
        mae_prior = prior_abs / len(prior)
        limit_raw = safe_finite(_BIAS_CLAMP_BASE + _BIAS_CLAMP_MAE_SLOPE * mae_prior)
        if limit_raw is None:
            return None
        limit = min(limit_raw, _BIAS_CLAMP_MAX)
        correction = max(-limit, min(limit, mean_prior))
        residual = safe_finite(diff - correction)
        if residual is None:
            return None
        corrected.append((date_value, residual))
    return tuple(corrected)


def _rolling_corrected_mae(seq) -> float | None:
    """滚动前序「校正后 MAE」—— select_error_driven_details 的打分键(v1.9.6 P2-1)。

    seq = [(date, diff)] 共同窗口按时间**升序**(evaluation.comparable_dated_diffs)。
    模拟真实在线自校正:样本 i 的 correction 只用 i 之前的前序样本 bias(clamp 公式与
    应用侧完全同,limit 随前序 MAE 放宽)。**绝不用同窗全体算 bias 再评同窗自己** —— 那是
    泄漏自美化(小样本下把任何候选的 MAD-around-mean 都压低)。
    codex R3-#1:前 _ROLLING_CORR_MIN_PRIOR 条**仅 warm-up、不计入评分** —— 8~10 条短窗里
    2 条未校正 raw 占比 25%,会稀释可校正候选的真实优势(探针:恒 +1.0 的 gsz 全窗校正后
    残差 0.2,旧算含 warm-up 得 0.4,反输给 ±0.3 交替的 fit)。各候选同窗同 warm-up,公平。
    返回评分窗 mean(|diff_i − corr_i|);seq 短到没有评分样本时(直调防御,资格窗 ≥8 不会
    发生)回退全窗 raw MAE。
    """
    corrected = rolling_corrected_dated_diffs(seq)
    if corrected is None:
        return None
    abs_errs = [abs(diff) for _date, diff in corrected]
    if not abs_errs:
        if not seq:
            return 0.0
        raw_values = [safe_finite(diff) for _date, diff in seq]
        if any(value is None for value in raw_values):
            return None
        raw_mae = finite_mean([abs(value) for value in raw_values])
        return round(raw_mae, 12) if raw_mae is not None else None
    # round 12 位消浮点累积毛刺:恒定序列(如 0.1×8)全额校正后理论为 0,但 0.1 的二进制
    # 误差累出 ~1e-17,会让「都该平手落 |bias| 二级键」的比较被噪声劫持(0.5 系精确 0 反胜)。
    # 业务量级 pp(1e-4 精度),12 位无损。
    score = finite_mean(abs_errs)
    return round(score, 12) if score is not None else None


def _fresh_candidate_tables(candidate_rates, errors, selected_methods, min_samples):
    """v1.10.16 C 批:误差驱动择源的相对陈旧度过滤,返回可参评候选的误差表 {method: rows}。

    参评资格按序:当前公式表(调用方已经 `candidate_errors_for_current_formulas`)→ 今日
    rate **有限**(None / NaN / inf 都不算)→ 单表有效样本(合法 date + 有限 diff)≥ min_samples
    → 相对陈旧度:以上述候选中**最新有效样本日**为基准,落后基准超过
    _PROMOTE_STALE_MAX_LAG_DAYS(7)个自然日的候选不参评,恰好 7 天保留 —— 与
    `shadow.py` 影子锦标赛 `lag > 常量` 同一边界,不另定义第二个 7。

    基准不读墙上时间:全部候选同样陈旧时没有人被拒(绝对时效策略另议)。基准只由「rate
    有限且样本够」的候选提供 —— 只有一条新样本、或今日 rate 不可用的候选,不能充当时间基准
    把其他候选全部挤掉;伪日期行进不了有效样本集合,也就关不掉这道闸。
    注意这里的基准是「参评候选里最新者」,影子锦标赛的基准是「现役 fit 表」,两者策略不同,
    刻意不合并成同一实现。
    """
    pool = {}
    latest = {}
    for method in selected_methods:
        if safe_finite(candidate_rates.get(method)) is None:
            continue
        rows = errors.get(method)
        newest = evaluation.latest_valid_sample_date(rows, min_samples=min_samples)
        if newest is None:
            continue
        pool[method] = rows
        latest[method] = newest
    if not pool:
        return {}
    baseline = max(latest.values())
    return {
        method: rows
        for method, rows in pool.items()
        if (baseline - latest[method]).days <= _PROMOTE_STALE_MAX_LAG_DAYS
    }


def select_error_driven_details(
    candidate_rates,
    candidate_errors,
    min_qualified=2,
    *,
    methods=None,
    min_samples=_CANDIDATE_ERROR_MIN_SAMPLES,
):
    """误差驱动择源及诊断。返回 :class:`ErrorDrivenSelection` 或 None。

    None = 不够资格,调用方回退现状 _resolve_estimated_rate 阶梯 + 全局 offset。命中时:
      - method:中选候选的名字;
      - rate:该候选今日 raw 涨幅(写 pending / error_history 配对用,不含修正);
      - correction:该候选近窗口 signed bias 经自适应 clamp 后的自校正量,调用方
        est = rate − correction。clamp 上限随 winner 自身近窗 MAE 放宽(v1.8.11):
        limit = min(_BIAS_CLAMP_BASE + _BIAS_CLAMP_MAE_SLOPE×mae, _BIAS_CLAMP_MAX) ——
        域内小 MAE 时 ≈ 旧固定 0.5 口径,QDII 大 MAE 时最高 1.5,系统性偏差修得动。

    candidate_rates:{method: r|None}(基础候选由 _candidate_snapshot 出,挑战者由调用方并入)。
    candidate_errors:cache[code]['candidate_errors'] dict 或 None。
    资格(qualified,v1.9.3 #3):今日 rate 非 None 的候选在**共同日期窗口**(≥min 样本个
    共同日期)上打分才互相可比 —— 各取各窗横比是伪比较(两表日期可完全不重叠);
    共同日期凑不齐则回退现状阶梯(evaluation.comparable_dated_diffs)。
    ≥ min_qualified(默认 2)个 qualified 才选 —— 误差驱动本质是"比较谁更准",能真比较才动手
    (决策 Q2)。选择键(v1.9.6 P2-1):滚动前序**校正后 MAE** 升序 —— 择源目标须与展示目标
    一致(展示 est=raw−correction;raw MAE 会淘汰 bias 稳定、校正后更准的候选,探针:恒定
    bias 0.6 的候选校正后 ~0.15,raw MAE 0.5 的另一候选校正无益,旧键选后者、新键选前者)
    → |bias| 升序(更稳/更可校正)→ _SELECT_TIEBREAK 优先级。correction 仍用全窗 bias
    (应用时点的最优估计,与打分的滚动模拟不冲突)。
    v1 不加 hysteresis(决策 Q3),靠窗口 + |bias| 平手自然平滑。

    v1.10.16 C 批:共同日期窗口之前先做**相对陈旧度过滤**(`_fresh_candidate_tables`):
    以可参评候选中最新有效样本日为基准,落后超过 _PROMOTE_STALE_MAX_LAG_DAYS 天的候选
    不参评 —— 停报价 / 停配对的候选不能借"自己那扇旧窗"参赛(同影子锦标赛的闸,边界一致)。
    剔除后仍须满足「≥ min_qualified 个候选、≥ min_samples 个共同日期」,不足照旧返 None。
    正常新鲜样本下窗口与打分与过滤前完全一致。
    """
    if not isinstance(candidate_rates, dict):
        return None
    errors = evaluation.candidate_errors_for_current_formulas(candidate_errors)
    selected_methods = tuple(methods) if methods is not None else registry.default_pool()
    tables = _fresh_candidate_tables(candidate_rates, errors, selected_methods, min_samples)
    seqs = evaluation.comparable_dated_diffs(tables, min_samples=min_samples)
    qualified = []
    for method, seq in seqs.items():
        diffs = [v for _, v in seq]
        rate = safe_finite(candidate_rates[method])
        mae = finite_mean([abs(v) for v in diffs])
        bias = finite_mean(diffs)
        cmae = _rolling_corrected_mae(seq)
        if rate is None or mae is None or bias is None or cmae is None:
            continue
        limit_raw = safe_finite(_BIAS_CLAMP_BASE + _BIAS_CLAMP_MAE_SLOPE * mae)
        if limit_raw is None:
            continue
        limit = min(limit_raw, _BIAS_CLAMP_MAX)
        correction = safe_finite(max(-limit, min(limit, bias)))
        if correction is None:
            continue
        winner_seq = tuple((d, v) for d, v in seq)
        residuals = []
        for _d, value in winner_seq:
            residual = safe_finite(value - correction)
            if residual is None:
                break
            residuals.append(abs(residual))
        else:
            residual_mae = finite_mean(residuals)
            if residual_mae is not None:
                qualified.append(
                    (
                        method,
                        rate,
                        mae,
                        bias,
                        cmae,
                        correction,
                        round(residual_mae, 12),
                        winner_seq,
                    )
                )
    if len(qualified) < min_qualified:
        return None
    tb = {m: i for i, m in enumerate(_SELECT_TIEBREAK)}
    # T44(v1.10.17):二级键 |bias| 与一级键同样 round 12 位 —— bias 是 finite_mean(sum/len),
    # 同一常量序列按不同路径算出的 0.3 与 0.30000000000000004 会让「该落三级优先级」的平手被
    # 1e-17 级噪声劫持;存回 ErrorDrivenSelection 的 bias / correction 仍是原值,只有比较键 round。
    method, rate, mae, bias, cmae, correction, residual_mae, winner_seq = min(
        qualified,
        key=lambda q: (q[4], round(abs(q[3]), 12), tb.get(q[0], 99)),
    )
    return ErrorDrivenSelection(
        method=method,
        rate=rate,
        correction=correction,
        raw_mae=mae,
        bias=bias,
        rolling_corrected_mae=cmae,
        residual_mae=residual_mae,
        dated_diffs=winner_seq,
    )

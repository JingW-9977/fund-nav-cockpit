"""v1.8.6 估值质量榜 —— 纯函数:从 cache 的 error_history 现算每只基金的「盘后实测误差」排名行。

零 IO / 零网络。v1.9.30 起用当前 display_policy_version 的
``error_history.diff_display`` 作为用户精度方向盘；``diff`` 只保留为 raw 训练诊断。
两种口径都按 date 降序取近窗、跳非有限数，展示误差缺失不得用 raw 回填。

注意:基金主误差仍取 error_history；选源后悔度会按调用方显式传入的 candidate_errors 与
model_shadow_errors 合并可比候选，但不自行 IO/抓报价。资产占比等由脚本/service 组装传入，
本模块只负责可单测的纯计算与排序。
"""
from __future__ import annotations

import math

from core.cache_schema import normalized_date, text_field
from core.safe_num import finite_mean, safe_finite
from core.valuation import holding_basket
from core.valuation.constants import (
    _DISPLAY_POLICY_VERSION,
    _DISPLAY_STATUS_RECORDED,
    _normalise_display_policy_version,
    _normalise_display_status,
)
from core.valuation.evaluation import candidate_errors_for_current_formulas

# 榜单近窗默认 10 条:error_history 容量上限 30(_ERROR_HISTORY_MAX),近 10 比单基金 accuracy 的
# 5 略宽,够平 noise 又不至于把一个月前的旧误差也算进「当前精度」。调用侧可用 recent_n 覆盖(近 20/30)。
_BOARD_RECENT_N = 10


def _finite_dated_diffs(error_history, *, diff_key="diff", display_policy_version=None):
    """error_history → finite dated diffs, optionally restricted to one display policy.

    v1.10.13:date 走 `cache_schema.normalized_date`(只认 str、恰好 8 位数字、真日历)。
    无效日期落 `""` —— 本函数产物只用于「date 降序取近窗」,`""` 在降序里排到末尾 =
    视同很久以前,与既有「缺 date 的条目不占近窗」语义一致;混 int/str 时原先在
    `diffs.sort` 直接 TypeError,紧凑串 `"20260901"` 还会被字典序排成最新。
    """
    out = []
    if not isinstance(error_history, list):
        return out
    for s in error_history:
        if not isinstance(s, dict):
            continue
        if display_policy_version is not None:
            version = _normalise_display_policy_version(
                s, has_display=safe_finite(s.get("diff_display")) is not None,
            )
            if version != display_policy_version:
                continue
        d = safe_finite(s.get(diff_key))
        if d is None:
            continue
        out.append((normalized_date(s.get("date")) or "", d))
    return out


def fund_error_metrics(
    error_history,
    *,
    recent_n=_BOARD_RECENT_N,
    diff_key="diff",
    display_policy_version=None,
):
    """单基金近窗实测误差指标(纯算)。

    返回固定 shape:{mae, bias, max_err, last_error, n, sample_count}。
    - mae        近窗 |diff| 均值(pp)—— 榜单主排序键
    - bias       近窗 signed diff 均值(pp,正=系统性高估)
    - max_err    近窗最大单日 |diff|(pp)—— 「最坏单日」
    - last_error 最近一条 diff(signed)
    - n          近窗实际取到的样本数(≤ recent_n)
    - sample_count 全量有效 diff 数(不限窗口)
    无有效样本 → mae/bias/max_err/last_error 全 None、n/sample_count = 0(调用侧排序时落末尾)。
    date 降序取近 recent_n 条,与 _compute_fund_accuracy 同口径(stale write / 回填不保证升序)。
    """
    diffs = _finite_dated_diffs(
        error_history,
        diff_key=diff_key,
        display_policy_version=display_policy_version,
    )
    sample_count = len(diffs)
    if not diffs:
        return {"mae": None, "bias": None, "max_err": None, "last_error": None, "n": 0, "sample_count": 0}
    diffs.sort(key=lambda t: t[0], reverse=True)
    recent = [d for _, d in diffs[:recent_n]]
    # v1.9.26:样本各自有限 ≠ 和有限;聚合不可用 → None(与「无有效样本」同一 shape,
    # 调用侧排序本就把 None 落末尾)。max_err / last_error 不聚合,原样保留。
    mae = finite_mean([abs(d) for d in recent])
    bias = finite_mean(recent)
    return {
        "mae": round(mae, 4) if mae is not None else None,
        "bias": round(bias, 4) if bias is not None else None,
        "max_err": round(max(abs(d) for d in recent), 4),
        "last_error": round(recent[0], 4),  # diffs 已按 date 降序 → recent[0] 是最新一条
        "n": len(recent),
        "sample_count": sample_count,
    }


def display_error_metrics(error_history, *, recent_n=_BOARD_RECENT_N, display_policy_version=None):
    """Current-policy display metrics.  Missing display errors stay missing, never raw-filled.

    ``display_policy_version``:这只基金此刻生效的展示身份(被记账台候选接管的基金是它那一段的候选身份);
    不给就是全局展示策略版本。
    """
    return fund_error_metrics(
        error_history,
        recent_n=recent_n,
        diff_key="diff_display",
        display_policy_version=display_policy_version or _DISPLAY_POLICY_VERSION,
    )


def aggregate_display_coverage(histories, *, current_version=None):
    """Aggregate display attribution coverage across zero or more history lists.

    This is the single four-state implementation behind the per-fund quality
    board (via ``display_coverage``); the portfolio Dashboard summary that also used
    it was removed in v1.12.62.  Missing display values are never filled from raw
    error fields.
    """
    counts = {
        "recorded": 0,
        "legacy_missing": 0,
        "market_closed_removed": 0,
        "unattributed": 0,
    }
    versions = {}
    total = 0
    current_policy_recorded = 0
    for error_history in histories or ():
        if not isinstance(error_history, list):
            continue
        for row in error_history:
            if not isinstance(row, dict):
                continue
            raw_diff = safe_finite(row.get("diff"))
            display_diff = safe_finite(row.get("diff_display"))
            official = safe_finite(row.get("official"))
            # Coverage is about paired/display evidence, not raw health. A valid display row
            # must remain countable even if its raw diagnostic field is corrupt.
            if raw_diff is None and display_diff is None and official is None:
                continue
            total += 1
            has_display = display_diff is not None
            status = _normalise_display_status(row, has_display=has_display)
            counts[status] += 1
            version = _normalise_display_policy_version(
                row, has_display=has_display,
            )
            versions[version] = versions.get(version, 0) + 1
            if (
                has_display
                and version == (current_version or _DISPLAY_POLICY_VERSION)
            ):
                current_policy_recorded += 1
    return {
        "recorded": counts[_DISPLAY_STATUS_RECORDED],
        "total": total,
        "ratio": round(counts[_DISPLAY_STATUS_RECORDED] / total, 4) if total else None,
        "current_policy_recorded": current_policy_recorded,
        "missing_reasons": counts,
        "version_counts": dict(sorted(versions.items())),
    }


def display_coverage(error_history, *, current_version=None):
    """Per-fund compatibility wrapper around the shared coverage aggregator."""
    return aggregate_display_coverage((error_history,), current_version=current_version)


def _source_to_method(source):
    """error_history.source 展示名 → 候选 method。

    展示名可能带后缀:「实时(海外)」「实时(降级)」「拟合(海外)」…… 用 startswith 归一;
    非模型源(官方 / 均值,理论上不进 error_history)→ None,调用方跳过。
    v1.10.13:source 被塞成 dict / 数值时 `.startswith` 会 AttributeError,先过 text_field。
    """
    s = text_field(source)
    if s.startswith("实时"):
        return "gsz"
    if s.startswith("拟合"):
        return "fit"
    if s.startswith("混合"):
        return "hybrid"
    if s.startswith("持仓穿透"):
        return holding_basket.MODEL_NAME
    return None


def source_selection_stats(
    error_history,
    candidate_errors,
    *,
    model_shadow_errors=None,
    recent_n=_BOARD_RECENT_N,
):
    """选源质量(纯算,v1.8.14):近窗「所选源 vs 当日事后最优候选」后悔度 + 切换次数。

    误差驱动择源按**历史**滚动前序校正后 MAE 选源(select_error_driven_details,v1.9.6 P2-1),
    本函数用**事后**数据回答
    「选得好不好」:error_history 每条是当日所选源的 raw 误差(diff = est_raw − official),
    candidate_errors 每候选表是同日各候选的 raw 误差(record_candidate_errors 同一 nav_date
    配对写入,date 同格式可直接相等比较)。

    regret_d = |diff_chosen(d)| − min_method |diff_method(d)|(≥0,0 = 当日已选事后最优);
    只统计「当日 ≥2 个候选有有限样本」的日子 —— 单候选日没有选择可言。
    switches = 近窗按 date 升序相邻两条的 method 变化次数(展示名先归一,归一失败的条目跳过)。

    返回 {regret, regret_n, switches, switch_n}:
      - regret    近窗 regret_d 均值(pp),None = 无可比日
      - regret_n  参与 regret 的日数
      - switches  切换次数,None = 可归一样本 < 2
      - switch_n  参与切换统计的样本数
    """
    dated = []  # [(date, |diff_chosen|, method)]
    if isinstance(error_history, list):
        for s in error_history:
            if not isinstance(s, dict):
                continue
            d = safe_finite(s.get("diff"))
            if d is None:
                continue
            dated.append((
                normalized_date(s.get("date")) or "",
                abs(d),
                _source_to_method(s.get("source")),
            ))
    # v1.10.13:归一后才排序 —— 混 int/str 的 date 原先在这里 TypeError,
    # 紧凑串还会被字典序排成最新。无效日期落 ""、降序排到末尾(视同很久以前),
    # 它在下面的 by_date 里查无此键 → 天然不进 regret 分母。
    dated.sort(key=lambda t: t[0], reverse=True)
    recent = dated[:recent_n]

    # 同日各候选 |diff| 索引:{date: {method: abs_diff}}
    by_date: dict = {}
    ce = candidate_errors_for_current_formulas(candidate_errors)
    model_tables = model_shadow_errors if isinstance(model_shadow_errors, dict) else {}
    holding_rows = []
    for row in model_tables.get(holding_basket.MODEL_NAME) or []:
        if not isinstance(row, dict):
            continue
        coverage = safe_finite(row.get("quote_coverage_ratio"))
        if coverage is None:
            continue
        fresh_coverage = None
        if "fresh_quote_coverage_ratio" in row:
            fresh_coverage = safe_finite(row.get("fresh_quote_coverage_ratio"))
            if fresh_coverage is None:
                continue
        date = "".join(ch for ch in str(row.get("date") or "") if ch.isdigit())[:8]
        basket_date = "".join(
            ch for ch in str(row.get("basket_nav_date") or "") if ch.isdigit()
        )[:8]
        # v1.9.26:有限性已由上面的 safe_finite 保证(非有限即 continue),这里不再重复 isfinite。
        if (
            row.get("formula_version") == holding_basket.FORMULA_VERSION
            and coverage >= holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
            and (
                fresh_coverage is None
                or fresh_coverage >= holding_basket.DEFAULT_MIN_QUOTE_COVERAGE_RATIO
            )
            and len(date) == 8
            and basket_date == date
        ):
            holding_rows.append(row)
    if holding_rows:
        ce[holding_basket.MODEL_NAME] = holding_rows
    for method, entries in ce.items():
        if not isinstance(entries, list):
            continue
        for e in entries:
            if not isinstance(e, dict):
                continue
            d = safe_finite(e.get("diff"))
            if d is None:
                continue
            # v1.10.13:date 是**配对键** —— 缺失 / 非 str / 位数不对的样本一律跳过,
            # 不再落进 "" 这把共享键。原先 dict / list 的 date 直接 unhashable TypeError,
            # 而缺 date 的多候选样本会在 "" 上凑成一个伪配对日、给 regret 添假分母。
            date_key = normalized_date(e.get("date"))
            if date_key is None:
                continue
            by_date.setdefault(date_key, {})[method] = abs(d)

    regrets = []
    for date, _chosen_abs, method in recent:
        cands = by_date.get(date) or {}
        if len(cands) < 2 or method not in cands:
            continue
        regrets.append(cands[method] - min(cands.values()))
    _regret = finite_mean(regrets)
    regret = round(_regret, 4) if _regret is not None else None

    methods = [m for _, _, m in reversed(recent) if m]  # date 升序
    switches = sum(1 for a, b in zip(methods, methods[1:]) if a != b) if len(methods) >= 2 else None
    return {"regret": regret, "regret_n": len(regrets), "switches": switches, "switch_n": len(methods)}


# 方向命中的近零剔除阈(pp):任一侧 |值| 低于此的样本日"方向"无意义(平盘噪声),不进分母。
_DIRECTION_EPS = 0.05


def model_shadow_stats(samples):
    'model_shadow_errors[model] 样本列表 → M4 读数指标(纯算,v1.8.14)。'
    pairs = []
    coverages = []
    if isinstance(samples, list):
        for s in samples:
            if not isinstance(s, dict):
                continue
            est = safe_finite(s.get("est"))
            off = safe_finite(s.get("official"))
            if est is None or off is None:
                continue
            pairs.append((est, off))
            cov = safe_finite(s.get("quote_coverage_ratio"))
            if cov is not None:
                coverages.append(cov)
    n = len(pairs)
    if n == 0:
        return {"n": 0, "mae": None, "bias": None, "hit_rate": None,
                "corr": None, "amp_ratio": None, "coverage_median": None}
    diffs = [e - o for e, o in pairs]
    directional = [(e, o) for e, o in pairs if abs(e) >= _DIRECTION_EPS and abs(o) >= _DIRECTION_EPS]
    hit_rate = (
        round(sum(1 for e, o in directional if (e > 0) == (o > 0)) / len(directional), 4)
        if directional else None
    )
    corr = None
    if n >= 3:
        me = finite_mean([e for e, _ in pairs])
        mo = finite_mean([o for _, o in pairs])
        if me is not None and mo is not None:
            var_e_terms = []
            var_o_terms = []
            cov_terms = []
            for e, o in pairs:
                de = safe_finite(e - me)
                do = safe_finite(o - mo)
                if de is None or do is None:
                    break
                var_e = safe_finite(de * de)
                var_o = safe_finite(do * do)
                cov = safe_finite(de * do)
                if var_e is None or var_o is None or cov is None:
                    break
                var_e_terms.append(var_e)
                var_o_terms.append(var_o)
                cov_terms.append(cov)
            else:
                mean_var_e = finite_mean(var_e_terms)
                mean_var_o = finite_mean(var_o_terms)
                mean_cov = finite_mean(cov_terms)
                total_var_e = safe_finite(mean_var_e * n) if mean_var_e is not None else None
                total_var_o = safe_finite(mean_var_o * n) if mean_var_o is not None else None
                if (
                    mean_var_e is not None
                    and mean_var_o is not None
                    and mean_cov is not None
                    and total_var_e is not None
                    and total_var_o is not None
                    and total_var_e > 1e-9
                    and total_var_o > 1e-9
                ):
                    denominator = safe_finite(math.sqrt(mean_var_e) * math.sqrt(mean_var_o))
                    if denominator is not None and denominator > 0:
                        corr_value = safe_finite(mean_cov / denominator)
                        if corr_value is not None:
                            corr = round(corr_value, 4)
    mean_abs_off = finite_mean([abs(o) for _, o in pairs])
    mean_abs_est = finite_mean([abs(e) for e, _ in pairs])
    amp_ratio = None
    if mean_abs_off is not None and mean_abs_est is not None and mean_abs_off > 1e-9:
        ratio = safe_finite(mean_abs_est / mean_abs_off)
        if ratio is not None:
            amp_ratio = round(ratio, 4)
    coverages.sort()
    coverage_median = coverages[len(coverages) // 2] if coverages else None
    # v1.9.26:同 fund_error_metrics —— 聚合或派生运算溢出 → 对应指标 None
    # (model_shadow_verdict 对 None 不作晋升判定,故 shape 兼容)。
    mae = finite_mean([abs(d) for d in diffs])
    bias = finite_mean(diffs)
    return {
        "n": n,
        "mae": round(mae, 4) if mae is not None else None,
        "bias": round(bias, 4) if bias is not None else None,
        "hit_rate": hit_rate,
        "corr": corr,
        "amp_ratio": amp_ratio,
        "coverage_median": coverage_median,
    }


_VERDICT_MIN_SAMPLES = 8
_VERDICT_HIT_PROMOTE = 0.60   # 方向命中 ≥ 0.60 且
_VERDICT_CORR_PROMOTE = 0.50  # 相关 ≥ 0.50        → candidate(值得进 versioned 候选试点)
_VERDICT_HIT_STOP = 0.55      # 方向命中 < 0.55 或
_VERDICT_CORR_STOP = 0.20     # 相关 < 0.20         → stop(停在旁路,别再攒)


def model_shadow_verdict(stats):

    if not isinstance(stats, dict) or (stats.get("n") or 0) < _VERDICT_MIN_SAMPLES:
        return "observe"
    hit, corr = stats.get("hit_rate"), stats.get("corr")
    if hit is None or corr is None:
        return "observe"
    if hit >= _VERDICT_HIT_PROMOTE and corr >= _VERDICT_CORR_PROMOTE:
        return "candidate"
    if hit < _VERDICT_HIT_STOP or corr < _VERDICT_CORR_STOP:
        return "stop"
    return "observe"


def rank_board(rows, *, key="mae"):
    """把已组装好的榜单行按 key 降序排;key 为 None(样本不足)的行**稳定地落到末尾**。

    rows:每行 dict,至少含 key 字段(典型来自 fund_error_metrics + 调用侧补的 market_val/source)。
    误差最大的排最前 = 最该优先治;没有实测样本的(key=None)排最后,不与有数的混排。
    不修改入参,返回新列表(Python sort 稳定,key 相等 / 同为 None 保持原相对序)。
    """
    rows = list(rows)
    have = [r for r in rows if isinstance(r.get(key), (int, float))]
    none = [r for r in rows if not isinstance(r.get(key), (int, float))]
    have.sort(key=lambda r: r[key], reverse=True)
    return have + none

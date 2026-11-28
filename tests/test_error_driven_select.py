"""v0.6.2 M3.1:误差驱动择源纯函数(近窗统计 + ensemble.select_error_driven_details)。

锁选择器契约:够资格(≥2 候选共同日期窗口 ≥min 样本)才选;打分键 v1.9.6 P2-1 起为滚动
前序「校正后 MAE」最低者(与展示目标 est=raw−correction 一致;平手比 |bias|,再平手
基础候选 fit 在前、其余按候选池里的先后),返回 winner 的 raw rate + clamp 后自校正量;不够资格返 None(调用方回退)。

v1.16.0:基础候选只剩 fit(gsz / hybrid 随天天基金盘中估值下线而退役,缓存里它们的旧表不再参评)。
选择器本身仍是通用算法(生产里用在「持仓穿透挑战现役 fit」),这里用一个三候选的池子 `_POOL` 钉它的
算法性质:`alt` / `mix` 是两个不在注册表里的挑战者名字,`fit` 是现役基础候选。
"""
from datetime import date, timedelta

from core.valuation import ensemble, evaluation
from core.valuation.constants import (
    _BIAS_CLAMP_BASE,
    _BIAS_CLAMP_MAE_SLOPE,
    _BIAS_CLAMP_MAX,
    _CANDIDATE_ERROR_MIN_SAMPLES,
    _PROMOTE_STALE_MAX_LAG_DAYS,
)
from tests.valuation_fixtures import candidate_rows, select_triplet

_N = _CANDIDATE_ERROR_MIN_SAMPLES  # 8
_POOL = ("mix", "alt", "fit")


def _select(rates, errors, *args, **kwargs):
    kwargs.setdefault("methods", _POOL)
    return ensemble.select_error_driven_details(rates, errors, *args, **kwargs)


def _select3(rates, errors, *args, **kwargs):
    kwargs.setdefault("methods", _POOL)
    return select_triplet(rates, errors, *args, **kwargs)


def _errs(diffs):
    """把一串 diff 包成 candidate_errors[method] 列表(date 逐日递增 —— v1.9.3 #3 共同日期
    可比窗口要求样本带真实日期;等长的两串共享同一日期序列,天然全重叠可比)。"""
    base = date(2026, 5, 1)
    return [{"date": (base + timedelta(days=i)).isoformat(), "est": 0.0, "official": 0.0, "diff": d}
            for i, d in enumerate(diffs)]


class TestRecentCandidateWindow:
    """近窗取样(`_recent_finite_diffs`)经生产入口 `recent_candidate_mae` 锁定;
    原 signed bias 兼容函数已删除,窗口语义两者同源。"""

    def test_insufficient_returns_none(self):
        assert evaluation.recent_candidate_mae(_errs([0.2] * (_N - 1))) is None
        assert evaluation.recent_candidate_mae([]) is None
        assert evaluation.recent_candidate_mae(None) is None

    def test_window_limits_to_recent_n(self):
        # 旧极端值在近 10 条窗口外不计;近窗口全 +0.3 → bias +0.3
        bias = evaluation.recent_candidate_mae(_errs([99.0] * 20 + [0.3] * 10))
        assert bias is not None and abs(bias - 0.3) < 1e-9

    def test_window_by_date_not_append_order(self):
        # v1.8.11:近窗按 date 降序,不按 append 序 —— 回填/stale write 把旧样本 append 在
        # 尾部时,窗口必须仍取"日期最新"的 10 条,而不是"列表尾部"的 10 条。
        newest = [{"date": f"2026-06-{d:02d}", "est": 0.0, "official": 0.0, "diff": 0.3}
                  for d in range(11, 21)]                       # 06-11 ~ 06-20 共 10 条,diff 0.3
        backfilled_old = [{"date": f"2026-05-{d:02d}", "est": 0.0, "official": 0.0, "diff": 99.0}
                          for d in range(1, 11)]                # 更旧的 5 月样本,晚 append
        bias = evaluation.recent_candidate_mae(newest + backfilled_old)
        assert bias is not None and abs(bias - 0.3) < 1e-9      # 旧口径会取到尾部 99.0 污染

    def test_window_same_date_keeps_tail_newest(self):
        # 同日样本(date 全相等)保持旧「尾部最新」语义:次级键 = append 下标降序。
        same_day = [{"date": "2026-05-15", "est": 0.0, "official": 0.0, "diff": d}
                    for d in [99.0] * 20 + [0.3] * 10]
        bias = evaluation.recent_candidate_mae(same_day)
        assert bias is not None and abs(bias - 0.3) < 1e-9

    def test_window_missing_date_treated_oldest(self):
        # 缺 date 的条目按最旧处理,不挤占近窗。
        no_date = [{"est": 0.0, "official": 0.0, "diff": 99.0} for _ in range(10)]
        dated = [{"date": "2026-06-15", "est": 0.0, "official": 0.0, "diff": 0.2}] * 10
        bias = evaluation.recent_candidate_mae(no_date + dated)
        assert bias is not None and abs(bias - 0.2) < 1e-9


class TestSelectErrorDriven:
    def test_forward_correction_exposes_dated_residuals(self):
        seq = [(f"2026-05-{day:02d}", 1.0) for day in range(1, 6)]

        corrected = ensemble.rolling_corrected_dated_diffs(seq, prior_n=2)

        assert corrected is not None
        assert [date for date, _diff in corrected] == [
            "2026-05-03", "2026-05-04", "2026-05-05",
        ]
        assert all(abs(diff - 0.2) < 1e-9 for _date, diff in corrected)

    def test_none_when_fewer_than_2_qualified(self):
        rates = {"alt": 0.5, "fit": 0.3, "mix": 0.4}
        # 只有 gsz 够样本 → 1 qualified → None
        errors = {"alt": candidate_rows("alt", _errs([0.1] * _N)), "fit": candidate_rows('fit', _errs([0.1] * 3))}
        assert _select3(rates, errors) is None
        # candidate_errors 为 None → None
        assert _select3(rates, None) is None
        # 空表 → 0 qualified → None
        assert _select3(rates, {}) is None

    def test_finite_extreme_aggregates_disqualify_candidate(self):
        """单样本都有限不代表聚合可用；坏候选剔除后须重新满足双候选门槛。"""
        huge = 1e308
        errors = {
            "alt": candidate_rows("alt", _errs([huge] * _N)),
            "fit": candidate_rows('fit', _errs([0.2] * _N)),
        }
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}

        assert _select(rates, errors) is None
        seq = [(row["date"], row["diff"]) for row in errors["alt"]]
        assert ensemble._rolling_corrected_mae(seq) is None

        errors["mix"] = candidate_rows("mix", _errs([0.3] * _N))
        rates["mix"] = 0.4
        selected = _select(rates, errors)
        assert selected is not None
        assert selected.method == "fit"
        assert selected.raw_mae == 0.2

    def test_custom_challenger_floor_does_not_lower_default_floor(self):
        rates = {"alt": 0.2, "fit": 0.3, "holding_top10": 0.7}
        errors = {
            "alt": candidate_rows("alt", _errs([0.5, -0.5] * 3)),
            "fit": candidate_rows('fit', _errs([1.0, -1.0] * 3)),
            "holding_top10": _errs([0.1, -0.1] * 3),
        }

        assert _select(rates, errors) is None
        selected = _select(
            rates,
            errors,
            methods=("fit", "holding_top10"),
            min_samples=6,
        )
        assert selected is not None and selected.method == "holding_top10"

    def test_custom_challenger_exact_tie_keeps_incumbent(self):
        errors = _errs([0.2, -0.2] * 3)
        selected = _select(
            {"fit": 0.3, "holding_top10": 0.7},
            {"fit": candidate_rows('fit', errors), "holding_top10": errors},
            methods=("fit", "holding_top10"),
            min_samples=6,
        )
        assert selected is not None and selected.method == "fit"

    def test_corrected_mae_tie_uses_abs_bias(self):
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}
        errors = {
            # 恒定偏差在 warm-up 后都可完全校正,校正后 MAE 同为 0;二级键 |bias| 选 fit。
            "alt": candidate_rows("alt", _errs([0.5] * _N)),   # raw MAE / |bias| 0.5
            "fit": candidate_rows('fit', _errs([0.2] * _N)),   # raw MAE / |bias| 0.2 ← 更小
        }
        res = _select3(rates, errors)
        assert res is not None
        method, rate, correction = res
        assert method == "fit"
        assert rate == 0.3                       # winner 的 raw rate
        assert abs(correction - 0.2) < 1e-9      # fit bias = +0.2(< clamp,原样)

    def test_stable_bias_beats_alternating_same_raw_mae(self):
        # v1.9.6 P2-1(原 test_mae_tie_breaks_by_abs_bias 语义反转):raw MAE 平手(都 0.3)
        # 不再落到 |bias| 破平 —— 打分键是滚动前序「校正后 MAE」:gsz 恒 +0.3(bias 稳定,
        # 前 2 条只 warm-up 后评分为 0)胜 fit 交替 ±0.3(bias 0 无可校正,评分仍 >0)。
        # 旧键选 fit(|bias| 小),新键选 gsz —— 择源目标与展示目标(est=raw−correction)一致。
        # |bias| 仍是二级键(校正后 MAE 相等时),三级 tb 见 test_full_tie_breaks_by_priority。
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}
        errors = {
            "alt": candidate_rows("alt", _errs([0.3] * _N)),                 # raw MAE 0.3,bias +0.3(可全额校正)
            "fit": candidate_rows('fit', _errs([0.3, -0.3] * (_N // 2))),    # raw MAE 0.3,bias 0(校正无益)
        }
        method, _rate, correction = _select3(rates, errors)
        assert method == "alt"
        assert abs(correction - 0.3) < 1e-9        # 应用侧 correction = 全窗 bias

    def test_full_tie_between_challengers_follows_pool_order(self):
        # 两个非基础候选校正后 MAE/|bias| 全等 → 按候选池里的先后(mix 在 alt 前)
        rates = {"alt": 0.5, "fit": None, "mix": 0.45}
        errors = {"alt": candidate_rows("alt", _errs([0.2] * _N)), "mix": candidate_rows("mix", _errs([0.2] * _N))}
        method, _rate, _c = _select3(rates, errors)
        assert method == "mix"

    def test_abs_bias_tie_ignores_float_noise(self):
        # T44(v1.10.17):gsz 恒 0.3、hybrid 恒 (0.1+0.2)=0.30000000000000004,校正后 MAE 同为 0;
        # |bias| 只差 5.5e-17,round 12 位后平手 → 三级优先级 hybrid 先。旧键按原值比较会让 gsz 靠噪声反胜。
        rates = {"alt": 0.5, "fit": None, "mix": 0.45}
        errors = {
            "alt": candidate_rows("alt", _errs([0.3] * _N)),
            "mix": candidate_rows("mix", _errs([0.1 + 0.2] * _N)),
        }
        method, _rate, correction = _select3(rates, errors)
        assert method == "mix"
        assert abs(correction - 0.3) < 1e-9

    def test_correction_clamped_adaptive(self):
        # v1.8.11 自适应 clamp:winner raw MAE 0.8 → limit = 0.5 + 0.3×0.8 = 0.74;
        # bias 0.8 > 0.74 → correction = 0.74(旧固定口径是 0.5)。
        rates = {"alt": 0.9, "fit": 1.0, "mix": None}
        errors = {
            "alt": candidate_rows("alt", _errs([0.8] * _N)),   # raw MAE 0.8,校正后 0.06 ← winner;bias 0.8
            "fit": candidate_rows('fit', _errs([0.9] * _N)),   # raw MAE 0.9,校正后 0.13
        }
        method, _rate, correction = _select3(rates, errors)
        assert method == "alt"
        assert abs(correction - (_BIAS_CLAMP_BASE + _BIAS_CLAMP_MAE_SLOPE * 0.8)) < 1e-9

    def test_correction_small_mae_keeps_legacy_scale(self):
        # 域内小 MAE 场景:winner raw MAE 0.2 → limit = 0.56,仅比旧固定 0.5 略宽;
        # bias 0.2 远小于 limit → 原样通过,与旧口径行为一致。
        rates = {"alt": 0.9, "fit": 1.0, "mix": None}
        errors = {
            "alt": candidate_rows("alt", _errs([0.2] * _N)),   # raw MAE 0.2,校正后 0 ← winner
            "fit": candidate_rows('fit', _errs([0.9] * _N)),   # raw MAE 0.9,校正后 0.13
        }
        method, _rate, correction = _select3(rates, errors)
        assert method == "alt"
        assert abs(correction - 0.2) < 1e-9         # 未触 clamp,原样

    def test_correction_capped_at_max(self):
        # QDII 量级:winner raw MAE 4.0 → limit 封顶 _BIAS_CLAMP_MAX=1.5;bias 4.0 → correction 1.5。
        rates = {"alt": 2.0, "fit": 1.0, "mix": None}
        errors = {
            "alt": candidate_rows("alt", _errs([3.5, 4.5] * (_N // 2))),   # raw MAE 4.0,校正后 2.5 ← winner
            "fit": candidate_rows('fit', _errs([5.0] * _N)),               # raw MAE 5.0,校正后 3.5
        }
        method, _rate, correction = _select3(rates, errors)
        assert method == "alt"
        assert correction == _BIAS_CLAMP_MAX

    def test_negative_bias_clamped_symmetric(self):
        # 负向 bias 同样按 −limit 对称 clamp。
        rates = {"alt": 0.9, "fit": 1.0, "mix": None}
        errors = {
            "alt": candidate_rows("alt", _errs([-2.0] * _N)),   # raw MAE 2.0,校正后 0.9 ← winner;limit 1.1
            "fit": candidate_rows('fit', _errs([3.0] * _N)),    # raw MAE 3.0,校正后 1.6
        }
        method, _rate, correction = _select3(rates, errors)
        assert method == "alt"
        assert abs(correction - (-(_BIAS_CLAMP_BASE + _BIAS_CLAMP_MAE_SLOPE * 2.0))) < 1e-9

    def test_candidate_with_none_rate_excluded(self):
        # gsz 有 8 样本但今日 rate None(不可用)→ 被排除;只剩 fit/hybrid 比
        rates = {"alt": None, "fit": 0.3, "mix": 0.4}
        errors = {
            "alt": candidate_rows("alt", _errs([0.05] * _N)),  # 历史 raw MAE 很低但 rate None → 不进入评分
            "fit": candidate_rows('fit', _errs([0.2] * _N)),
            "mix": candidate_rows("mix", _errs([0.5] * _N)),
        }
        method, _rate, _c = _select3(rates, errors)
        assert method == "fit"          # gsz 被排除;两者校正后同分,|bias| 0.2 < 0.5

    def test_disjoint_date_windows_not_comparable(self):
        # v1.9.3 #3 探针场景:gsz 只有 1 月样本、fit 只有 2 月样本 —— 各取各窗横比是伪比较,
        # 无共同日期 → 不可比 → None(回退现状阶梯)。旧 selector 会"选出"gsz。
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}
        jan = [{"date": f"2026-01-{d:02d}", "est": 0.0, "official": 0.0, "diff": 0.1}
               for d in range(1, 11)]
        feb = [{"date": f"2026-02-{d:02d}", "est": 0.0, "official": 0.0, "diff": 0.2}
               for d in range(1, 11)]
        assert _select3(rates, {"alt": jan, "fit": feb}) is None

    def test_partial_overlap_below_min_not_comparable(self):
        # 共同日期仅 5 个(< 8)→ 不可比 → None(哪怕各自都有 ≥8 样本)。
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}
        gsz = _errs([0.1] * 10)                      # 05-01 ~ 05-10
        fit = [{"date": (date(2026, 5, 6) + timedelta(days=i)).isoformat(),
                "est": 0.0, "official": 0.0, "diff": 0.2} for i in range(10)]  # 05-06 ~ 05-15
        assert _select3(rates, {"alt": candidate_rows("alt", gsz), "fit": candidate_rows('fit', fit)}) is None

    def test_low_coverage_candidate_dropped_not_blocking(self):
        # hybrid 只攒了 3 天(共同日期不足)→ 被丢弃,不拖垮 gsz vs fit 的比较;
        # 且 hybrid 自己 raw MAE 最低也不得凭 3 天窗口中选。
        rates = {"alt": 0.5, "fit": 0.3, "mix": 0.4}
        errors = {
            "alt": candidate_rows("alt", _errs([0.5] * 10)),
            "fit": candidate_rows('fit', _errs([0.2] * 10)),
            "mix": candidate_rows("mix", _errs([0.05] * 3)),
        }
        method, _rate, _c = _select3(rates, errors)
        assert method == "fit"

    def test_disjoint_third_candidate_forces_fallback_symmetrically(self):
        # codex round-3 P2 探针:两份历史同窗(06-01~10)、第三份只与它们重叠 3 天(05-25~06-03),三份
        # 自身样本都 ≥8 全部合格 → 统一窗口不存在 → 必须整体回退(None);且结论与哪份
        # 历史挂在哪个 method 上无关。旧实现按 (覆盖数, key 字典序) 淘汰:一种挂法淘汰掉
        # 错开的那份 →「两候选可比」,换种挂法 → {},结论随挂码改变。
        # 第三份的最新样本只落后 7 天,过得了相对陈旧度闸(落后更多会先被那道闸剔掉,测不到这里)。
        rates = {"alt": 0.5, "fit": 0.3, "mix": 0.4}
        jun_a = [{"date": f"2026-06-{d:02d}", "est": 0.0, "official": 0.0, "diff": 0.1}
                 for d in range(1, 11)]
        jun_b = [{"date": f"2026-06-{d:02d}", "est": 0.0, "official": 0.0, "diff": 0.2}
                 for d in range(1, 11)]
        offset = ([{"date": f"2026-05-{d:02d}", "est": 0.0, "official": 0.0, "diff": 0.05} for d in range(25, 32)]
                  + [{"date": f"2026-06-{d:02d}", "est": 0.0, "official": 0.0, "diff": 0.05} for d in range(1, 4)])
        for errors in (
            {"alt": jun_a, "fit": jun_b, "mix": offset},
            {"alt": offset, "fit": jun_a, "mix": jun_b},
            {"alt": jun_b, "fit": offset, "mix": jun_a},
        ):
            errors = {**errors, "fit": candidate_rows("fit", errors["fit"])}
            assert set(evaluation.comparable_dated_diffs(errors)) == set(), "三份凑不出统一窗口"
            assert _select3(rates, errors) is None

    def test_stats_from_common_window_only(self):
        # MAE/bias 只在共同日期上算:fit 表在共同窗口外(更晚日期)有一堆大误差样本,
        # 但共同窗口内(与 gsz 重叠的 8 天)误差小 → 以共同窗口取胜。
        # v1.10.16 C 批:窗口外样本放在共同窗后 5 天内(05-09~05-13),gsz 最新样本只落后 5 天
        # 仍可参评;原夹具把它们放到 6 月会让 gsz 落后 28 天被相对陈旧度闸剔除(那是另一条用例)。
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}
        fit = _errs([0.1] * _N) + [
            {"date": (date(2026, 5, 9) + timedelta(days=i)).isoformat(),
             "est": 0.0, "official": 0.0, "diff": 9.0} for i in range(5)
        ]
        errors = {"alt": candidate_rows("alt", _errs([0.4] * _N)), "fit": candidate_rows('fit', fit)}
        method, _rate, correction = _select3(rates, errors)
        assert method == "fit"
        assert abs(correction - 0.1) < 1e-9   # bias 也来自共同窗口(0.1),非全表

    def test_details_expose_exact_common_window_and_residual_mae(self):
        # round-9:monitor 的 band / confidence 必须复用 selector 实际共同窗,不能按 winner
        # 自己的最新 10 条重新猜窗口。gsz 在共同窗后另有 5 条反向误差,不得混入诊断。
        # v1.10.16 C 批:额外样本紧接共同窗(05-09~05-13),fit 最新样本落后 5 天仍可参评。
        common_gsz = _errs([1.0] * _N)
        newer_gsz_only = [
            {"date": (date(2026, 5, 9) + timedelta(days=i)).isoformat(), "diff": -1.0}
            for i in range(5)
        ]
        fit = _errs([0.4, -0.4] * (_N // 2))
        details = _select(
            {"alt": 0.5, "fit": 0.4, "mix": None},
            {"alt": candidate_rows("alt", common_gsz + newer_gsz_only), "fit": candidate_rows('fit', fit)},
        )
        assert details is not None and details.method == "alt"
        assert [d for d, _diff in details.dated_diffs] == [e["date"] for e in common_gsz]
        assert abs(details.correction - 0.8) < 1e-9
        assert abs(details.residual_mae - 0.2) < 1e-9


class TestRelativeStalenessFilter:
    """v1.10.16 C 批:共同日期窗口之前的相对陈旧度过滤(方案 §5)。

    基准 = 可参评候选(当前公式、今日 rate 有限、单表有效样本 ≥ min)中最新有效样本日;
    落后基准 > _PROMOTE_STALE_MAX_LAG_DAYS(7)天的候选不参评,恰好 7 天保留。不读墙上时间。
    """

    _LAG = _PROMOTE_STALE_MAX_LAG_DAYS

    @staticmethod
    def _rows(start, diffs, **extra):
        return [
            {"date": (start + timedelta(days=i)).isoformat(), "est": 0.0, "official": 0.0,
             "diff": d, **extra}
            for i, d in enumerate(diffs)
        ]

    def _fit_vs_gsz(self, gsz_lag_days, fit_days=20):
        """fit 05-01 起连续 fit_days 天;gsz 同起点、最新样本比 fit 落后 gsz_lag_days 天。
        gsz 误差(0.1)显著优于 fit(0.5):参评即中选;被闸剔除则只剩 1 个候选 → None。"""
        start = date(2026, 5, 1)
        fit = self._rows(start, [0.5] * fit_days)
        gsz = self._rows(start, [0.1] * (fit_days - gsz_lag_days))
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}
        errors = {"alt": candidate_rows("alt", gsz), "fit": candidate_rows("fit", fit)}
        return rates, errors

    def test_lag_below_and_at_threshold_keeps_candidate(self):
        for lag in (self._LAG - 1, self._LAG):
            rates, errors = self._fit_vs_gsz(lag)
            selected = _select(rates, errors)
            assert selected is not None and selected.method == "alt", lag

    def test_lag_over_threshold_rejects_candidate(self):
        rates, errors = self._fit_vs_gsz(self._LAG + 1)
        assert _select(rates, errors) is None

    def test_same_formula_old_window_is_rejected_even_if_comparable(self):
        # 同公式旧窗:gsz 自身 ≥8 条、与 fit 的共同日期窗口也 ≥8 —— 过滤前本可比,
        # 但它最新样本落后 28 天(停报价 / 停配对),不得借旧窗参赛 → 整体回退 None。
        start = date(2026, 5, 1)
        gsz = self._rows(start, [0.1] * _N)
        fit = self._rows(start, [0.5] * (_N + 28))
        tables = {"alt": candidate_rows("alt", gsz), "fit": candidate_rows("fit", fit)}
        assert set(evaluation.comparable_dated_diffs(tables)) == {"alt", "fit"}   # 旧口径可比
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}
        assert _select(rates, tables) is None

    def test_old_formula_rows_filtered_before_staleness_baseline(self):
        # 旧公式版本的 fit 行虽然日期最新,但公式过滤在前 → 它进不了基准;另外两个候选同窗照常比。
        # (只有基础候选按公式版本过滤;其它候选的表原样参评。)
        start = date(2026, 5, 1)
        alt = self._rows(start, [0.5] * _N)
        mix = self._rows(start, [0.2] * _N)
        stale_formula_fit = self._rows(start + timedelta(days=30), [0.1] * _N,
                                       formula_version="fit_fx_nav_v2")
        rates = {"alt": 0.5, "fit": 0.3, "mix": 0.4}
        errors = {"alt": alt, "fit": stale_formula_fit, "mix": mix}
        selected = _select(rates, errors)
        assert selected is not None and selected.method == "mix"

    def test_one_fresh_sample_does_not_replace_common_window(self):
        # gsz 恢复一条新样本后不再陈旧,但共同窗口仍须 ≥8 个共同日期:fit 只有近 10 天,
        # gsz 的 8 条旧样本与之不重叠 → 共同日期 1 个 → None(不能拿 1 条新样本当窗口)。
        fit_start = date(2026, 6, 1)
        fit = self._rows(fit_start, [0.5] * 10)
        gsz = self._rows(date(2026, 4, 1), [0.1] * _N) + [
            {"date": (fit_start + timedelta(days=9)).isoformat(), "est": 0.0, "official": 0.0,
             "diff": 0.1}
        ]
        rates = {"alt": 0.5, "fit": 0.3, "mix": None}
        errors = {"alt": candidate_rows("alt", gsz), "fit": candidate_rows("fit", fit)}
        assert _select(rates, errors) is None

    def test_all_candidates_equally_stale_are_not_rejected(self):
        # 相对闸不读墙上时间:三候选最新样本都停在 2025-01 → 无人落后基准 → 正常择源。
        start = date(2025, 1, 1)
        rates = {"alt": 0.5, "fit": 0.3, "mix": 0.4}
        errors = {
            "alt": candidate_rows("alt", self._rows(start, [0.5] * _N)),
            "fit": candidate_rows("fit", self._rows(start, [0.2] * _N)),
            "mix": candidate_rows("mix", self._rows(start, [0.3] * _N)),
        }
        selected = _select(rates, errors)
        assert selected is not None and selected.method == "fit"

    def test_candidate_without_finite_rate_cannot_be_baseline(self):
        # gsz 样本最新(6 月)但今日 rate 缺失 / NaN / inf → 不参评也不当基准;
        # fit 与 hybrid 同窗(5 月)互比照常中选,不被 gsz 的新日期挤掉。
        fit = self._rows(date(2026, 5, 1), [0.5] * _N)
        hybrid = self._rows(date(2026, 5, 1), [0.2] * _N)
        gsz = self._rows(date(2026, 6, 1), [0.1] * _N)
        for bad_rate in (None, float("nan"), float("inf")):
            rates = {"alt": bad_rate, "fit": 0.3, "mix": 0.4}
            errors = {"alt": candidate_rows("alt", gsz), "fit": candidate_rows("fit", fit),
                      "mix": candidate_rows("mix", hybrid)}
            selected = _select(rates, errors)
            assert selected is not None and selected.method == "mix", bad_rate

    def test_single_fresh_sample_candidate_cannot_be_baseline(self):
        # gsz 只有 1 条(新)样本:单表不够资格,不能充当时间基准把 fit / hybrid 全部挤掉。
        fit = self._rows(date(2026, 5, 1), [0.5] * _N)
        hybrid = self._rows(date(2026, 5, 1), [0.2] * _N)
        gsz = self._rows(date(2026, 6, 1), [0.1])
        rates = {"alt": 0.5, "fit": 0.3, "mix": 0.4}
        errors = {"alt": candidate_rows("alt", gsz), "fit": candidate_rows("fit", fit),
                  "mix": candidate_rows("mix", hybrid)}
        selected = _select(rates, errors)
        assert selected is not None and selected.method == "mix"

    def test_fake_dates_do_not_disable_the_gate(self):
        # 陈旧 gsz 表混入伪日期行(dict / 非法日历 / int)—— 伪日期进不了有效样本集合,
        # 既不能把 gsz 抬成"新鲜",也不能让闸判"无法判定"而放行。
        rates, errors = self._fit_vs_gsz(self._LAG + 8)
        errors["alt"] = errors["alt"] + [
            {"date": {"a": 1}, "est": 0.0, "official": 0.0, "diff": 0.1},
            {"date": "2026-13-45", "est": 0.0, "official": 0.0, "diff": 0.1},
            {"date": 20260701, "est": 0.0, "official": 0.0, "diff": 0.1},
        ]
        assert _select(rates, errors) is None
        # 只有伪日期行的候选连资格都没有,也不会成为基准让别人被拒。
        fit = self._rows(date(2026, 5, 1), [0.5] * _N)
        hybrid = self._rows(date(2026, 5, 1), [0.2] * _N)
        fake_only = [{"date": "2026-13-45", "est": 0.0, "official": 0.0, "diff": 0.1}] * _N
        selected = _select(
            {"alt": 0.5, "fit": 0.3, "mix": 0.4},
            {"alt": candidate_rows("alt", fake_only), "fit": candidate_rows("fit", fit),
             "mix": candidate_rows("mix", hybrid)},
        )
        assert selected is not None and selected.method == "mix"

    def test_fresh_inputs_select_exactly_as_before(self):
        # 正常新鲜样本(三候选同日期)下过滤是恒等变换:窗口、打分、correction 与不过滤时完全一致。
        start = date(2026, 5, 1)
        rates = {"alt": 0.5, "fit": 0.3, "mix": 0.4}
        errors = {
            "alt": candidate_rows("alt", self._rows(start, [0.5] * _N)),
            "fit": candidate_rows("fit", self._rows(start, [0.2] * _N)),
            "mix": candidate_rows("mix", self._rows(start, [0.3, -0.3] * (_N // 2))),
        }
        current = evaluation.candidate_errors_for_current_formulas(errors)
        assert ensemble._fresh_candidate_tables(rates, current, ("alt", "fit", "mix"), _N) == current
        selected = _select(rates, errors)
        assert selected is not None
        assert selected.method == "fit" and selected.rate == 0.3
        assert abs(selected.correction - 0.2) < 1e-9
        assert [d for d, _ in selected.dated_diffs] == [r["date"] for r in current["fit"]]

    def test_latest_valid_sample_date_semantics(self):
        rows = self._rows(date(2026, 5, 1), [0.1] * 3) + [
            {"date": "2026-06-30", "est": 0.0, "official": 0.0, "diff": float("nan")},  # 非有限 diff
            {"date": "2026-07-30", "est": 0.0, "official": 0.0},                        # 缺 diff
            {"date": {"a": 1}, "est": 0.0, "official": 0.0, "diff": 0.1},              # 伪日期
        ]
        assert evaluation.latest_valid_sample_date(rows) == date(2026, 5, 3)
        assert evaluation.latest_valid_sample_date(rows, min_samples=4) is None
        assert evaluation.latest_valid_sample_date([]) is None
        assert evaluation.latest_valid_sample_date(None) is None
        # 对照:latest_sample_date 只看 date 合法,会把非有限 diff / 缺 diff 的行也算进去。
        assert evaluation.latest_sample_date(rows) == "2026-07-30"

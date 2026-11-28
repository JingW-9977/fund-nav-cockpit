"""v1.10.13:脏 cache **字段类型错**(B 类)的收口回归。

与 v1.9.26 收的数值溢出(C 类)正交 —— 那类是「数值字段塞超大整数」,本类是
**字符串字段被塞成数值或容器**,普通值 `1` / `{"a": 1}` 就能触发,改法也不同
(isinstance 守门,不是数值强转)。四种污染形态贯穿本文件:

    int          {"date": 20260901}     与 str 同列排序 → TypeError
    dict         {"date": {"a": 1}}     当 dict key 用   → unhashable TypeError
    list         {"date": ["x"]}        同上
    紧凑串       {"date": "20260901"}   不崩,但 '-'(0x2D) < '0'(0x30),
                                        与 "2026-09-08" 比较时被排成「最新」

★ 断言的是**具体回退语义**(哪条被跳过 / 窗口取到谁 / 落哪个桶),不是「没抛异常」——
只测不抛的话,把守门写成「整表丢弃」也能过,那是另一种数据损失。
"""
import pytest

from core.cache_schema import normalized_date, text_field
from core.valuation import evaluation as E
from core.valuation import holding_basket
from core.valuation import quality as Q
from scripts import valuation_quality_board as QB
from web.services import api_service as API
from web.services import error_history_service as EHS
from tests.valuation_fixtures import candidate_rows

HOLD = holding_basket.MODEL_NAME
HOLD_VER = holding_basket.FORMULA_VERSION

# 四种污染形态的统一取值,逐个用例复用。
DIRTY_DATES = (20260901, {"a": 1}, ["2026-09-01"], None)


class TestNormalizedDate:
    """守门真源:只认 str、恰好 8 位数字、且是真日历日。"""

    def test_both_formats_normalise_to_iso(self):
        assert normalized_date("2026-09-08") == "2026-09-08"
        assert normalized_date("20260901") == "2026-09-01"

    def test_non_str_rejected_without_str_coercion(self):
        # ★ 不做 str() 兜底 —— 那会把 {'a': 1} 变成一个能排序、能当 key 的伪日期。
        for value in DIRTY_DATES:
            assert normalized_date(value) is None, value
        assert normalized_date(True) is None

    def test_wrong_digit_count_and_impossible_calendar_day_rejected(self):
        assert normalized_date("2026-9-8") is None      # 7 位
        assert normalized_date("2026090812") is None    # 10 位
        assert normalized_date("20261345") is None      # 13 月 45 日
        assert normalized_date("") is None

    def test_normalisation_restores_time_order(self):
        # 未归一时 "20260901" > "2026-09-08"('0' > '-'),归一后恢复时间序。
        assert "20260901" > "2026-09-08"
        assert normalized_date("20260901") < normalized_date("2026-09-08")


class TestTextField:
    def test_non_empty_str_passthrough_others_empty(self):
        assert text_field("拟合(海外)") == "拟合(海外)"
        assert text_field("") == ""
        for value in ({"a": 1}, ["x"], 1, None, True):
            assert text_field(value) == "", value


class TestSummarizeHistoryTypeGuard:
    """/api/error-history 的 valid.sort 与 source_dist 两处实测崩溃点。"""

    def _clean(self):
        return [
            {"date": "2026-09-08", "diff": 0.10, "source": "实时"},
            {"date": "2026-09-07", "diff": 0.20, "source": "拟合"},
        ]

    @pytest.mark.parametrize("dirty_date", DIRTY_DATES)
    def test_dirty_date_does_not_raise_and_sorts_as_oldest(self, dirty_date):
        history = [*self._clean(), {"date": dirty_date, "diff": 9.9, "source": "实时"}]
        summary = EHS._summarize_history(history)
        # 脏行仍是有效 diff 样本(计入 samples / max),但排到序首 = 视同很久以前,
        # 绝不冒充「最新」。
        assert summary["samples"] == 3
        assert summary["latest_diff"] == 0.10
        assert summary["max_abs_diff"] == 9.9

    def test_compact_date_no_longer_ranked_newest(self):
        """实测错位:紧凑串字典序大于带横线串,旧实现把 08-31 的脏行当成最新。"""
        history = [
            {"date": "2026-09-08", "diff": 0.10, "source": "实时"},
            {"date": "20260831", "diff": 7.70, "source": "实时"},
        ]
        summary = EHS._summarize_history(history)
        assert summary["latest_diff"] == 0.10, "09-08 才是最新,不是紧凑串写的 08-31"
        # history_preview 仍是升序尾部最新(前端 reverse 后顶到表头)。
        assert summary["history_preview"][-1]["date"] == "2026-09-08"

    @pytest.mark.parametrize("dirty_source", ({"a": 1}, ["x"], 7, None, ""))
    def test_dirty_source_falls_into_unknown_bucket(self, dirty_source):
        history = [
            {"date": "2026-09-08", "diff": 0.10, "source": "实时"},
            {"date": "2026-09-07", "diff": 0.20, "source": dirty_source},
        ]
        summary = EHS._summarize_history(history)
        assert summary["source_dist"] == {"实时": 1, "未知": 1}

    def test_preview_rows_never_leak_non_str_date_or_source(self):
        """v1.10.13 提示 1:history_preview 原样透传给前端,`date` 是 dict 时
        `FundErrorHistory.tsx` 的 `<td>{h.date}</td>` 会让 React 抛
        「Objects are not valid as a React child」,整个 DetailDrawer 降级到 ErrorBoundary。
        前端契约 `ErrorHistoryRecord.date: string`(非空)/ `source: string | null`,
        所以非法值落 `""`,不落 undefined。"""
        history = [
            {"date": "2026-09-08", "diff": 0.10, "source": "实时"},
            {"date": {"a": 1}, "diff": 0.20, "source": {"b": 2}},
            {"date": ["2026-09-07"], "diff": 0.30, "source": ["x"]},
            {"date": 20260906, "diff": 0.40, "source": 7},
            {"date": "20260905", "diff": 0.50, "source": "拟合"},
        ]
        preview = EHS._summarize_history(history)["history_preview"]
        assert len(preview) == 5
        for row in preview:
            assert isinstance(row["date"], str), row
            assert isinstance(row["source"], str), row
        by_diff = {row["diff"]: row for row in preview}
        # 合法紧凑串归一成带横线 ISO(与排序键同一份值,前端拿到的是可读日期)
        assert by_diff[0.50]["date"] == "2026-09-05"
        assert by_diff[0.10]["date"] == "2026-09-08"
        # 非法日期 → ""(空单元格),非法来源 → ""(前端 srcShort("") || '—')
        for diff in (0.20, 0.30, 0.40):
            assert by_diff[diff]["date"] == ""
            assert by_diff[diff]["source"] == ""

    def test_preview_keeps_clean_rows_byte_identical(self):
        """干净行逐字不变 —— 含数值字段、额外字段与带横线日期。"""
        row = {
            "date": "2026-09-08", "est_raw": 0.31, "official": 0.21,
            "diff": 0.10, "source": "拟合(海外)", "display_status": "recorded",
        }
        preview = EHS._summarize_history([dict(row)])["history_preview"]
        assert preview == [row]

    def test_preview_missing_date_or_source_key_stays_missing(self):
        """缺键的存量行保持缺键(不凭空补 "",避免改动既有 JSON 形状)。"""
        preview = EHS._summarize_history([{"diff": 0.1}])["history_preview"]
        assert preview == [{"diff": 0.1}]

    def test_latest_history_source_ignores_dirty_rows(self):
        history = [
            {"date": 20260909, "source": "混合"},            # 非 str date → 不参与
            {"date": "2026-09-09", "source": {"a": 1}},      # 非 str source → 不参与
            {"date": "2026-09-08", "source": "拟合(海外)"},
        ]
        assert EHS._latest_history_source(history) == "拟合(海外)"


class TestApiServiceAccuracyTypeGuard:
    """/api/valuation 单基金 accuracy 的裸 sort(原 /api/dashboard 组合误差健康度两处随 v1.12.62 删除)。"""

    @pytest.mark.parametrize("dirty_date", DIRTY_DATES)
    def test_fund_accuracy_does_not_raise(self, dirty_date):
        history = [
            {"date": "2026-09-08", "diff": 0.10},
            {"date": dirty_date, "diff": 9.90},
        ]
        acc = API._compute_fund_accuracy(history)
        assert acc["sample_count"] == 2
        # 降序排序里无效日期落末尾 → last_error 取真正最新那条。
        assert acc["last_error"] == 0.10

    def test_fund_accuracy_compact_date_not_newest(self):
        history = [
            {"date": "2026-09-08", "diff": 0.10},
            {"date": "20260831", "diff": 7.70},
        ]
        assert API._compute_fund_accuracy(history)["last_error"] == 0.10


class TestCandidateWinRatesTypeGuard:
    """monitor 热路径(estimate_one 收尾每只基金每轮必走)。"""

    def _rows(self, dates, diff):
        return [{"date": d, "diff": diff, "est": 0.0, "official": 0.0} for d in dates]

    @pytest.mark.parametrize("dirty_date", DIRTY_DATES)
    def test_dirty_date_row_skipped_not_raising(self, dirty_date):
        # ★ 必须带匹配 formula_version,否则整表先被 candidate_errors_for_current_formulas
        #    过滤掉,测不到本函数内部的守门。
        tables = {
            "holding_top10": candidate_rows("holding_top10", self._rows(["2026-09-08", dirty_date], 0.10)),
            "fit": candidate_rows("fit", self._rows(["2026-09-08", dirty_date], 0.50)),
        }
        rates = E.candidate_win_rates(tables)
        # 只有 09-08 是可比配对日;脏行被跳过,不形成第二个伪配对日。
        assert rates == {"holding_top10": (1.0, 1), "fit": (0.0, 1)}

    def test_two_date_formats_of_same_day_are_one_comparable_day(self):
        tables = {
            "holding_top10": candidate_rows("holding_top10", self._rows(["20260908"], 0.10)),
            "fit": candidate_rows("fit", self._rows(["2026-09-08"], 0.50)),
        }
        assert E.candidate_win_rates(tables) == {"holding_top10": (1.0, 1), "fit": (0.0, 1)}

    def test_non_base_branch_passthrough_still_guarded(self):
        """holding_top10 这类非基础分支由上游**原样透传**,守门只能在本函数内生效。"""
        tables = {
            "fit": candidate_rows("fit", self._rows(["2026-09-08"], 0.50)),
            HOLD: [
                {"date": "2026-09-08", "diff": 0.10, "formula_version": HOLD_VER},
                {"date": {"a": 1}, "diff": 0.01, "formula_version": HOLD_VER},
            ],
        }
        # 上游确实不过滤非基础分支(脏行原样还在),本函数仍不得抛。
        assert E.candidate_errors_for_current_formulas(tables)[HOLD][1]["date"] == {"a": 1}
        rates = E.candidate_win_rates(tables)
        assert rates == {HOLD: (1.0, 1), "fit": (0.0, 1)}

    @pytest.mark.parametrize("dirty_date", DIRTY_DATES)
    def test_dated_diff_map_drops_dirty_rows(self, dirty_date):
        rows = self._rows(["2026-09-08", dirty_date], 0.10)
        assert E._dated_diff_map(rows) == {"2026-09-08": 0.10}

    def test_recent_finite_diffs_treats_dirty_date_as_oldest(self):
        rows = [
            {"date": 20260909, "diff": 9.9},
            {"date": "2026-09-08", "diff": 0.1},
            {"date": "2026-09-07", "diff": 0.2},
        ]
        # 近 2 条按 date 降序 = 09-08 / 09-07;脏行按最旧处理,不挤进近窗。
        assert E._recent_finite_diffs(rows, 2) == [0.1, 0.2]


class TestSameClassSweep:
    """自审 #1「扫同类」:同一污染字段在 evaluation / promotion 里的其余日期消费点。

    这几处旧写法都带 `str(...)` 兜底,所以**不崩**,但都会把 `{"a": 1}` 变成一个
    能排序、能当 key、能当 max 的伪日期 —— 与上面几条是同一个缺陷类。
    """

    def _amp_rows(self, dates, est=1.0, official=0.5):
        return [{"date": d, "est": est, "official": official} for d in dates]

    def test_fit_amp_dated_pairs_drops_dirty_date_not_just_empty(self):
        """该函数 docstring 自述「缺 date 直接丢弃防伪历史」—— 非 str 同属「缺」。"""
        rows = self._amp_rows(["2026-09-08"]) + [
            {"date": {"a": 1}, "est": 99.0, "official": 0.0},
            {"date": ["x"], "est": 99.0, "official": 0.0},
            {"date": 20260901, "est": 99.0, "official": 0.0},
        ]
        pairs = E._fit_amp_dated_pairs(rows)
        assert [d for d, _e, _o in pairs] == ["2026-09-08"]

    def test_fit_amp_dated_pairs_dedupes_two_formats_of_same_day(self):
        """去重是前视泄漏的防线:同一天写成两种格式必须折成一条(后来者覆盖)。"""
        rows = [
            {"date": "2026-09-01", "est": 1.0, "official": 0.5},
            {"date": "20260901", "est": 2.0, "official": 1.0},
        ]
        assert E._fit_amp_dated_pairs(rows) == [("2026-09-01", 2.0, 1.0)]

    def test_rolling_amplitude_beta_dirty_date_does_not_take_newest_slot(self):
        """近窗按 date 降序取:脏行不得靠 `str()` 排序挤掉真样本。"""
        clean = self._amp_rows([f"2026-09-{d:02d}" for d in range(1, 9)], est=1.0, official=0.5)
        dirty = [{"date": 20260930, "est": 1.0, "official": 100.0}]
        beta_clean = E.rolling_amplitude_beta(clean, recent_n=8, min_samples=8)
        beta_dirty = E.rolling_amplitude_beta(clean + dirty, recent_n=8, min_samples=8)
        assert beta_clean is not None
        assert beta_dirty == beta_clean

    def test_amplitude_calibrated_dated_diffs_labels_are_normalised(self):
        rows = self._amp_rows([f"2026-09-{d:02d}" for d in range(1, 9)]) + [
            {"date": "20260909", "est": 1.0, "official": 0.5},
        ]
        labels = [d for d, _v in E.amplitude_calibrated_dated_diffs(rows)]
        assert labels, "至少有一条 β 生效日"
        assert all(len(d) == 10 and d[4] == "-" for d in labels), labels

    @pytest.mark.parametrize("dirty_date", DIRTY_DATES)
    def test_latest_sample_date_ignores_dirty_rows(self, dirty_date):
        rows = [{"date": "2026-09-08", "diff": 0.1}, {"date": dirty_date, "diff": 0.2}]
        assert E.latest_sample_date(rows) == "2026-09-08"

    def test_latest_sample_date_dict_no_longer_wins_max(self):
        """`{`(0x7B) 大于任何数字 —— 旧 `str()` 写法让脏行稳稳当上 max,再让
        sample_date_lag_days 返回 None(「无法判定不拦截」),悄悄关掉 staleness 闸。"""
        base = [{"date": "2026-09-08", "diff": 0.1}]
        cand = [{"date": "2026-09-01", "diff": 0.2}, {"date": {"a": 1}, "diff": 0.3}]
        assert E.sample_date_lag_days(base, cand) == 7

    def test_promotion_latest_date_no_longer_raises_on_mixed_types(self):
        from core.valuation import promotion
        rows = [{"date": "2026-09-08"}, {"date": 20260901}]
        assert promotion._latest_date(rows) == "2026-09-08"


class TestClassifyConfidenceSourceGuard:
    """B-1:est_source 非 str 时 `"(降级)" in est_source` 直接 TypeError。"""

    @pytest.mark.parametrize("dirty_source", ({"a": 1}, ["实时"], 7, True))
    def test_dirty_est_source_falls_back_to_missing_source_low(self, dirty_source):
        level, reason = E.classify_confidence(dirty_source, {"fit_mae": 0.1})
        assert (level, reason) == ("low", "估值源缺失,沿用昨日结算")

    def test_clean_source_behaviour_unchanged(self):
        assert E.classify_confidence("官方", {}, is_official_published=True)[0] == "high"
        assert E.classify_confidence("实时(降级)", {"fit_mae": 1.2})[0] == "medium"


class TestQualityBoardTypeGuard:
    """离线质量榜(scripts/valuation_quality_board.py 消费)同款守门。"""

    def test_positive_shares_remain_position_when_official_nav_missing(self):
        rows, total = QB.build_rows(
            [{"code": "000001", "name": "缺官净持仓", "shares": "10"}],
            {"000001": {"actual": None}}, recent_n=10,
        )
        assert rows[0]["has_position"] is True
        assert rows[0]["market_val"] is None
        assert total == 0

    @pytest.mark.parametrize("dirty_date", DIRTY_DATES)
    def test_fund_error_metrics_does_not_raise(self, dirty_date):
        history = [
            {"date": "2026-09-08", "diff": 0.10},
            {"date": dirty_date, "diff": 9.90},
        ]
        m = Q.fund_error_metrics(history)
        assert m["sample_count"] == 2
        assert m["last_error"] == 0.10

    def test_fund_error_metrics_compact_date_not_newest(self):
        history = [
            {"date": "2026-09-08", "diff": 0.10},
            {"date": "20260831", "diff": 7.70},
        ]
        assert Q.fund_error_metrics(history)["last_error"] == 0.10

    @pytest.mark.parametrize("dirty_date", DIRTY_DATES)
    def test_source_selection_stats_does_not_raise(self, dirty_date):
        history = [
            {"date": "2026-09-08", "diff": 0.50, "source": "拟合"},
            {"date": dirty_date, "diff": 9.90, "source": "持仓穿透"},
        ]
        tables = {
            "holding_top10": candidate_rows("holding_top10", [
                {"date": "2026-09-08", "diff": 0.10},
                {"date": dirty_date, "diff": 0.01},
            ]),
            "fit": candidate_rows("fit", [
                {"date": "2026-09-08", "diff": 0.50},
                {"date": dirty_date, "diff": 0.02},
            ]),
        }
        stats = Q.source_selection_stats(history, tables)
        # 只有 09-08 可比:选了 fit(0.50),事后最优是持仓穿透(0.10)→ regret 0.40。
        assert stats["regret_n"] == 1
        assert stats["regret"] == 0.4

    def test_missing_date_rows_do_not_form_a_pseudo_pairing_day(self):
        """缺 date 的多候选样本不得在 "" 这把共享键上凑出伪配对日。"""
        history = [{"diff": 0.50, "source": "拟合"}]
        tables = {
            "gsz": candidate_rows("gsz", [{"diff": 0.10}]),
            "fit": candidate_rows("fit", [{"diff": 0.50}]),
        }
        stats = Q.source_selection_stats(history, tables)
        assert stats["regret_n"] == 0
        assert stats["regret"] is None

    @pytest.mark.parametrize("dirty_source", ({"a": 1}, ["x"], 7))
    def test_dirty_source_not_normalised_to_a_method(self, dirty_source):
        assert Q._source_to_method(dirty_source) is None

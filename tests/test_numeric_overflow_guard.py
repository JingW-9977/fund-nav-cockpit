"""v1.9.26:脏数值输入的收口回归。

三类,来源都是**本地可手改 JSON**(data/quant_engine_cache.json、funds.json):

- **A 类** JSON 超大整数(310 位)—— `json.loads` 产出的 Python int 没有上限,
  `float()` / `math.isfinite()` / `f"{x:.2f}"` / `int*float` 全抛 **OverflowError**,
  而全库旧写法只捕 `(TypeError, ValueError)`。
- **C 类** 输入各自有限、**运算结果**溢出成 `inf`(如 `1e308 − (−1e308)`)。
  它落盘后会让 `json.dumps(allow_nan=False)`(web/decimal_utils 的默认响应类)
  把 `/api/error-history` 打成 500,所以写入侧与读路径两头都要守。
- **B-2** 非字符串 `formula_version` 原先 `.strip()` 直接 AttributeError,
  打断整条盘后配对链。

★ 这些用例断言的是**具体回退语义**(跳过哪条 / 清哪个槽 / 落哪个分支),不是
「没抛异常」—— 只测不抛的话,把守门写成「整表丢弃」也能过,那是另一种数据损失。
"""
import json
import math
from unittest.mock import patch

import pytest

from core.valuation import candidates as C
from core.valuation import evaluation as E
from core.valuation import holding_basket
from web.decimal_utils import DecimalJSONResponse
from web.services import error_history_service as EHS
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS
from tests.store_helpers import FakeStore
from tests.valuation_fixtures import candidate_rows

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


BIG = 10**309          # 超出 float 范围的 JSON 整数字面量
HUGE = 1e308           # 有限,但两个一加/一减就溢出
HOLD = holding_basket.MODEL_NAME
HOLD_VER = holding_basket.FORMULA_VERSION


def _slot(**kw):
    base = {"rate": 0.5, "source": "拟合"}
    base.update(kw)
    return base


class TestRecordErrorHistoryAClass:
    """主配对链:不可用的 rate/official → **pop 异常槽位**并返 False,不碰其他 nav_date。"""

    def test_huge_rate_pops_only_that_slot_and_returns_false(self):
        entry = {"pending_estimates": {
            "20260701": _slot(rate=BIG),
            "20260702": _slot(rate=0.4),
        }}
        assert E.record_error_history(entry, "20260701", 0.3, "拟合") is False
        # 异常槽被摘除,另一天的槽原样保留(数据异常隔离)
        assert "20260701" not in entry["pending_estimates"]
        assert entry["pending_estimates"]["20260702"] == _slot(rate=0.4)
        assert "error_history" not in entry

    def test_huge_official_rate_same_semantics(self):
        entry = {"pending_estimates": {"20260701": _slot()}}
        assert E.record_error_history(entry, "20260701", BIG, "拟合") is False
        assert entry.get("pending_estimates") in (None, {})

    def test_last_slot_removed_drops_the_whole_key(self):
        entry = {"pending_estimates": {"20260701": _slot(rate=BIG)}}
        E.record_error_history(entry, "20260701", 0.3, "拟合")
        assert "pending_estimates" not in entry

    def test_huge_display_rate_keeps_main_record_but_drops_optional_pair(self):
        """display_rate 是**可选**字段:不可用只丢它自己那一对,主记录照写。"""
        entry = {"pending_estimates": {"20260701": _slot(display_rate=BIG)}}
        assert E.record_error_history(entry, "20260701", 0.3, "拟合") is True
        rec = entry["error_history"][0]
        assert rec["est_raw"] == 0.5 and rec["official"] == 0.3
        assert rec["diff"] == 0.2
        assert "est_display" not in rec and "diff_display" not in rec


class TestRecordErrorHistoryCClass:
    """C 类:输入有限、差值溢出 —— 绝不把 inf 写进 error_history。"""

    def test_overflowing_diff_pops_slot_and_writes_nothing(self):
        entry = {"pending_estimates": {"20260701": _slot(rate=HUGE)}}
        assert E.record_error_history(entry, "20260701", -HUGE, "拟合") is False
        assert "error_history" not in entry
        assert "pending_estimates" not in entry

    def test_overflowing_display_diff_drops_only_optional_pair(self):
        """主 diff 有限、只有 display 差值溢出 → 主记录照写,可选那一对整对不写。

        构造:official = −1e308 时,rate=0.5 的主 diff = 1e308(**有限**),
        而 display_rate=1e308 的展示差 = 1e308 − (−1e308) = inf。
        """
        entry = {"pending_estimates": {"20260701": _slot(rate=0.5, display_rate=HUGE)}}
        assert E.record_error_history(entry, "20260701", -HUGE, "拟合") is True
        rec = entry["error_history"][0]
        assert math.isfinite(rec["diff"])
        assert "est_display" not in rec and "diff_display" not in rec
        json.dumps(rec, allow_nan=False)

    def test_written_history_is_always_json_compliant(self):
        """写进去的每条都必须能过 allow_nan=False —— 这是不进 500 的根本保证。"""
        entry = {"pending_estimates": {
            "20260701": _slot(rate=0.5, display_rate=0.4),
        }}
        E.record_error_history(entry, "20260701", 0.3, "拟合")
        json.dumps(entry["error_history"], allow_nan=False)  # 不抛即通过


class TestCandidateAndShadowTablesSkipOnlyBadEntry:
    """候选表:坏的只跳过**该候选**,同槽其他候选照常累积。"""

    def test_candidate_errors_skips_only_huge_one(self):
        """坏的那一次不写,不牵连别的表(候选表里别的分支、同一候选之前的好样本)。"""
        entry = {"candidate_errors": {"holding_top10": [{"date": "2026-06-30", "diff": 0.2}]}}
        E.record_candidate_errors(entry, "20260630", 0.3, {"fit": 0.4}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        E.record_candidate_errors(entry, "20260701", 0.3, {"fit": BIG}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        tables = entry["candidate_errors"]
        assert [row["diff"] for row in tables["fit"]] == [round(0.4 - 0.3, 4)]
        assert tables["holding_top10"] == [{"date": "2026-06-30", "diff": 0.2}]

    def test_candidate_errors_skips_overflowing_diff(self):
        entry = {}
        # HUGE − (−HUGE) = inf → 跳过,不建表
        E.record_candidate_errors(entry, "20260701", -HUGE, {"fit": HUGE}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        assert "fit" not in entry.get("candidate_errors", {})
        # −HUGE − (−HUGE) = 0.0 → 正常记
        E.record_candidate_errors(entry, "20260702", -HUGE, {"fit": -HUGE}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        assert entry["candidate_errors"]["fit"][0]["diff"] == 0.0

    def test_shadow_errors_skips_only_huge_anchor(self):
        entry = {}
        E.record_shadow_errors(entry, "20260701", 0.3, {"sh000300": BIG, "sz399006": 0.4})
        tables = entry["shadow_errors"]
        assert "sh000300" not in tables
        assert tables["sz399006"][0]["diff"] == round(0.4 - 0.3, 4)

    def test_huge_official_aborts_whole_table_write(self):
        """official 是全表共用的配对基准,它坏了整批都没有意义 → 整个不写。"""
        entry = {}
        E.record_candidate_errors(entry, "20260701", BIG, {"gsz": 0.5, "fit": 0.4}, candidate_versions=_CANDIDATE_FORMULA_VERSIONS)
        assert "candidate_errors" not in entry


class TestModelShadowErrors:
    def test_huge_rate_skips_that_model(self):
        entry = {}
        E.record_model_shadow_errors(entry, "20260701", 0.3, {
            HOLD: {"rate": BIG, "formula_version": HOLD_VER}})
        assert "model_shadow_errors" not in entry

    def test_huge_optional_metric_drops_only_that_key(self):
        entry = {}
        E.record_model_shadow_errors(entry, "20260701", 0.3, {
            HOLD: {"rate": 0.42, "formula_version": HOLD_VER,
                   "quote_coverage_ratio": BIG, "nav_covered_pct": 52.0}})
        rec = entry["model_shadow_errors"][HOLD][0]
        assert rec["est"] == 0.42
        assert "quote_coverage_ratio" not in rec
        assert rec["nav_covered_pct"] == 52.0

    def test_b2_non_string_formula_version_is_treated_as_mismatch(self):
        """B-2:非 str formula_version 原先 .strip() 直接 AttributeError 打断配对链。

        新语义 = 视同版本不匹配 → 只拒绝这枚快照、不抛。A 批 review P1-2 起「不匹配」不再清表
        (旧槽迟到不得反向清空已重攒的新版证据),既有表原样保留。
        """
        kept = [{"date": "2026-06-30", "diff": 0.1}]
        entry = {"model_shadow_errors": {HOLD: list(kept)}}
        E.record_model_shadow_errors(entry, "20260701", 0.3, {
            HOLD: {"rate": 0.42, "formula_version": 123}})
        assert entry["model_shadow_errors"][HOLD] == kept

    def test_none_formula_version_behaviour_unchanged(self):
        """None 原本就走 `(None or "").strip()` → ""(不匹配),行为不能变。"""
        entry = {}
        E.record_model_shadow_errors(entry, "20260701", 0.3, {
            HOLD: {"rate": 0.42, "formula_version": None}})
        assert "model_shadow_errors" not in entry


class TestWindowFunctionsSkipBadRows:
    def _hist(self, bad):
        return [
            {"date": "2026-07-01", "diff": 0.2},
            {"date": "2026-07-02", "diff": bad},
            {"date": "2026-07-03", "diff": 0.4},
        ]

    def test_recent_finite_values_skips_and_shrinks_window(self):
        for bad in (BIG, -BIG, float("inf"), float("nan")):
            vals = E._recent_finite_values(self._hist(bad), 10, "diff")
            assert vals == [0.4, 0.2], f"bad={bad!r}"

    def test_compute_error_offset_ignores_bad_row(self):
        hist = [{"date": f"2026-07-{i:02d}", "diff": 0.2} for i in range(1, 6)]
        hist.append({"date": "2026-07-06", "diff": BIG})
        # 5 条有效样本(= _ERROR_OFFSET_MIN_SAMPLES)仍出值,坏条不进分母
        assert E.compute_error_offset(hist) == 0.2

    def test_dated_diff_map_skips_bad_row(self):
        m = E._dated_diff_map(self._hist(BIG))
        assert m == {"2026-07-01": 0.2, "2026-07-03": 0.4}

    def test_candidate_win_rates_skips_bad_row(self):
        ce = {
            "holding_top10": [{"date": "2026-07-01", "diff": BIG}, {"date": "2026-07-02", "diff": 0.9}],
            "fit": candidate_rows('fit', [{"date": "2026-07-01", "diff": 0.1}, {"date": "2026-07-02", "diff": 0.2}]),
        }
        rates = E.candidate_win_rates(ce)
        # 07-01 只剩 fit 一个候选 → 不是可比日;07-02 两个都在,fit 赢
        assert rates["fit"] == (1.0, 1)
        assert rates["holding_top10"] == (0.0, 1)

    def test_rolling_amplitude_beta_skips_bad_pair(self):
        rows = [{"date": f"2026-07-{i:02d}", "est": 1.0, "official": 0.5} for i in range(1, 9)]
        rows.append({"date": "2026-07-09", "est": BIG, "official": 0.5})
        beta = E.rolling_amplitude_beta(rows)
        assert beta is not None and math.isfinite(beta)


class TestBandAndConfidenceFallbacks:
    def test_band_huge_fit_mae_falls_back_to_no_band(self):
        """样本不足时走 fit_mae 兜底;fit_mae 不可用 → (None, None, 0)。"""
        assert E.compute_estimate_band([], BIG) == (None, None, 0)
        assert E.compute_estimate_band([{"date": "2026-07-01", "diff": 0.5}], BIG) == (None, None, 0)

    def test_band_keeps_isinstance_gate_for_strings(self):
        """★ 行为边界:fit_mae 兜底历来只认真数值,字符串仍不放行(safe_finite 会接受 '0.5')。"""
        assert E.compute_estimate_band([], "0.5") == (None, None, 0)
        assert E.compute_estimate_band([], True) == (None, None, 0)
        assert E.compute_estimate_band([], 0.6)[1] == "fit_mae"

    def test_band_huge_correction_treated_as_zero(self):
        hist = [{"date": f"2026-07-{i:02d}", "diff": 0.2} for i in range(1, 8)]
        band, src, n = E.compute_estimate_band(hist, 0.2, BIG)
        assert src == "error_history_resid" and n == 7
        assert band is not None and math.isfinite(band)

    def test_confidence_huge_residual_mae_falls_through(self):
        """不可用 → 不落「中选源校正后 MAE」分支,继续走后面的判定。"""
        level, reason = E.classify_confidence("持仓穿透(海外)", {"fit_mae": 0.2},
                                              selected_residual_mae=BIG)
        assert level == "medium"
        assert "中选源校正后" not in reason

    def test_confidence_residual_mae_keeps_isinstance_gate(self):
        level, _ = E.classify_confidence("持仓穿透(海外)", {"fit_mae": 0.2},
                                         selected_residual_mae="9.9")
        assert level == "medium"  # 字符串仍被 isinstance 挡住,不当成 9.9pp

    def test_confidence_retired_downgrade_label_does_not_crash_on_huge_fit_mae(self):
        """「实时(降级)」已不再产出、也没有专门分支(v1.16.0);旧标签配上不可用的 fit_mae 仍不崩。"""
        level, reason = E.classify_confidence("实时(降级)", {"fit_mae": BIG})
        assert level == "medium"
        assert "已降级到纯实时估值" not in reason

    def test_confidence_huge_fit_mae_in_pure_fit_branch(self):
        level, reason = E.classify_confidence("拟合", {"fit_mae": BIG})
        assert level == "medium"
        assert "纯拟合误差偏大" not in reason

    def test_confidence_fit_mae_rejects_numeric_strings(self):
        """safe_finite 能转字符串，但这个 cache 字段旧契约隐式要求数值类型。"""
        level, reason = E.classify_confidence("拟合", {"fit_mae": "0.8"})
        assert level == "medium"
        assert "纯拟合误差偏大" not in reason

    def test_confidence_fit_mae_keeps_bool_behavior(self):
        """bool 历来可参与比较/格式化；本版只阻止字符串行为漂移。"""
        level, reason = E.classify_confidence("拟合", {"fit_mae": True})
        assert level == "low"
        assert "1.00pp" in reason

    def test_cold_start_guard_huge_band_drops_band_but_keeps_downgrade(self):
        conf, reason, band = E.apply_cold_start_guard("high", "原因", BIG, 3)
        assert conf == "medium"           # 降档照做
        assert "验证中" in reason
        assert band is None               # 区间不可用 → None,不把脏值透给下游

    def test_cold_start_guard_normal_band_still_inflates(self):
        _, _, band = E.apply_cold_start_guard("high", "原因", 0.4, 3)
        assert band is not None and band > 0.4

    def test_volatility_guard_huge_est_rate_returns_unchanged(self):
        hist = [{"date": f"2026-07-{i:02d}", "official": 0.5} for i in range(1, 8)]
        assert E.apply_volatility_range_guard("medium", "原因", BIG, hist) == ("medium", "原因")

    def test_anomaly_flag_returns_false(self):
        assert E.anomaly_flag(BIG, {"rate": 0.1}, "拟合", 100) is False
        assert E.anomaly_flag(0.5, {"rate": BIG}, "拟合", 100) is False
        assert E.anomaly_flag(HUGE, {"rate": -HUGE}, "拟合", 100) is False  # C 类:差值溢出

    def test_market_status_returns_neutral(self):
        assert E.market_status(BIG) == "neutral"
        assert E.market_status(-BIG) == "neutral"
        assert E.market_status(float("inf")) == "neutral"
        assert E.market_status(0.6) == "strong"  # 正常值不受影响


class TestEstimateOneEndToEnd:
    """估值主链:cache 里的脏 error_offset 原先是**裸** float(),直接打崩 estimate_one。"""

    def _cache(self, **entry_kw):
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "usIXIC", "desc": "纳指跟踪"},
            "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"},
        }
        entry.update(entry_kw)
        return {"600000": entry}

    def _run(self, cache):
        from core.engine.monitor import LiveMonitorEngine
        eng = LiveMonitorEngine()
        with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5), \
                patch.object(LiveMonitorEngine, "_calc_fx_adjustment", return_value=(0.0, "USDCNH")), \
                patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True):
            return eng.estimate_one(
                "600000", "纳指基金", cache, prices={}, bond_avg={},
                max_price_date="20260508", is_overseas_keys=set(), has_position=True,
            )

    def test_huge_error_offset_is_treated_as_no_correction(self):
        vr = self._run(self._cache(error_offset=BIG))
        assert vr is not None
        assert vr.error_offset == 0.0
        assert vr.est_rate == vr.est_rate_raw   # 没有被脏 offset 修正

    def test_unvalidated_normal_error_offset_is_not_applied(self):
        vr = self._run(self._cache(error_offset=0.1))
        assert vr.error_offset == 0.0
        assert vr.est_rate == vr.est_rate_raw

    def test_huge_actual_rate_does_not_crash_anomaly(self):
        cache = self._cache()
        cache["600000"]["actual"]["rate"] = BIG
        assert self._run(cache) is not None

    def test_huge_error_history_diff_does_not_crash(self):
        cache = self._cache(error_history=[
            {"date": "2026-05-0%d" % i, "diff": BIG} for i in range(1, 8)])
        assert self._run(cache) is not None


class TestErrorHistoryServiceToleratesDirtyCache:
    """读路径必须扛住**存量**脏 cache —— 写入侧本版才补守门,盘上的旧 inf 还在。"""

    def _dirty_history(self):
        return [
            {"date": "2026-07-01", "est_raw": 0.5, "official": 0.3, "diff": 0.2, "source": "拟合"},
            {"date": "2026-07-02", "est_raw": HUGE, "official": -HUGE,
             "diff": float("inf"), "source": "拟合"},
            {"date": "2026-07-03", "est_raw": 0.6, "official": 0.4, "diff": 0.2, "source": "实时"},
        ]

    def test_inf_sample_is_skipped_not_counted(self):
        s = EHS._summarize_history(self._dirty_history())
        assert s["samples"] == 2                       # inf 那条不算有效样本
        assert math.isfinite(s["mae_5"]) and s["mae_5"] == 0.2
        assert math.isfinite(s["latest_diff"])
        assert all(r["date"] != "2026-07-02" for r in s["history_preview"])

    def test_preview_row_drops_non_finite_optional_fields(self):
        """preview 透传原始记录:同行的 est_raw/official 若是 inf,剔除该键而非整行丢。"""
        hist = [{"date": "2026-07-01", "est_raw": float("inf"), "official": 0.3,
                 "diff": 0.2, "source": "拟合"}]
        row = EHS._summarize_history(hist)["history_preview"][0]
        assert "est_raw" not in row
        assert row["official"] == 0.3 and row["diff"] == 0.2
        assert row["source"] == "拟合"

    def test_summary_is_json_compliant(self):
        s = EHS._summarize_history(self._dirty_history())
        json.dumps(s, allow_nan=False)     # 不抛即通过

    def test_huge_int_diff_also_skipped(self):
        hist = [{"date": "2026-07-01", "diff": BIG, "source": "拟合"},
                {"date": "2026-07-02", "diff": 0.2, "source": "拟合"}]
        assert EHS._summarize_history(hist)["samples"] == 1

    def test_shares_keeps_legacy_inf_semantics(self):
        """★ 边界:shares 走 _safe_float(不查有限性),inf 份额仍算「有持仓」。

        本版**不**改持仓判定 —— 换成 safe_finite 会让 inf 份额悄悄变成「无持仓」。
        """
        assert EHS._safe_float(float("inf")) == float("inf")
        assert (EHS._safe_float(float("inf")) or 0.0) > 0
        assert EHS._safe_float(BIG) is None   # 超大整数仍必须被挡(原先 OverflowError)


class TestErrorHistoryRouteStays200:
    """真实 HTTP 回归:含 inf 的缓存必须仍返回 200,异常样本被跳过。

    默认响应类 `DecimalJSONResponse` 用 `json.dumps(allow_nan=False)`,
    inf 一旦进 payload 就是 500 —— 这条链纯内存复现过,必须钉死。
    """

    @classmethod
    def setup_class(cls):
        from fastapi.testclient import TestClient
        from web.auth import current_user_store, verify_session
        from web.main import app
        app.dependency_overrides[verify_session] = lambda: "test-user"
        app.dependency_overrides[current_user_store] = lambda: STORE
        cls.app, cls.verify_session, cls.current_user_store = app, verify_session, current_user_store
        cls.client = TestClient(app)

    @classmethod
    def teardown_class(cls):
        cls.app.dependency_overrides.pop(cls.verify_session, None)
        cls.app.dependency_overrides.pop(cls.current_user_store, None)

    def _hit(self, cache):
        funds = [{"code": "HELD", "name": "持仓 A", "shares": "100"}]
        with patch.object(STORE, "load_funds", return_value=funds), \
             patch("web.services.error_history_service.load_cache_readonly", return_value=cache):
            return self.client.get("/api/error-history")

    def test_inf_diff_in_cache_still_200(self):
        r = self._hit({"HELD": {
            "error_history": [
                {"date": "2026-07-01", "diff": 0.2, "source": "拟合"},
                {"date": "2026-07-02", "diff": float("inf"), "source": "拟合"},
            ],
            "error_offset": 0.05,
        }})
        assert r.status_code == 200
        item = r.json()["items"][0]
        assert item["samples"] == 1                       # inf 样本被跳过
        assert item["mae_5"] == 0.2

    def test_inf_error_offset_in_cache_still_200(self):
        r = self._hit({"HELD": {
            "error_history": [{"date": "2026-07-01", "diff": 0.2, "source": "拟合"}],
            "error_offset": float("inf"),
        }})
        assert r.status_code == 200
        assert r.json()["items"][0]["error_offset"] == 0.0   # 不可用 → 视同无修正

    def test_huge_int_fields_in_cache_still_200(self):
        r = self._hit({"HELD": {
            "error_history": [
                {"date": "2026-07-01", "diff": BIG, "est_raw": BIG, "source": "拟合"},
                {"date": "2026-07-02", "diff": 0.3, "source": "拟合"},
            ],
            "error_offset": BIG,
        }})
        assert r.status_code == 200
        item = r.json()["items"][0]
        assert item["samples"] == 1 and item["error_offset"] == 0.0

    def test_inf_in_preview_only_field_still_200(self):
        """diff 有限但同行 est_raw=inf —— preview 透传路径的 500 入口。"""
        r = self._hit({"HELD": {
            "error_history": [{"date": "2026-07-01", "diff": 0.2,
                               "est_raw": float("inf"), "official": 0.3, "source": "拟合"}],
            "error_offset": 0.0,
        }})
        assert r.status_code == 200
        preview = r.json()["items"][0]["history_preview"][0]
        assert "est_raw" not in preview and preview["diff"] == 0.2


class TestDecimalJSONResponseIsTheReasonWeCare:
    """把「为什么 inf 必须挡在 payload 外」这条前提本身钉住。"""

    def test_allow_nan_false_rejects_inf(self):
        import pytest
        with pytest.raises(ValueError):
            DecimalJSONResponse(content={}).render({"x": float("inf")})

    def test_finite_payload_renders(self):
        assert DecimalJSONResponse(content={}).render({"x": 0.5})


# ══════════════════════════════════════════════════════════════════════════
# codex round-1 反馈:P1 聚合溢出 / P2 报价活性闸行为回退
# ══════════════════════════════════════════════════════════════════════════

class TestAggregationOverflowP1:
    """★ round-1 P1:**每条样本都过了单值守门**,聚合仍可能溢出。

    `safe_finite` 只保证输入有限 —— 两条各自合法的 1e308,内建 sum 静默成 inf、
    `statistics.fmean` 直接 OverflowError,两种都让接口 500。这些用例锁「聚合出口
    返回 None(= 算不出可用统计量)」而不是崩、也不是把 inf 传下去。
    """

    def _extreme(self, n=6):
        return [{"date": f"2026-07-{i + 1:02d}", "diff": HUGE,
                 "est": HUGE, "official": HUGE, "source": "拟合"} for i in range(n)]

    def test_evaluation_means_return_none(self):
        rows = self._extreme(10)
        assert E.recent_candidate_mae(rows) is None

    def test_effective_deviation_does_not_emit_inf_fit_mae(self):
        """fit_mae 会经 ValuationResult 进 /api/valuation —— 绝不能是 inf。"""
        dev = E.effective_deviation({}, {"fit": self._extreme(10)})
        assert "fit_mae" not in dev or math.isfinite(dev["fit_mae"])

    def test_comparable_stats_drops_overflowing_candidate(self):
        rows = self._extreme(10)
        out = E.comparable_candidate_stats({"gsz": rows, "fit": rows})
        for mae, bias, _n in out.values():
            assert math.isfinite(mae) and math.isfinite(bias)

    def test_compute_error_offset_stays_finite(self):
        off = E.compute_error_offset(self._extreme(10))
        assert math.isfinite(off)

    def test_compute_estimate_band_stays_finite(self):
        band, _src, _n = E.compute_estimate_band(self._extreme(10), 0.2)
        assert band is None or math.isfinite(band)

    def test_baseline_common_stats_stays_finite_or_none(self):
        rows = self._extreme(10)
        out = E.baseline_common_stats(rows, {"sh000300": rows})
        if out is not None:
            base_mae, cands, _n = out
            assert math.isfinite(base_mae)
            assert all(math.isfinite(v) for v in cands.values())

    def test_quality_metrics_return_none_not_inf(self):
        from core.valuation import quality as Q
        m = Q.fund_error_metrics(self._extreme(10))
        assert m["mae"] is None and m["bias"] is None
        assert math.isfinite(m["max_err"])          # max 不是聚合,原样保留
        json.dumps(m, allow_nan=False)

    def test_api_service_accuracy_block_is_json_compliant(self):
        """accuracy 块直接进 /api/valuation。"""
        from web.services import api_service as API
        acc = API._compute_fund_accuracy(self._extreme(10))
        assert acc["mae_recent_5"] is None and acc["bias_recent_5"] is None
        json.dumps(acc, allow_nan=False)

    def test_summarize_history_with_two_finite_extremes(self):
        """★ review 点名的最小复现:两条同号有限极值 → 旧实现在 fmean 抛。"""
        hist = [{"date": "2026-07-01", "diff": HUGE, "source": "拟合"},
                {"date": "2026-07-02", "diff": HUGE, "source": "拟合"}]
        s = EHS._summarize_history(hist)
        assert s["samples"] == 2          # 两条都是合法有效样本,不该被丢
        assert s["mae_5"] is None         # 但均值算不出来 → None,不是 inf、不是崩
        assert math.isfinite(s["max_abs_diff"])
        json.dumps(s, allow_nan=False)


class TestErrorHistoryRouteWithFiniteExtremes:
    """★ review 要求的真实 HTTP 回归:两条同号有限极值仍须 200。"""

    @classmethod
    def setup_class(cls):
        from fastapi.testclient import TestClient
        from web.auth import current_user_store, verify_session
        from web.main import app
        app.dependency_overrides[verify_session] = lambda: "test-user"
        app.dependency_overrides[current_user_store] = lambda: STORE
        cls.app, cls.verify_session, cls.current_user_store = app, verify_session, current_user_store
        cls.client = TestClient(app)

    @classmethod
    def teardown_class(cls):
        cls.app.dependency_overrides.pop(cls.verify_session, None)
        cls.app.dependency_overrides.pop(cls.current_user_store, None)

    def _hit(self, cache, funds=None):
        funds = funds or [{"code": "HELD", "name": "持仓 A", "shares": "100"}]
        with patch.object(STORE, "load_funds", return_value=funds), \
             patch("web.services.error_history_service.load_cache_readonly", return_value=cache):
            return self.client.get("/api/error-history")

    def test_two_finite_extremes_still_200(self):
        r = self._hit({"HELD": {
            "error_history": [
                {"date": "2026-07-01", "diff": HUGE, "source": "拟合"},
                {"date": "2026-07-02", "diff": HUGE, "source": "拟合"},
            ],
            "error_offset": 0.0,
        }})
        assert r.status_code == 200
        item = r.json()["items"][0]
        assert item["samples"] == 2
        assert item["mae_5"] is None and item["mae_20"] is None

    def test_portfolio_level_aggregate_still_200(self):
        """组合层 avg_mae_* 是第二处 fmean —— 多只基金各自极值时也不能崩。"""
        funds = [{"code": f"F{i}", "name": f"基金{i}", "shares": "100"} for i in range(3)]
        cache = {f"F{i}": {
            "error_history": [{"date": f"2026-07-{d:02d}", "diff": HUGE, "source": "拟合"}
                              for d in range(1, 4)],
            "error_offset": 0.0,
        } for i in range(3)}
        r = self._hit(cache, funds)
        assert r.status_code == 200
        agg = r.json()["aggregate"]
        assert agg["total_held"] == 3
        assert agg["avg_mae_5"] is None and agg["avg_mae_20"] is None

    def test_mixed_normal_and_extreme_funds_still_200(self):
        """正常基金与极值基金混在一起:正常那只的数值必须照常算出来。"""
        funds = [{"code": "OK", "name": "正常", "shares": "100"},
                 {"code": "EXT", "name": "极值", "shares": "100"}]
        cache = {
            "OK": {"error_history": [{"date": "2026-07-01", "diff": 0.2, "source": "拟合"},
                                     {"date": "2026-07-02", "diff": 0.4, "source": "拟合"}],
                   "error_offset": 0.05},
            "EXT": {"error_history": [{"date": "2026-07-01", "diff": HUGE, "source": "拟合"},
                                      {"date": "2026-07-02", "diff": HUGE, "source": "拟合"}],
                    "error_offset": 0.0},
        }
        r = self._hit(cache, funds)
        assert r.status_code == 200
        by_code = {i["code"]: i for i in r.json()["items"]}
        assert by_code["OK"]["mae_5"] == 0.3      # 正常基金不受牵连
        assert by_code["EXT"]["mae_5"] is None
        assert r.json()["aggregate"]["avg_mae_5"] == 0.3   # 聚合只纳入算得出的


class TestQuoteLivenessGateP2:
    """★ round-1 P2:报价活性闸**不得**因为改用 safe_finite 而被弱化。

    `core/data.py` 的行情文本解析会把 "nan" / "-inf" 解析成对应 float(`float("nan")`
    不抛),旧闸 `float(vol) > 0` 判它们为**死报价**;若改走 safe_finite,非有限会落进
    「不可解析 → 按活」的 grandfather 分支,把死报价翻成活的 —— v1.9.3 #5 引入这道闸
    正是为了挡死锚合成行。本类锁死旧语义。
    """

    def test_nan_and_neg_inf_volume_are_dead_quotes(self):
        assert C.quote_is_live({"volume": float("nan")}) is False
        assert C.quote_is_live({"volume": float("-inf")}) is False

    def test_zero_volume_still_dead(self):
        assert C.quote_is_live({"volume": 0}) is False
        assert C.quote_is_live({"volume": 0.0}) is False

    def test_positive_and_inf_volume_are_live(self):
        assert C.quote_is_live({"volume": 100}) is True
        assert C.quote_is_live({"volume": float("inf")}) is True   # 与旧行为一致

    def test_grandfather_paths_unchanged(self):
        assert C.quote_is_live({"volume": None}) is True
        assert C.quote_is_live({}) is True
        assert C.quote_is_live({"volume": "abc"}) is True
        assert C.quote_is_live("not a dict") is False

    def test_huge_int_volume_no_longer_raises(self):
        """本版唯一该变的地方:超大整数原先 OverflowError 逃逸,现在走 grandfather。"""
        assert C.quote_is_live({"volume": BIG}) is True

    def test_text_parse_really_produces_these_values(self):
        """前提本身钉住:行情文本 "nan"/"-inf" 确实会解析成非有限 float,不抛。"""
        assert math.isnan(float("nan"))
        assert float("-inf") == float("-inf")

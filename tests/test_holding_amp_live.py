"""017730 持仓幅度校准独立 canary 的 runtime / provenance 契约。

锁住契约:
1. 逐基金开关默认关闭；开启后仍须 20 条严格同日 forward 证据；
2. amp 独立挑战 fit，不要求 raw holding 先赢，失败即保持 fit；
3. pending / error_history 分开保存 raw 训练值与 amp 展示值，且不叠加 additive correction；
4. bias 例外是第二道默认关闭开关，kill-switch 对 carry 同样生效；
5. pending.model_shadow / record_model_shadow_errors 继续保存 raw 与纯前向 est_amp；
6. 018229/270023 的 raw holding 受控试用不受影响；
7. amplitude_calibrated_dated_diffs 与 record 侧 diff_amp 同算法(forward 前缀语义)。
"""
import time
from datetime import date, timedelta

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import evaluation, evidence_ledger, holding_basket, shadow
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS
from tests.valuation_fixtures import candidate_rows, fx_at_session, session_timestamp

FX = {"USDCNH": {"ts": session_timestamp("20260508"), "change_pct": 0.2}}


@pytest.fixture(autouse=True)
def _aligned_fx_source_clock():
    """FX 与历史指数日期对齐，不改变持仓报价新鲜度和 canary 门禁。"""
    with fx_at_session(FX, "20260508"):
        yield


PRICES = {"usIXIC": {"date": "20260508", "change_pct": -0.5}}
SLOT_KEY = "20260511"  # 20260508 周五 → US 腿会计日 = 下一中国工作日
_TS = time.time()


def _cache(code):
    return {code: {
        "strategy": {"algo_id": "INDEX", "anchor": "usIXIC", "desc": "全球跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"},
        "deviation": {"fit_mae": 0.2},
    }}


def _rows():
    return [
        {"code": f"00TICK{i}", "name": f"美股{i}", "position_pct": 8.0, "market": "US",
         "currency": "USD", "change_pct": 1.0, "quote_date": "20260508",
         "_quote_refreshed": True, "_quote_refresh_ts": _TS}
        for i in range(8)
    ]


def _seed_shrunk_evidence(cache, code, n=7, *, holding_scale=0.35, official_abs=2.0):
    """缩幅证据:holding est = official×scale(β 可学出 1/scale);incumbent 大误差。"""
    entry = cache[code]
    incumbent, holding = [], []
    for day in range(1, n + 1):
        date = f"2026-04-{day:02d}"
        sign = 1.0 if day % 2 else -1.0
        off = sign * official_abs
        h_est = off * holding_scale
        incumbent.append({
            "date": date, "est": off + sign * 2.9, "official": off,
            "diff": sign * 2.9,
        })
        holding.append({
            "date": date, "basket_nav_date": date.replace("-", ""),
            "est": round(h_est, 4), "official": off,
            "diff": round(h_est - off, 4),
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8,
        })
    entry["candidate_errors"] = {"fit": candidate_rows('fit', incumbent)}
    entry["model_shadow_errors"] = {holding_basket.MODEL_NAME: holding}
    entry["error_history"] = [
        {"date": r["date"], "est_raw": r["est"], "official": r["official"],
         "diff": r["diff"], "source": "拟合(海外)"}
        for r in incumbent
    ]
    return entry


def _seed_amp_canary_evidence(cache, code="017730", n=25, *, holding_scale=0.35):
    entry = cache[code]
    fingerprint = holding_basket.basket_fingerprint(_rows())
    fit, holding = [], []
    start = date(2026, 4, 1)
    for index in range(n):
        day = start + timedelta(days=index)
        day_str = day.isoformat()
        sign = 1.0 if index % 2 == 0 else -1.0
        official = sign * 2.0
        raw = official * holding_scale
        fit.append({
            "date": day_str,
            "est": official + sign * 2.9,
            "official": official,
            "diff": sign * 2.9,
            "formula_version": _CANDIDATE_FORMULA_VERSIONS["fit"],
        })
        holding.append({
            "date": day_str,
            "basket_nav_date": day.strftime("%Y%m%d"),
            "est": raw,
            "official": official,
            "diff": raw - official,
            "formula_version": holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": 0.8,
            "fresh_quote_coverage_ratio": 0.8,
            "basket_fingerprint": fingerprint,
        })
    entry["candidate_errors"] = {"fit": candidate_rows('fit', fit)}
    entry["model_shadow_errors"] = {holding_basket.MODEL_NAME: holding}
    entry["error_history"] = [
        {
            "date": row["date"],
            "est_raw": row["est"],
            "official": row["official"],
            "diff": row["diff"],
            "source": "拟合(海外)",
        }
        for row in fit
    ]
    return entry


def _run(eng, cache, code):
    from unittest.mock import patch
    with patch.object(eng, "_anchor_traded_today", return_value=True):
        return eng.estimate_one(
            code, "多腿全球基金", cache, prices=PRICES, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            has_position=True, fx_rates=FX,
        )


def _amp_carry(today_ymd, *, fingerprint="old-basket", exception_used=True):
    return {
        "date": today_ymd,
        "est_rate": 0.45,
        "est_rate_raw": 0.2,
        "error_offset": 0.0,
        "est_source": "持仓穿透(海外)",
        "display_source": "持仓穿透·校准(海外)",
        "display_policy_version": "display_policy_v1",
        "fit_amp_beta": None,
        "fit_amp_mae": None,
        "fit_amp_n": 0,
        "est_time": None,
        "effective_date": "20260508",
        "band": 0.2,
        "band_src": "winner_errors_resid",
        "band_n": 20,
        "est_rate_low": 0.25,
        "est_rate_high": 0.65,
        "fx_pp": 0.0,
        "fx_pair": None,
        "confidence": "medium",
        "confidence_reason": "amp carry",
        "confidence_raw": "medium",
        "error_history_n": 25,
        "anomaly": False,
        "candidates": [],
        "formula_version": holding_basket.FORMULA_VERSION,
        "basket_fingerprint": fingerprint,
        "raw_candidate": holding_basket.MODEL_NAME,
        "raw_formula_version": holding_basket.FORMULA_VERSION,
        "raw_basket_fingerprint": fingerprint,
        "display_candidate": holding_basket.AMP_MODEL_NAME,
        "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
        "display_beta": 2.25,
        "display_bias_exception_used": exception_used,
    }


class TestAmpCalibratedSelection:
    def test_017730_canary_is_default_off_even_with_strong_evidence(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"017730": _rows()}
        cache = _cache("017730")
        _seed_shrunk_evidence(cache, "017730")

        vr = _run(eng, cache, "017730")

        assert vr.est_source == "拟合(海外)"
        assert all(c.method != holding_basket.MODEL_NAME for c in vr.candidates)
        assert vr.fit_amp_beta is None

    def test_per_fund_and_bias_exception_flags_are_default_closed(self, monkeypatch):
        for key in (
            "FC_HOLDING_AMP",
            "FC_HOLDING_AMP_017730",
            "FC_HOLDING_AMP_017730_BIAS_EXCEPTION",
        ):
            monkeypatch.delenv(key, raising=False)

        assert shadow.holding_amp_canary_enabled("017730") is False
        assert shadow.holding_amp_canary_enabled("999999") is False
        assert shadow.holding_amp_bias_exception_enabled("017730") is False

        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")
        assert shadow.holding_amp_canary_enabled("017730") is True
        assert shadow.holding_amp_bias_exception_enabled("017730") is False
        monkeypatch.setenv("FC_HOLDING_AMP_017730_BIAS_EXCEPTION", "1")
        assert shadow.holding_amp_bias_exception_enabled("017730") is True
        monkeypatch.setenv("FC_HOLDING_AMP", "0")
        assert shadow.holding_amp_canary_enabled("017730") is False

    def test_enabled_canary_selects_amp_and_persists_raw_display_provenance(
        self, monkeypatch,
    ):
        from unittest.mock import patch

        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")
        monkeypatch.delenv("FC_HOLDING_AMP_017730_BIAS_EXCEPTION", raising=False)
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"017730": _rows()}
        cache = _cache("017730")
        cache["017730"]["actual"]["date"] = "2026-05-07"
        entry = _seed_amp_canary_evidence(cache)

        with patch.object(
            eng,
            "_replay_capture_phase",
            return_value=evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        ):
            vr = _run(eng, cache, "017730")

        raw = holding_basket.build_holding_top10_candidate(_rows(), fx_rates=FX)["rate"]
        beta = 1 / 0.35
        assert vr.est_source == "持仓穿透·校准(海外)"
        assert vr.est_rate_raw == pytest.approx(raw, abs=1e-4)
        assert vr.est_rate == pytest.approx(raw * beta, abs=1e-4)
        assert vr.error_offset == 0.0
        assert any(
            candidate.method == holding_basket.MODEL_NAME and candidate.selected
            for candidate in vr.candidates
        )

        slot = entry["pending_estimates"][vr.effective_date]
        assert slot["rate"] == pytest.approx(raw, abs=1e-4)
        assert slot["source"] == "持仓穿透(海外)"
        assert slot["display_rate"] == pytest.approx(raw * beta, abs=1e-4)
        assert slot["display_source"] == "持仓穿透·校准(海外)"
        assert slot["raw_candidate"] == holding_basket.MODEL_NAME
        assert slot["raw_formula_version"] == holding_basket.FORMULA_VERSION
        assert slot["display_candidate"] == holding_basket.AMP_MODEL_NAME
        assert slot["display_formula_version"] == holding_basket.AMP_FORMULA_VERSION
        assert slot["display_beta"] == pytest.approx(beta, abs=1e-6)
        assert slot["display_bias_exception_used"] is False
        terminal = slot["terminal_selection"]
        assert terminal["candidate"] == holding_basket.MODEL_NAME
        assert terminal["display_candidate"] == holding_basket.AMP_MODEL_NAME
        assert terminal["display_formula_version"] == holding_basket.AMP_FORMULA_VERSION
        snapshot = eng._build_intraday_pnl_snapshot(
            entry,
            {
                "effective_date": vr.effective_date,
                "est_rate": vr.est_rate,
                "est_nav": str(vr.est_nav),
                "est_source": vr.est_source,
                "est_time": vr.est_time,
                "daily_est_pnl": "0",
            },
            "20260511",
        )
        assert snapshot["display_formula_version"] == holding_basket.AMP_FORMULA_VERSION
        assert snapshot["display_beta"] == pytest.approx(beta, abs=1e-6)

        assert evaluation.record_error_history(
            entry, vr.effective_date, 2.0, "任意",
        ) is True
        paired = entry["error_history"][-1]
        assert paired["source"] == "持仓穿透(海外)"
        assert paired["display_source"] == "持仓穿透·校准(海外)"
        assert paired["est_raw"] == pytest.approx(raw, abs=1e-4)
        assert paired["est_display"] == pytest.approx(raw * beta, abs=1e-4)
        assert paired["raw_candidate"] == holding_basket.MODEL_NAME
        assert paired["display_candidate"] == holding_basket.AMP_MODEL_NAME
        assert paired["display_formula_version"] == holding_basket.AMP_FORMULA_VERSION
        assert paired["terminal_display_candidate"] == holding_basket.AMP_MODEL_NAME

    def test_enabled_canary_with_19_forward_samples_falls_back_to_fit(self, monkeypatch):
        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"017730": _rows()}
        cache = _cache("017730")
        _seed_amp_canary_evidence(cache, n=24)

        vr = _run(eng, cache, "017730")

        assert vr.est_source == "拟合(海外)"
        diag = cache["017730"]["model_shadow_diag"][holding_basket.MODEL_NAME]
        assert diag["amp_canary"]["reason"] == "insufficient_forward_samples"
        assert diag["amp_canary"]["sample_n"] == 19

    def test_enabled_canary_with_stale_current_quotes_falls_back_to_fit(self, monkeypatch):
        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")
        rows = _rows()
        for row in rows:
            row["_quote_refreshed"] = False
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"017730": rows}
        cache = _cache("017730")
        _seed_amp_canary_evidence(cache)

        vr = _run(eng, cache, "017730")

        assert vr.est_source == "拟合(海外)"

    def test_env_off_keeps_017730_on_fit(self, monkeypatch):
        monkeypatch.setenv("FC_HOLDING_AMP", "0")
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"017730": _rows()}
        cache = _cache("017730")
        _seed_shrunk_evidence(cache, "017730")
        vr = _run(eng, cache, "017730")
        assert vr.est_source == "拟合(海外)"

    def test_bias_exception_kill_switch_rejects_exception_carry(
        self, monkeypatch,
    ):
        from unittest.mock import patch
        from core.engine.monitor import today_bjt

        eng = LiveMonitorEngine()
        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")
        monkeypatch.delenv("FC_HOLDING_AMP_017730_BIAS_EXCEPTION", raising=False)
        cache = _cache("017730")
        entry = cache["017730"]
        entry["model_shadow_diag"] = {
            holding_basket.MODEL_NAME: {"basket_fingerprint": "old-basket"},
        }
        entry["intraday_carry"] = _amp_carry(today_bjt().strftime("%Y%m%d"))

        with patch.object(eng, "_anchor_traded_today", return_value=True), \
             patch.object(eng, "_detect_overseas", return_value=True), \
             patch.object(eng, "_us_has_today_quote", return_value=True), \
             patch.object(eng, "_us_in_session", return_value=False), \
             patch.object(eng, "_is_overnight_carry_window", return_value=True):
            vr = eng.estimate_one(
                "017730", "多腿全球基金", cache, prices=PRICES, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
                has_position=True, fx_rates=FX,
            )

        assert vr.est_source == "拟合(海外)"
        assert vr.est_rate != pytest.approx(0.45)
        assert "intraday_carry" not in entry

    def test_valid_exception_carry_replays_only_while_both_flags_remain_on(
        self, monkeypatch,
    ):
        from unittest.mock import patch
        from core.engine.monitor import today_bjt

        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730_BIAS_EXCEPTION", "1")
        eng = LiveMonitorEngine()
        cache = _cache("017730")
        entry = cache["017730"]
        entry["model_shadow_diag"] = {
            holding_basket.MODEL_NAME: {"basket_fingerprint": "old-basket"},
        }
        entry["intraday_carry"] = _amp_carry(today_bjt().strftime("%Y%m%d"))

        with patch.object(eng, "_anchor_traded_today", return_value=True), \
             patch.object(eng, "_detect_overseas", return_value=True), \
             patch.object(eng, "_us_has_today_quote", return_value=True), \
             patch.object(eng, "_us_in_session", return_value=False), \
             patch.object(eng, "_is_overnight_carry_window", return_value=True):
            vr = eng.estimate_one(
                "017730", "多腿全球基金", cache, prices=PRICES, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
                has_position=True, fx_rates=FX,
            )

        assert vr.est_source == "持仓穿透·校准(海外)"
        assert vr.est_rate == pytest.approx(0.45)
        assert entry["intraday_carry"]["display_bias_exception_used"] is True

    @pytest.mark.parametrize("canary_enabled", [False, True])
    def test_mixed_fit_raw_amp_display_carry_is_removed_not_replayed(
        self, monkeypatch, canary_enabled,
    ):
        from unittest.mock import patch
        from core.engine.monitor import today_bjt

        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1" if canary_enabled else "0")
        eng = LiveMonitorEngine()
        cache = _cache("017730")
        entry = cache["017730"]
        entry["model_shadow_diag"] = {
            holding_basket.MODEL_NAME: {"basket_fingerprint": "old-basket"},
        }
        carry = _amp_carry(today_bjt().strftime("%Y%m%d"), exception_used=False)
        carry["est_source"] = "拟合(海外)"
        entry["intraday_carry"] = carry
        if not canary_enabled:
            eng._drop_holding_runtime_state(entry)
            assert "intraday_carry" in entry

        with patch.object(eng, "_anchor_traded_today", return_value=True), \
             patch.object(eng, "_detect_overseas", return_value=True), \
             patch.object(eng, "_us_has_today_quote", return_value=True), \
             patch.object(eng, "_us_in_session", return_value=False), \
             patch.object(eng, "_is_overnight_carry_window", return_value=True):
            vr = eng.estimate_one(
                "017730", "多腿全球基金", cache, prices=PRICES, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
                has_position=True, fx_rates=FX,
            )

        assert vr.est_rate != pytest.approx(0.45)
        assert "intraday_carry" not in entry

    def test_pending_pairs_raw_shadow_and_appends_forward_amp_evidence(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"017730": _rows()}
        cache = _cache("017730")
        cache["017730"]["actual"]["date"] = "2026-05-07"
        _seed_shrunk_evidence(cache, "017730")

        vr = _run(eng, cache, "017730")

        raw = holding_basket.build_holding_top10_candidate(_rows(), fx_rates=FX)["rate"]
        slot = cache["017730"]["pending_estimates"][vr.effective_date]
        shadow = slot["model_shadow"][holding_basket.MODEL_NAME]
        assert slot["source"] == "拟合(海外)"
        assert shadow["rate"] == pytest.approx(raw, abs=1e-4)
        assert evaluation.record_error_history(
            cache["017730"], vr.effective_date, 2.0, "任意",
        ) is True
        paired = cache["017730"]["model_shadow_errors"][holding_basket.MODEL_NAME][-1]
        assert paired["est"] == pytest.approx(raw, abs=1e-4)
        assert paired["amp_beta"] == pytest.approx(1 / 0.35, abs=1e-3)
        assert paired["est_amp"] == pytest.approx(raw * (1 / 0.35), abs=1e-3)

    def test_amp_provenance_is_not_recorded_without_a_display_stamp(self):
        entry = {
            "pending_estimates": {
                "20260508": {
                    "rate": 0.2,
                    "source": "持仓穿透(海外)",
                    "display_source": "持仓穿透·校准(海外)",
                    "display_status": "market_closed_removed",
                    "raw_candidate": holding_basket.MODEL_NAME,
                    "raw_formula_version": holding_basket.FORMULA_VERSION,
                    "raw_basket_fingerprint": "basket-v1",
                    "display_candidate": holding_basket.AMP_MODEL_NAME,
                    "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
                    "display_beta": 2.25,
                    "display_bias_exception_used": True,
                    "terminal_selection": {
                        "candidate": holding_basket.MODEL_NAME,
                        "target_nav_date": "20260508",
                        "source": "持仓穿透(海外)",
                        "display_source": "持仓穿透·校准(海外)",
                        "capture_phase": evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
                        "formula_version": holding_basket.FORMULA_VERSION,
                        "display_candidate": holding_basket.AMP_MODEL_NAME,
                        "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
                        "display_beta": 2.25,
                    },
                },
            },
        }

        assert evaluation.record_error_history(
            entry, "20260508", 0.1, "任意",
        ) is True

        paired = entry["error_history"][-1]
        assert "est_display" not in paired
        assert "raw_candidate" not in paired
        assert "display_candidate" not in paired
        assert paired["terminal_candidate"] == holding_basket.MODEL_NAME
        assert "terminal_display_candidate" not in paired

    def test_amp_provenance_is_not_recorded_on_a_fit_raw_slot(self):
        entry = {
            "pending_estimates": {
                "20260508": {
                    "rate": 0.2,
                    "source": "拟合(海外)",
                    "display_rate": 0.45,
                    "display_source": "持仓穿透·校准(海外)",
                    "display_status": "recorded",
                    "raw_candidate": holding_basket.MODEL_NAME,
                    "raw_formula_version": holding_basket.FORMULA_VERSION,
                    "raw_basket_fingerprint": "basket-v1",
                    "display_candidate": holding_basket.AMP_MODEL_NAME,
                    "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
                    "display_beta": 2.25,
                    "display_bias_exception_used": True,
                    "terminal_selection": {
                        "candidate": holding_basket.MODEL_NAME,
                        "target_nav_date": "20260508",
                        "source": "持仓穿透(海外)",
                        "display_source": "持仓穿透·校准(海外)",
                        "capture_phase": evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
                        "formula_version": holding_basket.FORMULA_VERSION,
                        "display_candidate": holding_basket.AMP_MODEL_NAME,
                        "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
                        "display_beta": 2.25,
                    },
                },
            },
        }

        assert evaluation.record_error_history(
            entry, "20260508", 0.1, "任意",
        ) is True

        paired = entry["error_history"][-1]
        assert paired["source"] == "拟合(海外)"
        assert "raw_candidate" not in paired
        assert "display_candidate" not in paired
        assert "terminal_candidate" not in paired
        assert "terminal_display_candidate" not in paired

    def test_terminal_provenance_rejects_non_holding_terminal_source(self):
        entry = {
            "pending_estimates": {
                "20260508": {
                    "rate": 0.2,
                    "source": "持仓穿透(海外)",
                    "display_rate": 0.45,
                    "display_source": "持仓穿透·校准(海外)",
                    "display_status": "recorded",
                    "terminal_selection": {
                        "candidate": holding_basket.MODEL_NAME,
                        "target_nav_date": "20260508",
                        "source": "拟合(海外)",
                        "display_source": "持仓穿透·校准(海外)",
                        "capture_phase": evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
                        "formula_version": holding_basket.FORMULA_VERSION,
                        "display_candidate": holding_basket.AMP_MODEL_NAME,
                        "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
                        "display_beta": 2.25,
                    },
                },
            },
        }

        assert evaluation.record_error_history(
            entry, "20260508", 0.1, "任意",
        ) is True

        paired = entry["error_history"][-1]
        assert paired["source"] == "持仓穿透(海外)"
        assert "terminal_candidate" not in paired
        assert "terminal_display_candidate" not in paired

    def test_terminal_provenance_rejects_wrong_target_date(self):
        entry = {
            "pending_estimates": {
                "20260508": {
                    "rate": 0.2,
                    "source": "持仓穿透(海外)",
                    "terminal_selection": {
                        "candidate": holding_basket.MODEL_NAME,
                        "target_nav_date": "20260509",
                        "source": "持仓穿透(海外)",
                        "capture_phase": evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
                        "formula_version": holding_basket.FORMULA_VERSION,
                    },
                },
            },
        }

        assert evaluation.record_error_history(
            entry, "20260508", 0.1, "任意",
        ) is True

        paired = entry["error_history"][-1]
        assert "terminal_candidate" not in paired

    @pytest.mark.parametrize(
        ("slot_display_source", "terminal_display_source"),
        [
            ("拟合·校准(海外)", "持仓穿透·校准(海外)"),
            ("持仓穿透·校准(海外)", "拟合·校准(海外)"),
        ],
    )
    def test_terminal_display_provenance_requires_calibrated_holding_sources(
        self, slot_display_source, terminal_display_source,
    ):
        entry = {
            "pending_estimates": {
                "20260508": {
                    "rate": 0.2,
                    "source": "持仓穿透(海外)",
                    "display_rate": 0.45,
                    "display_source": slot_display_source,
                    "display_status": "recorded",
                    "terminal_selection": {
                        "candidate": holding_basket.MODEL_NAME,
                        "target_nav_date": "20260508",
                        "source": "持仓穿透(海外)",
                        "display_source": terminal_display_source,
                        "capture_phase": evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
                        "formula_version": holding_basket.FORMULA_VERSION,
                        "display_candidate": holding_basket.AMP_MODEL_NAME,
                        "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
                        "display_beta": 2.25,
                    },
                },
            },
        }

        assert evaluation.record_error_history(
            entry, "20260508", 0.1, "任意",
        ) is True

        paired = entry["error_history"][-1]
        assert paired["terminal_candidate"] == holding_basket.MODEL_NAME
        assert "terminal_display_candidate" not in paired

    def test_terminal_slot_rejects_non_holding_source(self):
        entry = {
            "model_shadow_diag": {
                holding_basket.MODEL_NAME: {"basket_fingerprint": "basket-v1"},
            },
        }
        slot = {
            "source": "拟合(海外)",
            "terminal_selection": {
                "candidate": holding_basket.MODEL_NAME,
                "target_nav_date": "20260508",
                "source": "拟合(海外)",
                "capture_phase": evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
                "formula_version": holding_basket.FORMULA_VERSION,
                "basket_fingerprint": "basket-v1",
            },
        }

        assert LiveMonitorEngine._terminal_holding_slot_allowed(
            entry, "018229", "20260508", slot,
        ) is False

    def test_non_whitelisted_fund_stays_raw(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache("018229")
        _seed_shrunk_evidence(cache, "018229", n=6)
        vr = _run(eng, cache, "018229")
        raw = holding_basket.build_holding_top10_candidate(_rows(), fx_rates=FX)["rate"]
        assert vr.est_source == "持仓穿透(海外)", "018229 未做反推,不在校准白名单"
        assert vr.est_rate_raw == pytest.approx(raw)

    def test_unlearnable_beta_still_keeps_017730_on_fit(self):
        """official 全零时 amp 无样本，live 仍保持 fit。"""
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"017730": _rows()}
        cache = _cache("017730")
        entry = _seed_shrunk_evidence(cache, "017730")
        for row in entry["model_shadow_errors"][holding_basket.MODEL_NAME]:
            sign = 1.0 if row["est"] >= 0 else -1.0
            row["official"] = 0.0
            row["est"] = sign * 0.1
            row["diff"] = row["est"]
        for row, h in zip(entry["candidate_errors"]["fit"],
                          entry["model_shadow_errors"][holding_basket.MODEL_NAME]):
            row["official"] = 0.0
            row["est"] = row["diff"]
        for row in entry["error_history"]:
            row["official"] = 0.0
        vr = _run(eng, cache, "017730")
        assert vr.est_source == "拟合(海外)"


class TestForwardDiffsFunction:
    def test_matches_record_side_diff_amp(self):
        """与 record 侧 diff_amp 同算法:同数据下逐条数值一致。"""
        officials = [1.0, -2.0, 3.0, -1.5, 2.5, -0.8, 1.2]
        errs = [
            {"date": f"2026-07-{d:02d}", "est": o * 0.35, "official": o,
             "diff": o * 0.35 - o, "formula_version": holding_basket.FORMULA_VERSION}
            for d, o in enumerate(officials, start=1)
        ]
        out = evaluation.amplitude_calibrated_dated_diffs(errs)
        assert len(out) == 2, "前 5 条冷启动缺席"
        for (sample_date, diff), e in zip(out, errs[5:]):
            beta = evaluation.rolling_amplitude_beta(errs[:errs.index(e)])
            assert sample_date == e["date"]
            assert diff == pytest.approx(round(e["est"] * beta - e["official"], 4))

    def test_dirty_rows_skipped(self):
        errs = [{"date": "2026-07-01", "est": "x", "official": 1.0}] * 8
        assert evaluation.amplitude_calibrated_dated_diffs(errs) == []
        assert evaluation.amplitude_calibrated_dated_diffs(None) == []

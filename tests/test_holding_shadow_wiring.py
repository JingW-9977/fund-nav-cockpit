'持仓穿透观测 + 早期主候选的 monitor 接线契约。'
import time

from unittest.mock import patch

import pytest

from core.engine import monitor as monitor_module
from core.engine.monitor import LiveMonitorEngine
from core.valuation import evaluation, holding_basket
from tests.valuation_fixtures import candidate_rows, fx_at_session, session_timestamp
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS

FX = {"USDCNH": {"ts": session_timestamp("20260508"), "change_pct": 0.2}}
PRICES = {"usIXIC": {"date": "20260508", "change_pct": -0.5}}
# 2026-05-08 是周五:US 腿会计日 = 下一中国工作日 20260511(周一),
# 与 usIXIC 真外盘锚的 pending key shift(_fit_effective_pair)同约定 → 天然对齐。
SLOT_KEY = "20260511"


@pytest.fixture(autouse=True)
def _aligned_fx_source_clock():
    """历史接线场景的 FX 与指数同日，持仓报价新鲜度仍使用原来的独立时钟。"""
    with fx_at_session(FX, "20260508"):
        yield


@pytest.fixture(autouse=True)
def _pin_next_day_mode(monkeypatch):
    """本文件锁 M3 **接线契约**,槽 key/会计日全按 us_next_day 语义搭建(SLOT_KEY=20260511)。

    v1.9.18 起 M3 白名单四只(014002/017730/018229/270023)真实配置均为 us_same_day,
    故显式钉住 next 保持夹具语义;same 模式下的接线对照由 test_nav_day_mode_wiring.py
    显式覆盖,两文件合起来两种模式都有契约。"""
    from core.valuation import nav_alignment
    monkeypatch.setattr(nav_alignment, "us_nav_day_mode",
                        lambda code: nav_alignment.NAV_DAY_MODE_US_NEXT)


def _build_holding_candidate(holdings, **kwargs):
    """按本文件固定的 next-day 接线契约直接构造篮子候选。"""
    kwargs.setdefault("us_nav_day_mode", holding_basket.nav_alignment.NAV_DAY_MODE_US_NEXT)
    return holding_basket.build_holding_top10_candidate(holdings, **kwargs)


_FRESH_QUOTE_TS = time.time()


def _cache(code="018229"):
    return {code: {
        "strategy": {"algo_id": "INDEX", "anchor": "usIXIC", "desc": "全球跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"},
        "deviation": {"fit_mae": 0.2},
    }}


def _rows(quote_date="20260508", n=8, *, fresh=True, refresh_ts=None):
    rows = [
        {"code": f"00TICK{i}", "name": f"美股{i}", "position_pct": 8.0, "market": "US",
         "currency": "USD", "change_pct": 1.0, "quote_date": quote_date}
        for i in range(n)
    ]
    if fresh:
        ts = _FRESH_QUOTE_TS if refresh_ts is None else refresh_ts
        for row in rows:
            row.update({"_quote_refreshed": True, "_quote_refresh_ts": ts})
    return rows


def _run(eng, cache, code="018229", *, anchor_traded=None, fx_rates=FX):
    def invoke():
        return eng.estimate_one(
            code, "多腿全球基金", cache, prices=PRICES, bond_avg={}, max_price_date="20260508", is_overseas_keys=set(),
            has_position=True, fx_rates=fx_rates,
        )
    if anchor_traded is None:
        return invoke()
    with patch.object(eng, "_anchor_traded_today", return_value=anchor_traded):
        return invoke()


def _seed_selection_evidence(cache, code="018229", n=6, *, base_abs=1.0,
                             holding_abs=0.1, formula_version=None, coverage=0.8):
    entry = cache[code]
    incumbent = []
    holding = []
    for day in range(1, n + 1):
        date = f"2026-04-{day:02d}"
        sign = 1.0 if day % 2 else -1.0
        incumbent.append({
            "date": date, "est": sign * base_abs, "official": 0.0,
            "diff": sign * base_abs,
        })
        holding.append({
            "date": date,
            "basket_nav_date": date.replace("-", ""),
            "est": sign * holding_abs,
            "official": 0.0,
            "diff": sign * holding_abs,
            "formula_version": formula_version or holding_basket.FORMULA_VERSION,
            "quote_coverage_ratio": coverage,
        })
    entry["candidate_errors"] = {"fit": candidate_rows('fit', incumbent)}
    entry["model_shadow_errors"] = {holding_basket.MODEL_NAME: holding}
    entry["error_history"] = [
        {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": row["date"], "est_raw": row["est"], "official": 0.0,
         "diff": row["diff"], "source": "拟合(海外)"}
        for row in incumbent
    ]
    return entry


class TestM3PendingContract:
    def test_eligible_snapshot_written_to_pending(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        vr = _run(eng, cache)
        assert vr.est_source == "拟合(海外)"
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        ms = slot["model_shadow"][holding_basket.MODEL_NAME]
        expected = _build_holding_candidate(_rows(), fx_rates=FX)
        assert expected["eligible"] and expected["basket_nav_date"] == SLOT_KEY
        assert ms["rate"] == pytest.approx(expected["rate"])
        assert ms["formula_version"] == holding_basket.FORMULA_VERSION
        assert ms["basket_nav_date"] == SLOT_KEY
        assert ms["quote_coverage_ratio"] == pytest.approx(1.0)
        # 只带配对消费面字段,不背 sleeves / missing 明细
        assert "sleeves" not in ms and "missing_quotes" not in ms and "diagnostics" not in ms
        assert "mixed_nowcast_rate" not in ms and "accounting_nav_dates" not in ms
        # 诊断面同步落 entry
        diag = cache["018229"]["model_shadow_diag"][holding_basket.MODEL_NAME]
        assert diag["eligible"] is True and diag["basket_nav_date"] == SLOT_KEY

    def test_mismatched_basket_nav_date_only_diag(self):
        # 人民币腿不需汇率，单独核对篮子会计日与槽不符时只写诊断。
        code = "990871"
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {code: [dict(row, market="CN", currency="CNY") for row in _rows()]}
        cache = _cache(code)
        _seed_selection_evidence(cache, code)
        assert _run(eng, cache, code).est_source == "拟合(海外)"
        assert "model_shadow" not in cache[code]["pending_estimates"][SLOT_KEY]
        diag = cache[code]["model_shadow_diag"][holding_basket.MODEL_NAME]
        assert diag["eligible"] is True and diag["basket_nav_date"] == "20260508"

    def test_mismatched_us_quote_date_only_diag(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows(quote_date="20260507")}
        cache = _cache()
        _seed_selection_evidence(cache)
        vr = _run(eng, cache)
        assert vr.est_source == "拟合(海外)"
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert "model_shadow" not in slot
        diag = cache["018229"]["model_shadow_diag"][holding_basket.MODEL_NAME]
        # 成分报价与本轮汇率并非同一美东日，无法得到合格的人民币篮子。
        assert diag["eligible"] is False and not diag["basket_nav_date"]
        assert "no_valid_quotes" in diag["diagnostics"]

    def test_mixed_dates_expose_nowcast_only_and_never_enter_pending(self):
        # US 05-08(next 模式→05-11) + CN 05-12 没有唯一官净日。允许诊断观察
        # partial nowcast，但严格 rate 仍为空，不能写 model_shadow / 参与主选择。
        rows = _rows(n=4) + [
            {
                "code": f"CN{i}", "name": f"A股{i}", "position_pct": 8.0,
                "market": "CN", "currency": "CNY", "change_pct": 1.0,
                "quote_date": "20260512", "_quote_refreshed": True,
                "_quote_refresh_ts": _FRESH_QUOTE_TS,
            }
            for i in range(4)
        ]
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        cache = _cache()
        _seed_selection_evidence(cache)

        vr = _run(eng, cache)

        assert vr.est_source == "拟合(海外)"
        assert "model_shadow" not in cache["018229"]["pending_estimates"][SLOT_KEY]
        diag = cache["018229"]["model_shadow_diag"][holding_basket.MODEL_NAME]
        assert diag["eligible"] is False
        assert diag["basket_nav_date"] == ""
        assert diag["mixed_nowcast_rate"] == pytest.approx(0.7046)
        assert diag["accounting_nav_dates"] == ["20260511", "20260512"]
        assert "mixed_nav_dates" in diag["diagnostics"]

    def test_low_coverage_only_diag(self):
        # ② 契约:coverage 0.5 < 0.6 → eligible=False → 不写 model_shadow,诊断带原因
        rows = _rows(n=1) + [{"code": "XX01", "name": "未知市场", "position_pct": 8.0,
                              "market": "XX", "change_pct": 1.0, "quote_date": "20260508"}]
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        cache = _cache()
        _seed_selection_evidence(cache)
        vr = _run(eng, cache)
        assert vr.est_source == "拟合(海外)"
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert "model_shadow" not in slot
        diag = cache["018229"]["model_shadow_diag"][holding_basket.MODEL_NAME]
        assert diag["eligible"] is False
        assert "coverage_below_threshold" in diag["diagnostics"]
        assert diag["missing"] == {"unknown_market": 1}

    def test_readonly_bypass_est_unchanged(self):
        # ③ 契约:旁路对主估值零影响 —— 有/无篮子两次跑,est 三元组完全一致
        eng_with, eng_without = LiveMonitorEngine(), LiveMonitorEngine()
        eng_with._cycle_holding_map = {"018229": _rows()}
        vr_with = _run(eng_with, _cache())
        vr_without = _run(eng_without, _cache())
        assert vr_with.est_rate == vr_without.est_rate
        assert vr_with.est_source == vr_without.est_source
        assert vr_with.est_rate_band == vr_without.est_rate_band

    def test_transient_failure_keeps_previous_snapshot(self):
        # 同槽已有合格快照,本轮篮子缺失(抓数失败)→ 槽重写仍保留既有 model_shadow,诊断不被清
        eng = LiveMonitorEngine()
        cache = _cache()
        eng._cycle_holding_map = {"018229": _rows()}
        _run(eng, cache)
        eng._cycle_holding_map = {}
        _run(eng, cache)
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert holding_basket.MODEL_NAME in slot["model_shadow"]
        assert holding_basket.MODEL_NAME in cache["018229"]["model_shadow_diag"]

    def test_pairing_lands_model_shadow_errors_only(self):
        # ③ 契约 e2e:official 配对后样本落 model_shadow_errors,不碰 shadow_errors / candidate_errors
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        _run(eng, cache)
        entry = cache["018229"]
        slot_rate = entry["pending_estimates"][SLOT_KEY]["model_shadow"][holding_basket.MODEL_NAME]["rate"]
        assert evaluation.record_error_history(entry, SLOT_KEY, -0.30, "任意") is True
        samples = entry["model_shadow_errors"][holding_basket.MODEL_NAME]
        assert samples[-1]["est"] == pytest.approx(slot_rate)
        assert samples[-1]["official"] == pytest.approx(-0.30)
        assert samples[-1]["quote_coverage_ratio"] == pytest.approx(1.0)
        assert samples[-1]["basket_nav_date"] == SLOT_KEY
        assert samples[-1]["basket_fingerprint"]
        assert holding_basket.MODEL_NAME not in (entry.get("shadow_errors") or {})
        assert set(entry.get("candidate_errors") or {}) <= {"gsz", "fit", "hybrid"}


class TestHoldingCandidateSelection:
    @pytest.mark.parametrize("code,n", [("018229", 6), ("270023", 7)])
    def test_current_forward_floor_can_select(self, code, n):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {code: _rows()}
        cache = _cache(code)
        _seed_selection_evidence(cache, code, n)

        vr = _run(eng, cache, code, anchor_traded=True)

        expected = _build_holding_candidate(
            _rows(),
            fx_rates=FX,
            us_nav_day_mode=monitor_module.nav_alignment.us_nav_day_mode(code),
        )
        assert vr.est_source == "持仓穿透(海外)"
        assert vr.est_rate_raw == pytest.approx(expected["rate"])
        assert vr.est_rate == pytest.approx(vr.est_rate_raw - vr.error_offset, abs=1e-4)
        assert vr.effective_date == expected["basket_nav_date"]
        assert vr.fx_adjustment_pp == 0.0 and vr.fx_pair is None
        assert vr.est_time is None
        assert vr.est_rate_band_source == "winner_errors_resid"
        assert vr.est_rate_band_n == n
        assert vr.confidence == "low"
        assert vr.confidence_reason.startswith(f"持仓穿透前向样本 {n}/8，提前试用")
        selected = [c for c in vr.candidates if c.selected]
        assert [c.method for c in selected] == [holding_basket.MODEL_NAME]
        assert next(c for c in vr.candidates if c.method == holding_basket.MODEL_NAME).rate == pytest.approx(
            expected["rate"]
        )

        slot = cache[code].get("pending_estimates", {}).get(expected["basket_nav_date"])
        if slot is not None:  # same-day 模式可能被 act_pair_date 防重复闸拦下，不新写同日槽。
            assert slot["rate"] == pytest.approx(expected["rate"])
            assert slot["source"] == "持仓穿透(海外)"
            assert holding_basket.MODEL_NAME not in slot["candidates"]
            assert slot["model_shadow"][holding_basket.MODEL_NAME]["basket_fingerprint"]

    def test_raw_holding_does_not_inherit_short_window_additive_bias(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache("018229")
        entry = _seed_selection_evidence(cache, "018229", 6)
        # 让 holding selector 自身学出明确的 +0.2 correction；严格同源 error_history
        # 尚无持仓样本，展示必须保持 raw，不能把早期选择窗口同时当修正授权。
        for row in entry["model_shadow_errors"][holding_basket.MODEL_NAME]:
            row["est"] = 0.2
            row["diff"] = 0.2

        vr = _run(eng, cache, "018229", anchor_traded=True)

        assert vr.est_source == "持仓穿透(海外)"
        assert vr.error_offset == 0.0
        assert vr.est_rate == pytest.approx(vr.est_rate_raw)

    def test_raw_holding_additive_bias_requires_mature_same_source_forward_gain(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache("018229")
        entry = _seed_selection_evidence(cache, "018229", 6)
        for row in entry["model_shadow_errors"][holding_basket.MODEL_NAME]:
            row["est"] = 0.2
            row["diff"] = 0.2
        entry["error_history"] = [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS),
                "date": f"2026-03-{day:02d}",
                "est_raw": 0.4,
                "official": 0.0,
                "diff": 0.4,
                "source": "持仓穿透(海外)",
            }
            for day in range(1, 31)
        ]

        vr = _run(eng, cache, "018229", anchor_traded=True)

        assert vr.est_source == "持仓穿透(海外)"
        assert vr.error_offset == pytest.approx(0.4)
        assert vr.est_rate == pytest.approx(vr.est_rate_raw - 0.4)

    def test_selected_pending_pairs_main_and_model_tables_once(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        entry = _seed_selection_evidence(cache, n=6)
        vr = _run(eng, cache, anchor_traded=True)
        assert vr.est_source == "持仓穿透(海外)"

        before_holding_n = len(entry["model_shadow_errors"][holding_basket.MODEL_NAME])
        assert evaluation.record_error_history(entry, SLOT_KEY, -0.30, "任意") is True

        assert entry["error_history"][-1]["source"] == "持仓穿透(海外)"
        assert set(entry["candidate_errors"]) == {"fit"}
        assert len(entry["model_shadow_errors"][holding_basket.MODEL_NAME]) == before_holding_n + 1
        assert entry["model_shadow_errors"][holding_basket.MODEL_NAME][-1]["basket_fingerprint"]

    def test_session_closed_holding_slot_is_not_downgraded_by_later_fit_cycle(self):
        eng = LiveMonitorEngine()
        cache = _cache()
        _seed_selection_evidence(cache, n=6)
        eng._cycle_holding_map = {"018229": _rows()}
        with patch.object(eng, "_is_overnight_carry_window", return_value=False), \
             patch.object(eng, "_us_has_today_quote", return_value=True), \
             patch.object(eng, "_us_in_session", return_value=False):
            first = _run(eng, cache, anchor_traded=True)
            assert first.est_source == "持仓穿透(海外)"
            slot = cache["018229"]["pending_estimates"][SLOT_KEY]
            terminal = dict(slot[monitor_module._HOLDING_TERMINAL_KEY])
            first_values = (
                slot["rate"], slot["source"], slot.get("display_rate"),
                slot.get("display_source"),
            )
            assert terminal["capture_phase"] == "session_closed"

            eng._cycle_holding_map = {}
            second = _run(eng, cache, anchor_traded=True)

        assert second.est_source == "拟合(海外)"
        preserved = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert (
            preserved["rate"], preserved["source"], preserved.get("display_rate"),
            preserved.get("display_source"),
        ) == first_values
        assert preserved[monitor_module._HOLDING_TERMINAL_KEY] == terminal

        entry = cache["018229"]
        assert evaluation.record_error_history(entry, SLOT_KEY, -0.30, "任意") is True
        paired = entry["error_history"][-1]
        assert paired["source"] == "持仓穿透(海外)"
        assert paired["terminal_candidate"] == holding_basket.MODEL_NAME
        assert paired["terminal_capture_phase"] == "session_closed"

    def test_017730_raw_holding_remains_observation_only(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"017730": _rows()}
        cache = _cache("017730")
        _seed_selection_evidence(cache, "017730", 14)

        vr = _run(eng, cache, "017730", anchor_traded=True)

        assert vr.est_source == "拟合(海外)"
        assert all(c.method != holding_basket.MODEL_NAME for c in vr.candidates)
        slot = cache["017730"]["pending_estimates"][SLOT_KEY]
        assert holding_basket.MODEL_NAME in slot["model_shadow"]
        assert monitor_module._HOLDING_TERMINAL_KEY not in slot

    def test_anchor_holiday_still_zeros_stale_holding_session(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        _seed_selection_evidence(cache, n=6)

        vr = _run(eng, cache, anchor_traded=False)

        assert vr.est_source == "持仓穿透(海外)"
        assert vr.est_rate == 0.0 and vr.est_rate_raw == 0.0
        assert vr.is_today_real is False and vr.market_closed_today == "美股"
        assert vr.est_rate_band is None

    @pytest.mark.parametrize("code,n", [("018229", 5), ("270023", 6)])
    def test_below_per_fund_floor_preserves_incumbent(self, code, n):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {code: _rows()}
        cache = _cache(code)
        _seed_selection_evidence(cache, code, n)

        vr = _run(eng, cache, code)

        assert vr.est_source == "拟合(海外)"
        assert all(c.method != holding_basket.MODEL_NAME or not c.selected for c in vr.candidates)

    def test_margin_below_point_one_preserves_incumbent(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        _seed_selection_evidence(cache, n=6, base_abs=0.2, holding_abs=0.11)

        vr = _run(eng, cache)

        assert vr.est_source == "拟合(海外)"

    def test_old_formula_history_is_not_selectable(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        _seed_selection_evidence(cache, n=6, formula_version="holding_top10_old")

        assert _run(eng, cache).est_source == "拟合(海外)"

    def test_fx_outside_main_candidate_clamp_uses_official_fallback(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        _seed_selection_evidence(cache, n=6)

        vr = _run(
            eng,
            cache,
            anchor_traded=True,
            fx_rates={"USDCNH": {"ts": session_timestamp("20260508"), "change_pct": 2.0}},
        )

        assert vr.est_source == "官方"
        assert vr.is_today_real is False

    def test_missing_fx_leg_above_coverage_floor_uses_official_fallback(self):
        rows = [
            {
                "code": f"CN{i}", "name": f"A股{i}", "position_pct": 10.0,
                "market": "CN", "currency": "CNY", "change_pct": 1.0,
                "quote_date": SLOT_KEY, "_quote_refreshed": True,
                "_quote_refresh_ts": _FRESH_QUOTE_TS,
            }
            for i in range(6)
        ] + [
            {
                "code": f"US{i}", "name": f"美股{i}", "position_pct": 10.0,
                "market": "US", "currency": "USD", "change_pct": 1.0,
                "quote_date": "20260508", "_quote_refreshed": True,
                "_quote_refresh_ts": _FRESH_QUOTE_TS,
            }
            for i in range(4)
        ]
        snap = _build_holding_candidate(rows, fx_rates={})
        assert snap["eligible"] is True
        assert snap["quote_coverage_ratio"] == pytest.approx(0.6)
        assert {row["reason"] for row in snap["missing_quotes"]} == {"missing_fx"}

        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        cache = _cache()
        _seed_selection_evidence(cache, n=6)

        vr = _run(eng, cache, anchor_traded=True, fx_rates={})

        assert vr.est_source == "官方"
        assert vr.is_today_real is False
        assert all(c.method != holding_basket.MODEL_NAME for c in vr.candidates)

    @pytest.mark.parametrize("mode", ["missing", "partial", "expired"])
    def test_nonfresh_live_basket_never_enters_main_or_new_evidence(self, mode):
        if mode == "missing":
            rows = _rows(fresh=False)
        elif mode == "partial":
            rows = _rows()
            for row in rows[4:]:
                row.pop("_quote_refreshed")
                row.pop("_quote_refresh_ts")
        else:
            rows = _rows(
                refresh_ts=time.time() - monitor_module._HOLDING_CANDIDATE_QUOTE_MAX_AGE - 1,
            )
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        cache = _cache()
        _seed_selection_evidence(cache, n=6)

        vr = _run(eng, cache)

        assert vr.est_source == "拟合(海外)"
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert "model_shadow" not in slot
        assert all(c.method != holding_basket.MODEL_NAME for c in vr.candidates)

    def test_candidate_switch_off_keeps_shadow_sampling(self, monkeypatch):
        monkeypatch.setenv("FC_HOLDING_CANDIDATE", "0")
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        _seed_selection_evidence(cache, n=6)
        cache["018229"]["intraday_pnl_snapshot"] = {
            "est_source": "持仓穿透(海外)", "basket_fingerprint": "old",
        }

        vr = _run(eng, cache)

        assert vr.est_source == "拟合(海外)"
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert holding_basket.MODEL_NAME in slot["model_shadow"]
        assert all(c.method != holding_basket.MODEL_NAME for c in vr.candidates)
        assert "intraday_pnl_snapshot" not in cache["018229"]

    def test_observation_only_code_never_enters_candidate_chain(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"014002": _rows()}
        cache = _cache("014002")
        _seed_selection_evidence(cache, "014002", 8)

        vr = _run(eng, cache, "014002")

        assert vr.est_source == "拟合(海外)"
        assert all(c.method != holding_basket.MODEL_NAME for c in vr.candidates)

    def test_basket_change_invalidates_only_holding_branch(self):
        entry = {
            "candidate_errors": {"fit": candidate_rows('fit', [{"date": "2026-07-01", "diff": 1.0}])},
            "model_shadow_errors": {holding_basket.MODEL_NAME: [{"date": "2026-07-01", "diff": 0.1}]},
            "model_shadow_diag": {holding_basket.MODEL_NAME: {"basket_fingerprint": "old"}},
            "pending_estimates": {"20260702": {
                "model_shadow": {holding_basket.MODEL_NAME: {"basket_fingerprint": "old"}},
            }},
            "intraday_carry": {"est_source": "持仓穿透(海外)"},
            "intraday_pnl_snapshot": {"est_source": "持仓穿透(海外)"},
        }
        snap = _build_holding_candidate(_rows(), fx_rates=FX)
        assert snap["basket_fingerprint"] != "old"

        LiveMonitorEngine._record_holding_shadow_diag(entry, snap)

        assert entry["candidate_errors"]["fit"]
        assert holding_basket.MODEL_NAME not in (entry.get("model_shadow_errors") or {})
        assert "model_shadow" not in entry["pending_estimates"]["20260702"]
        assert "intraday_carry" not in entry
        assert "intraday_pnl_snapshot" not in entry
        assert entry["model_shadow_diag"][holding_basket.MODEL_NAME]["basket_fingerprint"] == snap["basket_fingerprint"]

    def test_each_user_snapshot_is_checked_even_after_global_diag_already_changed(self):
        snap = _build_holding_candidate(_rows(), fx_rates=FX)
        current = snap["basket_fingerprint"]
        entry = {
            "model_shadow_diag": {
                holding_basket.MODEL_NAME: {"basket_fingerprint": current},
            },
            "intraday_pnl_snapshot": {
                "est_source": "持仓穿透(海外)", "basket_fingerprint": "another-users-old",
            },
        }

        LiveMonitorEngine._record_holding_shadow_diag(entry, snap)

        assert "intraday_pnl_snapshot" not in entry

    def test_snapshot_builder_binds_holding_output_to_current_basket(self):
        entry = {
            "model_shadow_diag": {
                holding_basket.MODEL_NAME: {"basket_fingerprint": "current"},
            },
        }
        snapshot = LiveMonitorEngine._build_intraday_pnl_snapshot(
            entry,
            {"est_rate": 1.2, "est_source": "持仓穿透(海外)", "daily_est_pnl": "3.4"},
            "20260715",
        )
        assert snapshot["basket_fingerprint"] == "current"
        assert snapshot["formula_version"] == holding_basket.FORMULA_VERSION

    def test_holding_carry_binds_formula_and_basket(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        _seed_selection_evidence(cache, n=6)
        with patch.object(eng, "_is_overnight_carry_window", return_value=False), \
             patch.object(eng, "_us_has_today_quote", return_value=True), \
             patch.object(eng, "_us_in_session", return_value=False):
            vr = _run(eng, cache, anchor_traded=True)

        assert vr.est_source == "持仓穿透(海外)"
        carry = cache["018229"]["intraday_carry"]
        assert carry["formula_version"] == holding_basket.FORMULA_VERSION
        assert carry["display_policy_version"] == monitor_module._DISPLAY_POLICY_VERSION
        assert carry["basket_fingerprint"] == cache["018229"]["model_shadow_diag"][
            holding_basket.MODEL_NAME
        ]["basket_fingerprint"]

    def test_same_basket_drops_holding_carry_from_old_formula(self):
        snap = _build_holding_candidate(_rows(), fx_rates=FX)
        entry = {
            "model_shadow_diag": {holding_basket.MODEL_NAME: {
                "basket_fingerprint": snap["basket_fingerprint"],
            }},
            "intraday_carry": {
                "est_source": "持仓穿透(海外)",
                "basket_fingerprint": snap["basket_fingerprint"],
                "formula_version": "holding_top10_old",
            },
        }

        LiveMonitorEngine._record_holding_shadow_diag(entry, snap)

        assert "intraday_carry" not in entry

    def test_empty_fingerprint_does_not_hide_later_basket_change(self):
        first_rows = _rows()
        first = _build_holding_candidate(first_rows, fx_rates=FX)
        entry = {
            "model_shadow_errors": {
                holding_basket.MODEL_NAME: [{"date": "2026-07-01", "diff": 0.1}],
            },
            "model_shadow_diag": {holding_basket.MODEL_NAME: {
                "basket_fingerprint": first["basket_fingerprint"],
            }},
        }
        invalid = _build_holding_candidate(
            [{"code": "BROKEN", "position_pct": 0}], fx_rates=FX,
        )
        assert invalid["basket_fingerprint"] == ""

        LiveMonitorEngine._record_holding_shadow_diag(entry, invalid)

        diag = entry["model_shadow_diag"][holding_basket.MODEL_NAME]
        assert diag["basket_fingerprint"] == ""
        assert diag["last_basket_fingerprint"] == first["basket_fingerprint"]
        assert holding_basket.MODEL_NAME in entry["model_shadow_errors"]

        changed_rows = [{**row, "position_pct": row["position_pct"] + 0.1} for row in first_rows]
        changed = _build_holding_candidate(changed_rows, fx_rates=FX)
        LiveMonitorEngine._record_holding_shadow_diag(entry, changed)

        assert holding_basket.MODEL_NAME not in (entry.get("model_shadow_errors") or {})


def _wait_futures(eng, timeout=5.0):
    from concurrent.futures import wait
    if eng._holding_futures:
        wait(list(eng._holding_futures.values()), timeout=timeout)


class _FakeFuture:
    """可控 done()/result() 的假 future(锁非阻塞收割契约用)。"""

    def __init__(self, done=False, stocks=None):
        self._done, self._stocks = done, stocks

    def done(self):
        return self._done

    def result(self):
        return {"stocks": self._stocks or []}


class TestM3FetchPlumbing:
    def test_submit_only_whitelist_and_collect(self):
        eng = LiveMonitorEngine()
        fund_list = [{"code": "018229"}, {"code": "160119"}]
        with patch.object(monitor_module.FETCHER, "get_fund_holdings_fresh", return_value={"stocks": _rows()}):
            eng._submit_holding_fetches(fund_list)
            assert set(eng._holding_futures) == {"018229"}
            _wait_futures(eng)
            assert eng._collect_holding_results() == {"018229": _rows()}
        assert eng._holding_futures == {}

    def test_kill_switch_disables(self, monkeypatch):
        monkeypatch.setenv("FC_MODEL_SHADOW", "0")
        eng = LiveMonitorEngine()
        eng._submit_holding_fetches([{"code": "018229"}])
        assert eng._holding_futures == {}

    def test_fetch_failure_sets_cooldown_and_skips(self):
        eng = LiveMonitorEngine()
        with patch.object(monitor_module.FETCHER, "get_fund_holdings_fresh", return_value={"stocks": []}):
            eng._submit_holding_fetches([{"code": "018229"}])
            _wait_futures(eng)
            assert eng._collect_holding_results() == {}
        assert eng._holding_fetch_fail_ts.get("018229")
        # 冷却期内不再提交;冷却期过(手动回拨两类戳)恢复提交
        eng._holding_last_submit.clear()
        eng._submit_holding_fetches([{"code": "018229"}])
        assert eng._holding_futures == {}
        eng._holding_fetch_fail_ts["018229"] = time.time() - monitor_module._HOLDING_FETCH_FAIL_COOLDOWN - 1
        with patch.object(monitor_module.FETCHER, "get_fund_holdings_fresh", return_value={"stocks": _rows()}):
            eng._submit_holding_fetches([{"code": "018229"}])
            assert set(eng._holding_futures) == {"018229"}

    def test_nonblocking_inflight_carries_last_good(self):
        # codex P2 契约:在途 future 不等待不消费;本轮沿用 last-good 行,下一轮 done 后消费
        eng = LiveMonitorEngine()
        eng._holding_rows = {"018229": _rows()}
        eng._holding_futures = {"018229": _FakeFuture(done=False)}
        out = eng._collect_holding_results()
        assert out == {"018229": _rows()}                 # 沿用 last-good,不阻塞
        assert "018229" in eng._holding_futures           # 在途保留给下一轮
        fresh = _rows(quote_date="20260509")
        eng._holding_futures["018229"] = _FakeFuture(done=True, stocks=fresh)
        assert eng._collect_holding_results() == {"018229": fresh}
        assert eng._holding_futures == {}

    def test_inflight_dedup_and_submit_throttle(self):
        eng = LiveMonitorEngine()
        eng._holding_futures = {"018229": _FakeFuture(done=False)}
        eng._submit_holding_fetches([{"code": "018229"}])
        assert isinstance(eng._holding_futures["018229"], _FakeFuture)  # 在途不叠加
        # 空在途但 60s 节流窗口内 → 也不提交
        eng._holding_futures = {}
        eng._holding_last_submit["018229"] = time.time()
        eng._submit_holding_fetches([{"code": "018229"}])
        assert eng._holding_futures == {}

    def test_holding_shadow_needs_fx(self):
        eng = LiveMonitorEngine()
        assert eng._holding_shadow_needs_fx() is False
        eng._cycle_holding_map = {"018229": _rows()}
        assert eng._holding_shadow_needs_fx() is True

    def test_holding_submits_use_dedicated_pool(self):
        # codex round-3 P2:诊断-only 篮子任务只投 _HOLDING_FETCH_POOL 专用小池,
        # 绝不占 GLOBAL_FETCH_POOL 共享工位(FC_FETCH_WORKERS=1 时主刷新才不被旁路排队)。
        eng = LiveMonitorEngine()
        with patch.object(monitor_module.GLOBAL_FETCH_POOL, "submit") as main_submit, \
             patch.object(monitor_module._HOLDING_FETCH_POOL, "submit",
                          return_value=_FakeFuture(done=True, stocks=_rows())) as hold_submit:
            eng._submit_holding_fetches([{"code": "018229"}])
        assert hold_submit.call_count == 1
        main_submit.assert_not_called()
        assert set(eng._holding_futures) == {"018229"}


class TestFreshQuoteRemerge:
    """codex P2:24h 持仓缓存冻结首见行情 → get_fund_holdings_fresh 按 15min TTL 重合并。"""

    def test_fresh_quotes_override_cached_and_copy(self):
        from core.data import DataFetcher
        f = DataFetcher()
        cached_rows = [{"code": "NVDA", "name": "英伟达", "position_pct": 9.0,
                        "market": "US", "currency": "USD", "change_pct": 1.0,
                        "quote_date": "20260701"}]
        fresh_info = {"NVDA": {"market": "US", "quote_code": "usNVDA", "currency": "USD",
                               "change_pct": -2.5, "price_today": 194.83,
                               "quote_date": "20260702", "quote_time": "1600"}}
        with patch.object(DataFetcher, "get_fund_holdings", return_value={"stocks": cached_rows, "report_date": "2026-06-30"}), \
             patch.object(DataFetcher, "get_holding_stock_quotes", return_value=fresh_info):
            out = f.get_fund_holdings_fresh("018229")
        row = out["stocks"][0]
        assert out["report_date"] == "2026-06-30"
        assert row["change_pct"] == -2.5 and row["quote_date"] == "20260702"
        assert row["_quote_refreshed"] is True
        assert row["_quote_refresh_ts"] <= time.time()
        # 拷贝语义:缓存对象(路由层并发读)不被改动
        assert cached_rows[0]["change_pct"] == 1.0 and cached_rows[0]["quote_date"] == "20260701"

    def test_quote_failure_drops_frozen_fields_from_monitor_copy(self):
        from core.data import DataFetcher
        f = DataFetcher()
        cached_rows = [{"code": "NVDA", "position_pct": 9.0, "market": "US",
                        "currency": "USD", "change_pct": 1.0, "quote_date": "20260701"}]
        with patch.object(DataFetcher, "get_fund_holdings", return_value={"stocks": cached_rows}), \
             patch.object(DataFetcher, "get_holding_stock_quotes", side_effect=RuntimeError("down")):
            out = f.get_fund_holdings_fresh("018229")
        assert "change_pct" not in out["stocks"][0]
        assert "quote_date" not in out["stocks"][0]
        assert "_quote_refreshed" not in out["stocks"][0]
        assert cached_rows[0]["change_pct"] == 1.0  # 24h 详情缓存对象不受影响

    def test_partial_refresh_never_mixes_frozen_leg_into_rate(self):
        from core.data import DataFetcher
        f = DataFetcher()
        cached_rows = [
            {"code": "NVDA", "position_pct": 6.0, "market": "US", "currency": "USD",
             "change_pct": 9.0, "quote_date": "20260701"},
            {"code": "MSFT", "position_pct": 4.0, "market": "US", "currency": "USD",
             "change_pct": 9.0, "quote_date": "20260701"},
        ]
        fresh_info = {
            "NVDA": {"market": "US", "currency": "USD", "change_pct": 1.0,
                     "quote_date": "20260702"},
        }
        with patch.object(DataFetcher, "get_fund_holdings", return_value={"stocks": cached_rows}), \
             patch.object(DataFetcher, "get_holding_stock_quotes", return_value=fresh_info):
            rows = f.get_fund_holdings_fresh("018229")["stocks"]

        with fx_at_session({"USDCNH": {"change_pct": 0.0}}, "20260702") as fresh_fx:
            snap = _build_holding_candidate(rows, fx_rates=fresh_fx)
        assert snap["rate"] == pytest.approx(0.06)  # 仅 6% 已刷新腿贡献，旧 4% 腿按 0
        assert snap["quote_coverage_ratio"] == pytest.approx(0.6)
        assert snap["fresh_quote_coverage_ratio"] == pytest.approx(0.6)
        assert "change_pct" not in rows[1]
        assert rows[1]["market"] == "US" and rows[1]["currency"] == "USD"
        assert holding_basket.basket_fingerprint(rows) == holding_basket.basket_fingerprint(cached_rows)


class TestHoldingPersistedOutputGate:
    def _entry(self):
        return {
            "model_shadow_diag": {
                holding_basket.MODEL_NAME: {"basket_fingerprint": "current"},
            },
            "intraday_pnl_snapshot": {
                "date": "20260511", "est_rate": 1.2, "est_source": "持仓穿透(海外)",
                "basket_fingerprint": "current",
                "formula_version": holding_basket.FORMULA_VERSION,
            },
            "actual": {"date": "2026-05-08"},
            "pending_estimates": {SLOT_KEY: {
                "rate": 1.2, "source": "持仓穿透(海外)",
                "model_shadow": {holding_basket.MODEL_NAME: {
                    "basket_fingerprint": "current",
                    "formula_version": holding_basket.FORMULA_VERSION,
                }},
            }},
        }

    def test_snapshot_requires_current_fingerprint_and_open_switch(self, monkeypatch):
        from web.services.daily_pnl_service import _usable_intraday_snapshot

        entry = self._entry()
        assert _usable_intraday_snapshot(entry, "018229") is entry["intraday_pnl_snapshot"]
        entry["model_shadow_diag"][holding_basket.MODEL_NAME]["basket_fingerprint"] = "new"
        assert _usable_intraday_snapshot(entry, "018229") is None
        entry["model_shadow_diag"][holding_basket.MODEL_NAME]["basket_fingerprint"] = "current"
        monkeypatch.setenv("FC_HOLDING_CANDIDATE", "0")
        assert _usable_intraday_snapshot(entry, "018229") is None

    @pytest.mark.parametrize("field", ["est_source", "display_source"])
    @pytest.mark.parametrize("dirty", [{"a": 1}, ["持仓穿透·校准(海外)"], 123])
    def test_non_str_source_identity_is_rejected(self, field, dirty):
        # Review R2 P1 同类扫描:shared gate 对 dict / list / 数值身份曾 `str()` 后按「非 holding」放行;
        # 身份不可证明 → fail-closed(web 快照投影与 monitor 回放共用这一道门)
        from web.services.daily_pnl_service import _usable_intraday_snapshot

        entry = self._entry()
        assert _usable_intraday_snapshot(entry, "018229") is entry["intraday_pnl_snapshot"]
        entry["intraday_pnl_snapshot"][field] = dirty
        assert _usable_intraday_snapshot(entry, "018229") is None

    def test_display_source_must_pair_with_raw_source(self):
        # Review R3 P1:持仓穿透 raw 配「corrupt」/「拟合·校准(海外)」这类交叉组合此前按「非 amp 的 holding」放行
        from core.valuation import shadow
        from web.services.daily_pnl_service import _usable_intraday_snapshot

        assert shadow.source_pair_ok("拟合(海外)", "拟合(海外)")
        assert shadow.source_pair_ok("拟合(海外)", "拟合·校准(海外)")
        assert shadow.source_pair_ok("持仓穿透(海外)", "持仓穿透·校准(海外)")
        for est, disp in (("拟合(海外)", "拟合·校准"), ("拟合(海外)", "持仓穿透·校准(海外)"),
                          ("持仓穿透(海外)", "拟合·校准(海外)"), ("拟合(海外)", "corrupt"),
                          ("实时(海外)", "实时"), ("", "拟合(海外)")):
            assert not shadow.source_pair_ok(est, disp), (est, disp)

        entry = self._entry()
        snapshot = entry["intraday_pnl_snapshot"]
        snapshot["display_source"] = "持仓穿透(海外)"
        assert _usable_intraday_snapshot(entry, "018229") is snapshot
        for disp in ("corrupt", "拟合·校准(海外)", "持仓穿透·校准"):
            snapshot["display_source"] = disp
            assert _usable_intraday_snapshot(entry, "018229") is None, disp
        # 缺 / 空展示标签仍按旧语义(老快照)
        snapshot["display_source"] = ""
        assert _usable_intraday_snapshot(entry, "018229") is snapshot
        snapshot.pop("display_source")
        assert _usable_intraday_snapshot(entry, "018229") is snapshot

    @pytest.mark.parametrize("switch_env", ["FC_HOLDING_CANDIDATE", "FC_MODEL_SHADOW"])
    def test_identical_unknown_source_pair_cannot_escape_holding_kill_switch(self, monkeypatch, switch_env):
        # Review R4 P1:holding 快照 / 槽带 holding 数值与 provenance,两个来源同时被污染成相同未知串时,
        # 此前过成对校验后按「非 holding」放行 → 开关关闭仍被 web 消费。未知标签 fail-closed。
        from core.valuation import shadow
        from web.services.daily_pnl_service import _usable_intraday_snapshot

        # 词表 = 裸值 × 可选「(海外)」(与 _SOURCE_TO_METHOD / srcShort 的裸键一致),故「持仓穿透·校准」本身合法;
        # 它配「持仓穿透(海外)」的后缀不齐由 source_pair_ok 拦(见上一用例)
        for label in ("corrupt", "拟合校准(海外)", "实时·校准(海外)", "持仓穿透·校准(海外)(海外)", " 拟合"):
            assert not shadow.known_source_label(label), label
        for label in ("实时", "实时(降级)(海外)", "混合(海外)", "拟合·校准(海外)", "持仓穿透·校准(海外)",
                      "官方", "均值", "实时拟合(海外)"):
            assert shadow.known_source_label(label), label

        entry = self._entry()
        snapshot = entry["intraday_pnl_snapshot"]
        snapshot["method"] = holding_basket.MODEL_NAME
        assert _usable_intraday_snapshot(entry, "018229") is snapshot
        monkeypatch.setenv(switch_env, "0")
        assert _usable_intraday_snapshot(entry, "018229") is None
        snapshot["est_source"] = snapshot["display_source"] = "corrupt"
        assert _usable_intraday_snapshot(entry, "018229") is None
        # 标签被改成已知的非 holding 值:method 仍说 holding → provenance 冲突,同样 fail-closed
        snapshot["est_source"] = snapshot["display_source"] = "拟合(海外)"
        assert _usable_intraday_snapshot(entry, "018229") is None
        monkeypatch.setenv(switch_env, "1")
        assert _usable_intraday_snapshot(entry, "018229") is None
        # 真 fit 快照(无 holding method)不受影响
        snapshot.pop("method")
        assert _usable_intraday_snapshot(entry, "018229") is snapshot

    def test_pending_slot_with_identical_unknown_sources_is_not_echoed(self, monkeypatch):
        # Review R4 P1(pending 槽侧):slot.source / display_source 同为未知串 → _slot_result 不再回显
        from web.services.daily_pnl_service import _overseas_next_confirm_estimate

        entry = self._entry()
        row = {"name": "多腿全球基金"}
        assert _overseas_next_confirm_estimate(
            entry, row, "20260512", code="018229", closed_session="20260508",
        ) == (1.2, "2026-05-11", "持仓穿透(海外)")
        slot = entry["pending_estimates"][SLOT_KEY]
        slot["source"] = slot["display_source"] = "corrupt"
        slot["display_rate"] = 1.2
        monkeypatch.setenv("FC_HOLDING_CANDIDATE", "0")
        assert _overseas_next_confirm_estimate(
            entry, row, "20260512", code="018229", closed_session="20260508",
        ) is None

    def test_snapshot_rejects_delisted_runtime_code(self):
        from web.services.daily_pnl_service import _usable_intraday_snapshot

        entry = self._entry()
        assert _usable_intraday_snapshot(entry, "017730") is None
        assert _usable_intraday_snapshot(entry, "018229") is entry["intraday_pnl_snapshot"]

    def test_amp_snapshot_uses_shared_per_fund_contract(self, monkeypatch):
        from web.services.daily_pnl_service import _usable_intraday_snapshot

        entry = self._entry()
        snapshot = entry["intraday_pnl_snapshot"]
        snapshot.update({
            "est_source": "持仓穿透·校准(海外)",
            "display_source": "持仓穿透·校准(海外)",
            "display_candidate": holding_basket.AMP_MODEL_NAME,
            "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
            "display_beta": 3.0,
            "display_bias_exception_used": False,
        })
        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.delenv("FC_HOLDING_AMP_017730", raising=False)
        monkeypatch.delenv("FC_HOLDING_AMP_017730_BIAS_EXCEPTION", raising=False)

        assert _usable_intraday_snapshot(entry, "017730") is None
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")
        assert _usable_intraday_snapshot(entry, "017730") is snapshot

        snapshot["display_bias_exception_used"] = True
        assert _usable_intraday_snapshot(entry, "017730") is None
        monkeypatch.setenv("FC_HOLDING_AMP_017730_BIAS_EXCEPTION", "1")
        assert _usable_intraday_snapshot(entry, "017730") is snapshot

        snapshot["display_formula_version"] = "old"
        assert _usable_intraday_snapshot(entry, "017730") is None

    def test_amp_display_cannot_ride_on_a_fit_raw_snapshot(self, monkeypatch):
        from web.services.daily_pnl_service import _usable_intraday_snapshot

        entry = self._entry()
        snapshot = entry["intraday_pnl_snapshot"]
        snapshot.update({
            "est_source": "拟合(海外)",
            "display_source": "持仓穿透·校准(海外)",
            "display_candidate": holding_basket.AMP_MODEL_NAME,
            "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
            "display_beta": 3.0,
        })
        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")

        assert _usable_intraday_snapshot(entry, "017730") is None

    def test_pending_amp_echo_is_accepted_only_with_full_contract(self, monkeypatch):
        from web.services.daily_pnl_service import _overseas_next_confirm_estimate

        entry = self._entry()
        entry["actual"]["date"] = "2026-05-07"
        slot = entry["pending_estimates"].pop(SLOT_KEY)
        slot.update({
            "display_rate": 3.6,
            "display_source": "持仓穿透·校准(海外)",
            "raw_candidate": holding_basket.MODEL_NAME,
            "raw_formula_version": holding_basket.FORMULA_VERSION,
            "raw_basket_fingerprint": "current",
            "display_candidate": holding_basket.AMP_MODEL_NAME,
            "display_formula_version": holding_basket.AMP_FORMULA_VERSION,
            "display_beta": 3.0,
            "display_bias_exception_used": False,
        })
        entry["pending_estimates"]["20260508"] = slot
        monkeypatch.setenv("FC_HOLDING_AMP", "1")
        monkeypatch.setenv("FC_HOLDING_AMP_017730", "1")

        assert _overseas_next_confirm_estimate(
            entry,
            {"name": "多腿全球基金"},
            "20260511",
            code="017730",
            closed_session="20260508",
        ) == (3.6, "2026-05-08", "持仓穿透·校准(海外)")

        slot.pop("display_beta")
        assert _overseas_next_confirm_estimate(
            entry,
            {"name": "多腿全球基金"},
            "20260511",
            code="017730",
            closed_session="20260508",
        ) is None

    def test_pending_holding_echo_obeys_runtime_switch(self, monkeypatch):
        from web.services.daily_pnl_service import _overseas_next_confirm_estimate

        entry = self._entry()
        row = {"name": "多腿全球基金"}
        assert _overseas_next_confirm_estimate(
            entry, row, "20260512", code="018229", closed_session="20260508",
        ) == (1.2, "2026-05-11", "持仓穿透(海外)")
        monkeypatch.setenv("FC_HOLDING_CANDIDATE", "0")
        assert _overseas_next_confirm_estimate(
            entry, row, "20260512", code="018229", closed_session="20260508",
        ) is None

    def test_kill_switch_clears_cached_rows_at_runtime(self, monkeypatch):
        # codex P3:运行时关停必须即时生效 —— 清在途 + last-good,视图归空,
        # 下游快照/诊断/FX 需求随之熄火,不需要重启进程。
        eng = LiveMonitorEngine()
        eng._holding_rows = {"018229": _rows()}
        eng._holding_futures = {"018229": _FakeFuture(done=False)}
        monkeypatch.setenv("FC_MODEL_SHADOW", "0")
        assert eng._collect_holding_results() == {}
        assert eng._holding_rows == {} and eng._holding_futures == {}
        eng._cycle_holding_map = {}
        assert eng._holding_shadow_needs_fx() is False


class TestKillSwitchStalePending:
    """codex round-3 P2:FC_MODEL_SHADOW=0 对**关停前已写入**的 pending 也即时生效 ——
    ① 槽重写不再携带既有 model_shadow(「瞬时失败保留」让位「关停即熄火」,键被洗掉);
    ② 配对入口(_record_error_history,三分支唯一汇聚点)剥掉 matched 槽的 model_shadow,
      存量样本不落 model_shadow_errors;主配对(error_history)不受影响。"""

    def _seed(self):
        eng = LiveMonitorEngine()
        cache = _cache()
        eng._cycle_holding_map = {"018229": _rows()}
        _run(eng, cache)
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert holding_basket.MODEL_NAME in slot["model_shadow"]  # 前置:开着时正常入槽
        return eng, cache

    def test_kill_switch_stops_prev_slot_carry(self, monkeypatch):
        eng, cache = self._seed()
        monkeypatch.setenv("FC_MODEL_SHADOW", "0")
        eng._cycle_holding_map = {}   # 关停后 _collect_holding_results 返空 → 快照空
        _run(eng, cache)
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert "model_shadow" not in slot   # 对照 test_transient_failure:开着时同场景会保留

    def test_kill_switch_gates_pairing_of_existing_pending(self, monkeypatch):
        # 主样本须有终值，才能单独验证关闭持仓影子不影响主配对。
        monkeypatch.setitem(PRICES["usIXIC"], "time", "1600")
        _eng, cache = self._seed()
        entry = cache["018229"]
        monkeypatch.setenv("FC_MODEL_SHADOW", "0")
        assert LiveMonitorEngine._record_error_history(entry, SLOT_KEY, -0.30, "任意") is True
        assert holding_basket.MODEL_NAME not in (entry.get("model_shadow_errors") or {})
        # 主配对不受影响:error_history 正常落、槽正常 pop
        assert entry["error_history"][-1]["official"] == pytest.approx(-0.30)
        assert SLOT_KEY not in (entry.get("pending_estimates") or {})

    def test_anchor_shadow_kill_switch_gates_pairing(self, monkeypatch):
        # 同类扫描(与 codex round-3 P2 同 pattern):FC_SHADOW_ANCHORS=0 时,存量
        # pending['shadow'] 配对同样拦截 —— 兑现 shadow_enabled「不再写 shadow_errors」。
        entry = {"pending_estimates": {SLOT_KEY: {
            "rate": 0.5, "nav_date": SLOT_KEY, "source": "拟合(海外)",
            "key_shifted": False, "shadow": {"usINX": 0.4},
        }}}
        monkeypatch.setenv("FC_SHADOW_ANCHORS", "0")
        assert LiveMonitorEngine._record_error_history(entry, SLOT_KEY, -0.30, "任意") is True
        assert "usINX" not in (entry.get("shadow_errors") or {})
        assert entry["error_history"][-1]["official"] == pytest.approx(-0.30)


class TestModelShadowMergeGolden:
    """2026-10:pending.model_shadow / model_shadow_diag 改为按 model 合并后,raw holding 的
    入槽、沿用、诊断与 web 回显逐字不变(其它影子模型在场与否都一样)。"""

    _OTHER = {"holding_top10_v2": {"rate": 9.9, "formula_version": "x"},
              "anchor_iopv": {"rate": 8.8, "formula_version": "y"}}

    def test_merge_helper_raw_only_matches_legacy_whole_key_semantics(self):
        merge = monitor_module._merge_model_shadow_out
        carry = monitor_module._MODEL_SHADOW_CARRY_MODELS
        raw = holding_basket.MODEL_NAME
        new, old = {"rate": 1.0}, {"rate": 0.5}
        assert merge(None, {raw: new}, carry_models=carry) == {raw: new}
        assert merge({raw: old}, {raw: new}, carry_models=carry) == {raw: new}
        assert merge({raw: old}, {}, carry_models=carry) == {raw: old}
        assert merge(None, {}, carry_models=carry) is None
        assert merge({}, {}, carry_models=carry) is None
        assert merge("junk", {}, carry_models=carry) is None

    def test_merge_helper_per_model_carry_sticky_and_kill(self):
        merge = monitor_module._merge_model_shadow_out
        raw = holding_basket.MODEL_NAME
        # raw 不合格且无上一槽 → 只有新 model
        assert merge(None, {"m2": {"rate": 1}}, carry_models={raw, "m2"}) == {"m2": {"rate": 1}}
        # 各自沿用、互不洗键
        prev = {raw: {"rate": 0.1}, "m2": {"rate": 0.2}}
        assert merge(prev, {raw: {"rate": 0.3}}, carry_models={raw, "m2"}) == {
            raw: {"rate": 0.3}, "m2": {"rate": 0.2},
        }
        # sticky:旧槽已有 → 新值不覆盖;旧槽没有 → 写入
        assert merge({"m3": {"rate": 1}}, {"m3": {"rate": 2}}, carry_models={"m3"},
                     sticky_models={"m3"}) == {"m3": {"rate": 1}}
        assert merge(None, {"m3": {"rate": 2}}, carry_models={"m3"},
                     sticky_models={"m3"}) == {"m3": {"rate": 2}}
        # 不在 carry 名单(开关关闭)的旧键随槽重写洗掉
        assert merge({"m2": {"rate": 0.2}}, {}, carry_models={raw}) is None

    def test_eligible_raw_slot_is_exactly_the_legacy_payload(self):
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": _rows()}
        cache = _cache()
        _run(eng, cache)
        expected = _build_holding_candidate(_rows(), fx_rates=FX)
        slot = cache["018229"]["pending_estimates"][SLOT_KEY]
        assert slot["model_shadow"] == {
            holding_basket.MODEL_NAME: {
                k: expected.get(k) for k in monitor_module._HOLDING_PENDING_FIELDS
            },
        }

    def test_ineligible_raw_carries_previous_slot_verbatim(self):
        eng = LiveMonitorEngine()
        cache = _cache()
        eng._cycle_holding_map = {"018229": _rows()}
        _run(eng, cache)
        before = dict(cache["018229"]["pending_estimates"][SLOT_KEY]["model_shadow"])
        eng._cycle_holding_map = {"018229": _rows(quote_date="20260507")}
        _run(eng, cache)
        assert cache["018229"]["pending_estimates"][SLOT_KEY]["model_shadow"] == before

    def test_raw_diag_subkey_unchanged_and_other_models_kept(self):
        plain, merged = _cache(), _cache()
        merged["018229"]["model_shadow_diag"] = {k: dict(v) for k, v in self._OTHER.items()}
        for cache in (plain, merged):
            eng = LiveMonitorEngine()
            eng._cycle_holding_map = {"018229": _rows()}
            _run(eng, cache)
        raw = holding_basket.MODEL_NAME
        plain_diag = plain["018229"]["model_shadow_diag"]
        merged_diag = merged["018229"]["model_shadow_diag"]
        assert set(plain_diag) == {raw}
        assert merged_diag[raw] == plain_diag[raw]
        for model, diag in self._OTHER.items():
            assert merged_diag[model] == diag

    def test_web_pending_echo_reads_raw_identically_with_other_models(self):
        from web.services.daily_pnl_service import _overseas_next_confirm_estimate

        entry = TestHoldingPersistedOutputGate()._entry()
        row = {"name": "多腿全球基金"}
        baseline = _overseas_next_confirm_estimate(
            entry, row, "20260512", code="018229", closed_session="20260508",
        )
        entry["pending_estimates"][SLOT_KEY]["model_shadow"].update(
            {k: dict(v) for k, v in self._OTHER.items()}
        )
        assert baseline == (1.2, "2026-05-11", "持仓穿透(海外)")
        assert _overseas_next_confirm_estimate(
            entry, row, "20260512", code="018229", closed_session="20260508",
        ) == baseline


class TestHoldingSessionFx:
    CODE = "990871"

    @pytest.fixture(autouse=True)
    def _runtime(self, monkeypatch):
        from datetime import datetime
        from types import SimpleNamespace

        from core.valuation import fx_quality

        monkeypatch.setattr(holding_basket, "RUNTIME_CANDIDATE_CODES", {self.CODE})
        monkeypatch.setitem(monitor_module._HOLDING_CANDIDATE_MIN_SAMPLES, self.CODE, 6)
        monkeypatch.setenv("FC_FX_FALLBACK", "1")
        monkeypatch.setattr(monitor_module, "_now_bjt", lambda: datetime(2026, 5, 9, 9, 35))
        self.clock = session_timestamp("20260508") + 11 * 3600 + 35 * 60
        monkeypatch.setattr(fx_quality, "time", SimpleNamespace(time=lambda: self.clock))
        monkeypatch.setitem(PRICES["usIXIC"], "time", "1600")
        monkeypatch.setitem(PRICES["usIXIC"], "change_pct", 1.0)

    def _estimate(self, rows):
        engine = LiveMonitorEngine()
        engine._cycle_holding_map = {self.CODE: rows}
        engine._cycle_holding_v2_map = {self.CODE: rows}
        engine._cycle_replay_observations = []
        cache = _cache(self.CODE)
        _seed_selection_evidence(cache, self.CODE)
        quote = {"USDCNH": {"ts": self.clock, "change_pct": -.1, "price": 7.0}}
        vr = _run(engine, cache, self.CODE, anchor_traded=True, fx_rates=quote)
        return vr, cache[self.CODE], {r["candidate"]: r for _, r in engine._cycle_replay_observations}

    @pytest.mark.parametrize("next_et_day", [False, True])
    def test_rollover_cannot_win_or_train_either_holding_shadow(self, next_et_day, monkeypatch):
        if next_et_day:
            from datetime import datetime

            self.clock = session_timestamp("20260509")
            monkeypatch.setattr(monitor_module, "_now_bjt", lambda: datetime(2026, 5, 9, 22, 0))
        for rows in (_rows(), _rows(n=2) + self._cny_rows()):
            vr, entry, evidence = self._estimate(rows)
            slot = entry["pending_estimates"][SLOT_KEY]
            assert vr.est_source == "拟合(海外)" and vr.est_rate_raw == 1.0
            assert slot["learning_block"] == "fx_neutral_reference"
            assert holding_basket.MODEL_NAME not in slot.get("model_shadow", {})
            assert holding_basket.V2_MODEL_NAME not in slot.get("model_shadow", {})
            if rows[-1]["market"] == "CN":
                obs = evidence[holding_basket.MODEL_NAME]
                assert not obs["eligible"] and not obs["pipeline_health"]["fx_ok"]
                assert "missing_fx" in obs["gate_reasons"]

    @staticmethod
    def _cny_rows():
        return [dict(r, market="CN", currency="CNY", quote_date=SLOT_KEY, code=f"CN{i}")
                for i, r in enumerate(_rows())]

    def test_independent_rmb_winner_pairs_without_learning_reference_fit(self):
        import json

        vr, entry, evidence = self._estimate(self._cny_rows())
        assert vr.est_source == "持仓穿透(海外)" and vr.est_rate_raw == .64
        assert not evidence["fit"]["eligible"] and evidence[holding_basket.MODEL_NAME]["eligible"]
        entry = json.loads(json.dumps(entry))
        before = list(entry["candidate_errors"]["fit"])
        act = {"date": "2026-05-11", "rate": 1.23, "nav": 1.52}
        assert LiveMonitorEngine.pair_official(entry, code=self.CODE, name="合成全球基金", act=act) == [SLOT_KEY]
        assert entry["error_history"][-1]["est_raw"] == .64
        assert entry["model_shadow_errors"][holding_basket.MODEL_NAME][-1]["est"] == .64
        assert entry["candidate_errors"]["fit"] == before

    def test_selection_and_replay_reject_reusing_snapshot_with_new_day_fx(self):
        with fx_at_session(FX, "20260508") as valid:
            snap = _build_holding_candidate(_rows(), fx_rates=valid)
            assert LiveMonitorEngine._selectable_holding_rate(self.CODE, snap, SLOT_KEY, valid) == .7693
        rollover = {"USDCNH": {"ts": self.clock, "change_pct": -.1}}
        assert LiveMonitorEngine._selectable_holding_rate(self.CODE, snap, SLOT_KEY, rollover) is None
        reasons = LiveMonitorEngine._holding_replay_gate_reasons(self.CODE, snap, SLOT_KEY, rollover)
        assert "usdcnh_session_mismatch" in reasons

    @pytest.mark.parametrize("close_stamp", ["1600", "1559", None], ids=["confirmed", "pre-close", "no-time"])
    def test_holding_close_fx_recovery_requires_final_component_quotes(self, monkeypatch, close_stamp):
        """收盘后只给终值成分回补同场汇率，次日新昨收不能重算或让盘中影子混入训练。"""
        import json
        from datetime import datetime

        from core.timeutil import BJT, clock_override
        from core.valuation import nav_alignment

        monkeypatch.setattr(nav_alignment, "us_nav_day_mode", lambda code: nav_alignment.NAV_DAY_MODE_US_SAME)
        day = "20261103"
        models = (holding_basket.MODEL_NAME, holding_basket.V2_MODEL_NAME)
        cache = _cache(self.CODE)
        cache[self.CODE]["actual"]["date"] = "2026-11-02"
        _seed_selection_evidence(cache, self.CODE)
        name = "合成全球基金(QDII)"

        def run(hour, minute, *, change, stamp, fx):
            now = datetime(2026, 11, 4, hour, minute, tzinfo=BJT)
            self.clock = now.timestamp()
            monkeypatch.setattr(monitor_module, "_now_bjt", lambda: now.replace(tzinfo=None))
            rows = _rows(day, refresh_ts=self.clock)
            for row in rows:
                row["change_pct"] = change
                if stamp is not None:
                    row["quote_time"] = stamp
            engine = LiveMonitorEngine()
            engine._cycle_holding_map = {self.CODE: rows}
            engine._cycle_holding_v2_map = {self.CODE: rows}
            engine._cycle_replay_observations = []
            prices = {"usIXIC": {"date": day, "time": "1405" if hour == 3 else "1600",
                                 "change_pct": .5 if hour == 3 else 1.0}}
            with clock_override(now), patch.object(time, "time", return_value=self.clock):
                vr = engine.estimate_one(self.CODE, name, cache, prices=prices, bond_avg={}, max_price_date=day,
                                         is_overseas_keys=set(), has_position=True, fx_rates=fx)
            replay = {r["candidate"]: r for _, r in engine._cycle_replay_observations}
            return vr, cache[self.CODE]["pending_estimates"][day], replay.get(holding_basket.MODEL_NAME)

        source = datetime(2026, 11, 4, 3, tzinfo=BJT).timestamp()
        live = {"USDCNH": {"ts": source, "price": 7.007, "prev_close": 7.0, "change_pct": .10}}
        vr, slot, _ = run(3, 5, change=.8, stamp="1405", fx=live)
        assert vr.est_source == "持仓穿透(海外)" and vr.est_rate_raw == .5765
        assert all(slot["model_shadow"][model]["rate"] == .5765 for model in models)
        rollover = {"USDCNH": {"ts": datetime(2026, 11, 4, 9, 35, tzinfo=BJT).timestamp(),
                               "price": 7.0084, "prev_close": 7.007, "change_pct": .02}}
        for hour, minute, fx in ((5, 2, {}), (9, 35, rollover)):
            cache = json.loads(json.dumps(cache))
            vr, slot, replay = run(hour, minute, change=1.5, stamp=close_stamp, fx=fx)
            if close_stamp == "1600":
                assert vr.est_source == slot["source"] == "持仓穿透(海外)"
                assert vr.est_rate_raw == slot["rate"] == 1.025
                assert all(slot["model_shadow"][model]["rate"] == 1.025 for model in models)
                assert replay["eligible"] and replay["pipeline_health"]["fx_ok"] and replay["estimate"] == 1.025
                assert replay["capture_phase"] == "session_closed" and replay["selected"]
            else:
                assert vr.est_source != "持仓穿透(海外)"
                assert not replay or not replay["eligible"]

        entry = json.loads(json.dumps(cache[self.CODE]))
        act = {"date": "2026-11-03", "rate": 1.2, "nav": 1.518, "base_nav": 1.5}
        paired = LiveMonitorEngine.pair_official(entry, code=self.CODE, name=name, act=act)
        for model in models:
            learned = [row["est"] for row in entry["model_shadow_errors"].get(model, [])
                       if row["date"] == act["date"]]
            assert learned == ([1.025] if close_stamp == "1600" else [])
        if close_stamp == "1600":
            assert paired == [day] and entry["error_history"][-1]["est_raw"] == 1.025

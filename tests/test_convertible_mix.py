"""v1.12.43:可转债三指数展示 canary(470058)契约。

锁住:
1. 纯函数与离线影子 ``scripts/fixed_income_shadow.py`` 逐位相同(官净序列、日 K 解析、日收益、
   净值日对齐、岭回归权重、加权估值与输入守门常量),影子侧一改公式这里就红;
2. 权重记录:输入守门与结构校验 fail-closed;
3. 实时估值只在「训练到最新官净 + 下一个 A 股交易日单 session + 三腿同日活报价」时出值;
4. 引擎:开关默认关(行为不变);开且合格时只换展示值 —— est_rate_raw / pending.rate /
   候选表仍是现行 fit,标「拟合·三指数」,不叠 fit 的 additive correction,槽成对盖
   display_rate / display_source / display_model,配对后误差表带 diff_display 与 display_model;
   任一条件不满足回退现行 fit;区间与可信度只吃三指数自己的展示误差;
5. 后台权重:只在官净前进后排队、15 分钟节流,算好后并入条目;
6. 来源标签词表与日 K 抓取守门。所有网络都打桩。
"""
from __future__ import annotations

import importlib.util
import math
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import convertible_mix as cm
from core.valuation import evaluation
from core.valuation import shadow as shadow_helper
from core.valuation.candidates import quote_is_live
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS, _DISPLAY_POLICY_VERSION

SPEC = importlib.util.spec_from_file_location(
    "fixed_income_shadow_for_convertible_mix",
    Path(__file__).resolve().parents[1] / "scripts" / "fixed_income_shadow.py",
)
shadow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shadow)
rfp = shadow.rfp

CODE = "470058"
FLAG = "FC_CONVERTIBLE_MIX_470058"
HISTORY_END = "2026-10-20"      # 周二:最新官净日
TARGET = "2026-10-21"           # 周三:其后第一个 A 股交易日
SESSION = "20261021"


def _weekdays(end, count):
    current = date.fromisoformat(end)
    values = []
    while len(values) < count:
        if current.weekday() < 5:
            values.append(current.isoformat())
        current -= timedelta(days=1)
    return sorted(values)


def _synthetic(*, nav_days=150, skip_nav=(), with_target_bar=True):
    """三腿日 K(含目标日盘中那根)+ 官净;官净 = 0.55 转债 + 0.25 沪深300 + 0.20 企债 + 小扰动。"""
    history = _weekdays(HISTORY_END, nav_days)
    sessions = history + ([TARGET] if with_target_bar else [])
    base = (date.fromisoformat(history[0]) - timedelta(days=3)).isoformat()
    levels = {"convertible": 400.0, "equity": 4000.0, "bond": 250.0}
    closes = {key: [(base, value)] for key, value in levels.items()}
    for index, day in enumerate(sessions):
        convertible = math.sin(index / 5) * 0.7 + (index % 5 - 2) * 0.03
        moves = {
            "convertible": convertible,
            "equity": convertible + math.cos(index / 4) * 0.8,
            "bond": convertible * 0.2 + math.sin(index / 7 + 0.4) * 0.05,
        }
        for key, move in moves.items():
            levels[key] *= 1 + move / 100
            closes[key].append((day, levels[key]))
    returns = {key: rfp.to_returns(rows) for key, rows in closes.items()}
    records = []
    for index, day in enumerate(history):
        if day in skip_nav:
            continue
        official = (
            0.55 * returns["convertible"][day]
            + 0.25 * returns["equity"][day]
            + 0.20 * returns["bond"][day]
            + math.sin(index * 1.3) * 0.02
        )
        records.append({"FSRQ": day, "JZZZL": f"{official:.4f}"})
    records.reverse()      # lsjz 新的在前
    return closes, returns, records


def _payload(qt_code, closes):
    return {"code": 0, "data": {qt_code: {"day": [
        [day, f"{close * 0.999:.3f}", f"{close:.3f}", f"{close * 1.01:.3f}", f"{close * 0.99:.3f}", "123"]
        for day, close in closes
    ]}}}


def _weekday_calendar(day):
    return day.weekday() < 5


# ── 1. 与离线影子逐位相同 ──────────────────────────────────────────────────────
class TestShadowParity:
    def test_registered_constants_match_shadow(self):
        assert cm.FORMULA_VERSION == shadow.CONVERTIBLE_FORMULA_VERSION
        assert cm.CANDIDATE == shadow.CONVERTIBLE_CANDIDATE
        assert cm.LEGS == shadow.FACTOR_CODES
        assert (cm.WINDOW, cm.MIN_SAMPLES, cm.RIDGE_LAMBDA, cm.TILT_CAP) == (
            shadow.CONVERTIBLE_WINDOW, shadow.CONVERTIBLE_MIN_SAMPLES,
            shadow.CONVERTIBLE_RIDGE_LAMBDA, shadow.CONVERTIBLE_TILT_CAP,
        )
        assert cm.MIN_COMMON == shadow.CONVERTIBLE_MIN_COMMON
        assert cm.NAV_PAGES == shadow.CONVERTIBLE_NAV_PAGES
        assert (cm.MIN_FACTOR_POINTS, cm.STALE_DAYS, cm.MAX_NAV_GAP_DAYS, cm.NAV_GAP_TAIL) == (
            rfp.MIN_FACTOR_POINTS, rfp.STALE_DAYS, rfp.MAX_NAV_GAP_DAYS, rfp.NAV_GAP_TAIL,
        )
        import inspect
        assert cm.KLINE_COUNT == inspect.signature(rfp.fetch_qt_kline).parameters["count"].default
        assert set(cm.RUNTIME_CODES) <= set(shadow.CONVERTIBLE_FUNDS)

    def test_series_parsing_and_returns_match_shadow(self, monkeypatch):
        closes, _returns, records = _synthetic()
        dirty = records + [
            {"FSRQ": "2026-10-09", "JZZZL": "--"}, {"FSRQ": "2026-10-09", "JZZZL": None},
            {"FSRQ": "2026-10-08", "JZZZL": "nan"}, "junk", {"FSRQ": "", "JZZZL": "1"},
        ]
        assert cm.nav_series(dirty) == rfp.nav_records_to_series(dirty)
        for key, qt_code in cm.LEGS.items():
            payload = _payload(qt_code, closes[key])
            payload["data"][qt_code]["day"].append(["2026-10-22", "1", "inf", "1", "1", "0"])
            monkeypatch.setattr(rfp, "_http_json", lambda _url, payload=payload: payload)
            parsed = cm.kline_closes(payload, qt_code)
            assert parsed == rfp.fetch_qt_kline(qt_code)
            assert cm.close_returns(parsed) == rfp.to_returns(parsed)

    def test_common_rows_and_every_weight_window_match_shadow(self):
        _closes, returns, records = _synthetic(skip_nav=("2026-09-15", "2026-09-16"))
        nav = cm.nav_series(records)
        rows, reason = cm.common_rows(nav, returns)
        assert reason == "" and rows == shadow._common_factor_rows(nav, returns)
        for index in range(len(rows) + 1):
            assert cm.tilt_weights(rows, index) == shadow.rolling_tilt_weights(rows, index)
        weights = cm.tilt_weights(rows, len(rows))
        for row in rows[-5:]:
            assert cm.estimate(weights, *row[2:]) == shadow._estimate_from_weights(row, weights)

    def test_end_to_end_weights_and_close_estimate_match_shadow_plan(self):
        closes, returns, records = _synthetic()
        record, reason = cm.build_weights_record(
            records, closes, today=date(2026, 10, 21), computed_at="2026-10-21T15:20:00+08:00",
        )
        assert reason == ""
        plan = shadow.plan_convertible(
            CODE, records, returns, TARGET, captured_at="2026-10-21T07:20:00Z",
        )
        assert plan["status"] == "pending_forward_observation"
        assert record["weights"] == plan["weights"]
        assert record["history_end"] == HISTORY_END and record["samples"] == cm.WINDOW
        target_row = shadow._target_factor_row(rfp.nav_records_to_series(records), returns, TARGET)
        prices = {
            qt_code: {"date": SESSION, "change_pct": value, "volume": 1000.0}
            for qt_code, value in zip(cm.LEGS.values(), target_row[2:])
        }
        rate, why = cm.live_rate(
            record, prices, act_date=HISTORY_END,
            quote_is_live=quote_is_live, is_trading_day=_weekday_calendar,
        )
        assert why == ""
        assert rate == shadow._estimate_from_weights(target_row, plan["weights"])
        assert rate == pytest.approx(plan["observation"]["estimate"], abs=1e-6)


# ── 2. 权重记录守门 ─────────────────────────────────────────────────────────────
class TestBuildWeightsRecord:
    def _build(self, closes, records, today=date(2026, 10, 21)):
        return cm.build_weights_record(records, closes, today=today, computed_at="t")

    def test_valid_record_is_well_formed(self):
        closes, _returns, records = _synthetic()
        record, reason = self._build(closes, records)
        assert reason == "" and cm.record_ok(record)
        weights = record["weights"]
        assert weights["equity"] >= 0 and weights["bond"] >= 0
        assert weights["equity"] + weights["bond"] <= cm.TILT_CAP + 1e-12
        assert weights["convertible"] == pytest.approx(1 - weights["equity"] - weights["bond"])

    def test_too_few_nav_points(self):
        closes, _returns, records = _synthetic()
        assert self._build(closes, records[:cm.MIN_COMMON]) == (None, "nav_points")

    def test_stale_nav(self):
        closes, _returns, records = _synthetic()
        assert self._build(closes, records, today=date(2026, 11, 2)) == (None, "nav_stale")

    def test_nav_gap(self):
        closes, _returns, records = _synthetic()
        gap = [r for r in records if not ("2026-08-01" <= r["FSRQ"] <= "2026-08-31")]
        assert self._build(closes, gap) == (None, "nav_gap")

    def test_factor_points_and_staleness_per_leg(self):
        closes, _returns, records = _synthetic()
        short = dict(closes, bond=closes["bond"][-50:])
        assert self._build(short, records) == (None, "factor_points:bond")
        stale = dict(closes, equity=[row for row in closes["equity"] if row[0] <= "2026-10-09"])
        assert self._build(stale, records) == (None, "factor_stale:equity")
        assert self._build(dict(closes, convertible=None), records) == (None, "factor_points:convertible")

    def test_latest_nav_must_be_aligned_on_all_legs(self):
        """最新官净日任一腿缺 session → 拒绝,不拿更旧窗口凑出「训练到最新」的假象。"""
        closes, _returns, records = _synthetic()
        holed = dict(closes, bond=[row for row in closes["bond"] if row[0] != HISTORY_END])
        record, reason = self._build(holed, records)
        assert record is None and reason in ("latest_nav_unaligned", "common_identity_mismatch")

    def test_malformed_input_is_rejected_not_raised(self):
        closes, _returns, records = _synthetic()
        bad = [dict(records[0], FSRQ="2026/10/20"), *records[1:]]
        assert self._build(closes, bad)[0] is None

    def test_compact_dates_never_produce_an_unreadable_record(self):
        """上游若给紧凑日期,产出的记录读侧认不出 → 出口直接拒绝,不写进条目。"""
        closes, _returns, records = _synthetic()
        compact = [dict(r, FSRQ=r["FSRQ"].replace("-", "")) for r in records]
        compact_closes = {k: [(d.replace("-", ""), c) for d, c in rows] for k, rows in closes.items()}
        record, reason = self._build(compact_closes, compact)
        assert record is None and reason in ("record_invalid", "nav_stale")


class TestRecordAndModelValidation:
    def _record(self, **overrides):
        record = {
            "formula_version": cm.FORMULA_VERSION,
            "weights": {"convertible": 0.6, "equity": 0.3, "bond": 0.1},
            "history_end": HISTORY_END, "samples": 60, "computed_at": "t",
        }
        record.update(overrides)
        return record

    def test_record_ok_rejects_dirty_shapes(self):
        assert cm.record_ok(self._record())
        assert not cm.record_ok(None)
        assert not cm.record_ok(self._record(formula_version="old"))
        assert not cm.record_ok(self._record(weights={"convertible": 1.0}))
        assert not cm.record_ok(self._record(weights={"convertible": True, "equity": 0.0, "bond": 0.0}))
        assert not cm.record_ok(self._record(weights={"convertible": 1.1, "equity": -0.1, "bond": 0.0}))
        assert not cm.record_ok(self._record(weights={"convertible": 0.1, "equity": 0.5, "bond": 0.4}))
        assert not cm.record_ok(self._record(weights={"convertible": 0.5, "equity": 0.3, "bond": 0.1}))
        assert not cm.record_ok(self._record(weights={"convertible": float("nan"), "equity": 0.3, "bond": 0.1}))
        assert not cm.record_ok(self._record(samples=39))
        assert not cm.record_ok(self._record(samples=True))
        assert not cm.record_ok(self._record(history_end="20261020"))

    def test_refresh_needed_tracks_latest_official(self):
        assert cm.refresh_needed(None, HISTORY_END)
        assert not cm.refresh_needed(self._record(), HISTORY_END)
        assert cm.refresh_needed(self._record(), "2026-10-21")

    def test_display_model_round_trip_and_validation(self):
        model = cm.display_model(self._record())
        assert cm.display_model_ok(model)
        assert model == {
            "candidate": cm.CANDIDATE, "formula_version": cm.FORMULA_VERSION,
            "weights": {"convertible": 0.6, "equity": 0.3, "bond": 0.1}, "history_end": HISTORY_END,
        }
        assert not cm.display_model_ok(dict(model, candidate="fit"))
        assert not cm.display_model_ok(dict(model, weights={"convertible": 1.0}))
        assert not cm.display_model_ok(dict(model, history_end=None))


# ── 3. 实时估值有效条件 ─────────────────────────────────────────────────────────
def _record(weights=None, history_end=HISTORY_END):
    return {
        "formula_version": cm.FORMULA_VERSION,
        "weights": weights or {"convertible": 0.6, "equity": 0.3, "bond": 0.1},
        "history_end": history_end, "samples": 60, "computed_at": "t",
    }


def _prices(**overrides):
    prices = {
        "sh000832": {"date": SESSION, "change_pct": 0.5, "volume": 1000.0},
        "sh000300": {"date": SESSION, "change_pct": 1.0, "volume": 1000.0},
        "sz399481": {"date": SESSION, "change_pct": 0.1, "volume": 1000.0},
    }
    for qt_code, quote in overrides.items():
        if quote is None:
            prices.pop(qt_code, None)
        else:
            prices[qt_code] = dict(prices.get(qt_code, {}), **quote)
    return prices


class TestLiveRate:
    def _live(self, record=None, prices=None, act_date=HISTORY_END, calendar=_weekday_calendar):
        return cm.live_rate(
            _record() if record is None else record, _prices() if prices is None else prices,
            act_date=act_date, quote_is_live=quote_is_live, is_trading_day=calendar,
        )

    def test_weighted_sum(self):
        rate, why = self._live()
        assert why == "" and rate == pytest.approx(0.6 * 0.5 + 0.3 * 1.0 + 0.1 * 0.1)

    def test_weights_must_be_trained_to_latest_official(self):
        assert self._live(act_date="2026-10-21") == (None, "weights_stale")
        assert self._live(record={"formula_version": "x"}) == (None, "weights_invalid")

    def test_session_must_be_next_trading_day(self):
        later = _prices(sh000832={"date": "20261022"}, sh000300={"date": "20261022"}, sz399481={"date": "20261022"})
        assert self._live(prices=later) == (None, "session_gap")
        same = _prices(sh000832={"date": "20261020"}, sh000300={"date": "20261020"}, sz399481={"date": "20261020"})
        assert self._live(prices=same) == (None, "session_gap")
        assert self._live(prices=_prices(sh000832={"date": ""})) == (None, "session_missing")

    def test_weekend_and_holidays_are_skipped_and_uncovered_calendar_fails_closed(self):
        friday = _record(history_end="2026-10-16")
        rate, why = self._live(
            record=friday, act_date="2026-10-16",
            prices=_prices(sh000832={"date": "20261019"}, sh000300={"date": "20261019"}, sz399481={"date": "20261019"}),
        )
        assert why == "" and rate is not None

        def uncovered(_day):
            raise NotImplementedError

        assert self._live(calendar=uncovered) == (None, "session_gap")

    def test_every_leg_must_be_same_day_live_and_finite(self):
        assert self._live(prices=_prices(sz399481=None)) == (None, "leg_missing:bond")
        assert self._live(prices=_prices(sh000300={"date": "20261020"})) == (None, "leg_date:equity")
        assert self._live(prices=_prices(sz399481={"volume": 0})) == (None, "leg_dead:bond")
        assert self._live(prices=_prices(sh000300={"change_pct": float("inf")})) == (None, "leg_rate:equity")
        assert self._live(prices=_prices(sh000300={"change_pct": True})) == (None, "leg_rate:equity")


class TestDisplayResiduals:
    def test_only_current_policy_canary_rows_with_valid_model(self):
        model = cm.display_model(_record())
        rows = [
            {"date": "2026-10-1%d" % i, "diff": 9.0, "diff_display": 0.1 * i, "source": "拟合",
             "display_source": cm.DISPLAY_SOURCE, "display_policy_version": _DISPLAY_POLICY_VERSION,
             "display_model": model}
            for i in range(1, 6)
        ]
        rows += [
            {"date": "2026-10-16", "diff": 1.0, "diff_display": 1.0, "display_source": "拟合",
             "display_policy_version": _DISPLAY_POLICY_VERSION},
            {"date": "2026-10-19", "diff_display": 1.0, "display_source": cm.DISPLAY_SOURCE,
             "display_policy_version": "old", "display_model": model},
            {"date": "2026-10-20", "diff_display": True, "display_source": cm.DISPLAY_SOURCE,
             "display_policy_version": _DISPLAY_POLICY_VERSION, "display_model": model},
            {"date": "2026-10-21", "diff_display": 0.2, "display_source": cm.DISPLAY_SOURCE,
             "display_policy_version": _DISPLAY_POLICY_VERSION, "display_model": {"candidate": "x"}},
        ]
        out = cm.display_residuals(rows, policy_version=_DISPLAY_POLICY_VERSION)
        assert [row["diff"] for row in out] == pytest.approx([0.1, 0.2, 0.3, 0.4, 0.5])
        assert cm.display_residual_mae(out, recent_n=10, min_samples=8) is None
        assert cm.display_residual_mae(out, recent_n=10, min_samples=5) == pytest.approx(0.3)
        assert cm.display_residual_mae(out, recent_n=2, min_samples=2) == pytest.approx(0.45)


# ── 4. 引擎接线 ─────────────────────────────────────────────────────────────────
def _fit_history(n=12):
    rows = []
    for i in range(n):
        off = 0.3 if i % 2 else -0.3
        rows.append({"date": f"2026-09-{i + 1:02d}", "est": off + 0.1, "official": off, "diff": 0.1})
    return rows


def _cache(**entry_overrides):
    fit_rows = _fit_history()
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": "sh000832", "desc": "中证转债跟踪",
                     "anchor_source": "manual"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": HISTORY_END},
        "deviation": {"fit_mae": 0.2},
        "candidate_errors": {"fit": [
            {"formula_version": _CANDIDATE_FORMULA_VERSIONS["fit"], **row} for row in fit_rows
        ]},
        "error_history": [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": r["date"],
             "est_raw": r["est"], "official": r["official"], "diff": r["diff"], "source": "拟合"}
            for r in fit_rows
        ],
        "convertible_mix": _record(),
    }
    entry.update(entry_overrides)
    return {CODE: entry}


def _run(eng, cache, prices=None, code=CODE):
    with patch.object(eng, "_anchor_traded_today", return_value=True):
        return eng.estimate_one(
            code, "汇丰晋信可转债", cache, prices=_prices() if prices is None else prices,
            bond_avg={}, max_price_date=SESSION, is_overseas_keys=set(),
            has_position=True, fx_rates={},
        )


class TestEngineCanary:
    def test_default_off_keeps_current_fit(self, monkeypatch):
        monkeypatch.delenv(FLAG, raising=False)
        cache = _cache()
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_source == "拟合"
        assert vr.est_rate_raw == pytest.approx(0.5)
        slot = cache[CODE]["pending_estimates"][SESSION]
        assert slot["display_source"] == "拟合" and "display_model" not in slot

    def test_enabled_swaps_display_only(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        cache = _cache()
        vr = _run(LiveMonitorEngine(), cache)
        expected = 0.6 * 0.5 + 0.3 * 1.0 + 0.1 * 0.1
        assert vr.est_source == cm.DISPLAY_SOURCE
        assert vr.est_rate == pytest.approx(expected)
        assert vr.est_rate_raw == pytest.approx(0.5), "训练口径仍是现行 fit"
        assert vr.error_offset == 0.0
        assert vr.effective_date == SESSION
        assert [c.method for c in vr.candidates] == ["fit"]
        assert not any(c.selected for c in vr.candidates), "展示值不是任何一条现役候选"
        slot = cache[CODE]["pending_estimates"][SESSION]
        assert slot["rate"] == pytest.approx(0.5) and slot["source"] == "拟合"
        assert slot["candidates"] == {"fit": 0.5}
        assert slot["display_rate"] == pytest.approx(round(expected, 4))
        assert slot["display_source"] == cm.DISPLAY_SOURCE
        assert slot["display_model"] == cm.display_model(_record())

    def test_pairing_keeps_fit_training_and_records_display_evidence(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        cache = _cache()
        _run(LiveMonitorEngine(), cache)
        entry = cache[CODE]
        assert evaluation.record_error_history(entry, SESSION, 0.55, "拟合")
        row = entry["error_history"][-1]
        assert row["source"] == "拟合" and row["diff"] == pytest.approx(0.5 - 0.55)
        assert row["display_source"] == cm.DISPLAY_SOURCE
        assert row["diff_display"] == pytest.approx(0.61 - 0.55)
        assert row["display_model"] == cm.display_model(_record())
        fit_tail = entry["candidate_errors"]["fit"][-1]
        assert fit_tail["est"] == pytest.approx(0.5), "候选表照旧记 fit"

    def test_display_model_not_copied_without_valid_canary_stamp(self):
        entry = {"pending_estimates": {SESSION: {
            "rate": 0.5, "source": "拟合", "display_rate": 0.61, "display_source": cm.DISPLAY_SOURCE,
            "display_policy_version": _DISPLAY_POLICY_VERSION, "display_model": {"candidate": "bad"},
        }}}
        assert evaluation.record_error_history(entry, SESSION, 0.55, "拟合")
        assert "display_model" not in entry["error_history"][-1]

    @pytest.mark.parametrize("case", [
        "stale_weights", "missing_record", "missing_leg", "dead_leg", "leg_date", "other_anchor",
    ])
    def test_any_failed_condition_falls_back_to_fit(self, monkeypatch, case):
        monkeypatch.setenv(FLAG, "1")
        overrides = {}
        prices = _prices()
        if case == "stale_weights":
            overrides["convertible_mix"] = _record(history_end="2026-10-19")
        elif case == "missing_record":
            overrides["convertible_mix"] = None
        elif case == "missing_leg":
            prices = _prices(sz399481=None)
        elif case == "dead_leg":
            prices = _prices(sh000300={"volume": 0})
        elif case == "leg_date":
            prices = _prices(sz399481={"date": "20261020"})
        elif case == "other_anchor":
            overrides["strategy"] = {"algo_id": "INDEX", "anchor": "sh000300", "desc": "x",
                                     "anchor_source": "manual"}
            prices = dict(prices, sh000300=dict(prices["sh000300"], change_pct=0.5))
        cache = _cache(**overrides)
        vr = _run(LiveMonitorEngine(), cache, prices=prices)
        assert vr.est_source == "拟合"
        slot = cache[CODE]["pending_estimates"][SESSION]
        assert slot["display_source"] == "拟合" and "display_model" not in slot

    def test_fit_offset_is_never_applied_to_canary(self, monkeypatch):
        """现行 fit 的 fallback offset 过闸生效时,三指数展示值也不减它(那是 fit 的残差)。"""
        def seeded():
            cache = _cache()
            cache[CODE]["error_history"] = [
                {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-08-{day:02d}",
                 "est_raw": 0.4, "official": 0.0, "diff": 0.4, "source": "拟合"}
                for day in range(1, 31)
            ]
            return cache

        monkeypatch.setenv(FLAG, "0")
        base = _run(LiveMonitorEngine(), seeded())
        assert base.est_source == "拟合" and base.error_offset == pytest.approx(0.4), "前提:offset 已过闸"
        monkeypatch.setenv(FLAG, "1")
        vr = _run(LiveMonitorEngine(), seeded())
        assert vr.est_source == cm.DISPLAY_SOURCE
        assert vr.error_offset == 0.0
        assert vr.est_rate == pytest.approx(0.6 * 0.5 + 0.3 * 1.0 + 0.1 * 0.1)

    def test_unregistered_code_ignores_canary(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        monkeypatch.setenv("FC_CONVERTIBLE_MIX_163816", "1")
        cache = {"163816": _cache()[CODE]}
        vr = _run(LiveMonitorEngine(), cache, code="163816")
        assert vr.est_source == "拟合"

    def test_switch_off_removes_stale_display_evidence_from_slot(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        cache = _cache()
        eng = LiveMonitorEngine()
        _run(eng, cache)
        assert "display_model" in cache[CODE]["pending_estimates"][SESSION]
        monkeypatch.setenv(FLAG, "0")
        vr = _run(eng, cache)
        slot = cache[CODE]["pending_estimates"][SESSION]
        assert vr.est_source == "拟合"
        assert slot["display_source"] == "拟合" and "display_model" not in slot

    def _canary_history(self, diffs):
        model = cm.display_model(_record())
        return [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": f"2026-10-{i + 1:02d}",
             "est_raw": 0.3, "official": 0.2, "diff": 0.1, "source": "拟合",
             "est_display": 0.2 + d, "diff_display": d, "display_source": cm.DISPLAY_SOURCE,
             "display_policy_version": _DISPLAY_POLICY_VERSION, "display_status": "recorded",
             "display_model": model}
            for i, d in enumerate(diffs)
        ]

    def test_band_needs_own_display_residuals(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        vr = _run(LiveMonitorEngine(), _cache())
        assert vr.est_rate_band is None, "三指数展示误差不足 5 条不给区间,不退回 fit 误差"
        cache = _cache()
        cache[CODE]["error_history"] = cache[CODE]["error_history"] + self._canary_history(
            [0.05, -0.04, 0.06, -0.05, 0.03, -0.02])
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.est_rate_band_source.startswith("convertible_mix_resid"), vr.est_rate_band_source
        assert vr.est_rate_low == pytest.approx(vr.est_rate - vr.est_rate_band, abs=1e-4)

    def test_confidence_uses_canary_residuals_once_warm(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        cache = _cache()
        cache[CODE]["error_history"] = cache[CODE]["error_history"] + self._canary_history(
            [0.6, -0.7, 0.65, -0.6, 0.7, -0.65, 0.6, -0.7])
        vr = _run(LiveMonitorEngine(), cache)
        assert vr.confidence == "low"
        assert "校正后 MAE" in vr.confidence_reason

    def test_state_changes_are_logged_once(self, monkeypatch, caplog):
        """启用后只读核要能从 INFO 日志看到生效 / 未生效原因;状态不变不重复打。"""
        import logging

        monkeypatch.setenv(FLAG, "1")
        eng = LiveMonitorEngine()
        with caplog.at_level(logging.INFO, logger="core.engine.monitor"):
            _run(eng, _cache())
            _run(eng, _cache())
            _run(eng, _cache(convertible_mix=_record(history_end="2026-10-19")))
        messages = [r.getMessage() for r in caplog.records if "三指数 canary" in r.getMessage()]
        assert messages == [
            "三指数 canary 生效 470058",
            "三指数 canary 未生效 470058: weights_stale",
        ]

    def test_collect_needed_quotes_adds_legs_only_when_enabled(self, monkeypatch):
        eng = LiveMonitorEngine()
        cache = _cache()
        fund_list = [{"code": CODE, "name": "x"}]
        monkeypatch.delenv(FLAG, raising=False)
        assert "sz399481" not in eng._collect_needed_qt_codes(fund_list, cache)
        monkeypatch.setenv(FLAG, "1")
        assert {"sh000832", "sh000300", "sz399481"} <= set(eng._collect_needed_qt_codes(fund_list, cache))


class TestConfidenceLabel:
    def test_raw_fit_mae_until_canary_residuals_are_warm(self):
        dev = {"fit_mae": 0.6}
        conf, _reason = evaluation.classify_confidence(cm.DISPLAY_SOURCE, dev, selected_residual_mae=None)
        assert conf == "low", "暖机期保守沿用 raw fit_mae"
        conf, _reason = evaluation.classify_confidence(cm.DISPLAY_SOURCE, dev, selected_residual_mae=0.2)
        assert conf == "medium", "三指数残差已够时不再拿现行 fit 的 MAE 判它"


# ── 5. 后台权重 ─────────────────────────────────────────────────────────────────
class TestBackgroundWeights:
    def _entry(self, **overrides):
        entry = {"actual": {"date": HISTORY_END, "nav": 1.5, "base_nav": 1.5, "rate": 0.0}}
        entry.update(overrides)
        return {CODE: entry}

    def test_disabled_never_submits(self, monkeypatch):
        monkeypatch.delenv(FLAG, raising=False)
        eng = LiveMonitorEngine()
        with patch("core.engine.monitor.GLOBAL_FETCH_POOL") as pool:
            eng._sync_convertible_weights([{"code": CODE}], self._entry())
        pool.submit.assert_not_called()

    def test_submits_once_until_cooldown_and_skips_when_fresh(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        eng = LiveMonitorEngine()
        cache = self._entry()
        with patch("core.engine.monitor.GLOBAL_FETCH_POOL") as pool:
            eng._sync_convertible_weights([{"code": CODE}], cache)
            eng._convertible_inflight.clear()          # 模拟后台已结束但仍在节流期
            eng._sync_convertible_weights([{"code": CODE}], cache)
            assert pool.submit.call_count == 1
            eng._convertible_attempted[CODE] -= 16 * 60
            eng._sync_convertible_weights([{"code": CODE}], cache)
            assert pool.submit.call_count == 2
            fresh = self._entry(convertible_mix=_record())
            eng._convertible_attempted.clear()
            eng._sync_convertible_weights([{"code": CODE}], fresh)
            assert pool.submit.call_count == 2, "已训练到最新官净不再重算"

    def test_compute_then_merge_into_entry(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        closes, _returns, records = _synthetic()
        payloads = {qt: _payload(qt, closes[key]) for key, qt in cm.LEGS.items()}
        eng = LiveMonitorEngine()
        fetcher = MagicMock()
        fetcher.get_qt_daily_kline.side_effect = lambda qt, count: payloads[qt]
        fetcher.get_nav_full.return_value = records
        with patch("core.engine.monitor.FETCHER", fetcher), \
                patch("core.engine.monitor.today_bjt", return_value=date(2026, 10, 21)):
            eng._convertible_inflight.add(CODE)
            eng._compute_convertible_weights(CODE)
        assert CODE not in eng._convertible_inflight
        kwargs = fetcher.get_nav_full.call_args.kwargs
        assert kwargs["max_pages"] == cm.NAV_PAGES and kwargs["require_complete"] is True
        assert kwargs["cache_result"] is False and kwargs["skip_cache_read"] is True
        latest = eng._convertible_latest[CODE]
        assert latest["history_end"] == HISTORY_END
        cache = self._entry(convertible_mix=_record(history_end="2026-10-19"))
        with patch("core.engine.monitor.GLOBAL_FETCH_POOL") as pool:
            eng._sync_convertible_weights([{"code": CODE}], cache)
        assert cache[CODE]["convertible_mix"] == latest
        assert cache[CODE]["convertible_mix"] is not latest
        pool.submit.assert_not_called()

    def test_merge_never_replaces_a_newer_entry_record(self, monkeypatch):
        """盘上条目已由别的轮次写入更新的权重时,内存里较旧的那份不得把它覆盖回去。"""
        monkeypatch.setenv(FLAG, "1")
        eng = LiveMonitorEngine()
        eng._convertible_latest[CODE] = _record(history_end="2026-10-19")
        newer = _record(weights={"convertible": 0.5, "equity": 0.4, "bond": 0.1})
        cache = self._entry(convertible_mix=newer)
        with patch("core.engine.monitor.GLOBAL_FETCH_POOL"):
            eng._sync_convertible_weights([{"code": CODE}], cache)
        assert cache[CODE]["convertible_mix"] is newer
        same_day = self._entry(convertible_mix=newer)
        eng._convertible_latest[CODE] = _record()
        with patch("core.engine.monitor.GLOBAL_FETCH_POOL"):
            eng._sync_convertible_weights([{"code": CODE}], same_day)
        assert same_day[CODE]["convertible_mix"] is newer, "同一训练末日不重复覆盖"

    def test_record_persists_through_shard_cache_round_trip(self, tmp_path, monkeypatch):
        """权重记录随正常落盘写进 v6 分片、原样读回(浮点不丢精度),无 TTL 不被过期清理。"""
        import time

        from core import cache_schema, config, quant_cache_store as qstore

        monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
        monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
        qstore._memo.clear()
        closes, _returns, records = _synthetic()
        record, _reason = cm.build_weights_record(
            records, closes, today=date(2026, 10, 21), computed_at="2026-10-21T20:30:00+08:00",
        )
        config.save_cache({CODE: {"strategy": {"algo_id": "INDEX", "anchor": "sh000832"},
                                  "convertible_mix": record}})
        loaded = config.load_cache_view((CODE,))[CODE]["convertible_mix"]
        assert loaded == record and cm.record_ok(loaded)
        entry = {"convertible_mix": loaded}
        cache_schema.clean_expired_entry(entry, time.time() + 10 * 365 * 86400)
        assert entry["convertible_mix"] == record

    def test_failed_inputs_only_log(self, monkeypatch):
        monkeypatch.setenv(FLAG, "1")
        eng = LiveMonitorEngine()
        fetcher = MagicMock()
        fetcher.get_qt_daily_kline.return_value = None
        fetcher.get_nav_full.return_value = []
        with patch("core.engine.monitor.FETCHER", fetcher):
            eng._convertible_inflight.add(CODE)
            eng._compute_convertible_weights(CODE)
        assert CODE not in eng._convertible_inflight and CODE not in eng._convertible_latest


# ── 6. 标签词表与日 K 抓取 ──────────────────────────────────────────────────────
class TestSourceRegistry:
    def test_display_variant_pairs_only_with_domestic_fit(self):
        assert shadow_helper.known_source_label(cm.DISPLAY_SOURCE)
        assert shadow_helper.source_pair_ok("拟合", cm.DISPLAY_SOURCE)
        assert not shadow_helper.source_pair_ok("拟合(海外)", cm.DISPLAY_SOURCE + "(海外)")
        assert not shadow_helper.source_pair_ok("实时", cm.DISPLAY_SOURCE)
        assert not shadow_helper.source_pair_ok("拟合", {"x": 1})

    def test_switch_only_accepts_explicit_one_for_registered_code(self, monkeypatch):
        monkeypatch.delenv(FLAG, raising=False)
        assert not shadow_helper.convertible_mix_canary_enabled(CODE)
        monkeypatch.setenv(FLAG, "true")
        assert not shadow_helper.convertible_mix_canary_enabled(CODE)
        monkeypatch.setenv(FLAG, "1")
        assert shadow_helper.convertible_mix_canary_enabled(CODE)
        assert not shadow_helper.convertible_mix_canary_enabled("163816")

    def test_snapshot_state_with_canary_label_is_allowed(self):
        state = {"est_source": cm.DISPLAY_SOURCE, "est_rate": 0.6, "date": "20261021"}
        assert shadow_helper.holding_runtime_state_allowed({}, state, CODE)
        mixed = {"est_source": "拟合", "display_source": cm.DISPLAY_SOURCE}
        assert shadow_helper.holding_runtime_state_allowed({}, mixed, CODE)


class TestDailyKlineFetch:
    def _fetcher(self, response=None, error=None):
        from core.data import DataFetcher
        fetcher = DataFetcher()
        fetcher.session = MagicMock()
        if error is not None:
            fetcher.session.get.side_effect = error
        else:
            fetcher.session.get.return_value = response
        return fetcher

    def _response(self, status=200, content=b"{}", payload=None, bad_json=False):
        response = MagicMock()
        response.status_code = status
        response.content = content
        if bad_json:
            response.json.side_effect = ValueError("bad")
        else:
            response.json.return_value = {"data": {}} if payload is None else payload
        return response

    def test_ok_returns_payload_with_shadow_url(self):
        fetcher = self._fetcher(self._response(payload={"data": {"sz399481": {"day": []}}}))
        assert fetcher.get_qt_daily_kline("sz399481", count=320) == {"data": {"sz399481": {"day": []}}}
        url = fetcher.session.get.call_args.args[0]
        assert url.endswith("param=sz399481,day,,,320,qfq")

    def test_rejects_non_domestic_code_without_request(self):
        fetcher = self._fetcher(self._response())
        assert fetcher.get_qt_daily_kline("usIXIC") is None
        assert fetcher.get_qt_daily_kline("sh000832&x=1") is None
        assert fetcher.get_qt_daily_kline("sh000832", count=0) is None
        fetcher.session.get.assert_not_called()

    def test_failures_return_none(self):
        import requests
        assert self._fetcher(error=requests.ConnectionError("x")).get_qt_daily_kline("sh000300") is None
        assert self._fetcher(self._response(status=500)).get_qt_daily_kline("sh000300") is None
        big = self._response(content=b"x" * (256 * 1024 + 1))
        assert self._fetcher(big).get_qt_daily_kline("sh000300") is None
        assert self._fetcher(self._response(bad_json=True)).get_qt_daily_kline("sh000300") is None
        assert self._fetcher(self._response(payload=[1, 2])).get_qt_daily_kline("sh000300") is None

"""估值区间审计字段：pending 槽整组盖章 → error_history 白名单复制，且不碰任何既有口径。"""
import copy
import importlib.util
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from core.engine.monitor import LiveMonitorEngine, _slot_content_unchanged
from core.valuation import display_evidence, evaluation, quality
from core.valuation.constants import _DISPLAY_BAND_FIELDS, _DISPLAY_POLICY_VERSION
from scripts.evaluate_overseas_baselines import ledger_groups

ROOT = Path(__file__).resolve().parents[1]
BAND = _DISPLAY_BAND_FIELDS
STALE = {"display_band": 9.0, "display_band_low": -9.0, "display_band_high": 9.0,
         "display_band_source": "stale_round", "display_band_n": 99}


def _load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _band_of(slot):
    return {key: slot[key] for key in BAND if key in slot}


def _vr_band(vr):
    return {"display_band": vr.est_rate_band, "display_band_low": vr.est_rate_low,
            "display_band_high": vr.est_rate_high, "display_band_source": vr.est_rate_band_source,
            "display_band_n": vr.est_rate_band_n}


# ── 1. monitor 盖章 ────────────────────────────────────────────────────────────

def _domestic_cache(pending=None, deviation=True):
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": "sh000300", "desc": ""},
        "actual": {"rate": 0.5, "nav": 1.5, "base_nav": 1.5, "date": "2026-07-18"},
    }
    if deviation:
        entry["deviation"] = {"fit_mae": 0.2}
    if pending is not None:
        entry["pending_estimates"] = pending
    return {"000001": entry}


def _estimate_domestic(cache, fit=3.06, day="20260721", preserved=False):
    """preserved=True:借「持仓穿透终态章允许保留」这一个判断,把本轮变成保留旧槽的轮次。"""
    eng = LiveMonitorEngine()
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=fit), \
         patch.object(LiveMonitorEngine, "_terminal_holding_slot_allowed", return_value=preserved):
        return eng.estimate_one(
            "000001", "测试基金", cache, prices={"sh000300": {"date": day}},
            bond_avg={}, max_price_date=day,
            is_overseas_keys=set(),
        )


def test_live_stamp_writes_whole_band_group_equal_to_displayed_interval():
    cache = _domestic_cache()
    vr = _estimate_domestic(cache)
    slot = cache["000001"]["pending_estimates"]["20260721"]
    assert vr.est_rate_band is not None, "前提:本轮确有区间"
    assert slot["display_rate"] == round(vr.est_rate, 4)
    assert _band_of(slot) == _vr_band(vr)
    assert slot["display_band_low"] <= slot["display_rate"] <= slot["display_band_high"]


def test_live_stamp_without_band_leaves_no_band_group():
    cache = _domestic_cache(deviation=False)
    vr = _estimate_domestic(cache)
    slot = cache["000001"]["pending_estimates"]["20260721"]
    assert vr.est_rate_band is None and "display_rate" in slot
    assert _band_of(slot) == {}


def test_skipped_stamp_round_neither_writes_nor_pops_band_group():
    """槽被保留的轮次(pending_slot_preserved):display_rate 保留原值,band 组同源保留。"""
    kept_slot = {
        "rate": 0.52, "nav_date": "20260721", "source": "拟合", "key_shifted": False,
        "candidates": {"fit": 0.52},
        "display_rate": 0.48, **STALE,
    }
    cache = _domestic_cache({"20260721": dict(kept_slot)})
    _estimate_domestic(cache, fit=3.06, preserved=True)
    slot = cache["000001"]["pending_estimates"]["20260721"]
    assert slot["rate"] == 0.52, "前提:槽确实被保留(本轮拟合是 3.06)"
    assert slot["display_rate"] == 0.48
    assert _band_of(slot) == STALE


def test_slot_content_comparison_ignores_band_stamp_keys():
    prev = {"rate": 0.42, "source": "混合", "candidates": {"fit": 0.42}, "updated_at": "2026-07-21 15:10",
            "display_rate": 0.4, **STALE}
    rebuilt = {"rate": 0.42, "source": "混合", "candidates": {"fit": 0.42}, "updated_at": "2026-07-21 16:20"}
    assert _slot_content_unchanged(prev, rebuilt)


def _overseas_cache():
    return {"600000": {
        "strategy": {"algo_id": "INDEX", "anchor": "usIXIC", "desc": "纳指跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-05-08"},
        "deviation": {"fit_mae": 0.2},
    }}


def _carry(today, effective, **band):
    carry = {
        "date": today, "est_rate": 0.5, "est_rate_raw": 0.5, "error_offset": 0.0,
        "est_source": "拟合(海外)", "display_source": "拟合(海外)", "est_time": "04:00",
        "effective_date": effective, "display_policy_version": _DISPLAY_POLICY_VERSION,
        "band": None, "band_src": None, "band_n": 0, "est_rate_low": None, "est_rate_high": None,
        "fx_pp": 0.0, "fx_pair": None, "confidence": "medium", "confidence_reason": "x",
        "anomaly": False, "candidates": [],
    }
    carry.update(band)
    return carry


def _carry_round(carry_band):
    """carry 回放轮:effective_date=昨日(预置旧槽带残留 band 组),live 路径另写今日槽。"""
    bjt_now = datetime.now(timezone(timedelta(hours=8)))
    today = bjt_now.strftime("%Y%m%d")
    yesterday = (bjt_now - timedelta(days=1)).strftime("%Y%m%d")
    cache = _overseas_cache()
    cache["600000"]["pending_estimates"] = {yesterday: {
        "rate": 0.45, "nav_date": yesterday, "source": "拟合(海外)", "key_shifted": False,
        "display_rate": 0.44, **STALE,
    }}
    cache["600000"]["intraday_carry"] = _carry(today, yesterday, **carry_band)
    eng = LiveMonitorEngine()
    with patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=9.9), \
         patch.object(LiveMonitorEngine, "_calc_fx_adjustment", return_value=(0.0, "USDCNH")), \
         patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True), \
         patch.object(LiveMonitorEngine, "_is_overnight_carry_window", return_value=True):
        vr = eng.estimate_one("600000", "纳指基金", cache, prices={}, bond_avg={},
                              max_price_date=today, is_overseas_keys=set())
    return vr, cache["600000"]["pending_estimates"][yesterday]


def test_carry_replay_stamps_carry_band_group():
    vr, slot = _carry_round({"band": 0.3, "band_src": "error_history_resid", "band_n": 8,
                             "est_rate_low": 0.2, "est_rate_high": 0.8})
    assert vr.est_rate == 0.5 and slot["display_rate"] == 0.5
    assert _band_of(slot) == {"display_band": 0.3, "display_band_low": 0.2, "display_band_high": 0.8,
                              "display_band_source": "error_history_resid", "display_band_n": 8}
    assert _band_of(slot) == _vr_band(vr)


def test_carry_replay_without_band_pops_stale_group():
    vr, slot = _carry_round({})
    assert vr.est_rate_band is None and slot["display_rate"] == 0.5
    assert _band_of(slot) == {}, "本轮无区间 → 整组摘除,不留上一轮残值"


def test_market_closed_unstamp_also_removes_band_group():
    cache = _overseas_cache()
    cache["600000"]["actual"]["date"] = "2026-05-06"
    cache["600000"]["pending_estimates"] = {"20260508": {
        "rate": 0.5, "nav_date": "20260508", "source": "拟合(海外)", "key_shifted": False,
        "display_rate": 0.5, "display_source": "拟合(海外)", **STALE,
    }}
    eng = LiveMonitorEngine()
    with patch("core.engine.monitor.today_bjt", return_value=date(2026, 5, 25)), \
         patch.object(LiveMonitorEngine, "_calc_fit_rate", return_value=0.5), \
         patch.object(LiveMonitorEngine, "_calc_fx_adjustment", return_value=(0.0, "USDCNH")), \
         patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=False):
        vr = eng.estimate_one("600000", "纳指基金", cache, prices={}, bond_avg={},
                              max_price_date="20260508", is_overseas_keys=set())
    assert vr.market_closed_today == "美股"
    slot = cache["600000"]["pending_estimates"]["20260508"]
    assert "display_rate" not in slot and _band_of(slot) == {}


# ── 2. 配对白名单复制 ──────────────────────────────────────────────────────────

GOOD = {"display_band": 0.3, "display_band_low": 0.2, "display_band_high": 0.8,
        "display_band_source": "fit_mae_cold_start", "display_band_n": 0}


def _pair(slot):
    entry = {"pending_estimates": {"20260721": slot}}
    assert evaluation.record_error_history(entry, "20260721", 0.4, "x") is True
    return entry["error_history"][-1]


def _slot(**extra):
    return {"rate": 0.5, "nav_date": "20260721", "source": "混合", "display_rate": 0.5,
            "display_source": "混合", "display_policy_version": _DISPLAY_POLICY_VERSION,
            "display_status": "recorded", **extra}


def test_pairing_copies_valid_group_only_with_valid_display():
    row = _pair(_slot(**GOOD))
    assert {k: row[k] for k in BAND} == GOOD
    assert row["diff_display"] == 0.1
    no_display = {k: v for k, v in _slot(**GOOD).items() if k != "display_rate"}
    assert not set(BAND) & set(_pair(no_display))


@pytest.mark.parametrize("mutation", [
    {"display_band": None}, {"display_band_low": float("nan")}, {"display_band_high": "0.8"},
    {"display_band_source": ""}, {"display_band_source": 3}, {"display_band_n": -1},
    {"display_band_n": True}, {"display_band_n": 1.0}, {"display_band_low": 0.9},
    {"display_band": -0.1}, {"display_band_high": 10 ** 309},
])
def test_pairing_rejects_partial_or_invalid_group(mutation):
    slot = _slot(**{**GOOD, **mutation})
    assert not set(BAND) & set(_pair(slot))
    missing = _slot(**{k: v for k, v in GOOD.items() if k != "display_band_n"})
    assert not set(BAND) & set(_pair(missing))


def test_legacy_slot_without_band_fields_pairs_to_identical_row():
    assert _pair(_slot()) == {k: v for k, v in _pair(_slot(**GOOD)).items() if k not in BAND}


# ── 3. 消费方不受影响 ───────────────────────────────────────────────────────────

def _history(with_band):
    rows = []
    for day in range(1, 13):
        row = {"date": f"2026-07-{day:02d}", "est_raw": 0.6, "official": 0.4, "diff": 0.2,
               "source": "混合", "est_display": 0.5 + day / 100, "diff_display": 0.1 + day / 100,
               "display_status": "recorded", "display_policy_version": _DISPLAY_POLICY_VERSION}
        if with_band:
            row.update(GOOD)
        rows.append(row)
    return rows


def test_quality_and_replay_baselines_ignore_band_fields():
    assert quality.display_error_metrics(_history(True)) == quality.display_error_metrics(_history(False))
    replay = _load_script("replay_dynamic_valuation")
    strategy = {"anchor": "usNDX", "algo_id": "INDEX"}
    with_band = replay.extract_baselines({"A": {"strategy": strategy, "error_history": _history(True)}})
    without = replay.extract_baselines({"A": {"strategy": strategy, "error_history": _history(False)}})
    assert with_band == without


def test_overseas_evidence_consumer_tolerates_band_fields():
    candidates = [{"date": f"2026-07-{d:02d}", "official": 0.4, "est": 0.45, "formula_version": "h2",
                   "basket_fingerprint": "b"} for d in range(1, 13)]
    payload = {"cache": {"017730": {"error_history": _history(False),
                                    "model_shadow_errors": {"holding_top10": candidates}}}}
    banded = copy.deepcopy(payload)
    banded["cache"]["017730"]["error_history"] = _history(True)
    banded["cache"]["017730"]["pending_estimates"] = {"20260713": _slot(**GOOD)}
    assert ledger_groups(banded) == ledger_groups(payload)


def test_archive_and_display_evidence_field_sets_unchanged(tmp_path, monkeypatch):
    archive = _load_script("archive_forward_display")
    assert archive.DISPLAY_FIELDS == {"date", "estimate", "official", "diff", "source", "display_policy_version",
                                      "captured_at", "official_base_nav", "close_estimate"}
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", tmp_path / "display_evidence.json")
    from core.timeutil import BJT
    display_evidence._LAST_SEEN.clear()
    base = {"code": "A", "effective_date": "2026-09-28", "est_source": "混合",
            "actual": {"date": "2026-09-27", "rate": 0.0}, "est_rate_band": 0.3, "est_rate_low": 0.1,
            "est_rate_high": 0.7, "est_rate_band_source": "fit_mae", **GOOD}
    for moment, value in (("2026-09-28T15:05:00", 0.2), ("2026-09-28T19:00:00", 0.4)):
        fixed = datetime.fromisoformat(moment).replace(tzinfo=BJT)
        monkeypatch.setattr(display_evidence, "now_bjt", lambda fixed=fixed: fixed)
        display_evidence.record_display_batch([{**base, "est_rate": value}],
                                              display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    display_evidence.record_display_batch([{**base, "est_rate": 0.1, "est_source": "官方",
                                            "actual": {"date": "2026-09-28", "rate": 0.1, "base_nav": "2.0"}}],
                                          display_policy_version=_DISPLAY_POLICY_VERSION, scope="u1")
    rows = display_evidence.display_histories(display_policy_version=_DISPLAY_POLICY_VERSION)["A"]
    display_evidence._LAST_SEEN.clear()
    assert rows and all(set(row) == archive.DISPLAY_FIELDS for row in rows)

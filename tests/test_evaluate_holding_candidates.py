"""Read-only CLI assembly for scripts/evaluate_holding_candidates.py."""
from __future__ import annotations

import importlib.util
import json
from copy import deepcopy
from pathlib import Path

import pytest

from core.valuation import holding_basket
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS

SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "evaluate_holding_candidates.py"
SPEC = importlib.util.spec_from_file_location("evaluate_holding_candidates", SCRIPT_PATH)
ev = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ev)


def _entry(*, baseline_diff=0.8, candidate_est=1.2, version="holding_v2"):
    return {
        "error_history": [
            {"date": "2026-07-01", "official": 1.0, "diff": baseline_diff},
        ],
        "model_shadow_errors": {
            "holding_top10": [
                {
                    "date": "2026-07-01",
                    "official": 1.0,
                    "est": candidate_est,
                    "quote_coverage_ratio": 0.8,
                    "formula_version": version,
                },
            ],
        },
    }


def test_parse_codes_deduplicates_and_preserves_order():
    assert ev.parse_codes(None) is None
    assert ev.parse_codes(" 018229,017730,018229,, ") == ["018229", "017730"]


def test_discovery_only_includes_nonempty_holding_tables_sorted():
    cache = {
        "B": _entry(),
        "A": _entry(),
        "EMPTY": {"model_shadow_errors": {"holding_top10": []}},
        "OTHER": {"model_shadow_errors": {"another_model": [{}]}},
        "_schema_version": "5.1",
    }

    rows = ev.evaluate_cache(cache)

    assert [row["code"] for row in rows] == ["A", "B"]
    assert all(row["n"] == 1 for row in rows)


def test_cluster_comparisons_weights_dates_before_fund_rows():
    rows = [
        {
            "code": "A",
            "paired_days": [
                {"date": "2026-07-01", "baseline_abs_error": 2.0, "candidate_abs_error": 1.0},
                {"date": "2026-07-02", "baseline_abs_error": 1.0, "candidate_abs_error": 2.0},
            ],
        },
        {
            "code": "B",
            "paired_days": [
                {"date": "2026-07-01", "baseline_abs_error": 4.0, "candidate_abs_error": 2.0},
            ],
        },
    ]

    out = ev.cluster_comparisons(rows)

    assert out["date_n"] == 2
    assert out["fund_date_n"] == 3
    assert out["fund_n"] == 2
    assert out["baseline_mae"] == 2.0       # mean(date1 mean=3, date2 mean=1)
    assert out["candidate_mae"] == 1.75     # mean(date1 mean=1.5, date2 mean=2)
    assert out["mae_gain"] == 0.25
    assert out["date_win_rate"] == 0.5
    assert out["positive_gain_date_n"] == 1
    assert out["negative_gain_date_n"] == 1
    assert out["loo_mae_gain_min"] == -1.0
    assert out["loo_mae_gain_max"] == 1.5


def test_cluster_comparisons_empty_shape():
    out = ev.cluster_comparisons([{"paired_days": []}, None])

    assert out["date_n"] == 0
    assert out["fund_date_n"] == 0
    assert out["fund_n"] == 0
    assert out["mae_gain"] is None


def test_explicit_missing_code_retains_stable_empty_row():
    rows = ev.evaluate_cache({}, codes=["018229"], min_samples=8)

    assert len(rows) == 1
    assert rows[0]["code"] == "018229"
    assert rows[0]["n"] == 0
    assert rows[0]["sample_gate"] == 8
    assert rows[0]["sample_gate_met"] is False


def test_gate_and_formula_diagnostics_are_not_promotion_verdicts():
    entry = _entry()
    entry["error_history"] = [deepcopy(entry["error_history"][0]) for _ in range(8)]
    entry["model_shadow_errors"]["holding_top10"] = [
        deepcopy(entry["model_shadow_errors"]["holding_top10"][0]) for _ in range(8)
    ]
    for index, row in enumerate(entry["error_history"]):
        row["date"] = f"2026-07-{index + 1:02d}"
    for index, row in enumerate(entry["model_shadow_errors"]["holding_top10"]):
        row["date"] = f"2026-07-{index + 1:02d}"
    entry["model_shadow_errors"]["holding_top10"][0].pop("formula_version")

    row = ev.evaluate_cache({"018229": entry}, codes=["018229"])[0]

    assert row["n"] == 8 and row["sample_gate_met"] is True
    assert row["formula_versions"] == ["holding_v2"]
    assert row["unversioned_sample_n"] == 1
    assert "verdict" not in row and "promote" not in row


def test_main_json_reads_selected_snapshot_without_writing_it(tmp_path, capsys):
    cache_path = tmp_path / "cache.json"
    cache_path.write_text(json.dumps({"017730": _entry()}), encoding="utf-8")
    before = cache_path.read_bytes()

    assert ev.main(["--cache", str(cache_path), "--codes", "017730", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["code"] == "017730"
    assert payload[0]["baseline_mae"] == pytest.approx(0.8)
    assert payload[0]["candidate_mae"] == pytest.approx(0.2)
    assert cache_path.read_bytes() == before


@pytest.mark.parametrize("cache", [None, [], "bad"])
def test_non_object_cache_rejected(cache):
    with pytest.raises(ValueError, match="cache root"):
        ev.evaluate_cache(cache)


@pytest.mark.parametrize("minimum", [0, -1, 1.5, True])
def test_min_samples_validation(minimum):
    with pytest.raises(ValueError, match="positive integer"):
        ev.evaluate_cache({}, min_samples=minimum)


@pytest.mark.parametrize("recent", [0, -1, 1.5, True])
def test_recent_validation_even_when_discovery_is_empty(recent):
    with pytest.raises(ValueError, match="positive integer"):
        ev.evaluate_cache({}, recent_n=recent)


# ---- 2026-10 holding_top10_v2(--v2)----
V2 = holding_basket.V2_MODEL_NAME


def _v2_row(date, est, official, *, fingerprint="fpB", fx=(), hz=(), version=None):
    return {
        "date": date, "est": est, "official": official, "diff": round(est - official, 4),
        "formula_version": version or holding_basket.V2_FORMULA_VERSION,
        "basket_fingerprint": fingerprint,
        "fx_neutral_markets": list(fx), "holiday_zero_markets": list(hz),
    }


def _v2_entry():
    raw = [
        {"date": d, "est": e, "official": o, "diff": round(e - o, 4),
         "formula_version": holding_basket.FORMULA_VERSION}
        for d, e, o in (("2026-10-13", 1.0, 0.5), ("2026-10-14", -1.0, -0.2), ("2026-10-15", 0.6, 0.4))
    ]
    fit = [
        {"date": d, "est": e, "official": o, "diff": round(e - o, 4),
         "formula_version": _CANDIDATE_FORMULA_VERSIONS["fit"]}
        for d, e, o in (("2026-10-13", 0.2, 0.5), ("2026-10-14", 0.4, -0.2), ("2026-10-15", 0.4, 0.4))
    ]
    return {
        "candidate_errors": {"fit": fit},
        "model_shadow_errors": {
            "holding_top10": raw,
            V2: [
                _v2_row("2026-10-12", 9.0, 0.0, fingerprint="fpA"),          # 旧篮子
                _v2_row("2026-10-13", 0.6, 0.5, fx=["JP"]),
                _v2_row("2026-10-14", -0.3, -0.2, hz=["HK"]),
                _v2_row("2026-10-15", 0.5, 0.4),
                _v2_row("2026-10-16", 0.1, 0.1, version="old_v2"),           # 旧公式
            ],
        },
        "model_shadow_diag": {V2: {"last_basket_fingerprint": "fpB"}},
    }


def test_v2_uses_only_current_basket_and_formula_rows():
    rows = ev.evaluate_v2_cache({"018229": _v2_entry(), "OTHER": {"model_shadow_errors": {}}})
    assert [r["code"] for r in rows] == ["018229"]
    row = rows[0]
    assert row["basket_fingerprint"] == "fpB"
    assert row["v2_sample_n"] == 5 and row["v2_current_n"] == 3
    assert row["v2_excluded"] == {"formula_version": 1, "fingerprint": 1}


def test_v2_compares_against_raw_and_fit_on_common_days_by_bucket():
    row = ev.evaluate_v2_cache({"018229": _v2_entry()})[0]
    vs_raw, vs_fit = row["comparisons"]["raw"], row["comparisons"]["fit"]
    assert vs_raw["all"]["n"] == 3 and vs_fit["all"]["n"] == 3
    assert vs_raw["all"]["baseline_mae"] == pytest.approx((0.5 + 0.8 + 0.2) / 3, abs=1e-4)
    assert vs_raw["all"]["candidate_mae"] == pytest.approx(0.1, abs=1e-4)
    assert vs_fit["all"]["baseline_mae"] == pytest.approx((0.3 + 0.6 + 0.0) / 3, abs=1e-4)
    assert vs_raw["fx_neutral"]["dates"] == ["2026-10-13"]
    assert vs_raw["holiday_zero"]["dates"] == ["2026-10-14"]
    assert vs_raw["plain"]["dates"] == ["2026-10-15"]


def test_v2_without_current_fingerprint_fails_closed():
    entry = _v2_entry()
    entry.pop("model_shadow_diag")
    row = ev.evaluate_v2_cache({"018229": entry})[0]
    assert row["v2_current_n"] == 0
    assert row["comparisons"]["raw"]["all"]["n"] == 0


def test_v2_explicit_missing_code_keeps_stable_row():
    row = ev.evaluate_v2_cache({}, codes=["014002"])[0]
    assert row["code"] == "014002" and row["v2_current_n"] == 0
    assert set(row["comparisons"]) == {"raw", "fit"}
    assert set(row["comparisons"]["fit"]) == set(ev.V2_BUCKETS)


def test_v2_main_json_and_table_are_read_only(tmp_path, capsys):
    cache_path = tmp_path / "cache.json"
    cache_path.write_text(json.dumps({"018229": _v2_entry()}), encoding="utf-8")
    before = cache_path.read_bytes()
    assert ev.main(["--cache", str(cache_path), "--v2", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload[0]["v2_current_n"] == 3
    assert ev.main(["--cache", str(cache_path), "--v2"]) == 0
    out = capsys.readouterr().out
    assert "holding_top10_v2 vs raw / fit" in out and "date-cluster vs raw" in out
    assert cache_path.read_bytes() == before


@pytest.mark.parametrize("recent", [0, -1, 1.5, True])
def test_v2_recent_validation(recent):
    with pytest.raises(ValueError, match="positive integer"):
        ev.evaluate_v2_cache({}, recent_n=recent)

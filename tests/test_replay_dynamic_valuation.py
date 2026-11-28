"""Evidence-v2 A0 strict walk-forward replay and portfolio-schema contracts."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "replay_dynamic_valuation.py"
SPEC = importlib.util.spec_from_file_location("replay_dynamic_valuation", SCRIPT)
replay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replay)


def _observation(**kwargs):

    return replay.evidence_ledger.make_observation_with_reasons(**kwargs)[0]


def _write_portfolio(path, funds, *, legacy=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = funds if legacy else {"_schema_version": "1.0", "funds": funds}
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def test_import_does_not_load_runtime_config_or_dotenv_path():
    probe = (
        "import importlib.util,sys;"
        f"p={str(SCRIPT)!r};"
        "s=importlib.util.spec_from_file_location('replay_import_probe',p);"
        "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
        "raise SystemExit(1 if 'core.config' in sys.modules else 0)"
    )

    result = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=SCRIPT.parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr


def test_candidate_comparisons_restart_identity_and_require_exact_display_pairs():
    baselines = {"A": {f"2026-09-{day:02d}": {
        "official": 1.0, "error": 0.5, "display_policy_version": "display_policy_v3",
    } for day in range(1, 9)}}
    table = {date: {
        "official": 1.0, "error": 0.1, "evidence_state": "new", "identity_complete": True,
        "is_backfill": False, "display_policy_version": "display_policy_v3",
        "formula_version": "convertible_mix_ridge_cny_v1",
    } for date in baselines["A"]}
    table["2026-09-01"]["evidence_state"] = "old"
    table["2026-09-02"]["identity_complete"] = False
    table["2026-09-03"]["is_backfill"] = True
    table["2026-09-04"]["official"] = 2.0
    table["2026-09-05"]["display_policy_version"] = "display_policy_v2"
    del baselines["A"]["2026-09-06"]
    report = replay.candidate_comparisons(baselines, {"A": {"convertible_mix": table}})
    row = report["A"]["convertible_mix"]
    assert row["dates"] == ["2026-09-07", "2026-09-08"]
    assert row["paired_days"] == 2
    assert row["baseline"]["mae"] == 0.5
    assert row["candidate"]["mae"] == 0.1
    assert row["gain_pp"] == pytest.approx(0.4)
    assert row["diagnostic_checkpoints"] == {"5": False, "10": False, "20": False}
    assert row["role"] == "diagnostic_only_not_a_promotion_gate"


def test_candidate_comparison_does_not_join_noncontiguous_identity_reappearance():
    table = {f"2026-09-{day:02d}": {
        "official": 0.0, "error": 0.1, "evidence_state": state, "identity_complete": True,
        "display_policy_version": "v3", "formula_version": "f",
    } for day, state in [(1, "a"), (2, "b"), (3, "a")]}
    bases = {date: {"official": 0.0, "error": 0.2, "display_policy_version": "v3"} for date in table}
    result = replay.candidate_comparisons({"A": bases}, {"A": {"factor": table}})
    assert result["A"]["factor"]["dates"] == ["2026-09-03"]


@pytest.mark.parametrize("backfill", [False, True])
def test_unverified_new_segment_does_not_revive_previous_diagnostic(backfill):
    table = {f"2026-09-{day:02d}": {
        "official": 0.0, "error": 0.1, "evidence_state": state,
        "identity_complete": day == 1 or backfill, "is_backfill": backfill and day == 2,
        "display_policy_version": "v3", "formula_version": "f",
    } for day, state in [(1, "old_source"), (2, "new_unverified_source")]}
    bases = {date: {"official": 0.0, "error": 0.2, "display_policy_version": "v3"} for date in table}
    result = replay.candidate_comparisons({"A": bases}, {"A": {"factor": table}})
    assert result["A"]["factor"]["paired_days"] == 0


def _history(days, *, raw=9.0, display=0.2, version=None):
    if version is None:
        version = replay._DISPLAY_POLICY_VERSION
    return [
        {
            "date": f"2026-07-{day:02d}",
            "official": 0.1,
            "est_raw": raw + 0.1,
            "diff": raw,
            "est_display": display + 0.1,
            "diff_display": display,
            "display_status": "recorded",
            "display_policy_version": version,
        }
        for day in days
    ]


def _candidate_rows(days, *, estimate=0.2, official=0.1, version=replay._CANDIDATE_FORMULA_VERSIONS["fit"]):
    return [
        {
            "date": f"2026-07-{day:02d}",
            "est": estimate,
            "official": official,
            "diff": estimate - official,
            "formula_version": version,
        }
        for day in days
    ]


def test_baseline_is_only_current_version_diff_display_and_never_raw_diff():
    cache = {"A": {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "error_history": (
            _history([1], raw=99.0, display=0.2)
            + _history([2], raw=88.0, display=0.3, version="old_policy")
            + [{
                "date": "2026-07-03", "official": 0.1, "diff": 77.0,
                "display_status": "market_closed_removed",
                "display_policy_version": replay._DISPLAY_POLICY_VERSION,
            }]
        ),
    }}
    baselines, coverage, metadata = replay.extract_baselines(cache)
    assert set(baselines["A"]) == {"2026-07-01"}
    assert baselines["A"]["2026-07-01"]["error"] == 0.2
    assert coverage["paired_rows"] == 3
    assert coverage["display_rows_all_versions"] == 2
    assert coverage["display_rows_current_version"] == 1
    assert coverage["missing_reasons"]["market_closed_removed"] == 1
    assert metadata["A"] == {"session_family": "us", "bucket": "qdii"}


def test_bond_without_anchor_is_cn_and_shares_domestic_target_date_block():
    bond_entry = {"strategy": {"anchor": "NONE", "algo_id": "BOND"}}
    domestic_entry = {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}}
    assert replay._session_family(bond_entry, ("示例债券A",)) == "cn"
    assert replay._bucket(bond_entry, ("示例债券A",)) == "bond_fof"

    baselines = {
        code: {"2026-07-01": {"estimate": 0.2, "official": 0.1, "error": 0.1}}
        for code in ("BOND", "CN")
    }
    rows = replay.replay_policy(
        baselines,
        {},
        {
            "BOND": {"session_family": replay._session_family(bond_entry), "bucket": "bond_fof"},
            "CN": {"session_family": replay._session_family(domestic_entry), "bucket": "domestic"},
        },
        {"BOND": 0.5, "CN": 0.5},
        policy="hard_best",
    )

    assert {row["block"] for row in rows} == {"cn|2026-07-01"}
    assert replay.metric_summary(rows)["blocks"] == 1


def test_explicit_family_override_participates_in_candidate_identity():
    cache = {"Q": {
        "strategy": {"anchor": "custom_proxy", "algo_id": "INDEX"},
        "error_history": _history([1], display=0.2),
        "candidate_errors": {"fit": _candidate_rows([1])},
    }}

    without_override, _ = replay.extract_candidates(cache)
    with_override, _ = replay.extract_candidates(
        cache,
        family_overrides={"Q": "us"},
    )

    assert without_override["Q"]["fit"]["2026-07-01"]["identity_complete"] is False
    row = with_override["Q"]["fit"]["2026-07-01"]
    assert row["session_family"] == "us"
    assert row["alignment_mode"] == "us_nav_day:us_same_day"
    assert row["identity_complete"] is True


@pytest.mark.parametrize(
    ("labels", "strategy", "expected_bucket", "expected_family"),
    (
        (("中银转债增强债券A",), {"anchor": "sh000832", "algo_id": "INDEX"}, "bond_fof", "cn"),
        (("示例养老FOF",), {"anchor": "sh000300", "algo_id": "BASIC"}, "bond_fof", "cn"),
        (("全球债券QDII",), {"anchor": "NONE", "algo_id": "BOND"}, "qdii", "qdii"),
    ),
)
def test_bond_fof_bucket_uses_names_but_keeps_overseas_precedence(
    labels, strategy, expected_bucket, expected_family,
):
    entry = {"strategy": strategy}
    assert replay._bucket(entry, labels) == expected_bucket
    assert replay._session_family(entry, labels) == expected_family


def test_valid_display_baseline_does_not_depend_on_raw_diff_field():
    cache = {"A": {"error_history": [{
        "date": "2026-07-01",
        "official": 0.1,
        "diff": "corrupt-raw-must-not-be-read",
        "est_display": 0.3,
        "diff_display": 0.2,
        "display_policy_version": replay._DISPLAY_POLICY_VERSION,
    }]}}

    baselines, coverage, _ = replay.extract_baselines(cache)

    assert baselines["A"]["2026-07-01"]["error"] == 0.2
    assert coverage["paired_rows"] == 1


def test_pre_version_finite_display_row_is_grandfathered_only_to_v1():
    row = _history([1], raw=99.0, display=-0.25)[0]
    row.pop("display_policy_version")
    cache = {"A": {"error_history": [row]}}

    current, coverage, _ = replay.extract_baselines(cache)
    grandfathered, _, _ = replay.extract_baselines(
        cache, policy_version="display_policy_v1",
    )

    assert current == {}
    assert grandfathered["A"]["2026-07-01"]["error"] == -0.25
    assert coverage["version_counts"] == {"display_policy_v1": 1}


def test_candidate_sources_stay_in_own_tables_and_hybrid_is_excluded():
    holding = {
        "date": "2026-07-01", "basket_nav_date": "2026-07-01",
        "est": 0.4, "official": 0.1, "diff": 0.3,
        "formula_version": replay.holding_basket.FORMULA_VERSION,
    }
    cache = {"A": {
        "candidate_errors": {
            "fit": _candidate_rows([1]),
            "gsz": _candidate_rows([1], estimate=0.3, version="fundgz_gsz_v2"),
            "hybrid": _candidate_rows([1], estimate=0.25, version="hybrid_gsz_fit_fx_nav_v2"),
        },
        "model_shadow_errors": {"holding_top10": [holding]},
    }}
    factor = {"A": {"factor_pool": [
        {"date": "2026-07-01", "est": 0.15, "official": 0.1, "formula_version": "factor_v1"},
        {"date": "2026-07-02", "est": 0.16, "official": 0.1,
         "formula_version": "factor_v1", "backfill": True},
    ]}}
    candidates, meta = replay.extract_candidates(cache, {"funds": {}}, factor)
    factor_key = "factor_pool@factor_v1"
    # v1.16.0:gsz 已退役,缓存里它的运行时旧表不再读(长周期账本里已有的 gsz 行仍可回放)
    assert set(candidates["A"]) == {"fit", "holding_top10", factor_key}
    assert "2026-07-02" not in candidates["A"][factor_key]
    assert meta["hybrid_rows_excluded_as_derived"] == 1
    assert (
        meta["candidate_contracts"]["fit"]["independence_group"]
        == meta["candidate_contracts"][factor_key]["independence_group"]
        == "market_fx_model"
    )


def test_holding_amp_forward_rows_are_variants_of_one_family():
    holding = {
        "date": "2026-07-01",
        "basket_nav_date": "2026-07-01",
        "basket_fingerprint": "basket-a",
        "est": 0.2,
        "official": 0.1,
        "diff": 0.1,
        "formula_version": replay.holding_basket.FORMULA_VERSION,
        "amp_beta": 2.5,
        "est_amp": 0.5,
        "diff_amp": 0.4,
    }
    cache = {
        "017730": {
            "model_shadow_errors": {replay.holding_basket.MODEL_NAME: [holding]},
        },
    }

    candidates, _meta = replay.extract_candidates(cache, {"funds": {}}, {})

    assert set(candidates["017730"]) == {
        replay.holding_basket.MODEL_NAME,
        replay.holding_basket.AMP_MODEL_NAME,
    }
    amp = candidates["017730"][replay.holding_basket.AMP_MODEL_NAME]["2026-07-01"]
    raw = candidates["017730"][replay.holding_basket.MODEL_NAME]["2026-07-01"]
    assert raw["candidate_family"] == amp["candidate_family"] == "holding"
    assert amp["estimate"] == pytest.approx(0.5)
    assert amp["formula_version"] == replay.holding_basket.AMP_FORMULA_VERSION
    predicted = replay.forward_candidate_predictions(candidates)
    assert predicted["017730"][replay.holding_basket.AMP_MODEL_NAME]["2026-07-01"][
        "calibration"
    ] == "identity"


def test_schema_v2_backfill_row_never_enters_forward_candidate_tables():
    row = _observation(
        code="Q",
        candidate="gsz",
        formula_version="fundgz_gsz_v2",
        target_nav_date="2026-07-01",
        estimate=0.2,
        capture_phase=replay.evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="us",
        eligible=True,
        display_policy_version=replay._DISPLAY_POLICY_VERSION,
        is_backfill=True,
        captured_at="2026-07-01T20:00:00Z",
    )
    row.update({
        "official": 0.1,
        "diff": 0.1,
        "paired_at": "2026-07-02T20:00:00Z",
    })

    candidates, meta = replay.extract_candidates(
        {}, {"funds": {"Q": {"pending": [], "paired": [row]}}}, {},
    )

    assert candidates == {}
    assert meta["ledger_backfill_rows_excluded"] == 1


def test_fixed_income_ledger_rows_are_visible_but_cannot_change_qdii_only_policy():
    code = "BOND"
    cache = {code: {
        "strategy": {"anchor": "NONE", "algo_id": "BOND"},
        "error_history": _history(range(1, 11), display=0.2),
    }}
    paired = []
    for day in range(1, 11):
        date_s = f"2026-07-{day:02d}"
        row = _observation(
            code=code,
            candidate="bond_mean_current",
            candidate_family="fixed_income",
            candidate_variant="bond_mean_runtime_response_v1",
            formula_version="bond_mean_runtime_nav_response_v1",
            candidate_identity="fixed-income-formula-v1:locked",
            alignment_mode="same_target_nav_date",
            basket_fingerprint="bond-mean-window-v1:locked",
            source_fingerprint="bond-mean-source-v1:locked",
            input_lineage=("official_nav_history", "runtime_response_mean"),
            target_nav_date=date_s,
            estimate=0.11,
            capture_phase=replay.evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
            session_family="cn",
            eligible=True,
            display_policy_version=replay._DISPLAY_POLICY_VERSION,
            captured_at=f"{date_s}T08:00:00Z",
        )
        row.update({
            "official": 0.1,
            "diff": 0.01,
            "paired_at": f"{date_s}T12:00:00Z",
        })
        paired.append(row)

    candidates, meta = replay.extract_candidates(
        cache,
        {"funds": {code: {"pending": [], "paired": paired}}},
        {},
    )
    table_key = "bond_mean_runtime_response_v1"
    assert set(candidates[code]) == {table_key}
    assert meta["candidate_contracts"][table_key] == {
        "candidate_family": "fixed_income",
        "candidate_variant": "bond_mean_runtime_response_v1",
        "input_lineage": ["official_nav_history", "runtime_response_mean"],
        "independence_group": "fixed_income_market_model",
        "formal_identity_rows": 10,
        "unverified_identity_rows": 0,
    }

    baselines, _coverage, metadata = replay.extract_baselines(cache)
    predictions = replay.forward_candidate_predictions(candidates)
    rows = replay.replay_policy(
        baselines,
        predictions,
        metadata,
        {code: 1.0},
        policy="hard_best",
        candidate_scope_codes={code},
    )
    assert rows
    assert all(row["fallback"] for row in rows)
    assert all(row["policy_error"] == row["baseline_error"] for row in rows)
    assert all(row["candidate_weights"] == {} for row in rows)


def test_factor_v1_identity_is_reconstructed_from_mode_basket_display_and_fund_session():
    cache = {"Q": {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "error_history": _history([1], display=0.2),
    }}
    factor = {"Q": {"factor_pool": [{
        "date": "2026-07-01",
        "est": 0.2,
        "official": 0.1,
        "formula_version": "factor_pool_mix_beta1_cny_v1",
        "mode": "same",
        "weights": {"nasdaq": 0.6, "semiconductor": 0.4},
        "recorded_at": "2026-07-02",
    }]}}

    candidates, _meta = replay.extract_candidates(cache, {"funds": {}}, factor)
    key = "factor_pool@factor_pool_mix_beta1_cny_v1"
    row = candidates["Q"][key]["2026-07-01"]

    assert row["identity_complete"] is True
    assert row["session_family"] == "us"
    assert row["alignment_mode"] == "factor_mode:same"
    assert row["basket_fingerprint"].startswith("factor-basket-v1:")


def test_factor_v1_v2_tables_are_parallel_variants_of_one_family():
    cache = {"Q": {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "error_history": _history([1], display=0.2),
    }}
    common = {
        "date": "2026-07-01",
        "est": 0.2,
        "official": 0.1,
        "mode": "same",
        "recorded_at": "2026-07-02",
    }
    factor = {"Q": {
        "factor_pool": [{
            **common,
            "formula_version": "factor_pool_mix_beta1_cny_v1",
            "weights": {"soxx": 0.4, "qqq": 0.4, "hstech": 0.2},
        }],
        "factor_pool_v2": [{
            **common,
            "est": 0.15,
            "formula_version": "factor_pool_mix_beta_multi_cny_v2",
            "betas": {"soxx": 0.7, "qqq": 0.3, "hstech": 0.1},
            "factor_keys": ["soxx", "qqq", "hstech"],
            "basket_fingerprint": "factor-basket-v1:locked",
            "source_fingerprint": "factor-source-v1:locked",
            "candidate_identity": "factor_pool:factor_pool_mix_beta_multi_cny_v2",
        }],
    }}

    candidates, _meta = replay.extract_candidates(cache, {"funds": {}}, factor)
    v1_key = "factor_pool@factor_pool_mix_beta1_cny_v1"
    v2_key = "factor_pool@factor_pool_mix_beta_multi_cny_v2"
    assert set(candidates["Q"]) == {v1_key, v2_key}
    assert candidates["Q"][v1_key]["2026-07-01"]["candidate_family"] == "factor"
    assert candidates["Q"][v2_key]["2026-07-01"]["candidate_family"] == "factor"
    assert candidates["Q"][v1_key]["2026-07-01"]["candidate_variant"] != candidates[
        "Q"
    ][v2_key]["2026-07-01"]["candidate_variant"]
    assert candidates["Q"][v2_key]["2026-07-01"]["estimate"] == pytest.approx(0.15)


def test_factor_basket_fingerprint_tracks_universe_but_not_daily_beta_values():
    cache = {"Q": {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "error_history": _history([1, 2, 3], display=0.2),
    }}
    factor = {"Q": {"factor_pool": [
        {
            "date": "2026-07-01", "est": 0.2, "official": 0.1,
            "formula_version": "factor_pool_mix_beta1_cny_v1", "mode": "same",
            "weights": {"nasdaq": 0.6, "semiconductor": 0.4},
        },
        {
            "date": "2026-07-02", "est": 0.2, "official": 0.1,
            "formula_version": "factor_pool_mix_beta1_cny_v1", "mode": "same",
            "weights": {"nasdaq": 0.2, "semiconductor": 0.8},
        },
        {
            "date": "2026-07-03", "est": 0.2, "official": 0.1,
            "formula_version": "factor_pool_mix_beta1_cny_v1", "mode": "same",
            "weights": {"nasdaq": 0.2, "healthcare": 0.8},
        },
    ]}}

    candidates, _meta = replay.extract_candidates(cache, {"funds": {}}, factor)
    rows = candidates["Q"]["factor_pool@factor_pool_mix_beta1_cny_v1"]

    assert rows["2026-07-01"]["basket_fingerprint"] == rows["2026-07-02"][
        "basket_fingerprint"
    ]
    assert rows["2026-07-03"]["basket_fingerprint"] != rows["2026-07-02"][
        "basket_fingerprint"
    ]


def test_read_only_replay_grandfather_does_not_follow_future_formula_bump(monkeypatch):
    old_version = replay._CANDIDATE_FORMULA_GRANDFATHER_VERSIONS["fit"]
    assert old_version != replay._CANDIDATE_FORMULA_VERSIONS["fit"]
    monkeypatch.setitem(
        replay._CANDIDATE_FORMULA_VERSIONS,
        "fit",
        "fit_fx_nav_v3_future_test",
    )
    cache = {"A": {"candidate_errors": {"fit": _candidate_rows([1])}}}
    cache["A"]["candidate_errors"]["fit"][0].pop("formula_version")

    candidates, _ = replay.extract_candidates(cache)

    assert candidates == {}


def test_same_source_duplicate_date_uses_later_row_but_ledger_cannot_override_cache():
    first = _candidate_rows([1], estimate=0.2)[0]
    later = _candidate_rows([1], estimate=0.4)[0]
    cache = {"A": {"candidate_errors": {"fit": [first, later]}}}
    ledger = {"funds": {"A": {"paired": [{
        "target_nav_date": "2026-07-01",
        "candidate": "fit",
        "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        "estimate": 9.0,
        "official": 0.1,
        "capture_phase": "session_closed",
        "session_family": "us",
        "eligible": True,
    }]}}}

    candidates, _ = replay.extract_candidates(cache, ledger, {})

    assert candidates["A"]["fit"]["2026-07-01"]["estimate"] == 0.4


def test_runtime_ledger_overlap_counts_unique_evidence_once():
    runtime = _candidate_rows([1], estimate=0.4)[0]
    cache = {"A": {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "candidate_errors": {"fit": [runtime]},
    }}
    ledger = {"funds": {"A": {"paired": [{
        "target_nav_date": "2026-07-01",
        "candidate": "fit",
        "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        "candidate_identity": "anchor:usNDX",
        "estimate": 9.0,
        "official": 0.1,
        "capture_phase": "session_closed",
        "session_family": "us",
        "eligible": True,
    }]}}}

    candidates, meta = replay.extract_candidates(cache, ledger, {})
    row = candidates["A"]["fit"]["2026-07-01"]

    assert row["estimate"] == 0.4  # runtime numeric evidence remains authoritative
    assert row["session_family"] == "us"
    assert meta["versions"] == {"fit": {replay._CANDIDATE_FORMULA_VERSIONS["fit"]: 1}}
    assert meta["ledger_overlap_rows"] == 1
    assert meta["ledger_overlap_session_family_enriched"] == 0
    assert meta["ledger_overlap_family_conflicts"] == 0
    # Both hand-built pre-v2 sources lack a verifiable display identity. They de-duplicate
    # for diagnostics but remain explicitly ineligible for formal family selection.
    assert row["identity_complete"] is False
    assert meta["ledger_overlap_evidence_state_mismatches"] == 0


def test_schema_v2_ledger_overlap_matches_runtime_identity_without_duplication():
    cache = {"A": {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "error_history": _history([1], display=0.3),
        "candidate_errors": {"fit": [_candidate_rows([1], estimate=0.4)[0]]},
    }}
    paired = _observation(
        code="A",
        candidate="fit",
        formula_version=replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        candidate_identity="anchor:usNDX",
        target_nav_date="2026-07-01",
        estimate=9.0,
        capture_phase=replay.evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="us",
        eligible=True,
        display_policy_version=replay._DISPLAY_POLICY_VERSION,
        captured_at="2026-07-01T20:00:00Z",
    )
    paired.update({
        "official": 0.1,
        "diff": 8.9,
        "paired_at": "2026-07-02T20:00:00Z",
    })

    candidates, meta = replay.extract_candidates(
        cache,
        {"funds": {"A": {"pending": [], "paired": [paired]}}},
        {},
    )

    assert candidates["A"]["fit"]["2026-07-01"]["estimate"] == 0.4
    assert candidates["A"]["fit"]["2026-07-01"]["identity_complete"] is True
    assert meta["ledger_overlap_rows"] == 1
    assert meta["ledger_overlap_evidence_state_mismatches"] == 0
    assert meta["versions"] == {"fit": {replay._CANDIDATE_FORMULA_VERSIONS["fit"]: 1}}


def test_cn_proxy_qdii_producer_and_replay_share_target_identity():
    from core.engine.monitor import LiveMonitorEngine

    strategy = {"anchor": "sh513100", "algo_id": "INDEX"}
    labels = {"Q": ("示例纳斯达克100(QDII)",)}
    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    eng._collect_replay_observations(
        code="Q",
        entry={},
        strat=strategy,
        name=labels["Q"][0],
        target_date="20260701",
        candidate_rates={"fit": 0.2},
        shadow_rates={},
        model_shadow_snap={},
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={},
    )
    paired = eng._cycle_replay_observations[0][1]
    paired.update({
        "official": 0.1,
        "diff": 0.1,
        "paired_at": "2026-07-02T20:00:00Z",
    })

    candidates, meta = replay.extract_candidates(
        {"Q": {"strategy": strategy}},
        {"funds": {"Q": {"pending": [], "paired": [paired]}}},
        {},
        fund_labels=labels,
    )

    row = candidates["Q"]["fit"]["2026-07-01"]
    assert row["session_family"] == "us"
    assert row["alignment_mode"] == "us_nav_day:us_same_day"
    assert meta["ledger_rows_excluded_by_target_identity_mismatch"] == 0


def test_formal_ledger_row_with_quote_venue_as_target_identity_is_excluded():
    paired = _observation(
        code="Q",
        candidate="fit",
        formula_version=replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        candidate_identity="anchor:sh513100",
        alignment_mode="same_target_nav_date",
        target_nav_date="2026-07-01",
        estimate=0.2,
        capture_phase=replay.evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="cn",
        eligible=True,
        display_policy_version=replay._DISPLAY_POLICY_VERSION,
        captured_at="2026-07-01T20:00:00Z",
    )
    paired.update({
        "official": 0.1,
        "diff": 0.1,
        "paired_at": "2026-07-02T20:00:00Z",
    })

    candidates, meta = replay.extract_candidates(
        {"Q": {"strategy": {"anchor": "sh513100", "algo_id": "INDEX"}}},
        {"funds": {"Q": {"pending": [], "paired": [paired]}}},
        {},
        fund_labels={"Q": ("示例纳斯达克100(QDII)",)},
    )

    assert candidates == {}
    assert meta["ledger_rows_excluded_by_target_identity_mismatch"] == 1


def test_overlap_family_enrichment_also_completes_identity():
    common = {
        "date": "2026-07-01",
        "est": 0.2,
        "official": 0.1,
        "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        "candidate_family": "fit",
        "candidate_variant": "fit",
        "candidate_identity": "anchor:usNDX",
        "alignment_mode": "us_nav_day:us_next_day",
        "basket_fingerprint": "none",
        "source_fingerprint": "anchor:usNDX:runtime_quote",
        "display_policy_version": replay._DISPLAY_POLICY_VERSION,
    }
    candidates = {}
    replay._put_candidate(
        candidates,
        "Q",
        "fit",
        {**common, "session_family": "", "identity_complete": False},
    )
    status = replay._put_candidate(
        candidates,
        "Q",
        "fit",
        {**common, "session_family": "us", "identity_complete": True},
        prefer_existing=True,
    )

    row = candidates["Q"]["fit"]["2026-07-01"]
    assert status == "overlap_family_enriched"
    assert row["session_family"] == "us"
    assert row["identity_complete"] is True
    assert json.loads(row["evidence_state"])["session_family"] == "us", "补上的归属同步进样本段身份"


# ── 官方证据改了市场归属:旧样本不并入新归属,累计重新起算(v1.16.0) ─────────────

GRID_CODE = "028663"
GRID_STRATEGY = {"anchor": "sh561380", "algo_id": "INDEX", "desc": "国泰恒生A股电网设备ETF跟踪"}
GRID_LABELS = {GRID_CODE: ("广发恒生A股电网设备ETF发起式联接C",)}
GRID_OFFICIAL = {"ftype": "指数型-股票", "index_name": "恒生A股电网设备指数", "holdings": {"stocks": []}}


@pytest.fixture
def official_profile(tmp_path):
    """把正式分类资料指到 tmp(与脚本同一个入口 use_data_dir);返回写文件的函数 ``{代码: 正式资料}``。"""
    from core.valuation import market_facts, profile

    def write(funds):
        payload = {"schema": 1, "updated_at": "2026-11-17T00:00:00Z", "rules": profile.RULES_VERSION, "funds": {
            code: {"name": code, "facts": body, "fetched_at": "", "allocation_fetched_at": "", "classified_on": "",
                   "result": {"decision": profile.DECISION_PENDING, "dims": {}}} for code, body in funds.items()}}
        (tmp_path / "valuation_profile.json").write_text(json.dumps(payload), encoding="utf-8")
        market_facts._reset_cache()

    market_facts._reset_cache()
    with market_facts.use_data_dir(tmp_path):
        yield write
    market_facts._reset_cache()


def _grid_cache(days):
    return {GRID_CODE: {
        "strategy": GRID_STRATEGY,
        "error_history": _history(days, display=0.3),
        "candidate_errors": {"fit": _candidate_rows(days, estimate=0.4)},
    }}


def _grid_paired(day, family):
    row = _observation(
        code=GRID_CODE,
        candidate="fit",
        formula_version=replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        candidate_identity="anchor:sh561380",
        target_nav_date=f"2026-07-{day:02d}",
        estimate=0.4,
        capture_phase=replay.evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family=family,
        eligible=True,
        display_policy_version=replay._DISPLAY_POLICY_VERSION,
        captured_at=f"2026-07-{day:02d}T08:00:00Z",
    )
    row.update({"official": 0.1, "diff": 0.3, "paired_at": f"2026-07-{day:02d}T14:00:00Z"})
    return row


def test_runtime_rows_of_a_reattributed_fund_do_not_join_the_new_market(official_profile):
    """运行缓存里的旧样本不带采样时的归属:官方证据把港股改成 A 股后,它们只作诊断,不算进 A 股。"""
    cache = _grid_cache([1, 2, 3])

    before, meta_before = replay.extract_candidates(cache, {"funds": {}}, {}, fund_labels=GRID_LABELS)
    official_profile({GRID_CODE: GRID_OFFICIAL})
    after, meta_after = replay.extract_candidates(cache, {"funds": {}}, {}, fund_labels=GRID_LABELS)

    assert {row["session_family"] for row in before[GRID_CODE]["fit"].values()} == {"hk"}
    assert all(row["identity_complete"] is True for row in before[GRID_CODE]["fit"].values())
    assert meta_before["runtime_rows_without_capture_family"] == 0
    assert meta_before["official_reattributed_funds"] == {}

    assert {row["session_family"] for row in after[GRID_CODE]["fit"].values()} == {""}
    assert all(row["identity_complete"] is False for row in after[GRID_CODE]["fit"].values())
    assert meta_after["runtime_rows_without_capture_family"] == 3
    assert meta_after["official_reattributed_funds"] == {
        GRID_CODE: {"keyword_family": "hk", "official_family": "cn"},
    }
    clock = replay._active_contract_clock(after, {GRID_CODE})
    assert clock["evaluation_start_target_date"] is None, "新归属下还没有样本,累计尚未开始"


def test_reattributed_fund_restarts_its_lifecycle_at_the_first_new_market_sample(official_profile):
    """纠正后重新累计:旧归属的账本行被排除,只有账本逐日作证的新归属样本进正式段,累计从它起算。"""
    cache = _grid_cache([1, 2, 3, 4])
    old_ledger = {"funds": {GRID_CODE: {"pending": [], "paired": [
        _grid_paired(1, "hk"), _grid_paired(2, "hk"),
    ]}}}
    new_ledger = {"funds": {GRID_CODE: {"pending": [], "paired": [
        _grid_paired(1, "hk"), _grid_paired(2, "hk"), _grid_paired(3, "cn"), _grid_paired(4, "cn"),
    ]}}}

    before, _ = replay.extract_candidates(cache, old_ledger, {}, fund_labels=GRID_LABELS)
    old_clock = replay._active_contract_clock(before, {GRID_CODE})
    official_profile({GRID_CODE: GRID_OFFICIAL})
    after, meta = replay.extract_candidates(cache, new_ledger, {}, fund_labels=GRID_LABELS)
    new_clock = replay._active_contract_clock(after, {GRID_CODE})

    table = after[GRID_CODE]["fit"]
    assert {day: table[f"2026-07-{day:02d}"]["session_family"] for day in (1, 2, 3, 4)} == {
        1: "", 2: "", 3: "cn", 4: "cn",
    }
    assert [table[f"2026-07-{day:02d}"]["identity_complete"] for day in (1, 2, 3, 4)] == [
        False, False, True, True,
    ]
    assert table["2026-07-03"]["estimate"] == 0.4, "数值仍以运行缓存为准"
    assert table["2026-07-02"]["evidence_state"] != table["2026-07-03"]["evidence_state"]
    assert meta["ledger_rows_excluded_by_target_identity_mismatch"] == 2
    assert meta["runtime_rows_without_capture_family"] == 2
    assert old_clock["evaluation_start_target_date"] == "2026-07-01"
    assert new_clock["evaluation_start_target_date"] == "2026-07-03"
    assert old_clock["candidate_contract_fingerprint"] != new_clock["candidate_contract_fingerprint"]


def test_same_day_rows_under_both_markets_prove_nothing(official_profile):
    """切换当天账本里新旧归属各有一行:这一天的运行缓存样本归属说不清,只作诊断。"""
    official_profile({GRID_CODE: GRID_OFFICIAL})
    ledger = {"funds": {GRID_CODE: {"pending": [], "paired": [_grid_paired(1, "hk"), _grid_paired(1, "cn")]}}}

    candidates, _ = replay.extract_candidates(_grid_cache([1]), ledger, {}, fund_labels=GRID_LABELS)

    row = candidates[GRID_CODE]["fit"]["2026-07-01"]
    assert (row["session_family"], row["identity_complete"]) == ("", False)


def _holding_paired(code, day, family, *, candidate=None, estimate=1.8):
    """证据账本里一条正式的持仓穿透配对行(candidate 缺省 = 原始持仓穿透,也可给放大变体)。"""
    basket = replay.holding_basket
    candidate = candidate or basket.MODEL_NAME
    version = basket.AMP_FORMULA_VERSION if candidate == basket.AMP_MODEL_NAME else basket.FORMULA_VERSION
    row = _observation(
        code=code,
        candidate=candidate,
        formula_version=version,
        candidate_identity="basket:basket-v1",
        alignment_mode=replay.evidence_ledger.holding_alignment_mode_for(code),
        basket_fingerprint="basket-v1",
        source_fingerprint="holding_disclosure:basket-v1",
        target_nav_date=f"2026-07-{day:02d}",
        estimate=estimate,
        capture_phase=replay.evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family=family,
        eligible=True,
        display_policy_version=replay._DISPLAY_POLICY_VERSION,
        captured_at=f"2026-07-{day:02d}T08:00:00Z",
    )
    row.update({"official": 0.1, "diff": estimate - 0.1, "paired_at": f"2026-07-{day:02d}T14:00:00Z"})
    return row


def test_unprovable_holding_rows_are_not_recertified_by_the_ledger_overlap(official_profile):
    """复审 B:同一净值日账本里新旧归属各有一条正式持仓行时,运行缓存的持仓样本归属说不清。
    持仓的对齐方式不随归属变,它本来能通过重叠比较、被新归属的账本行补成正式样本(数值却还是
    说不清归属的那份)——必须挡住;放大变体同样。"""
    basket = replay.holding_basket
    code = sorted(basket.AMP_OBSERVE_CODES)[0]
    labels = {code: GRID_LABELS[GRID_CODE]}
    official_profile({code: GRID_OFFICIAL})
    cache = {code: {
        "strategy": GRID_STRATEGY,
        "error_history": _history([1, 2], display=0.3),
        "model_shadow_errors": {basket.MODEL_NAME: [
            {"date": f"2026-07-{day:02d}", "basket_nav_date": f"2026-07-{day:02d}", "est": 0.2, "est_amp": 0.25,
             "official": 0.1, "formula_version": basket.FORMULA_VERSION, "basket_fingerprint": "basket-v1"}
            for day in (1, 2)
        ]},
    }}
    ledger = {"funds": {code: {"pending": [], "paired": [
        _holding_paired(code, 1, "hk"), _holding_paired(code, 1, "cn"),
        _holding_paired(code, 1, "hk", candidate=basket.AMP_MODEL_NAME),
        _holding_paired(code, 1, "cn", candidate=basket.AMP_MODEL_NAME),
        _holding_paired(code, 2, "cn"), _holding_paired(code, 2, "cn", candidate=basket.AMP_MODEL_NAME),
    ]}}}

    candidates, meta = replay.extract_candidates(cache, ledger, {}, fund_labels=labels)

    for key in (basket.MODEL_NAME, basket.AMP_MODEL_NAME):
        conflict, proven = candidates[code][key]["2026-07-01"], candidates[code][key]["2026-07-02"]
        assert (conflict["session_family"], conflict["identity_complete"]) == ("", False), key
        assert conflict["capture_family_unverified"] is True
        assert conflict["estimate"] in (0.2, 0.25), "仍是运行缓存那份数值,只作诊断"
        assert (proven["session_family"], proven["identity_complete"]) == ("cn", True), key
        assert proven["capture_family_unverified"] is False
    assert meta["ledger_rows_excluded_by_target_identity_mismatch"] == 2, "旧归属的两条账本行"
    assert meta["ledger_overlap_capture_family_unverified"] == 2, "新归属的两条账本行没有把说不清的样本补成正式"
    assert meta["ledger_overlap_session_family_enriched"] == 0
    raw = candidates[code][basket.MODEL_NAME]
    assert raw["2026-07-01"]["evidence_state"] != raw["2026-07-02"]["evidence_state"], "两天不在同一个样本段"


def test_ordinary_missing_family_can_still_be_supplied_by_the_ledger():
    """「普通的缺归属」(没有被判成说不清)照旧可以由账本重叠行补上——只挡已经判过的那一种。"""
    common = {
        "date": "2026-07-01", "est": 0.2, "official": 0.1,
        "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        "candidate_family": "fit", "candidate_variant": "fit", "candidate_identity": "anchor:usNDX",
        "alignment_mode": "us_nav_day:us_next_day", "basket_fingerprint": "none",
        "source_fingerprint": "anchor:usNDX:runtime_quote",
        "display_policy_version": replay._DISPLAY_POLICY_VERSION,
    }
    incoming = {**common, "session_family": "us", "identity_complete": True}
    plain, judged = {}, {}
    replay._put_candidate(plain, "Q", "fit", {**common, "session_family": ""})
    replay._put_candidate(judged, "Q", "fit", {**common, "session_family": "", "capture_family_unverified": True,
                                               "identity_complete": True})
    assert judged["Q"]["fit"]["2026-07-01"]["identity_complete"] is False, "显式写了完整也不算"
    assert replay._put_candidate(plain, "Q", "fit", incoming, prefer_existing=True) == "overlap_family_enriched"
    assert replay._put_candidate(judged, "Q", "fit", incoming, prefer_existing=True) \
        == "overlap_capture_family_unverified"
    assert plain["Q"]["fit"]["2026-07-01"]["identity_complete"] is True
    assert (judged["Q"]["fit"]["2026-07-01"]["session_family"], judged["Q"]["fit"]["2026-07-01"]["identity_complete"]) \
        == ("", False)


def test_holding_and_factor_rows_follow_the_same_capture_time_rule(official_profile):
    official_profile({GRID_CODE: GRID_OFFICIAL})
    holding = {
        "est": 0.2, "official": 0.1, "formula_version": replay.holding_basket.FORMULA_VERSION,
        "basket_fingerprint": "basket-v1",
    }
    cache = {GRID_CODE: {
        "strategy": GRID_STRATEGY,
        "error_history": _history([1, 2], display=0.3),
        "model_shadow_errors": {replay.holding_basket.MODEL_NAME: [
            {**holding, "date": "2026-07-01", "basket_nav_date": "2026-07-01"},
            {**holding, "date": "2026-07-02", "basket_nav_date": "2026-07-02"},
        ]},
    }}
    factor = {GRID_CODE: {"factor_pool": [
        {"date": f"2026-07-{day:02d}", "est": 0.2, "official": 0.1,
         "formula_version": "factor_pool_mix_beta1_cny_v1", "mode": "same",
         "weights": {"grid": 1.0}, "recorded_at": f"2026-07-{day:02d}"}
        for day in (1, 2)
    ]}}
    ledger = {"funds": {GRID_CODE: {"pending": [], "paired": [_grid_paired(2, "cn")]}}}

    candidates, meta = replay.extract_candidates(cache, ledger, factor, fund_labels=GRID_LABELS)

    for key in (replay.holding_basket.MODEL_NAME, "factor_pool@factor_pool_mix_beta1_cny_v1"):
        table = candidates[GRID_CODE][key]
        assert table["2026-07-01"]["session_family"] == "", key
        assert table["2026-07-01"]["identity_complete"] is False, key
        assert table["2026-07-02"]["session_family"] == "cn", "同一只基金同一净值日的账本行作证"
    assert meta["runtime_rows_without_capture_family"] == 2


def test_funds_whose_market_was_not_changed_keep_their_runtime_rows(official_profile):
    """官方证据与原判定一致的基金(绝大多数)、以及命令行指定了归属的基金,和改动前一样。"""
    official_profile({
        GRID_CODE: GRID_OFFICIAL,
        "A": {"ftype": "指数型-股票", "index_name": "沪深300指数", "holdings": {"stocks": []}},
    })
    cache = {
        **_grid_cache([1]),
        "A": {
            "strategy": {"anchor": "sh510300", "algo_id": "INDEX"},
            "error_history": _history([1], display=0.3),
            "candidate_errors": {"fit": _candidate_rows([1], estimate=0.4)},
        },
    }

    candidates, meta = replay.extract_candidates(
        cache, {"funds": {}}, {}, fund_labels=GRID_LABELS, family_overrides={GRID_CODE: "hk"},
    )

    assert candidates["A"]["fit"]["2026-07-01"]["session_family"] == "cn"
    assert candidates["A"]["fit"]["2026-07-01"]["identity_complete"] is True
    assert candidates[GRID_CODE]["fit"]["2026-07-01"]["session_family"] == "hk"
    assert meta["runtime_rows_without_capture_family"] == 0
    assert meta["official_reattributed_funds"] == {}


def test_report_uses_the_official_evidence_of_its_own_data_dir(tmp_path, monkeypatch):
    """指定数据目录的回放只认那个目录里的官方证据:进程默认目录指向别处(没有资料)也不影响结论。"""
    from core.valuation import market_facts, profile

    elsewhere, offline = tmp_path / "elsewhere", tmp_path / "offline"
    elsewhere.mkdir()
    offline.mkdir()
    (offline / "valuation_profile.json").write_text(json.dumps({
        "schema": 1, "updated_at": "2026-11-17T00:00:00Z", "rules": profile.RULES_VERSION, "funds": {GRID_CODE: {
            "name": GRID_CODE, "facts": GRID_OFFICIAL, "fetched_at": "", "allocation_fetched_at": "",
            "classified_on": "", "result": {"decision": profile.DECISION_PENDING, "dims": {}}}},
    }), encoding="utf-8")
    monkeypatch.setattr(market_facts.config, "DATA_DIR", elsewhere)
    market_facts._reset_cache()
    cache = {GRID_CODE: {"actual": {"nav": "1"}, **_grid_cache(range(1, 11))[GRID_CODE]}}

    def family(data_dir):
        report = replay.build_report(
            cache, {"_schema_version": 1, "funds": {}}, {},
            explicit_weights={GRID_CODE: 1.0}, data_dir=data_dir, bootstrap_iterations=0,
        )
        return report["fund_classification"][GRID_CODE]["session_family"]

    try:
        assert family(elsewhere) == "hk"
        assert family(offline) == "cn"
        assert market_facts.lookup(GRID_CODE) is None, "出了报告,进程默认目录照旧"
    finally:
        market_facts._reset_cache()


def test_market_family_is_part_of_the_segment_identity():
    common = {
        "date": "2026-07-01", "est": 0.2, "official": 0.1,
        "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        "candidate_family": "fit", "candidate_variant": "fit",
        "candidate_identity": "anchor:sh561380", "alignment_mode": "same_target_nav_date",
        "basket_fingerprint": "none", "source_fingerprint": "anchor:sh561380:runtime_quote",
        "display_policy_version": replay._DISPLAY_POLICY_VERSION,
    }
    out = {}
    replay._put_candidate(out, "X", "fit", {**common, "session_family": "hk"})
    replay._put_candidate(out, "Y", "fit", {**common, "session_family": "cn"})
    hk, cn = out["X"]["fit"]["2026-07-01"], out["Y"]["fit"]["2026-07-01"]

    assert hk["alignment_mode"] == cn["alignment_mode"], "港股与 A 股的日期对齐方式相同,靠归属本身区分"
    assert hk["evidence_core"] == cn["evidence_core"]
    assert hk["evidence_state"] != cn["evidence_state"]


def test_runtime_ledger_overlap_never_enriches_across_evidence_state_change():
    runtime = _candidate_rows([1], estimate=0.4)[0]
    cache = {"A": {
        "strategy": {"anchor": "usNEW", "algo_id": "INDEX"},
        "candidate_errors": {"fit": [runtime]},
    }}
    ledger = {"funds": {"A": {"paired": [{
        "target_nav_date": "2026-07-01",
        "candidate": "fit",
        "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        "candidate_identity": "anchor:usOLD",
        "estimate": 0.4,
        "official": 0.1,
        "capture_phase": "session_closed",
        "session_family": "us",
        "eligible": True,
    }]}}}

    candidates, meta = replay.extract_candidates(cache, ledger, {})

    assert candidates["A"]["fit"]["2026-07-01"]["session_family"] == "us"
    assert meta["ledger_overlap_evidence_state_mismatches"] == 1
    assert meta["ledger_overlap_evidence_state_mismatches"] == 1


def test_unknown_ledger_family_never_overrides_resolved_fund_classification():
    cache = {"A": {
        "strategy": {"anchor": "sh000300", "algo_id": "INDEX"},
        "candidate_errors": {"fit": _candidate_rows([1])},
    }}
    ledger = {"funds": {"A": {"paired": [{
        "target_nav_date": "2026-07-01",
        "candidate": "fit",
        "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
        "candidate_identity": "anchor:sh000300",
        "estimate": 0.2,
        "official": 0.1,
        "capture_phase": "session_closed",
        "session_family": "unknown",
        "eligible": True,
    }]}}}

    candidates, meta = replay.extract_candidates(cache, ledger, {})
    predictions = replay.forward_candidate_predictions(candidates)
    rows = replay.replay_policy(
        {"A": {"2026-07-01": {"estimate": 0.2, "official": 0.1, "error": 0.1}}},
        predictions,
        {"A": {"session_family": "cn", "bucket": "domestic"}},
        {"A": 1.0},
        policy="hard_best",
    )

    assert candidates["A"]["fit"]["2026-07-01"]["session_family"] == "cn"
    assert meta["ledger_overlap_session_family_enriched"] == 0
    assert rows[0]["session_family"] == "cn"


def test_ledger_explicit_gates_allow_only_policy_rejected_holding():
    base = {
        "target_nav_date": "2026-07-01",
        "formula_version": replay.holding_basket.FORMULA_VERSION,
        "estimate": 0.4,
        "official": 0.1,
        "capture_phase": "session_closed",
        "session_family": "us",
        "eligible": False,
    }
    ledger = {"funds": {"A": {"paired": [
        {
            **base,
            "candidate": "holding_top10",
            "gate_reasons": ["runtime_wall_clock_freshness_failed", "not_runtime_candidate"],
        },
        {
            **base,
            "target_nav_date": "2026-07-02",
            "candidate": "holding_top10",
            "gate_reasons": ["missing_fx"],
        },
        {
            **base,
            "target_nav_date": "2026-07-03",
            "candidate": "fit",
            "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
            "gate_reasons": ["fx_unavailable_or_out_of_range"],
        },
        {
            **base,
            "target_nav_date": "2026-07-04",
            "candidate": "holding_top10",
            "capture_phase": "in_progress",
            "eligible": True,
            "gate_reasons": [],
        },
        {
            **base,
            "target_nav_date": "2026-07-05",
            "candidate": "holding_top10",
            "gate_reasons": ["fresh_coverage_below_threshold"],
        },
    ]}}}

    candidates, meta = replay.extract_candidates({}, ledger, {})

    assert set(candidates["A"]["holding_top10"]) == {"2026-07-01"}
    assert meta["ledger_rows_excluded_by_explicit_gate"] == 3


def test_runtime_holding_legacy_nav_date_exclusions_are_explicit():
    base = {
        "date": "2026-07-01",
        "est": 0.2,
        "official": 0.1,
        "formula_version": replay.holding_basket.FORMULA_VERSION,
        "basket_fingerprint": "basket-v1",
    }
    cache = {"A": {"model_shadow_errors": {"holding_top10": [
        {**base},
        {**base, "date": "2026-07-02", "basket_nav_date": "2026-07-01"},
        {**base, "date": "2026-07-03", "basket_nav_date": "2026-07-03"},
        {**base, "date": "2026-07-04", "basket_nav_date": "2026-07-04", "formula_version": "old"},
    ]}}}

    candidates, meta = replay.extract_candidates(cache, {"funds": {}}, {})

    assert set(candidates["A"]["holding_top10"]) == {"2026-07-03"}
    assert meta["holding_runtime_rows"] == {
        "rows_seen": 4,
        "accepted": 1,
        "excluded_formula_version": 1,
        "excluded_missing_basket_nav_date": 1,
        "excluded_basket_nav_date_mismatch": 1,
        "grandfathered_missing_fingerprint": 0,
    }


def test_report_surfaces_legacy_holding_exclusion_reason(tmp_path):
    cache = {"A": {
        "actual": {"nav": "1"},
        "error_history": _history(range(1, 11), display=0.2),
        "model_shadow_errors": {"holding_top10": [{
            "date": "2026-07-01",
            "est": 0.2,
            "official": 0.1,
            "formula_version": replay.holding_basket.FORMULA_VERSION,
            "basket_fingerprint": "basket-v1",
        }]},
    }}

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        explicit_weights={"A": 1.0},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )

    runtime = report["candidate_coverage"]["holding_top10"]["runtime_table"]
    assert runtime["rows_seen"] == 1
    assert runtime["accepted"] == 0
    assert runtime["excluded_missing_basket_nav_date"] == 1


def test_forward_beta_uses_only_strictly_earlier_dates():
    candidates = {"A": {"fit": {
        row["date"]: {
            "date": row["date"], "estimate": row["est"], "official": row["official"],
            "error": row["diff"], "formula_version": row["formula_version"],
            "session_family": "us",
        }
        for row in _candidate_rows(range(1, 11), estimate=0.2, official=0.1)
    }}}
    predicted = replay.forward_candidate_predictions(candidates)["A"]["fit"]
    assert predicted["2026-07-08"]["beta"] is None
    assert predicted["2026-07-09"]["beta"] == 0.5
    assert predicted["2026-07-09"]["estimate_calibrated"] == 0.1


def test_formula_version_change_resets_beta_and_trailing_score():
    rows = {}
    for day in range(1, 10):
        version = "fit_v1" if day <= 8 else "fit_v2"
        date = f"2026-07-{day:02d}"
        rows[date] = {
            "date": date,
            "estimate": 0.2,
            "official": 0.1,
            "error": 0.1,
            "formula_version": version,
            "session_family": "us",
        }

    predicted = replay.forward_candidate_predictions({"A": {"fit": rows}})["A"]["fit"]

    assert predicted["2026-07-08"]["beta"] is None
    assert predicted["2026-07-09"]["beta"] is None
    assert replay._trailing_mae(predicted, "2026-07-09") is None


def test_formula_version_reappearance_does_not_reuse_an_older_same_named_segment():
    rows = {}
    sequence = (["fit_v1"] * 8) + ["fit_v2"] + (["fit_v1"] * 2)
    for day, version in enumerate(sequence, start=1):
        date = f"2026-07-{day:02d}"
        rows[date] = {
            "date": date,
            "estimate": 0.2,
            "official": 0.1,
            "error": 0.1,
            "formula_version": version,
            "session_family": "us",
        }

    predicted = replay.forward_candidate_predictions({"A": {"fit": rows}})["A"]["fit"]

    assert predicted["2026-07-10"]["evidence_segment"] == 2
    assert predicted["2026-07-10"]["beta"] is None
    assert replay._trailing_mae(predicted, "2026-07-10") is None


def test_runtime_candidate_history_is_segmented_by_actual_display_policy_date():
    cache = {"A": {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "error_history": (
            _history(range(1, 9), display=0.2, version="display_policy_v1")
            + _history(range(9, 18), display=0.2, version=replay._DISPLAY_POLICY_VERSION)
        ),
        "candidate_errors": {"fit": _candidate_rows(range(1, 18))},
    }}

    candidates, _meta = replay.extract_candidates(cache, {"funds": {}}, {})
    predicted = replay.forward_candidate_predictions(candidates)["A"]["fit"]

    assert candidates["A"]["fit"]["2026-07-08"]["display_policy_version"] == (
        "display_policy_v1"
    )
    assert candidates["A"]["fit"]["2026-07-09"]["display_policy_version"] == (
        replay._DISPLAY_POLICY_VERSION
    )
    assert replay._trailing_mae(predicted, "2026-07-16") is None
    assert replay._trailing_mae(predicted, "2026-07-17") is not None


def test_fit_anchor_change_segments_long_ledger_from_active_runtime_rows():
    cache = {"A": {
        "strategy": {"anchor": "shNEW", "algo_id": "INDEX"},
        "candidate_errors": {"fit": _candidate_rows([9])},
    }}
    ledger_rows = [
        {
            "target_nav_date": f"2026-07-{day:02d}",
            "candidate": "fit",
            "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"],
            "candidate_identity": "anchor:shOLD",
            "estimate": 0.2,
            "official": 0.1,
            "capture_phase": "session_closed",
            "session_family": "cn",
            "eligible": True,
        }
        for day in range(1, 9)
    ]

    candidates, _ = replay.extract_candidates(
        cache,
        {"funds": {"A": {"paired": ledger_rows}}},
        {},
    )
    predicted = replay.forward_candidate_predictions(candidates)["A"]["fit"]

    old_state = json.loads(candidates["A"]["fit"]["2026-07-01"]["evidence_state"])
    new_state = json.loads(candidates["A"]["fit"]["2026-07-09"]["evidence_state"])
    assert old_state["candidate_identity"] == "anchor:shOLD"
    assert new_state["candidate_identity"] == "anchor:shNEW"
    assert predicted["2026-07-09"]["beta"] is None


def test_holding_basket_fingerprint_change_resets_beta_and_score():
    rows = {}
    for day in range(1, 10):
        date = f"2026-07-{day:02d}"
        fingerprint = "basket-a" if day <= 8 else "basket-b"
        rows[date] = {
            "date": date,
            "estimate": 0.2,
            "official": 0.1,
            "error": 0.1,
            "formula_version": replay.holding_basket.FORMULA_VERSION,
            "evidence_state": (
                f"{replay.holding_basket.FORMULA_VERSION}|basket:{fingerprint}"
            ),
            "session_family": "us",
        }

    predicted = replay.forward_candidate_predictions(
        {"A": {"holding_top10": rows}},
    )["A"]["holding_top10"]

    assert predicted["2026-07-08"]["beta"] is None
    assert predicted["2026-07-09"]["evidence_segment"] == 1
    assert predicted["2026-07-09"]["beta"] is None
    assert replay._trailing_mae(predicted, "2026-07-09") is None


def test_missing_candidate_day_executes_and_scores_fallback():
    days = range(1, 11)
    baselines = {"A": {
        f"2026-07-{day:02d}": {"estimate": 0.3, "official": 0.1, "error": 0.2}
        for day in days
    }}
    raw = {
        f"2026-07-{day:02d}": {
            "date": f"2026-07-{day:02d}", "estimate": 0.2, "official": 0.1,
            "error": 0.1, "formula_version": replay._CANDIDATE_FORMULA_VERSIONS["fit"], "session_family": "us",
        }
        for day in range(1, 10)  # day 10 deliberately missing
    }
    predictions = replay.forward_candidate_predictions({"A": {"fit": raw}})
    rows = replay.replay_policy(
        baselines,
        predictions,
        {"A": {"session_family": "us", "bucket": "qdii"}},
        {"A": 1.0},
        policy="hard_best",
    )
    summary = replay.metric_summary(rows)
    assert summary["n"] == 10
    # First 8 dates warm up; date 9 uses fit; missing date 10 falls back and remains scored.
    assert summary["fallback_count"] == 9
    assert rows[-1]["date"] == "2026-07-10" and rows[-1]["fallback"] is True
    assert rows[-1]["policy_error"] == rows[-1]["baseline_error"]


def test_multiple_candidates_with_disjoint_prior_dates_cannot_be_falsely_compared():
    today = "2026-07-31"

    def table(prefix_days, error):
        rows = {
            f"2026-07-{day:02d}": {
                "formula_version": "v1",
                "evidence_state": "v1",
                "evidence_segment": 0,
                "error_calibrated": error,
            }
            for day in prefix_days
        }
        rows[today] = {
            "formula_version": "v1",
            "evidence_state": "v1",
            "evidence_segment": 0,
            "error_calibrated": error,
        }
        return rows

    tables = {
        "fit": table(range(1, 9), 0.1),
        "holding_top10": table(range(10, 18), 0.2),
    }

    assert replay._trailing_mae(tables["fit"], today) == 0.1
    assert replay._trailing_mae(tables["holding_top10"], today) == 0.2
    assert replay._comparable_trailing_maes(tables, today) == {}


def test_mature_variants_in_one_family_also_require_common_prior_dates():
    today = "2026-07-31"

    def variant_table(days, variant):
        rows = {
            f"2026-07-{day:02d}": {
                "date": f"2026-07-{day:02d}",
                "official": 0.0,
                "estimate_calibrated": 0.1,
                "error_calibrated": 0.1,
                "formula_version": f"{variant}_formula",
                "evidence_state": f"{variant}_state",
                "evidence_segment": 0,
                "candidate_family": "factor",
                "candidate_variant": variant,
                "independence_group": "market_fx_model",
                "identity_complete": True,
            }
            for day in days
        }
        rows[today] = {
            **next(iter(rows.values())),
            "date": today,
        }
        return rows

    selection = replay._select_family_variants({
        "factor_v1": variant_table(range(1, 9), "factor_v1"),
        "factor_v2": variant_table(range(10, 18), "factor_v2"),
    }, today)

    assert selection == {}


def test_immature_third_candidate_gets_zero_weight_while_two_mature_candidates_compare():
    today = "2026-07-31"

    def table(days):
        rows = {
            f"2026-07-{day:02d}": {
                "formula_version": "v1",
                "evidence_state": "v1",
                "evidence_segment": 0,
                "error_calibrated": 0.1,
            }
            for day in days
        }
        rows[today] = {
            "formula_version": "v1",
            "evidence_state": "v1",
            "evidence_segment": 0,
            "error_calibrated": 0.1,
        }
        return rows

    tables = {
        "fit": table(range(1, 9)),
        "gsz": table(range(1, 9)),
        "holding_top10": table(range(1, 5)),
    }

    assert replay._comparable_trailing_maes(tables, today) == {"fit": 0.1, "gsz": 0.1}


def _family_prediction_table(family, variant, error, *, independence_group, current_error=None):
    rows = {}
    for day in range(1, 10):
        date_s = f"2026-07-{day:02d}"
        row_error = current_error if day == 9 and current_error is not None else error
        rows[date_s] = {
            "date": date_s,
            "official": 0.0,
            "estimate_calibrated": row_error,
            "error_calibrated": row_error,
            "formula_version": f"{variant}_formula",
            "evidence_state": f"{variant}_state",
            "evidence_segment": 0,
            "candidate_family": family,
            "candidate_variant": variant,
            "independence_group": independence_group,
            "identity_complete": True,
            "is_backfill": False,
            "session_family": "us",
        }
    return rows


def test_holding_raw_and_amp_cannot_supply_two_inverse_families():
    baselines = {"Q": {
        f"2026-07-{day:02d}": {"estimate": 0.3, "official": 0.0, "error": 0.3}
        for day in range(1, 10)
    }}
    predictions = {"Q": {
        "holding_top10": _family_prediction_table(
            "holding", "holding_top10", 0.1,
            independence_group="holdings_disclosure_model",
        ),
        "holding_top10_amp": _family_prediction_table(
            "holding", "holding_top10_amp", 0.05,
            independence_group="holdings_disclosure_model",
        ),
    }}

    rows = replay.replay_policy(
        baselines,
        predictions,
        {"Q": {"session_family": "us", "bucket": "qdii"}},
        {"Q": 1.0},
        policy="inverse_mae_cap75",
        candidate_scope_codes={"Q"},
    )

    assert rows[-1]["fallback"] is True
    assert rows[-1]["fallback_reason"] == "fewer_than_two_qualified_families"


def test_017730_holding_evidence_is_retained_but_excluded_from_selector():
    baselines = {"017730": {
        f"2026-07-{day:02d}": {"estimate": 0.3, "official": 0.0, "error": 0.3}
        for day in range(1, 10)
    }}
    predictions = {"017730": {
        "holding_top10": _family_prediction_table(
            "holding", "holding_top10", 0.1,
            independence_group="holdings_disclosure_model",
        ),
    }}

    rows = replay.replay_policy(
        baselines,
        predictions,
        {"017730": {"session_family": "us", "bucket": "qdii"}},
        {"017730": 1.0},
        policy="hard_best",
        candidate_scope_codes={"017730"},
    )
    clock = replay._active_contract_clock(predictions, {"017730"})

    assert predictions["017730"]["holding_top10"]  # shadow evidence remains available
    assert all(row["fallback"] for row in rows)
    assert clock["active_contract_count"] == 0


def test_factor_variants_select_once_per_family_using_prior_only_and_family_cap():
    baselines = {"Q": {
        f"2026-07-{day:02d}": {"estimate": 0.5, "official": 0.0, "error": 0.5}
        for day in range(1, 10)
    }}
    predictions = {"Q": {
        "factor_v1": _family_prediction_table(
            "factor", "factor_v1", 0.1,
            independence_group="market_fx_model",
            current_error=0.0,
        ),
        "factor_v2": _family_prediction_table(
            "factor", "factor_v2", 0.2,
            independence_group="market_fx_model",
            # A spectacular target-day outcome must not influence variant selection.
            current_error=-10.0,
        ),
        "gsz": _family_prediction_table(
            "realtime_provider", "gsz", 1.0,
            independence_group="realtime_provider",
        ),
    }}

    rows = replay.replay_policy(
        baselines,
        predictions,
        {"Q": {"session_family": "us", "bucket": "qdii"}},
        {"Q": 1.0},
        policy="inverse_mae_cap75",
        candidate_scope_codes={"Q"},
    )
    executed = rows[-1]

    assert executed["fallback"] is False
    assert executed["candidate_variants"]["factor"] == "factor_v1"
    assert set(executed["candidate_weights"]) == {"factor", "realtime_provider"}
    assert max(executed["candidate_weights"].values()) <= replay.INVERSE_WEIGHT_CAP
    assert sum(executed["candidate_weights"].values()) == pytest.approx(1.0)


def test_fit_and_factor_alone_do_not_satisfy_independent_input_requirement():
    baselines = {"Q": {
        f"2026-07-{day:02d}": {"estimate": 0.3, "official": 0.0, "error": 0.3}
        for day in range(1, 10)
    }}
    predictions = {"Q": {
        "fit": _family_prediction_table(
            "fit", "fit", 0.1, independence_group="market_fx_model",
        ),
        "factor_v1": _family_prediction_table(
            "factor", "factor_v1", 0.2, independence_group="market_fx_model",
        ),
    }}

    rows = replay.replay_policy(
        baselines,
        predictions,
        {"Q": {"session_family": "us", "bucket": "qdii"}},
        {"Q": 1.0},
        policy="inverse_mae_cap75",
        candidate_scope_codes={"Q"},
    )

    assert rows[-1]["fallback"] is True
    assert rows[-1]["fallback_reason"] == "fewer_than_two_independent_input_groups"


def test_new_factor_formula_starts_a_new_contract_lifecycle_clock():
    v1 = _family_prediction_table(
        "factor", "factor_v1", 0.1, independence_group="market_fx_model",
    )
    v2 = {
        date_s: row
        for date_s, row in _family_prediction_table(
            "factor", "factor_v2", 0.1, independence_group="market_fx_model",
        ).items()
        if date_s >= "2026-07-05"
    }

    before = replay._active_contract_clock({"Q": {"factor_v1": v1}}, {"Q"})
    after = replay._active_contract_clock(
        {"Q": {"factor_v1": v1, "factor_v2": v2}}, {"Q"},
    )

    assert before["first_valid_forward_evidence_date"] == "2026-07-01"
    assert after["first_valid_forward_evidence_date"] == "2026-07-05"
    assert before["candidate_contract_fingerprint"] != after[
        "candidate_contract_fingerprint"
    ]
    assert [
        row["candidate_variant"] for row in after["lifecycle_restart_triggers"]
    ] == ["factor_v2"]

    rows = [
        {
            "date": f"2026-07-{day:02d}",
            "block": f"us|2026-07-{day:02d}",
            "fallback": False,
        }
        for day in range(1, 10)
    ]
    lifecycle = replay._policy_lifecycle(
        "inverse_mae_cap75",
        {"Q": {"factor_v1": v1, "factor_v2": v2}},
        {"Q"},
        {"Q": 1.0},
        rows,
    )
    lifecycle_rows = replay._rows_in_lifecycle(rows, lifecycle)

    assert lifecycle["evaluation_start_target_date"] == "2026-07-05"
    assert lifecycle["lifecycle_restart_triggers"][0]["candidate_variant"] == "factor_v2"
    assert lifecycle["actual_execution_blocks"] == 5
    assert [row["date"] for row in lifecycle_rows] == [
        f"2026-07-{day:02d}" for day in range(5, 10)
    ]


def test_qdii_scope_never_changes_domestic_or_non_target_qdii():
    codes = ("TARGET", "OTHER_QDII", "DOMESTIC")
    baselines = {
        code: {
            f"2026-07-{day:02d}": {"estimate": 0.3, "official": 0.0, "error": 0.3}
            for day in range(1, 10)
        }
        for code in codes
    }
    predictions = {
        code: {"fit": _family_prediction_table(
            "fit", "fit", 0.1, independence_group="market_fx_model",
        )}
        for code in codes
    }
    metadata = {
        "TARGET": {"session_family": "us", "bucket": "qdii"},
        "OTHER_QDII": {"session_family": "us", "bucket": "qdii"},
        "DOMESTIC": {"session_family": "cn", "bucket": "domestic"},
    }

    rows = replay.replay_policy(
        baselines,
        predictions,
        metadata,
        {code: 1 / 3 for code in codes},
        policy="hard_best",
        candidate_scope_codes={"TARGET"},
    )

    target_last = [row for row in rows if row["code"] == "TARGET"][-1]
    untouched = [row for row in rows if row["code"] != "TARGET"]
    assert target_last["fallback"] is False
    assert all(row["fallback"] and row["policy_error"] == row["baseline_error"] for row in untouched)

    inverse_rows = replay.replay_policy(
        baselines,
        predictions,
        metadata,
        {code: 1 / 3 for code in codes},
        policy="inverse_mae_cap75",
        candidate_scope_codes={"TARGET"},
    )
    inverse_untouched = [row for row in inverse_rows if row["code"] != "TARGET"]
    assert {row["fallback_reason"] for row in inverse_untouched} == {
        "outside_candidate_scope"
    }


def test_bootstrap_blocks_market_and_target_date_not_beijing_day_only():
    rows = [
        {"block": "cn|2026-07-01", "fund_weight": 0.5, "baseline_error": 1.0,
         "policy_error": 0.5, "fallback": False},
        {"block": "us|2026-07-01", "fund_weight": 0.5, "baseline_error": 1.0,
         "policy_error": 0.5, "fallback": False},
    ]
    assert replay.metric_summary(rows)["blocks"] == 2
    ci = replay.bootstrap_gain_ci(rows, iterations=20, seed=1)
    assert ci["iterations"] == 20
    assert ci["relative_gain_ci95"] == [0.5, 0.5]


def test_asset_weight_is_applied_once_per_fund_not_once_per_history_row():
    rows = [{
        "code": "LARGE",
        "block": "us|2026-07-01",
        "fund_weight": 0.9,
        "baseline_error": 10.0,
        "policy_error": 5.0,
        "fallback": False,
    }]
    rows.extend({
        "code": "SMALL",
        "block": f"cn|2026-07-{day:02d}",
        "fund_weight": 0.1,
        "baseline_error": 1.0,
        "policy_error": 1.0,
        "fallback": False,
    } for day in range(1, 10))

    summary = replay.metric_summary(rows)

    # LARGE only has one replayable day while SMALL has nine.  History length must not
    # silently turn the 90/10 current-asset split into a sample-count-weighted split.
    assert summary["baseline_mae"] == 9.1
    assert summary["policy_mae"] == 4.6
    assert summary["baseline_p90"] == 10.0
    assert summary["policy_p90"] == 5.0


def test_oracle_rejects_same_date_candidate_with_conflicting_official():
    baselines = {"A": {
        "2026-07-01": {"estimate": 1.0, "official": 0.0, "error": 1.0},
    }}
    predictions = {"A": {"fit": {
        "2026-07-01": {
            "estimate_calibrated": 99.0,
            "official": 99.0,
            "error_calibrated": 0.0,
        },
    }}}

    summary = replay.oracle_summary(
        baselines,
        predictions,
        {"A": {"session_family": "cn", "bucket": "domestic"}},
        {"A": 1.0},
    )

    assert summary["fallback_count"] == 1
    assert summary["policy_mae"] == 1.0


def test_fallback_blocks_do_not_satisfy_observation_or_stop_clock():
    summary = {
        "blocks": 40,
        "candidate_blocks": 0,
        "relative_gain": 0.1,
        "absolute_gain_pp": 0.1,
        "policy_bias": 0.0,
        "baseline_p90": 1.0,
        "policy_p90": 0.5,
    }

    verdict = replay.decision(
        summary,
        {"relative_gain_ci95": [0.01, 0.2]},
        {"qdii": {"n": 0}, "domestic": {"n": 0}, "bond_fof": {"n": 0}},
    )

    assert verdict["state"] == "observe"
    assert set(verdict["gates"]) >= {"qdii", "single_fund"}


def test_decision_normalizes_missing_bucket_summaries_before_early_return():
    verdict = replay.decision(
        {"candidate_blocks": 0},
        {},
        None,
    )

    assert verdict["state"] == "observe"
    assert verdict["gates"]["qdii"]["candidate_blocks"] == 0
    assert verdict["gates"]["single_fund"] is True


def test_twelve_week_stop_applies_even_when_candidate_blocks_never_reach_twenty():
    summary = {
        "blocks": 80,
        "candidate_blocks": 3,
        "relative_gain": None,
        "absolute_gain_pp": None,
        "policy_bias": None,
        "baseline_p90": 1.0,
        "policy_p90": 1.0,
    }

    verdict = replay.decision(
        summary,
        {"relative_gain_ci95": None},
        {"qdii": {"n": 0}, "domestic": {"n": 0}, "bond_fof": {"n": 0}},
        lifecycle_age_weeks=12.0,
    )

    assert verdict["state"] == "stop_insufficient_value"
    assert set(verdict["gates"]) >= {"qdii", "single_fund"}
    assert verdict["gates"]["stop_conditions"]["max_weeks_reached"] is True


def test_summary_gate_reports_evidence_and_other_bucket_failures():
    passing = {
        "n": 3,
        "candidate_blocks": 3,
        "baseline_mae": 1.0,
        "policy_mae": 0.8,
        "relative_gain": 0.2,
        "absolute_gain_pp": 0.2,
        "baseline_bias": 0.04,
        "policy_bias": 0.01,
        "baseline_p90": 1.0,
        "policy_p90": 0.8,
    }
    failing_domestic = {
        **passing,
        "policy_mae": 1.2,
        "policy_p90": 1.2,
    }
    ci = {
        "relative_gain_ci95": [0.1, 0.3],
        "absolute_gain_pp_ci95": [0.04, 0.2],
    }
    stability = {"both_nonnegative": True}
    verdict = replay.decision(
        passing,
        ci,
        {"qdii": passing, "domestic": failing_domestic, "bond_fof": {"n": 0}},
        bucket_bootstraps={"qdii": ci},
        stability=stability,
        bucket_stabilities={"qdii": stability},
        single_fund_gate=True,
    )

    summary_gate = replay._summary_gate(verdict)

    assert verdict["state"] == "observe"
    assert set(summary_gate["failed_checks"]) == {
        "overall.evidence_blocks",
        "qdii.evidence_blocks",
        "domestic.risk_guard",
    }
    assert summary_gate["checks"]["stop_conditions"] == {
        "max_blocks_reached": False,
        "max_weeks_reached": False,
    }


def test_unknown_bucket_contract_fails_closed_without_dynamic_summary_key():
    passing = {
        "n": 20,
        "candidate_blocks": 20,
        "baseline_mae": 1.0,
        "policy_mae": 0.8,
        "relative_gain": 0.2,
        "absolute_gain_pp": 0.2,
        "baseline_bias": 0.04,
        "policy_bias": 0.01,
        "baseline_p90": 1.0,
        "policy_p90": 0.8,
    }
    ci = {
        "relative_gain_ci95": [0.1, 0.3],
        "absolute_gain_pp_ci95": [0.04, 0.2],
    }
    stability = {"both_nonnegative": True}
    verdict = replay.decision(
        passing,
        ci,
        {
            "qdii": passing,
            "domestic": {"n": 0},
            "bond_fof": {"n": 0},
            "PRIVATE_DYNAMIC_BUCKET": passing,
        },
        bucket_bootstraps={"qdii": ci},
        stability=stability,
        bucket_stabilities={"qdii": stability},
        single_fund_gate=True,
    )

    summary_gate = replay._summary_gate(verdict)

    assert verdict["state"] == "observe"
    assert summary_gate["checks"]["bucket_contract"] is False
    assert summary_gate["failed_checks"] == ["bucket_contract"]
    assert "PRIVATE_DYNAMIC_BUCKET" not in json.dumps(summary_gate)


def test_domestic_gain_cannot_pass_without_qdii_evidence():
    summary = {
        "blocks": 25,
        "candidate_blocks": 25,
        "relative_gain": 0.2,
        "absolute_gain_pp": 0.2,
        "policy_bias": 0.0,
        "baseline_p90": 1.0,
        "policy_p90": 0.5,
    }
    domestic = {
        "n": 25,
        "baseline_mae": 1.0,
        "policy_mae": 0.5,
        "relative_gain": 0.5,
        "absolute_gain_pp": 0.5,
    }

    verdict = replay.decision(
        summary,
        {"relative_gain_ci95": [0.1, 0.3]},
        {"qdii": {"n": 0}, "domestic": domestic, "bond_fof": {"n": 0}},
    )

    assert verdict["state"] == "observe"


def _passing_summary():
    return {
        "blocks": 25,
        "candidate_blocks": 25,
        "relative_gain": 0.12,
        "absolute_gain_pp": 0.04,
        "baseline_bias": 0.1,
        "policy_bias": 0.0,
        "baseline_p90": 1.0,
        "policy_p90": 0.9,
    }


def _passing_buckets():
    return {
        "qdii": {
            "n": 25,
            "candidate_blocks": 25,
            "relative_gain": 0.12,
            "absolute_gain_pp": 0.04,
            "baseline_mae": 0.3,
            "policy_mae": 0.26,
            "baseline_bias": 0.02,
            "policy_bias": 0.01,
            "baseline_p90": 0.8,
            "policy_p90": 0.7,
        },
        "domestic": {"n": 0},
        "bond_fof": {"n": 0},
    }


def _passing_bucket_bootstraps():
    return {
        "qdii": {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.01, 0.08],
        },
        "domestic": {
            "relative_gain_ci95": None,
            "absolute_gain_pp_ci95": None,
        },
        "bond_fof": {
            "relative_gain_ci95": None,
            "absolute_gain_pp_ci95": None,
        },
    }


def _passing_stability():
    return {"both_nonnegative": True}


def _passing_bucket_stabilities():
    return {
        "qdii": _passing_stability(),
        "domestic": {"both_nonnegative": False},
        "bond_fof": {"both_nonnegative": False},
    }


def test_canary_requires_ci_lower_bound_to_clear_a_gain_threshold():
    crossing = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.01, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        _passing_buckets(),
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
    )
    passed = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        _passing_buckets(),
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
    )

    assert crossing["state"] == "observe"
    assert passed["state"] == "canary_candidate"


def test_qdii_own_ci_cannot_be_diluted_by_passing_portfolio_ci():
    qdii_crossing = _passing_bucket_bootstraps()
    qdii_crossing["qdii"] = {
        "relative_gain_ci95": [0.01, 0.2],
        "absolute_gain_pp_ci95": [0.005, 0.08],
    }

    verdict = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        _passing_buckets(),
        bucket_bootstraps=qdii_crossing,
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
    )

    assert verdict["state"] == "observe"
    assert "QDII" in verdict["reason"] or "守门" in verdict["reason"]


def test_qdii_requires_its_own_twenty_candidate_blocks():
    buckets = _passing_buckets()
    buckets["qdii"] = {**buckets["qdii"], "candidate_blocks": 2}

    verdict = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        buckets,
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
    )

    assert verdict["state"] == "observe"


def test_qdii_bias_guard_cannot_be_diluted_by_portfolio_average():
    buckets = _passing_buckets()
    buckets["qdii"] = {**buckets["qdii"], "policy_bias": 0.051}

    verdict = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        buckets,
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
    )

    assert verdict["state"] == "observe"


def test_bias_must_not_worsen_even_when_both_values_are_below_absolute_limit():
    summary = {**_passing_summary(), "baseline_bias": 0.01, "policy_bias": 0.02}

    verdict = replay.decision(
        summary,
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        _passing_buckets(),
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
    )

    assert verdict["state"] == "observe"
    assert verdict["gates"]["bias_absolute"] is True
    assert verdict["gates"]["bias_not_worse_than_baseline"] is False


def test_negative_second_half_blocks_canary_despite_positive_full_window():
    rows = [
        {
            "code": "Q",
            "date": f"2026-07-{day:02d}",
            "block": f"us|2026-07-{day:02d}",
            "fund_weight": 1.0,
            "baseline_error": 1.0,
            "policy_error": 0.5 if day <= 10 else 1.1,
            "fallback": False,
        }
        for day in range(1, 21)
    ]
    stability = replay.temporal_half_stability(rows)

    verdict = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        _passing_buckets(),
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=stability,
        bucket_stabilities=_passing_bucket_stabilities(),
    )

    assert stability["first_half"]["absolute_gain_pp"] > 0
    assert stability["second_half"]["absolute_gain_pp"] < 0
    assert verdict["state"] == "observe"


def test_passing_aggregate_cannot_hide_a_failing_single_fund_gate():
    verdict = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        _passing_buckets(),
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
        single_fund_gate=False,
    )

    assert verdict["state"] == "observe"
    assert verdict["gates"]["single_fund"] is False


def test_other_bucket_p90_degradation_blocks_canary():
    buckets = _passing_buckets()
    buckets["domestic"] = {
        "n": 20,
        "candidate_blocks": 20,
        "baseline_mae": 0.3,
        "policy_mae": 0.2,
        "baseline_bias": 0.02,
        "policy_bias": 0.01,
        "baseline_p90": 0.5,
        "policy_p90": 0.526,
    }

    verdict = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        buckets,
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
    )

    assert verdict["state"] == "observe"


def test_fallback_only_other_bucket_does_not_veto_an_unchanged_policy():
    buckets = _passing_buckets()
    buckets["domestic"] = {
        "n": 20,
        "candidate_blocks": 0,
        "baseline_mae": 0.3,
        "policy_mae": 0.3,
        "policy_bias": 0.2,
        "baseline_p90": 0.5,
        "policy_p90": 0.5,
    }

    verdict = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.09, 0.2],
            "absolute_gain_pp_ci95": [0.005, 0.08],
        },
        buckets,
        bucket_bootstraps=_passing_bucket_bootstraps(),
        stability=_passing_stability(),
        bucket_stabilities=_passing_bucket_stabilities(),
    )

    assert verdict["state"] == "canary_candidate"


def test_ci_wholly_below_both_gain_gates_stops_for_insufficient_value():
    verdict = replay.decision(
        _passing_summary(),
        {
            "relative_gain_ci95": [0.01, 0.07],
            "absolute_gain_pp_ci95": [0.005, 0.029],
        },
        _passing_buckets(),
    )

    assert verdict["state"] == "stop_clear_failure"


def test_zero_weight_historical_fund_cannot_inflate_replay_evidence(tmp_path):
    cache = {
        code: {
            "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
            "error_history": _history(range(1, 11), display=display),
            "candidate_errors": {"fit": _candidate_rows(range(1, 11))},
        }
        for code, display in (("HELD", 0.2), ("SOLD", 0.8))
    }

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        explicit_weights={"HELD": 1.0},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )

    assert report["replayable_funds"] == ["HELD"]
    assert report["display_coverage"]["paired_rows"] == 10
    assert set(report["weights"]) == {"HELD"}


def test_positive_weight_raw_only_fund_stays_in_display_coverage_scope(tmp_path):
    user_dir = tmp_path / "users" / "alice"
    _write_portfolio(
        user_dir / "funds.json",
        [
            {"code": "A", "name": "A", "shares": "1"},
            {"code": "B", "name": "B", "shares": "1"},
        ],
    )
    raw_only = _history(range(1, 11), display=0.8)
    for row in raw_only:
        row.pop("diff_display")
        row.pop("est_display")
        row.pop("display_status")
        row.pop("display_policy_version")
    cache = {
        "A": {
            "actual": {"nav": "1"},
            "error_history": _history(range(1, 11), display=0.2),
            "candidate_errors": {"fit": _candidate_rows(range(1, 11))},
        },
        "B": {
            "actual": {"nav": "1"},
            "error_history": raw_only,
            "candidate_errors": {"fit": _candidate_rows(range(1, 11))},
        },
    }

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )

    assert report["in_scope_funds"] == ["A", "B"]
    assert report["replayable_funds"] == ["A"]
    assert report["replayable_asset_weight"] == 0.5
    assert report["display_coverage"]["paired_rows"] == 20
    assert report["display_coverage"]["display_rows_current_version"] == 10


def test_multi_user_portfolios_require_explicit_scope_and_never_merge_weights(tmp_path):
    for user, code in (("alice", "A"), ("bob", "B")):
        user_dir = tmp_path / "users" / user
        _write_portfolio(
            user_dir / "funds.json",
            [{"code": code, "name": code, "shares": "1"}],
        )
    cache = {
        code: {
            "actual": {"nav": "1"},
            "error_history": _history(range(1, 11), display=0.2),
            "candidate_errors": {"fit": _candidate_rows(range(1, 11))},
        }
        for code in ("A", "B")
    }

    with pytest.raises(replay.ReplayError, match="须用 --user"):
        replay.build_report(
            cache, {"_schema_version": 1, "funds": {}}, {},
            data_dir=tmp_path, bootstrap_iterations=0,
        )

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        data_dir=tmp_path,
        user="alice",
        bootstrap_iterations=0,
    )

    assert report["portfolio_scope"] == {
        "mode": "user", "user": "alice", "selection": "explicit",
        "payload_format": "funds_wrapper",
    }
    assert report["in_scope_funds"] == ["A"]
    assert report["weights"] == {"A": 1.0}


def test_current_wrapper_scopes_positive_assets_and_uses_same_rows_for_labels(tmp_path):
    _write_portfolio(
        tmp_path / "users" / "alice" / "funds.json",
        [
            {"code": "A", "name": "境内基金", "shares": "2"},
            {
                "code": "Q",
                "name": "名称无海外关键字",
                "shares": "1",
                "market_group": "海外",
            },
            {"code": "ZERO", "name": "零份额自选", "shares": "0"},
        ],
    )
    cache = {
        "A": {
            "strategy": {"anchor": "sh000300", "algo_id": "INDEX"},
            "actual": {"nav": "1"},
            "error_history": _history(range(1, 3), display=0.2),
        },
        "Q": {
            "strategy": {"anchor": "sh000300", "algo_id": "INDEX"},
            "actual": {"nav": "2"},
            "error_history": _history(range(1, 3), display=0.2),
        },
        "ZERO": {
            "actual": {"nav": "1"},
            "error_history": _history(range(1, 3), display=0.2),
        },
        "STALE_CACHE_ONLY": {
            "actual": {"nav": "1"},
            "error_history": _history(range(1, 3), display=0.2),
        },
    }

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )

    assert report["portfolio_scope"]["payload_format"] == "funds_wrapper"
    assert report["weight_source"] == "current_assets_fixed_at_replay_start_not_historical"
    assert report["in_scope_funds"] == ["A", "Q"]
    assert report["weights"] == {"A": 0.5, "Q": 0.5}
    assert report["fund_classification"]["Q"]["labels"] == ["QDII", "名称无海外关键字"]
    assert report["fund_classification"]["Q"]["bucket"] == "qdii"
    assert report["fund_classification"]["Q"]["session_family"] == "qdii"


def test_valid_empty_wrapper_never_promotes_stale_cache_to_equal_weight_scope(tmp_path):
    _write_portfolio(tmp_path / "users" / "alice" / "funds.json", [])
    cache = {
        "STALE": {
            "actual": {"nav": "1"},
            "error_history": _history(range(1, 3), display=0.2),
        },
    }

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )

    assert report["weight_source"] == "current_portfolio_no_positive_assets"
    assert report["weights"] == {}
    assert report["in_scope_funds"] == []


def test_positive_position_without_official_nav_fails_closed(tmp_path):
    _write_portfolio(
        tmp_path / "users" / "alice" / "funds.json",
        [{"code": "A", "name": "A", "shares": "1"}],
    )
    cache = {"A": {"error_history": _history(range(1, 3), display=0.2)}}

    with pytest.raises(replay.ReplayError, match="正持仓缺有效官方净值:A"):
        replay.build_report(
            cache,
            {"_schema_version": 1, "funds": {}},
            {},
            data_dir=tmp_path,
            bootstrap_iterations=0,
        )


@pytest.mark.parametrize(
    "payload",
    (
        {},
        {"_schema_version": "1.0", "funds": {}},
        None,
        [{"code": "A", "shares": "1"}, "bad-row"],
        [{"code": [], "shares": "1"}],
        [{"name": "missing-code", "shares": "1"}],
    ),
)
def test_malformed_selected_portfolio_fails_closed(tmp_path, payload):
    path = tmp_path / "users" / "alice" / "funds.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(replay.ReplayError, match="组合快照"):
        replay.build_report(
            {"A": {"actual": {"nav": "1"}}},
            {"_schema_version": 1, "funds": {}},
            {},
            data_dir=tmp_path,
            bootstrap_iterations=0,
        )


def test_undecodable_selected_portfolio_fails_closed_without_traceback(tmp_path):
    path = tmp_path / "users" / "alice" / "funds.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"\xff")

    with pytest.raises(replay.ReplayError, match="组合快照不可读/损坏"):
        replay.build_report(
            {},
            {"_schema_version": 1, "funds": {}},
            {},
            data_dir=tmp_path,
            bootstrap_iterations=0,
        )


def test_positive_position_with_dirty_cache_entry_fails_closed(tmp_path):
    _write_portfolio(
        tmp_path / "users" / "alice" / "funds.json",
        [{"code": "A", "name": "A", "shares": "1"}],
    )

    with pytest.raises(replay.ReplayError, match="正持仓缺有效官方净值:A"):
        replay.build_report(
            {"A": "dirty-cache-entry"},
            {"_schema_version": 1, "funds": {}},
            {},
            data_dir=tmp_path,
            bootstrap_iterations=0,
        )


def test_positive_position_missing_from_cache_cannot_be_silently_renormalised(tmp_path):
    _write_portfolio(
        tmp_path / "users" / "alice" / "funds.json",
        [
            {"code": "A", "name": "A", "shares": "1"},
            {"code": "MISSING", "name": "MISSING", "shares": "1"},
        ],
    )
    cache = {"A": {"actual": {"nav": "1"}}}

    with pytest.raises(replay.ReplayError, match="正持仓缺有效官方净值:MISSING"):
        replay.build_report(
            cache,
            {"_schema_version": 1, "funds": {}},
            {},
            data_dir=tmp_path,
            bootstrap_iterations=0,
        )

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        funds=["A"],
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )
    assert report["weights"] == {"A": 1.0}
    assert report["in_scope_funds"] == ["A"]


def test_legacy_bare_list_portfolio_remains_readable(tmp_path):
    _write_portfolio(
        tmp_path / "funds.json",
        [{"code": "A", "name": "A", "shares": "1"}],
        legacy=True,
    )
    cache = {
        "A": {
            "actual": {"nav": "1"},
            "error_history": _history(range(1, 3), display=0.2),
        },
    }

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )

    assert report["portfolio_scope"] == {
        "mode": "legacy",
        "user": None,
        "selection": "legacy_single_portfolio",
        "payload_format": "legacy_list",
    }
    assert report["in_scope_funds"] == ["A"]
    assert report["weights"] == {"A": 1.0}


def test_domestic_etf_anchor_qdii_uses_fund_name_for_mandatory_bucket(tmp_path):
    user_dir = tmp_path / "users" / "alice"
    _write_portfolio(
        user_dir / "funds.json",
        [{"code": "QDII", "name": "示例纳斯达克QDII", "shares": "1"}],
    )
    cache = {"QDII": {

        "strategy": {"anchor": "sh513100", "algo_id": "INDEX"},
        "actual": {"nav": "1"},
        "error_history": _history(range(1, 11), display=0.2),
        "candidate_errors": {"fit": [
            {**row, "session_family": "cn"}
            for row in _candidate_rows(range(1, 11))
        ]},
    }}

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )

    hard_best = report["policies"]["hard_best"]["buckets"]
    assert hard_best["qdii"]["n"] == 10
    assert hard_best["domestic"]["n"] == 0
    assert report["policies"]["hard_best"]["funds"]["QDII"]["summary"][
        "weighting"
    ] == "date_equal"
    assert report["policies"]["hard_best"]["canary_trials"]["QDII"]["scope"] == (
        "only_this_qdii_uses_candidate_all_other_funds_use_display"
    )
    assert report["fund_classification"]["QDII"] == {
        "session_family": "us",
        "inferred_session_family": "us",
        "session_family_source": "label_region:US:示例纳斯达克QDII",
        "bucket": "qdii",
        "inferred_bucket": "qdii",
        "bucket_source": "inferred",
        "bucket_inference_source": "label_region:US:示例纳斯达克QDII",
        "anchor": "sh513100",
        "algo_id": "INDEX",
        "labels": ["示例纳斯达克QDII"],
        "classification_signals": {
            "strategy_tracking": "",
            "strategy_desc": "",
            "regions": [{"value": "示例纳斯达克QDII", "region": "US"}],
        },
        "replayable": True,
    }

    labels = {"QDII": ("示例纳斯达克QDII",)}
    baselines, _, metadata = replay.extract_baselines(cache, fund_labels=labels)
    candidates, _ = replay.extract_candidates(cache, {"funds": {}}, {})
    rows = replay.replay_policy(
        baselines,
        replay.forward_candidate_predictions(candidates),
        metadata,
        {"QDII": 1.0},
        policy="hard_best",
    )
    assert metadata["QDII"] == {"session_family": "us", "bucket": "qdii"}
    assert {row["session_family"] for row in rows} == {"us"}
    assert {row["block"].split("|", 1)[0] for row in rows} == {"us"}


def test_report_explains_strategy_text_that_drives_hidden_market_classification(tmp_path):
    cache = {"A": {
        "strategy": {
            "anchor": "sh513100",
            "algo_id": "INDEX",
            "tracking": "",
            "desc": "纳指100ETF跟踪",
        },
        "error_history": _history(range(1, 3), display=0.2),
    }}

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        explicit_weights={"A": 1.0},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )
    classification = report["fund_classification"]["A"]

    assert classification["session_family"] == "us"
    assert classification["session_family_source"] == "label_region:US:纳指100ETF跟踪"
    assert classification["classification_signals"]["strategy_desc"] == "纳指100ETF跟踪"
    assert classification["classification_signals"]["regions"] == [
        {"value": "纳指100ETF跟踪", "region": "US"},
    ]


def test_mixed_known_and_unknown_families_fail_closed_unless_explicitly_overridden(tmp_path):
    cache = {
        "CN": {
            "strategy": {"anchor": "sh000300", "algo_id": "INDEX"},
            "error_history": _history(range(1, 3), display=0.2),
        },
        "UNKNOWN": {
            "strategy": {"anchor": "NONE", "algo_id": "BASIC"},
            "error_history": _history(range(1, 3), display=0.2),
        },
    }

    with pytest.raises(replay.ReplayError, match="拒绝虚增独立 block:UNKNOWN"):
        replay.build_report(
            cache,
            {"_schema_version": 1, "funds": {}},
            {},
            explicit_weights={"CN": 1.0, "UNKNOWN": 1.0},
            data_dir=tmp_path,
            bootstrap_iterations=0,
        )

    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        explicit_weights={"CN": 1.0, "UNKNOWN": 1.0},
        family_overrides={"UNKNOWN": "cn"},
        data_dir=tmp_path,
        bootstrap_iterations=0,
    )

    classification = report["fund_classification"]["UNKNOWN"]
    assert classification["session_family"] == "cn"
    assert classification["inferred_session_family"] == "unknown"
    assert classification["session_family_source"] == "cli_override"
    assert report["policies"]["hard_best"]["summary"]["blocks"] == 2


def test_build_report_keeps_hindsight_oracle_separate_from_deployable_policy(tmp_path):
    cache = {"A": {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "error_history": _history(range(1, 11), raw=7.0, display=0.2),
        "candidate_errors": {"fit": _candidate_rows(range(1, 11))},
    }}
    report = replay.build_report(
        cache,
        {"_schema_version": 1, "funds": {}},
        {},
        explicit_weights={"A": 1.0},
        data_dir=tmp_path,
        bootstrap_iterations=20,
    )
    assert report["baseline_field"] == "error_history.diff_display"
    assert report["forbidden_baseline_field"] == "error_history.diff"
    assert "hindsight_oracle_upper_bound" in report
    assert set(report["hindsight_oracle_upper_bound"]["buckets"]) == {
        "domestic", "qdii", "bond_fof",
    }
    assert set(report["policies"]["hard_best"]["bucket_bootstrap"]) == {
        "domestic", "qdii", "bond_fof",
    }
    assert report["policies"]["hard_best"]["summary"]["fallback_count"] == 8
    assert report["pre_registered_policies"]["hard_best"]["calibration"].endswith("alpha_disabled")
    assert report["policies"]["hard_best"]["role"] == "control_current_hard_selector"
    assert report["policies"]["hard_best"]["decision_scope"] == "policy_only"
    assert report["policies"]["hard_best"]["drives_soft_weight_research_decision"] is False
    assert report["policies"]["inverse_mae_cap75"]["role"] == "primary_soft_weight_policy"
    assert report["soft_weight_research"]["decision_source"] == (
        "policies.inverse_mae_cap75.decision"
    )
    assert report["soft_weight_research"]["state"] == (
        report["policies"]["inverse_mae_cap75"]["decision"]["state"]
    )
    assert report["candidate_calibration"] == {
        "fit": {
            "method": "zero_intercept_beta",
            "min_prior": 8,
            "window": 20,
            "floor": 0.5,
            "reject_raw_beta_gte": 1.0,
        },
        "holding_top10": {
            "method": "zero_intercept_beta",
            "min_prior": 8,
            "window": 20,
            "clamp": [0.5, 5.0],
        },
        "holding_top10_amp": {
            "method": "identity_precalibrated_forward",
            "source_field": "model_shadow_errors.holding_top10[].est_amp",
            "beta_min_prior": 5,
        },
        "other_candidates": "identity_only",
        "alpha": "disabled",
    }


def test_summary_report_is_direct_allowlist_without_portfolio_or_fund_identity(
    tmp_path, monkeypatch,
):
    private_code = "PRIVATE_FUND_MARKER"
    private_user = "PRIVATE_USER_MARKER"
    private_name = "PRIVATE_NAME_MARKER"
    _write_portfolio(
        tmp_path / "users" / private_user / "funds.json",
        [{"code": private_code, "name": private_name, "shares": "1", "cost": "1"}],
    )
    cache = {private_code: {
        "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
        "error_history": _history(range(1, 11), display=0.2),
        "candidate_errors": {"fit": _candidate_rows(range(1, 11))},
    }}
    ledger_store = {
        "_schema_version": replay.evidence_ledger.SCHEMA_VERSION,
        "producer_diagnostics": {
            "observed_at": "2026-08-15T12:00:00Z",
            "attempted": 2,
            "accepted": 1,
            "discarded": 1,
            "discard_reasons": {"session_family_unknown": 1},
        },
        "funds": {},
    }
    monkeypatch.setattr(
        replay,
        "candidate_correlations",
        lambda *_args, **_kwargs: pytest.fail("summary path must not build detailed correlations"),
    )
    monkeypatch.setattr(
        replay,
        "oracle_summary",
        lambda *_args, **_kwargs: pytest.fail("summary path must not build hindsight details"),
    )

    summary = replay.build_report(
        cache,
        ledger_store,
        {},
        explicit_weights={private_code: 1.0},
        data_dir=tmp_path,
        user=private_user,
        bootstrap_iterations=0,
        summary_only=True,
        code_version="test-code-v1",
    )
    encoded = json.dumps(summary, ensure_ascii=False, allow_nan=False)

    assert set(summary) == {
        "schema", "generated_at", "versions", "coverage", "latest_evidence_dates",
        "policies", "research_gate", "pipeline_health",
    }
    assert summary["schema"] == {
        "summary": replay.SUMMARY_SCHEMA_VERSION,
        "evidence_ledger": replay.evidence_ledger.SCHEMA_VERSION,
    }
    assert summary["versions"]["code"] == "test-code-v1"
    assert summary["coverage"]["weighting_mode"] == "explicit_fixed_at_replay_start"
    assert summary["coverage"]["replayable_weight_rate"] == 1.0
    assert "replayable_asset_weight_rate" not in summary["coverage"]
    assert set(summary["policies"]) == set(replay.POLICIES)
    assert set(summary["policies"]["hard_best"]["metrics"]["buckets"]) == {
        "domestic", "qdii", "bond_fof",
    }
    assert summary["pipeline_health"]["producer"]["discard_reasons"] == {
        "session_family_unknown": 1,
    }
    assert summary["pipeline_health"]["producer"]["hard_discard_reasons"] == {
        "session_family_unknown": 1,
    }
    assert summary["pipeline_health"]["producer"]["reason_counts_non_exclusive"] is True
    assert set(summary["research_gate"]) == {
        "primary_policy", "state", "failed_checks",
    }
    for policy in replay.POLICIES:
        assert "reason" not in summary["policies"][policy]["gate"]
    for forbidden_key in (
        "weights", "in_scope_funds", "replayable_funds", "fund_classification",
        "portfolio_scope", "total_market_val", "market_val", "canary_trials",
        "candidate_residual_correlations", "hindsight_oracle_upper_bound",
    ):
        assert f'"{forbidden_key}"' not in encoded
    for private_marker in (
        private_code, private_user, private_name, "shares", "cost", "total_assets",
    ):
        assert private_marker not in encoded


def test_summary_pipeline_health_separates_expected_guard_from_hard_discard():
    base = {
        "observed_at": "2026-08-15T12:00:00Z",
        "attempted": 4,
        "accepted": 0,
        "discarded": 4,
    }
    expected_guard = replay._summary_pipeline_health({}, {
        "_schema_version": replay.evidence_ledger.SCHEMA_VERSION,
        "producer_diagnostics": {
            **base,
            "discard_reasons": {"official_already_known": 4},
        },
    })
    hard_discard = replay._summary_pipeline_health({}, {
        "_schema_version": replay.evidence_ledger.SCHEMA_VERSION,
        "producer_diagnostics": {
            **base,
            "discard_reasons": {"session_family_unknown": 4},
        },
    })

    assert expected_guard["status"] == "guarded"
    assert expected_guard["producer"]["hard_discard_reasons"] == {}
    assert hard_discard["status"] == "degraded"
    assert hard_discard["producer"]["hard_discard_reasons"] == {
        "session_family_unknown": 4,
    }


def test_summary_json_cli_is_mutually_exclusive_with_detailed_json():
    with pytest.raises(SystemExit) as exc:
        replay.main(["--json", "--summary-json"])

    assert exc.value.code == 2


def test_summary_json_cli_dispatches_direct_summary_mode(monkeypatch, capsys):
    monkeypatch.setattr(replay, "_load_json", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(replay.evidence_ledger, "read_store", lambda *_args: {})
    # 不依赖本机 data/ 是否有 quant cache（干净 worktree / CI 无运行时数据）。
    monkeypatch.setattr(replay, "read_cache_at", lambda *_args, **_kwargs: {})

    def fake_build_report(*_args, **kwargs):
        assert kwargs["summary_only"] is True
        return {"schema": {"summary": replay.SUMMARY_SCHEMA_VERSION}}

    monkeypatch.setattr(replay, "build_report", fake_build_report)

    assert replay.main(["--summary-json", "--bootstrap", "0"]) == 0
    output = capsys.readouterr()
    assert json.loads(output.out) == {
        "schema": {"summary": replay.SUMMARY_SCHEMA_VERSION},
    }
    assert output.err == ""


def test_summary_json_cli_sanitizes_input_errors(monkeypatch, capsys):
    private_marker = "PRIVATE_USER_OR_FUND_MARKER"
    monkeypatch.setattr(replay, "_load_json", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(replay.evidence_ledger, "read_store", lambda *_args: {})

    def fail_build_report(*_args, **_kwargs):
        raise replay.ReplayError(f"invalid private scope:{private_marker}")

    monkeypatch.setattr(replay, "build_report", fail_build_report)

    assert replay.main(["--summary-json"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert private_marker not in output.err
    assert "summary-json 输入守门失败" in output.err


def test_control_stop_does_not_close_primary_soft_weight_research():
    result = replay._soft_weight_research_decision({
        "hard_best": {
            "decision": {
                "state": "stop_insufficient_value",
                "reason": "control clock reached",
            },
        },
        "inverse_mae_cap75": {
            "decision": {
                "state": "observe",
                "reason": "primary evidence still accumulating",
            },
        },
    })

    assert result == {
        "scope": "soft_weight_research",
        "primary_policy": "inverse_mae_cap75",
        "decision_source": "policies.inverse_mae_cap75.decision",
        "state": "observe",
        "reason": "primary evidence still accumulating",
        "control_policies": ["hard_best"],
        "control_states": {"hard_best": "stop_insufficient_value"},
        "control_decisions_are_terminal": False,
    }


def _audit_rows(days=12, families=("us", "cn")):
    """两 family × 每日两只基金；gain 随日期变化，供时间块审计用。"""
    rows = []
    for fam_index, family in enumerate(families):
        for day in range(1, days + 1):
            for code in (f"{family}A", f"{family}B"):
                base = 1.0 + ((day * 7 + fam_index) % 5) / 10
                rows.append({"code": code, "date": f"2026-07-{day:02d}", "block": f"{family}|2026-07-{day:02d}",
                             "session_family": family, "bucket": "qdii", "fund_weight": 0.25,
                             "baseline_error": base, "policy_error": base * (0.5 + (day % 3) / 10),
                             "fallback": False})
    return rows


def test_decision_bootstrap_ci_is_pinned_and_unaffected_by_time_block_audit():
    rows = _audit_rows()
    expected = {"iterations": 200, "relative_gain_ci95": [0.368194, 0.433803],
                "absolute_gain_pp_ci95": [0.430625, 0.539583]}
    assert replay.bootstrap_gain_ci(rows, iterations=200) == expected
    replay.bootstrap_gain_ci_time_block(rows, block_length=3, iterations=50)
    assert replay.bootstrap_gain_ci(rows, iterations=200) == expected


def test_time_block_resample_stays_within_family_and_keeps_circular_blocks(monkeypatch):
    rows = _audit_rows()
    draws = []
    real_summary = replay.metric_summary

    def spy(draw, **kwargs):
        draws.append(list(draw))
        return real_summary(draw, **kwargs)

    monkeypatch.setattr(replay, "metric_summary", spy)
    first = replay.bootstrap_gain_ci_time_block(rows, block_length=3, iterations=40)
    assert first["iterations"] == 40 and first["family_atoms"] == {"cn": 12, "us": 12}
    days = [f"2026-07-{day:02d}" for day in range(1, 13)]
    for draw in draws:
        for family in ("cn", "us"):
            fam_rows = [row for row in draw if row["session_family"] == family]
            assert len(fam_rows) == 24, "每个 family 的原子数不变，不跨 family 借行"
            atom_dates = [row["date"] for row in fam_rows][::2]
            for start in range(0, 12, 3):
                chunk = [days.index(d) for d in atom_dates[start:start + 3]]
                assert all((b - a) % 12 == 1 for a, b in zip(chunk, chunk[1:])), chunk
    monkeypatch.setattr(replay, "metric_summary", real_summary)
    assert replay.bootstrap_gain_ci_time_block(rows, block_length=3, iterations=40) == first


def test_time_block_longer_than_series_degenerates_to_rotation():
    rows = _audit_rows(days=5)
    gain = replay.metric_summary(rows)["relative_gain"]
    result = replay.bootstrap_gain_ci_time_block(rows, block_length=99, iterations=20)
    assert result["relative_gain_ci95"] == [round(gain, 6), round(gain, 6)]
    assert replay.bootstrap_gain_ci_time_block(rows[:1], block_length=2)["iterations"] == 0
    with pytest.raises(replay.ReplayError):
        replay.bootstrap_gain_ci_time_block(rows, block_length=0)


def test_daily_gain_serial_stats_direction_on_ar1_and_alternating_series():
    import random
    from datetime import date, timedelta

    rng = random.Random(3)
    level, rows = 0.0, []
    for offset in range(60):
        level = 0.8 * level + rng.gauss(0.0, 0.05)
        day = (date(2026, 1, 1) + timedelta(days=offset)).isoformat()
        rows.append({"code": "A", "date": day, "block": f"us|{day}", "session_family": "us",
                     "fund_weight": 1.0, "baseline_error": 1.0, "policy_error": 0.8 - level, "fallback": False})
    stats = replay.daily_gain_serial_stats(rows)
    assert stats["audit_only"] is True and stats["families"]["us"]["n"] == 60
    assert stats["families"]["us"]["lag1_autocorr"] > 0.5
    assert stats["pooled_by_date"]["paired_t_one_sided"]["p"] < 0.01
    assert stats["families"]["us"]["hac_t_one_sided"]["lag"] >= 1
    alternating = [{**row, "policy_error": 0.7 if i % 2 else 0.9} for i, row in enumerate(rows[:10])]
    short = replay.daily_gain_serial_stats(alternating)["families"]["us"]
    assert short["lag1_autocorr"] < -0.8
    assert short["hac_t_one_sided"] is None and short["hac_reason"] == "n<20"


def _audit_cache():
    return {
        code: {
            "strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
            "error_history": _history(range(1, 21), display=display),
            "candidate_errors": {"fit": _candidate_rows(range(1, 21))},
        }
        for code, display in (("Q1", 0.3), ("Q2", 0.25))
    }


def _strip_audit(report):
    report = json.loads(json.dumps(report, allow_nan=False))
    report.pop("generated_at", None)
    for policy in report.get("policies", {}).values():
        policy.pop("bootstrap_time_block", None)
        policy.pop("gain_serial", None)
    return report


def test_time_block_audit_never_changes_decision_or_other_report_keys(tmp_path):
    kwargs = dict(explicit_weights={"Q1": 0.6, "Q2": 0.4}, data_dir=tmp_path, bootstrap_iterations=30)
    ledger = {"_schema_version": 1, "funds": {}}
    full = replay.build_report(_audit_cache(), ledger, {}, **kwargs)
    bare = replay.build_report(_audit_cache(), ledger, {}, time_block_lengths=(), **kwargs)
    assert _strip_audit(full) == _strip_audit(bare)
    for policy in full["policies"].values():
        audit = policy["bootstrap_time_block"]
        assert set(audit) == {"overall", "qdii"}
        assert set(audit["overall"]["by_block_length"]) == {"2", "3", "4", "5"}
        assert audit["overall"]["audit_only"] is True
        assert set(policy["gain_serial"]) == {"overall", "qdii"}
    assert bare["policies"]["hard_best"]["bootstrap_time_block"]["overall"]["by_block_length"] == {}


def test_summary_json_bytes_unchanged_and_time_block_not_computed(tmp_path, monkeypatch):
    kwargs = dict(explicit_weights={"Q1": 0.6, "Q2": 0.4}, data_dir=tmp_path, bootstrap_iterations=30,
                  summary_only=True, code_version="test-code")
    ledger = {"_schema_version": replay.evidence_ledger.SCHEMA_VERSION, "funds": {}}
    for name in ("time_block_bootstrap_report", "daily_gain_serial_stats", "bootstrap_gain_ci_time_block"):
        monkeypatch.setattr(replay, name, lambda *_a, **_k: pytest.fail("摘要模式不得计算审计并列统计"))
    with_default = replay.build_report(_audit_cache(), ledger, {}, **kwargs)
    without = replay.build_report(_audit_cache(), ledger, {}, time_block_lengths=(), **kwargs)
    with_default.pop("generated_at")
    without.pop("generated_at")
    encode = lambda value: json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False)  # noqa: E731
    assert encode(with_default) == encode(without)
    assert "time_block" not in encode(with_default) and "gain_serial" not in encode(with_default)


def test_time_block_lengths_cli_parsing():
    assert replay._parse_block_lengths("2,3,4,5") == (2, 3, 4, 5)
    assert replay._parse_block_lengths("") == ()
    for bad in ("0", "2,2", "x", "61"):
        with pytest.raises(replay.argparse.ArgumentTypeError):
            replay._parse_block_lengths(bad)


def test_baseline_stays_the_current_algorithm_on_days_a_lab_candidate_took_over():
    """v1.15.2:页面被记账台候选接管的日子,基线取现行算法当时留下的「本来要展示的值」,基线不断。"""
    identity = (f"{replay._DISPLAY_POLICY_VERSION}+lab.cn.lab_combo_core"
                "@lab_combo_core_w120_l30_v1#s1")
    model = {"candidate": "lab_combo_core", "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
             "generation": 3, "segment": 1}
    taken = {**_history([2], display=0.9)[0], "display_source": "记账台·组合", "display_policy_version": identity,
             "display_model": model, "display_taken_over": True,
             "est_display_base": 0.35, "diff_display_base": 0.25, "display_source_base": "拟合"}
    no_base = {**_history([3], display=0.8)[0], "display_source": "记账台·组合", "display_policy_version": identity,
               "display_model": model}
    odd_base = {**taken, "date": "2026-07-04", "display_source_base": "记账台·跟踪"}
    cache = {"A": {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"},
                   "error_history": _history([1], display=0.2) + [taken, no_base, odd_base]}}
    baselines, coverage, _ = replay.extract_baselines(cache)
    assert set(baselines["A"]) == {"2026-07-01", "2026-07-02"}
    row = baselines["A"]["2026-07-02"]
    assert row["error"] == 0.25 and row["estimate"] == 0.35, "不是候选的 0.9"
    assert row["display_policy_version"] == replay._DISPLAY_POLICY_VERSION
    assert coverage["taken_over_rows"] == 3 and coverage["missing_reasons"]["taken_over_without_base"] == 2
    assert coverage["display_rows_current_version"] == 2
    bound = replay._display_identity_by_date(cache["A"])
    assert bound["2026-07-02"] == (0.1, replay._DISPLAY_POLICY_VERSION) and "2026-07-03" not in bound


def test_baseline_keeps_the_global_version_it_was_shown_under():
    """Review 第二轮 P2-6:对照记在它原本所属的全局版本下;身份无效、说不清属于哪个版本的不作基线。"""
    model = {"candidate": "lab_combo_core", "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
             "generation": 3, "segment": 1}
    old = "display_policy_v1+lab.cn.lab_combo_core@lab_combo_core_w120_l30_v1#s1"
    taken = {**_history([2], display=0.9)[0], "display_source": "记账台·组合", "display_policy_version": old,
             "display_model": model, "display_taken_over": True,
             "est_display_base": 0.35, "diff_display_base": 0.25, "display_source_base": "拟合"}
    assert replay._baseline_display(taken) == (0.25, 0.35, "display_policy_v1")
    invalid = {**taken, "date": "2026-07-03", "display_policy_version": "invalid", "display_model": None}
    assert replay._baseline_display(invalid) is None
    cache = {"A": {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"},
                   "error_history": _history([1], display=0.2) + [taken, invalid]}}
    baselines, coverage, _ = replay.extract_baselines(cache)
    assert set(baselines["A"]) == {"2026-07-01"}, "旧版本下的对照不进当前版本的基线"
    assert coverage["version_counts"]["display_policy_v1"] == 1
    assert coverage["missing_reasons"]["taken_over_unattributable"] == 1

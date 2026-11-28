"""A1 fixed-income shadow producer contracts (all network is stubbed)."""

from __future__ import annotations

import importlib.util
import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest


SPEC = importlib.util.spec_from_file_location(
    "fixed_income_shadow",
    Path(__file__).resolve().parents[1] / "scripts" / "fixed_income_shadow.py",
)
shadow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(shadow)

TARGET = "2026-08-14"
NOW_BJT = datetime(2026, 8, 14, 16, 0, tzinfo=shadow.BEIJING)


def _weekdays_before(target, count):
    current = date.fromisoformat(target) - timedelta(days=1)
    values = []
    while len(values) < count:
        if current.weekday() < 5:
            values.append(current.isoformat())
        current -= timedelta(days=1)
    return sorted(values)


def _synthetic_inputs(*, target_official_known=False):
    history_dates = _weekdays_before(TARGET, 131)
    factor_dates = history_dates + [TARGET]
    factor_returns = {key: {} for key in shadow.FACTOR_CODES}
    official_by_date = {}
    for index, date_s in enumerate(factor_dates):
        convertible = math.sin(index / 5) * 0.7 + (index % 5 - 2) * 0.03
        equity = convertible + math.cos(index / 4) * 0.8
        bond = convertible + math.sin(index / 7 + 0.4) * 0.4
        official = 0.55 * convertible + 0.25 * equity + 0.20 * bond
        factor_returns["convertible"][date_s] = convertible
        factor_returns["equity"][date_s] = equity
        factor_returns["bond"][date_s] = bond
        official_by_date[date_s] = official

    nav_dates = factor_dates if target_official_known else history_dates

    def records(dates):
        return [
            {"FSRQ": date_s, "JZZZL": f"{official_by_date[date_s]:.10f}"}
            for date_s in reversed(dates)
        ]

    by_code = {code: records(nav_dates) for code in shadow.CONVERTIBLE_FUNDS}
    by_code[shadow.BOND_MEAN_FUND] = records(nav_dates[-20:])
    return factor_returns, by_code


def _direct_rows(count=75):
    rows = []
    for index in range(count):
        convertible = math.sin(index / 4) * 0.6
        equity = convertible + math.cos(index / 3) * 0.7
        bond = convertible + math.sin(index / 6 + 0.2) * 0.3
        official = 0.55 * convertible + 0.25 * equity + 0.20 * bond
        rows.append((f"d{index:03d}", official, convertible, equity, bond))
    return rows


def test_request_budget_and_formula_parameters_are_pre_registered():
    assert shadow.request_budget() == {
        "factor": 3,
        "convertible_nav_pages": 14,
        "bond_nav_pages": 1,
        "total": 18,
    }
    assert shadow.REQUEST_BUDGET == 18
    assert shadow.request_budget(shadow.PRODUCER_CONVERTIBLE)["total"] == 17
    assert shadow.request_budget(shadow.PRODUCER_BOND_MEAN) == {
        "factor": 1,
        "convertible_nav_pages": 0,
        "bond_nav_pages": 1,
        "total": 2,
    }
    assert shadow.CONVERTIBLE_FORMULA_PARAMS == {
        "window": 60,
        "min_samples": 40,
        "ridge_lambda": 0.1,
        "tilt_cap": 0.75,
        "intercept": 0.0,
    }
    assert shadow.FACTOR_CODES == {
        "convertible": "sh000832",
        "equity": "sh000300",
        "bond": "sz399481",
    }


def test_rolling_tilts_are_strictly_prior_and_convex():
    rows = _direct_rows()
    target_index = 60
    before = shadow.rolling_tilt_weights(rows, target_index)
    mutated = list(rows)
    target = list(mutated[target_index])
    target[1] = 999.0
    mutated[target_index] = tuple(target)
    for index in range(target_index + 1, len(mutated)):
        future = list(mutated[index])
        future[1] = -999.0
        mutated[index] = tuple(future)
    after = shadow.rolling_tilt_weights(mutated, target_index)

    assert after == pytest.approx(before)
    assert set(before) == {"convertible", "equity", "bond"}
    assert sum(before.values()) == pytest.approx(1.0)
    assert before["convertible"] >= 0.25
    assert before["equity"] >= 0
    assert before["bond"] >= 0


def test_zero_features_cannot_learn_an_alpha():
    rows = [(f"d{index:03d}", 1.5, 0.0, 0.0, 0.0) for index in range(41)]
    weights = shadow.rolling_tilt_weights(rows, 40)
    estimate = shadow._estimate_from_weights(rows[40], weights)

    assert weights == pytest.approx({"convertible": 1.0, "equity": 0.0, "bond": 0.0})
    assert estimate == pytest.approx(0.0)


def test_research_metrics_compare_exactly_the_same_forward_dates():
    snapshot = shadow.research_snapshot(_direct_rows())
    full = snapshot["full_forward_window"]

    assert full["baseline_sh000832"]["n"] == full["candidate_strict_forward"]["n"]
    assert full["candidate_strict_forward"]["n"] == 35
    assert full["absolute_mae_improvement"] > 0
    assert set(full["baseline_residual_correlations"]) == {"equity_tilt", "bond_tilt"}
    assert full["baseline_residual_correlations"]["equity_tilt"]["full"] is not None


def test_bond_mean_mirrors_all_valid_rows_returned_by_runtime_request(monkeypatch):
    records = [
        {"FSRQ": f"2026-08-{day:02d}", "JZZZL": str(day / 100)}
        for day in range(13, 0, -1)
    ]
    expected = round(sum(day / 100 for day in range(13, 0, -1)) / 13, 4)

    assert shadow.bond_mean_estimate(records, TARGET) == expected

    from core.engine import monitor

    calls = []

    def fake_nav(_code, page_size=5):
        calls.append(page_size)
        return records

    monkeypatch.setattr(monitor.FETCHER, "get_nav_raw", fake_nav)
    runtime = monitor.LiveMonitorEngine._compute_bond_averages(
        [shadow.BOND_MEAN_FUND], {},
    )
    assert runtime[shadow.BOND_MEAN_FUND] == expected
    assert calls == [5]

    dirty = [*records, {"FSRQ": "2026-07-31", "JZZZL": "not-a-number"}]
    assert shadow.bond_mean_estimate(dirty, TARGET) is None


def test_bond_mean_one_valid_row_floor_matches_runtime(monkeypatch):
    records = [{"FSRQ": "2026-08-13", "JZZZL": "0.17"}]
    assert shadow.BOND_MEAN_MIN_POINTS == 1
    assert shadow.bond_mean_estimate(records, TARGET) == pytest.approx(0.17)

    from core.engine import monitor

    monkeypatch.setattr(
        monitor.FETCHER,
        "get_nav_raw",
        lambda _code, page_size=5: records,
    )
    runtime = monitor.LiveMonitorEngine._compute_bond_averages(
        [shadow.BOND_MEAN_FUND], {},
    )
    assert runtime[shadow.BOND_MEAN_FUND] == pytest.approx(0.17)


def test_bond_mean_skips_runtime_blank_sentinels_but_rejects_dirty_numbers():
    records = [
        {"FSRQ": "2026-08-13", "JZZZL": "0.17"},
        {"FSRQ": "2026-08-12", "JZZZL": "--"},
        {"FSRQ": "2026-08-11", "JZZZL": ""},
        {"FSRQ": "2026-08-10", "JZZZL": None},
    ]
    assert shadow.bond_mean_estimate(records, TARGET) == pytest.approx(0.17)

    dirty = [*records, {"FSRQ": "2026-08-07", "JZZZL": "not-a-number"}]
    assert shadow.bond_mean_estimate(dirty, TARGET) is None


def test_convertible_and_bond_observations_have_complete_shadow_identity():
    factor_returns, records = _synthetic_inputs()
    captured_at = "2026-08-14T08:00:00Z"
    convertible = shadow.plan_convertible(
        shadow.CONVERTIBLE_FUNDS[0],
        records[shadow.CONVERTIBLE_FUNDS[0]],
        factor_returns,
        TARGET,
        captured_at=captured_at,
    )
    bond = shadow.plan_bond_mean(
        records[shadow.BOND_MEAN_FUND], TARGET, captured_at=captured_at,
    )

    for plan, candidate, variant, formula in (
        (
            convertible,
            shadow.CONVERTIBLE_CANDIDATE,
            shadow.CONVERTIBLE_VARIANT,
            shadow.CONVERTIBLE_FORMULA_VERSION,
        ),
        (
            bond,
            shadow.BOND_MEAN_CANDIDATE,
            shadow.BOND_MEAN_VARIANT,
            shadow.BOND_MEAN_FORMULA_VERSION,
        ),
    ):
        row = plan["observation"]
        assert plan["status"] == "pending_forward_observation"
        assert row["candidate"] == candidate
        assert row["candidate_family"] == "fixed_income"
        assert row["candidate_variant"] == variant
        assert row["formula_version"] == formula
        assert row["identity_complete"] is True
        assert row["is_backfill"] is False
        assert row["official_known_at_capture"] is False
        assert row["capture_phase"] == shadow.evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED
        assert row["session_family"] == "cn"
        assert row["alignment_mode"] == "same_target_nav_date"
        assert row["selected"] is False


def test_known_target_official_is_never_reinserted_as_forward_evidence():
    factor_returns, records = _synthetic_inputs(target_official_known=True)
    captured_at = "2026-08-14T12:00:00Z"

    for code in shadow.CONVERTIBLE_FUNDS:
        plan = shadow.plan_convertible(
            code, records[code], factor_returns, TARGET, captured_at=captured_at,
        )
        assert plan["status"] == "official_already_known"
        assert plan["observation"] is None
    bond = shadow.plan_bond_mean(
        records[shadow.BOND_MEAN_FUND], TARGET, captured_at=captured_at,
    )
    assert bond == {"status": "official_already_known", "observation": None}

    passed_target = [
        {"FSRQ": "2026-08-15", "JZZZL": "0.1"},
        *records[shadow.BOND_MEAN_FUND][1:],
    ]
    assert shadow.plan_bond_mean(
        passed_target, TARGET, captured_at=captured_at,
    ) == {"status": "official_already_known", "observation": None}


def test_dry_run_creates_neither_ledger_nor_lock_and_summary_has_no_fund_identity(tmp_path):
    factor_returns, records = _synthetic_inputs()
    store = tmp_path / "valuation-replay.json"
    result = shadow.run_once(
        factor_returns,
        records,
        store_path=store,
        execute=False,
        now_bjt=NOW_BJT,
    )
    summary = shadow.build_summary(result)
    encoded = json.dumps(summary, ensure_ascii=False)

    assert result["ledger"] == {"observed": 3, "paired": None, "written": False}
    assert not store.exists()
    assert not store.with_name(f"{store.name}.lock").exists()
    assert set(summary) == {
        "schema", "mode", "producer", "versions", "target_nav_date", "request_budget",
        "coverage", "pipeline_health", "ledger",
    }
    for code in (*shadow.CONVERTIBLE_FUNDS, shadow.BOND_MEAN_FUND):
        assert code not in encoded
    assert "funds" not in encoded
    assert summary["pipeline_health"]["historical_rows_written"] == 0
    assert summary["pipeline_health"]["runtime_eligible"] is False


def test_execute_first_adds_pending_then_later_run_pairs_without_same_cycle_leak(tmp_path):
    factor_returns, before_records = _synthetic_inputs()
    store = tmp_path / "valuation-replay.json"
    first = shadow.run_once(
        factor_returns,
        before_records,
        store_path=store,
        execute=True,
        now_bjt=NOW_BJT,
        producer=shadow.PRODUCER_CONVERTIBLE,
    )
    assert first["ledger"] == {"observed": 2, "paired": 0, "written": True}

    _factor_returns, after_records = _synthetic_inputs(target_official_known=True)
    second = shadow.run_once(
        factor_returns,
        after_records,
        store_path=store,
        execute=True,
        now_bjt=datetime(2026, 8, 15, 12, 0, tzinfo=shadow.BEIJING),
        producer=shadow.PRODUCER_CONVERTIBLE,
    )
    assert second["ledger"] == {"observed": 0, "paired": 2, "written": True}

    ledger = shadow.evidence_ledger.read_store(store)
    assert sum(len(entry["pending"]) for entry in ledger["funds"].values()) == 0
    paired = [row for entry in ledger["funds"].values() for row in entry["paired"]]
    assert len(paired) == 2
    assert all(row["is_backfill"] is False for row in paired)
    assert all(row["target_nav_date"] == TARGET for row in paired)


def test_execute_scopes_pairing_to_fixed_income_candidates(monkeypatch, tmp_path):
    factor_returns, records = _synthetic_inputs()
    captured = {}

    def fake_flush(observations, official_rates, **kwargs):
        captured.update(kwargs)
        return {"observed": len(observations), "paired": 0, "written": True}

    monkeypatch.setattr(shadow.evidence_ledger, "flush_observations", fake_flush)
    shadow.run_once(
        factor_returns,
        records,
        store_path=tmp_path / "valuation-replay.json",
        execute=True,
        now_bjt=NOW_BJT,
        producer=shadow.PRODUCER_CONVERTIBLE,
    )

    assert captured["pair_candidates"] == {shadow.CONVERTIBLE_CANDIDATE}


def test_execute_rejects_combined_mode_before_network(monkeypatch, capsys):
    monkeypatch.setattr(
        shadow,
        "collect_public_inputs",
        lambda _producer: pytest.fail("combined execute must stop before network"),
    )

    assert shadow.main(["--execute", "--summary-json"]) == 2
    assert shadow.main([
        "--execute", "--producer", "all", "--summary-json",
    ]) == 2
    captured = capsys.readouterr()
    assert "必须显式选择" in captured.err

    with pytest.raises(shadow.ShadowInputError, match="all 仅供 dry-run"):
        shadow.run_once(
            {},
            {},
            store_path=Path("unused"),
            execute=True,
            now_bjt=NOW_BJT,
            producer=shadow.PRODUCER_ALL,
        )


def test_session_and_factor_date_mismatch_fail_closed():
    factor_returns, records = _synthetic_inputs()
    factor_returns["bond"].pop(TARGET)
    with pytest.raises(shadow.ShadowInputError, match="最新交易日不一致"):
        shadow.run_once(
            factor_returns,
            records,
            store_path=Path("unused"),
            execute=False,
            now_bjt=NOW_BJT,
        )

    factor_returns, records = _synthetic_inputs()
    with pytest.raises(shadow.ShadowInputError, match="宽限时间"):
        shadow.run_once(
            factor_returns,
            records,
            store_path=Path("unused"),
            execute=False,
            now_bjt=datetime(2026, 8, 14, 14, 0, tzinfo=shadow.BEIJING),
        )


def test_bond_mean_mode_is_independent_of_convertible_factor_and_nav_inputs(tmp_path):
    factor_returns, records = _synthetic_inputs()
    bond_factors = {"equity": factor_returns["equity"]}
    bond_records = {shadow.BOND_MEAN_FUND: records[shadow.BOND_MEAN_FUND]}

    result = shadow.run_once(
        bond_factors,
        bond_records,
        store_path=tmp_path / "unused.json",
        execute=False,
        now_bjt=NOW_BJT,
        producer=shadow.PRODUCER_BOND_MEAN,
    )

    assert set(result["plans"]) == {shadow.BOND_MEAN_FUND}
    assert result["ledger"] == {"observed": 1, "paired": None, "written": False}
    assert result["producer"] == shadow.PRODUCER_BOND_MEAN


def test_budget_mismatch_stops_before_any_network(monkeypatch):
    monkeypatch.setitem(shadow.REQUEST_BUDGETS, shadow.PRODUCER_ALL, 17)
    monkeypatch.setattr(
        shadow.rfp,
        "fetch_qt_kline",
        lambda _code: pytest.fail("budget guard must run before network"),
    )

    with pytest.raises(shadow.ShadowInputError, match="请求预算"):
        shadow.collect_public_inputs()


def test_summary_error_path_does_not_echo_private_exception(monkeypatch, capsys):
    monkeypatch.setattr(
        shadow,
        "collect_public_inputs",
        lambda _producer: (
            _ for _ in ()
        ).throw(shadow.ShadowInputError("PRIVATE_FUND_MARKER")),
    )

    assert shadow.main(["--summary-json"]) == 2
    captured = capsys.readouterr()
    assert "PRIVATE_FUND_MARKER" not in captured.err
    assert "输入守门失败" in captured.err

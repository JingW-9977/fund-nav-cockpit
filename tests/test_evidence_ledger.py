"""Schema-v2 independent valuation evidence ledger contracts."""
from __future__ import annotations

import json

import pytest

from core.valuation import evidence_ledger as ledger


def _observation(**overrides):
    values = {
        "code": "017730",
        "candidate": "holding_top10",
        "formula_version": "holding_v2",
        "basket_fingerprint": "basket-a",
        "target_nav_date": "2026-08-03",
        "estimate": 0.42,
        "capture_phase": ledger.CAPTURE_PHASE_SESSION_CLOSED,
        "session_family": "us",
        "eligible": True,
        "pipeline_health": {
            "quote_coverage_ratio": 0.7,
            "quote_age_seconds": 99,
            "diagnostics": ["ok"],
            # Unknown/private-shaped content is never persisted.
            "shares": 123,
        },
        "display_policy_version": "display_policy_v1",
    }
    values.update(overrides)
    return ledger.make_observation_with_reasons(**values)[0]


def _legacy_observation(code="017730", **overrides):
    values = {
        "target_nav_date": "2026-08-03",
        "candidate": "holding_top10",
        "formula_version": "holding_v2",
        "estimate": 0.42,
        "capture_phase": ledger.CAPTURE_PHASE_SESSION_CLOSED,
        "session_family": "us",
        "captured_at": "2026-08-03T20:00:00Z",
        "eligible": True,
        "selected": False,
        "official_known_at_capture": False,
        "pipeline_health": {"basket_fingerprint": "basket-a"},
        "display_policy_version": "display_policy_v1",
    }
    values.update(overrides)
    values["id"] = "|".join((
        code,
        values["candidate"],
        values["formula_version"],
        values["target_nav_date"],
        values["capture_phase"],
    ))
    return values


def _write_migration_attestation(backup, target_families=None):
    target_families = {"017730": "us"} if target_families is None else target_families
    backup_bytes = backup.read_bytes()
    backup_store, _meta = ledger.read_store_with_meta(backup)
    identity = ledger.migration_identity_fingerprint(target_families)
    path = ledger.migration_attestation_path(backup, identity)
    path.write_text(json.dumps(
        ledger.migration_attestation_payload(
            backup_bytes,
            backup_store,
            identity_fingerprint=identity,
            target_families=target_families,
        ),
        sort_keys=True,
    ), encoding="utf-8")
    return path, identity


def test_migration_identity_fingerprint_is_strict_and_order_stable():
    first = ledger.migration_identity_fingerprint({"017730": "us", "000001": "cn"})
    second = ledger.migration_identity_fingerprint({"000001": "cn", "017730": "us"})

    assert first == second
    assert first.startswith(ledger.MIGRATION_IDENTITY_PREFIX)
    with pytest.raises(ledger.LedgerError, match="fingerprint 非法"):
        ledger.migration_attestation_path("backup.json", first + "/suffix")


def test_migration_identity_fingerprint_never_truncates_a_dirty_code():
    """截断会让超长脏 code 改尾巴而指纹不变 → 旧证明被复用。必须 fail-closed。"""
    for code in ("0" * 33, "0" * 32 + "a", " 017730"):
        with pytest.raises(ledger.LedgerError, match="target identity 字段非法"):
            ledger.migration_identity_fingerprint({code: "cn"})


def test_migration_identity_fingerprint_never_normalizes_a_dirty_family():
    """family 同为正式身份轴:脏值一旦被 strip/截断成合法枚举,两个只差尾部的取值会
    得到与合法 family 相同的指纹,旧 attestation 就能逃过真实身份变更。必须 fail-closed。"""
    for family in (
        "cn" + " " * 31,      # 与下一条只差尾部字符,历史上两者都被 strip 成 "cn"
        "cn" + "\t" * 31,
        "cn" + "x" * 31,
        " " * 40 + "cn",
        " cn",
        "cn\n",
        "CN",
        123,
        None,
    ):
        with pytest.raises(ledger.LedgerError, match="target identity 字段非法"):
            ledger.migration_identity_fingerprint({"017730": family})

    # 合法 family 全部照旧通过,且各自身份互不塌缩(顺序稳定性由上一个用例覆盖)。
    legit = {
        family: ledger.migration_identity_fingerprint({"017730": family})
        for family in sorted(ledger.SESSION_FAMILIES)
    }
    assert all(
        value.startswith(ledger.MIGRATION_IDENTITY_PREFIX) for value in legit.values()
    )
    assert len(set(legit.values())) == len(ledger.SESSION_FAMILIES)


def test_make_observation_is_bounded_and_contains_no_portfolio_fields():
    row = _observation()
    assert row is not None
    assert row["schema_version"] == 2
    assert row["id"] == row["observation_id"]
    assert row["id"].startswith("obs-v2:")
    assert row["fund_code"] == "017730"
    assert row["candidate_family"] == "holding"
    assert row["candidate_variant"] == "holding_top10"
    assert row["basket_fingerprint"] == "basket-a"
    assert row["identity_complete"] is True
    assert row["pipeline_health"] == {
        "quote_coverage_ratio": 0.7,
        "quote_age_seconds": 99.0,
        "diagnostics": ["ok"],
    }
    assert "shares" not in json.dumps(row, ensure_ascii=False)


def test_missing_reason_diagnostics_are_bounded():
    row = _observation(pipeline_health={
        "missing_reasons": {f"reason-{index:02d}": index for index in range(50)},
    })

    assert len(row["pipeline_health"]["missing_reasons"]) == 20


def test_make_observation_rejects_non_boolean_or_non_iso_contract_fields():
    assert _observation(eligible="yes") is None
    assert _observation(selected=1) is None
    assert _observation(estimate=True) is None
    assert _observation(captured_at="not-a-timestamp") is None
    assert _observation(candidate="bad|candidate") is None
    assert _observation(display_policy_version="") is None


def test_diagnostic_builder_reports_unknown_session_and_missing_identity_without_payload():
    row, reasons = ledger.make_observation_with_reasons(
        code="PRIVATE_FUND_MARKER",
        candidate="fit",
        formula_version="fit_v1",
        target_nav_date="2026-08-03",
        estimate=0.42,
        capture_phase=ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="unknown",
        eligible=True,
        display_policy_version="display_policy_v1",
    )

    assert row is None
    assert set(reasons) >= {
        "alignment_mode_missing",
        "source_fingerprint_missing",
        "candidate_identity_missing",
        "session_family_unknown",
    }
    assert "PRIVATE_FUND_MARKER" not in json.dumps(reasons)


def test_diagnostic_builder_cannot_enable_legacy_incomplete_identity_escape_hatch():
    with pytest.raises(TypeError, match="allow_incomplete_identity"):
        ledger.make_observation_with_reasons(
            code="A",
            candidate="fit",
            formula_version="fit_v1",
            target_nav_date="2026-08-03",
            estimate=0.42,
            capture_phase=ledger.CAPTURE_PHASE_SESSION_CLOSED,
            session_family="unknown",
            eligible=True,
            display_policy_version="display_policy_v1",
            allow_incomplete_identity=True,
        )


def test_candidate_families_deduplicate_variants_and_formula_upgrades():
    holding = ledger.candidate_contract("holding_top10", formula_version="holding_v2")
    amplified = ledger.candidate_contract(
        "holding_top10_amp", formula_version="holding_amp_v1",
    )
    factor_v1 = ledger.candidate_contract(
        "factor_pool", formula_version="factor_pool_mix_beta1_cny_v1",
    )
    factor_v2 = ledger.candidate_contract(
        "factor_pool", formula_version="factor_pool_mix_beta_multi_cny_v2",
    )
    gsz = ledger.candidate_contract("gsz", formula_version="fundgz_gsz_v1")
    replacement = ledger.candidate_contract(
        "realtime:replacement", formula_version="replacement_v1",
    )
    fixed_income = ledger.candidate_contract(
        "convertible_mix",
        formula_version="convertible_mix_ridge_cny_v1",
        family="fixed_income",
        variant="convertible_mix_ridge_v1",
    )
    hybrid = ledger.candidate_contract("hybrid", formula_version="hybrid_v1")

    assert holding["candidate_family"] == amplified["candidate_family"] == "holding"
    assert holding["candidate_variant"] != amplified["candidate_variant"]
    assert factor_v1["candidate_family"] == factor_v2["candidate_family"] == "factor"
    assert factor_v1["candidate_variant"] != factor_v2["candidate_variant"]
    assert gsz["candidate_family"] == replacement["candidate_family"] == (
        "realtime_provider"
    )
    assert fixed_income["candidate_family"] == "fixed_income"
    assert fixed_income["candidate_variant"] == "convertible_mix_ridge_v1"
    assert fixed_income["independence_group"] == "fixed_income_market_model"
    assert hybrid["is_derived_candidate"] is True


def test_observation_id_separates_alignment_basket_and_source_axes():
    base = _observation()
    other_mode = _observation(alignment_mode="us_nav_day:us_next_day")
    other_basket = _observation(
        basket_fingerprint="basket-b",
        candidate_identity="basket:basket-b",
        source_fingerprint="holding_disclosure:basket-b",
    )
    other_source = _observation(source_fingerprint="holding_disclosure:basket-a-v2")

    assert len({
        base["observation_id"], other_mode["observation_id"],
        other_basket["observation_id"], other_source["observation_id"],
    }) == 4


def test_holding_identity_segments_when_per_fund_nav_day_mode_changes(monkeypatch):
    from core.valuation import nav_alignment

    code = "999997"
    monkeypatch.setitem(
        nav_alignment._FUND_US_NAV_DAY_CONFIG,
        code,
        {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-07-01T00:00:00Z",
        },
    )
    before = _observation(code=code, session_family="qdii")
    monkeypatch.setitem(
        nav_alignment._FUND_US_NAV_DAY_CONFIG,
        code,
        {
            "mode": nav_alignment.NAV_DAY_MODE_US_SAME,
            "changed_at": "2026-08-01T00:00:00Z",
        },
    )
    after = _observation(code=code, session_family="qdii")

    assert before["alignment_mode"] == (
        "basket_nav_date_equals_target:us_nav_day:us_next_day"
    )
    assert after["alignment_mode"] == (
        "basket_nav_date_equals_target:us_nav_day:us_same_day"
    )
    assert before["observation_id"] != after["observation_id"]


def test_observation_id_also_separates_raw_candidates_with_explicit_shared_variant():
    shared = {
        "formula_version": "shared_v1",
        "candidate_family": "fit",
        "candidate_variant": "shared_variant",
        "candidate_identity": "anchor:sh513100",
        "alignment_mode": "same_target_nav_date",
        "basket_fingerprint": "none",
        "source_fingerprint": "anchor:sh513100:runtime_quote",
    }
    fit = _observation(candidate="fit", **shared)
    shadow = _observation(candidate="shadow:sh513100", **shared)

    assert fit["candidate_family"] == shadow["candidate_family"] == "fit"
    assert fit["candidate_variant"] == shadow["candidate_variant"]
    assert fit["observation_id"] != shadow["observation_id"]


def test_target_market_contract_prefers_fund_identity_over_cn_proxy_quote_venue():
    contract = ledger.target_market_contract(
        strategy={"anchor": "sh513100", "algo_id": "INDEX"},
        fund_labels=("示例纳斯达克100(QDII)",),
    )
    manual_overseas = ledger.target_market_contract(
        strategy={"anchor": "sh000300", "algo_id": "INDEX"},
        fund_labels=("QDII",),
    )

    assert contract["session_family"] == "us"
    assert contract["bucket"] == "qdii"
    assert manual_overseas["session_family"] == "qdii"
    assert manual_overseas["bucket"] == "qdii"


def test_unknown_target_family_fails_closed_instead_of_creating_formal_evidence():
    assert _observation(session_family="unknown") is None


def test_strategy_lifecycle_identity_is_order_independent_and_contract_scoped():
    first = ledger.strategy_lifecycle(
        selector_policy_version="inverse_family_v1",
        baseline_display_policy_version="display_policy_v2",
        canary_scope="qdii:017730",
        eligible_candidate_family_set=["holding", "fit", "holding"],
        candidate_contract_fingerprint="contracts-a",
    )
    reordered = ledger.strategy_lifecycle(
        selector_policy_version="inverse_family_v1",
        baseline_display_policy_version="display_policy_v2",
        canary_scope="qdii:017730",
        eligible_candidate_family_set=["fit", "holding"],
        candidate_contract_fingerprint="contracts-a",
    )
    changed_contract = ledger.strategy_lifecycle(
        selector_policy_version="inverse_family_v1",
        baseline_display_policy_version="display_policy_v2",
        canary_scope="qdii:017730",
        eligible_candidate_family_set=["fit", "holding"],
        candidate_contract_fingerprint="contracts-b",
    )

    assert first == reordered
    assert first["lifecycle_id"] != changed_contract["lifecycle_id"]


def test_candidate_identity_is_a_bounded_top_level_evidence_axis():
    row = _observation(candidate_identity="anchor:sh513100")

    assert row["candidate_identity"] == "anchor:sh513100"
    assert "candidate_identity" not in row.get("pipeline_health", {})


def test_over_long_fund_code_is_rejected_instead_of_colliding_after_truncation():
    """截断会让两只不同脏 code 塌成同一条正式证据身份,必须 fail-closed 拒行。"""
    cap = ledger._IDENTITY_MAX_LEN["fund_code"]
    first, second = "0" * cap + "a", "0" * cap + "b"

    assert first[:cap] == second[:cap]
    assert _observation(code=first) is None
    assert _observation(code=second) is None
    # 恰好等于约定长度的合法值仍照收,不误伤存量数据。
    assert _observation(code="0" * cap)["fund_code"] == "0" * cap


def test_over_long_formula_version_is_rejected_with_a_bounded_reason():
    """formula_version 是模型身份轴:超长同样拒行,并给出可计数的固定原因码。"""
    cap = ledger._IDENTITY_MAX_LEN["formula_version"]
    first, second = "v" * cap + "a", "v" * cap + "b"

    row, reasons = ledger.make_observation_with_reasons(
        code="017730",
        candidate="holding_top10",
        formula_version=first,
        basket_fingerprint="basket-a",
        target_nav_date="2026-08-03",
        estimate=0.42,
        capture_phase=ledger.CAPTURE_PHASE_SESSION_CLOSED,
        session_family="us",
        eligible=True,
        display_policy_version="display_policy_v1",
    )

    assert row is None
    assert reasons == ("identity_field_too_long",)
    assert "identity_field_too_long" in ledger.PRODUCER_DISCARD_REASONS
    assert "identity_field_too_long" in ledger.PRODUCER_HARD_DISCARD_REASONS
    assert _observation(formula_version=second) is None
    assert _observation(formula_version="v" * cap)["formula_version"] == "v" * cap


def test_stored_over_long_identity_axis_is_refused_without_truncation(tmp_path):
    """存量账本里的超长身份轴只能被拒绝,不能被截断后当成另一个身份读回。"""
    path = tmp_path / "valuation_replay_ledger.json"
    obs = _observation()
    obs["candidate_identity"] = "x" * (ledger._IDENTITY_MAX_LEN["candidate_identity"] + 1)
    path.write_text(json.dumps({
        "_schema_version": ledger.SCHEMA_VERSION,
        "funds": {"017730": {"pending": [obs], "paired": []}},
    }), encoding="utf-8")

    with pytest.raises(ledger.LedgerError, match="身份字段超长"):
        ledger.read_store(path)


def test_over_long_v1_identity_axis_blocks_migration_instead_of_truncating(tmp_path):
    """v1 身份轴原样进入 v2 身份,超长必须在迁移前抛 LedgerError。"""
    path = tmp_path / "valuation_replay_ledger.json"
    row = _legacy_observation(
        formula_version="v" * (ledger._IDENTITY_MAX_LEN["formula_version"] + 1),
    )
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "funds": {"017730": {"pending": [row], "paired": []}},
    }), encoding="utf-8")

    with pytest.raises(ledger.LedgerError, match="formula_version"):
        ledger.read_store(path)


def test_strategy_lifecycle_rejects_an_over_long_identity_axis():
    with pytest.raises(ledger.LedgerError, match="超长"):
        ledger.strategy_lifecycle(
            selector_policy_version="s" * 97,
            baseline_display_policy_version="display_policy_v2",
            canary_scope="qdii:017730",
            eligible_candidate_family_set=["fit", "holding"],
            candidate_contract_fingerprint="contracts-a",
        )


def test_capture_timestamp_is_canonical_utc_for_stable_ordering():
    row = _observation(captured_at="2026-08-04T08:00:00+08:00")

    assert row["captured_at"] == "2026-08-04T00:00:00Z"


def test_same_cycle_is_never_paired_but_next_flush_pairs(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    obs = _observation()
    official = {"017730": {"2026-08-03": 0.30}}

    first = ledger.flush_observations(
        [("017730", obs)], official, path=path, now="2026-08-04T00:00:00Z",
    )
    stored = ledger.read_store(path)
    assert first == {"observed": 1, "paired": 0, "written": True}
    assert len(stored["funds"]["017730"]["pending"]) == 1
    assert stored["funds"]["017730"]["paired"] == []

    second = ledger.flush_observations(
        [], official, path=path, now="2026-08-05T00:00:00Z",
    )
    stored = ledger.read_store(path)
    assert second == {"observed": 0, "paired": 1, "written": True}
    assert stored["funds"]["017730"]["pending"] == []
    pair = stored["funds"]["017730"]["paired"][0]
    assert pair["official"] == 0.3
    assert pair["diff"] == 0.12


def test_pair_candidates_limits_external_officials_to_their_own_family(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    holding = _observation()
    fit = _observation(
        candidate="fit",
        formula_version="fit_bias_corrected_v2",
        basket_fingerprint="none",
        candidate_identity="anchor:usNDX",
        source_fingerprint="anchor:usNDX:runtime_quote",
    )
    official = {"017730": {"2026-08-03": 0.30}}
    ledger.flush_observations(
        [("017730", holding), ("017730", fit)],
        {},
        path=path,
        now="2026-08-04T00:00:00Z",
    )

    result = ledger.flush_observations(
        [],
        official,
        path=path,
        now="2026-08-05T00:00:00Z",
        pair_candidates={"fit"},
    )
    stored = ledger.read_store(path)["funds"]["017730"]

    assert result["paired"] == 1
    assert [row["candidate"] for row in stored["paired"]] == ["fit"]
    assert [row["candidate"] for row in stored["pending"]] == ["holding_top10"]


def test_monitor_can_start_twelve_week_clock_before_first_observation(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"

    first = ledger.flush_observations(
        [], {}, path=path, now="2026-08-01T00:00:00Z", start_collector=True,
    )
    second = ledger.flush_observations(
        [], {}, path=path, now="2026-08-02T00:00:00Z", start_collector=True,
    )

    assert first == {"observed": 0, "paired": 0, "written": True}
    assert second == {"observed": 0, "paired": 0, "written": False}
    assert ledger.read_store(path)["collector_started_at"] == "2026-08-01T00:00:00Z"


def test_producer_diagnostics_are_aggregate_allowlisted_and_write_throttled(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    diagnostics = {
        "attempted": 2,
        "accepted": 1,
        "discarded": 1,
        "discard_reasons": {"session_family_unknown": 1},
    }

    first = ledger.flush_observations(
        [], {}, path=path, now="2026-08-01T00:00:00Z", start_collector=True,
        producer_diagnostics=diagnostics,
    )
    unchanged = ledger.flush_observations(
        [], {}, path=path, now="2026-08-01T00:05:00Z", start_collector=True,
        producer_diagnostics=diagnostics,
    )
    stored = ledger.read_store(path)

    assert first == {"observed": 0, "paired": 0, "written": True}
    assert unchanged == {"observed": 0, "paired": 0, "written": False}
    assert stored["producer_diagnostics"] == {
        "observed_at": "2026-08-01T00:00:00Z",
        **diagnostics,
    }
    assert set(stored["producer_diagnostics"]) == {
        "observed_at", "attempted", "accepted", "discarded", "discard_reasons",
    }


def test_producer_diagnostic_count_changes_are_throttled_but_state_changes_are_immediate():
    existing = {
        "observed_at": "2026-08-01T00:00:00Z",
        "attempted": 2,
        "accepted": 1,
        "discarded": 1,
        "discard_reasons": {"session_family_unknown": 1},
    }
    count_only = {
        **existing,
        "observed_at": "2026-08-01T00:00:01Z",
        "attempted": 4,
        "accepted": 2,
        "discarded": 2,
        "discard_reasons": {"session_family_unknown": 2},
    }
    new_reason = {
        **count_only,
        "discard_reasons": {
            "session_family_unknown": 1,
            "target_nav_date_invalid": 1,
        },
    }
    due = {**count_only, "observed_at": "2026-08-01T00:15:00Z"}

    assert ledger._producer_diagnostics_update_due(existing, count_only) is False
    assert ledger._producer_diagnostics_update_due(existing, new_reason) is True
    assert ledger._producer_diagnostics_update_due(existing, due) is True


def test_producer_diagnostic_reasons_are_nonexclusive_and_hard_reasons_are_classified(
    tmp_path,
):
    path = tmp_path / "valuation_replay_ledger.json"
    diagnostics = {
        "attempted": 1,
        "accepted": 0,
        "discarded": 1,
        "discard_reasons": {
            "official_already_known": 1,
            "session_family_unknown": 1,
        },
    }

    ledger.flush_observations(
        [], {}, path=path, now="2026-08-01T00:00:00Z",
        producer_diagnostics=diagnostics,
    )

    stored = ledger.read_store(path)["producer_diagnostics"]
    assert sum(stored["discard_reasons"].values()) > stored["discarded"]
    assert ledger.producer_hard_discard_counts(stored) == {
        "session_family_unknown": 1,
    }


def test_producer_diagnostics_reject_sensitive_or_unknown_fields(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"

    with pytest.raises(ledger.LedgerError, match="含未知字段"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-01T00:00:00Z", start_collector=True,
            producer_diagnostics={
                "attempted": 0,
                "accepted": 0,
                "discarded": 0,
                "discard_reasons": {},
                "fund_code": "PRIVATE_FUND_MARKER",
            },
        )

    assert not path.exists()


def test_in_progress_observation_pairs_but_keeps_phase_for_separate_experiment(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    obs = _observation(capture_phase=ledger.CAPTURE_PHASE_IN_PROGRESS)
    official = {"017730": {"2026-08-03": 0.30}}
    ledger.flush_observations([("017730", obs)], {}, path=path)
    result = ledger.flush_observations([], official, path=path)
    stored = ledger.read_store(path)
    assert result["paired"] == 1
    assert stored["funds"]["017730"]["pending"] == []
    pair = stored["funds"]["017730"]["paired"][0]
    assert pair["capture_phase"] == ledger.CAPTURE_PHASE_IN_PROGRESS


def test_paired_retention_cap_prioritises_closed_per_versioned_variant(monkeypatch):
    monkeypatch.setattr(ledger, "PAIR_CAP_PER_CANDIDATE", 4)
    paired = []
    for day in (3, 4, 5):
        for phase in (
            ledger.CAPTURE_PHASE_SESSION_CLOSED,
            ledger.CAPTURE_PHASE_IN_PROGRESS,
        ):
            row = _observation(
                target_nav_date=f"2026-08-{day:02d}",
                capture_phase=phase,
                captured_at=f"2026-08-{day:02d}T20:00:00Z",
            )
            row.update({
                "official": 0.3,
                "diff": 0.12,
                "paired_at": "2026-08-06T00:00:00Z",
            })
            paired.append(row)
    store = {
        "_schema_version": ledger.SCHEMA_VERSION,
        "funds": {"017730": {"pending": [], "paired": paired}},
    }

    ledger._pair_loaded_pending(store, {}, "2026-08-07T00:00:00Z")
    retained = store["funds"]["017730"]["paired"]

    assert len(retained) == ledger.PAIR_CAP_PER_CANDIDATE
    assert {
        phase: sum(row["capture_phase"] == phase for row in retained)
        for phase in ledger.CAPTURE_PHASES
    } == {
        ledger.CAPTURE_PHASE_SESSION_CLOSED: 3,
        ledger.CAPTURE_PHASE_IN_PROGRESS: 1,
    }
    assert [
        row["target_nav_date"]
        for row in retained
        if row["capture_phase"] == ledger.CAPTURE_PHASE_IN_PROGRESS
    ] == ["2026-08-05"]
    ledger._validate_store(store)


def test_primary_closed_evidence_uses_whole_candidate_cap_before_in_progress(monkeypatch):
    monkeypatch.setattr(ledger, "PAIR_CAP_PER_CANDIDATE", 2)
    paired = []
    for day in (3, 4, 5):
        row = _observation(
            target_nav_date=f"2026-08-{day:02d}",
            captured_at=f"2026-08-{day:02d}T20:00:00Z",
        )
        row.update({
            "official": 0.3,
            "diff": 0.12,
            "paired_at": "2026-08-06T00:00:00Z",
        })
        paired.append(row)
    in_progress = _observation(
        target_nav_date="2026-08-06",
        capture_phase=ledger.CAPTURE_PHASE_IN_PROGRESS,
        captured_at="2026-08-06T20:00:00Z",
    )
    in_progress.update({
        "official": 0.3,
        "diff": 0.12,
        "paired_at": "2026-08-07T00:00:00Z",
    })
    paired.append(in_progress)
    store = {
        "_schema_version": ledger.SCHEMA_VERSION,
        "funds": {"017730": {"pending": [], "paired": paired}},
    }

    ledger._pair_loaded_pending(store, {}, "2026-08-08T00:00:00Z")
    retained = store["funds"]["017730"]["paired"]

    assert len(retained) == ledger.PAIR_CAP_PER_CANDIDATE
    assert {row["capture_phase"] for row in retained} == {
        ledger.CAPTURE_PHASE_SESSION_CLOSED,
    }
    assert [row["target_nav_date"] for row in retained] == [
        "2026-08-04",
        "2026-08-05",
    ]
    ledger._validate_store(store)


def test_duplicate_key_is_idempotent_and_latest_capture_replaces(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    old = _observation(estimate=0.4, captured_at="2026-08-03T20:00:00Z")
    new = _observation(estimate=0.5, captured_at="2026-08-03T21:00:00Z")
    ledger.flush_observations([("017730", old)], {}, path=path)
    result = ledger.flush_observations([("017730", new)], {}, path=path)
    stored = ledger.read_store(path)
    assert result["observed"] == 0
    assert len(stored["funds"]["017730"]["pending"]) == 1
    assert stored["funds"]["017730"]["pending"][0]["estimate"] == 0.5


def test_in_progress_estimate_updates_are_throttled_but_periodically_refresh(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    old = _observation(
        capture_phase=ledger.CAPTURE_PHASE_IN_PROGRESS,
        estimate=0.4,
        captured_at="2026-08-03T20:00:00Z",
    )
    too_soon = _observation(
        capture_phase=ledger.CAPTURE_PHASE_IN_PROGRESS,
        estimate=0.5,
        captured_at="2026-08-03T20:05:00Z",
    )
    due = _observation(
        capture_phase=ledger.CAPTURE_PHASE_IN_PROGRESS,
        estimate=0.6,
        captured_at="2026-08-03T20:15:00Z",
    )
    ledger.flush_observations([("017730", old)], {}, path=path)

    skipped = ledger.flush_observations([("017730", too_soon)], {}, path=path)
    refreshed = ledger.flush_observations([("017730", due)], {}, path=path)
    stored = ledger.read_store(path)

    assert skipped == {"observed": 0, "paired": 0, "written": False}
    assert refreshed == {"observed": 0, "paired": 0, "written": True}
    assert stored["funds"]["017730"]["pending"][0]["estimate"] == 0.6


def test_in_progress_gate_change_bypasses_estimate_write_throttle(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    old = _observation(
        capture_phase=ledger.CAPTURE_PHASE_IN_PROGRESS,
        captured_at="2026-08-03T20:00:00Z",
    )
    rejected = _observation(
        capture_phase=ledger.CAPTURE_PHASE_IN_PROGRESS,
        estimate=0.5,
        eligible=False,
        gate_reasons=["missing_fx"],
        captured_at="2026-08-03T20:01:00Z",
    )
    ledger.flush_observations([("017730", old)], {}, path=path)

    result = ledger.flush_observations([("017730", rejected)], {}, path=path)
    stored = ledger.read_store(path)

    assert result == {"observed": 0, "paired": 0, "written": True}
    assert stored["funds"]["017730"]["pending"][0]["eligible"] is False
    assert stored["funds"]["017730"]["pending"][0]["gate_reasons"] == ["missing_fx"]


def test_timestamp_or_monotonic_quote_age_alone_does_not_rewrite(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    old = _observation(
        captured_at="2026-08-03T20:00:00Z",
        pipeline_health={"quote_age_seconds": 60, "freshness_gate_passed": True},
    )
    later_same_evidence = _observation(
        captured_at="2026-08-03T21:00:00Z",
        pipeline_health={"quote_age_seconds": 120, "freshness_gate_passed": True},
    )
    ledger.flush_observations([("017730", old)], {}, path=path)

    result = ledger.flush_observations(
        [("017730", later_same_evidence)], {}, path=path,
    )
    stored = ledger.read_store(path)

    assert result == {"observed": 0, "paired": 0, "written": False}
    assert stored["funds"]["017730"]["pending"][0]["captured_at"] == (
        "2026-08-03T20:00:00Z"
    )


def test_corrupt_existing_store_is_refused_without_overwrite(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    original = '{"_schema_version":1,"funds":{"017730":{"pending":"bad"}}}'
    path.write_text(original, encoding="utf-8")
    with pytest.raises(ledger.LedgerError):
        ledger.flush_observations([("017730", _observation())], {}, path=path)
    assert path.read_text(encoding="utf-8") == original


def test_noncanonical_existing_row_is_refused(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    ledger.flush_observations(
        [("017730", _observation())], {}, path=path,
        now="2026-08-04T00:00:00Z",
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["funds"]["017730"]["pending"][0]["estimate"] = 0.4200001
    path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ledger.LedgerError):
        ledger.read_store(path)


def test_eligible_row_with_gate_reasons_is_refused(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    obs = _observation(eligible=True, gate_reasons=["missing_fx"])
    path.write_text(json.dumps({
        "_schema_version": ledger.SCHEMA_VERSION,
        "funds": {"017730": {"pending": [obs], "paired": []}},
    }), encoding="utf-8")

    with pytest.raises(ledger.LedgerError, match="自相矛盾"):
        ledger.read_store(path)


def test_v1_rows_are_reconstructed_only_when_identity_is_deterministic(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    backup = tmp_path / "valuation_replay_ledger.schema-v1.json"
    reconstructed = _legacy_observation()
    archived = _legacy_observation(
        candidate="fit",
        formula_version="fit_bias_corrected_v2",
        pipeline_health={"fx_ok": True, "session_aligned": True},
        display_policy_version="",
    )
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [reconstructed, archived], "paired": []}},
    }), encoding="utf-8")
    backup.write_bytes(path.read_bytes())
    _attestation, identity = _write_migration_attestation(backup)

    # 公开只读入口没有已核准的迁移计划,无从核对身份 → 一律归档,绝不产出正式证据,
    # 也不改盘上文件。
    unplanned = ledger.read_store(path)["funds"]["017730"]["pending"]
    assert [row["identity_status"] for row in unplanned] == [
        ledger.IDENTITY_ARCHIVED_UNVERIFIED, ledger.IDENTITY_ARCHIVED_UNVERIFIED,
    ]
    assert [row["identity_complete"] for row in unplanned] == [False, False]
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1

    # 只有带 attestation 的首写按计划逐行处置:身份可完整重建的那条才是正式证据。
    ledger.flush_observations(
        [], {}, path=path, now="2026-08-05T00:00:00Z",
        migration_backup_path=backup,
        migration_identity_fingerprint=identity,
    )
    persisted = json.loads(path.read_text(encoding="utf-8"))
    rows = persisted["funds"]["017730"]["pending"]

    assert persisted["_schema_version"] == ledger.SCHEMA_VERSION
    assert rows[0]["identity_status"] == ledger.IDENTITY_RECONSTRUCTED_V1
    assert rows[0]["identity_complete"] is True
    assert rows[0]["legacy_observation_id"] == reconstructed["id"]
    assert rows[1]["identity_status"] == ledger.IDENTITY_ARCHIVED_UNVERIFIED
    assert rows[1]["identity_complete"] is False


def test_public_read_api_cannot_be_handed_a_migration_plan(tmp_path):
    """公开读取入口不接受任何 plan —— 否则离线 replay/CI 就能不经备份与证明升级正式证据。"""
    path = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [_legacy_observation()], "paired": []}},
    }), encoding="utf-8")
    plan = {"017730": "us"}

    with pytest.raises(TypeError):
        ledger.read_store(path, target_families=plan)
    with pytest.raises(TypeError):
        ledger.read_store_with_meta(path, target_families=plan)
    with pytest.raises(TypeError):
        ledger.read_store_bytes_with_meta(path.read_bytes(), target_families=plan)

    # 三个入口的实际产出必须一致地只归档。
    store, meta = ledger.read_store_with_meta(path)
    row = store["funds"]["017730"]["pending"][0]
    assert row["identity_status"] == ledger.IDENTITY_ARCHIVED_UNVERIFIED
    assert row["identity_complete"] is False
    assert ledger.read_store(path) == store
    assert ledger.read_store_bytes_with_meta(path.read_bytes()) == (store, meta)


def test_read_store_with_meta_requires_real_file_and_reports_v1_migration(tmp_path):
    path = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {
            "017730": {
                "pending": [_legacy_observation()],
                "paired": [_legacy_observation(
                    target_nav_date="2026-08-02",
                    captured_at="2026-08-02T20:00:00Z",
                    official=0.3,
                    diff=0.12,
                    paired_at="2026-08-04T00:00:00Z",
                )],
            },
        },
    }), encoding="utf-8")

    store, meta = ledger.read_store_with_meta(path)

    assert store["_schema_version"] == ledger.SCHEMA_VERSION
    # 无计划 → 两条行都只能归档,逐原因码全部落在 archived_no_migration_plan。
    assert meta == {
        "source_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "target_schema_version": ledger.SCHEMA_VERSION,
        "migrated_in_memory": True,
        "fund_count": 1,
        "pending_rows": 1,
        "paired_rows": 1,
        "reconstructed_rows": 0,
        "archived_unverified_rows": 2,
        "migration_dispositions": {
            "reconstructed": 0,
            "archived_not_held": 0,
            "archived_unresolved_target": 0,
            "archived_incomplete_identity": 0,
            "archived_target_identity_mismatch": 0,
            "archived_no_migration_plan": 2,
        },
    }
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1

    with pytest.raises(ledger.LedgerError, match="不存在"):
        ledger.read_store_with_meta(tmp_path / "missing.json")


def test_inspect_migration_plan_reports_counts_without_exposing_rows(tmp_path):
    """preflight 复用首写的逐行处置核对计划,但只拿回计数,拿不到可消费的正式行。"""
    path = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {
            # 当前持仓、身份可完整重建 → reconstructed。
            "017730": {"pending": [_legacy_observation()], "paired": []},
            # 已移出持仓的孤儿行 → archived_not_held。
            "999999": {"pending": [_legacy_observation("999999")], "paired": []},
            # 当前持仓但身份不完整 → archived_incomplete_identity。
            "018229": {"pending": [
                _legacy_observation("018229", display_policy_version=""),
            ], "paired": []},
        },
    }), encoding="utf-8")
    payload = path.read_bytes()

    plan = ledger.inspect_migration_plan(
        payload, target_families={"017730": "us", "018229": "us"},
    )

    assert plan["collector_started_at"] == "2026-08-01T00:00:00Z"
    assert plan["migration"]["source_schema_version"] == ledger.LEGACY_SCHEMA_VERSION
    assert plan["migration"]["migrated_in_memory"] is True
    assert plan["migration"]["reconstructed_rows"] == 1
    assert plan["migration"]["archived_unverified_rows"] == 2
    assert plan["migration"]["migration_dispositions"] == {
        "reconstructed": 1,
        "archived_not_held": 1,
        "archived_unresolved_target": 0,
        "archived_incomplete_identity": 1,
        "archived_target_identity_mismatch": 0,
        "archived_no_migration_plan": 0,
    }
    # 返回值里没有任何 observation:计数与 collector 身份之外什么都不外泄。
    assert set(plan) == {"collector_started_at", "migration"}
    assert "017730" not in json.dumps(plan)

    # 持仓行与计划矛盾时单列 mismatch,首写闸据此 fail-closed。
    mismatch = ledger.inspect_migration_plan(
        payload, target_families={"017730": "cn", "018229": "us"},
    )
    assert mismatch["migration"]["migration_dispositions"][
        "archived_target_identity_mismatch"
    ] == 1

    # 计划是必填且严格校验的,不存在「不带计划的 inspect」这条降级路径。
    with pytest.raises(TypeError):
        ledger.inspect_migration_plan(payload)
    for bad in (None, [("017730", "us")], {"017730": "CN"}, {"017730": None}):
        with pytest.raises(ledger.LedgerError, match="target identity"):
            ledger.inspect_migration_plan(payload, target_families=bad)


def test_read_store_with_meta_counts_archived_unverified_rows(tmp_path):
    path = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "funds": {"017730": {"pending": [
            _legacy_observation(display_policy_version=""),
        ], "paired": []}},
    }), encoding="utf-8")

    _store, meta = ledger.read_store_with_meta(path)

    assert meta["reconstructed_rows"] == 0
    assert meta["archived_unverified_rows"] == 1
    assert meta["migration_dispositions"]["archived_no_migration_plan"] == 1

    # 同一条行在计划下的真实处置仍是「持仓但身份不完整」,preflight 因此不会误报为孤儿。
    plan = ledger.inspect_migration_plan(
        path.read_bytes(), target_families={"017730": "us"},
    )
    assert plan["migration"]["migration_dispositions"][
        "archived_incomplete_identity"
    ] == 1


def test_read_store_with_meta_wraps_invalid_utf8_as_ledger_error(tmp_path):
    path = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_bytes(b"\xff\xfe")

    with pytest.raises(ledger.LedgerError, match="不可读/损坏"):
        ledger.read_store_with_meta(path)


def test_ordinary_flush_persists_a_valid_v1_store_as_schema_v2(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    backup = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [_legacy_observation()], "paired": []}},
    }), encoding="utf-8")
    backup.write_bytes(path.read_bytes())
    _attestation, identity = _write_migration_attestation(backup)

    result = ledger.flush_observations(
        [], {}, path=path, now="2026-08-05T00:00:00Z",
        migration_backup_path=backup,
        migration_identity_fingerprint=identity,
    )
    persisted = json.loads(path.read_text(encoding="utf-8"))

    assert result == {"observed": 0, "paired": 0, "written": True}
    assert persisted["_schema_version"] == ledger.SCHEMA_VERSION
    assert persisted["funds"]["017730"]["pending"][0]["identity_status"] == (
        ledger.IDENTITY_RECONSTRUCTED_V1
    )


def _write_v1_pair(tmp_path):
    """live + backup:017730 仍在持仓,999999 已移出持仓(只剩旧账行)。"""
    path = tmp_path / "valuation_replay_ledger.json"
    backup = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {
            "017730": {"pending": [_legacy_observation()], "paired": []},
            "999999": {"pending": [_legacy_observation("999999")], "paired": []},
        },
    }), encoding="utf-8")
    backup.write_bytes(path.read_bytes())
    return path, backup


def test_first_write_permanently_archives_rows_of_funds_that_left_the_portfolio(tmp_path):
    """孤儿行的身份字段齐备,但从未被任何 preflight 核对过 → 只能永久归档。"""
    path, backup = _write_v1_pair(tmp_path)
    _attestation, identity = _write_migration_attestation(backup)

    result = ledger.flush_observations(
        [], {}, path=path, now="2026-08-05T00:00:00Z",
        migration_backup_path=backup,
        migration_identity_fingerprint=identity,
    )
    persisted = json.loads(path.read_text(encoding="utf-8"))
    held = persisted["funds"]["017730"]["pending"][0]
    orphan = persisted["funds"]["999999"]["pending"][0]

    assert result["written"] is True
    assert held["identity_status"] == ledger.IDENTITY_RECONSTRUCTED_V1
    assert held["identity_complete"] is True
    assert orphan["identity_status"] == ledger.IDENTITY_ARCHIVED_UNVERIFIED
    assert orphan["identity_complete"] is False
    # 归档不是因为字段缺失:同一条行的身份轴齐备,只是无从核对。
    assert orphan["alignment_mode"] and orphan["display_policy_version"]
    assert backup.read_bytes() != path.read_bytes()
    assert json.loads(backup.read_text(encoding="utf-8"))["_schema_version"] == 1

    # live 已是 v2:后续 flush 不再走迁移闸,也不会把归档行升级回正式证据。
    ledger.flush_observations([], {}, path=path, now="2026-08-06T00:00:00Z")
    again = json.loads(path.read_text(encoding="utf-8"))
    assert again["funds"]["999999"]["pending"][0] == orphan


def test_first_write_rejects_a_tampered_migration_plan(tmp_path):
    path, backup = _write_v1_pair(tmp_path)
    attestation, identity = _write_migration_attestation(backup)
    attested = json.loads(attestation.read_text(encoding="utf-8"))

    # ① 把孤儿基金塞进计划:指纹不再匹配 writer 必须出示的那一个。
    attestation.write_text(json.dumps({
        **attested,
        "target_families": {**attested["target_families"], "999999": "us"},
    }), encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="迁移计划与 identity fingerprint 不一致"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-05T00:00:00Z",
            migration_backup_path=backup,
            migration_identity_fingerprint=identity,
        )

    # ② 退回旧 attestation 形状(无计划)同样 fail-closed,不存在「旧证明照旧放行」。
    legacy_shape = {k: v for k, v in attested.items() if k != "target_families"}
    attestation.write_text(json.dumps(legacy_shape), encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="target identity 非法"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-05T00:00:00Z",
            migration_backup_path=backup,
            migration_identity_fingerprint=identity,
        )

    # ③ 只改 schema 版本号也逐字段不匹配。
    attestation.write_text(json.dumps({**attested, "schema": "old_v1"}), encoding="utf-8")
    with pytest.raises(ledger.LedgerError, match="attestation 与当前迁移契约不一致"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-05T00:00:00Z",
            migration_backup_path=backup,
            migration_identity_fingerprint=identity,
        )
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1


def test_first_write_fails_closed_when_a_held_row_contradicts_the_plan(tmp_path):
    """计划说 017730 现在是 cn,旧行却是 us/holding 身份 —— 首写闸必须停下。"""
    path, backup = _write_v1_pair(tmp_path)
    _attestation, identity = _write_migration_attestation(
        backup, {"017730": "cn", "999999": "cn"},
    )

    with pytest.raises(ledger.LedgerError, match="目标身份不匹配"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-05T00:00:00Z",
            migration_backup_path=backup,
            migration_identity_fingerprint=identity,
        )
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1


def test_v1_flush_requires_an_exact_validated_backup(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    backup = tmp_path / "valuation_replay_ledger.schema-v1.json"
    payload = {
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [_legacy_observation()], "paired": []}},
    }
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ledger.LedgerError, match=ledger.MIGRATION_BACKUP_ENV):
        ledger.flush_observations([], {}, path=path, now="2026-08-05T00:00:00Z")
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1

    backup.write_text(json.dumps({**payload, "collector_started_at": "2026-08-02T00:00:00Z"}), encoding="utf-8")
    identity = ledger.migration_identity_fingerprint({"017730": "us"})
    with pytest.raises(ledger.LedgerError, match="不一致"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-05T00:00:00Z",
            migration_backup_path=backup,
            migration_identity_fingerprint=identity,
        )
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1

    backup.write_bytes(path.read_bytes())
    with pytest.raises(ledger.LedgerError, match="preflight attestation"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-05T00:00:00Z",
            migration_backup_path=backup,
            migration_identity_fingerprint=identity,
        )
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1

    _attestation, identity = _write_migration_attestation(backup)
    result = ledger.flush_observations(
        [], {}, path=path, now="2026-08-05T00:00:00Z",
        migration_backup_path=backup,
        migration_identity_fingerprint=identity,
    )
    assert result["written"] is True
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 2


def test_v1_flush_reads_backup_path_from_service_environment(tmp_path, monkeypatch):
    path = tmp_path / "valuation_replay_ledger.json"
    backup = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [_legacy_observation()], "paired": []}},
    }), encoding="utf-8")
    backup.write_bytes(path.read_bytes())
    _attestation, identity = _write_migration_attestation(backup)
    monkeypatch.setenv(ledger.MIGRATION_BACKUP_ENV, str(backup))
    monkeypatch.setenv(ledger.MIGRATION_IDENTITY_ENV, identity)

    result = ledger.flush_observations(
        [], {}, path=path, now="2026-08-05T00:00:00Z",
    )

    assert result["written"] is True
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 2


def test_explicit_identity_overrides_environment_and_is_ignored_after_v2(tmp_path, monkeypatch):
    """monitor 重算失败时显式传空值必须压过父环境残留;live 已是 v2 后该参数不再参与。"""
    path = tmp_path / "valuation_replay_ledger.json"
    backup = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [_legacy_observation()], "paired": []}},
    }), encoding="utf-8")
    backup.write_bytes(path.read_bytes())
    _attestation, identity = _write_migration_attestation(backup)
    monkeypatch.setenv(ledger.MIGRATION_BACKUP_ENV, str(backup))
    monkeypatch.setenv(ledger.MIGRATION_IDENTITY_ENV, identity)

    with pytest.raises(ledger.LedgerError, match="identity fingerprint 非法"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-05T00:00:00Z",
            migration_identity_fingerprint="",
        )
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1

    assert ledger.flush_observations(
        [], {}, path=path, now="2026-08-05T00:00:00Z",
        migration_identity_fingerprint=identity,
    )["written"] is True
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 2

    # live 已是 v2:迁移闸整段跳过,同一个非法值不再参与判断,也不抛错。
    assert ledger.flush_observations(
        [], {}, path=path, now="2026-08-06T00:00:00Z",
        migration_identity_fingerprint="",
    ) == {"observed": 0, "paired": 0, "written": False}
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 2


def test_read_store_bytes_with_meta_matches_the_path_loader(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [_legacy_observation()], "paired": []}},
    }), encoding="utf-8")

    assert ledger.read_store_bytes_with_meta(path.read_bytes()) == (
        ledger.read_store_with_meta(path)
    )
    with pytest.raises(ledger.LedgerError, match="不可读/损坏"):
        ledger.read_store_bytes_with_meta(b"\xff\xfe")


def test_v1_flush_rejects_attestation_after_mode_contract_changes(tmp_path, monkeypatch):
    from core.valuation import nav_alignment

    path = tmp_path / "valuation_replay_ledger.json"
    backup = tmp_path / "valuation_replay_ledger.schema-v1.json"
    path.write_text(json.dumps({
        "_schema_version": ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [_legacy_observation()], "paired": []}},
    }), encoding="utf-8")
    backup.write_bytes(path.read_bytes())
    _attestation, identity = _write_migration_attestation(backup)
    monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "999999", {
        "mode": nav_alignment.NAV_DAY_MODE_US_SAME,
        "changed_at": "2026-08-19T00:00:00Z",
    })

    with pytest.raises(ledger.LedgerError, match="preflight attestation"):
        ledger.flush_observations(
            [], {}, path=path, now="2026-08-20T00:00:00Z",
            migration_backup_path=backup,
            migration_identity_fingerprint=identity,
        )
    assert json.loads(path.read_text(encoding="utf-8"))["_schema_version"] == 1


def test_noncanonical_fund_key_and_paired_timestamp_are_refused(tmp_path):
    path = tmp_path / "valuation_replay_ledger.json"
    official = {"017730": {"2026-08-03": 0.30}}
    ledger.flush_observations(
        [("017730", _observation())], {}, path=path,
        now="2026-08-04T00:00:00Z",
    )
    ledger.flush_observations(
        [], official, path=path,
        now="2026-08-05T00:00:00Z",
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["funds"]["017730"]["paired"][0]["paired_at"] = "2026-08-05T00:00:00+00:00"
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ledger.LedgerError):
        ledger.read_store(path)

    raw["funds"]["017730"]["paired"][0]["paired_at"] = "2026-08-05T00:00:00Z"
    raw["funds"][" 017730"] = raw["funds"].pop("017730")
    path.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ledger.LedgerError):
        ledger.read_store(path)


def test_known_official_dates_include_actual_and_paired_history():
    cache = {"017730": {
        "actual": {"date": "20260802", "rate": 0.1},
        "error_history": [{"date": "2026-08-01", "official": 0.2}],
    }}
    assert ledger.known_official_dates(cache)["017730"] == frozenset({
        "2026-08-01", "2026-08-02",
    })


def test_conflicting_duplicate_official_rows_are_not_used_for_pairing():
    cache = {"017730": {"error_history": [
        {"date": "2026-08-01", "official": 0.2},
        {"date": "2026-08-01", "official": 0.3},
    ]}}

    assert ledger.official_rates_from_cache(cache) == {}


def test_monitor_collector_keeps_holding_rejected_by_runtime_freshness():
    from core.engine.monitor import LiveMonitorEngine
    from core.valuation.holding_basket import FORMULA_VERSION

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    snap = {
        "rate": 0.42,
        "formula_version": FORMULA_VERSION,
        "eligible": True,
        "basket_nav_date": "20260801",
        "basket_fingerprint": "basket-a",
        "quote_coverage_ratio": 0.7,
        "fresh_quote_coverage_ratio": 0.7,
        "quote_refresh_oldest_ts": 1.0,  # deliberately fails the current 20-minute rule
        "nav_covered_pct": 35,
        "disclosed_nav_pct": 50,
        "accounting_nav_dates": ["20260801"],
        "diagnostics": [],
        "missing_quotes": [],
        "sleeves": {"US": {"quote_count": 8}},
    }
    eng._collect_replay_observations(
        code="017730",
        entry={},
        strat={"anchor": "usNDX"},
        target_date="20260801",
        candidate_rates={"fit": 0.5},
        shadow_rates={},
        model_shadow_snap=snap,
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={"USDCNH": {"change_pct": 0.1}},
    )
    rows = {row["candidate"]: row for _code, row in eng._cycle_replay_observations}
    assert rows["fit"]["selected"] is True
    assert rows["fit"]["candidate_identity"] == "anchor:usNDX"
    assert rows["holding_top10"]["eligible"] is False
    assert "runtime_wall_clock_freshness_failed" in rows["holding_top10"]["gate_reasons"]
    # Wall-clock age is diagnostic only; the sidecar preserves the raw estimate for 0A.
    assert rows["holding_top10"]["estimate"] == 0.42


def test_monitor_collector_labels_anchorless_bond_as_closed_cn_evidence():
    from core.engine.monitor import LiveMonitorEngine

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    eng._collect_replay_observations(
        code="018277",
        entry={},
        strat={"anchor": "NONE", "algo_id": "BOND"},
        target_date="20260731",
        candidate_rates={"fit": 0.2},
        shadow_rates={},
        model_shadow_snap={},
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={},
    )

    row = eng._cycle_replay_observations[0][1]
    assert row["session_family"] == "cn"
    assert row["capture_phase"] == ledger.CAPTURE_PHASE_SESSION_CLOSED


def test_monitor_collector_uses_fund_target_market_for_cn_proxy_qdii_identity():
    from core.engine.monitor import LiveMonitorEngine

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    eng._collect_replay_observations(
        code="999229",
        entry={},
        strat={"anchor": "sh513100", "algo_id": "INDEX"},
        name="示例纳斯达克100(QDII)",
        target_date="20260731",
        candidate_rates={"fit": 0.2},
        shadow_rates={},
        model_shadow_snap={},
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={},
    )

    row = eng._cycle_replay_observations[0][1]
    assert row["session_family"] == "us"
    assert row["alignment_mode"] == "us_nav_day:us_same_day"


def test_monitor_collector_keeps_basket_alignment_separate_from_quote_sleeves():
    from core.engine.monitor import LiveMonitorEngine
    from core.valuation.holding_basket import FORMULA_VERSION

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    snap = {
        "rate": 0.42,
        "formula_version": FORMULA_VERSION,
        "eligible": True,
        "basket_nav_date": "20260731",
        "basket_fingerprint": "basket-mixed",
        "quote_coverage_ratio": 0.8,
        "fresh_quote_coverage_ratio": 0.8,
        "quote_refresh_oldest_ts": 1.0,
        "missing_quotes": [],
        "sleeves": {
            "US": {"quote_count": 4},
            "HK": {"quote_count": 4},
        },
    }
    eng._collect_replay_observations(
        code="999230",
        entry={},
        strat={"anchor": "sh513100", "algo_id": "INDEX"},
        name="示例全球优质企业混合(QDII)",
        target_date="20260731",
        candidate_rates={},
        shadow_rates={},
        model_shadow_snap=snap,
        selected_method="",
        holding_candidate_rate=0.42,
        prices={},
        fx_rates={
            "USDCNH": {"change_pct": 0.1},
            "HKDCNH": {"change_pct": 0.1},
        },
    )

    row = eng._cycle_replay_observations[0][1]
    assert row["session_family"] == "qdii"
    assert row["alignment_mode"] == (
            "basket_nav_date_equals_target:us_nav_day:us_same_day"
    )
    assert row["capture_phase"] == ledger.CAPTURE_PHASE_SESSION_CLOSED


def test_monitor_collector_separates_low_fresh_coverage_from_wall_clock_age():
    import time

    from core.engine.monitor import LiveMonitorEngine
    from core.valuation.holding_basket import FORMULA_VERSION

    snap = {
        "rate": 0.42,
        "formula_version": FORMULA_VERSION,
        "eligible": True,
        "basket_nav_date": "20260801",
        "basket_fingerprint": "basket-a",
        "quote_coverage_ratio": 0.7,
        "fresh_quote_coverage_ratio": 0.2,
        "quote_refresh_oldest_ts": time.time(),
        "missing_quotes": [],
        "sleeves": {"US": {"quote_count": 8}},
    }

    reasons = LiveMonitorEngine._holding_replay_gate_reasons(
        "017730", snap, "20260801", {"USDCNH": {"change_pct": 0.1}},
    )

    assert "fresh_coverage_below_threshold" in reasons
    assert "runtime_wall_clock_freshness_failed" not in reasons


def test_monitor_collector_fails_closed_for_shadow_anchor_without_fx():
    from core.engine.monitor import LiveMonitorEngine

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    eng._collect_replay_observations(
        code="017730",
        entry={},
        strat={"anchor": "usNDX"},
        target_date="20260731",
        candidate_rates={},
        shadow_rates={"usINX": 0.4, "sh513100": 0.3},
        model_shadow_snap={},
        selected_method="",
        holding_candidate_rate=None,
        prices={"usINX": {"date": "20260731"}},
        fx_rates={},
    )

    rows = {row["candidate"]: row for _code, row in eng._cycle_replay_observations}
    assert rows["shadow:usINX"]["eligible"] is False
    assert rows["shadow:usINX"]["gate_reasons"] == ["fx_unavailable_or_out_of_range"]
    assert rows["shadow:usINX"]["pipeline_health"]["fx_ok"] is False
    assert rows["shadow:sh513100"]["eligible"] is True
    assert rows["shadow:sh513100"]["pipeline_health"]["fx_ok"] is True


def test_monitor_collector_drops_targets_already_official_at_cycle_start():
    from core.engine.monitor import LiveMonitorEngine

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {"A": frozenset({"2026-08-01"})}
    eng._collect_replay_observations(
        code="A",
        entry={},
        strat={"anchor": "usNDX"},
        target_date="20260801",
        candidate_rates={"fit": 0.5},
        shadow_rates={},
        model_shadow_snap={},
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={},
    )
    assert eng._cycle_replay_observations == []
    assert eng._cycle_replay_producer_diagnostics["discard_reasons"] == {
        "official_already_known": 1,
    }


def test_monitor_early_discard_uses_same_per_observation_unit_as_acceptance():
    from core.engine.monitor import LiveMonitorEngine

    def collect(known):
        eng = LiveMonitorEngine()
        eng._cycle_replay_observations = []
        eng._cycle_known_official_dates = (
            {"A": frozenset({"2026-08-01"})} if known else {}
        )
        eng._collect_replay_observations(
            code="A",
            entry={},
            strat={"anchor": "usNDX", "algo_id": "INDEX"},
            name="Synthetic QDII",
            market_group="海外",
            target_date="20260801",
            candidate_rates={"fit": 0.2},
            shadow_rates={"usINX": 0.3},
            model_shadow_snap={},
            selected_method="fit",
            holding_candidate_rate=None,
            prices={"usINX": {"date": "20260731"}},
            fx_rates={"USDCNH": {"change_pct": 0.0}},
        )
        return eng._cycle_replay_producer_diagnostics

    rejected = collect(True)
    accepted = collect(False)

    # 基础候选 fit 一条 + 影子锚一条(v1.16.0 之前还有 gsz / hybrid 两条)
    assert rejected == {
        "attempted": 2,
        "accepted": 0,
        "discarded": 2,
        "discard_reasons": {"official_already_known": 2},
    }
    assert accepted == {
        "attempted": 2,
        "accepted": 2,
        "discarded": 0,
        "discard_reasons": {},
    }


def test_monitor_collector_counts_missing_target_per_candidate_observation():
    from core.engine.monitor import LiveMonitorEngine

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    eng._collect_replay_observations(
        code="A",
        entry={},
        strat={"anchor": "usNDX", "algo_id": "INDEX"},
        target_date="",
        candidate_rates={"fit": 0.1},
        shadow_rates={"usINX": 0.3},
        model_shadow_snap={"rate": 0.2},
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={},
    )

    counts = eng._cycle_replay_producer_diagnostics
    assert counts["attempted"] == counts["discarded"] == 3 and counts["accepted"] == 0   # fit + 影子锚 + 持仓穿透
    assert counts["discard_reasons"] == {"target_nav_date_invalid": 3}


def test_monitor_collector_drops_official_first_seen_during_current_cycle():
    from core.engine.monitor import LiveMonitorEngine

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    eng._collect_replay_observations(
        code="A",
        entry={"actual": {"date": "2026-08-01", "rate": 0.2}},
        strat={"anchor": "usNDX"},
        target_date="20260801",
        candidate_rates={"fit": 0.5},
        shadow_rates={},
        model_shadow_snap={},
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={},
    )
    assert eng._cycle_replay_observations == []


def test_monitor_collector_reports_pair_specific_fx_failure_as_unhealthy():
    from core.engine.monitor import LiveMonitorEngine
    from core.valuation.holding_basket import FORMULA_VERSION

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    snap = {
        "rate": 0.42,
        "formula_version": FORMULA_VERSION,
        "eligible": True,
        "basket_nav_date": "20260801",
        "basket_fingerprint": "basket-a",
        "quote_coverage_ratio": 0.7,
        "fresh_quote_coverage_ratio": 0.7,
        "quote_refresh_oldest_ts": 1.0,
        "missing_quotes": [],
        "sleeves": {"US": {"quote_count": 8}},
    }

    eng._collect_replay_observations(
        code="017730",
        entry={},
        strat={"anchor": "usNDX"},
        target_date="20260801",
        candidate_rates={},
        shadow_rates={},
        model_shadow_snap=snap,
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={},
    )

    row = eng._cycle_replay_observations[0][1]
    assert "usdcnh_missing" in row["gate_reasons"]
    assert row["pipeline_health"]["fx_ok"] is False


def test_monitor_collector_counts_unknown_target_family_instead_of_silent_drop():
    from core.engine.monitor import LiveMonitorEngine

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    eng._collect_replay_observations(
        code="PRIVATE_FUND_MARKER",
        entry={},
        strat={"anchor": "NONE", "algo_id": "BASIC"},
        target_date="20260801",
        candidate_rates={"fit": 0.5},
        shadow_rates={},
        model_shadow_snap={},
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={},
    )

    diagnostics = eng._cycle_replay_producer_diagnostics
    assert eng._cycle_replay_observations == []
    assert diagnostics["attempted"] == diagnostics["discarded"] == 1
    assert diagnostics["accepted"] == 0
    assert diagnostics["discard_reasons"]["session_family_unknown"] == 1
    assert "PRIVATE_FUND_MARKER" not in json.dumps(diagnostics)


def _collect_with_holding(snap, *, candidate_rates=None, target_date="20260801",
                          diagnostics=None):
    """v1.12.8 holding 估值缺值 / 坏数用例:017730 / usNDX,与本文件既有收集器用例同构。"""
    from core.engine.monitor import LiveMonitorEngine

    eng = LiveMonitorEngine()
    eng._cycle_replay_observations = []
    eng._cycle_known_official_dates = {}
    eng._cycle_replay_producer_diagnostics = (
        {"attempted": 0, "accepted": 0, "discarded": 0, "discard_reasons": {}}
        if diagnostics is None else diagnostics
    )
    eng._collect_replay_observations(
        code="017730",
        entry={},
        strat={"anchor": "usNDX"},
        target_date=target_date,
        candidate_rates={} if candidate_rates is None else candidate_rates,
        shadow_rates={},
        model_shadow_snap=snap,
        selected_method="fit",
        holding_candidate_rate=None,
        prices={},
        fx_rates={"USDCNH": {"change_pct": 0.1}},
    )
    rows = {row["candidate"]: row for _code, row in eng._cycle_replay_observations}
    return rows, eng._cycle_replay_producer_diagnostics


def _holding_snap(rate, mixed):
    from core.valuation.holding_basket import FORMULA_VERSION

    return {
        "rate": rate,
        "mixed_nowcast_rate": mixed,
        "formula_version": FORMULA_VERSION,
        "eligible": rate is not None,
        "basket_nav_date": "20260801" if rate is not None else "",
        "basket_fingerprint": "basket-a",
        "quote_coverage_ratio": 0.7,
        "fresh_quote_coverage_ratio": 0.7,
        "quote_refresh_oldest_ts": 1.0,
        "missing_quotes": [],
        "sleeves": {"US": {"quote_count": 8}},
    }


def test_monitor_collector_skips_holding_without_any_estimate_like_base_candidates():
    """v1.12.8:生产者在没有任何一条腿可用报价时给出 rate 与 mixed_nowcast_rate 同为 None,
    这是正常缺值不是坏数 —— 与基础候选「estimate is None → continue」一致直接跳过:不追加观测、
    不计 attempted / discarded、不落任何拒绝原因(prod 每轮 1 条 estimate_non_finite WARNING 的形态)。"""
    import copy

    from core.valuation import holding_basket

    snap = holding_basket.build_holding_top10_candidate(
        [{"code": "AAPL", "name": "Apple", "position_pct": 8.0,
          "market": "US", "currency": "USD"}],
        fx_rates={"USDCNH": {"change_pct": 0.1}},
    )
    assert snap["rate"] is None and snap["mixed_nowcast_rate"] is None
    before = {
        "attempted": 3,
        "accepted": 2,
        "discarded": 1,
        "discard_reasons": {"official_already_known": 1},
    }

    rows, diagnostics = _collect_with_holding(snap, diagnostics=copy.deepcopy(before))

    assert rows == {}
    assert diagnostics == before


@pytest.mark.parametrize(("rate", "mixed", "estimate", "phase"), [
    (0.0, None, 0.0, ledger.CAPTURE_PHASE_SESSION_CLOSED),
    (0.0, 0.37, 0.0, ledger.CAPTURE_PHASE_SESSION_CLOSED),
    (None, 0.37, 0.37, ledger.CAPTURE_PHASE_IN_PROGRESS),
])
def test_monitor_collector_keeps_holding_with_an_available_estimate(rate, mixed, estimate, phase):
    """有效零值照常收集(零值 rate 不当缺失、不退回 mixed);只有 mixed 时照旧追加并标 in_progress。"""
    rows, diagnostics = _collect_with_holding(_holding_snap(rate, mixed))

    assert rows["holding_top10"]["estimate"] == estimate
    assert rows["holding_top10"]["capture_phase"] == phase
    assert diagnostics == {
        "attempted": 1, "accepted": 1, "discarded": 0, "discard_reasons": {},
    }


@pytest.mark.parametrize(("rate", "mixed"), [
    (float("inf"), None),
    (float("nan"), None),
    (None, float("inf")),
    (float("inf"), 0.37),
])
def test_monitor_collector_hard_rejects_selected_non_finite_holding_estimate(rate, mixed):
    """坏数照旧硬拒绝:被选中的估值非有限 → estimate_non_finite;rate 在但非有限时不退回
    mixed(有效的 mixed 不得掩盖坏 rate)。"""
    rows, diagnostics = _collect_with_holding(_holding_snap(rate, mixed))

    assert "holding_top10" not in rows
    assert diagnostics["attempted"] == diagnostics["discarded"] == 1
    assert ledger.producer_hard_discard_counts(diagnostics) == {"estimate_non_finite": 1}


def test_holding_attempt_count_excludes_snapshot_without_any_estimate():
    """整目标早退(日期非法 / 官净已知)按 observation_attempts 计数:两者同缺的 holding 快照
    不是一次观测尝试,计 0;带任一估值(含坏数)的快照计 1。"""
    from core.engine.monitor import LiveMonitorEngine

    count = LiveMonitorEngine._replay_observation_attempt_count
    assert count({}, {}, _holding_snap(None, None)) == 0
    assert count({}, {}, _holding_snap(0.42, None)) == 1
    assert count({}, {}, _holding_snap(None, 0.37)) == 1
    assert count({}, {}, _holding_snap(float("inf"), None)) == 1
    assert count({}, {}, {}) == 0

    _rows, diagnostics = _collect_with_holding(
        _holding_snap(None, None), candidate_rates={"fit": 0.5}, target_date="",
    )
    assert diagnostics == {
        "attempted": 1,
        "accepted": 0,
        "discarded": 1,
        "discard_reasons": {"target_nav_date_invalid": 1},
    }


def test_runtime_monitor_has_no_shadow_ledger_read_path():
    import inspect

    from core.engine.monitor import LiveMonitorEngine

    source = inspect.getsource(LiveMonitorEngine)
    assert "evidence_ledger.read_store" not in source
    assert "evidence_ledger.flush_observations" in source
    estimate_source = inspect.getsource(LiveMonitorEngine._estimate_fund)
    assert "if candidate_target_date and" not in estimate_source

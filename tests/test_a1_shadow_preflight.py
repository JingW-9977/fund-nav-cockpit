"""A1 schema-v1 migration preflight tests; local files only, no network."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from core.valuation import evidence_ledger
from core.valuation import nav_alignment

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "a1_shadow_preflight.py"
SPEC = importlib.util.spec_from_file_location("a1_shadow_preflight", SCRIPT)
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)


@pytest.fixture(autouse=True)
def legacy_alignment_contract(monkeypatch):
    """These migration fixtures were captured before the September fund was registered."""
    monkeypatch.setattr(nav_alignment, "_DEFAULT_US_NAV_DAY_CONFIG", {
        "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
        "changed_at": "2026-07-06T00:00:00Z",
    })
    monkeypatch.setattr(nav_alignment, "_FUND_US_NAV_DAY_CONFIG", {
        code: config for code, config in nav_alignment._FUND_US_NAV_DAY_CONFIG.items()
        if code != "018966"
    })


def _legacy_row(
    code="017730",
    *,
    candidate="fit",
    session_family="us",
    display_policy_version="display_policy_v2",
):
    row = {
        "target_nav_date": "2026-08-03",
        "candidate": candidate,
        "formula_version": "fit_bias_corrected_v2",
        "estimate": 0.42,
        "capture_phase": evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
        "session_family": session_family,
        "captured_at": "2026-08-03T20:00:00Z",
        "eligible": True,
        "selected": False,
        "official_known_at_capture": False,
        "pipeline_health": {"fx_ok": True, "session_aligned": True},
        "display_policy_version": display_policy_version,
        "candidate_identity": "anchor:usNDX",
    }
    row["id"] = "|".join((
        code,
        candidate,
        row["formula_version"],
        row["target_nav_date"],
        row["capture_phase"],
    ))
    return row


def _write_inputs(tmp_path, *, row=None, cache_strategy=None, fund=None):
    data_dir = tmp_path / "data"
    user_dir = data_dir / "users" / "admin"
    user_dir.mkdir(parents=True)
    ledger = data_dir / "valuation_replay_ledger.json"
    backup = data_dir / "valuation_replay_ledger.schema-v1.pre-a1.json"
    cache = data_dir / "quant_engine_cache.json"
    row = row or _legacy_row()
    ledger.write_text(json.dumps({
        "_schema_version": evidence_ledger.LEGACY_SCHEMA_VERSION,
        "collector_started_at": "2026-08-01T00:00:00Z",
        "funds": {"017730": {"pending": [row], "paired": []}},
    }), encoding="utf-8")
    cache.write_text(json.dumps({
        "017730": {"strategy": cache_strategy or {
            "anchor": "usNDX",
            "algo_id": "INDEX",
        }},
    }), encoding="utf-8")
    (user_dir / "funds.json").write_text(json.dumps({
        "_schema_version": 1,
        "funds": [fund or {
            "code": "017730",
            "name": "嘉实全球产业升级股票发起式(QDII)",
            "shares": "1",
            "cost": "1",
        }],
    }), encoding="utf-8")
    return data_dir, ledger, backup, cache


def _attest_v1(data_dir, ledger, backup, cache):
    preflight.create_v1_backup(ledger, backup)
    report = preflight.inspect_preflight(
        ledger,
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )
    preflight.write_preflight_attestation(backup, report)
    return report


def _flush_v1(ledger, backup, report):
    return evidence_ledger.flush_observations(
        [],
        {},
        path=ledger,
        now="2026-08-05T00:00:00Z",
        migration_backup_path=backup,
        migration_identity_fingerprint=report["identity_fingerprint"],
    )


def test_backup_is_exclusive_byte_exact_and_read_store_is_dry_run(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    original = ledger.read_bytes()

    result = preflight.create_v1_backup(ledger, backup)
    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert result["created"] is True
    assert backup.read_bytes() == original == ledger.read_bytes()
    assert json.loads(backup.read_text(encoding="utf-8"))["_schema_version"] == 1
    assert report["ready"] is True
    assert report["identity"]["target_identity_mismatches"] == 0
    # The plan dry-run stays in memory; neither source nor backup is rewritten to v2.
    assert json.loads(ledger.read_text(encoding="utf-8"))["_schema_version"] == 1
    assert json.loads(backup.read_text(encoding="utf-8"))["_schema_version"] == 1

    with pytest.raises(preflight.PreflightError, match="拒绝覆盖"):
        preflight.create_v1_backup(ledger, backup)


def test_archive_all_after_alignment_change_preserves_rows_without_promoting(tmp_path, monkeypatch):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    original = ledger.read_bytes()
    monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "018966", {
        "mode": nav_alignment.NAV_DAY_MODE_US_SAME,
        "changed_at": "2026-09-06T00:00:00Z",
    })
    preflight.create_v1_backup(ledger, backup)
    with pytest.raises(preflight.PreflightError, match="未晚于"):
        preflight.inspect_preflight(ledger, backup, cache_path=cache, data_dir=data_dir, user=None)
    report = preflight.inspect_preflight(
        ledger, backup, cache_path=cache, data_dir=data_dir, user=None, archive_legacy=True,
    )
    assert report["ready"] is True
    assert report["collector_started_after_alignment_change"] is False
    assert report["migration"]["reconstructed_rows"] == 0
    assert report["identity"]["archived_unverified_rows"] == 1
    assert ledger.read_bytes() == backup.read_bytes() == original
    assert preflight.main([
        "--ledger", str(ledger), "--backup", str(backup), "--cache", str(cache),
        "--data-dir", str(data_dir), "--archive-legacy", "--write-attestation", "--migrate",
        "--summary-json",
    ]) == 0
    stored = json.loads(ledger.read_text())
    assert stored["_schema_version"] == 2
    row = stored["funds"]["017730"]["pending"][0]
    assert row["identity_status"] == evidence_ledger.IDENTITY_ARCHIVED_UNVERIFIED
    assert row["identity_complete"] is False
    assert backup.read_bytes() == original
    # A later official pairing may annotate the archive, but cannot make it formal evidence.
    evidence_ledger.flush_observations([], {"017730": {"2026-08-03": 0.2}}, path=ledger)
    paired = evidence_ledger.read_store(ledger)["funds"]["017730"]["paired"]
    assert len(paired) == 1
    assert paired[0]["identity_status"] == evidence_ledger.IDENTITY_ARCHIVED_UNVERIFIED
    assert paired[0]["identity_complete"] is False
    followup = preflight.inspect_preflight(
        ledger, backup, cache_path=cache, data_dir=data_dir, user=None, archive_legacy=True,
    )
    assert followup["archive_legacy"] is True
    assert followup["migration_required"] is False


@pytest.mark.parametrize("flags", [[], ["--write-attestation", "--write-backup"]])
def test_migrate_rejects_missing_proof_flag_or_unreviewed_backup(tmp_path, flags):
    with pytest.raises(SystemExit) as exc:
        preflight.main(["--backup", str(tmp_path / "backup.json"), "--migrate", *flags])
    assert exc.value.code == 2
    assert not (tmp_path / "backup.json").exists()


def test_migrate_writer_failure_preserves_live_and_does_not_print_success(tmp_path, monkeypatch, capsys):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    original = ledger.read_bytes()
    preflight.create_v1_backup(ledger, backup)

    def fail_flush(*args, **kwargs):
        raise evidence_ledger.LedgerError("injected failure")

    monkeypatch.setattr(evidence_ledger, "flush_observations", fail_flush)
    assert preflight.main([
        "--ledger", str(ledger), "--backup", str(backup), "--cache", str(cache),
        "--data-dir", str(data_dir), "--archive-legacy", "--write-attestation", "--migrate",
        "--summary-json",
    ]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert "preflight 失败" in output.err
    assert ledger.read_bytes() == backup.read_bytes() == original


def test_archive_proof_rejects_mode_tampering_and_changed_live_bytes(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    preflight.create_v1_backup(ledger, backup)
    report = preflight.inspect_preflight(
        ledger, backup, cache_path=cache, data_dir=data_dir, user=None, archive_legacy=True,
    )
    preflight.write_preflight_attestation(backup, report)
    target = preflight.attestation_path(backup, report["identity_fingerprint"])
    proof = json.loads(target.read_text())
    proof["archive_legacy"] = "true"
    target.write_text(json.dumps(proof))
    original = ledger.read_bytes()
    with pytest.raises(evidence_ledger.LedgerError, match="bool"):
        _flush_v1(ledger, backup, report)
    assert ledger.read_bytes() == original
    proof["archive_legacy"] = True
    target.write_text(json.dumps(proof))
    ledger.write_bytes(original + b"\n")
    with pytest.raises(evidence_ledger.LedgerError, match="不一致"):
        _flush_v1(ledger, backup, report)
    assert ledger.read_bytes() == original + b"\n"


def test_preflight_checks_the_plan_without_returning_migrated_rows(tmp_path):
    """preflight 只核对计划并汇总计数;正式迁移 rows 只能来自带 attestation 的首写。"""
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    preflight.create_v1_backup(ledger, backup)

    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert report["identity"]["reconstructed_rows_checked"] == 1
    assert report["migration"]["reconstructed_rows"] == 1
    # 报表只有固定计数键,没有 funds/pending/paired 这类可直接消费的行结构。
    assert set(report["migration"]) == {
        "source_schema_version", "target_schema_version", "migrated_in_memory",
        "fund_count", "pending_rows", "paired_rows", "reconstructed_rows",
        "archived_unverified_rows", "migration_dispositions",
    }
    dump = json.dumps(report, ensure_ascii=False)
    assert "identity_status" not in dump
    assert "observation_id" not in dump

    # 同一份 plan 交给公开只读入口拿不到升级:该入口根本不收计划。
    with pytest.raises(TypeError):
        evidence_ledger.read_store(backup, target_families=report["target_families"])
    row = evidence_ledger.read_store(backup)["funds"]["017730"]["pending"][0]
    assert row["identity_status"] == evidence_ledger.IDENTITY_ARCHIVED_UNVERIFIED
    assert row["identity_complete"] is False


def test_live_v1_must_still_match_the_verified_backup(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    preflight.create_v1_backup(ledger, backup)
    ledger.write_bytes(ledger.read_bytes() + b"\n")

    with pytest.raises(preflight.PreflightError, match="不一致"):
        preflight.inspect_preflight(
            ledger,
            backup,
            cache_path=cache,
            data_dir=data_dir,
            user=None,
        )


def test_live_v2_short_circuits_stale_watermark_and_current_portfolio(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    report = _attest_v1(data_dir, ledger, backup, cache)
    _flush_v1(ledger, backup, report)

    report = preflight.inspect_preflight(
        ledger,
        backup,
        cache_path=data_dir / "missing-cache.json",
        data_dir=data_dir / "missing-portfolio-root",
        user=None,
        latest_alignment_change_at="2099-01-01T00:00:00Z",
    )

    assert report["ready"] is True
    assert report["live_schema_version"] == evidence_ledger.SCHEMA_VERSION
    assert report["migration_required"] is False
    assert report["collector_started_after_alignment_change"] is None
    assert report["portfolio_scope"] == "not_required_after_v2"

    assert preflight.main([
        "--ledger", str(ledger),
        "--backup", str(backup),
        "--cache", str(data_dir / "missing-cache.json"),
        "--data-dir", str(data_dir / "missing-portfolio-root"),
        "--write-attestation",
        "--summary-json",
    ]) == 0


def test_live_v2_rejects_wrong_rollback_collector_identity(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    report = _attest_v1(data_dir, ledger, backup, cache)
    _flush_v1(ledger, backup, report)
    wrong_backup = json.loads(backup.read_text(encoding="utf-8"))
    wrong_backup["collector_started_at"] = "2026-08-02T00:00:00Z"
    backup.write_text(json.dumps(wrong_backup), encoding="utf-8")

    with pytest.raises(preflight.PreflightError, match="collector 身份不一致"):
        preflight.inspect_preflight(
            ledger,
            backup,
            cache_path=cache,
            data_dir=data_dir,
            user=None,
        )


def test_live_v2_rejects_non_v1_rollback_artifact(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    report = _attest_v1(data_dir, ledger, backup, cache)
    _flush_v1(ledger, backup, report)
    backup.write_bytes(ledger.read_bytes())

    with pytest.raises(preflight.PreflightError, match="schema-v1 回滚备份"):
        preflight.inspect_preflight(
            ledger,
            backup,
            cache_path=cache,
            data_dir=data_dir,
            user=None,
        )


def test_preflight_rejects_non_v1_source_and_same_backup_target(tmp_path):
    data_dir, ledger, backup, _cache = _write_inputs(tmp_path)
    raw = json.loads(ledger.read_text(encoding="utf-8"))
    raw["_schema_version"] = evidence_ledger.SCHEMA_VERSION
    ledger.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(preflight.PreflightError, match="schema-v1"):
        preflight.create_v1_backup(ledger, backup)
    with pytest.raises(preflight.PreflightError, match="相同"):
        preflight.create_v1_backup(ledger, ledger)
    assert data_dir.exists()


def test_identity_mismatch_is_counted_and_fail_closed(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(
        tmp_path,
        cache_strategy={"anchor": "sh000300", "algo_id": "INDEX"},
        fund={
            "code": "017730",
            "name": "境内指数基金",
            "shares": "1",
            "cost": "1",
        },
    )
    preflight.create_v1_backup(ledger, backup)

    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert report["ready"] is False
    assert report["identity"]["target_identity_mismatches"] == 1


def test_unverified_legacy_identity_is_archived_not_promoted(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(
        tmp_path,
        row=_legacy_row(display_policy_version=""),
    )
    preflight.create_v1_backup(ledger, backup)

    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert report["ready"] is True
    assert report["identity"] == {
        "reconstructed_rows_checked": 0,
        "archived_unverified_rows": 1,
        "unverifiable_rows": 0,
        "target_identity_mismatches": 0,
        "unresolved_fund_count": 0,
    }


def test_collector_must_start_after_latest_alignment_change(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    raw = json.loads(ledger.read_text(encoding="utf-8"))
    raw["collector_started_at"] = "2026-07-22T15:02:00Z"
    ledger.write_text(json.dumps(raw), encoding="utf-8")
    preflight.create_v1_backup(ledger, backup)

    with pytest.raises(preflight.PreflightError, match="未晚于"):
        preflight.inspect_backup(
            backup,
            cache_path=cache,
            data_dir=data_dir,
            user=None,
        )


def test_mode_change_automatically_advances_preflight_watermark(tmp_path, monkeypatch):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "999999", {
        "mode": nav_alignment.NAV_DAY_MODE_US_SAME,
        "changed_at": "2026-08-02T00:00:00Z",
    })
    preflight.create_v1_backup(ledger, backup)

    with pytest.raises(preflight.PreflightError, match="未晚于"):
        preflight.inspect_preflight(
            ledger,
            backup,
            cache_path=cache,
            data_dir=data_dir,
            user=None,
        )


def test_attestation_is_exclusive_and_binds_backup_and_mode_contract(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    report = _attest_v1(data_dir, ledger, backup, cache)
    target = preflight.attestation_path(backup, report["identity_fingerprint"])

    attested = json.loads(target.read_text(encoding="utf-8"))

    assert attested == evidence_ledger.migration_attestation_payload(
        backup.read_bytes(),
        evidence_ledger.read_store(backup),
        identity_fingerprint=report["identity_fingerprint"],
        target_families={"017730": "us"},
    )
    # 证明必须版本化并携带经校验的迁移计划,首写闸才能按同一份计划归档。
    assert attested["schema"] == evidence_ledger.MIGRATION_ATTESTATION_SCHEMA
    assert attested["target_families"] == {"017730": "us"}
    assert preflight.write_preflight_attestation(backup, report) == {
        "created": False,
        "verified": True,
        "identity_fingerprint": report["identity_fingerprint"],
    }


def test_cli_success_creates_attestation_before_any_v2_flush(tmp_path, capsys):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    preflight.create_v1_backup(ledger, backup)

    exit_code = preflight.main([
        "--ledger", str(ledger),
        "--backup", str(backup),
        "--cache", str(cache),
        "--data-dir", str(data_dir),
        "--write-attestation",
        "--print-identity-fingerprint",
        "--summary-json",
    ])
    summary = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert summary["attestation"] == {
        "created": True,
        "required": True,
        "verified": True,
    }
    assert preflight.attestation_path(
        backup,
        summary["migration_identity_fingerprint"],
    ).is_file()
    assert json.loads(ledger.read_text(encoding="utf-8"))["_schema_version"] == 1


def test_identity_fingerprint_covers_portfolio_funds_without_legacy_rows(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    raw = json.loads((data_dir / "users" / "admin" / "funds.json").read_text())
    raw["funds"].append({
        "code": "000001",
        "name": "境内指数基金",
        "shares": "1",
        "cost": "1",
    })
    (data_dir / "users" / "admin" / "funds.json").write_text(json.dumps(raw))
    cache_raw = json.loads(cache.read_text())
    cache_raw["000001"] = {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}}
    cache.write_text(json.dumps(cache_raw))
    preflight.create_v1_backup(ledger, backup)

    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert report["identity_fingerprint"] == evidence_ledger.migration_identity_fingerprint({
        "000001": "cn",
        "017730": "us",
    })


def test_unresolved_portfolio_fund_without_legacy_rows_fails_closed(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    raw = json.loads((data_dir / "users" / "admin" / "funds.json").read_text())
    raw["funds"].append({
        "code": "000002",
        "name": "无法分类基金",
        "shares": "1",
        "cost": "1",
    })
    (data_dir / "users" / "admin" / "funds.json").write_text(json.dumps(raw))
    preflight.create_v1_backup(ledger, backup)

    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert report["ready"] is False
    assert report["identity"]["target_identity_mismatches"] == 1
    assert report["identity"]["unresolved_fund_count"] == 1


def test_old_attestation_is_not_accepted_after_portfolio_identity_changes(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    report = _attest_v1(data_dir, ledger, backup, cache)
    original_identity = report["identity_fingerprint"]
    cache.write_text(json.dumps({
        "017730": {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}},
    }))

    changed = preflight.inspect_preflight(
        ledger,
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )
    assert changed["ready"] is False
    assert changed["identity_fingerprint"] != original_identity
    with pytest.raises(evidence_ledger.LedgerError, match="preflight attestation"):
        _flush_v1(ledger, backup, changed)
    assert json.loads(ledger.read_text())["_schema_version"] == 1


def test_ledger_only_fund_with_unknown_target_is_reported_not_blocking(tmp_path):
    """v2 replay 已两道过滤掉这些行(selected 集 + unknown family),不再机械阻断迁移。"""
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    raw = json.loads(ledger.read_text(encoding="utf-8"))
    raw["funds"]["999999"] = {"pending": [_legacy_row("999999")], "paired": []}
    ledger.write_text(json.dumps(raw), encoding="utf-8")
    preflight.create_v1_backup(ledger, backup)

    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert report["ready"] is True
    assert report["identity"]["target_identity_mismatches"] == 0
    # 未核对过的行不得混进"已核对"计数,只单列。
    assert report["identity"]["reconstructed_rows_checked"] == 1
    assert report["identity"]["unverifiable_rows"] == 1
    assert report["identity_fingerprint"] == evidence_ledger.migration_identity_fingerprint({
        "017730": "us",
    })


def test_ledger_only_fund_with_stale_classifiable_cache_is_not_blocking(tmp_path):
    """已移出持仓的旧行:cache 残留仍可分类,但那已不是它的会计身份,不得据此阻断迁移。"""
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    raw = json.loads(ledger.read_text(encoding="utf-8"))
    # 旧行是 us 身份;残留 cache 把它分类成 cn —— 老逻辑会当成 mismatch 阻断。
    raw["funds"]["888888"] = {"pending": [_legacy_row("888888")], "paired": []}
    ledger.write_text(json.dumps(raw), encoding="utf-8")
    cache_raw = json.loads(cache.read_text(encoding="utf-8"))
    cache_raw["888888"] = {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}}
    cache.write_text(json.dumps(cache_raw), encoding="utf-8")
    preflight.create_v1_backup(ledger, backup)

    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert report["ready"] is True
    assert report["identity"]["target_identity_mismatches"] == 0
    assert report["identity"]["reconstructed_rows_checked"] == 1
    assert report["identity"]["unverifiable_rows"] == 1
    assert report["identity"]["unresolved_fund_count"] == 0
    assert report["identity_fingerprint"] == evidence_ledger.migration_identity_fingerprint({
        "017730": "us",
    })

    # 当前持仓自身的身份漂移仍必须 fail-closed,放行范围只限非持仓行。
    cache_raw["017730"] = {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}}
    cache.write_text(json.dumps(cache_raw), encoding="utf-8")
    held_changed = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )
    assert held_changed["ready"] is False
    assert held_changed["identity"]["target_identity_mismatches"] == 1
    assert held_changed["identity"]["unverifiable_rows"] == 1


def test_non_portfolio_archived_row_is_unverifiable_not_archived(tmp_path):
    """归档口径按持仓归属分流:同一条 archived 行,只有当前持仓才计 archived_unverified。"""
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    raw = json.loads(ledger.read_text(encoding="utf-8"))
    raw["funds"]["999999"] = {
        "pending": [_legacy_row("999999", display_policy_version="")],
        "paired": [],
    }
    ledger.write_text(json.dumps(raw), encoding="utf-8")
    preflight.create_v1_backup(ledger, backup)

    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    # 非当前持仓的旧账行没有活的目标身份可核,一律只计 unverifiable、不阻断。
    assert report["ready"] is True
    assert report["identity"] == {
        "reconstructed_rows_checked": 1,
        "archived_unverified_rows": 0,
        "unverifiable_rows": 1,
        "target_identity_mismatches": 0,
        "unresolved_fund_count": 0,
    }

    # 同一条行,基金回到当前持仓后才归入 archived_unverified,且不再计 unverifiable。
    funds_path = data_dir / "users" / "admin" / "funds.json"
    portfolio = json.loads(funds_path.read_text(encoding="utf-8"))
    portfolio["funds"].append({
        "code": "999999",
        "name": "嘉实全球产业升级股票发起式(QDII)",
        "shares": "1",
        "cost": "1",
    })
    funds_path.write_text(json.dumps(portfolio), encoding="utf-8")
    cache_raw = json.loads(cache.read_text(encoding="utf-8"))
    cache_raw["999999"] = {"strategy": {"anchor": "usNDX", "algo_id": "INDEX"}}
    cache.write_text(json.dumps(cache_raw), encoding="utf-8")

    held = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    assert held["ready"] is True
    assert held["identity"] == {
        "reconstructed_rows_checked": 1,
        "archived_unverified_rows": 1,
        "unverifiable_rows": 0,
        "target_identity_mismatches": 0,
        "unresolved_fund_count": 0,
    }


def _load_replay():
    script = Path(__file__).resolve().parents[1] / "scripts" / "replay_dynamic_valuation.py"
    spec = importlib.util.spec_from_file_location("replay_dynamic_valuation", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_orphan_rows_stay_archived_after_first_write_and_after_re_adding(tmp_path):
    """持仓 A 迁成正式证据、非持仓 B 永久归档;B 日后回到持仓也不得被 replay 接受。"""
    def _paired(code, date="2026-08-03"):
        return {
            **_legacy_row(code),
            "target_nav_date": date,
            "id": "|".join((
                code, "fit", "fit_bias_corrected_v2", date,
                evidence_ledger.CAPTURE_PHASE_SESSION_CLOSED,
            )),
            "official": 0.30,
            "diff": 0.12,
            "paired_at": "2026-08-04T00:00:00Z",
        }

    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    raw = json.loads(ledger.read_text(encoding="utf-8"))
    raw["funds"]["017730"]["paired"] = [_paired("017730", "2026-08-04")]
    raw["funds"]["999999"] = {"pending": [], "paired": [_paired("999999")]}
    ledger.write_text(json.dumps(raw), encoding="utf-8")

    report = _attest_v1(data_dir, ledger, backup, cache)
    assert report["identity"] == {
        "reconstructed_rows_checked": 2,
        "archived_unverified_rows": 0,
        "unverifiable_rows": 1,
        "target_identity_mismatches": 0,
        "unresolved_fund_count": 0,
    }

    assert _flush_v1(ledger, backup, report)["written"] is True
    persisted = json.loads(ledger.read_text(encoding="utf-8"))
    held = persisted["funds"]["017730"]["pending"][0]
    orphan = persisted["funds"]["999999"]["paired"][0]
    assert held["identity_status"] == evidence_ledger.IDENTITY_RECONSTRUCTED_V1
    assert held["identity_complete"] is True
    assert orphan["identity_status"] == evidence_ledger.IDENTITY_ARCHIVED_UNVERIFIED
    assert orphan["identity_complete"] is False

    # 999999 重新加入持仓,且当前 target family 与该行完全一致 —— 仍必须被排除;
    # 同一次回放里,持仓 017730 的正式重建行照常可消费(不是把 v1 行一刀切归档)。
    replay = _load_replay()
    store = evidence_ledger.read_store(ledger)
    fund_cache = {
        code: {"strategy": {"anchor": "usNDX", "algo_id": "INDEX"}}
        for code in ("017730", "999999")
    }
    candidates, meta = replay.extract_candidates(fund_cache, store, {})

    assert evidence_ledger.row_target_identity_matches(
        orphan, code="999999", target_session_family="us",
    ) is True
    assert candidates.get("999999", {}) == {}
    assert list(candidates["017730"]["fit"]) == ["2026-08-04"]
    assert meta["ledger_rows_excluded_by_incomplete_identity"] == 1
    assert meta["ledger_rows_excluded_by_target_identity_mismatch"] == 0


def test_over_long_portfolio_code_is_a_bounded_preflight_error(tmp_path):
    """脏超长 code 不得被截断进指纹;ledger 的 LedgerError 必须收敛成有界退出。"""
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    raw = json.loads((data_dir / "users" / "admin" / "funds.json").read_text())
    raw["funds"].append({"code": "0" * 40, "name": "脏行", "shares": "1", "cost": "1"})
    (data_dir / "users" / "admin" / "funds.json").write_text(json.dumps(raw))
    preflight.create_v1_backup(ledger, backup)

    with pytest.raises(preflight.PreflightError, match="target identity"):
        preflight.inspect_backup(
            backup,
            cache_path=cache,
            data_dir=data_dir,
            user=None,
        )


def test_attestation_requires_a_valid_identity_fingerprint(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    preflight.create_v1_backup(ledger, backup)
    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    for bad in (None, "", report["identity_fingerprint"] + "0"):
        with pytest.raises(preflight.PreflightError, match="identity fingerprint"):
            preflight.write_preflight_attestation(
                backup, {**report, "identity_fingerprint": bad},
            )
    assert not list(backup.parent.glob("*.preflight-ok-*.json"))


def test_attestation_rejects_a_backup_changed_after_inspection(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    preflight.create_v1_backup(ledger, backup)
    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )
    backup.write_bytes(backup.read_bytes() + b"\n")

    with pytest.raises(preflight.PreflightError, match="备份发生变化"):
        preflight.write_preflight_attestation(backup, report)
    assert not list(backup.parent.glob("*.preflight-ok-*.json"))


def test_invalid_utf8_backup_is_a_bounded_preflight_error(tmp_path):
    data_dir, _ledger, backup, cache = _write_inputs(tmp_path)
    backup.write_bytes(b"\xff\xfe")

    with pytest.raises(preflight.PreflightError, match="迁移计划核对失败"):
        preflight.inspect_backup(
            backup,
            cache_path=cache,
            data_dir=data_dir,
            user=None,
        )


def test_multi_user_requires_explicit_user(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    second = data_dir / "users" / "readonly"
    second.mkdir()
    (second / "funds.json").write_text(json.dumps({
        "_schema_version": 1,
        "funds": [],
    }), encoding="utf-8")
    preflight.create_v1_backup(ledger, backup)

    with pytest.raises(preflight.PreflightError, match="多个用户"):
        preflight.inspect_backup(
            backup,
            cache_path=cache,
            data_dir=data_dir,
            user=None,
        )
    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user="admin",
    )
    assert report["portfolio_scope"] == "explicit_user"


def test_summary_is_privacy_safe_allowlist(tmp_path):
    data_dir, ledger, backup, cache = _write_inputs(tmp_path)
    preflight.create_v1_backup(ledger, backup)
    report = preflight.inspect_backup(
        backup,
        cache_path=cache,
        data_dir=data_dir,
        user=None,
    )

    summary = preflight.build_summary(report, {"created": True})
    dump = json.dumps(summary, ensure_ascii=False)

    # report 本地携带迁移计划(供 attestation 使用),summary 只输出固定原因码计数。
    assert report["target_families"] == {"017730": "us"}
    assert "target_families" not in dump
    assert set(summary["migration"]["dispositions"]) == set(
        evidence_ledger.MIGRATION_DISPOSITIONS,
    )
    assert set(summary) == {
        "schema", "ready", "live_schema_version", "migration_required", "archive_legacy",
        "nav_day_mode_contract_verified", "attestation", "backup", "migration",
        "collector_started_after_alignment_change", "portfolio_scope", "identity",
    }
    assert summary["attestation"] == {
        "created": False,
        "verified": False,
        "required": True,
    }
    assert "017730" not in dump
    assert "admin" not in dump
    assert str(tmp_path) not in dump


def test_summary_mode_failure_does_not_echo_identity_or_paths(tmp_path, capsys):
    data_dir, ledger, backup, cache = _write_inputs(
        tmp_path,
        cache_strategy={"anchor": "sh000300", "algo_id": "INDEX"},
        fund={
            "code": "017730",
            "name": "境内指数基金",
            "shares": "1",
            "cost": "1",
        },
    )
    preflight.create_v1_backup(ledger, backup)

    exit_code = preflight.main([
        "--ledger", str(ledger),
        "--backup", str(backup),
        "--cache", str(cache),
        "--data-dir", str(data_dir),
        "--summary-json",
    ])
    captured = capsys.readouterr()

    assert exit_code == 2
    assert captured.out == ""
    assert "A1 preflight" in captured.err
    assert "017730" not in captured.err
    assert "admin" not in captured.err
    assert str(tmp_path) not in captured.err

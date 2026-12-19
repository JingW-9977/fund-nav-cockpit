"""前向展示归档：真实交集、生命周期、异常续采与独立调度的隔离回归。"""
import copy
import csv
import io
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from tests.platform_requirements import NEEDS_FLOCK

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/archive_forward_display.py"
SPEC = importlib.util.spec_from_file_location("forward_display_archive", SCRIPT)
arc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(arc)
NOW = "2027-01-01T00:00:00+00:00"
READER_SCRIPT = ROOT / "scripts/inspect_forward_display_archive.py"
READER_SPEC = importlib.util.spec_from_file_location("forward_display_reader", READER_SCRIPT)
reader = importlib.util.module_from_spec(READER_SPEC)
READER_SPEC.loader.exec_module(reader)
STATS_SCRIPT = ROOT / "scripts/stat_inference.py"


def test_etf_display_guard_partition():
    identity = "display_policy_v4_etf1+lab.cn.lab_track_beta@lab_track_beta_w120_l10_v1#s2"
    assert arc.policy_label(identity) == identity
    assert arc.policy_label(identity.replace("_etf1", "")) == identity.replace("_etf1", "")


def rows(count=45, offset=0, policy="display_policy_v4"):
    """构造上游已经配对的原行；估值、误差与时间独立可验。"""
    display, factor = [], []
    for i in range(offset, offset + count):
        target = date(2026, 1, 1) + timedelta(days=i)
        captured = target + timedelta(days=1)
        display.append({"date": str(target), "estimate": .5, "official": .2, "diff": .3,
                        "source": "拟合(海外)", "display_policy_version": policy,
                        "captured_at": str(captured) + "T04:02:00+08:00",
                        "official_base_nav": "2.0000", "close_estimate": .4})
        factor.append({"date": str(target), "est": .25, "official": .2, "diff": .05,
                       "formula_version": "factor_pool_mix_beta_multi_cny_v2", "mode": "same",
                       "recorded_at": str(captured), "formula_params": {"window": 60, "ridge_lambda": .1},
                       "basket_fingerprint": "basket:original", "source_fingerprint": "source:original",
                       "factor_keys": ["qqq"], "betas": {"qqq": .5}})
    return display, factor


def sources(tmp_path, display, factor, diagnostics=None):
    ds = {"version": 1, "history": {c: copy.deepcopy(display) for c in arc.CODES},
          "diagnostics": {c: copy.deepcopy(diagnostics or []) for c in arc.CODES}, "pending": {}}
    wm = max((r["date"] for r in factor), default="2026-01-01")
    fs = {"_version": "1", **{c: {"factor_pool": [], "forward_watermark": wm,
                                   "factor_pool_v2": copy.deepcopy(factor), "forward_watermark_v2": wm}
                                for c in arc.CODES}}
    (tmp_path / "display.json").write_text(json.dumps(ds), encoding="utf-8")
    (tmp_path / "factor.json").write_text(json.dumps(fs), encoding="utf-8")
    return ds, fs


def run(tmp_path, execute=True, **kwargs):
    return arc.run(display_file=tmp_path / "display.json", factor_file=tmp_path / "factor.json",
                   archive_file=tmp_path / "archive.json", instance_name=kwargs.pop("instance_name", "prod"),
                   epoch=kwargs.pop("epoch", "e1"), execute=execute, now=kwargs.pop("now", NOW), **kwargs)


def group(result, code="017730", policy="display_policy_v4", epoch="e1"):
    matches = [g for g in result["groups"] if g["code"] == code and g["display_policy_version"] == policy
               and g["epoch"] == epoch and g["model"] == "factor_pool_v2"]
    assert len(matches) == 1
    return matches[0]


def archive(tmp_path):
    return json.loads((tmp_path / "archive.json").read_text())


def test_dry_run_no_files_or_locks_and_true_display_value(tmp_path):
    display, factor = rows(4)
    sources(tmp_path, display, factor)
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    result = run(tmp_path, execute=False)
    assert group(result)["common_days"] == 4
    assert group(result)["metrics"]["baseline"]["mae"] == pytest.approx(.3)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_retains_over_30_and_freezes_40_common_days_across_fifo_windows(tmp_path):
    display, factor = rows(45)
    sources(tmp_path, display[:30], factor[:30])
    assert group(run(tmp_path))["common_days"] == 30
    sources(tmp_path, display[-30:], factor[-30:])
    result = run(tmp_path)
    assert not result["errors"]
    assert group(result)["common_days"] == 45
    assert group(result)["ready_40"] and group(result)["frozen_valid"]
    state = archive(tmp_path)["instances"]["prod"]
    frozen = next(v for v in state["frozen"].values() if v["rows"][0]["display_event"]
                  in {k for k, r in state["records"].items() if r["code"] == "017730"})
    assert [r["date"] for r in frozen["rows"]] == [r["date"] for r in display[:40]]
    assert frozen["rows"][0]["baseline"] == .5  # 不是首收盘快照的.4。
    assert any(r["origin"] == "existing_record_import" for r in state["records"].values())
    assert any(r["origin"] == "observed_record" for r in state["records"].values())
    before = (tmp_path / "archive.json").read_bytes()
    run(tmp_path, now="2027-01-02T00:00:00+00:00")
    assert (tmp_path / "archive.json").read_bytes() == before
    assert (tmp_path / "archive.json.bak").exists()
    assert (tmp_path / "archive.json").stat().st_mode & 0o777 == 0o600


def test_both_sides_40_does_not_mean_40_common_dates(tmp_path):
    display, _ = rows(40)
    _, factor = rows(40, offset=20)
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert group(result)["common_days"] == 20
    assert not group(result)["ready_40"]
    assert not archive(tmp_path)["instances"]["prod"]["frozen"]


def test_strategy_versions_and_instances_never_merge(tmp_path):
    display, factor = rows(45)
    for r in display[20:]:
        r["display_policy_version"] = "display_policy_v5"
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert group(result)["common_days"] == 20
    assert group(result, policy="display_policy_v5")["common_days"] == 25
    run(tmp_path, instance_name="development")
    state = archive(tmp_path)
    assert set(state["instances"]) == {"prod", "development"}
    assert not any(state["instances"][name]["frozen"] for name in state["instances"])


@pytest.mark.parametrize("field,value", [("formula_version", "factor_v3"),
    ("formula_params", {"window": 61}), ("basket_fingerprint", "basket:new"),
    ("source_fingerprint", "source:new")])
def test_formula_params_basket_and_source_changes_open_new_lifecycles(tmp_path, field, value):
    display, factor = rows(45)
    for r in factor[20:]:
        r[field] = value
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    groups = [g for g in result["groups"] if g["code"] == "017730"]
    assert sorted(g["common_days"] for g in groups) == [20, 25]
    assert not any(g["ready_40"] for g in groups)


def test_v1_cannot_fill_v2_and_missing_historical_identity_not_invented(tmp_path):
    display, factor = rows(4)
    ds, fs = sources(tmp_path, display, factor)
    for entry in fs.values():
        if not isinstance(entry, dict):
            continue
        entry["factor_pool"] = [{**r, "formula_version": "factor_pool_mix_beta1_cny_v1"} for r in factor]
        del entry["factor_pool_v2"][0]["source_fingerprint"]
    (tmp_path / "factor.json").write_text(json.dumps(fs))
    result = run(tmp_path)
    groups = [g for g in result["groups"] if g["code"] == "017730"]
    assert sorted(g["common_days"] for g in groups) == [0, 3, 4]
    assert result["invalid_rows"]["factor"] == 3


def test_conflicting_revision_preserves_both_and_invalidates_frozen_window(tmp_path):
    display, factor = rows(41)
    sources(tmp_path, display, factor)
    assert group(run(tmp_path))["frozen_valid"]
    previous = (tmp_path / "archive.json").read_bytes()
    display[0]["estimate"] = .6
    display[0]["diff"] = .4
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert group(result)["common_days"] == 40
    assert group(result)["excluded"]["conflict"] == 1
    assert not group(result)["frozen_valid"]
    assert group(result)["metrics"] is None
    assert (tmp_path / "archive.json.bak").read_bytes() == previous
    state = archive(tmp_path)["instances"]["prod"]
    versions = [r for r in state["records"].values() if r["kind"] == "display" and r["code"] == "017730"
                and r["date"] == display[0]["date"]]
    assert {r["raw"]["estimate"] for r in versions} == {.5, .6}


def test_late_diagnostic_withdraws_day_and_fifo_disappearance_keeps_others(tmp_path):
    display, factor = rows(45)
    sources(tmp_path, display, factor)
    run(tmp_path)
    diagnostics = [{"date": display[0]["date"], "display_policy_version": "display_policy_v4",
                    "reason": "multi_session_incomparable", "block": "multi_session_target"}]
    sources(tmp_path, display[-30:], factor[-30:], diagnostics)
    result = run(tmp_path)
    assert group(result)["common_days"] == 44
    assert group(result)["excluded"]["display_diagnostic"] == 1
    assert not group(result)["frozen_valid"]


@pytest.mark.parametrize("change", ["backfill", "bad_diff", "official_mismatch", "missing_capture", "intraday"])
def test_invalid_or_mismatched_rows_do_not_count_as_zero(tmp_path, change):
    display, factor = rows(4)
    if change == "backfill":
        factor[0]["backfill"] = True
    elif change == "bad_diff":
        display[0]["diff"] = 999
    elif change == "official_mismatch":
        factor[0]["official"] = .3
        factor[0]["diff"] = -.05
    elif change == "missing_capture":
        del display[0]["captured_at"]
    else:
        display[0]["source"] = "拟合(海外盘中)"
    sources(tmp_path, display, factor)
    assert group(run(tmp_path))["common_days"] == 3


def test_watermark_regression_stays_paused_and_new_epoch_cannot_inherit_old_days(tmp_path):
    display, factor = rows(4)
    sources(tmp_path, display, factor)
    run(tmp_path)
    fs = json.loads((tmp_path / "factor.json").read_text())
    for c in arc.CODES:
        fs[c]["forward_watermark_v2"] = factor[-2]["date"]
    (tmp_path / "factor.json").write_text(json.dumps(fs))
    result = run(tmp_path)
    assert result["errors"] and group(result)["common_days"] == 0
    assert len(result["new_pauses"]) == 3
    assert any(w["reason"] == "stream_paused" for w in result["warnings"])
    sources(tmp_path, display, factor)
    assert group(run(tmp_path))["common_days"] == 0
    assert group(run(tmp_path, epoch="e2"), epoch="e2")["common_days"] == 0
    display, factor = rows(5)
    sources(tmp_path, display, factor)
    result = run(tmp_path, epoch="e2")
    assert group(result, epoch="e2")["common_days"] == 1


def test_lost_source_window_is_visible_not_silently_reconstructed(tmp_path):
    display, factor = rows(2)
    sources(tmp_path, display, factor)
    run(tmp_path)
    display, _factor = rows(30, offset=40)
    _display, factor = rows(70)
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert group(result)["common_days"] == 32
    assert any(w["reason"] == "source_window_passed" for w in result["warnings"])


def test_factor_source_failure_does_not_prevent_display_archive(tmp_path):
    display, factor = rows(2)
    sources(tmp_path, display, factor)
    (tmp_path / "factor.json").write_text("not json")
    result = run(tmp_path)
    assert result["errors"]
    state = archive(tmp_path)["instances"]["prod"]
    assert len(state["records"]) == 6
    assert {r["kind"] for r in state["records"].values()} == {"display"}


@pytest.mark.parametrize("corruption", ["invalid_json", "digest", "wrong_schema"])
def test_corrupt_archive_never_overwritten(tmp_path, corruption):
    display, factor = rows(2)
    sources(tmp_path, display, factor)
    run(tmp_path)
    path = tmp_path / "archive.json"
    if corruption == "invalid_json":
        path.write_text("{")
    else:
        data = archive(tmp_path)
        if corruption == "digest":
            next(iter(data["instances"]["prod"]["records"].values()))["raw"]["estimate"] = 999
        else:
            data["schema_version"] = 999
        path.write_text(json.dumps(data))
    before = path.read_bytes()
    with pytest.raises(ValueError):
        run(tmp_path)
    assert path.read_bytes() == before


def test_failed_atomic_replace_keeps_old_archive_and_retry_is_idempotent(tmp_path, monkeypatch):
    display, factor = rows(2)
    sources(tmp_path, display, factor)
    run(tmp_path)
    before = (tmp_path / "archive.json").read_bytes()
    display, factor = rows(3)
    sources(tmp_path, display, factor)
    original = arc.os.replace
    def fail_replace(src, dst):
        if Path(dst).name == "archive.json":
            raise OSError("模拟写盘失败")
        return original(src, dst)
    monkeypatch.setattr(arc.os, "replace", fail_replace)
    with pytest.raises(OSError):
        run(tmp_path)
    assert (tmp_path / "archive.json").read_bytes() == before
    assert not list(tmp_path.glob("*.tmp-*"))
    monkeypatch.setattr(arc.os, "replace", original)
    assert group(run(tmp_path))["common_days"] == 3


def test_capacity_warns_and_refuses_pruning(tmp_path, monkeypatch, caplog):
    display, factor = rows(2)
    sources(tmp_path, display, factor)
    monkeypatch.setattr(arc, "WARN_BYTES", 1)
    run(tmp_path)
    assert "容量接近上限" in caplog.text
    before = (tmp_path / "archive.json").read_bytes()
    monkeypatch.setattr(arc, "MAX_BYTES", len(before) + 1)
    display, factor = rows(3)
    sources(tmp_path, display, factor)
    with pytest.raises(ValueError, match="容量上限"):
        run(tmp_path)
    assert (tmp_path / "archive.json").read_bytes() == before


def test_instance_cannot_switch_source_paths_or_overwrite_sources(tmp_path):
    display, factor = rows(2)
    sources(tmp_path, display, factor)
    run(tmp_path)
    other = tmp_path / "other.json"
    shutil.copyfile(tmp_path / "display.json", other)
    with pytest.raises(ValueError, match="来源路径"):
        arc.run(display_file=other, factor_file=tmp_path / "factor.json", archive_file=tmp_path / "archive.json",
                instance_name="prod", epoch="e1", execute=True, now=NOW)
    with pytest.raises(ValueError, match="覆盖源"):
        arc.run(display_file=other, factor_file=tmp_path / "factor.json", archive_file=other,
                instance_name="prod", epoch="e1", execute=False, now=NOW)


def cli_args(tmp_path):
    return [sys.executable, str(SCRIPT), "--display-file", str(tmp_path / "display.json"),
            "--factor-file", str(tmp_path / "factor.json"), "--archive", str(tmp_path / "archive.json"),
            "--instance", "prod", "--epoch", "e1", "--execute"]


def test_concurrent_processes_have_no_lost_updates_or_duplicate_days(tmp_path):
    display, factor = rows(3)
    sources(tmp_path, display, factor)
    processes = [subprocess.Popen(cli_args(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
    for process in processes:
        _stdout, stderr = process.communicate(timeout=30)
        assert process.returncode == 0, stderr.decode()
    assert group(run(tmp_path, execute=False))["common_days"] == 3
    state = archive(tmp_path)["instances"]["prod"]
    assert len(state["records"]) == 18


@NEEDS_FLOCK
@pytest.mark.parametrize("factor_rc,archive_rc", [(0, 0), (2, 0), (0, 3), (2, 3)])
def test_runner_always_runs_archive_and_reports_both_statuses(tmp_path, factor_rc, archive_rc):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    venv = tmp_path / ".venv/bin"
    venv.mkdir(parents=True)
    (venv / "python").symlink_to(sys.executable)
    shutil.copyfile(ROOT / "scripts/cron_run.sh", scripts / "cron_run.sh")
    for name, rc in [("factor_pool_shadow.py", factor_rc), ("archive_forward_display.py", archive_rc)]:
        (scripts / name).write_text(f"import sys; raise SystemExit({rc})")
    log = tmp_path / "pipeline.log"
    env = dict(os.environ, FC_CRON_STATUS_DIR=str(tmp_path / "status"), FC_DEPLOY_LOCK=str(tmp_path / "deploy.lock"))
    result = subprocess.run(["sh", str(ROOT / "scripts/run_factor_pool_archive.sh"), str(tmp_path), str(log)],
                            capture_output=True, text=True, env=env, check=False)
    assert result.returncode == (factor_rc or archive_rc)
    assert f"factor_rc={factor_rc} archive_rc={archive_rc}" in result.stdout
    for name, rc in [("factor_pool_shadow", factor_rc), ("forward_display_archive", archive_rc)]:
        text = (tmp_path / "status" / f"{name}.last").read_text()
        assert f"rc={rc}" in text
        assert ("status=ok" if rc == 0 else "status=FAIL") in text


@pytest.mark.parametrize("empty_history", [False, True])
def test_reinitialized_factor_table_cannot_inherit_same_epoch(tmp_path, empty_history):
    display, factor = rows(3)
    sources(tmp_path, display, factor)
    run(tmp_path)
    display, factor = rows(3, offset=3)
    sources(tmp_path, display, factor)
    if empty_history:
        fs = json.loads((tmp_path / "factor.json").read_text())
        for c in arc.CODES:
            fs[c]["factor_pool_v2"] = []
        (tmp_path / "factor.json").write_text(json.dumps(fs))
    result = run(tmp_path)
    assert result["errors"] and len(result["new_pauses"]) == 3
    assert any(w["reason"] == "stream_paused" for w in result["warnings"])
    assert group(result)["common_days"] == 0
    assert not group(result)["review_ready"]


def test_invalid_revision_does_not_resurrect_old_valid_display(tmp_path):
    display, factor = rows(3)
    sources(tmp_path, display, factor)
    run(tmp_path)
    display[0]["diff"] = 999
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert group(result)["common_days"] == 2
    assert group(result)["excluded"]["conflict"] == 1


def test_source_errors_only_block_the_affected_fund_freeze(tmp_path):
    display, factor = rows(41)
    sources(tmp_path, display, factor)
    ds = json.loads((tmp_path / "display.json").read_text())
    ds["history"]["018229"] = "invalid"
    (tmp_path / "display.json").write_text(json.dumps(ds))
    result = run(tmp_path)
    assert result["errors"] and not result["source_inputs_ok"]
    assert group(result)["common_days"] == 41
    assert group(result)["review_ready"] and group(result)["frozen_valid"]
    assert group(result, code="270023")["review_ready"]
    assert len(archive(tmp_path)["instances"]["prod"]["frozen"]) == 2


def test_initial_backup_failure_can_retry_without_duplicate_import(tmp_path, monkeypatch):
    display, factor = rows(2)
    sources(tmp_path, display, factor)
    original = arc.atomic_write
    def fail_backup(path, data):
        if path.name.endswith(".bak"):
            raise OSError("模拟首轮备份失败")
        original(path, data)
    monkeypatch.setattr(arc, "atomic_write", fail_backup)
    with pytest.raises(OSError):
        run(tmp_path)
    assert (tmp_path / "archive.json").exists()
    monkeypatch.setattr(arc, "atomic_write", original)
    result = run(tmp_path)
    assert group(result)["common_days"] == 2
    assert (tmp_path / "archive.json.bak").exists()


def test_broken_symlink_and_missing_archive_with_backup_fail_closed(tmp_path):
    display, factor = rows(2)
    sources(tmp_path, display, factor)
    target = tmp_path / "archive.json"
    target.symlink_to(tmp_path / "not-existing")
    with pytest.raises(ValueError, match="符号链接"):
        run(tmp_path, execute=False)
    target.unlink()
    run(tmp_path)
    target.unlink()
    with pytest.raises(ValueError, match="备份存在"):
        run(tmp_path)


def inspect(tmp_path, instance="prod"):
    return reader.inspect_archive(tmp_path / "archive.json", instance_name=instance, now=NOW)


def frozen_key(result, code="017730"):
    return next(g["group_key"] for g in result["groups"] if g["code"] == code
                and g["model"] == "factor_pool_v2")


def test_inspection_never_reads_online_sources_or_writes_files(tmp_path, monkeypatch):
    display, factor = rows(4)
    sources(tmp_path, display, factor)
    run(tmp_path)
    for name in ("display.json", "factor.json", "archive.json.lock"):
        (tmp_path / name).unlink()
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    def forbidden(*args, **kwargs):
        pytest.fail("只读巡检不应调用采集、锁或写盘")
    monkeypatch.setattr(reader.archive, "collect", forbidden)
    monkeypatch.setattr(reader.archive, "archive_lock", forbidden)
    monkeypatch.setattr(reader.archive, "atomic_write", forbidden)
    result = inspect(tmp_path)
    g = group(result)
    assert (g["common_days"], g["days_to_40"], g["latest_common_date"]) == (4, 36, display[-1]["date"])
    assert g["latest_display_date"] == g["latest_factor_date"] == display[-1]["date"]
    assert not g["stream"]["paused"]
    assert result["last_batch_at"] == NOW and result["capacity"]["canonical_bytes"] > 0
    assert not result["live_sources_checked"] and result["source_inputs_ok"] is None
    assert g["review_ready"] is None and result["review_ready"] is None
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_inspection_keeps_instances_versions_and_missing_funds_visible(tmp_path):
    display, factor = rows(45)
    for row in display[20:]:
        row["display_policy_version"] = "display_policy_v5"
    ds, _fs = sources(tmp_path, display, factor)
    ds["history"].pop("018229")
    (tmp_path / "display.json").write_text(json.dumps(ds))
    run(tmp_path)
    run(tmp_path, instance_name="development")
    result = inspect(tmp_path)
    assert sorted(g["common_days"] for g in result["groups"] if g["code"] == "017730") == [20, 25]
    assert result["instance"] == "prod" and len(result["funds"]) == 3
    missing = next(f for f in result["funds"] if f["code"] == "018229")
    assert missing["group_count"] == 0 and missing["missing_evidence"] == ["display"]
    with pytest.raises(ValueError, match="指定实例"):
        inspect(tmp_path, instance="not-present")


@pytest.mark.parametrize("withdrawal", ["conflict", "diagnostic", "watermark"])
def test_inspection_shows_reasons_and_invalid_frozen_export_is_refused(tmp_path, withdrawal):
    display, factor = rows(41)
    sources(tmp_path, display, factor)
    run(tmp_path)
    key = frozen_key(inspect(tmp_path))
    if withdrawal == "conflict":
        display[0].update(estimate=.6, diff=.4)
        sources(tmp_path, display, factor)
        expected = "conflict"
    elif withdrawal == "diagnostic":
        sources(tmp_path, display, factor, [{"date": display[0]["date"],
            "display_policy_version": "display_policy_v4", "reason": "multi_session_incomparable"}])
        expected = "display_diagnostic"
    else:
        fs = json.loads((tmp_path / "factor.json").read_text())
        for code in arc.CODES:
            fs[code]["forward_watermark_v2"] = factor[-2]["date"]
        (tmp_path / "factor.json").write_text(json.dumps(fs))
        expected = "watermark_unverified"
    run(tmp_path)
    before = (tmp_path / "archive.json").read_bytes()
    g = group(inspect(tmp_path))
    assert g["excluded"][expected] > 0 and not g["frozen_valid"]
    assert g["stream"]["paused"] == (withdrawal == "watermark")
    with pytest.raises(ValueError, match="已失效"):
        reader.export_frozen(tmp_path / "archive.json", instance_name="prod", group_key=key)
    assert (tmp_path / "archive.json").read_bytes() == before


def test_inspection_does_not_create_unpersisted_40_day_freeze(tmp_path):
    display, factor = rows(41)
    ds, _fs = sources(tmp_path, display, factor)
    ds["diagnostics"]["017730"] = "invalid"
    (tmp_path / "display.json").write_text(json.dumps(ds))
    run(tmp_path)
    before = (tmp_path / "archive.json").read_bytes()
    result = inspect(tmp_path)
    assert group(result)["ready_40"] and not group(result)["frozen_valid"]
    with pytest.raises(ValueError, match="没有指定"):
        reader.export_frozen(tmp_path / "archive.json", instance_name="prod", group_key=frozen_key(result))
    assert (tmp_path / "archive.json").read_bytes() == before


@pytest.mark.parametrize("corruption", ["missing", "invalid_json", "digest"])
def test_readonly_cli_fails_closed_without_output_or_new_files(tmp_path, corruption, capsys):
    if corruption != "missing":
        display, factor = rows(2)
        sources(tmp_path, display, factor)
        run(tmp_path)
        path = tmp_path / "archive.json"
        if corruption == "invalid_json":
            path.write_text("{")
        else:
            payload = archive(tmp_path)
            payload["content_sha256"] = "bad"
            path.write_text(json.dumps(payload))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    rc = reader.main(["--archive", str(tmp_path / "archive.json"), "--instance", "prod"])
    assert rc == 3 and not capsys.readouterr().out
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_export_reproduces_exact_first_40_with_complete_provenance_and_hashes(tmp_path):
    display, factor = rows(45)
    sources(tmp_path, display[:30], factor[:30])
    run(tmp_path)
    sources(tmp_path, display[-30:], factor[-30:])
    run(tmp_path)
    run(tmp_path, instance_name="development")
    key = frozen_key(inspect(tmp_path))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    bundle = reader.export_frozen(tmp_path / "archive.json", instance_name="prod", group_key=key)
    assert len(bundle["daily"]) == 40 and len(bundle["records"]) == 80
    assert bundle["frozen"]["rows"][0]["date"] == display[0]["date"]
    assert bundle["frozen"]["rows"][-1]["date"] == display[39]["date"]
    assert arc.digest(bundle["frozen"]["rows"]) == bundle["frozen"]["sha256"]
    unsigned = {k: v for k, v in bundle.items() if k != "export_sha256"}
    assert arc.digest(unsigned) == bundle["export_sha256"]
    assert {r["code"] for r in bundle["records"].values()} == {"017730"}
    assert all(arc.digest(r["raw"]) == r["row_sha256"] for r in bundle["records"].values())
    for record in bundle["records"].values():
        batch = bundle["batches"][record["batch"]]
        assert arc.digest(batch["inputs"]) == record["batch"]
        assert len(batch["inputs"][record["kind"]]) == 64
    for key_ in ("baseline", "candidate"):
        errors = [arc.number(row[f"{key_}_error"]) for row in bundle["daily"]]
        assert float(sum(abs(e) for e in errors) / 40) == pytest.approx(bundle["metrics"][key_]["mae"])
        assert float(sum(errors) / 40) == pytest.approx(bundle["metrics"][key_]["bias"])
    assert arc.canonical(bundle) == arc.canonical(reader.export_frozen(
        tmp_path / "archive.json", instance_name="prod", group_key=key))
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_csv_roundtrip_keeps_40_dates_numeric_errors_unicode_and_source_hashes(tmp_path):
    display, factor = rows(41)
    display[0]["source"] = '混合,"海外"\n收盘'
    sources(tmp_path, display, factor)
    run(tmp_path, instance_name="-prod")
    key = frozen_key(inspect(tmp_path, instance="-prod"))
    bundle = reader.export_frozen(tmp_path / "archive.json", instance_name="-prod", group_key=key)
    table = list(csv.DictReader(io.StringIO(reader.frozen_csv(bundle))))
    assert len(table) == 40 and [r["date"] for r in table] == [r["date"] for r in display[:40]]
    assert table[0]["instance"] == "'-prod"
    assert arc.number(table[0]["baseline_error"]) == arc.number(".3")
    assert json.loads(table[0]["display_raw_json"])["source"] == display[0]["source"]
    for row in table:
        assert arc.digest(json.loads(row["factor_raw_json"])) == row["factor_row_sha256"]
        assert len(row["display_source_sha256"]) == len(row["factor_source_sha256"]) == 64
        assert row["frozen_sha256"] == bundle["frozen"]["sha256"]


def test_readonly_subprocess_cli_outputs_json_csv_and_rejects_write_mode(tmp_path):
    display, factor = rows(41)
    sources(tmp_path, display, factor)
    run(tmp_path)
    key = frozen_key(inspect(tmp_path))
    base = [sys.executable, str(READER_SCRIPT), "--archive", str(tmp_path / "archive.json"), "--instance", "prod"]
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for options in ([], ["--report-only"], ["--export-frozen", key], ["--export-frozen", key, "--format", "csv"]):
        result = subprocess.run(base + options, capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr
        if options[-1:] == ["csv"]:
            assert len(list(csv.DictReader(io.StringIO(result.stdout)))) == 40
        else:
            assert json.loads(result.stdout)["instance"] == "prod"
    for options in (["--execute"], ["--format", "csv"], ["--report-only", "--export-frozen", key]):
        result = subprocess.run(base + options, capture_output=True, text=True, check=False)
        assert result.returncode == 2 and not result.stdout
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_real_display_and_factor_producers_match_archive_contract(tmp_path, monkeypatch):
    """通过真实展示配对与因子落账产出原行，字段变化不能靠手写fixture掩盖。"""
    from core.timeutil import BJT
    from core.valuation import display_evidence
    from core.valuation.constants import _DISPLAY_POLICY_VERSION

    spec = importlib.util.spec_from_file_location("contract_factor_pool", ROOT / "scripts/factor_pool_shadow.py")
    fps = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fps)
    display_path, factor_path = tmp_path / "display.json", tmp_path / "factor.json"
    monkeypatch.setattr(display_evidence, "DISPLAY_EVIDENCE_FILE", display_path)
    monkeypatch.setattr(display_evidence, "_MEM", {"stamp": None, "data": None})
    monkeypatch.setattr(display_evidence, "_LAST_SEEN", {})
    bases = [{"code": c, "anchor_code": "sh000300", "effective_date": "2026-09-28",
              "est_source": "拟合(海外)", "actual": {"date": "2026-09-25", "rate": 0.0}}
             for c in arc.CODES]
    for at, value in (("2026-09-28T15:05:00", .2), ("2026-09-28T19:00:00", .4)):
        fixed = datetime.fromisoformat(at).replace(tzinfo=BJT)
        monkeypatch.setattr(display_evidence, "now_bjt", lambda: fixed)
        assert display_evidence.record_display_batch([{**b, "est_rate": value, "est_time": at} for b in bases],
            display_policy_version=_DISPLAY_POLICY_VERSION, scope="contract")
    official_rows = [{**b, "est_source": "官方", "est_rate": .1,
                      "actual": {"date": "2026-09-28", "rate": .1, "base_nav": "2.0"}} for b in bases]
    assert display_evidence.record_display_batch(official_rows,
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="contract")
    for model in (fps.MODEL_NAME, fps.V2_MODEL_NAME):
        # 首跑通过真实入口只立旧官净水位，再追加真正水位后的新日期。
        fps.apply_to_store(factor_path, {c: ([], "2026-09-25") for c in arc.CODES},
                           execute=True, model_name=model)
        coefficients = {k: .3 for k in fps.V2_FACTORS} if model == fps.V2_MODEL_NAME else {"qqq": 1.0}
        fps.apply_to_store(factor_path, {c: ([("2026-09-28", .25, .1, coefficients)], "2026-09-28") for c in arc.CODES},
                           execute=True, recorded_at="2026-09-29", model_name=model)
    result = run(tmp_path)
    assert not result["errors"]
    assert group(result, policy=_DISPLAY_POLICY_VERSION)["common_days"] == 1
    assert result["invalid_rows"]["factor"] == 3  # v1没有v2的完整身份，不借给v2计数。
    state = archive(tmp_path)["instances"]["prod"]
    raw_display = [r["raw"] for r in state["records"].values() if r["kind"] == "display"]
    assert all(r["estimate"] == .4 and r["close_estimate"] == .2 for r in raw_display)
    assert all(set(r) <= arc.DISPLAY_FIELDS and not arc.row_issues("display", r) for r in raw_display)

    # 真实多场诊断和显式回填也走生产者，不能被归档当成新合格共同日。
    next_bases = [{**b, "effective_date": "2026-09-29",
                   "actual": {"date": "2026-09-28", "rate": .1}, "est_rate": .5} for b in bases]
    fixed = datetime.fromisoformat("2026-09-29T19:00:00").replace(tzinfo=BJT)
    assert display_evidence.record_display_batch(next_bases,
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="contract")
    assert display_evidence.record_display_batch([{**b, "est_source": "官方",
        "actual": {"date": "2026-09-29", "rate": .2, "base_nav": "2.1"}} for b in next_bases],
        display_policy_version=_DISPLAY_POLICY_VERSION, scope="contract",
        incomparable_dates={c: {"20260929": {"reason": "multi_session_incomparable", "block": "multi_session_target"}}
                            for c in arc.CODES})
    fps.apply_to_store(factor_path, {c: ([("2026-09-29", .3, .2, {k: .3 for k in fps.V2_FACTORS})], "2026-09-29")
        for c in arc.CODES}, execute=True, backfill=True, recorded_at="2026-09-30", model_name=fps.V2_MODEL_NAME)
    result = run(tmp_path)
    assert not result["errors"] and group(result, policy=_DISPLAY_POLICY_VERSION)["common_days"] == 1
    state = archive(tmp_path)["instances"]["prod"]
    diagnostics = [r["raw"] for r in state["records"].values() if r["kind"] == "diagnostic"]
    assert len(diagnostics) == 3
    assert all(r["reason"] == "multi_session_incomparable" and r["block"] == "multi_session_target" for r in diagnostics)
    assert result["invalid_rows"]["factor"] == 6  # 三条v1身份不足，三条v2显式回填。



def test_readonly_cli_does_not_create_import_bytecode_in_clean_script_directory(tmp_path):
    """干净目录首跑也不能借导入创建pyc；缺归档时不初始化文件。"""
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for source in (SCRIPT, READER_SCRIPT, STATS_SCRIPT):
        shutil.copyfile(source, scripts / source.name)
    before = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*"))
    result = subprocess.run([sys.executable, str(scripts / READER_SCRIPT.name),
        "--instance", "prod", "--archive", str(tmp_path / "missing/archive.json")],
        capture_output=True, text=True, check=False)
    assert result.returncode == 3
    assert sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*")) == before



def test_paused_legacy_v1_does_not_block_other_funds_or_v2_freezes(tmp_path):
    display, factor = rows(39)
    _ds, fs = sources(tmp_path, display, factor)
    fs["018229"]["factor_pool"] = [{k: r[k] for k in (
        "date", "est", "official", "diff", "formula_version", "mode", "recorded_at")} for r in factor]
    (tmp_path / "factor.json").write_text(json.dumps(fs))
    run(tmp_path)
    display, factor = rows(41)
    sources(tmp_path, display, factor)  # 仅v1历史消失，三只v2继续推进。
    result = run(tmp_path)
    assert result["errors"] and len(result["new_pauses"]) == 1
    assert all(group(result, code=c)["frozen_valid"] and group(result, code=c)["review_ready"] for c in arc.CODES)
    assert any(w.get("code") == "018229" and w.get("model") == "factor_pool" for w in result["warnings"])
    argv = cli_args(tmp_path)[2:]
    assert arc.main(argv) == 0  # 持久暂停告警不使每晚cron恒为rc2。
    before = {c: group(result, code=c)["frozen_sha256"] for c in arc.CODES}
    result = run(tmp_path, stream_epochs={"018229/factor_pool": "e2"})
    assert all(group(result, code=c)["common_days"] == 41 for c in arc.CODES)
    assert all(group(result, code=c)["frozen_sha256"] == before[c] for c in arc.CODES)


@pytest.mark.parametrize("malformed", ["unknown_field", "bad_date", "not_list", "bad_watermark", "non_object"])
def test_transient_format_errors_do_not_pause_stream_or_invalidate_frozen_history(tmp_path, malformed):
    display, factor = rows(40)
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    frozen_sha = group(result)["frozen_sha256"]
    display, factor = rows(41)
    _ds, fs = sources(tmp_path, display, factor)
    entry = fs["017730"]
    if malformed == "unknown_field":
        entry["factor_pool_v2"][-1]["new_field"] = "unrecognized"
    elif malformed == "bad_date":
        entry["factor_pool_v2"][-1]["date"] = "bad-date"
    elif malformed == "non_object":
        entry["factor_pool_v2"][-1] = []
    elif malformed == "not_list":
        entry["factor_pool_v2"] = "broken"
    else:
        entry["forward_watermark_v2"] = "broken"
    (tmp_path / "factor.json").write_text(json.dumps(fs))
    result = run(tmp_path)
    g = group(result)
    assert result["errors"] and not g["source_inputs_ok"] and not g["review_ready"]
    assert g["common_days"] == 40 and g["frozen_valid"] and g["frozen_sha256"] == frozen_sha
    assert group(result, code="270023")["review_ready"]
    stream = group(inspect(tmp_path))["stream"]
    assert not stream["paused"]
    key = frozen_key(inspect(tmp_path))
    assert reader.export_frozen(tmp_path / "archive.json", instance_name="prod", group_key=key)["frozen_valid"]
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert not result["errors"] and group(result)["common_days"] == 41
    assert group(result)["review_ready"] and group(result)["frozen_sha256"] == frozen_sha


@pytest.mark.parametrize("unavailable", ["display", "factor"])
def test_first_successful_import_is_tracked_separately_for_each_source(tmp_path, unavailable):
    display, factor = rows(30)
    sources(tmp_path, display, factor)
    (tmp_path / f"{unavailable}.json").write_text("broken")
    run(tmp_path)
    sources(tmp_path, display, factor)
    run(tmp_path, now="2027-01-02T00:00:00+00:00")
    instance = archive(tmp_path)["instances"]["prod"]
    assert instance["source_imports"]["display"] != instance["source_imports"]["factor"]
    assert {r["origin"] for r in instance["records"].values() if r["kind"] == unavailable} == {"existing_record_import"}
    display, factor = rows(31)
    sources(tmp_path, display, factor)
    run(tmp_path)
    instance = archive(tmp_path)["instances"]["prod"]
    assert {r["origin"] for r in instance["records"].values()
            if r["kind"] == unavailable and r["date"] == factor[-1]["date"]} == {"observed_record"}


def test_single_stream_epoch_is_persistent_and_keeps_other_frozen_inputs(tmp_path):
    display, factor = rows(41)
    sources(tmp_path, display, factor)
    first = run(tmp_path)
    old_sha = {c: group(first, code=c)["frozen_sha256"] for c in arc.CODES}
    display[0].update(estimate=.6, diff=.4)
    ds, _fs = sources(tmp_path, display, factor)
    # 仅017730有冲突，其余两只的原始展示保持不变。
    for code in ("270023", "018229"):
        ds["history"][code][0].update(estimate=.5, diff=.3)
    (tmp_path / "display.json").write_text(json.dumps(ds))
    assert not group(run(tmp_path))["frozen_valid"]
    override = {"017730/factor_pool_v2": "e2"}
    result = run(tmp_path, stream_epochs=override)
    assert group(result, epoch="e2")["common_days"] == 0
    assert group(result)["frozen_sha256"] == old_sha["017730"]
    assert not group(result)["frozen_valid"]
    for count in (70, 82):
        display, factor = rows(count)
        sources(tmp_path, display[-30:], factor)
        result = run(tmp_path)  # cron不重复传覆盖也继续e2，不倒回旧批次。
    assert group(result, epoch="e2")["common_days"] == 41
    assert group(result, epoch="e2")["frozen_valid"]
    assert group(result, epoch="e2")["dates"][0] == factor[41]["date"]
    assert group(result)["frozen_sha256"] == old_sha["017730"] and not group(result)["frozen_valid"]
    for code in ("270023", "018229"):
        assert group(result, code=code)["common_days"] == 82
        assert group(result, code=code)["frozen_sha256"] == old_sha[code]
        assert group(result, code=code)["frozen_valid"]


def test_single_stream_epoch_cli_rejects_bad_or_duplicate_identity_without_writes(tmp_path):
    display, factor = rows(4)
    sources(tmp_path, display, factor)
    base = cli_args(tmp_path)[2:]
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for values in (["999999/factor_pool_v2=e2"], ["017730/unknown=e2"],
                   ["017730/factor_pool_v2=e2", "017730/factor_pool_v2=e3"]):
        argv = base + [v for value in values for v in ("--stream-epoch", value)]
        assert arc.main(argv) == 3
        assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before
    assert arc.main(base + ["--stream-epoch", "017730/factor_pool_v2=e2"]) == 0
    instance = archive(tmp_path)["instances"]["prod"]
    assert instance["epoch_overrides"] == {"017730/factor_pool_v2": "e2"}


def test_old_candidate_archive_can_be_read_without_inventing_source_origins(tmp_path):
    display, factor = rows(3)
    sources(tmp_path, display, factor)
    run(tmp_path)
    data = archive(tmp_path)
    instance = data["instances"]["prod"]
    instance.pop("source_imports")
    instance.pop("epoch_overrides")
    instance.pop("stream_imports")
    data["content_sha256"] = arc.digest(data["instances"])
    (tmp_path / "archive.json").write_bytes(arc.canonical(data))
    before = (tmp_path / "archive.json").read_bytes()
    assert group(inspect(tmp_path))["common_days"] == 3
    assert (tmp_path / "archive.json").read_bytes() == before
    run(tmp_path)
    instance = archive(tmp_path)["instances"]["prod"]
    assert set(instance["source_imports"]) == {"display", "factor"}
    assert {r["origin"] for r in instance["records"].values()} == {"existing_record_import"}



def test_stream_epoch_override_cannot_reopen_an_old_epoch_or_affect_other_models(tmp_path):
    display, factor = rows(41)
    sources(tmp_path, display, factor)
    run(tmp_path)
    run(tmp_path, stream_epochs={"017730/factor_pool_v2": "e2"})
    before = (tmp_path / "archive.json").read_bytes()
    with pytest.raises(ValueError, match="不能复用旧epoch"):
        run(tmp_path, stream_epochs={"017730/factor_pool_v2": "e1"})
    assert (tmp_path / "archive.json").read_bytes() == before
    result = run(tmp_path, stream_epochs={"017730/factor_pool_v2": "e2"})
    assert group(result, epoch="e2")["common_days"] == 0
    assert group(result, code="270023")["common_days"] == 41



def test_whole_source_failure_blocks_all_dependent_freezes_without_losing_evidence(tmp_path):
    display, factor = rows(41)
    ds, _fs = sources(tmp_path, display, factor)
    ds["diagnostics"] = {code: "invalid" for code in arc.CODES}
    (tmp_path / "display.json").write_text(json.dumps(ds))
    result = run(tmp_path)
    assert all(group(result, code=c)["ready_40"] and not group(result, code=c)["frozen_valid"] for c in arc.CODES)
    (tmp_path / "display.json").write_text("broken")
    result = run(tmp_path)
    assert result["errors"]
    for code in arc.CODES:
        g = group(result, code=code)
        assert g["common_days"] == 41 and not g["frozen_valid"] and not g["review_ready"]
        assert g["blocking_inputs"]
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert all(group(result, code=c)["review_ready"] for c in arc.CODES)



@NEEDS_FLOCK
@pytest.mark.parametrize("cause", ["watermark_regressed", "history_disappeared", "continuity_unverified"])
def test_new_pause_has_one_cli_failure_and_explicit_status_without_blocking_healthy_freezes(tmp_path, cause):
    display, factor = rows(39)
    sources(tmp_path, display, factor)
    run(tmp_path)
    display, factor = rows(41)
    _ds, fs = sources(tmp_path, display, factor)
    entry = fs["017730"]
    if cause == "watermark_regressed":
        entry["forward_watermark_v2"] = factor[37]["date"]
    elif cause == "history_disappeared":
        entry["factor_pool_v2"] = []
    else:
        _display, disjoint = rows(41, offset=39)
        entry["factor_pool_v2"] = disjoint
        entry["forward_watermark_v2"] = disjoint[-1]["date"]
    (tmp_path / "factor.json").write_text(json.dumps(fs))
    env = dict(os.environ, FC_CRON_STATUS_DIR=str(tmp_path / "cron-status"), FC_DEPLOY_LOCK=str(tmp_path / "deploy.lock"))
    command = ["sh", str(ROOT / "scripts/cron_run.sh"), "archive", str(tmp_path / "cron.log"), "--", *cli_args(tmp_path)]
    first = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert first.returncode == 2
    status = tmp_path / "cron-status/archive.last"
    assert "status=FAIL rc=2" in status.read_text()
    snapshot = inspect(tmp_path)
    assert group(snapshot)["stream_paused"] and group(snapshot)["pause_reasons"] == [cause]
    assert group(snapshot)["common_days"] == 0
    assert group(snapshot, code="270023")["frozen_valid"]
    assert group(snapshot, code="018229")["frozen_valid"]
    result = run(tmp_path)
    assert not result["errors"] and not result["new_pauses"]
    assert group(result)["stream_paused"] and not group(result)["source_inputs_ok"]
    assert group(result, code="270023")["source_inputs_ok"] and group(result, code="270023")["review_ready"]
    repeated = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert repeated.returncode == 0 and "status=ok rc=0" in status.read_text()


def test_persistent_bad_row_does_not_relabel_future_observations_as_initial_import(tmp_path):
    def write_source(count):
        display, factor = rows(count)
        _ds, fs = sources(tmp_path, display, factor)
        for code in arc.CODES:
            fs[code]["factor_pool"] = [{k: r[k] for k in (
                "date", "est", "official", "diff", "formula_version", "mode", "recorded_at")} for r in factor]
        fs["018229"]["factor_pool"][0]["unexpected"] = "retained-bad-row"
        (tmp_path / "factor.json").write_text(json.dumps(fs))
        return factor
    write_source(3)
    run(tmp_path)
    instance = archive(tmp_path)["instances"]["prod"]
    first = dict(instance["stream_imports"])
    assert "factor" not in instance["source_imports"]
    for count in (4, 5):
        factor = write_source(count)
        run(tmp_path)
    instance = archive(tmp_path)["instances"]["prod"]
    fresh = [r for r in instance["records"].values() if r["kind"] == "factor" and r["date"] >= factor[3]["date"]]
    assert len(fresh) == 12 and {r["origin"] for r in fresh} == {"observed_record"}
    assert instance["stream_imports"] == first
    assert len([key for key in first if key.startswith("factor/")]) == 6


@pytest.mark.parametrize("legacy", [False, True])
def test_first_readable_model_table_is_initial_import_while_other_models_have_observations(tmp_path, legacy):
    display, factor = rows(3)
    _ds, fs = sources(tmp_path, display, factor)
    fs["018229"]["factor_pool_v2"] = "broken"
    (tmp_path / "factor.json").write_text(json.dumps(fs))
    run(tmp_path)
    assert "factor/018229/factor_pool_v2" not in archive(tmp_path)["instances"]["prod"]["stream_imports"]
    if legacy:
        data = archive(tmp_path)
        instance = data["instances"]["prod"]
        instance.pop("source_imports")
        instance.pop("stream_imports")
        data["content_sha256"] = arc.digest(data["instances"])
        (tmp_path / "archive.json").write_bytes(arc.canonical(data))
    display, factor = rows(5)
    sources(tmp_path, display, factor)
    run(tmp_path)
    instance = archive(tmp_path)["instances"]["prod"]
    delayed = [r for r in instance["records"].values() if r["kind"] == "factor" and r["code"] == "018229"]
    assert len(delayed) == 5 and {r["origin"] for r in delayed} == {"existing_record_import"}
    other_new = [r for r in instance["records"].values() if r["kind"] == "factor" and r["code"] == "017730"
                 and r["date"] >= factor[3]["date"]]
    assert len(other_new) == 2 and {r["origin"] for r in other_new} == {"observed_record"}


@pytest.mark.parametrize("initial_count", [None, 5])
def test_bad_watermark_archives_readable_rows_without_extending_trusted_dates(tmp_path, initial_count):
    if initial_count is not None:
        display, factor = rows(initial_count)
        sources(tmp_path, display, factor)
        run(tmp_path)
    display, factor = rows(8)
    _ds, fs = sources(tmp_path, display, factor)
    fs["017730"]["forward_watermark_v2"] = "broken"
    (tmp_path / "factor.json").write_text(json.dumps(fs))
    result = run(tmp_path)
    instance = archive(tmp_path)["instances"]["prod"]
    retained = [r for r in instance["records"].values() if r["kind"] == "factor" and r["code"] == "017730"]
    assert len(retained) == 8
    assert group(result)["common_days"] == (initial_count or 0)
    assert result["errors"] and not result["new_pauses"] and not group(result)["stream_paused"]
    assert group(result, code="270023")["common_days"] == 8
    original_ids = {arc.event_id(r): r for r in retained}
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert not result["errors"] and group(result)["common_days"] == 8
    assert not group(result)["stream_paused"]
    assert all(archive(tmp_path)["instances"]["prod"]["records"][k] == r for k, r in original_ids.items())


def test_offline_unknown_input_status_is_null_including_blocking_inputs(tmp_path):
    display, factor = rows(4)
    sources(tmp_path, display, factor)
    run(tmp_path)
    result = inspect(tmp_path)
    assert all(g["blocking_inputs"] is None and g["source_inputs_ok"] is None and g["review_ready"] is None
               for g in result["groups"])
    assert all(not g["stream_paused"] and g["pause_reasons"] == [] for g in result["groups"])


def varied_rows(count):
    """误差逐日变化的配对原行（delta 非常数），供并列描述统计用。"""
    display, factor = rows(count)
    for i, (d, f) in enumerate(zip(display, factor)):
        d["estimate"] = round(.2 + ((i * 37) % 11 - 5) / 20, 4)
        d["diff"] = round(d["estimate"] - .2, 4)
        f["est"] = round(.2 + ((i * 53) % 7 - 3) / 40, 4)
        f["diff"] = round(f["est"] - .2, 4)
    return display, factor


LEGACY_METRIC_KEYS = {"baseline", "candidate", "delta_mae", "bootstrap_95_ci", "bootstrap_seed",
                      "bootstrap_resamples", "daily_wins", "halves"}


def test_nightly_comparison_is_byte_stable_and_carries_no_inference(tmp_path):
    """每晚 --execute 路径与 comparison 一行不改：旧 iid CI 逐位钉死，新统计不进归档与日志结果。"""
    display, factor = varied_rows(7)
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    metrics = group(result)["metrics"]
    assert set(metrics) == LEGACY_METRIC_KEYS
    assert metrics["bootstrap_95_ci"] == [0.04642857142857143, 0.14642857142857144]
    assert metrics["delta_mae"] == 0.1 and metrics["daily_wins"] == 6
    assert all("inference" not in g for g in result["groups"])
    stored = (tmp_path / "archive.json").read_bytes()
    assert b"inference" not in stored and b"paired_t" not in stored
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    inspected = inspect(tmp_path)
    assert group(inspected)["metrics"] == metrics
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def test_inspection_inference_small_sample_only_primary_and_lag1(tmp_path):
    display, factor = varied_rows(7)
    sources(tmp_path, display, factor)
    run(tmp_path)
    inf = group(inspect(tmp_path))["inference"]
    assert inf["descriptive_only"] is True and inf["n"] == 7
    primary = inf["primary"]
    assert primary["statistic"] == "paired_t_one_sided" and primary["reason"] is None
    delta = [abs(d["estimate"] - .2) - abs(f["est"] - .2) for d, f in zip(display, factor)]
    expected = reader.stats.paired_t_one_sided(delta)
    assert primary["value"]["df"] == 6
    assert primary["value"]["p"] == pytest.approx(expected["p"], abs=1e-12)
    diag = inf["diagnostics"]
    # n<20：块 bootstrap 与 HAC 直接不出值并给原因，不只是加小样本标记。
    assert diag["block_bootstrap_95_ci"]["value"] is None and diag["block_bootstrap_95_ci"]["reason"] == "n<20"
    assert diag["hac_t_one_sided"]["value"] is None and diag["hac_t_one_sided"]["reason"] == "n<20"
    assert diag["delta_lag1_autocorr"]["value"] == pytest.approx(reader.stats.lag1_autocorr(delta))


def test_inspection_inference_full_sample_outputs_blocks_and_hac(tmp_path):
    display, factor = varied_rows(25)
    sources(tmp_path, display, factor)
    run(tmp_path)
    inf = group(inspect(tmp_path))["inference"]
    blocks = inf["diagnostics"]["block_bootstrap_95_ci"]
    assert set(blocks["value"]) == {"2", "3", "4", "5"} and blocks["reason"] is None
    assert all(low <= 0.094 + 1e-9 and high >= 0.094 - 1e-9 for low, high in blocks["value"].values())
    assert inf["diagnostics"]["hac_t_one_sided"]["value"]["lag"] == 2
    again = group(inspect(tmp_path))["inference"]
    assert again == inf, "固定种子：同一归档两次巡检逐位相同"
    json.dumps(inf, allow_nan=False)


@pytest.mark.parametrize("count,reason", [(4, "constant_or_nonfinite_delta"), (2, "n<=3"), (1, "n<=3")])
def test_inspection_inference_degenerate_inputs_are_none_and_cli_succeeds(tmp_path, count, reason, capsys):
    """现有 fixture 的常数 delta 与 n≤3 不得让巡检失败或输出非有限数。"""
    display, factor = rows(count)
    sources(tmp_path, display, factor)
    run(tmp_path)
    inf = group(inspect(tmp_path))["inference"]
    assert inf["primary"]["value"] is None and inf["primary"]["reason"] == reason
    assert inf["diagnostics"]["delta_lag1_autocorr"]["value"] is None
    rc = reader.main(["--archive", str(tmp_path / "archive.json"), "--instance", "prod"])
    assert rc == 0
    json.loads(capsys.readouterr().out)


def test_inspection_inference_errors_are_contained(tmp_path, monkeypatch, capsys):
    display, factor = varied_rows(7)
    sources(tmp_path, display, factor)
    run(tmp_path)

    def boom(*_args, **_kwargs):
        raise ZeroDivisionError("boom")

    monkeypatch.setattr(reader.stats, "paired_t_one_sided", boom)
    inf = group(inspect(tmp_path))["inference"]
    assert inf["primary"] == {"statistic": "paired_t_one_sided", "h1": "candidate_more_accurate",
                              "value": None, "reason": "error:ZeroDivisionError"}
    assert inf["diagnostics"] is None
    assert reader.main(["--archive", str(tmp_path / "archive.json"), "--instance", "prod"]) == 0
    assert json.loads(capsys.readouterr().out)["groups"]


def test_frozen_export_does_not_carry_inference(tmp_path):
    display, factor = varied_rows(41)
    sources(tmp_path, display, factor)
    run(tmp_path)
    key = frozen_key(inspect(tmp_path))
    bundle = reader.export_frozen(tmp_path / "archive.json", instance_name="prod", group_key=key)
    assert "inference" not in bundle and set(bundle["metrics"]) == LEGACY_METRIC_KEYS
    unsigned = {k: v for k, v in bundle.items() if k != "export_sha256"}
    assert arc.digest(unsigned) == bundle["export_sha256"]
    # 冻结组的巡检描述统计取冻结 40 行，与导出 metrics 同源。
    inf = next(g for g in inspect(tmp_path)["groups"] if g["group_key"] == key)["inference"]
    assert inf["n"] == 40 and inf["primary"]["value"] is not None


def test_candidate_display_identity_is_archived_as_its_own_partition(tmp_path):
    """v1.15.2:某只基金被记账台候选接管展示的那一段有自己的展示身份(带 ``+ @ #``),归档认得、各段各归各的。"""
    identity = "display_policy_v4+lab.us.lab_ov_combo_core@lab_ov_combo_core_w120_l30_v1#s2"
    display, factor = rows(45)
    for r in display[20:]:
        r["display_policy_version"] = identity
    sources(tmp_path, display, factor)
    result = run(tmp_path)
    assert group(result)["common_days"] == 20
    assert group(result, policy=identity)["common_days"] == 25


@pytest.mark.parametrize("policy", [
    "display_policy_v4+lab.jp.lab_combo_core@v1#s1", "display_policy_v4+lab.cn.lab combo@v1#s1",
    "display_policy_v4+lab.cn.lab_combo_core@v1", "display_policy_v4+lab.cn.lab_combo_core@v1#s", "+lab.cn.x@v1#s1",
])
def test_malformed_candidate_identities_are_still_rejected(policy):
    import importlib.util
    spec = importlib.util.spec_from_file_location("afd_policy_probe", ROOT / "scripts" / "archive_forward_display.py")
    afd = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(afd)
    with pytest.raises(afd.ArchiveError):
        afd.policy_label(policy)
    good = "display_policy_v4+lab.cn.lab_combo_core@lab_combo_core_w120_l30_v1#s1"
    assert afd.policy_label(good) == good and afd.policy_label("display_policy_v4") == "display_policy_v4"

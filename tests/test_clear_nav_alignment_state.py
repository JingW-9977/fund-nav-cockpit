"""净值日默认模式切换后的真外盘主锚定向清理工具。"""
from __future__ import annotations

import copy
import json

import pytest

from core import config
from scripts import clear_nav_alignment_state as cleaner


def _entry(anchor="hkHSI"):
    return {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "anchor_source": "f10"},
        "actual": {"date": "2026-09-25", "nav": 1.2},
        "error_history": [
            {"date": "2026-09-24", "diff": 1.0, "source": "拟合(海外)"},
        ],
        "candidate_errors": {
            "fit": [{"date": "2026-09-24", "diff": 1.0}],
            "hybrid": [],
            "gsz": [],
        },
        "error_offset": 0.5,
        "deviation": {"fit_mae": 1.0},
        "shadow_errors": {},
        "model_shadow_errors": {"holding_top10": [{"date": "2026-09-25", "diff": 0.8}]},
        "pending_estimates": {"20260925": {"rate": 1.0}},
        "intraday_carry": {"rate": 1.0},
        "intraday_pnl_snapshot": {"est_rate": 1.0},
        "multi_session_diag": [{"date": "2026-09-25"}],
        "pending_orphan_diag": [{"date": "2026-09-25"}],
        "pending_missing_diag": [{"date": "2026-09-25"}],
    }


def _payload():
    return {
        "_version": config.CACHE_VERSION,
        "_entry_versions": {"000001": 4, "000002": 7},
        "000001": _entry(),
        "000002": _entry("sh513100"),
    }


def test_main_scope_is_precise_and_reports_provenance():
    updated, summaries = cleaner.build_plan(_payload(), main_codes={"000001"})
    entry = updated["000001"]
    assert entry["strategy"] == _entry()["strategy"]
    assert entry["actual"] == _entry()["actual"]
    assert "error_history" not in entry
    assert set(entry["candidate_errors"]) == {"gsz", "hybrid"}
    assert entry["shadow_errors"] == _entry()["shadow_errors"]
    assert entry["model_shadow_errors"] == _entry()["model_shadow_errors"]
    for field in cleaner.RESET_FIELDS:
        assert field not in entry
    assert updated["000002"] == _payload()["000002"]
    assert updated["_entry_versions"] == {"000001": 5, "000002": 7}
    assert summaries == [{
        "code": "000001", "anchor": "hkHSI", "anchor_source": "f10",
        "mode_source": "default", "removed_fields": list(cleaner.RESET_FIELDS),
        "removed_rows": {
            "error_history": 1, "candidate_errors.fit": 1,
        },
    }]


def test_explicit_same_and_proxy_anchor_are_rejected(monkeypatch):
    from core.valuation import nav_alignment

    monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "000001", {
        "mode": nav_alignment.NAV_DAY_MODE_US_SAME,
        "changed_at": "2026-09-01T00:00:00Z",
    })
    with pytest.raises(ValueError, match="逐基金"):
        cleaner.build_plan(_payload(), main_codes={"000001"})
    with pytest.raises(ValueError, match="真外盘"):
        cleaner.build_plan(_payload(), main_codes={"000002"})


@pytest.mark.parametrize("mutate, match", [
    (lambda p: [], "根节点"),
    (lambda p: {"_entry_versions": []}, "cache 缺少"),
    (lambda p: {**p, "000001": {**p["000001"], "strategy": []}}, "strategy"),
    (lambda p: {**p, "000001": {**p["000001"], "error_history": [{}]}}, "来源无法判定"),
    (lambda p: {**p, "000001": {**p["000001"], "candidate_errors": {"fit": {}}}}, "不是数组"),
])
def test_invalid_or_ambiguous_cache_fails_closed(mutate, match):
    with pytest.raises(ValueError, match=match):
        cleaner.build_plan(mutate(_payload()), main_codes={"000001"})


def test_missing_code_fails_closed():
    with pytest.raises(ValueError, match="缺少基金"):
        cleaner.build_plan(_payload(), main_codes={"999999"})


@pytest.mark.parametrize("mutate, match", [
    (lambda e: e.update(shadow_errors={"usIXIC": [{"date": "2026-09-25"}]}), "shadow_errors"),
    (lambda e: e["pending_estimates"]["20260925"].update(shadow={"usIXIC": 1.0}), "pending.shadow"),
    (lambda e: e["candidate_errors"]["gsz"].append({"date": "2026-09-25"}), "candidate_errors.gsz"),
    (lambda e: e["candidate_errors"]["hybrid"].append({"date": "2026-09-25"}), "candidate_errors.hybrid"),
    (lambda e: e["error_history"].append({"source": "实时(海外)"}), "非 fit"),
])
def test_non_fit_or_shadow_evidence_requires_manual_review(mutate, match):
    payload = _payload()
    mutate(payload["000001"])
    with pytest.raises(ValueError, match=match):
        cleaner.build_plan(payload, main_codes={"000001"})


def test_dry_run_does_not_write_and_reports_provenance(tmp_path, caplog):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps(_payload()), encoding="utf-8")
    before = path.read_bytes()
    with caplog.at_level("INFO", logger="clear_nav_alignment_state"):
        assert cleaner.main(["--cache-file", str(path), "--main-code", "000001"]) == 0
    assert path.read_bytes() == before
    assert not list(tmp_path.glob("*.pre-nav-alignment-*.bak"))
    assert "anchor=hkHSI anchor_source=f10 mode_source=default" in caplog.text


def test_execute_backs_up_writes_and_invalidates_memory_cache(tmp_path, monkeypatch):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps(_payload()), encoding="utf-8")
    raw = path.read_bytes()
    monkeypatch.setitem(config._mem_cache, "data", {"stale": True})
    backup, _summaries = cleaner.execute_plan(
        path, expected_digest=cleaner._digest(raw), main_codes={"000001"},
        stamp="20260928T120000",
    )
    assert backup.read_bytes() == raw
    assert backup.name == "cache.json.pre-nav-alignment-20260928T120000.bak"
    runtime_backups = {
        path.with_name(path.name + ".bak"),
        path.with_name(path.name + ".bak.1"),
    }
    assert backup not in runtime_backups
    written = json.loads(path.read_text(encoding="utf-8"))["000001"]
    assert "error_history" not in written
    assert "intraday_pnl_snapshot" not in written
    assert config._mem_cache["data"] is None


def test_execute_rejects_cas_conflict_without_backup(tmp_path):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps(_payload()), encoding="utf-8")
    with pytest.raises(RuntimeError, match="已变化"):
        cleaner.execute_plan(
            path, expected_digest="0" * 64, main_codes={"000001"},
            stamp="20260928T120000",
        )
    assert not list(tmp_path.glob("*.pre-nav-alignment-*.bak"))


def test_write_verification_failure_restores_original(tmp_path, monkeypatch):
    path = tmp_path / "cache.json"
    path.write_text(json.dumps(_payload()), encoding="utf-8")
    raw = path.read_bytes()

    def corrupt_write(target, _payload):
        target.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(config, "save_json_file", corrupt_write)
    with pytest.raises(RuntimeError, match="已恢复"):
        cleaner.execute_plan(
            path, expected_digest=cleaner._digest(raw), main_codes={"000001"},
            stamp="20260928T120000",
        )
    assert path.read_bytes() == raw


def test_plan_is_pure():
    payload = _payload()
    before = copy.deepcopy(payload)
    cleaner.build_plan(payload, main_codes={"000001"})
    assert payload == before



def test_sharded_execute_keeps_other_entry_and_creates_directory_backup(tmp_path, monkeypatch):
    from core import quant_cache_store
    path = tmp_path / "quant_engine_cache.json"
    monkeypatch.setattr(config, "CACHE_FILE", path)
    payload = _payload()
    quant_cache_store.directory(path).mkdir()
    (quant_cache_store.directory(path) / "entries").mkdir()
    config.save_json_file(quant_cache_store.manifest_path(path), {
        "layout": 6, "entry_schema": config.CACHE_VERSION, "tombstones": {},
    })
    for code in ("000001", "000002"):
        config.save_json_file(quant_cache_store.entry_path(path, code), {
            "version": payload["_entry_versions"][code], "entry": payload[code],
        })
    assert cleaner.main(["--cache-file", str(path), "--main-code", "000001"]) == 0
    assert config.read_cache_at(path)["000001"] == payload["000001"]
    assert cleaner.main(["--cache-file", str(path), "--main-code", "000001",
                         "--execute"]) == 0
    actual = config.read_cache_at(path)
    assert "error_history" not in actual["000001"]
    assert actual["_entry_versions"]["000001"] == 5
    assert actual["000002"] == payload["000002"]
    assert actual["_entry_versions"]["000002"] == 7
    assert list(tmp_path.glob("quant_cache.pre-nav-alignment-*.bak"))


def test_sharded_explicit_cache_file_does_not_write_default_layout(tmp_path, monkeypatch):
    from core import quant_cache_store
    default_file = tmp_path / "default" / "quant_engine_cache.json"
    default_file.parent.mkdir()
    monkeypatch.setattr(config, "CACHE_FILE", default_file)
    config.save_cache({"000001": {"sentinel": "unchanged"}})
    default_entry = quant_cache_store.entry_path(default_file, "000001")
    before = default_entry.read_bytes()

    target_file = tmp_path / "target" / "quant_engine_cache.json"
    target_file.parent.mkdir()
    payload = _payload()
    target_layout = quant_cache_store.directory(target_file)
    (target_layout / "entries").mkdir(parents=True)
    config.save_json_file(quant_cache_store.manifest_path(target_file), {
        "layout": 6, "entry_schema": config.CACHE_VERSION, "tombstones": {},
    })
    for code in ("000001", "000002"):
        config.save_json_file(quant_cache_store.entry_path(target_file, code), {
            "version": payload["_entry_versions"][code], "entry": payload[code],
        })
    assert cleaner.main(["--cache-file", str(target_file), "--main-code", "000001",
                         "--execute"]) == 0
    assert "error_history" not in quant_cache_store.read_cache_at(target_file)["000001"]
    assert default_entry.read_bytes() == before
    assert config.load_cache_view(["000001"])["000001"] == {"sentinel": "unchanged"}

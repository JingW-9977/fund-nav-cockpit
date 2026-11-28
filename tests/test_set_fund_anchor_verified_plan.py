"""用户提供的锚计划只能修改明确列出的基金。"""
from tests.test_set_fund_anchor_plan_file import _doc, _setup, _snapshot, sfa
import json
import os
import stat


def test_preview_then_execute_is_scoped_and_repeatable(monkeypatch, tmp_path):
    doc = _doc()
    state, plan = _setup(monkeypatch, tmp_path, doc)
    before = _snapshot(tmp_path)
    assert sfa.main(["--plan-file", str(plan)]) == 0
    assert _snapshot(tmp_path) == before
    assert sfa.main(["--plan-file", str(plan), "--execute"]) == 0
    after = state.read_bytes()
    assert after != before[str(state.relative_to(tmp_path))]
    assert sfa.main(["--plan-file", str(plan), "--execute"]) == 0
    assert state.read_bytes() == after


def test_verified_backup_is_private(tmp_path):
    original = tmp_path / "overrides.json"
    original.write_text(json.dumps({"overrides": {}}), encoding="utf-8")
    backup = sfa._backup_original(original, "example", "test")
    assert backup.read_bytes() == original.read_bytes()
    assert stat.S_IMODE(os.stat(backup).st_mode) == 0o600

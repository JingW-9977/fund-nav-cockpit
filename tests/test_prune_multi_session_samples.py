"""多场目标净值日学习样本定向剔除工具(v1.12.6)。"""
from __future__ import annotations

import copy
import json
import stat

import pytest

from core import config, quant_cache_store
from scripts import prune_multi_session_samples as pruner

pytestmark = pytest.mark.usefixtures("overseas_calendar_coverage_2026")


def _row(date, est, official, source="拟合(海外)"):
    return {"date": date, "est_raw": est, "official": official,
            "diff": round(est - official, 4), "source": source}


def _cand(date, est, official):
    return {"date": date, "est": est, "official": official,
            "diff": round(est - official, 4), "formula_version": "fit_fx_nav_v3"}


def _entry(anchor="hkHSI"):
    return {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "港股跟踪"},
        "error_history": [
            _row("2026-09-28", 0.54, -0.54),
            _row("2026-09-29", -0.6086, -0.51),
            _row("2026-09-30", 0.3349, 0.28),
        ],
        "candidate_errors": {"fit": [
            _cand("2026-09-28", 0.54, -0.54),
            _cand("2026-09-29", -0.6086, -0.51),
            _cand("2026-09-30", 0.3349, 0.28),
        ]},
        "shadow_errors": {"sh513180": [_cand("2026-09-28", 0.3, -0.54)]},
        "error_offset": 0.0,
        "pending_estimates": {"20261008": {"rate": -0.63, "nav_date": "20261008"}},
    }


def _payload():
    return {
        "_version": config.CACHE_VERSION,
        "_entry_versions": {"000071": 470, "000072": 9},
        "000071": _entry(),
        "000072": _entry(),
    }


def _ledger():
    def hist(date, est, off):
        return {"date": date, "estimate": est, "official": off, "diff": round(est - off, 4),
                "source": "拟合(海外)", "display_policy_version": "display_policy_v4",
                "captured_at": f"{date}T19:05:08+08:00"}
    return {
        "version": 1,
        "pending": {"000071": {"20261009": {"display_policy_v4": {"latest": {"estimate": 0.1}}}}},
        "history": {
            "000071": [hist("2026-09-30", 0.33, 0.28), hist("2026-10-08", 0.4, -1.6)],
            "000072": [hist("2026-10-08", 0.4, -1.5)],
        },
        "diagnostics": {},
    }


class TestCachePlan:
    def test_removes_only_target_date_rows_and_records_diag(self):
        payload = _payload()
        original = copy.deepcopy(payload)
        updated, summaries = pruner.build_cache_plan(payload, codes={"000071"}, days=["20260928"])
        assert payload == original, "计划必须是纯函数"
        entry = updated["000071"]
        assert [r["date"] for r in entry["error_history"]] == ["2026-09-29", "2026-09-30"]
        assert [r["date"] for r in entry["candidate_errors"]["fit"]] == ["2026-09-29", "2026-09-30"]
        assert "shadow_errors" not in entry                         # 只剩空表即整键移除
        assert entry["pending_estimates"] == original["000071"]["pending_estimates"]
        assert entry["multi_session_diag"] == [{
            "date": "2026-09-28", "official": -0.54, "slot_rate": 0.54, "source": "拟合(海外)",
            "sessions_recorded": 0, "block": "multi_session_target", "pruned": True,
        }]
        assert entry["error_offset"] == 0.0
        assert updated["_entry_versions"] == {"000071": 471, "000072": 9}
        assert updated["000072"] == original["000072"]
        assert set(summaries[0]["dates"]["20260928"]) == {
            "error_history", "candidate_errors.fit", "shadow_errors.sh513180"}

    def test_idempotent_second_pass_changes_nothing(self):
        once, first = pruner.build_cache_plan(_payload(), codes={"000071"}, days=["2026-09-28"])
        assert first[0]["dates"]["20260928"], "带横线的日期也要命中"
        twice, summaries = pruner.build_cache_plan(once, codes={"000071"}, days=["2026-09-28"])
        assert twice == once
        assert summaries[0]["dates"] == {"20260928": {}}
        assert len(twice["000071"]["multi_session_diag"]) == 1

    def test_existing_runtime_diag_is_not_duplicated(self):
        payload = _payload()
        payload["000071"]["multi_session_diag"] = [{"date": "2026-09-28", "block": "multi_session_target"}]
        updated, _ = pruner.build_cache_plan(payload, codes={"000071"}, days=["20260928"])
        assert updated["000071"]["multi_session_diag"] == payload["000071"]["multi_session_diag"]

    def test_offset_is_recomputed_with_runtime_formula(self):
        payload = _payload()
        payload["000071"]["error_history"] = [
            _row(f"2026-09-{d:02d}", 0.5, 0.0) for d in (21, 22, 23, 24)
        ] + payload["000071"]["error_history"]
        payload["000071"]["error_offset"] = 0.9
        updated, summaries = pruner.build_cache_plan(payload, codes={"000071"}, days=["20260928"])
        from core.valuation import evaluation
        expected = round(evaluation.compute_error_offset(
            evaluation.raw_history_for_current_formulas(updated["000071"]["error_history"])), 4)
        assert updated["000071"]["error_offset"] == expected
        assert summaries[0]["error_offset"] == (0.9, expected)

    @pytest.mark.parametrize("day", ["20260929", "20270104"])
    def test_non_multi_session_or_unknown_date_is_refused(self, day):
        with pytest.raises(ValueError, match="不是 multi_session_target"):
            pruner.build_cache_plan(_payload(), codes={"000071"}, days=[day])

    @pytest.mark.parametrize("anchor", ["sh513180", "sh000300", None])
    def test_non_real_overseas_anchor_is_refused(self, anchor):
        payload = _payload()
        payload["000071"]["strategy"]["anchor"] = anchor
        with pytest.raises(ValueError, match="不是真外盘"):
            pruner.build_cache_plan(payload, codes={"000071"}, days=["20260928"])

    def test_real_us_anchor_uses_us_session_gate(self):
        payload = _payload()
        payload["000071"]["strategy"]["anchor"] = "usIXIC"
        payload["000071"]["error_history"].append(_row("2026-10-08", 1.2, 3.5))
        updated, _ = pruner.build_cache_plan(payload, codes={"000071"}, days=["20261008"])
        assert "2026-10-08" not in [r["date"] for r in updated["000071"]["error_history"]]
        with pytest.raises(ValueError, match="不是 multi_session_target"):
            pruner.build_cache_plan(payload, codes={"000071"}, days=["20260911"])

    def test_missing_code_and_bad_structures_fail_closed(self):
        with pytest.raises(ValueError, match="缺少基金"):
            pruner.build_cache_plan(_payload(), codes={"999999"}, days=["20260928"])
        payload = _payload()
        payload["000071"]["candidate_errors"] = [1]
        with pytest.raises(ValueError, match="不是对象"):
            pruner.build_cache_plan(payload, codes={"000071"}, days=["20260928"])
        payload = _payload()
        payload["000071"]["error_history"].append("bad")
        with pytest.raises(ValueError, match="非对象行"):
            pruner.build_cache_plan(payload, codes={"000071"}, days=["20260928"])

    def test_model_shadow_rows_after_pruned_date_require_manual_review(self):
        payload = _payload()
        payload["000071"]["model_shadow_errors"] = {"holding_top10": [
            _cand("2026-09-28", 0.5, -0.54), {**_cand("2026-09-29", 0.1, -0.51), "amp_beta": 0.9},
        ]}
        with pytest.raises(ValueError, match="人工复核"):
            pruner.build_cache_plan(payload, codes={"000071"}, days=["20260928"])


class TestDisplayPlan:
    def test_removes_target_rows_and_records_incomparable_diag(self):
        ledger = _ledger()
        original = copy.deepcopy(ledger)
        updated, removed = pruner.build_display_plan(ledger, codes={"000071"}, days=["20261008"])
        assert ledger == original
        assert [r["date"] for r in updated["history"]["000071"]] == ["2026-09-30"]
        assert updated["history"]["000072"] == original["history"]["000072"]
        assert updated["diagnostics"]["000071"] == [{
            "date": "20261008", "display_policy_version": "display_policy_v4",
            "reason": "multi_session_incomparable", "block": "multi_session_target",
        }]
        assert updated["pending"] == original["pending"]
        assert removed == {"000071": {"20261008": [(0.4, -1.6, 2.0)]}}

    def test_corrupt_ledger_is_refused(self):
        with pytest.raises(ValueError):
            pruner.build_display_plan({"version": 2}, codes={"000071"}, days=["20261008"])
        bad = _ledger()
        bad["history"]["000071"].append("x")
        with pytest.raises(ValueError):
            pruner.build_display_plan(bad, codes={"000071"}, days=["20261008"])


def _sharded(tmp_path, payload):
    path = tmp_path / "quant_engine_cache.json"
    (quant_cache_store.directory(path) / "entries").mkdir(parents=True)
    config.save_json_file(quant_cache_store.manifest_path(path), {
        "layout": 6, "entry_schema": config.CACHE_VERSION, "tombstones": {},
    })
    for code in ("000071", "000072"):
        config.save_json_file(quant_cache_store.entry_path(path, code), {
            "version": payload["_entry_versions"][code], "entry": payload[code],
        })
    return path


class TestMain:
    def test_dry_run_then_execute_end_to_end(self, tmp_path, monkeypatch, caplog):
        payload = _payload()
        payload["000071"]["error_history"].append(_row("2026-10-08", 0.4, -1.6))
        path = _sharded(tmp_path, payload)
        monkeypatch.setattr(config, "CACHE_FILE", path)
        display = tmp_path / "display_evidence.json"
        config.save_json_file(display, _ledger(), mode=0o600)
        args = ["--cache-file", str(path), "--display-evidence-file", str(display),
                "--code", "000071", "--date", "2026-09-28,2026-10-08"]

        caplog.set_level("INFO", logger="prune_multi_session_samples")
        assert pruner.main(args) == 0
        assert "DRY-RUN" in caplog.text
        assert config.read_cache_at(path)["000071"] == payload["000071"]
        assert json.loads(display.read_text(encoding="utf-8")) == _ledger()
        assert not list(tmp_path.glob("*.pre-multi-session-prune-*.bak"))

        assert pruner.main(args + ["--execute"]) == 0
        actual = config.read_cache_at(path)
        assert [r["date"] for r in actual["000071"]["error_history"]] == ["2026-09-29", "2026-09-30"]
        assert [d["date"] for d in actual["000071"]["multi_session_diag"]] == ["2026-09-28", "2026-10-08"]
        assert actual["_entry_versions"]["000071"] == 471
        assert actual["000072"] == payload["000072"]
        assert actual["_entry_versions"]["000072"] == 9
        ledger = json.loads(display.read_text(encoding="utf-8"))
        assert [r["date"] for r in ledger["history"]["000071"]] == ["2026-09-30"]
        assert ledger["history"]["000072"] == _ledger()["history"]["000072"]
        assert stat.S_IMODE(display.stat().st_mode) == 0o600
        assert list(tmp_path.glob("quant_cache.pre-multi-session-prune-*.bak"))
        assert list(tmp_path.glob("display_evidence.json.pre-multi-session-prune-*.bak"))

        caplog.clear()
        assert pruner.main(args + ["--execute"]) == 0
        assert "NOTHING" in caplog.text
        assert config.read_cache_at(path)["_entry_versions"]["000071"] == 471

    def test_refusal_writes_nothing(self, tmp_path, monkeypatch):
        payload = _payload()
        path = _sharded(tmp_path, payload)
        monkeypatch.setattr(config, "CACHE_FILE", path)
        display = tmp_path / "display_evidence.json"
        config.save_json_file(display, _ledger(), mode=0o600)
        assert pruner.main(["--cache-file", str(path), "--display-evidence-file", str(display),
                            "--code", "000071", "--date", "2026-09-29", "--execute"]) == 1
        assert config.read_cache_at(path)["000071"] == payload["000071"]
        assert json.loads(display.read_text(encoding="utf-8")) == _ledger()
        assert not list(tmp_path.glob("*.pre-multi-session-prune-*.bak"))

    @pytest.mark.parametrize("argv", [
        ["--code", "000071"],
        ["--date", "2026-09-28"],
        ["--code", "71", "--date", "2026-09-28"],
        ["--code", "000071", "--date", "2026-13-01"],
    ])
    def test_bad_arguments_fail(self, argv, tmp_path):
        assert pruner.main(argv + ["--cache-file", str(tmp_path / "none.json")]) == 1

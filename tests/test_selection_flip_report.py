"""scripts/selection_flip_report.py：换源原因分类、滞回反事实与只读契约。"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from scripts import selection_flip_report as flip
from tests.valuation_fixtures import candidate_rows

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/selection_flip_report.py"
CODE = "270023"


def _day(n):
    return f"2026-09-{n:02d}"


def _write_cache(data_dir, entries):
    root = data_dir / "quant_cache"
    (root / "entries").mkdir(parents=True)
    (root / "_manifest.json").write_text(json.dumps({"layout": 6, "entry_schema": "5.1", "tombstones": {}}))
    for code, entry in entries.items():
        (root / "entries" / f"{code}.json").write_text(json.dumps({"version": 1, "entry": entry}))


def _ledger_row(day, candidate, *, eligible, selected, gates=()):
    return {"target_nav_date": day, "candidate": candidate, "capture_phase": "session_closed",
            "eligible": eligible, "selected": selected, "gate_reasons": list(gates),
            "captured_at": f"{day}T08:00:00Z"}


def _write_ledger(data_dir, code, rows, *, corrupt=False):
    fund_dir = data_dir / "valuation_ledger" / "funds" / hashlib.sha256(code.encode()).hexdigest()
    generation = "a" * 32
    target = fund_dir / "generations" / generation
    target.mkdir(parents=True)
    payload = json.dumps({"rows": rows}).encode()
    (target / "paired_session_closed.json").write_bytes(payload)
    digest = "0" * 64 if corrupt else hashlib.sha256(payload).hexdigest()
    (fund_dir / "CURRENT").write_text(json.dumps({
        "generation": generation, "code": code, "previous": [], "pending_count": 0,
        "digests": {"pending": "1" * 64, "paired_session_closed": digest,
                    "paired_in_progress": "2" * 64, "paired_ids": "3" * 64},
    }))


def _scenario():
    """1-8 日 fit 中选（holding 影子误差小得多）；9 日 score 换 holding；10 日 holding 被门控回 fit；
    11 日缺账本又换 holding；12 日均值；13 日回 fit。"""
    sources = {**{d: "拟合(海外)" for d in range(1, 9)}, 9: "持仓穿透(海外)", 10: "拟合(海外)",
               11: "持仓穿透(海外)", 12: "均值", 13: "拟合(海外)"}
    fit_diffs = [0.9, -0.8, 1.0, -0.7, 0.85, -0.95, 0.8, -0.9, 0.7, -0.6, 0.75, 0.5, -0.8]
    hold_diffs = [0.1, -0.12, 0.08, -0.1, 0.11, -0.09, 0.1, -0.1, 0.05, -0.2, 0.06, 0.04, -0.1]
    history = [{"date": _day(d), "diff": (hold_diffs if sources[d].startswith("持仓") else fit_diffs)[d - 1],
                "source": sources[d], "official": 0.1} for d in range(1, 14)]
    entry = {
        "error_history": history,
        "candidate_errors": {"fit": candidate_rows("fit", [
            {"date": _day(d), "diff": fit_diffs[d - 1], "est": 0.1 + fit_diffs[d - 1], "official": 0.1}
            for d in range(1, 14)])},
        "model_shadow_errors": {"holding_top10": [
            {"date": _day(d), "diff": hold_diffs[d - 1], "est": 0.1 + hold_diffs[d - 1], "official": 0.1,
             "formula_version": flip.holding_basket.FORMULA_VERSION} for d in range(1, 14)]},
    }
    ledger = [
        _ledger_row(_day(9), "fit", eligible=True, selected=False),
        _ledger_row(_day(9), "holding_top10", eligible=True, selected=True),
        _ledger_row(_day(10), "fit", eligible=True, selected=True),
        _ledger_row(_day(10), "holding_top10", eligible=False, selected=False,
                    gates=["runtime_wall_clock_freshness_failed"]),
    ]
    return entry, ledger


def _snapshot(path):
    return sorted((str(p.relative_to(path)), p.read_bytes() if p.is_file() else None) for p in path.rglob("*"))


def test_flip_reasons_and_hysteresis_counterfactual(tmp_path):
    entry, ledger = _scenario()
    _write_cache(tmp_path, {CODE: entry, "000001": {"error_history": [
        {"date": _day(1), "diff": 0.1, "source": "拟合"}, {"date": _day(2), "diff": 0.1, "source": "拟合"}]}})
    _write_ledger(tmp_path, CODE, ledger)
    before = _snapshot(tmp_path)
    cache = flip.read_cache_at(tmp_path / "quant_cache")
    report = flip.build_report(cache, tmp_path / "valuation_ledger")
    assert _snapshot(tmp_path) == before, "只读：不建锁、不写任何文件"
    assert set(report["funds"]) == {CODE}, "无翻转基金默认不输出"
    fund = report["funds"][CODE]
    assert fund["ledger_status"] == "ok"
    assert [(f["date"], f["from"], f["to"], f["reason"]) for f in fund["flips"]] == [
        (_day(9), "fit", "holding_top10", "score"),
        (_day(10), "holding_top10", "fit", "gate_or_availability"),
        (_day(11), "fit", "holding_top10", "no_ledger_row"),
        (_day(12), "holding_top10", "mean", "non_selector_source"),
        (_day(13), "mean", "fit", "non_selector_source"),
    ]
    assert fund["flips"][1]["incumbent_row"]["gate_reasons"] == ["runtime_wall_clock_freshness_failed"]
    first = fund["flips"][0]["hysteresis"]
    assert first["status"] == "switch" and first["n"] == 8 and first["p"] < 0.10
    decisions = fund["counterfactual"]["decisions"]
    assert decisions["switch"] == 1 and decisions["forced_by_gate"] == 1
    assert decisions["availability_unknown"] == 1 and decisions["non_selector_follow_actual"] == 2
    assert report["summary"]["reasons"]["score"] == 1 and report["summary"]["funds_scanned"] == 2


def test_insufficient_prior_keeps_incumbent(tmp_path):
    entry, ledger = _scenario()
    entry["model_shadow_errors"]["holding_top10"] = entry["model_shadow_errors"]["holding_top10"][5:]
    _write_cache(tmp_path, {CODE: entry})
    _write_ledger(tmp_path, CODE, ledger)
    report = flip.build_report(flip.read_cache_at(tmp_path / "quant_cache"), tmp_path / "valuation_ledger")
    fund = report["funds"][CODE]
    assert fund["flips"][0]["hysteresis"]["status"] == "insufficient"
    assert fund["counterfactual"]["sequence"][8] == [_day(9), "fit"], "样本不足保持现任"


def test_ledger_missing_or_digest_mismatch_is_reported_not_trusted(tmp_path):
    entry, ledger = _scenario()
    _write_cache(tmp_path, {CODE: entry, "999999": entry})
    _write_ledger(tmp_path, CODE, ledger, corrupt=True)
    report = flip.build_report(flip.read_cache_at(tmp_path / "quant_cache"), tmp_path / "valuation_ledger")
    assert report["funds"][CODE]["ledger_status"] == "digest_mismatch"
    assert report["funds"]["999999"]["ledger_status"] == "missing"
    assert all(f["reason"] in {"no_ledger_row", "non_selector_source"} for f in report["funds"][CODE]["flips"])


def test_classify_flip_unit_cases():
    eligible = {"eligible": True, "selected": True, "gate_reasons": []}
    gated = {"eligible": False, "selected": False, "gate_reasons": ["coverage_below_threshold"]}
    day = _day(3)
    assert flip.classify_flip(day, "fit", "mean", {})[0] == "non_selector_source"
    assert flip.classify_flip(day, "holding_top10", "fit", {(day, "holding_top10"): gated})[0] == "gate_or_availability"
    assert flip.classify_flip(day, "fit", "holding_top10", {(day, "fit"): eligible})[0] == "no_ledger_row"
    both = {(day, "fit"): eligible, (day, "holding_top10"): eligible}
    assert flip.classify_flip(day, "fit", "holding_top10", both)[0] == "score"
    contradictory = {(day, "fit"): eligible, (day, "holding_top10"): {**eligible, "selected": False}}
    reason, detail = flip.classify_flip(day, "fit", "holding_top10", contradictory)
    assert reason == "unclassified" and detail["note"] == "challenger_not_selected_in_ledger"
    ineligible = {(day, "fit"): eligible, (day, "holding_top10"): gated}
    assert flip.classify_flip(day, "fit", "holding_top10", ineligible)[1]["note"] == "challenger_ineligible_in_ledger"
    assert flip.source_family("拟合·校准(海外)") == "fit" and flip.source_family(None) == "other"


def test_cli_outputs_json_and_fails_closed_without_cache(tmp_path):
    entry, ledger = _scenario()
    _write_cache(tmp_path, {CODE: entry})
    _write_ledger(tmp_path, CODE, ledger)
    before = _snapshot(tmp_path)
    ok = subprocess.run([sys.executable, str(SCRIPT), "--data-dir", str(tmp_path), "--fund", CODE],
                        capture_output=True, text=True, check=False, cwd=ROOT)
    assert ok.returncode == 0, ok.stderr
    assert json.loads(ok.stdout)["funds"][CODE]["switch_count"] == 5
    assert _snapshot(tmp_path) == before
    missing = subprocess.run([sys.executable, str(SCRIPT), "--data-dir", str(tmp_path / "nope")],
                             capture_output=True, text=True, check=False, cwd=ROOT)
    assert missing.returncode == 2 and not missing.stdout
    assert not (tmp_path / "nope").exists()


def test_import_does_not_load_runtime_config():
    probe = ("import importlib.util,sys;"
             f"s=importlib.util.spec_from_file_location('flip_probe',{str(SCRIPT)!r});"
             "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
             "raise SystemExit(1 if 'core.config' in sys.modules else 0)")
    result = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr

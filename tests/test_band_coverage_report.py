"""scripts/band_coverage_report.py：覆盖率 / k 倍数 / interval score 手算对照与只读契约。"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from core.valuation import evaluation
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS, _DISPLAY_POLICY_VERSION
from scripts import band_coverage_report as bcr

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/band_coverage_report.py"


def _write_cache(data_dir, entries):
    root = data_dir / "quant_cache"
    (root / "entries").mkdir(parents=True)
    (root / "_manifest.json").write_text(json.dumps({"layout": 6, "entry_schema": "5.1", "tombstones": {}}))
    for code, entry in entries.items():
        (root / "entries" / f"{code}.json").write_text(json.dumps({"version": 1, "entry": entry}))


def _write_names(data_dir, names):
    path = data_dir / "users" / "u1" / "funds.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"_schema_version": "1.0", "funds": [
        {"code": code, "name": name, "shares": "1", "cost": "1"} for code, name in names.items()]},
        ensure_ascii=False), encoding="utf-8")


def _recorded_row(day, estimate, official, band, source="error_history_resid", n=8):
    return {"date": f"2026-09-{day:02d}", "est_raw": estimate, "official": official,
            "diff": round(estimate - official, 4), "source": "拟合(海外)", "est_display": estimate,
            "diff_display": round(estimate - official, 4), "display_status": "recorded",
            "display_policy_version": _DISPLAY_POLICY_VERSION, "display_band": band,
            "display_band_low": round(estimate - band, 4), "display_band_high": round(estimate + band, 4),
            "display_band_source": source, "display_band_n": n}


def _snapshot(path):
    return sorted((str(p.relative_to(path)), p.read_bytes() if p.is_file() else None) for p in path.rglob("*"))


def test_recorded_mode_matches_hand_computation(tmp_path):
    rows = [
        _recorded_row(1, 1.0, 1.2, 0.5),             # 覆盖，ratio 0.4
        _recorded_row(2, 0.0, 0.8, 0.5),             # 越上界 0.3，ratio 1.6
        _recorded_row(3, 0.5, 0.5, 0.25, "fit_mae_cold_start", 0),  # 覆盖，ratio 0
        _recorded_row(4, -1.0, -1.2, 0.4),           # 覆盖，ratio 0.5
    ]
    legacy = {k: v for k, v in _recorded_row(5, 0.1, 0.1, 0.1).items() if not k.startswith("display_band")}
    _write_cache(tmp_path, {"Q1": {"strategy": {"anchor": "usNDX", "algo_id": "INDEX"},
                                   "error_history": rows + [legacy]}})
    before = _snapshot(tmp_path)
    report = bcr.build_report(bcr.read_cache_at(tmp_path / "quant_cache"), bcr.fund_names(tmp_path))
    assert _snapshot(tmp_path) == before
    overall = report["overall"]
    assert overall["n"] == 4 and overall["coverage"] == 0.75
    # ratios 排序 [0, 0.4, 0.5, 1.6]：k68 取第 ceil(0.6827*4)=3 个、k80 取第 ceil(3.2)=4 个
    assert overall["k68"] == 0.5 and overall["k80"] == 1.6
    widths = [1.0, 1.0, 0.5, 0.8]
    expected_02 = (sum(widths) + (2 / 0.2) * 0.3) / 4
    expected_1s = (sum(widths) + (2 / 0.3173) * 0.3) / 4
    assert overall["interval_score_alpha_0.2"] == pytest.approx(expected_02, abs=1e-4)
    assert overall["interval_score_alpha_0.3173"] == pytest.approx(expected_1s, abs=1e-4)
    assert report["by_bucket"]["qdii"]["n"] == 4 and report["by_bucket"]["domestic"] == {"n": 0}
    assert report["by_band_source"]["fit_mae_cold_start"]["n"] == 1
    assert report["excluded"] == {"no_recorded_band": 1}


def _history_rows(count, *, source="拟合", start=1, version=True):
    rows = []
    for i in range(count):
        diff = round(((i * 7) % 5 - 2) / 10, 4)
        display = round(0.3 + diff, 4)
        row = {"date": f"2026-08-{start + i:02d}" if start + i <= 31 else f"2026-09-{start + i - 31:02d}",
               "est_raw": display, "official": 0.3, "diff": diff, "source": source,
               "est_display": display, "diff_display": diff, "display_status": "recorded",
               "display_policy_version": _DISPLAY_POLICY_VERSION}
        if version and source == "拟合":
            row["candidate_versions"] = {"fit": _CANDIDATE_FORMULA_VERSIONS["fit"]}
        rows.append(row)
    return rows


def test_reconstruct_excludes_mean_flags_truncation_and_uses_robust_for_fof(tmp_path):
    full = _history_rows(30)
    full[10]["source"] = "均值"
    young = _history_rows(8)
    fof = _history_rows(12)
    _write_cache(tmp_path, {"D1": {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}, "error_history": full},
                            "D2": {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}, "error_history": young},
                            "F1": {"strategy": {"anchor": "sh000300", "algo_id": "FOF"}, "error_history": fof}})
    _write_names(tmp_path, {"F1": "某某稳健养老FOF"})
    cache = bcr.read_cache_at(tmp_path / "quant_cache")
    report = bcr.build_report(cache, bcr.fund_names(tmp_path), reconstruct=True)
    assert report["mode"] == "reconstruct"
    excluded = report["excluded"]
    assert excluded["mean_or_official_source"] == 1
    assert excluded["window_truncated"] == 5, "30 条窗口已满：头部 5 行前序不足属截断"
    assert excluded["cold_start_not_reconstructable"] == 5 + 5, "窗口未满：真冷启动不可重建"
    assert report["by_bucket"]["fof"]["n"] == 7
    assert "formula_version_boundary" not in excluded
    assert set(report["by_band_source"]) == {"error_history_resid", "error_history_resid_robust"}
    # 手算一条：D1 第 6 行（索引 5）的区间 = 前 5 行 compute_estimate_band（修正量 0）
    band, _src, _n = evaluation.compute_estimate_band(full[:5], None, applied_correction=0.0)
    sample = bcr.reconstructed_samples(cache["D1"], False, {})[0]
    assert sample["high"] - sample["center"] == pytest.approx(band)


def test_reconstruct_skips_convertible_mix_canary_rows(tmp_path):
    """v1.12.43:三指数展示日的区间走它自己的展示残差,不能按回退口径用 raw 混合表重建。"""
    rows = _history_rows(12)
    for row in rows[6:9]:
        row["display_source"] = "拟合·三指数"
    _write_cache(tmp_path, {"C1": {"strategy": {"anchor": "sh000832", "algo_id": "INDEX"}, "error_history": rows}})
    excluded = {}
    samples = bcr.reconstructed_samples(bcr.read_cache_at(tmp_path / "quant_cache")["C1"], False, excluded)
    assert excluded["non_fallback_band_path"] == 3
    assert len(samples) == 12 - 3 - 5, "其余行照常重建(前 5 行冷启动不可重建)"


def test_cli_read_only_and_fails_closed(tmp_path):
    _write_cache(tmp_path, {"Q1": {"strategy": {"anchor": "usNDX"},
                                   "error_history": [_recorded_row(1, 1.0, 1.2, 0.5)]}})
    before = _snapshot(tmp_path)
    for extra in ([], ["--reconstruct"]):
        result = subprocess.run([sys.executable, str(SCRIPT), "--data-dir", str(tmp_path), *extra],
                                capture_output=True, text=True, check=False, cwd=ROOT)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["read_only"] is True
    assert _snapshot(tmp_path) == before
    missing = subprocess.run([sys.executable, str(SCRIPT), "--data-dir", str(tmp_path / "nope")],
                             capture_output=True, text=True, check=False, cwd=ROOT)
    assert missing.returncode == 2 and not missing.stdout and not (tmp_path / "nope").exists()


def test_import_does_not_load_runtime_config():
    probe = ("import importlib.util,sys;"
             f"s=importlib.util.spec_from_file_location('band_probe',{str(SCRIPT)!r});"
             "m=importlib.util.module_from_spec(s);s.loader.exec_module(m);"
             "raise SystemExit(1 if 'core.config' in sys.modules else 0)")
    result = subprocess.run([sys.executable, "-c", probe], cwd=ROOT, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_reconstruct_flags_formula_version_boundary(tmp_path):
    """候选公式 bump 前的行运行时已不进 band 前序：前序只剩不足 5 条当前公式行时单列原因。"""
    rows = _history_rows(12)
    for row in rows[:6]:
        row.pop("candidate_versions")  # 旧公式（无版本 = grandfather 版本）行
    _write_cache(tmp_path, {"D1": {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}, "error_history": rows}})
    report = bcr.build_report(bcr.read_cache_at(tmp_path / "quant_cache"), {}, reconstruct=True)
    # 行 0-4：前序不足 5 且窗口未满 → 冷启动；行 5-10：前序当前公式行 <5 但总数 ≥5 → 公式边界
    assert report["excluded"] == {"cold_start_not_reconstructable": 5, "formula_version_boundary": 6}
    assert report["overall"]["n"] == 1


def test_taken_over_rows_count_as_displayed_and_are_never_reconstructed(tmp_path):
    """v1.15.2:被记账台候选接管展示的行(身份、标签、来源证据成组)算进展示区间的覆盖;不成组的不算;都不按回退口径重建。"""
    from core.valuation import champion_model
    model = {"candidate": "lab_combo_core", "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
             "generation": 3, "segment": 1}
    identity = champion_model.display_identity(_DISPLAY_POLICY_VERSION, model)
    taken = {**_recorded_row(6, 0.4, 0.5, 0.3, "champion_resid"), "display_source": "记账台·组合",
             "display_policy_version": identity, "display_model": model, "display_taken_over": True}
    broken = {**taken, "date": "2026-09-07", "display_model": None, "display_policy_version": "invalid"}
    rows = [_recorded_row(1, 1.0, 1.2, 0.5), taken, broken]
    _write_cache(tmp_path, {"Q1": {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}, "error_history": rows}})
    cache = bcr.read_cache_at(tmp_path / "quant_cache")
    excluded = {}
    samples = bcr.recorded_samples(cache["Q1"], excluded)
    assert sorted(sample["source"] for sample in samples) == ["champion_resid", "error_history_resid"]
    report = bcr.build_report(cache, bcr.fund_names(tmp_path))
    assert report["overall"]["n"] == 2 and report["by_band_source"]["champion_resid"]["n"] == 1
    history = _history_rows(12)
    for row in history[6:9]:
        row.update(display_source="记账台·组合", display_policy_version=identity, display_model=dict(model))
    history[9]["display_taken_over"] = True                 # 只剩配对时的标记:身份不成组,不算当前展示,也不重建
    other = tmp_path / "other"
    other.mkdir()
    _write_cache(other, {"C1": {"strategy": {"anchor": "sh000300", "algo_id": "INDEX"}, "error_history": history}})
    excluded = {}
    rebuilt = bcr.reconstructed_samples(bcr.read_cache_at(other / "quant_cache")["C1"], False, excluded)
    assert excluded["non_fallback_band_path"] == 3 and len(rebuilt) == 12 - 4 - 5


def test_taken_over_rows_from_an_older_global_policy_do_not_count(tmp_path):
    """Review 第二轮 P2-6:候选身份里的全局版本也要是当前的;以后升全局展示策略时旧样本不混进来。"""
    from core.valuation import champion_model
    model = {"candidate": "lab_combo_core", "lab": "cn", "formula_version": "lab_combo_core_w120_l30_v1",
             "generation": 3, "segment": 1}
    old = champion_model.display_identity("display_policy_v1", model)
    row = {**_recorded_row(6, 0.4, 0.5, 0.3, "champion_resid"), "display_source": "记账台·组合",
           "display_policy_version": old, "display_model": model, "display_taken_over": True}
    assert champion_model.takeover_group_ok(row) and not champion_model.current_takeover(row, _DISPLAY_POLICY_VERSION)
    assert bcr._current_display_row(row) is None
    current = {**row, "display_policy_version": champion_model.display_identity(_DISPLAY_POLICY_VERSION, model)}
    assert bcr._current_display_row(current) is not None

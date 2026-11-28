"""A+B 联合回归(方案 §4 末):改名后的真 us 锚基金,一次批量披露里既有常规单场日、又有国庆多场目标。

期望:补配段按净值日升序把两日都交给 `_record_error_history`;常规日 9-30 进四表,多场目标
10-08 只留 multi_session_diag(B 批让改名后的真 us 锚仍受隔夜学习闸保护),两槽都被清掉、
第二轮不重建;已知官净日不再开槽。
"""
import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation.official_window import OFFICIAL_WINDOW_KEY
from tests.test_overnight_identity import RENAMED, _run_named
from tests.test_overseas_learning_gate import CODE, _cache

pytestmark = pytest.mark.usefixtures("overseas_calendar_coverage_2026")


def _slot(target, rate):
    return {"rate": rate, "nav_date": target, "source": "拟合(海外)", "key_shifted": True,
            "candidates": {"fit": rate}, "candidate_versions": {"fit": "fit_fx_nav_v3"}}


def test_renamed_real_us_anchor_batch_disclosure_with_multi_session_target():
    eng = LiveMonitorEngine()
    cache = _cache("2026-09-29")
    entry = cache[CODE]
    entry["pending_estimates"] = {"20260930": _slot("20260930", 0.4), "20261008": _slot("20261008", 1.2)}
    # 10-09 晚:基金公司一次披露 9-30 与 10-08 两日官净(窗口同源整理)
    entry["actual"] = {
        "rate": 2.9, "nav": 1.5435, "base_nav": 1.5, "date": "2026-10-08",
        "base_date": "2026-09-30", "prev_rate": 0.5,
        OFFICIAL_WINDOW_KEY: {"20260929": 0.1, "20260930": 0.5, "20261008": 2.9},
    }
    _run_named(eng, cache, RENAMED, session="20261008", change_pct=0.3, bjt="2026-10-09 21:00")

    hist = [h["date"] for h in entry.get("error_history", [])]
    assert hist == ["2026-09-30"]
    assert abs(entry["error_history"][0]["diff"] - (0.4 - 0.5)) < 1e-9
    assert [r["date"] for r in entry["candidate_errors"]["fit"]] == ["2026-09-30"]
    assert [d["date"] for d in entry["multi_session_diag"]] == ["2026-10-08"]
    assert entry["multi_session_diag"][0]["block"] == "multi_session_target"
    # 官净落账这一轮 act.date == max_price_date 走官方路径(既有行为),不开新槽
    assert (entry.get("pending_estimates") or {}) == {}

    # 第二轮(NAV 缓存命中,同一 actual):不重复配对、不重建已清槽
    _run_named(eng, cache, RENAMED, session="20261008", change_pct=0.3, bjt="2026-10-09 21:05")
    assert [h["date"] for h in entry["error_history"]] == ["2026-09-30"]
    assert len(entry["multi_session_diag"]) == 1
    assert (entry.get("pending_estimates") or {}) == {}

    # 次日凌晨盘后(10-09 美股场收盘;016452 是 us_same_day 映射 → 目标 10-09 周五):
    # 只开新的事前目标槽;已知官净日 9-29 / 9-30 / 10-08 不开
    _run_named(eng, cache, RENAMED, session="20261009", change_pct=0.8, bjt="2026-10-10 05:02")
    slots = entry.get("pending_estimates") or {}
    assert set(slots) == {"20261009"}
    assert "20261009" in slots["20261009"]["sessions"]
    assert [h["date"] for h in entry["error_history"]] == ["2026-09-30"]

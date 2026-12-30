"""海外分场累计 —— 学习链隔离(docs/LOGIC.md §十.11)。

多场(中国长假)或场次未知的目标净值日,槽里的单场 rate 与多场官方不可比:
① evaluation.record_error_history 单一入口整槽不进 error_history / candidate_errors /
   shadow_errors / model_shadow_errors,只留 multi_session_diag,并按现有机制清槽;
② 引擎级:官净落账走 _record_error_history 三分支时同样被拦;单场常规日样本原样进表;
③ 0B 证据账本观测:多场目标 eligible=False + gate reason(保留诊断,不作训练样本);
④ 判据是「应有场次」(NYSE 日历 + 映射),不是缓存里恰好剩几条。
"""
import time
from datetime import datetime
from unittest.mock import patch

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import evaluation
from tests.valuation_fixtures import fx_at_session

pytestmark = pytest.mark.usefixtures("overseas_calendar_coverage_2026")

FX = {"USDCNH": {"ts": time.time(), "change_pct": 0.2}}
CODE = "016452"
NAME = "南方纳斯达克100指数发起(QDII)A"


def _slot(rate=1.2, target="20261008", source="拟合(海外)"):
    return {
        "rate": rate, "nav_date": target, "source": source, "key_shifted": True,
        "candidates": {"fit": rate}, "candidate_versions": {"fit": "fit_fx_nav_v3"},
        "shadow": {"usNDX": rate + 0.1},
        "model_shadow": {"holding_top10": {"rate": rate - 0.1, "formula_version": "x"}},
        "sessions_version": 1, "sessions": {
            "20261007": {"session_date": "20261007", "target_nav_date": target, "raw_rate": rate,
                         "raw_source": source, "raw_method": "fit", "phase": "closed",
                         "updated_at": "2026-10-08 05:02", "compoundable": True},
        },
    }


class TestEvaluationEntry:
    def test_learning_block_writes_no_table_and_pops_slot(self):
        entry = {"pending_estimates": {"20261008": _slot()},
                 "error_history": [{"date": "2026-09-29", "diff": 0.1, "est_raw": 1.0,
                                    "official": 0.9, "source": "拟合(海外)"}]}
        paired = evaluation.record_error_history(
            entry, "20261008", 3.5, "拟合(海外)", learning_block="multi_session_target",
        )
        assert paired is False
        assert len(entry["error_history"]) == 1                     # 一条都没加
        assert "candidate_errors" not in entry
        assert "shadow_errors" not in entry
        assert "model_shadow_errors" not in entry
        assert "pending_estimates" not in entry                     # 槽按现有机制清掉
        diag = entry["multi_session_diag"]
        assert diag == [{"date": "2026-10-08", "official": 3.5, "slot_rate": 1.2,
                         "source": "拟合(海外)", "sessions_recorded": 1,
                         "block": "multi_session_target"}]

    def test_diag_is_bounded(self):
        entry = {"pending_estimates": {f"2026100{i}": _slot(target=f"2026100{i}") for i in range(1, 8)}}
        for i in range(1, 8):
            evaluation.record_error_history(entry, f"2026100{i}", 1.0, "", learning_block="x")
        entry["multi_session_diag"] = entry["multi_session_diag"] * 4
        entry["pending_estimates"] = {"20261008": _slot()}
        evaluation.record_error_history(entry, "20261008", 1.0, "", learning_block="x")
        assert len(entry["multi_session_diag"]) == evaluation._MULTI_SESSION_DIAG_MAX

    def test_no_block_keeps_single_session_pairing(self):
        entry = {"pending_estimates": {"20260911": _slot(target="20260911")}}
        assert evaluation.record_error_history(entry, "20260911", 1.0, "拟合(海外)") is True
        assert entry["error_history"][-1]["date"] == "2026-09-11"
        assert entry["candidate_errors"]["fit"][-1]["date"] == "2026-09-11"
        assert "multi_session_diag" not in entry

    def test_block_with_unmatched_slot_is_noop(self):
        entry = {"pending_estimates": {"20260911": _slot(target="20260911")}}
        assert evaluation.record_error_history(entry, "20260912", 1.0, "", learning_block="x") is False
        assert "20260911" in entry["pending_estimates"] and "multi_session_diag" not in entry


class TestGateReasons:
    def test_reasons(self):
        gate = LiveMonitorEngine._multi_session_gate_reasons
        assert gate(CODE, NAME, "20261008") == ("multi_session_target",)
        assert gate(CODE, NAME, "20260911") == ()
        # 2027 中国日历当前未知:两种映射及代理锚隔夜基金均拦,非隔夜基金不受影响。
        assert gate(CODE, NAME, "20270104") == ("session_calendar_unknown",)
        assert gate("999229", NAME, "20270104") == ("session_calendar_unknown",)
        assert gate("017730", "嘉实全球产业升级股票发起式(QDII)", "20270104") == ("session_calendar_unknown",)
        assert gate("510300", "华泰柏瑞沪深300ETF联接A", "20270104") == ()
        # 中国日历未覆盖时无法证实候选集合,学习保持 unknown
        assert gate(CODE, NAME, "20280104") == ("session_calendar_unknown",)
        assert gate(CODE, NAME, "20280118") == ("session_calendar_unknown",)          # 周二,same_day 单候选
        assert gate("999229", NAME, "20280118") == ("session_calendar_unknown",)       # next_day:← 周一单候选
        # 中国长假也不能按仅跳周末的降级映射学习
        assert gate(CODE, NAME, "20281009") == ("session_calendar_unknown",)
        # A 股 / 白天市场基金不判
        assert gate("510300", "华泰柏瑞沪深300ETF联接A", "20261008") == ()
        # 代理锚海外基金同样按映射判(应有场次是基金净值日的属性,与锚无关)
        assert gate("017730", "嘉实全球产业升级股票发起式(QDII)", "20261008") == ("multi_session_target",)


def _cache(act_date, anchor="usIXIC"):
    return {CODE: {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "纳指跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": act_date},
        "deviation": {"fit_mae": 0.2},
    }}


def _run(eng, cache, *, session, change_pct, bjt, traded_today=True):
    prices = {"usIXIC": {"date": session, "change_pct": change_pct, "time": "1600", "volume": 1}}
    with fx_at_session(FX, session) as fx, \
         patch("core.engine.monitor._now_bjt", return_value=datetime.strptime(bjt, "%Y-%m-%d %H:%M")), \
         patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=traded_today):
        return eng.estimate_one(CODE, NAME, cache, prices=prices, bond_avg={},
                                max_price_date=session, is_overseas_keys=set(),
                                has_position=True, fx_rates=fx)


class TestEngineLevel:
    def test_holiday_target_official_arrival_is_not_learned(self):
        eng = LiveMonitorEngine()
        cache = _cache("2026-09-30")
        for session, rate, bjt in (("20261001", 1.0, "2026-10-02 05:02"),
                                   ("20261002", -0.5, "2026-10-03 05:02"),
                                   ("20261008", 0.3, "2026-10-09 05:02")):
            _run(eng, cache, session=session, change_pct=rate, bjt=bjt)
        entry = cache[CODE]
        assert "20261008" in entry["pending_estimates"]
        assert len(entry["pending_estimates"]["20261008"]["sessions"]) == 3
        assert not entry.get("error_history")
        # 10-08 官净落账(六场累计 +2.9%)
        entry["actual"] = {"rate": 2.9, "nav": 1.5435, "base_nav": 1.5, "date": "2026-10-08"}
        _run(eng, cache, session="20261008", change_pct=0.3, bjt="2026-10-09 21:00")
        assert "20261008" not in (entry.get("pending_estimates") or {})
        assert not entry.get("error_history"), "多场目标不得进 error_history"
        assert not (entry.get("candidate_errors") or {}).get("fit")
        assert entry["multi_session_diag"][-1]["date"] == "2026-10-08"
        assert entry["multi_session_diag"][-1]["block"] == "multi_session_target"
        assert entry["multi_session_diag"][-1]["sessions_recorded"] == 3

    def test_regular_day_still_learns(self):
        eng = LiveMonitorEngine()
        cache = _cache("2026-09-10")
        _run(eng, cache, session="20260911", change_pct=1.0, bjt="2026-09-12 05:02")
        entry = cache[CODE]
        entry["actual"] = {"rate": 1.1, "nav": 1.5165, "base_nav": 1.5, "date": "2026-09-11"}
        _run(eng, cache, session="20260911", change_pct=1.0, bjt="2026-09-14 21:00")
        assert entry["error_history"][-1]["date"] == "2026-09-11"
        assert entry["candidate_errors"]["fit"][-1]["date"] == "2026-09-11"
        assert "multi_session_diag" not in entry


class TestEvidenceLedgerGate:
    def _collect(self, target):
        eng = LiveMonitorEngine()
        eng._cycle_replay_observations = []
        eng._cycle_known_official_dates = {}
        day = "20261007" if target == "20261008" else target
        with fx_at_session({"USDCNH": {"change_pct": 0.1}}, day) as fx:
            eng._collect_replay_observations(
                code=CODE, entry={}, strat={"anchor": "usIXIC"}, name=NAME, market_group="海外",
                target_date=target, candidate_rates={"fit": 0.5},
                shadow_rates={"usNDX": 0.4}, model_shadow_snap={}, selected_method="fit",
                holding_candidate_rate=None,
                prices={"usNDX": {"date": day}, "usIXIC": {"date": day}},
                fx_rates=fx,
            )
        return {row["candidate"]: row for _code, row in eng._cycle_replay_observations}

    def test_multi_session_target_is_ineligible_with_reason(self):
        rows = self._collect("20261008")
        assert rows["fit"]["eligible"] is False
        assert "multi_session_target" in rows["fit"]["gate_reasons"]
        assert rows["fit"]["estimate"] == 0.5                       # 诊断保留
        assert rows["shadow:usNDX"]["eligible"] is False
        assert "multi_session_target" in rows["shadow:usNDX"]["gate_reasons"]

    def test_single_session_target_unchanged(self):
        rows = self._collect("20261009")
        assert rows["fit"]["eligible"] is True
        assert "multi_session_target" not in rows["fit"].get("gate_reasons", [])

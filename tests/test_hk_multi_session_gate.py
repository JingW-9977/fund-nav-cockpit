"""港股真外盘锚 A 股连休多场学习闸(v1.12.6)。

hkHSI / hkHSTECH 等真外盘锚的待配槽只装最新一场港股单日涨幅,而 A 股连休后首个净值日的
官净含休市期间全部港股场次(prod 2026-09-28 漏 09-25 场;10-08 含五场)。判据:目标净值日
与上一个 A 股交易日之间夹着 A 股休市的工作日即拦截学习,展示只压 low 并说明、数值不改。
CN 上市港股 ETF 代理锚与普通 A 股基金不受影响。
"""
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest

from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine
from core.trading_calendar import is_trading_day
from core.valuation import overseas_sessions, regions, session_schedule
from tests.valuation_fixtures import fx_at_session

pytestmark = pytest.mark.usefixtures("overseas_calendar_coverage_2026")

CODE = "000071"
NAME = "华夏恒生ETF联接(QDII)A"
FX = {"HKDCNH": {"ts": time.time(), "change_pct": -0.01}}


class TestHkGate:
    @pytest.mark.parametrize("target", ["20260928", "20261008", "2026-10-08"])
    def test_first_nav_day_after_a_share_weekday_holiday_is_multi_session(self, target):
        assert overseas_sessions.hk_multi_session_gate(target) == "multi_session_target"

    @pytest.mark.parametrize("target", [
        "20260929",   # 普通相邻交易日
        "20260930",
        "20261009",   # 节后第二个交易日
        "20261012",   # 只隔周末(10-10 周六调休不是交易日)
    ])
    def test_regular_targets_learn(self, target):
        assert overseas_sessions.hk_multi_session_gate(target) is None

    def test_uncovered_china_calendar_is_unknown(self):
        assert overseas_sessions.hk_multi_session_gate("20270104") == "session_calendar_unknown"
        assert overseas_sessions.hk_multi_session_gate("20270105") == "session_calendar_unknown"

    @pytest.mark.parametrize("target", ["", None, "bad", "20261340"])
    def test_invalid_target_is_not_gated(self, target):
        assert overseas_sessions.hk_multi_session_gate(target) is None

    def test_real_hk_anchor_predicate(self):
        for anchor in ("hkHSI", "hkHSTECH", "hkHSCEI", "hkHSF"):
            assert regions.is_real_hk_anchor(anchor) is True
        for anchor in ("hkFAKE", "sh513180", "usIXIC", "sh000300", "", None, 1):
            assert regions.is_real_hk_anchor(anchor) is False


class TestGateReasons:
    def test_real_hk_anchor_blocks_multi_session_targets(self):
        gate = LiveMonitorEngine._multi_session_gate_reasons
        assert gate(CODE, NAME, "20261008", anchor="hkHSI") == ("multi_session_target",)
        assert gate(CODE, NAME, "20260928", anchor="hkHSI") == ("multi_session_target",)
        assert gate("012349", "天弘恒生科技ETF联接(QDII)A", "20261008",
                    anchor="hkHSTECH") == ("multi_session_target",)
        assert gate(CODE, NAME, "20260930", anchor="hkHSI") == ()
        assert gate(CODE, NAME, "20270104", anchor="hkHSI") == ("session_calendar_unknown",)

    def test_proxy_and_domestic_anchors_unchanged(self):
        gate = LiveMonitorEngine._multi_session_gate_reasons
        # CN 上市港股 ETF 代理锚节后首日涨幅已含休市期间累计,照常学习。
        assert gate("999801", "测试恒生科技ETF联接(QDII)", "20261008", anchor="sh513180") == ()
        assert gate("510300", "华泰柏瑞沪深300ETF联接A", "20261008", anchor="sh000300") == ()
        # 无锚(strategy 缺失)时不凭名称猜港股真外盘。
        assert gate(CODE, NAME, "20261008", anchor=None) == ()


def _cache(act_date, anchor="hkHSI"):
    return {CODE: {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "港股跟踪"},
        "actual": {"rate": 0.0, "nav": 1.45, "base_nav": 1.45, "date": act_date},
        "deviation": {"fit_mae": 0.2},
    }}


def _run(eng, cache, *, session, change_pct, bjt, anchor="hkHSI"):
    prices = {anchor: {"date": session, "change_pct": change_pct, "time": "1610", "volume": 1}}
    with fx_at_session(FX, session) as fx, \
         patch("core.engine.monitor._now_bjt", return_value=datetime.strptime(bjt, "%Y-%m-%d %H:%M")), \
         patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True):
        return eng.estimate_one(CODE, NAME, cache, prices=prices, bond_avg={},
                                max_price_date=session, is_overseas_keys=set(),
                                has_position=False, fx_rates=fx)


class TestDisplayNote:
    note = staticmethod(LiveMonitorEngine._hk_multi_session_note)

    def test_multi_session_target_gets_note(self):
        assert self.note("hkHSI", "20261008") == monitor_mod._HK_MULTI_SESSION_REASON

    @pytest.mark.parametrize("args", [
        ("hkHSI", "20261009"),      # 常规目标日
        ("hkHSI", "20270104"),      # 日历未知不冒充多场
        ("sh513180", "20261008"),   # 代理锚
        (None, "20261008"),
    ])
    def test_other_cases_get_no_note(self, args):
        assert self.note(*args) is None


class TestEngineLevel:
    def test_holiday_target_shows_low_and_is_not_learned(self):
        eng = LiveMonitorEngine()
        cache = _cache("2026-09-30")
        vr = _run(eng, cache, session="20261008", change_pct=0.8, bjt="2026-10-08 16:20")
        entry = cache[CODE]
        assert "20261008" in entry["pending_estimates"]
        assert vr.effective_date == "20261008"
        assert vr.confidence == "low"
        assert vr.confidence_reason == monitor_mod._HK_MULTI_SESSION_REASON
        slot_rate = entry["pending_estimates"]["20261008"]["rate"]
        # 10-08 官净落账:含 10-02～10-08 五场累计,与单场槽不可比。
        entry["actual"] = {"rate": -1.2, "nav": 1.4326, "base_nav": 1.45, "date": "2026-10-08"}
        _run(eng, cache, session="20261008", change_pct=0.8, bjt="2026-10-08 21:00")
        assert "20261008" not in (entry.get("pending_estimates") or {})
        assert not entry.get("error_history"), "多场目标不得进 error_history"
        assert not (entry.get("candidate_errors") or {}).get("fit")
        diag = entry["multi_session_diag"][-1]
        assert diag["date"] == "2026-10-08"
        assert diag["block"] == "multi_session_target"
        assert diag["official"] == -1.2
        assert diag["slot_rate"] == slot_rate

    def test_holiday_session_shifts_to_target_and_carries_note(self):
        """A 股休市当天的港股场(10-05)落键到节后首个净值日,当天即带说明。"""
        eng = LiveMonitorEngine()
        cache = _cache("2026-09-30")
        vr = _run(eng, cache, session="20261005", change_pct=0.28, bjt="2026-10-05 16:20")
        assert vr.effective_date == "20261008"
        assert set(cache[CODE]["pending_estimates"]) == {"20261008"}
        assert vr.confidence == "low"
        assert vr.confidence_reason == monitor_mod._HK_MULTI_SESSION_REASON

    def test_regular_day_still_learns_without_hk_reason(self):
        eng = LiveMonitorEngine()
        cache = _cache("2026-09-29")
        vr = _run(eng, cache, session="20260930", change_pct=0.3, bjt="2026-09-30 16:20")
        assert vr.confidence_reason != monitor_mod._HK_MULTI_SESSION_REASON
        entry = cache[CODE]
        entry["actual"] = {"rate": 0.28, "nav": 1.4541, "base_nav": 1.45, "date": "2026-09-30"}
        _run(eng, cache, session="20260930", change_pct=0.3, bjt="2026-09-30 21:00")
        assert entry["error_history"][-1]["date"] == "2026-09-30"
        assert entry["candidate_errors"]["fit"][-1]["date"] == "2026-09-30"
        assert "multi_session_diag" not in entry


class TestEvidenceLedgerGate:
    def _collect(self, target, anchor="hkHSI"):
        eng = LiveMonitorEngine()
        eng._cycle_replay_observations = []
        eng._cycle_known_official_dates = {}
        eng._collect_replay_observations(
            code=CODE, entry={}, strat={"anchor": anchor}, name=NAME, market_group="海外",
            target_date=target, candidate_rates={"fit": 0.5},
            shadow_rates={}, model_shadow_snap={}, selected_method="fit",
            holding_candidate_rate=None,
            prices={anchor: {"date": target}},
            fx_rates={"HKDCNH": {"change_pct": -0.01}},
        )
        return {row["candidate"]: row for _code, row in eng._cycle_replay_observations}

    def test_multi_session_target_is_ineligible_with_reason(self):
        rows = self._collect("20261008")
        assert rows["fit"]["eligible"] is False
        assert "multi_session_target" in rows["fit"]["gate_reasons"]
        assert rows["fit"]["estimate"] == 0.5

    def test_single_session_target_unchanged(self):
        rows = self._collect("20261009")
        assert rows["fit"]["eligible"] is True
        assert "multi_session_target" not in rows["fit"].get("gate_reasons", [])


# 2026 年全部 A 股交易日上现行 hk_multi_session_gate 的非 None 输出(共 242 个交易日,其余全为 None)。
# 现行判据有意不读港股全日休市表;本表冻结现行决策,补表 / 审计函数都不得改变它。
GATE_2026_GOLDEN = {
    "20260105": "multi_session_target",
    "20260224": "multi_session_target",
    "20260407": "multi_session_target",
    "20260506": "multi_session_target",
    "20260622": "multi_session_target",
    "20260928": "multi_session_target",
    "20261008": "multi_session_target",
}
# 现行闸与港股精确场次结论不同的 7 个 A 股交易日:(现行闸, 精确 verdict)。
AUDIT_2026_DIFFS = {
    "20260403": (None, "zero_session_target"),
    "20260407": ("multi_session_target", "zero_session_target"),
    "20260525": (None, "zero_session_target"),
    "20260622": ("multi_session_target", "single"),
    "20260701": (None, "zero_session_target"),
    "20261019": (None, "zero_session_target"),
    "20261225": (None, "zero_session_target"),
}


def _cn_trading_days_2026():
    day = date(2026, 1, 1)
    while day <= date(2026, 12, 31):
        if is_trading_day(day):
            yield day.strftime("%Y%m%d")
        day += timedelta(days=1)


class TestHkSessionAudit:
    @pytest.mark.parametrize("target,verdict,sessions,gate", [
        ("20261008", "multi_session_target",
         ["20261002", "20261005", "20261006", "20261007", "20261008"], "multi_session_target"),
        ("20260928", "multi_session_target", ["20260925", "20260928"], "multi_session_target"),
        ("20260622", "single", ["20260622"], "multi_session_target"),       # 06-19 两地同休
        ("20260407", "zero_session_target", [], "multi_session_target"),   # 港股 04-06/04-07 休
        ("20261019", "zero_session_target", [], None),                     # 港股休、A 股开
        ("20261009", "single", ["20261009"], None),
    ])
    def test_golden_targets(self, target, verdict, sessions, gate):
        audit = overseas_sessions.hk_session_audit(target)
        assert audit["verdict"] == verdict
        assert audit["hk_sessions"] == sessions
        assert audit["current_gate"] == gate

    def test_uncovered_china_calendar_is_unknown(self):
        audit = overseas_sessions.hk_session_audit("20270104")
        assert audit["verdict"] == "session_calendar_unknown"
        assert audit["current_gate"] == "session_calendar_unknown"
        assert audit["prev_cn_trading_day"] is None

    def test_uncovered_hk_table_is_unknown(self, monkeypatch):
        monkeypatch.setattr(session_schedule, "_HK_FULL_CLOSE", {
            year: days for year, days in session_schedule._HK_FULL_CLOSE.items() if year != 2026
        })
        audit = overseas_sessions.hk_session_audit("20261008")
        assert audit["verdict"] == "hk_calendar_unknown"
        assert audit["current_gate"] == "multi_session_target"

    @pytest.mark.parametrize("target", ["", None, "bad", "20261340"])
    def test_invalid_target_returns_none(self, target):
        assert overseas_sessions.hk_session_audit(target) is None

    def test_current_gate_unchanged_for_every_2026_trading_day(self):
        days = list(_cn_trading_days_2026())
        assert len(days) == 242
        for ymd in days:
            assert overseas_sessions.hk_multi_session_gate(ymd) == GATE_2026_GOLDEN.get(ymd), ymd

    def test_audit_never_looser_than_current_gate_and_diffs_are_known(self):
        diffs = {}
        for ymd in _cn_trading_days_2026():
            audit = overseas_sessions.hk_session_audit(ymd)
            gate = overseas_sessions.hk_multi_session_gate(ymd)
            assert audit["current_gate"] == gate
            if audit["verdict"] == "multi_session_target":
                assert gate == "multi_session_target", ymd  # 精确多场日现行闸必已拦
            exact_multi = audit["verdict"] == "multi_session_target"
            if exact_multi != (gate == "multi_session_target") or audit["verdict"] == "zero_session_target":
                diffs[ymd] = (gate, audit["verdict"])
        assert diffs == AUDIT_2026_DIFFS

    def test_audit_is_not_wired_into_runtime(self):
        root = Path(__file__).resolve().parents[1]
        users = sorted(
            str(path.relative_to(root))
            for base in ("core", "web")
            for path in (root / base).rglob("*.py")
            if "hk_session_audit" in path.read_text(encoding="utf-8")
        )
        assert users == ["core/valuation/overseas_sessions.py"]

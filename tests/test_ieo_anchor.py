"""004243 同指数 ETF 代理锚 usIEO 的报价、汇率、场次与学习入口回归(v1.12.19)。

与 007844 / usXOP 同一形态,但只经受限计划 `oil-ep-004243` 登记手动锚:不加冷启动关键字规则,
普通部署不会把 004243 从空锚未核实态抢先迁走。
"""
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core import anchor_catalog
from core.config import IDX_TO_QT, INDICES_GLOBAL, is_valid_anchor
from core.data import _parse_price_line
from core.engine.monitor import LiveMonitorEngine
from core.valuation import candidates, overnight_identity, regions
from core.valuation.constants import _ANCHOR_CURRENCY
from tests.valuation_fixtures import fx_at_session


NAME = "广发道琼斯石油指数人民币C"
CODE = "004243"
SESSION = "20260911"
STRATEGY = {
    "algo_id": "INDEX", "anchor": "usIEO",
    "desc": "道琼斯石油开发与生产ETF代理", "anchor_source": "manual",
}


def _quote(day=SESSION, time="1600"):
    return {"price": 145.72, "change_pct": 0.34, "date": day,
            "time": time, "volume": 110585.0}


def test_ieo_registered_as_usd_overseas_proxy():
    """代码注册、货币、海外身份与展示文案须共同成立。"""
    assert INDICES_GLOBAL["IEO_ETF"] == "us.IEO"
    assert IDX_TO_QT["IEO_ETF"] == "usIEO"
    assert is_valid_anchor("usIEO")
    assert "usIEO" in regions.overseas_qt_codes()
    assert _ANCHOR_CURRENCY["usIEO"] == "USDCNH"
    assert regions.is_real_us_anchor("usIEO")
    assert overnight_identity.classify(NAME, "usIEO", CODE) == overnight_identity.OVERNIGHT
    assert LiveMonitorEngine._multi_session_gate_reasons(
        CODE, NAME, "20261008", anchor="usIEO",
    ) == ("multi_session_target",)
    assert LiveMonitorEngine()._desc_for_anchor("usIEO") == "道琼斯石油开发与生产ETF代理"


def test_keyword_rule_keeps_unverified_state_until_plan_runs():
    """不加关键字规则:部署后 004243 仍是空锚未核实态,只有受限计划登记的手动锚才会迁移。"""
    assert anchor_catalog.basic_strategy(NAME) == {
        "algo_id": "BASIC", "anchor": "", "desc": "油气基准未核实", "anchor_source": "default",
    }


def test_tencent_ieo_line_uses_same_price_parser_as_us_indices():
    """腾讯 IEO 报价(73 字段、IEO.AM)与美股指数共用解析器,解出美东收盘时刻、量价和涨幅。"""
    fields = [""] * 73
    fields[1] = "美国油气勘探与生产ETF-iShares"
    fields[2] = "IEO.AM"
    fields[3] = "145.72"
    fields[6] = "110585"
    fields[30] = "2026-09-11 16:00:02"
    fields[32] = "0.34"
    line = 'v_usIEO="' + "~".join(fields) + '";'
    assert _parse_price_line(line) == ("usIEO", _quote())


def test_ieo_fit_fx_and_target_day_share_us_session():
    """USD ETF 价格涨幅须加合格 USDCNH,报价日与目标净值日按同一场映射。"""
    prices = {"usIEO": _quote()}
    assert candidates.calc_fit_rate(STRATEGY, "20260910", prices) == 0.34
    assert candidates.fit_effective_pair(
        STRATEGY, "20260910", prices, is_overseas=True,
    ) == (SESSION, SESSION)
    with fx_at_session({"USDCNH": {"change_pct": 0.2}}, SESSION) as fx:
        assert candidates.calc_fx_adjustment(
            STRATEGY, "20260910", prices, fx,
        ) == (0.2, "USDCNH")
    assert candidates.calc_fit_rate(STRATEGY, "20260912", prices) is None


def test_ieo_1600_quote_is_final_for_closed_us_session():
    """IEO 16:00 最终报价可记 closed;15:59 仍不能盖最终场次。"""
    now_et = datetime(2026, 9, 11, 17, 0, tzinfo=ZoneInfo("America/New_York"))
    with patch.object(LiveMonitorEngine, "_now_us_eastern_from_bjt", return_value=now_et):
        assert LiveMonitorEngine._session_closed_with_final_quote(
            "usIEO", {"usIEO": _quote()}, SESSION,
        ) == (True, "1600")
        assert LiveMonitorEngine._session_closed_with_final_quote(
            "usIEO", {"usIEO": _quote(time="1559")}, SESSION,
        ) == (False, "1600")


def test_ieo_single_session_estimate_and_learning(overseas_calendar_coverage_2026):
    """手动锚 usIEO 的真实估值链写入 16:00 收盘场,单场同日官净才进入候选误差表。"""
    entry = {
        "strategy": dict(STRATEGY),
        "actual": {"date": "2026-09-10", "nav": 1.5, "base_nav": 1.5, "rate": 0.0},
        "deviation": {"fit_mae": 0.2},
    }
    cache = {CODE: entry}
    engine = LiveMonitorEngine()
    with fx_at_session({"USDCNH": {"change_pct": 0.2}}, SESSION) as fx, \
            patch("core.engine.monitor._now_bjt", return_value=datetime(2026, 9, 12, 5, 2)), \
            patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True):
        vr = engine.estimate_one(
            CODE, NAME, cache, prices={"usIEO": _quote()}, bond_avg={}, max_price_date=SESSION, is_overseas_keys=set(),
            has_position=True, fx_rates=fx,
        )
    assert vr is not None
    assert vr.est_source == "拟合(海外)"
    assert vr.est_rate == 0.54
    slot = entry["pending_estimates"][SESSION]
    assert slot["candidates"] == {"fit": 0.54}
    rec = slot["sessions"][SESSION]
    assert rec["anchor"] == "usIEO"
    assert rec["phase"] == "closed"
    assert rec["final_quote"] is True
    assert rec["fx_pair"] == "USDCNH"
    assert rec["target_nav_date"] == SESSION
    assert LiveMonitorEngine._record_error_history(
        entry, SESSION, 0.5, "拟合(海外)", code=CODE, name=NAME,
    ) is True
    assert entry["candidate_errors"]["fit"][-1]["date"] == "2026-09-11"

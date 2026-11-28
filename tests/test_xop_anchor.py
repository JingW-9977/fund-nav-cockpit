"""007844 同指数 ETF 代理锚的报价、汇率、场次与学习入口回归。"""
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from core import anchor_catalog
from core.config import IDX_TO_QT, INDICES_GLOBAL, is_valid_anchor
from core.data import _parse_price_line
from core.engine.monitor import LiveMonitorEngine
from core.valuation import anchor_adapt, candidates, overnight_identity, regions
from core.valuation.constants import _ANCHOR_CURRENCY
from tests.valuation_fixtures import fx_at_session


NAME = "华宝标普油气上游股票人民币C"
CODE = "007844"
SESSION = "20260911"


def _quote(day=SESSION, time="1600"):
    return {"price": 184.93, "change_pct": 0.34, "date": day,
            "time": time, "volume": 2265117.0}


def test_xop_registered_as_usd_overseas_proxy():
    """代码注册、货币、海外身份和近似来源须共同成立。"""
    assert INDICES_GLOBAL["XOP_ETF"] == "us.XOP"
    assert IDX_TO_QT["XOP_ETF"] == "usXOP"
    assert is_valid_anchor("usXOP")
    assert "usXOP" in regions.overseas_qt_codes()
    assert _ANCHOR_CURRENCY["usXOP"] == "USDCNH"
    assert regions.is_real_us_anchor("usXOP")
    assert overnight_identity.classify(NAME, "usXOP", CODE) == overnight_identity.OVERNIGHT
    assert LiveMonitorEngine._multi_session_gate_reasons(
        CODE, NAME, "20261008", anchor="usXOP",
    ) == ("multi_session_target",)
    strat = anchor_catalog.basic_strategy(NAME)
    assert strat == {
        "algo_id": "INDEX", "anchor": "usXOP",
        "desc": "标普油气上游ETF代理", "anchor_source": "keyword",
    }
    assert anchor_adapt.derive_adapt_status("keyword", "high", 0) == "verifying"


def test_tencent_xop_line_uses_same_price_parser_as_us_indices():
    """腾讯 73/88 字段两种形态都解出美东收盘时刻、量价和涨幅。"""
    for field_count, name, timestamp in (
        (73, "油气开采ETF-SPDR", "2026-09-11 16:00:01"),
        (88, "SPDR S&P Oil & Gas Exploration & Production ETF", "2026-09-11 16:00:00"),
    ):
        fields = [""] * field_count
        fields[1] = name
        fields[2] = "XOP.AM"
        fields[3] = "184.93"
        fields[6] = "2265117"
        fields[30] = timestamp
        fields[32] = "0.34"
        line = 'v_usXOP="' + "~".join(fields) + '";'
        assert _parse_price_line(line) == ("usXOP", _quote())


def test_xop_fit_fx_and_target_day_share_us_session():
    """USD ETF 价格涨幅须加合格 USDCNH，报价日与目标净值日按同一场映射。"""
    strat = anchor_catalog.basic_strategy(NAME)
    prices = {"usXOP": _quote()}
    assert candidates.calc_fit_rate(strat, "20260910", prices) == 0.34
    assert candidates.fit_effective_pair(
        strat, "20260910", prices, is_overseas=True,
    ) == (SESSION, SESSION)
    with fx_at_session({"USDCNH": {"change_pct": 0.2}}, SESSION) as fx:
        assert candidates.calc_fx_adjustment(
            strat, "20260910", prices, fx,
        ) == (0.2, "USDCNH")
    assert candidates.calc_fit_rate(strat, "20260912", prices) is None


def test_xop_1600_quote_is_final_for_closed_us_session():
    """XOP 16:00 最终报价可记 closed；15:59 仍不能盖最终场次。"""
    now_et = datetime(2026, 9, 11, 17, 0, tzinfo=ZoneInfo("America/New_York"))
    with patch.object(LiveMonitorEngine, "_now_us_eastern_from_bjt", return_value=now_et):
        assert LiveMonitorEngine._session_closed_with_final_quote(
            "usXOP", {"usXOP": _quote()}, SESSION,
        ) == (True, "1600")
        assert LiveMonitorEngine._session_closed_with_final_quote(
            "usXOP", {"usXOP": _quote(time="1559")}, SESSION,
        ) == (False, "1600")



def test_xop_single_session_estimate_and_learning(overseas_calendar_coverage_2026):
    """真实估值链写入 16:00 收盘场，单场同日官净才进入候选误差表。"""
    entry = {
        "strategy": anchor_catalog.basic_strategy(NAME),
        "actual": {"date": "2026-09-10", "nav": 1.5, "base_nav": 1.5, "rate": 0.0},
        "deviation": {"fit_mae": 0.2},
    }
    cache = {CODE: entry}
    engine = LiveMonitorEngine()
    with fx_at_session({"USDCNH": {"change_pct": 0.2}}, SESSION) as fx,          patch("core.engine.monitor._now_bjt", return_value=datetime(2026, 9, 12, 5, 2)),          patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True):
        vr = engine.estimate_one(
            CODE, NAME, cache, prices={"usXOP": _quote()}, bond_avg={}, max_price_date=SESSION, is_overseas_keys=set(),
            has_position=True, fx_rates=fx,
        )
    assert vr is not None
    assert vr.est_source == "拟合(海外)"
    assert vr.est_rate == 0.54
    slot = entry["pending_estimates"][SESSION]
    assert slot["candidates"] == {"fit": 0.54}
    rec = slot["sessions"][SESSION]
    assert rec["anchor"] == "usXOP"
    assert rec["phase"] == "closed"
    assert rec["final_quote"] is True
    assert rec["fx_pair"] == "USDCNH"
    assert rec["target_nav_date"] == SESSION
    assert LiveMonitorEngine._record_error_history(
        entry, SESSION, 0.5, "拟合(海外)", code=CODE, name=NAME,
    ) is True
    assert entry["candidate_errors"]["fit"][-1]["date"] == "2026-09-11"

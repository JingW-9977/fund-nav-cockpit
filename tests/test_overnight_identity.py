"""B 批(方案 §4):隔夜身份判据结构证据优先 —— core 侧矩阵。

「隔夜收益目标」(regions.is_overnight_target)与「能记录真实美股场次」(is_real_us_anchor)
是两个判据:真 us 锚基金改名删掉关键字后仍是隔夜目标、仍能记场次;代理锚只靠名称,不获得
场次 / 复利资格;亚洲市场与国内基金不被新增 us 规则误扩。
"""
from datetime import datetime
from unittest.mock import patch

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import overnight_identity, overseas_sessions, regions
from tests.test_overseas_learning_gate import CODE, FX, NAME, _cache

pytestmark = pytest.mark.usefixtures("overseas_calendar_coverage_2026")

RENAMED = "南方100指数发起A"            # 去掉「纳斯达克」关键字后的展示名
UNCONFIGURED = "999229"                 # 无显式逐基金覆盖的代码（走 same-day 默认）


class TestIsOvernightTarget:
    @pytest.mark.parametrize("anchor", ["usIXIC", "usNDX", "usINX", "usDJI"])
    @pytest.mark.parametrize("name", [NAME, RENAMED, "", None])
    def test_real_us_anchor_is_overnight_regardless_of_name(self, anchor, name):
        assert regions.is_overnight_target(name, anchor) is True

    def test_proxy_anchor_relies_on_name_only(self):
        assert regions.is_overnight_target("嘉实全球产业升级股票发起式(QDII)", "sh513100") is True

        assert regions.is_overnight_target("嘉实产业升级股票发起式", "sh513100") is False

    @pytest.mark.parametrize("name,anchor", [
        ("摩根日本精选股票(QDII)", "sh513800"),
        ("华夏恒生ETF联接(QDII)", "hkHSI"),           # hk 真外盘锚:白天市场
        ("易方达日经225ETF", "sh513000"),
        ("华泰柏瑞沪深300ETF联接A", "sh000300"),
        ("华夏恒生科技ETF联接", "hkHSTECH"),
    ])
    def test_asian_and_domestic_not_expanded(self, name, anchor):
        assert regions.is_overnight_target(name, anchor) is False

    @pytest.mark.parametrize("name", ["华安德国(DAX)ETF联接", "南方原油A", "富国全球债券", "华宝标普油气"])
    def test_name_only_overnight_markets_keep_working(self, name):
        assert regions.is_overnight_target(name, "sz159xxx") is True
        assert regions.is_overnight_target(name, None) is True

    @pytest.mark.parametrize("anchor", [None, "", 123, "usFAKE", "us", "USIXIC", ["usIXIC"], {"anchor": "usIXIC"}])
    def test_dirty_anchor_falls_back_to_name(self, anchor):
        assert regions.is_overnight_target(NAME, anchor) is True
        assert regions.is_overnight_target(RENAMED, anchor) is False

    def test_is_real_us_anchor_delegation(self):
        for anchor in ("usIXIC", "usNDX", "hkHSI", "sh513100", None, 1, "usFAKE"):
            assert overseas_sessions.is_real_us_anchor(anchor) == regions.is_real_us_anchor(anchor)
        assert regions.is_real_us_anchor("usIXIC") is True
        assert regions.is_real_us_anchor("hkHSI") is False
        # 场次能力仍只认真 us 锚:代理锚是隔夜目标但没有场次资格(两判据不合并)
        assert overseas_sessions.entry_is_session_aware({"strategy": {"anchor": "sh513100"}}) is False
        assert overseas_sessions.entry_is_session_aware({"strategy": {"anchor": "usIXIC"}}) is True


@pytest.mark.parametrize("code,name,anchor", [
    ("023145", "汇添富中证油气资源ETF发起式联接C", "sz159309"),
    ("010806", "东财新能源车C", "sz159637"),
    ("011513", "天弘中证新能源车C", "sz399976"),
    ("009068", "国泰中证新能源汽车ETF联接C", "sz159806"),
    ("013180", "广发国证新能源车电池ETF联接C", "sz159755"),
    ("008828", "建信易盛郑商所能源化工期货ETF联接C", "sz159981"),
])
def test_verified_domestic_targets_are_daytime(code, name, anchor):
    """六只已证实的境内 ETF/指数锚不再因旧海外锚身份冻结学习。"""
    assert overnight_identity.classify(name, anchor, code) == overnight_identity.DAYTIME
    assert LiveMonitorEngine._multi_session_gate_reasons(
        code, name, "20261008", anchor=anchor,
    ) == ()


@pytest.mark.parametrize("code,name,anchor", [
    ("019828", "鹏华国证石油天然气ETF联接C", "sz159697"),
    ("020105", "易方达石油化工ETF联接C", "sh516570"),
])
def test_verified_domestic_oil_links_are_daytime_only_with_exact_identity(code, name, anchor):
    """境内油气 ETF 联接同日处理；旧美股锚与其它代理/错身份继续隔夜。"""
    assert overnight_identity.classify(name, anchor, code) == overnight_identity.DAYTIME
    assert LiveMonitorEngine._multi_session_gate_reasons(
        code, name, "20261008", anchor=anchor,
    ) == ()
    for wrong_code, wrong_name, wrong_anchor in (
        ("999229", name, anchor),
        (code, name + "冒名", anchor),
        (code, name, "sh513100"),
        (code, name, "usINX"),
        (code, name, "sz159690"),
    ):
        assert overnight_identity.classify(
            wrong_name, wrong_anchor, wrong_code,
        ) == overnight_identity.OVERNIGHT


@pytest.mark.parametrize("code,name,anchor", [
    ("019828", "鹏华国证石油天然气ETF联接C", "sz159697"),
    ("020105", "易方达石油化工ETF联接C", "sh516570"),
])
def test_domestic_oil_links_share_region_and_valuation_identity(code, name, anchor):
    """分组、海外估值门和场次两档入口使用同一精确产品事实。"""
    item = {"code": code, "name": name}
    strat = {"algo_id": "INDEX", "anchor": anchor}
    assert regions.is_domestic_oil_link_product(name, anchor, code)
    assert not regions.is_domestic_oil_link_product(name), "缺 code/anchor 不得认已核身份"
    assert overnight_identity.classify(name, None, None) == overnight_identity.OVERNIGHT
    assert regions.is_overnight_target(name, None, None) is True
    assert regions.classify_region(name) == "A"
    assert regions.classify_market_group(name) == "A股"
    assert regions.detect_overseas(item, strat) is False
    assert regions.detect_overseas({"name": name}, strat) is True, "缺 code 不猜境内例外"
    assert regions.is_overnight_market(name) is True, "名称原语保持不变"
    assert regions.is_overnight_target(name, anchor, code) is False
    assert regions.is_overnight_target(name, anchor) is True, "缺 code 不得猜已核产品"

    for wrong_code, wrong_name, wrong_anchor in (
        ("999229", name, anchor),
        (code, name + "冒名", anchor),
        (code, name, "sz159690"),
        (code, name, "sh513100"),
        (code, name, "usINX"),
    ):
        assert not regions.is_domestic_oil_link_product(
            wrong_name, wrong_anchor, wrong_code,
        )
        assert regions.detect_overseas(
            {"code": wrong_code, "name": wrong_name},
            {"algo_id": "INDEX", "anchor": wrong_anchor},
        ) is True
        assert regions.is_overnight_target(
            wrong_name, wrong_anchor, wrong_code,
        ) is True


@pytest.mark.parametrize("code,name,anchor", [
    ("019828", "鹏华国证石油天然气ETF联接C", "sz159697"),
    ("020105", "易方达石油化工ETF联接C", "sh516570"),
])
def test_estimate_one_passes_code_to_overseas_detection(code, name, anchor):
    """估值入口必须透传 code，不能把两只已核境内产品误送海外路径。"""
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": anchor,
                     "desc": "目标", "anchor_source": "manual"},
        "actual": {"date": "2026-09-10", "nav": 1.5,
                   "base_nav": 1.5, "rate": 0.0},
    }
    engine = LiveMonitorEngine()
    original = engine._detect_overseas
    seen = []

    def observe(item, strat, keys):
        outcome = original(item, strat, keys)
        seen.append((item, outcome))
        return outcome

    with patch.object(engine, "_detect_overseas", side_effect=observe):
        result = engine.estimate_one(
            code, name, {code: entry}, prices={}, bond_avg={},
            max_price_date="20260911", is_overseas_keys=set(),
            has_position=True, fx_rates={},
        )
    assert result is not None
    assert seen == [({"name": name, "code": code}, False)]


@pytest.mark.parametrize("name,anchor", [
    ("南方原油A", "sz159690"),
    ("某某石油QDII", "sz159690"),
    ("某某全球精选(QDII)", "sh513100"),
    ("某某标普油气QDII", "sh513100"),
    (RENAMED, "usIXIC"),
])
def test_real_overnight_targets_keep_multi_session_gate(name, anchor):
    """收紧国内能源名称后，真实隔夜名称及真美股锚仍接受跨场保护。"""
    assert overnight_identity.classify(name, anchor, UNCONFIGURED) == overnight_identity.OVERNIGHT
    assert LiveMonitorEngine._multi_session_gate_reasons(
        UNCONFIGURED, name, "20261008", anchor=anchor,
    ) == ("multi_session_target",)


def test_mislabeled_metals_etf_is_not_overseas_anchor():
    """159690 是境内有色矿业 ETF；移组后仍在报价池，但不提供海外身份。"""
    from core.config import IDX_TO_QT, INDICES_ETF, INDICES_SECTOR

    assert INDICES_SECTOR["METALS_MINING_ETF"] == "sz159690"
    assert "sz159690" in IDX_TO_QT.values()
    assert "sz159690" not in INDICES_ETF.values()
    assert "sz159690" not in regions.overseas_qt_codes()
    assert overnight_identity.classify("境内有色矿业基金", "sz159690", UNCONFIGURED) == overnight_identity.DAYTIME
    assert overnight_identity.classify(
        "嘉实产业升级股票发起式", "sh513100", UNCONFIGURED,
    ) == overnight_identity.UNVERIFIED


class TestGateUsesAnchor:
    def test_renamed_real_us_anchor_still_gated(self):
        gate = LiveMonitorEngine._multi_session_gate_reasons
        assert gate(CODE, RENAMED, "20261008", anchor="usIXIC") == ("multi_session_target",)
        assert gate(CODE, RENAMED, "20270104", anchor="usIXIC") == ("session_calendar_unknown",)
        assert gate(CODE, RENAMED, "20260911", anchor="usIXIC") == ()
        # 016452 有显式美股净值适用日配置(§4.3 第二档):无锚 + 改名仍是隔夜目标,照样受闸
        assert gate(CODE, RENAMED, "20261008") == ("multi_session_target",)
        # 无显式配置的代码 + 改名 + 无锚 → 判非隔夜(与现状一致)
        assert gate(UNCONFIGURED, RENAMED, "20261008") == ()
        # 无显式配置 + 改名 + 海外 ETF 代理锚 → 身份不可证实 → 阻止学习并透出原因(§4.3)
        assert gate(UNCONFIGURED, RENAMED, "20261008", anchor="sh513100") == ("overnight_identity_unverified",)
        assert gate(UNCONFIGURED, RENAMED, "20260911", anchor="sh513100") == ("overnight_identity_unverified",)
        # 原名无锚 → 名称兜底照旧
        assert gate(UNCONFIGURED, NAME, "20261008") == ("multi_session_target",)

    def test_pairing_entry_reads_anchor_from_strategy(self):
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""},
            "pending_estimates": {"20261008": {"rate": 1.2, "nav_date": "20261008", "source": "拟合(海外)",
                                               "candidates": {"fit": 1.2}, "candidate_versions": {"fit": "fit_fx_nav_v3"}}},
        }
        assert LiveMonitorEngine._record_error_history(entry, "20261008", 3.5, "拟合(海外)", code=CODE, name=RENAMED) is False
        assert not entry.get("error_history") and "candidate_errors" not in entry
        assert entry["multi_session_diag"][-1]["block"] == "multi_session_target"
        assert "pending_estimates" not in entry

    def test_pairing_entry_without_strategy_falls_back_to_name(self):
        entry = {"pending_estimates": {"20261008": {"rate": 1.2, "nav_date": "20261008", "source": "拟合(海外)"}}}
        assert LiveMonitorEngine._record_error_history(entry, "20261008", 3.5, "拟合(海外)", code=UNCONFIGURED, name=RENAMED) is True
        assert entry["error_history"][-1]["date"] == "2026-10-08"

    def test_pairing_entry_with_explicit_nav_day_config_is_gated_without_anchor_or_name(self):
        """016452 改名且 entry 无 strategy:显式配置这一档证据仍让多场目标只诊断不学习。"""
        entry = {"pending_estimates": {"20261008": {"rate": 1.2, "nav_date": "20261008", "source": "拟合(海外)"}}}
        assert LiveMonitorEngine._record_error_history(entry, "20261008", 3.5, "拟合(海外)", code=CODE, name=RENAMED) is False
        assert not entry.get("error_history")
        assert entry["multi_session_diag"][-1]["block"] == "multi_session_target"

    def test_unverified_proxy_anchor_blocks_learning_with_reason(self):
        """无显式配置的代理锚基金改名删光关键字:常规单场日也不学习,只留诊断透出原因。"""
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "sh513100", "desc": ""},
            "pending_estimates": {"20260911": {"rate": 1.2, "nav_date": "20260911", "source": "拟合",
                                               "candidates": {"fit": 1.2}, "candidate_versions": {"fit": "fit_fx_nav_v3"}}},
        }
        assert LiveMonitorEngine._record_error_history(entry, "20260911", 1.0, "拟合", code=UNCONFIGURED, name="嘉实产业升级股票发起式") is False
        assert not entry.get("error_history") and "candidate_errors" not in entry
        assert entry["multi_session_diag"][-1]["block"] == "overnight_identity_unverified"
        assert "pending_estimates" not in entry


class TestEngineRenamedRealUsAnchor:
    def test_holiday_target_not_learned_and_sessions_recorded(self):
        """改名后的真 us 锚:国庆六场目标照样记 3 场、官净落账只诊断不学习。"""
        eng = LiveMonitorEngine()
        cache = _cache("2026-09-30")
        for session, rate, bjt in (("20261001", 1.0, "2026-10-02 05:02"),
                                   ("20261002", -0.5, "2026-10-03 05:02"),
                                   ("20261008", 0.3, "2026-10-09 05:02")):
            _run_named(eng, cache, RENAMED, session=session, change_pct=rate, bjt=bjt)
        entry = cache[CODE]
        assert len(entry["pending_estimates"]["20261008"]["sessions"]) == 3
        entry["actual"] = {"rate": 2.9, "nav": 1.5435, "base_nav": 1.5, "date": "2026-10-08"}
        _run_named(eng, cache, RENAMED, session="20261008", change_pct=0.3, bjt="2026-10-09 21:00")
        assert not entry.get("error_history")
        assert not (entry.get("candidate_errors") or {}).get("fit")
        assert entry["multi_session_diag"][-1]["block"] == "multi_session_target"

    def test_regular_day_still_learns_when_renamed(self):
        eng = LiveMonitorEngine()
        cache = _cache("2026-09-10")
        _run_named(eng, cache, RENAMED, session="20260911", change_pct=1.0, bjt="2026-09-12 05:02")
        entry = cache[CODE]
        assert "20260911" in entry["pending_estimates"]["20260911"]["sessions"]
        entry["actual"] = {"rate": 1.1, "nav": 1.5165, "base_nav": 1.5, "date": "2026-09-11"}
        _run_named(eng, cache, RENAMED, session="20260911", change_pct=1.0, bjt="2026-09-14 21:00")
        assert entry["error_history"][-1]["date"] == "2026-09-11"
        assert "multi_session_diag" not in entry

    def test_proxy_anchor_renamed_records_no_session(self):
        eng = LiveMonitorEngine()
        cache = _cache("2026-09-10", anchor="sh513100")
        prices = {"sh513100": {"date": "20260911", "change_pct": 1.0, "time": "1500", "volume": 1}}
        with patch("core.engine.monitor._now_bjt", return_value=datetime.strptime("2026-09-11 15:30", "%Y-%m-%d %H:%M")), \
             patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True):
            eng.estimate_one(CODE, "嘉实产业升级股票发起式", cache, prices=prices, bond_avg={},
                             max_price_date="20260911", is_overseas_keys=set(), has_position=True, fx_rates=FX)
        slots = cache[CODE].get("pending_estimates") or {}
        assert all("sessions" not in slot for slot in slots.values())


def _run_named(eng, cache, name, **kw):
    from tests.valuation_fixtures import fx_at_session
    session = kw["session"]
    prices = {"usIXIC": {"date": session, "change_pct": kw["change_pct"], "time": "1600", "volume": 1}}
    with fx_at_session(FX, session) as fx, \
         patch("core.engine.monitor._now_bjt", return_value=datetime.strptime(kw["bjt"], "%Y-%m-%d %H:%M")), \
         patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True):
        return eng.estimate_one(CODE, name, cache, prices=prices, bond_avg={},
                                max_price_date=session, is_overseas_keys=set(),
                                has_position=True, fx_rates=fx)


class TestThreeTierClassify:
    """§4.3 最小版:只用两个已有真源(真 us 锚 / 显式美股净值适用日配置)+ 名称,不另造分类表。"""

    def test_matrix(self):
        from core.valuation import overnight_identity as oi
        C = oi.classify
        # 第一档:真 us 锚,名称 / 代码无关
        assert C(RENAMED, "usIXIC", UNCONFIGURED) == oi.OVERNIGHT
        # 第二档:显式配置的代理锚 / 篮子基金(017730 sh513100、270023、014002)改名后仍隔夜
        assert C("嘉实产业升级股票发起式", "sh513100", "017730") == oi.OVERNIGHT
        assert C("", None, "270023") == oi.OVERNIGHT
        # 第三档:名称白名单(欧洲 / 全球 / 原油等)
        assert C("华安德国(DAX)ETF联接", "sh513030", UNCONFIGURED) == oi.OVERNIGHT
        assert C("嘉实全球产业升级股票发起式(QDII)", "sh513100", UNCONFIGURED) == oi.OVERNIGHT
        # 不可证实:海外锚(含 CN 上市海外 ETF、hk 真外盘锚)+ 名称无任何海外关键字
        assert C("嘉实产业升级股票发起式", "sh513100", UNCONFIGURED) == oi.UNVERIFIED
        assert C("华夏科技联接", "hkHSTECH", UNCONFIGURED) == oi.UNVERIFIED
        assert C("南方精选", "sh513800", UNCONFIGURED) == oi.UNVERIFIED
        # 白天市场:A 股锚 / 亚洲名称(有海外关键字但非隔夜)/ 无海外证据
        assert C("华泰柏瑞沪深300ETF联接A", "sh000300", UNCONFIGURED) == oi.DAYTIME
        assert C("摩根日本精选股票(QDII)", "sh513800", UNCONFIGURED) == oi.DAYTIME
        assert C("华夏恒生ETF联接(QDII)", "hkHSI", UNCONFIGURED) == oi.DAYTIME
        assert C("华夏中证500ETF联接A", None, None) == oi.DAYTIME
        # 脏入参只减少证据、不抛
        for bad in (None, "", 1, ["usIXIC"], {"a": 1}):
            assert C(RENAMED, bad, bad) == oi.DAYTIME
        assert oi.is_overnight_target("嘉实产业升级股票发起式", "sh513100", UNCONFIGURED) is False   # 展示层回落白天
        assert oi.classify("嘉实产业升级股票发起式", "sh513100", UNCONFIGURED) == oi.UNVERIFIED
        assert oi.REASON_UNVERIFIED == "overnight_identity_unverified"

    def test_engine_configured_proxy_anchor_renamed_keeps_gate_but_no_session(self):
        """017730(sh513100 代理锚,显式 same_day 配置)改名删光关键字:国庆多场目标仍只诊断不学习;
        代理锚照旧不记美股场次(场次资格仍只认真 us 锚)。"""
        from tests.test_overseas_learning_gate import FX
        eng = LiveMonitorEngine()
        cache = {"017730": {
            "strategy": {"algo_id": "INDEX", "anchor": "sh513100", "desc": ""},
            "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": "2026-09-29"},
            "deviation": {"fit_mae": 0.2},
        }}
        name = "嘉实产业升级股票发起式"
        prices = {"sh513100": {"date": "20260930", "change_pct": 0.8, "time": "1500", "volume": 1}}
        with patch("core.engine.monitor._now_bjt", return_value=datetime.strptime("2026-09-30 15:30", "%Y-%m-%d %H:%M")), \
             patch.object(LiveMonitorEngine, "_anchor_traded_today", return_value=True):
            eng.estimate_one("017730", name, cache, prices=prices, bond_avg={},
                             max_price_date="20260930", is_overseas_keys=set(), has_position=True, fx_rates=FX)
        entry = cache["017730"]
        slots = entry.get("pending_estimates") or {}
        assert slots and all("sessions" not in s for s in slots.values())
        # 直接对多场目标日走配对入口:显式配置这档证据让改名后的代理锚仍受多场闸保护
        entry["pending_estimates"] = {"20261008": {"rate": 1.2, "nav_date": "20261008", "source": "拟合",
                                                   "candidates": {"fit": 1.2}, "candidate_versions": {"fit": "fit_fx_nav_v3"}}}
        assert LiveMonitorEngine._record_error_history(entry, "20261008", 2.9, "拟合", code="017730", name=name) is False
        assert not entry.get("error_history") and "candidate_errors" not in entry
        assert entry["multi_session_diag"][-1]["block"] == "multi_session_target"


def test_legacy_natural_gas_proxy_stays_quarantined():
    """池分类纠正不能令未核实的旧天然气策略开始学习。"""
    name = "某天然气基金"
    anchor = "sz159690"
    assert overnight_identity.classify(name, anchor, UNCONFIGURED) == overnight_identity.UNVERIFIED
    assert LiveMonitorEngine._multi_session_gate_reasons(
        UNCONFIGURED, name, "20260911", anchor=anchor,
    ) == (overnight_identity.REASON_UNVERIFIED,)
    entry = {
        "strategy": {"algo_id": "INDEX", "anchor": anchor},
        "pending_estimates": {
            "20260911": {"rate": 1.2, "nav_date": "20260911", "source": "拟合",
                         "candidates": {"fit": 1.2}, "candidate_versions": {"fit": "fit_fx_nav_v3"}},
        },
    }
    assert not LiveMonitorEngine._record_error_history(
        entry, "20260911", 1.0, "拟合", code=UNCONFIGURED, name=name,
    )
    assert not entry.get("error_history")
    assert not entry.get("candidate_errors")
    assert entry["multi_session_diag"][-1]["block"] == overnight_identity.REASON_UNVERIFIED
    assert overnight_identity.classify(name, "usIXIC", UNCONFIGURED) == overnight_identity.OVERNIGHT
    assert overnight_identity.classify(name, anchor, CODE) == overnight_identity.OVERNIGHT


def test_005052_hk_proxy_is_daytime_only_after_exact_anchor_correction():
    """标普只是编制商；港股同指数 ETF 不应按美股隔夜多场阻断。"""
    name = "摩根标普港股通低波红利C"
    assert overnight_identity.classify(name, "sh513630", "005052") == overnight_identity.DAYTIME
    assert LiveMonitorEngine._multi_session_gate_reasons(
        "005052", name, "20261008", anchor="sh513630",
    ) == ()
    # 旧美股锚未迁移前继续保守保护；别扩成所有标普港股基金。
    assert overnight_identity.classify(name, "usINX", "005052") == overnight_identity.OVERNIGHT
    assert overnight_identity.classify(name, "sh513630", "999999") == overnight_identity.OVERNIGHT


def test_005125_a_share_product_is_daytime_only_with_target_etf():
    """标普是编制商；目标沪市 A 股 ETF 配对按白天，旧美股错锚继续隔夜保护。"""
    name = "华宝标普中国A股红利机会ETF联接C"
    assert regions.classify_region(name) == "A"
    assert regions.classify_market_group(name) == "A股"
    assert regions.detect_overseas(
        {"name": name}, {"algo_id": "INDEX", "anchor": "sh562060"},
    ) is False
    assert regions.detect_overseas(
        {"name": name}, {"algo_id": "INDEX", "anchor": "usINX"},
    ) is True
    assert overnight_identity.classify(name, "sh562060", "005125") == overnight_identity.DAYTIME
    assert LiveMonitorEngine._multi_session_gate_reasons(
        "005125", name, "20261008", anchor="sh562060",
    ) == ()
    assert overnight_identity.classify(name, "usINX", "005125") == overnight_identity.OVERNIGHT
    assert overnight_identity.classify("某某标普中国A股红利", "sh562060", "999999") == overnight_identity.OVERNIGHT

@pytest.mark.parametrize("anchor,expected", [
    (None, False),
    ("sh562060", False),
    ("usINX", True),
    ("sh513100", True),
])
def test_domestic_sp_product_two_tier_identity_matches_existing_exception(anchor, expected):
    """005125 两档和三档共享已核境内例外，旧美股和其它代理仍保护。"""
    name = "华宝标普中国A股红利机会ETF联接C"
    assert regions.is_overnight_target(name, anchor, "005125") is expected
    assert overnight_identity.is_overnight_target(name, anchor, "005125") is expected
    assert regions.is_overnight_target("华宝标普500ETF联接C", anchor, "050025") is True

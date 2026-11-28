"""B 批(方案 §4.5):daily_pnl_service 七处隔夜判定收敛到 `_is_overnight`(结构证据优先)。

真 us 锚基金改掉展示名关键字后,echo / 下一待确认日 / 在途 / 累计选择 / 估值列覆盖 / 预览目标日
/ 卖出补差 全部仍按隔夜市场处理;A 股锚、hk 真外盘锚、日经代理锚不被误扩;缺锚时回落名称。
"""
import pytest

from web.services import daily_pnl_service as dps

RENAMED = "南方100指数发起A"
UNCONFIGURED = "999229"      # 无显式美股净值适用日配置;016452 有配置,三档下无论锚 / 名都是隔夜
NAME = "南方纳斯达克100指数发起(QDII)A"
TODAY = "20260911"          # 周五,A 股交易日


def _entry(anchor="usIXIC", act_date="2026-09-10", **extra):
    return {"strategy": {"anchor": anchor, "algo_id": "FIT"},
            "actual": {"rate": 0.5, "nav": 1.5, "base_nav": 1.49, "date": act_date}, **extra}


class TestOvernightAnchor:
    def test_cache_strategy_wins_then_row_anchor_code(self):
        assert dps._overnight_anchor({"anchor_code": "sh000300"}, _entry("usNDX")) == "usNDX"
        assert dps._overnight_anchor({"anchor_code": "usNDX"}, {"strategy": {}}) == "usNDX"
        assert dps._overnight_anchor({"anchor_code": "usNDX"}, None) == "usNDX"
        assert dps._overnight_anchor(None, None) is None

    @pytest.mark.parametrize("bad", [None, "", 1, ["usIXIC"], {"a": 1}])
    def test_dirty_values_fall_through(self, bad):
        assert dps._overnight_anchor({"anchor_code": bad}, {"strategy": {"anchor": bad}}) is None
        # 名称兜底不受脏锚影响
        assert dps._is_overnight(NAME, {"anchor_code": bad}, {"strategy": {"anchor": bad}}) is True
        assert dps._is_overnight(RENAMED, {"anchor_code": bad}, {"strategy": {"anchor": bad}}) is False


class TestShouldEchoYesterday:
    ACT = {"date": "2026-09-10", "rate": 0.5}

    def test_renamed_real_us_anchor_always_echoes(self):
        row = {"name": RENAMED, "is_today_real": True, "anchor_code": "usIXIC"}
        assert dps._should_echo_yesterday(self.ACT, row, True, "2026-09-11") is True
        # 显式 anchor 参数优先于 row
        assert dps._should_echo_yesterday(self.ACT, {"name": RENAMED, "is_today_real": True}, True,
                                          "2026-09-11", anchor="usIXIC") is True

    def test_daytime_market_with_live_snapshot_does_not_echo(self):
        for anchor in ("sh000300", "hkHSTECH", "sh513800"):
            row = {"name": "华夏中证500ETF联接A", "is_today_real": True, "anchor_code": anchor}
            assert dps._should_echo_yesterday(self.ACT, row, True, "2026-09-11") is False

    def test_missing_anchor_falls_back_to_name(self):
        assert dps._should_echo_yesterday(self.ACT, {"name": NAME, "is_today_real": True}, True, "2026-09-11") is True
        assert dps._should_echo_yesterday(self.ACT, {"name": RENAMED, "is_today_real": True}, True, "2026-09-11") is False


class TestOverseasEntries:
    def _renamed(self):
        return _entry("usIXIC"), {"name": RENAMED, "code": "016452", "anchor_code": "usIXIC"}

    def test_selection_and_next_confirm_follow_anchor(self):
        entry, row = self._renamed()
        sel, mode, aware, act_ymd = dps._overseas_selection(
            entry, row, TODAY, name=RENAMED, code="016452", closed_session="20260910",
            inflight_session=None, purpose=dps.osx.PURPOSE_PNL,
        )
        assert act_ymd == "20260910" and aware is True and mode
        # 同名 + hk 真外盘锚 / A 股锚(无显式配置的代码):不是隔夜目标
        for anchor in ("hkHSTECH", "sh000300", "sh513800"):
            assert dps._overseas_selection(
                _entry(anchor), {"name": RENAMED, "anchor_code": anchor}, TODAY, name=RENAMED, code=UNCONFIGURED,
                closed_session="20260910", inflight_session=None, purpose=dps.osx.PURPOSE_PNL,
            ) == (None, None, False, "")
        # 016452 改名 + A 股锚:显式配置这一档证据仍判隔夜(展示层同源)
        sel2, _m, _a, act2 = dps._overseas_selection(
            _entry("sh000300"), {"name": RENAMED, "anchor_code": "sh000300"}, TODAY, name=RENAMED, code="016452",
            closed_session="20260910", inflight_session=None, purpose=dps.osx.PURPOSE_PNL,
        )
        assert act2 == "20260910" and sel2 is not None
        # 无显式配置 + 海外 ETF 代理锚 + 纯境内名 = 不可证实:展示层按现状回落白天市场
        assert dps._overseas_selection(
            _entry("sh513100"), {"name": "嘉实产业升级股票发起式", "anchor_code": "sh513100"}, TODAY,
            name="嘉实产业升级股票发起式", code=UNCONFIGURED,
            closed_session="20260910", inflight_session=None, purpose=dps.osx.PURPOSE_PNL,
        ) == (None, None, False, "")

    def test_preview_target_nav_date_uses_overseas_branch_when_renamed(self):
        entry, _ = self._renamed()
        overseas = dps._preview_target_nav_date("016452", RENAMED, TODAY, "20260910", cache_entry=entry)
        daytime = dps._preview_target_nav_date(UNCONFIGURED, RENAMED, TODAY, "20260910", cache_entry=_entry("sh000300"))
        assert daytime == "2026-09-11"                 # 白天市场:北京今日
        assert overseas != daytime and overseas is not None

    def test_echo_override_and_next_confirm_gate_on_anchor(self):
        entry, row = self._renamed()
        # 隔夜闸放行后才会继续读 actual / snapshot;hk 锚同名直接 None
        hk_row = {**row, "code": UNCONFIGURED, "anchor_code": "hkHSTECH"}
        assert dps.echo_valuation_override(_entry("hkHSTECH"), hk_row, TODAY, code=UNCONFIGURED) is None
        assert dps._overseas_next_confirm_estimate(_entry("hkHSTECH"), hk_row, TODAY, name=RENAMED, code=UNCONFIGURED) is None
        with_slot = _entry("usIXIC", pending_estimates={
            "20260911": {"rate": 1.16, "nav_date": "20260911", "source": "拟合(海外)"},
        })
        # closed_session 显式钉死:不传会读 nav_alignment.last_closed_us_session() 墙钟,
        # 09-14 之后最近收盘场就不再是 20260911,槽对不上 → 用例随日期漂移(2026-09-15 实测)。
        got = dps._overseas_next_confirm_estimate(with_slot, row, TODAY, name=RENAMED, code="016452",
                                                  closed_session="20260911")
        assert got is not None

    @pytest.mark.parametrize("recorded", ["实时(海外)", "实时(降级)(海外)", "混合(海外)"])
    def test_echo_of_a_slot_written_before_v1_16_reports_what_was_recorded(self, recorded):
        """兼容规则(v1.16.0):回显的是已经记在槽里的历史事实,旧版本写下的槽照实给出当时的来源标签,
        不改写、不冒充成「拟合」;新版本自己不会再写出这三种来源(见 test_pending_slot_guard / 引擎测试)。"""
        entry, row = self._renamed()
        with_slot = {**entry, "pending_estimates": {
            "20260911": {"rate": 1.2, "nav_date": "20260911", "source": recorded,
                         "candidates": {"gsz": 1.2, "fit": 1.1, "hybrid": 1.15}},
        }}
        got = dps._overseas_next_confirm_estimate(with_slot, row, TODAY, name=RENAMED, code="016452",
                                                  closed_session="20260911")
        assert got == (1.2, "2026-09-11", recorded)



def test_005052_hk_proxy_uses_same_day_live_display():
    """同指数港股代理锚修正后不回显昨日美股；旧锚仍按隔夜保护。"""
    name = "摩根标普港股通低波红利C"
    row = {"code": "005052", "name": name, "is_today_real": True,
           "anchor_code": "sh513630"}
    act = {"date": "2026-09-10", "rate": 0.5}
    assert dps._should_echo_yesterday(
        act, row, True, "2026-09-11", name=name, code="005052",
        anchor="sh513630",
    ) is False
    assert dps._should_echo_yesterday(
        act, row, True, "2026-09-11", name=name, code="005052",
        anchor="usINX",
    ) is True



def test_005125_a_share_target_etf_uses_same_day_live_display():
    """005125 精确目标 ETF 锚修正后不把标普编制商误判为美股隔夜。"""
    name = "华宝标普中国A股红利机会ETF联接C"
    row = {"code": "005125", "name": name, "is_today_real": True,
           "anchor_code": "sh562060"}
    act = {"date": "2026-09-10", "rate": 0.5}
    assert dps._should_echo_yesterday(
        act, row, True, "2026-09-11", name=name, code="005125",
        anchor="sh562060",
    ) is False
    assert dps._should_echo_yesterday(
        act, row, True, "2026-09-11", name=name, code="005125",
        anchor="usINX",
    ) is True



@pytest.mark.parametrize("code,name,anchor", [
    ("019828", "鹏华国证石油天然气ETF联接C", "sz159697"),
    ("020105", "易方达石油化工ETF联接C", "sh516570"),
])
def test_domestic_oil_link_same_day_display_only_after_verified_anchor(code, name, anchor):
    """精确目标锚不回显昨日美股；旧锚和其它海外代理仍保护为隔夜。"""
    row = {"code": code, "name": name, "is_today_real": True,
           "anchor_code": anchor}
    act = {"date": "2026-09-10", "rate": 0.5}
    assert dps._should_echo_yesterday(
        act, row, True, "2026-09-11", name=name, code=code, anchor=anchor,
    ) is False
    for old_or_proxy in ("usINX", "sh513100", "sz159690"):
        assert dps._should_echo_yesterday(
            act, row, True, "2026-09-11", name=name, code=code,
            anchor=old_or_proxy,
        ) is True

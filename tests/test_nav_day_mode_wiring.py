"""v1.8.16 净值适用日模式接线契约(estimate_one 级,镜像 test_holding_shadow_wiring harness)。

锁四件事:
① 主 pending key:us 真外盘主锚按 per-fund 模式偏移 —— 默认 same_day 落 session 日历日本身,
  有实证的 next_day 仍可逐基金覆盖;
② 影子写入闸:us* 影子候选按「session(候选 p_date)→ 净值日」== 槽 key 才随槽携带,
  错日(白天旧 session / 假日 stale session,07-03 diff −0.888 案)一律不入槽;
③ 默认 same 模式下只携带与槽同日的 session；显式 next 模式保留旧偏移语义;
④ 域内影子候选不经闸,行为不变;M3 篮子在 same 模式下按同日会计日对齐槽 key。
"""
import time

import pytest

from core.engine.monitor import LiveMonitorEngine
from core.valuation import holding_basket, nav_alignment
from core.valuation import overseas_sessions as osx
from tests.valuation_fixtures import fx_at_session
from web.services import daily_pnl_service

FX = {"USDCNH": {"ts": time.time(), "change_pct": 0.2}}
# 2026-05-07 周四 / 2026-05-08 周五 / 2026-05-11 周一,均为 A 股交易日。


def _cache(code, anchor="sh513100", act_date="2026-05-07"):
    return {code: {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "纳指跟踪"},
        "actual": {"rate": 0.0, "nav": 1.5, "base_nav": 1.5, "date": act_date},
        "deviation": {"fit_mae": 0.2},
    }}


def _run(eng, cache, code, name="测试纳斯达克100", prices=None, max_price_date="20260508"):
    session = next((p["date"] for anchor, p in (prices or {}).items() if anchor.startswith("us")), "20260508")
    with fx_at_session(FX, session) as aligned_fx:
        return eng.estimate_one(
            code, name, cache, prices=prices or {}, bond_avg={}, max_price_date=max_price_date, is_overseas_keys=set(),
            has_position=True, fx_rates=aligned_fx,
        )


class TestMainPendingKeyMode:
    def test_018966_ndx_uses_same_session_and_collects_shadow_before_switch(self):
        from core.valuation.qdii_candidates import curated_qdii_candidates

        assert curated_qdii_candidates("018966") == ["usNDX"]
        eng = LiveMonitorEngine()
        cache = _cache("018966", anchor="usNDX")
        _run(eng, cache, "018966", prices={"usNDX": {"date": "20260508", "change_pct": -0.5}})
        pending = cache["018966"]["pending_estimates"]
        assert "20260508" in pending
        assert "20260511" not in pending

    def test_same_day_mode_pending_key_is_session_day(self, monkeypatch):
        # ① us 主锚 + same_day:key = usIXIC session 日历日(20260508,周五交易日),不再 +1。
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "999998", {
            "mode": nav_alignment.NAV_DAY_MODE_US_SAME,
            "changed_at": "2026-08-01T00:00:00Z",
        })
        eng = LiveMonitorEngine()
        cache = _cache("999998", anchor="usIXIC")
        _run(eng, cache, "999998", prices={"usIXIC": {"date": "20260508", "change_pct": -0.5}})
        pending = cache["999998"]["pending_estimates"]
        assert "20260508" in pending
        assert "20260511" not in pending
        assert pending["20260508"]["key_shifted"] is False  # final == pre_shift,无偏移

    def test_default_mode_pending_key_is_same_day(self):
        # 未配置基金默认 same_day:key = session 日历日 20260508。
        eng = LiveMonitorEngine()
        cache = _cache("999997", anchor="usIXIC")
        _run(eng, cache, "999997", prices={"usIXIC": {"date": "20260508", "change_pct": -0.5}})
        pending = cache["999997"]["pending_estimates"]
        assert "20260508" in pending
        assert "20260511" not in pending

    def test_explicit_next_mode_keeps_shift(self, monkeypatch):
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "999997", {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-09-28T00:00:00Z",
        })
        eng = LiveMonitorEngine()
        cache = _cache("999997", anchor="usIXIC")
        _run(eng, cache, "999997", prices={"usIXIC": {"date": "20260508", "change_pct": -0.5}})
        pending = cache["999997"]["pending_estimates"]
        assert "20260511" in pending
        assert "20260508" not in pending

    def test_fit_effective_pair_same_mode_no_shift(self):
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "usIXIC", "desc": ""}
        prices = {"usIXIC": {"date": "20260513", "change_pct": 1.2}}
        assert eng._fit_effective_pair(
            strat, "20260512", prices, is_overseas=True,
            us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_SAME) == ("20260513", "20260513")
        # 显式 next 覆盖保留旧版 +1 语义。
        assert eng._fit_effective_pair(
            strat, "20260512", prices, is_overseas=True,
            us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_NEXT) == ("20260514", "20260513")

    def test_hk_anchor_uses_same_default_and_explicit_next_override(self):
        eng = LiveMonitorEngine()
        strat = {"algo_id": "INDEX", "anchor": "hkHSI", "desc": ""}
        prices = {"hkHSI": {"date": "20260508", "change_pct": 1.2}}
        assert eng._fit_effective_pair(strat, "20260507", prices, is_overseas=True) == (
            "20260508", "20260508",
        )
        assert eng._fit_effective_pair(
            strat, "20260507", prices, is_overseas=True,
            us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_NEXT,
        ) == ("20260511", "20260508")


class TestDefaultSameDisplayTarget:
    @pytest.mark.parametrize("anchor,name", [
        ("sh513100", "测试纳斯达克100(QDII)"),
        ("sh000300", "测试美国股票(QDII)"),
    ])
    def test_unconfigured_proxy_or_name_only_fund_reads_same_day_slot(self, anchor, name):
        """拍板语义:未配置的隔夜基金即使不是真外盘锚，展示目标也从旧次日改成同日。"""
        entry = _cache("999996", anchor=anchor)["999996"]
        entry["pending_estimates"] = {
            "20260508": {"rate": 0.7, "source": "拟合(海外)", "nav_date": "20260508"},
        }
        row = {"code": "999996", "name": name}

        selection, mode, session_aware, _actual_day = daily_pnl_service._overseas_selection(
            entry, row, "20260511", name=name, code="999996",
            closed_session="20260508", inflight_session=None,
            purpose=osx.PURPOSE_VALUATION,
        )

        assert mode == nav_alignment.NAV_DAY_MODE_US_SAME
        assert session_aware is False
        assert selection is not None
        assert selection.target == "20260508"
        assert selection.target in entry["pending_estimates"]
        assert "20260511" not in entry["pending_estimates"]


class TestShadowWriteGate:
    def test_same_day_fund_aligned_session_carried(self):
        # ② 016452(实配 same_day)域内主锚槽 key=20260508;usIXIC session=20260508 → 对齐入槽,
        #   would-be rate 烤 FX(-0.5 + 0.2)。
        eng = LiveMonitorEngine()
        eng._cycle_shadow_map = {"016452": ["usIXIC"]}
        cache = _cache("016452")
        _run(eng, cache, "016452", prices={
            "sh513100": {"date": "20260508", "change_pct": 0.6},
            "usIXIC": {"date": "20260508", "change_pct": -0.5},
        })
        slot = cache["016452"]["pending_estimates"]["20260508"]
        assert slot["shadow"]["usIXIC"] == pytest.approx(-0.3)

    def test_same_day_fund_stale_session_dropped(self):
        # ② 07-03 案:槽 key=20260508 而 usIXIC 还停在上一场 session(20260507,归 0507 官净)
        #   → 错日不入槽(宁缺勿错)。
        eng = LiveMonitorEngine()
        eng._cycle_shadow_map = {"016452": ["usIXIC"]}
        cache = _cache("016452")
        _run(eng, cache, "016452", prices={
            "sh513100": {"date": "20260508", "change_pct": 0.6},
            "usIXIC": {"date": "20260507", "change_pct": -0.9},
        })
        slot = cache["016452"]["pending_estimates"]["20260508"]
        assert "shadow" not in slot

    def test_default_same_mode_only_carries_same_session(self):
        # ③ 未配置基金默认 same:旧 session 20260507 不得写进 20260508 槽；
        #   同日 session 20260508 才可携带。
        eng = LiveMonitorEngine()
        eng._cycle_shadow_map = {"999996": ["usINX"]}
        cache = _cache("999996")
        _run(eng, cache, "999996", prices={
            "sh513100": {"date": "20260508", "change_pct": 0.6},
            "usINX": {"date": "20260507", "change_pct": 1.0},
        })
        assert "shadow" not in cache["999996"]["pending_estimates"]["20260508"]

        eng2 = LiveMonitorEngine()
        eng2._cycle_shadow_map = {"999996": ["usINX"]}
        cache2 = _cache("999996")
        _run(eng2, cache2, "999996", prices={
            "sh513100": {"date": "20260508", "change_pct": 0.6},
            "usINX": {"date": "20260508", "change_pct": 1.0},
        })
        assert cache2["999996"]["pending_estimates"]["20260508"]["shadow"]["usINX"] == pytest.approx(1.2)

    def test_domestic_candidate_not_gated(self):
        # ④ 域内影子候选(sz399987)不经闸:p_date == 槽 key 自然对齐,行为与 v1.8.0 一致。
        eng = LiveMonitorEngine()
        eng._cycle_shadow_map = {"016452": ["sz399987"]}
        cache = _cache("016452")
        _run(eng, cache, "016452", prices={
            "sh513100": {"date": "20260508", "change_pct": 0.6},
            "sz399987": {"date": "20260508", "change_pct": 1.1},
        })
        slot = cache["016452"]["pending_estimates"]["20260508"]
        assert slot["shadow"]["sz399987"] == pytest.approx(1.1)


class TestM3BasketSameDayMode:
    def test_same_mode_us_legs_align_to_session_day_slot(self, monkeypatch):
        # ④ M3:018229 配 same_day 后,US 腿 20260508 报价会计日 = 20260508(同日),
        #   与 us 主锚 same 模式槽 key 天然对齐 → model_shadow 入 20260508 槽。
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "018229", {
            "mode": nav_alignment.NAV_DAY_MODE_US_SAME,
            "changed_at": "2026-07-22T15:02:00Z",
        })
        rows = [
            {"code": f"00TICK{i}", "name": f"美股{i}", "position_pct": 8.0, "market": "US",
             "currency": "USD", "change_pct": 1.0, "quote_date": "20260508",
             "_quote_refreshed": True, "_quote_refresh_ts": time.time()}
            for i in range(8)
        ]
        eng = LiveMonitorEngine()
        eng._cycle_holding_map = {"018229": rows}
        cache = _cache("018229", anchor="usIXIC")
        _run(eng, cache, "018229", name="多腿全球基金",
             prices={"usIXIC": {"date": "20260508", "change_pct": -0.5}})
        slot = cache["018229"]["pending_estimates"]["20260508"]
        ms = slot["model_shadow"][holding_basket.MODEL_NAME]
        assert ms["basket_nav_date"] == "20260508"
        assert ms["formula_version"] == holding_basket.FORMULA_VERSION

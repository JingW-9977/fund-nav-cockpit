"""v0.6.3 M4:干净 REST API 投影层(web.services.api_service)。

锁 /api/valuation 的投影契约:从 get_monitor_result 现成结果只取估值维度白名单字段,
持仓字段(shares/市值/盈亏)不得漏进估值 payload。用 mock 替掉 get_monitor_result,
不触发真实 run_monitor / 网络。
"""
from decimal import Decimal
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from web.auth import current_user_store, verify_session
# v1.6.10 P1:daily pnl 派生迁到 web.services.daily_pnl_service
from web.services.daily_pnl_service import (
    _aggregate_summary_daily_pnl,
    _build_cleared_today_virtual_position,
    _classify_pnl_confidence,
    _compute_position_daily_pnl,
    _compute_today_realized_sell_drift,
    _resolve_today_est_rate,
    echo_valuation_override,
)
from web.main import app
from web.services.api_service import (
    get_dashboard_payload,
    get_portfolio_history_payload,
    get_portfolio_payload,
    get_valuation_payload,
    get_watchlist_payload,
)
from core.valuation.constants import _CANDIDATE_FORMULA_VERSIONS
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用一个内存 FakeStore,每个测试刷新一份;
#    原先 `patch("web.services.X.load_funds", return_value=rows)` 的写法改为 `_funds(rows)`。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


@contextmanager
def _funds(rows):
    """把 STORE 的持仓临时换成 rows(与旧 patch(load_funds, return_value=rows) 同语义)。"""
    old_rows = STORE.funds
    STORE.funds = rows
    try:
        yield rows
    finally:
        STORE.funds = old_rows


def _fake_monitor_data():
    """一条估值+持仓混合的 result row(模拟 _estimate_fund 输出)+ 行情元信息。"""
    return {
        "results": [{
            "code": "600000", "name": "纳指基金", "est_rate": 0.5, "est_nav": 1.5075,
            "effective_date": "20260521", "est_source": "实时(海外)",
            "candidates": [{"method": "gsz", "rate": 0.5, "error_recent": 0.1}],
            "confidence": "medium", "region": "US", "is_today_real": True,
            "actual": {"nav": 1.5, "rate": 0.0, "date": "2026-05-08"},
            # —— v1.7.3 自动锚适配契约 ——
            "anchor_code": "usINX", "anchor_source": "keyword",
            "anchor_label": "纳指(标普近似)", "tracking_name": None,
            "adapt_status": "approximate",
            # —— 持仓维度(必须被剔除)——
            "shares": 100, "cost": 150, "market_val": 150,
            "daily_est_pnl": 0.75, "daily_actual_pnl": 0,
        }],
        "market_times": {"a_share": "15:00"},
        "cached": False, "server_elapsed_ms": 12.3,
    }


class TestValuationPayload:
    def test_projects_valuation_fields_drops_position(self):
        with patch("web.services.api_service.get_monitor_result", return_value=_fake_monitor_data()):
            payload = get_valuation_payload(STORE)
        assert len(payload["funds"]) == 1
        f = payload["funds"][0]
        # 估值维度保留
        assert f["code"] == "600000"
        assert f["est_rate"] == 0.5
        assert f["effective_date"] == "20260521"
        assert f["candidates"] == [{"method": "gsz", "rate": 0.5, "error_recent": 0.1}]
        assert f["confidence"] == "medium"
        assert f["actual"]["date"] == "2026-05-08"
        # 持仓维度剔除
        assert "shares" not in f
        assert "cost" not in f
        assert "market_val" not in f
        assert "daily_est_pnl" not in f
        # 元信息透出
        assert payload["market_times"] == {"a_share": "15:00"}
        assert payload["cached"] is False
        assert payload["server_elapsed_ms"] == 12.3

    def test_projects_anchor_adapt_fields(self):
        # v1.7.3:自动锚适配 5 字段透出到 /api/valuation(provenance 上浮契约)
        with patch("web.services.api_service.get_monitor_result", return_value=_fake_monitor_data()):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        assert f["anchor_code"] == "usINX"
        assert f["anchor_source"] == "keyword"
        assert f["anchor_label"] == "纳指(标普近似)"
        assert f["adapt_status"] == "approximate"
        assert "tracking_name" in f   # None 也要在(契约字段恒存)

    def test_projects_active_qdii_for_cross_border_non_index(self):
        # v1.12.17 #13:US 区域同属跨境;指数基金(含只写指数公司名的)不算主动
        cases = [
            ("华宝纳斯达克精选股票发起式(QDII)A", "US", True),
            ("易方达标普医疗保健人民币C", "US", False),
            ("广发全球精选股票(QDII)人民币A", "QDII", True),
            ("华安德国(DAX)联接(QDII)A", "QDII", False),
            ("民生加银港股通高股息C", "HK", False),
            ("兴全合宜混合A", "A", False),
        ]
        for name, region, expected in cases:
            data = _fake_monitor_data()
            data["results"][0].update({"name": name, "region": region})
            with patch("web.services.api_service.get_monitor_result", return_value=data):
                f = get_valuation_payload(STORE)["funds"][0]
            assert f["active_qdii"] is expected, name

    def test_official_rate_unusable_nulls_est_rate_and_raw(self):


        data = _fake_monitor_data()
        data["results"][0].update({"est_source": "官方", "est_rate": 0.0, "est_rate_raw": 0.0,
                                   "official_rate_unusable": True})
        with patch("web.services.api_service.get_monitor_result", return_value=data):
            f = get_valuation_payload(STORE)["funds"][0]
        assert f["official_rate_unusable"] is True and f["est_rate"] is None and f["est_rate_raw"] is None
        data = _fake_monitor_data()
        data["results"][0].update({"est_rate_raw": 0.4})
        with patch("web.services.api_service.get_monitor_result", return_value=data):
            f = get_valuation_payload(STORE)["funds"][0]
        assert f["official_rate_unusable"] is False and f["est_rate"] == 0.5 and f["est_rate_raw"] == 0.4

    def test_empty_results(self):
        with patch("web.services.api_service.get_monitor_result", return_value={"results": []}):
            payload = get_valuation_payload(STORE)
        assert payload["funds"] == []

    def test_missing_field_tolerated(self):
        # row 缺某估值字段 → 投影出 None,不抛(白名单 .get)。
        thin = {"results": [{"code": "000001", "name": "x"}], "cached": True}
        with patch("web.services.api_service.get_monitor_result", return_value=thin):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        assert f["code"] == "000001"
        assert f["est_rate"] is None and f["candidates"] is None


class TestValuationContractV13:
    """v1.3 P1:把"低误差估值台"产品承诺锁进契约。

    estimate.py 已经在算法层产出 candidates / confidence / fit_mae / error_history_n /
    est_rate_low/high;_VALUATION_FIELDS 白名单负责把它们透出到 /api/valuation 而不混进持仓维度。
    本组测试**只验白名单契约**,不验估值数学(那归 test_valuation_engine.py)。
    """

    # 用户面承诺:这些字段是估值台 UI 渲染候选源对比 / 误差解释 / 区间所必需。
    _REQUIRED = (
        "candidates", "confidence", "confidence_reason",
        "fit_mae", "error_history_n",
        "est_rate_low", "est_rate_high", "est_rate_band",
        "est_source", "anomaly", "region",
    )
    # 一旦混进 /api/valuation 等于:估值内核反向耦合到持仓应用层 + 前端两套口径打架。
    _FORBIDDEN = (
        "shares", "cost", "market_val", "total_cost",
        "pnl_rate", "pnl_amount", "weight_pct", "holding_days",
        "nav",  # actual.nav 是包在 actual 子对象里的,顶层 nav 是持仓字段
        "daily_est_pnl", "daily_actual_pnl",
    )

    def _row(self, **extra):
        """模拟带候选 / 误差带 / 持仓污染字段的完整 row。"""
        return {
            "code": "270042", "name": "广发纳指", "est_rate": 0.42, "est_nav": 1.501,
            "effective_date": "20260521", "est_source": "实时拟合(海外)",
            "candidates": [
                {"method": "fit", "rate": 0.42, "error_recent": 0.12},
                {"method": "gsz", "rate": 0.50, "error_recent": 0.30},
            ],
            "confidence": "medium", "confidence_reason": "fit MAE 0.12pp,n=18",
            "fit_mae": 0.12, "error_history_n": 18, "error_offset": 0.03,
            "est_rate_band": 0.45, "est_rate_band_source": "error_history_resid", "est_rate_band_n": 10,
            "est_rate_low": -0.03, "est_rate_high": 0.87,
            "est_rate_raw": 0.45, "fx_adjustment_pp": -0.05, "fx_pair": "USDCNY",
            "region": "QDII", "is_today_real": True, "est_time": "2026-05-21 12:30",
            "anomaly": False,
            "actual": {"nav": 1.5, "rate": 0.0, "date": "2026-05-20"},
            # 持仓维度污染 — 必须被剔除
            "shares": 100, "cost": 1.4, "total_cost": 140, "market_val": 150.1,
            "pnl_rate": 7.21, "pnl_amount": 10.1, "weight_pct": 30.5, "holding_days": 365,
            "nav": 1.5, "daily_est_pnl": 0.63, "daily_actual_pnl": 0.0,
            **extra,
        }

    def test_all_required_fields_present(self):
        """白名单字段必须无遗漏:估值台 UI 直接渲染候选 / 误差 / 置信度 / 区间。"""
        with patch("web.services.api_service.get_monitor_result",
                   return_value={"results": [self._row()], "market_times": {}, "cached": False}):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        for k in self._REQUIRED:
            assert k in f, f"白名单字段 {k} 必须存在(估值台 UI 依赖)"
        # 关键字段非 None(本测试 row 都填了)
        assert f["candidates"] and len(f["candidates"]) == 2
        assert f["confidence"] == "medium"
        assert f["confidence_reason"] == "fit MAE 0.12pp,n=18"
        assert f["fit_mae"] == 0.12 and f["error_history_n"] == 18
        assert f["est_rate_low"] == -0.03 and f["est_rate_high"] == 0.87

    def test_no_position_fields_leak(self):
        """持仓维度严禁混入估值 payload —— 内核去耦的产品边界。"""
        with patch("web.services.api_service.get_monitor_result",
                   return_value={"results": [self._row()], "market_times": {}, "cached": False}):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        for k in self._FORBIDDEN:
            assert k not in f, f"持仓字段 {k} 不得泄露到估值 payload"
        # actual.nav 是合法的(estuvation 自带的官方结算口径),不与顶层 nav 冲突
        assert f["actual"]["nav"] == 1.5

    def test_r2_not_exposed(self):
        """r2 兼容键已删除(2026-10 核实外部只读工具 Codex-FundAdvisor 不读该字段):
        白名单不含 r2,上游 row 即使带了值也不透出。"""
        with patch("web.services.api_service.get_monitor_result",
                   return_value={"results": [self._row(r2=0.9)], "market_times": {}, "cached": False}):
            payload = get_valuation_payload(STORE)
        assert "r2" not in payload["funds"][0]

    def test_qdii_alpha_risk_fields_present_even_when_confidence_not_low(self):
        """主动 QDII 即使 confidence=medium,仍透出 region/anomaly/fit_mae/est_rate_band,
        让 UI 能在不依赖 confidence='low' 时也判定是否给"白天估值仅供参考"提示。"""
        row = self._row(confidence="medium", anomaly=False, region="QDII", fit_mae=0.55)
        with patch("web.services.api_service.get_monitor_result",
                   return_value={"results": [row], "market_times": {}, "cached": False}):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        # alpha 风险信号字段:UI 依据这些任一就可触发提示,不仅看 confidence
        assert f["region"] == "QDII"
        assert f["anomaly"] is False  # 非 anomaly 也要透出值
        assert f["fit_mae"] == 0.55   # 大 MAE 也是 UI 提示触发条件
        assert f["est_rate_band"] == 0.45  # 区间宽度也是 alpha 风险信号


class TestSelectedCandidateV13:
    """v1.3.0:候选 winner 标记透出契约。

    estimate_one(core/engine/monitor.py)依据 est_source 给每个候选标 selected=True/False。
    本组测试只验"投影层把字段原样透出"(api_service 不该自己改写候选 dict),
    选择算法的正确性归 test_valuation_engine.py。
    (v1.16.0:混合权重 `weight` 随 hybrid 候选退役不再产出,引擎的候选行里没有这个键。)
    """

    def test_candidates_carry_selected_flag(self):
        """候选 dict 的 selected 字段经 _VALUATION_FIELDS 投影不丢失,且至多一个 selected=True。"""
        row = {
            "code": "000001", "name": "x", "est_source": "持仓穿透(海外)",
            "candidates": [
                {"method": "holding_top10", "rate": 0.5, "error_recent": 0.1, "selected": True},
                {"method": "fit", "rate": 0.3, "error_recent": 0.2, "selected": False},
            ],
        }
        with patch("web.services.api_service.get_monitor_result",
                   return_value={"results": [row], "market_times": {}, "cached": False}):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        cands = f["candidates"]
        # selected 字段必须保留
        assert all("selected" in c for c in cands), "候选 dict 必须含 selected 字段"
        # 至多一个 winner
        assert sum(1 for c in cands if c["selected"]) <= 1
        # 本 row 的 winner 是持仓穿透
        winners = [c for c in cands if c["selected"]]
        assert len(winners) == 1
        assert winners[0]["method"] == "holding_top10"
        assert all("weight" not in c for c in cands), "投影层不凭空补 weight 键"

    def test_no_selected_when_official_or_bond(self):
        """est_source='官方'/'均值' 没有候选 winner —— 投影后 candidates 空或 selected 全 False。"""
        row = {
            "code": "000001", "name": "x", "est_source": "官方",
            "candidates": [],
        }
        with patch("web.services.api_service.get_monitor_result",
                   return_value={"results": [row], "market_times": {}, "cached": False}):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        assert f["candidates"] == []

    def test_backward_compat_old_caches_no_selected_key(self):
        """老 row(无 selected/weight 字段)经投影仍合法 —— 前端 selected?: boolean 兼容缺省。"""
        row = {
            "code": "000001", "name": "x", "est_source": "实时",
            "candidates": [{"method": "gsz", "rate": 0.5, "error_recent": 0.1}],  # 老格式
        }
        with patch("web.services.api_service.get_monitor_result",
                   return_value={"results": [row], "market_times": {}, "cached": False}):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        # 老 row 透出后 candidates 字段仍存在(白名单不剥离),内部 dict 也不被改写
        assert f["candidates"] == [{"method": "gsz", "rate": 0.5, "error_recent": 0.1}]


class TestPortfolioPayload:
    def test_wraps_positions_and_summary(self):
        fake = {
            "positions": [{"code": "600000", "shares": 100, "market_val": 150, "pnl_rate": 1.2}],
            "total_market": 150, "total_cost": 148, "total_rate": 1.35,
            "holding_pnl_cost": 148, "holding_pnl_count": 1,
            "estimated_daily_pnl": 0.75, "estimated_daily_pnl_pct": 0.5068,
            "official_daily_pnl": 0.8, "official_daily_pnl_pct": 0.5405,
            "actual_daily_pnl": 0.8, "actual_daily_pnl_pct": 0.5405,
            "daily_pnl_error": -0.05, "daily_pnl_error_pct": -0.0338,
            # v1.6.0:覆盖率 4 计数也要在 fake 里给出,否则 get_portfolio_payload 投影后是 None
            "daily_pnl_official_count": 1, "daily_pnl_estimated_count": 0,
            "daily_pnl_missing_count": 0, "daily_pnl_error_matched_count": 1,
            # v1.6.39:pending 赎回中市值汇总,前端 SummaryBar 副标签用
            "pending_market": 25, "pending_count": 1,
            # v1.8.5:pending 申购在途汇总(对称赎回中市值)—— 必须在投影白名单里,否则
            #   /api/portfolio + /api/dashboard summary 拿不到 → 前端「申购在途」副标签永不显示。
            "pending_buy_market": 2000, "pending_buy_count": 2,
        }
        with patch("web.services.api_service.get_positions_result", return_value=fake):
            payload = get_portfolio_payload(STORE)
        assert payload["positions"] == fake["positions"]
        assert payload["summary"] == {
            "total_market": 150, "total_cost": 148, "total_rate": 1.35,
            "holding_pnl_cost": 148, "holding_pnl_count": 1,
            "estimated_daily_pnl": 0.75, "estimated_daily_pnl_pct": 0.5068,
            "official_daily_pnl": 0.8, "official_daily_pnl_pct": 0.5405,
            "actual_daily_pnl": 0.8, "actual_daily_pnl_pct": 0.5405,
            "daily_pnl_error": -0.05, "daily_pnl_error_pct": -0.0338,
            # v1.9.15:组合估值预览新字段同样是显式投影；fake 没给时透 None，
            # 证明老 get_positions_result 契约仍可兼容。
            "preview_daily_pnl": None, "preview_daily_pnl_pct": None,
            "preview_holding_pnl": None,
            "preview_sell_pnl": None, "preview_as_of": None,
            "preview_official_count": None, "preview_live_count": None,
            "preview_locked_count": None, "preview_estimate_count": None, "preview_pending_count": None,
            "preview_closed_count": None, "preview_missing_count": None,
            # 海外累计版:pending 行含在途场只数,fake 没给时同样透 None
            "preview_inflight_count": None,
            # v1.10.23:缺汇率参考态只数,同样是显式投影,fake 没给时透 None。
            "preview_reference_count": None,
            "daily_pnl_official_count": 1, "daily_pnl_estimated_count": 0,
            "daily_pnl_missing_count": 0, "daily_pnl_error_matched_count": 1,
            "pending_market": 25, "pending_count": 1,
            "pending_buy_market": 2000, "pending_buy_count": 2,
            # v1.15.3:待处理(结算失败)在途单列;fake 没给时透 None
            "failed_pending_count": None, "failed_pending_market": None,

            "booked_daily_pnl": None, "booked_daily_pnl_pct": None,
            "booked_date": None, "booked_count": None, "booked_missing_count": None,
            "booked_cleared_pnl": None,
        }

    def test_position_preview_decimal_is_json_number_at_http_boundary(self):
        fake = {
            "positions": [{
                "code": "600000",
                "preview_daily_pnl": Decimal("0.00"),
            }],
        }
        app.dependency_overrides[verify_session] = lambda: "test-user"
        app.dependency_overrides[current_user_store] = lambda: STORE
        try:
            with patch("web.services.api_service.get_positions_result", return_value=fake):
                response = TestClient(app).get("/api/portfolio")
        finally:
            app.dependency_overrides.pop(verify_session, None)
            app.dependency_overrides.pop(current_user_store, None)

        assert response.status_code == 200
        value = response.json()["positions"][0]["preview_daily_pnl"]
        assert isinstance(value, (int, float))
        assert not isinstance(value, str)


class TestWatchlistPayload:
    def test_light_fields_no_valuation(self):
        funds = [
            {"code": "600000", "name": "纳指基金", "shares": "100"},
            {"code": "000001", "name": "沪深300", "shares": "0"},
        ]
        cache = {"600000": {"strategy": {"algo_id": "INDEX", "desc": "纳指跟踪"}}}
        with _funds(funds), \
             patch("web.services.api_service.load_cache_readonly", return_value=cache):
            payload = get_watchlist_payload(STORE)
        f0, f1 = payload["funds"]
        assert f0["code"] == "600000" and f0["has_position"] is True
        assert f0["region"] == "US"             # "纳" → US
        assert f0["algo_id"] == "INDEX" and f0["desc"] == "纳指跟踪"
        assert f1["has_position"] is False       # shares 0
        assert f1["algo_id"] is None             # 无 strategy
        assert "est_rate" not in f0 and "candidates" not in f0   # 自选不带估值


class TestWatchlistMeta:
    """阶段5:自选清单透出 标签(自动+手动)/ 分组 / 定投。"""

    def test_tags_group_dca_surface(self):
        funds = [{
            "code": "161725", "name": "招商中证白酒指数", "shares": "100",
            "group": "核心仓", "dca": {"amount": 500, "freq": "monthly"},
            "user_tags": ["长期"],
        }]
        with _funds(funds), \
             patch("web.services.api_service.load_cache_readonly", return_value={}):
            payload = get_watchlist_payload(STORE)
        f = payload["funds"][0]
        assert "指数" in f["tags"]          # "中证/指数" → 自动标签
        assert "长期" in f["tags"]          # user_tags 合并
        assert f["group"] == "核心仓"
        assert f["dca"] == {"amount": 500, "freq": "monthly"}


class TestPortfolioHistoryPayload:
    """阶段5:收益曲线只读投影 + days 白名单。"""

    def test_passes_whitelisted_days(self):
        fake = [{"date": "2026-05-01", "market_val": 100, "total_cost": 90, "pnl_rate": 11.1, "fund_count": 1}]
        with patch("web.services.api_service.get_portfolio_history", return_value=fake) as m:
            p = get_portfolio_history_payload(days=90, store=STORE)
        assert p["days"] == 90 and p["history"] == fake
        m.assert_called_once_with(days=90, store=STORE)

    def test_invalid_days_defaults_365(self):
        with patch("web.services.api_service.get_portfolio_history", return_value=[]) as m:
            p = get_portfolio_history_payload(days=7, store=STORE)
        assert p["days"] == 365
        m.assert_called_once_with(days=365, store=STORE)


class TestDashboardPayload:
    """v1.0.1:首屏聚合 = valuation + portfolio + watchlist + 持仓低可信计数(口径=持仓内)。"""


    def test_aggregates_and_counts_held_low_confidence(self):
        monitor = {
            "results": [
                {"code": "270042", "name": "广发纳指", "adapt_status": "exact",
                 "est_source": "拟合", "confidence": "low", "region": "QDII"},
                {"code": "161725", "name": "招商白酒", "adapt_status": "low_confidence",
                 "est_source": "官方", "confidence": "low", "anomaly": False},
                {"code": "999999", "name": "未持仓低可信", "adapt_status": "exact",
                 "est_source": "拟合", "confidence": "low"},
            ],
            "market_times": {}, "cached": False, "server_elapsed_ms": 1.0,
        }
        positions = {
            "positions": [{"code": "270042", "market_val": 100}, {"code": "161725", "market_val": 200}],
            "total_market": 300, "total_cost": 280, "total_rate": 7.1,
        }
        funds = [{"code": "270042", "name": "广发纳指", "shares": "10"}]
        with patch("web.services.api_service.get_monitor_result", return_value=monitor), \
             patch("web.services.api_service.get_positions_result", return_value=positions), \
             _funds(funds), \
             patch("web.services.api_service.load_cache_readonly", return_value={}):
            payload = get_dashboard_payload(STORE)
        assert len(payload["valuation"]["funds"]) == 3
        assert len(payload["portfolio"]["positions"]) == 2
        assert payload["watchlist"]["funds"][0]["code"] == "270042"
        # 仅持仓内真模型低可信计入:270042(exact+model low)=1;
        # 161725 是生命周期「官方」(model N/A),999999 未持仓,都不计。
        assert payload["low_confidence_count"] == 1

    def test_anomaly_no_longer_counts_as_low(self):
        # v1.9.6 P2-3(拆义,原 counts_anomaly_as_low 语义反转):anomaly 是跨日行情变化量
        # (波动提示),不再计入 low_confidence_count —— 正常行情反转日不该让「低可信」计数暴涨。
        monitor = {"results": [{"code": "A", "name": "a", "confidence": "medium", "anomaly": True}], "market_times": {}}
        positions = {"positions": [{"code": "A", "market_val": 1}], "total_market": 1, "total_cost": 1, "total_rate": 0}
        with patch("web.services.api_service.get_monitor_result", return_value=monitor), \
             patch("web.services.api_service.get_positions_result", return_value=positions), \
             _funds([]), \
             patch("web.services.api_service.load_cache_readonly", return_value={}):
            payload = get_dashboard_payload(STORE)
        assert payload["low_confidence_count"] == 0


class TestFundAccuracyV14:
    """v1.4.0:/api/valuation funds[*].accuracy 单基金误差健康度投影契约。

    每只 fund 从 cache[code]['error_history'] 现算 mae/bias_recent_5 + last_error +
    worst_recent + sample_count;前端 DetailDrawer 展示。accuracy 块始终存在(无样本时
    字段为 null / 0),前端不需要 optional chaining。(组合层 valuation_accuracy 随 v1.12.62 删除。)
    """

    def _run(self, monitor_rows, cache):
        monitor = {"results": monitor_rows, "market_times": {}, "cached": False}
        with patch("web.services.api_service.get_monitor_result", return_value=monitor), \
             patch("web.services.api_service.load_cache_readonly", return_value=cache):
            return get_valuation_payload(STORE)

    def test_empty_history_returns_zero_block(self):
        """无 error_history 时 accuracy 块仍存在,字段全 null / 0(契约保证 shape 稳定)。"""
        payload = self._run([{"code": "A", "name": "A"}], cache={"A": {}})
        acc = payload["funds"][0]["accuracy"]
        assert acc == {
            "mae_recent_5": None, "bias_recent_5": None,
            "last_error": None, "worst_recent": 0, "sample_count": 0,
        }

    def test_cache_completely_missing_returns_zero_block(self):
        """cache 整个没条目(全新基金 / 抓数失败)也返回零块,不抛异常。"""
        payload = self._run([{"code": "NEW", "name": "新基金"}], cache={})
        acc = payload["funds"][0]["accuracy"]
        assert acc["sample_count"] == 0 and acc["last_error"] is None

    def test_recent_5_window_picks_top_by_date(self):
        """6+ 样本:窗口取近 5 个(date 降序);sample_count = 全部有效数。"""
        cache = {"A": {"error_history": [
            {"date": "2026-05-01", "diff": 0.5},
            {"date": "2026-05-02", "diff": 0.5},
            {"date": "2026-05-03", "diff": 0.5},
            {"date": "2026-05-04", "diff": 0.5},
            {"date": "2026-05-05", "diff": 0.5},
            {"date": "2026-05-10", "diff": 0.1},   # 最新,挤进近 5
        ]}}
        payload = self._run([{"code": "A", "name": "A"}], cache)
        acc = payload["funds"][0]["accuracy"]
        # 近 5 = 5-10, 5-05, 5-04, 5-03, 5-02 → [0.1, 0.5, 0.5, 0.5, 0.5]
        assert acc["sample_count"] == 6
        assert abs(acc["mae_recent_5"] - (0.1 + 0.5 * 4) / 5) < 1e-4
        assert acc["last_error"] == 0.1

    def test_last_error_sorts_by_date_not_append_order(self):
        """error_history 乱序时 last_error 取 date 最大的 diff,不是 hist[-1]。

        与 worst_count 同口径修正(见 test_worst_count_handles_unsorted_history)。
        """
        cache = {"A": {"error_history": [
            {"date": "2026-05-15", "diff": 1.2},   # 真"最新"
            {"date": "2026-05-10", "diff": 0.5},
            {"date": "2026-05-01", "diff": 0.1},   # hist[-1] 但日期最老
        ]}}
        payload = self._run([{"code": "A", "name": "A"}], cache)
        acc = payload["funds"][0]["accuracy"]
        assert acc["last_error"] == 1.2
        assert acc["sample_count"] == 3

    def test_worst_recent_counts_only_within_window(self):
        """worst_recent 只看近 5 窗口内 |diff| > 1.0,老的大误差不计(被新样本挤出窗口)。"""
        cache = {"A": {"error_history": [
            {"date": "2026-05-01", "diff": 3.0},   # 老 + 大误差,但不在近 5 → 不计
            {"date": "2026-05-02", "diff": 0.1},
            {"date": "2026-05-03", "diff": 0.1},
            {"date": "2026-05-04", "diff": 0.1},
            {"date": "2026-05-05", "diff": 0.1},
            {"date": "2026-05-06", "diff": 0.1},
            {"date": "2026-05-10", "diff": -1.5},  # 最新 + 大误差 → 计入
        ]}}
        payload = self._run([{"code": "A", "name": "A"}], cache)
        acc = payload["funds"][0]["accuracy"]
        # 近 5 = 5-10, 5-06, 5-05, 5-04, 5-03 → 只有 -1.5 是 |diff| > 1.0
        assert acc["worst_recent"] == 1
        assert acc["sample_count"] == 7

    def test_bad_samples_skipped(self):
        """非 dict / 缺 diff / 字符串 diff / NaN 都跳过,不污染分母与窗口。"""
        cache = {"A": {"error_history": [
            {"date": "2026-05-10", "diff": 0.4},
            None,                                       # 非 dict
            {"date": "2026-05-11", "diff": "bad"},      # 字符串
            {"date": "2026-05-12"},                     # 缺 diff
            {"date": "2026-05-13", "diff": float("nan")},  # 非有限
            {"date": "2026-05-14", "diff": 0.2},
        ]}}
        payload = self._run([{"code": "A", "name": "A"}], cache)
        acc = payload["funds"][0]["accuracy"]
        assert acc["sample_count"] == 2  # 只 0.4 / 0.2 入
        assert acc["mae_recent_5"] == 0.3
        assert acc["bias_recent_5"] == 0.3
        assert acc["last_error"] == 0.2  # 2026-05-14 最新有效

    def test_accuracy_block_on_every_fund_independent(self):
        """每只 fund 都带独立 accuracy 块,某只 cache 缺失不影响其他只。"""
        payload = self._run(
            monitor_rows=[
                {"code": "A", "name": "A"},
                {"code": "B", "name": "B"},  # cache 没 B
            ],
            cache={"A": {"error_history": [{"date": "2026-05-10", "diff": 0.5}]}},
        )
        for f in payload["funds"]:
            assert "accuracy" in f and isinstance(f["accuracy"], dict)
        assert payload["funds"][0]["accuracy"]["last_error"] == 0.5
        assert payload["funds"][0]["accuracy"]["sample_count"] == 1
        assert payload["funds"][1]["accuracy"]["last_error"] is None
        assert payload["funds"][1]["accuracy"]["sample_count"] == 0


class TestDashboardContractV14:
    """v1.4.0:/api/dashboard 主入口完整 shape 契约测试。

    锁住前端 useFundsData / FundCard / DetailDrawer / FundsSummaryBar 硬依赖的所有
    顶层 + 嵌套字段。后端改 payload 形状(改名 / 删字段)时必须同步改这里 —— 本类
    是"前端依赖字段"的单一权威来源(v1.3.0 review 反馈:哪些是硬依赖不明确,补此契约)。

    口径:只验 key 在 shape 里,不验数值正确(数值正确性归 TestValuation* 各类)。
    前端字段镜像见 frontend/src/api/types.ts::DashboardPayload。
    """

    # 完整 fixture:带候选 / 持仓字段 / cache history,验所有层投影正确
    def _run(self):
        row = {
            "code": "270042", "name": "广发纳指",
            "est_rate": 0.42, "est_nav": 1.501, "effective_date": "20260521",
            "est_source": "实时拟合(海外)",
            "est_rate_raw": 0.45, "error_offset": 0.03, "error_history_n": 18,
            "fit_mae": 0.12, "est_rate_band": 0.45,
            "est_rate_band_source": "error_history_resid", "est_rate_band_n": 10,
            "est_rate_low": -0.03, "est_rate_high": 0.87,
            "fx_adjustment_pp": -0.05, "fx_pair": "USDCNY",
            "region": "QDII", "is_today_real": True,
            "est_time": "2026-05-21 12:30", "anomaly": False,
            "confidence": "medium", "confidence_reason": "fit MAE 0.12pp",
            "candidates": [
                {"method": "fit", "rate": 0.42, "error_recent": 0.12,
                 "selected": True, "weight": None},
                {"method": "gsz", "rate": 0.50, "error_recent": 0.30,
                 "selected": False, "weight": None},
            ],
            "actual": {"nav": 1.5, "rate": 0.0, "date": "2026-05-20"},
        }
        monitor = {"results": [row], "market_times": {}, "cached": False,
                   "server_elapsed_ms": 12.3}
        positions = {
            "positions": [{
                "code": "270042", "name": "广发纳指", "shares": 100,
                "cost": 1.4, "nav": 1.5, "market_val": 150.1,
                "total_cost": 140, "pnl_rate": 7.21, "est_rate": 0.42,
                "holding_days": 365, "is_today_real": True,
                "pending": False, "tags": None, "weight_pct": 30.5,
                "estimated_daily_pnl": 0.75,
                "estimated_daily_pnl_pct": 0.5357,
                "estimated_daily_pnl_source": "实时拟合(海外)",
                "estimated_daily_pnl_time": "12:30",
                "official_daily_pnl": 0.8,
                "official_daily_pnl_pct": 0.5714,
                "official_daily_pnl_date": "2026-05-21",
                "official_daily_pnl_status": "confirmed_today",
                "official_nav_date": "2026-05-21",
                "daily_pnl_error": -0.05,
                "daily_pnl_error_pct": -0.0357,
                "pnl_est_confidence": "medium",
                "pnl_est_reason": "QDII Alpha 风险(白天估值仅供参考)",
            }],
            "total_market": 150.1, "total_cost": 140, "total_rate": 7.21,
            "estimated_daily_pnl": 0.75,
            "estimated_daily_pnl_pct": 0.5357,
            "official_daily_pnl": 0.8,
            "official_daily_pnl_pct": 0.5714,
            "daily_pnl_error": -0.05,
            "daily_pnl_error_pct": -0.0357,
            "daily_pnl_official_count": 1,
            "daily_pnl_estimated_count": 0,
            "daily_pnl_missing_count": 0,
            "daily_pnl_error_matched_count": 1,
        }
        cache = {"270042": {
            "error_history": [{"date": "2026-05-10", "diff": 0.3}],
            "strategy": {"algo_id": "qdii_fit", "desc": "QDII 海外拟合"},
        }}
        history = [{
            "date": "2026-05-21",
            "market_val": 150.1,
            "total_cost": 140,
            "pnl_rate": 7.21,
            "fund_count": 1,
        }]
        with patch("web.services.api_service.get_monitor_result", return_value=monitor), \
             patch("web.services.api_service.get_positions_result", return_value=positions), \
             _funds([
                {"code": "270042", "name": "广发纳指", "shares": 100,
                 "group": "", "dca": None}
             ]), \
             patch("web.services.api_service.load_cache_readonly", return_value=cache), \
             patch("web.services.api_service.get_portfolio_history", return_value=history):
            return get_dashboard_payload(STORE)

    # v1.6.7:portfolio_history 移出 dashboard 首屏 payload(前端不消费,改 /api/portfolio/history
    # 懒加载)。曾经的 _TOPLEVEL_KEYS 锁也对应剔除;_PORTFOLIO_HISTORY_KEYS 仍保留作为
    # /api/portfolio/history 独立端点的 shape 锁(TestPortfolioHistoryPayload 那边用)。
    _TOPLEVEL_KEYS = (
        "valuation", "portfolio", "watchlist", "low_confidence_count",
    )
    # v1.12.62:随前端误差诊断删除的四块,顶层不应再出现
    _REMOVED_TOPLEVEL_KEYS = (
        "valuation_quality", "valuation_accuracy", "anchor_adapt", "valuation_todo",
    )
    _FUND_KEYS = (
        "code", "name", "est_rate", "est_nav", "est_source",
        "confidence", "confidence_reason", "candidates", "anomaly",
        "region", "fit_mae", "error_history_n",
        "est_rate_low", "est_rate_high", "est_rate_band",
        "accuracy",   # v1.4.0 新增
    )
    _POSITION_KEYS = (
        "code", "name", "shares", "cost", "nav", "market_val",
        "total_cost", "pnl_rate", "est_rate", "weight_pct",
        "estimated_daily_pnl", "estimated_daily_pnl_pct",
        "estimated_daily_pnl_source", "estimated_daily_pnl_time",
        "official_daily_pnl", "official_daily_pnl_pct", "official_daily_pnl_date",
        "official_daily_pnl_status", "official_nav_date",
        "daily_pnl_error", "daily_pnl_error_pct",
        "pnl_est_confidence", "pnl_est_reason",
    )
    _PORTFOLIO_SUMMARY_KEYS = (
        "total_market", "total_cost", "total_rate",
        "estimated_daily_pnl", "estimated_daily_pnl_pct",
        "official_daily_pnl", "official_daily_pnl_pct",
        "actual_daily_pnl", "actual_daily_pnl_pct",
        "daily_pnl_error", "daily_pnl_error_pct",
        "daily_pnl_official_count", "daily_pnl_estimated_count",
        "daily_pnl_missing_count", "daily_pnl_error_matched_count",
    )
    # v1.10.17(T52):watchlist 行带申购在途笔数 / 金额(零份额自选也有)
    _WATCHLIST_KEYS = ("code", "name", "region", "has_position", "algo_id",
                       "pending_buy_count", "pending_buy_amount")
    _PORTFOLIO_HISTORY_KEYS = ("date", "market_val", "total_cost", "pnl_rate", "fund_count")
    _ACCURACY_BLOCK_KEYS = (
        "mae_recent_5", "bias_recent_5", "last_error",
        "worst_recent", "sample_count",
    )
    _CANDIDATE_KEYS = ("method", "rate", "error_recent", "selected")

    def test_top_level_shape(self):
        """dashboard 顶层 key 必到位:valuation / portfolio / watchlist + low_confidence_count;
        v1.12.62 删除的 valuation_quality / valuation_accuracy / anchor_adapt / valuation_todo 不再返回。

        v1.6.7:portfolio_history 不再默认返回,移出顶层断言。"""
        payload = self._run()
        for k in self._TOPLEVEL_KEYS:
            assert k in payload, f"dashboard 顶层缺 {k}(前端 useFundsData 依赖)"
        assert "funds" in payload["valuation"]
        assert "positions" in payload["portfolio"]
        # v1.6.7:portfolio_history 已剔除,断言反向验证(顶层不应有此 key,避免回退)
        assert "portfolio_history" not in payload, (
            "portfolio_history 不应再在 dashboard 首屏 payload(走 /api/portfolio/history 懒加载)"
        )
        assert "funds" in payload["watchlist"]
        for k in self._REMOVED_TOPLEVEL_KEYS:
            assert k not in payload, f"已删除的诊断块仍在 dashboard 顶层: {k}"

    def test_fund_row_shape(self):
        """funds[*] 前端硬依赖字段:估值 / 候选 / 置信度 / 区间 / 区域 / v1.4.0 accuracy 块。"""
        payload = self._run()
        f = payload["valuation"]["funds"][0]
        for k in self._FUND_KEYS:
            assert k in f, f"fund 行缺 {k}(前端 DetailDrawer / FundCard 依赖)"

    def test_fund_accuracy_block_shape(self):
        """v1.4.0:funds[*].accuracy 固定 5 字段契约,DetailDrawer 直接 destructure 读。"""
        payload = self._run()
        acc = payload["valuation"]["funds"][0]["accuracy"]
        assert isinstance(acc, dict)
        for k in self._ACCURACY_BLOCK_KEYS:
            assert k in acc, f"accuracy 块缺 {k}(前端误差健康度展示依赖)"

    def test_position_row_shape(self):
        """positions[*] 前端持仓表硬依赖:shares/cost/nav/market_val/pnl_rate/weight_pct/..."""
        payload = self._run()
        p = payload["portfolio"]["positions"][0]
        for k in self._POSITION_KEYS:
            assert k in p, f"position 行缺 {k}(前端持仓表依赖)"

    def test_portfolio_summary_shape(self):
        """portfolio.summary 锁住组合级 total + daily pnl 汇总字段,首页 SummaryBar 直接读。"""
        payload = self._run()
        s = payload["portfolio"]["summary"]
        for k in self._PORTFOLIO_SUMMARY_KEYS:
            assert k in s, f"portfolio.summary 缺 {k}(前端 SummaryBar 依赖)"

    def test_watchlist_row_shape(self):
        """watchlist[*] 前端列表骨架硬依赖:code/name/region/has_position/algo_id。"""
        payload = self._run()
        w = payload["watchlist"]["funds"][0]
        for k in self._WATCHLIST_KEYS:
            assert k in w, f"watchlist 行缺 {k}(前端列表骨架依赖)"

    def test_portfolio_history_row_shape_via_standalone_endpoint(self):
        """portfolio_history.history[*] 资产快照兼容契约:date / market_val / total_cost /
        pnl_rate / fund_count。

        v1.6.7:dashboard 不再带 portfolio_history,row shape 改通过
        /api/portfolio/history 独立端点验证(收益日历与兼容消费仍走这个端点)。
        """
        fake = [{"date": "2026-05-21", "market_val": 150.1, "total_cost": 140,
                 "pnl_rate": 7.21, "fund_count": 1}]
        with patch("web.services.api_service.get_portfolio_history", return_value=fake):
            p = get_portfolio_history_payload(days=90, store=STORE)
        h = p["history"][0]
        for k in self._PORTFOLIO_HISTORY_KEYS:
            assert k in h, f"portfolio_history 行缺 {k}(资产快照兼容契约)"


    def test_candidate_row_shape(self):
        """candidates[*] 前端候选源对比表硬依赖:method / rate / error_recent / selected。
        weight / win_rate_recent / sample_n 是 optional(老 cache 没这些字段不该挂)。"""
        payload = self._run()
        c = payload["valuation"]["funds"][0]["candidates"][0]
        for k in self._CANDIDATE_KEYS:
            assert k in c, f"candidate 缺 {k}(DetailDrawer 候选源对比表依赖)"

    def test_daily_pnl_coverage_identity(self):
        """v1.6.1:dashboard summary 覆盖率四档**互斥恒等式** —— official + estimated +
        missing 必须等于 positions 总数,否则前端 SummaryBar "今日收益覆盖" 行的总数对不上。

        底层 _aggregate_summary_daily_pnl 已被 TestDailyPnlV15.test_summary_coverage_counts_*
        覆盖,但 dashboard 这一层是最终 payload —— 也要锁,防 api_service.py 投影层不慎过滤
        或重命名计数键(v1.5 review 第二轮就丢过 4 个计数,直到 whitelist 补齐才修)。
        """
        payload = self._run()
        s = payload["portfolio"]["summary"]
        positions = payload["portfolio"]["positions"]
        coverage_sum = (
            s["daily_pnl_official_count"]
            + s["daily_pnl_estimated_count"]
            + s["daily_pnl_missing_count"]
        )
        assert coverage_sum == len(positions), (
            f"覆盖率三档(official={s['daily_pnl_official_count']} + "
            f"estimated={s['daily_pnl_estimated_count']} + "
            f"missing={s['daily_pnl_missing_count']} = {coverage_sum}) "
            f"≠ 持仓总数({len(positions)})—— 互斥恒等式违反"
        )
        # error_matched_count 必须 ≤ official_count (∩ estimated_count) 上界,
        # 即两者都有的子集 — 不能超过任一端的计数
        assert s["daily_pnl_error_matched_count"] <= s["daily_pnl_official_count"]
        assert s["daily_pnl_error_matched_count"] <= (
            s["daily_pnl_official_count"] + s["daily_pnl_estimated_count"]
        )


class TestDashboardRouteV16:
    """v1.6.1:/api/dashboard 真实 HTTP 路由级契约测试。

    TestDashboardContractV14 在 service 层直接调 get_dashboard_payload(STORE) 拿 dict,这一层
    是真 FastAPI TestClient + JSON 序列化 + 鉴权 dep override。捕获 service 层测不到的:
    - 路由实际挂在 /api/dashboard(而不是改名 / 拆路由没人发现 → 前端 404)
    - JSON 序列化保留 4 个 count(int)/ status(str)/ nav_date(str|null)
    - verify_session dep 真的在 / 后挡未登录(失败时 401)

    auth:用 app.dependency_overrides 替掉 verify_session(返 dummy user),
          这是 FastAPI 推荐的测试 pattern,不动 session 存储。
    data:patch 服务层函数(同 TestDashboardContractV14),不触发 monitor / 网络。
    """

    @classmethod
    def setup_class(cls):
        # 路由用 Depends(verify_session) 守门,override 直接放行(返 dummy user)
        app.dependency_overrides[verify_session] = lambda: "test-user"
        # v1.9.0:store 依赖压回 None → service 走 legacy 全局路径,类内 patch 的
        # load_funds/get_monitor_result 继续生效(不读真实 data/users/)
        app.dependency_overrides[current_user_store] = lambda: STORE
        cls.client = TestClient(app)

    @classmethod
    def teardown_class(cls):
        # 别污染其他测试 class(TestSpaRoutes 等也跑 TestClient(app))
        app.dependency_overrides.pop(verify_session, None)
        app.dependency_overrides.pop(current_user_store, None)

    def _fake_payload(self):
        """复用 TestDashboardContractV14 的 fixture 模式 —— 1 持仓 confirmed_today。"""
        row = {
            "code": "270042", "name": "广发纳指",
            "est_rate": 0.42, "est_nav": 1.501, "effective_date": "20260521",
            "est_source": "实时拟合(海外)",
            "est_rate_raw": 0.45, "error_offset": 0.03, "error_history_n": 18,
            "fit_mae": 0.12, "est_rate_band": 0.45,
            "est_rate_band_source": "error_history_resid", "est_rate_band_n": 10,
            "est_rate_low": -0.03, "est_rate_high": 0.87,
            "fx_adjustment_pp": -0.05, "fx_pair": "USDCNY",
            "region": "QDII", "is_today_real": True,
            "est_time": "2026-05-21 12:30", "anomaly": False,
            "confidence": "medium", "confidence_reason": "fit MAE 0.12pp",
            "candidates": [],
            "actual": {"nav": 1.5, "rate": 0.0, "date": "2026-05-20"},
        }
        monitor = {"results": [row], "market_times": {}, "cached": False,
                   "server_elapsed_ms": 12.3}
        positions = {
            "positions": [{
                "code": "270042", "name": "广发纳指", "shares": 100,
                "cost": 1.4, "nav": 1.5, "market_val": 150.1,
                "total_cost": 140, "pnl_rate": 7.21, "est_rate": 0.42,
                "holding_days": 365, "is_today_real": True,
                "pending": False, "tags": None, "weight_pct": 30.5,
                "estimated_daily_pnl": 0.75,
                "estimated_daily_pnl_pct": 0.5357,
                "estimated_daily_pnl_source": "实时拟合(海外)",
                "estimated_daily_pnl_time": "12:30",
                "official_daily_pnl": 0.8,
                "official_daily_pnl_pct": 0.5714,
                "official_daily_pnl_date": "2026-05-21",
                "official_daily_pnl_status": "confirmed_today",
                "official_nav_date": "2026-05-21",
                "daily_pnl_error": -0.05,
                "daily_pnl_error_pct": -0.0357,
                "pnl_est_confidence": "medium",
                "pnl_est_reason": "QDII Alpha 风险(白天估值仅供参考)",
            }],
            "total_market": 150.1, "total_cost": 140, "total_rate": 7.21,
            "estimated_daily_pnl": 0.75,
            "estimated_daily_pnl_pct": 0.5357,
            "official_daily_pnl": 0.8,
            "official_daily_pnl_pct": 0.5714,
            "daily_pnl_error": -0.05,
            "daily_pnl_error_pct": -0.0357,
            "daily_pnl_official_count": 1,
            "daily_pnl_estimated_count": 0,
            "daily_pnl_missing_count": 0,
            "daily_pnl_error_matched_count": 1,
        }
        cache = {"270042": {"error_history": [], "strategy": {"algo_id": "qdii_fit"}}}
        history = [{"date": "2026-05-21", "market_val": 150.1, "total_cost": 140,
                    "pnl_rate": 7.21, "fund_count": 1}]
        return monitor, positions, cache, history

    def _hit(self):
        monitor, positions, cache, history = self._fake_payload()
        with patch("web.services.api_service.get_monitor_result", return_value=monitor), \
             patch("web.services.api_service.get_positions_result", return_value=positions), \
             _funds([
                 {"code": "270042", "name": "广发纳指", "shares": 100,
                  "group": "", "dca": None}
             ]), \
             patch("web.services.api_service.load_cache_readonly", return_value=cache), \
             patch("web.services.api_service.get_portfolio_history", return_value=history):
            return self.client.get("/api/dashboard")

    def test_dashboard_route_returns_200(self):
        """路由必须挂在 /api/dashboard,且经 verify_session 后 200 返 JSON。"""
        r = self._hit()
        assert r.status_code == 200
        assert "application/json" in r.headers["content-type"]

    def test_dashboard_route_summary_has_4_counts(self):
        """v1.6.0 4 个 count 必须经 JSON 序列化后仍在 portfolio.summary 里。
        (api_service 投影层若未把这些字段加进白名单,JSON 里就会缺 —— v1.5 review
        第二轮的真实事故。)"""
        payload = self._hit().json()
        s = payload["portfolio"]["summary"]
        for k in (
            "daily_pnl_official_count",
            "daily_pnl_estimated_count",
            "daily_pnl_missing_count",
            "daily_pnl_error_matched_count",
        ):
            assert k in s, f"summary 缺 {k}(投影层白名单或 dataclass 未透出)"
            assert isinstance(s[k], int), f"{k} 应为 int,实际 {type(s[k])}"

    def test_dashboard_route_positions_have_status_and_nav_date(self):
        """v1.6.0 status / nav_date 必须经 JSON 序列化后仍在 positions[*] 里。"""
        payload = self._hit().json()
        p0 = payload["portfolio"]["positions"][0]
        assert "official_daily_pnl_status" in p0
        assert p0["official_daily_pnl_status"] in ("confirmed_today", "stale", "missing")
        assert "official_nav_date" in p0  # null 也算"在"(JSON 序列化保留 key)

    def test_dashboard_route_coverage_identity_holds_via_http(self):
        """HTTP 路由级再锁一次互斥恒等式 —— 与 service 层 test_daily_pnl_coverage_identity
        重复但必要:JSON 序列化 / FastAPI response model / Pydantic 若哪天加 alias,可能在
        service 层测过但 HTTP 层就丢字段(实测过 v1.5 white-list 问题)。"""
        payload = self._hit().json()
        s = payload["portfolio"]["summary"]
        positions = payload["portfolio"]["positions"]
        assert (
            s["daily_pnl_official_count"]
            + s["daily_pnl_estimated_count"]
            + s["daily_pnl_missing_count"]
        ) == len(positions)


class TestDailyPnlV15:
    """v1.5.0:positions[] 11 daily pnl 字段 + summary 6 聚合字段契约。

    核心机制:intraday_pnl_snapshot 在 monitor is_today_real==True 时被覆盖写,False
    不动 —— 官方公布后(is_today_real=False)读 snapshot 仍能拿到盘中最后值,实现
    "estimated_daily_pnl 不被 official 覆盖"的用户要求。

    9 场景覆盖(user spec):
    - est_nav / est_rate fallback 算 estimated_daily_pnl
    - actual.nav / actual.rate fallback 算 official_daily_pnl
    - 官方公布后 estimated_daily_pnl 仍保留(snapshot frozen)
    - daily_pnl_error = estimated - official 正确
    - 缺估值返回 null + reason
    - is_today_real=false 低可信或 null
    - 多持仓组合 summary 汇总
    """
    from decimal import Decimal as _D  # noqa:N815 — 类作用域 alias 防 staticmethod 包装麻烦

    def _call(self, *, cache_entry, row=None, today="20260526",
              shares=100, nav="1.5", market_val=150.0, total_cost=140.0, code="A", name=None,
              item=None):
        """便捷构造:把单只持仓的输入打成 _compute_position_daily_pnl 参数。"""
        cache = {code: cache_entry}
        return _compute_position_daily_pnl(
            code, cache, row or {}, today,
            self._D(shares), self._D(nav), self._D(str(market_val)), self._D(str(total_cost)),
            name=name, item=item,
        )

    # ---- 场景 1:est_nav 正常计算 estimated_daily_pnl ----
    def test_estimated_pnl_uses_est_nav_from_snapshot(self):
        """snapshot 提供 daily_est_pnl(monitor 写时是 shares*act_nav*rate/100)→ 直接用。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "est_source": "实时拟合(海外)", "est_time": "15:00",
                "daily_est_pnl": "0.75",
            },
            "actual": {"nav": "1.5", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True})
        assert r["estimated_daily_pnl"] == 0.75
        assert r["estimated_daily_pnl_source"] == "实时拟合(海外)"
        assert r["estimated_daily_pnl_time"] == "15:00"

    # ---- 场景 2:est_rate fallback(无 est_nav)→ market_val * rate / 100 ----
    def test_estimated_pnl_falls_back_to_rate_when_no_est_nav(self):
        """snapshot.est_nav='' + 无 daily_est_pnl 时,用 market_val * est_rate / 100。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "",
                "est_source": "实时", "daily_est_pnl": "",
            },
            "actual": {"nav": "1.5", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True}, market_val=150.0)
        # 150.0 * 0.5 / 100 = 0.75
        assert abs(r["estimated_daily_pnl"] - 0.75) < 1e-9

    # ---- 场景 3:actual.nav 算 official_daily_pnl ----
    def test_official_pnl_uses_actual_nav_vs_base_nav(self):
        """shares * (actual.nav - actual.base_nav) = 今日 vs 昨日实际涨跌。"""
        r = self._call(cache_entry={
            "actual": {"nav": "1.503", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True})
        # 100 * (1.503 - 1.495) = 0.8
        assert abs(r["official_daily_pnl"] - 0.8) < 1e-9
        assert r["official_daily_pnl_date"] == "2026-05-26"

    def test_official_pnl_uses_nav_date_shares_for_same_day_buy(self):
        """D 日即时买入按 D 日净值成交，不应白得 D 日涨跌。"""
        item = {
            "code": "A", "shares": "150", "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": "2026-01-01", "shares": "100", "nav": "1"},
                {"type": "buy", "date": "2026-05-26", "shares": "50", "nav": "1.01"},
            ],
        }
        r = self._call(
            cache_entry={"actual": {
                "nav": "1.01", "base_nav": "1.00", "rate": "1.00", "date": "2026-05-26",
            }},
            row={"is_today_real": True}, shares=150, nav="1.01", market_val=151.5,
            item=item,
        )
        assert r["official_daily_pnl"] == 1.0

    def test_official_pnl_restores_after_cutoff_sell_shares_for_today(self):
        """15:00 后卖单归下一交易日，今日官净仍属于卖出前全部份额。"""
        item = {
            "code": "A", "shares": "70", "created": "2026-01-01",
            "history": [{"type": "buy", "date": "2026-01-01", "shares": "100", "nav": "1"}],
            "pending_sells": [{
                "sell_date": "2026-05-27", "sell_shares": "30", "old_shares": "100",
            }],
        }
        r = self._call(
            cache_entry={"actual": {
                "nav": "1.01", "base_nav": "1.00", "rate": "1.00", "date": "2026-05-26",
            }},
            row={"is_today_real": True}, shares=70, nav="1.01", market_val=70.7,
            item=item,
        )
        assert r["official_daily_pnl"] == 1.0

    def test_live_estimate_restores_shares_sold_for_next_trade_day(self):
        """当晚官净未出时，15:00 后卖单也不能让今日预估少算。"""
        item = {
            "code": "A", "shares": "70", "created": "2026-01-01",
            "history": [{"type": "buy", "date": "2026-01-01", "shares": "100", "nav": "1"}],
            "pending_sells": [{
                "sell_date": "2026-05-27", "sell_shares": "30", "old_shares": "100",
            }],
        }
        r = self._call(
            cache_entry={"actual": {
                "nav": "1.00", "base_nav": "0.99", "rate": "1.01", "date": "2026-05-25",
            }},
            row={"is_today_real": True, "est_rate": "1.00"},
            shares=70, nav="1.00", market_val=70, item=item,
        )
        assert r["estimated_daily_pnl"] == 1.0

    def test_official_pnl_uses_reinvested_rate_on_ex_dividend_day(self):
        """单位净值除权下跌时，行内收益与入账头条同用复权涨幅。"""
        item = {
            "code": "A", "shares": "100", "created": "2026-01-01",
            "history": [{"type": "buy", "date": "2026-01-01", "shares": "100", "nav": "1"}],
        }
        r = self._call(
            cache_entry={"actual": {
                "nav": "0.91", "base_nav": "1.00", "rate": "1.00", "date": "2026-05-26",
            }},
            row={"is_today_real": True}, shares=100, nav="0.91", market_val=91,
            item=item,
        )
        assert r["official_daily_pnl"] == 1.0

    # ---- 场景 4:actual.rate fallback(无 base_nav)→ market_val * rate / 100 ----
    def test_official_pnl_falls_back_to_actual_rate(self):
        """actual.base_nav 缺时,退到 market_val * actual.rate / 100。"""
        r = self._call(cache_entry={
            "actual": {"nav": "1.503", "rate": 0.53, "date": "2026-05-26"},  # 无 base_nav
        }, row={"is_today_real": True}, market_val=150.3)
        # 150.3 * 0.53 / 100 ≈ 0.7966
        assert abs(r["official_daily_pnl"] - 0.7966) < 1e-3

    # ---- 场景 5:官方公布后 estimated_daily_pnl 仍保留(核心需求) ----
    def test_snapshot_preserves_estimated_pnl_across_official_transition(self):
        """is_today_real=False(官方公布后 echo 路径)但 snapshot.date == today → 用 snapshot frozen 值。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "est_source": "实时拟合", "daily_est_pnl": "0.75",
            },
            "actual": {"nav": "1.503", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": False, "est_source": "官方"})
        # snapshot frozen 0.75
        assert r["estimated_daily_pnl"] == 0.75
        # official 同时算
        assert abs(r["official_daily_pnl"] - 0.8) < 1e-9

    # ---- 场景 6:daily_pnl_error 正确 ----
    def test_daily_pnl_error_equals_estimated_minus_official(self):
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "daily_est_pnl": "0.75",
            },
            "actual": {"nav": "1.503", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True})
        # 0.75 - 0.8 = -0.05
        assert abs(r["daily_pnl_error"] - (-0.05)) < 1e-9

    # ---- 场景 7:缺估值返回 null + reason ----
    def test_missing_estimate_returns_null_with_reason(self):
        """无 snapshot + is_today_real=False → estimated_daily_pnl=None,reason="今日无实时估值"。"""
        r = self._call(cache_entry={
            "actual": {"nav": "1.5", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": False})
        assert r["estimated_daily_pnl"] is None
        assert r["pnl_est_confidence"] is None
        assert r["pnl_est_reason"] == "今日无实时估值"
        assert r["daily_pnl_error"] is None  # est 为 None 时 error 也 None

    # ---- 场景 8:is_today_real=false 但有 snapshot → confidence 依据 row confidence_low
    #      (v1.9.6 P2-3 拆义:anomaly 不再降收益质量)----
    def test_low_confidence_marks_high_risk_estimate(self):
        """row.confidence='low' + 有 est_pnl → confidence='low' + 透出 reason。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "daily_est_pnl": "0.75",
            },
            "actual": {"nav": "1.5", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True, "confidence": "low",
                "confidence_reason": "样本不足或异常"})
        assert r["estimated_daily_pnl"] == 0.75  # 值仍展示
        assert r["pnl_est_confidence"] == "low"
        assert "样本" in r["pnl_est_reason"] or "异常" in r["pnl_est_reason"]

    def test_qdii_alpha_marks_medium_confidence(self):
        """QDII region + fit_mae>0.5 → confidence='medium' + reason='QDII Alpha 风险'。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "daily_est_pnl": "0.75",
            },
            "actual": {"nav": "1.5", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True, "region": "QDII", "fit_mae": 0.6,
                "error_history_n": 20})
        assert r["pnl_est_confidence"] == "medium"
        assert "QDII" in r["pnl_est_reason"]

    def test_qdii_alpha_covers_us_active_but_not_index_funds(self):
        """v1.12.17 #13:美股区域的主动基金同样判 QDII Alpha;指数基金不套,落回样本 / 有效估值档。"""
        entry = {
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "daily_est_pnl": "0.75",
            },
            "actual": {"nav": "1.5", "base_nav": "1.495", "date": "2026-05-26"},
        }
        base = {"is_today_real": True, "region": "US", "fit_mae": 0.6, "error_history_n": 20}
        r = self._call(cache_entry=entry, row={**base, "name": "华宝纳斯达克精选股票发起式(QDII)A"})
        assert (r["pnl_est_confidence"], r["pnl_est_reason"]) == ("medium", "QDII Alpha 风险(白天估值仅供参考)")
        r = self._call(cache_entry=entry, row=base, name="华宝纳斯达克精选股票发起式(QDII)A")
        assert r["pnl_est_reason"] == "QDII Alpha 风险(白天估值仅供参考)"
        for name, region in (("易方达标普医疗保健人民币C", "US"), ("华安德国(DAX)联接(QDII)A", "QDII")):
            r = self._call(cache_entry=entry, row={**base, "region": region, "name": name})
            assert (r["pnl_est_confidence"], r["pnl_est_reason"]) == ("high", "有效盘中估值"), name

    # ---- 场景 9:多持仓 summary 汇总(codex review P2 fix:error 用 per-position 求和) ----
    def test_summary_aggregates_estimated_official_error_across_positions(self):
        """3 只持仓:2 只 est+official 都齐(自带 daily_pnl_error),1 只缺 est →
        summary est/official 累加非 None,error 只累加 per-position 非 None。"""
        positions = [
            # A: 完整,err = 0.75 - 0.80 = -0.05
            {"estimated_daily_pnl": 0.75, "official_daily_pnl": 0.80,
             "daily_pnl_error": -0.05},
            # B: 完整,err = 1.20 - 1.15 = 0.05
            {"estimated_daily_pnl": 1.20, "official_daily_pnl": 1.15,
             "daily_pnl_error": 0.05},
            # C: 缺 est → daily_pnl_error 自动 None,不入 error 聚合
            {"estimated_daily_pnl": None, "official_daily_pnl": 0.30,
             "daily_pnl_error": None},
        ]
        total_cost = self._D("500")
        s = _aggregate_summary_daily_pnl(positions, total_cost)
        # est 累加 = 0.75 + 1.20 = 1.95(C 跳过)
        assert abs(s["estimated_daily_pnl"] - 1.95) < 1e-9
        # official 累加 = 0.80 + 1.15 + 0.30 = 2.25
        assert abs(s["official_daily_pnl"] - 2.25) < 1e-9
        # error 累加 per-position = -0.05 + 0.05 = 0.0(P2 fix:不是 est_total-official_total=-0.30)
        assert abs(s["daily_pnl_error"] - 0.0) < 1e-9
        # actual = official 优先,否则 estimated;三只都有贡献时给完整组合口径。
        assert abs(s["actual_daily_pnl"] - 2.25) < 1e-9
        assert abs(s["estimated_daily_pnl_pct"] - 0.39) < 1e-3
        assert abs(s["official_daily_pnl_pct"] - 0.45) < 1e-3
        assert abs(s["actual_daily_pnl_pct"] - 0.45) < 1e-3
        assert abs(s["daily_pnl_error_pct"] - 0.0) < 1e-3

    # ---- codex review P1 fix:actual.date != today 时 official_pnl=None ----
    # v1.6.60 更新:A 股(默认 region)有今日 snapshot → 显示今日盘中预估;official_pnl 仍 None
    def test_official_pnl_skipped_when_actual_date_is_stale(self):
        """官方未公布前 act 还是 T-1 数据(act.date=2026-05-25 而 today=20260526):
        - v1.5.0 P1 契约保留:official_daily_pnl 必须 None,不能把昨日涨跌当今日确认
        - v1.6.60 口径:A 股(row 无 region/name → 默认 A)有今日 snapshot(is_today_real=True
          + snapshot.date=today)→ 走 snapshot 显示今日盘中预估 0.75,**不** echo 昨日。
          (v1.6.59 曾一刀切 echo 成 0.5;v1.6.60 纠回 A 股交易时段显示今日,见 _should_echo_yesterday)
        """
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "daily_est_pnl": "0.75",
            },
            # act.date = 昨天(2026-05-25),today_ymd 是 20260526
            "actual": {"nav": "1.5", "base_nav": "1.495", "rate": 0.33,
                       "date": "2026-05-25"},
        }, row={"is_today_real": True}, today="20260526")
        # v1.6.60:A 股有今日 snapshot → locked_intraday,显示今日盘中预估 0.75(非 echo 的 0.5)
        assert abs(r["estimated_daily_pnl"] - 0.75) < 1e-9
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        # official_daily_pnl + date 都必须 None —— P1 fix 的核心断言(v1.5.0 契约保留)
        assert r["official_daily_pnl"] is None
        assert r["official_daily_pnl_date"] is None
        # daily_pnl_error 也 None(est 在 + official 不在 → 无可比)
        assert r["daily_pnl_error"] is None
        assert r["daily_pnl_error_pct"] is None

    def test_official_pnl_includes_when_actual_date_matches_today(self):
        """对照:act.date == today 时 official_pnl 正常算(防 P1 fix 把所有 official 都误杀)。"""
        r = self._call(cache_entry={
            "actual": {"nav": "1.503", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True}, today="20260526")
        # act.date 匹配 today → official 应算出来
        assert r["official_daily_pnl"] is not None
        assert r["official_daily_pnl_date"] == "2026-05-26"

    def test_locked_snapshot_keeps_stored_amount_after_actual_nav_advances(self):
        """官净公布后 nav 基准已前进，锁定预估仍应保留盘中冻结金额。"""
        item = {
            "code": "A", "shares": "1000", "created": "2026-01-01",
            "history": [{"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"}],
        }
        r = self._call(
            cache_entry={
                "intraday_pnl_snapshot": {
                    "date": "20260526", "est_nav": "1.015", "daily_est_pnl": "15",
                    "est_source": "实时", "est_time": "15:00",
                },
                "actual": {
                    "nav": "1.02", "base_nav": "1.00", "rate": "2.00", "date": "2026-05-26",
                },
            },
            row={"is_today_real": False, "est_source": "官方"},
            shares=1000, nav="1.02", market_val=1020, item=item,
        )
        assert r["estimated_daily_pnl"] == 15.0

    def test_locked_snapshot_keeps_stored_amount_when_asof_shares_unavailable(self):
        item = {
            "code": "A", "shares": "400", "created": "2026-01-01",
            "history": "broken", "pending_sells": [],
        }
        r = self._call(
            cache_entry={
                "intraday_pnl_snapshot": {
                    "date": "20260526", "est_rate": "1", "daily_est_pnl": "10",
                    "est_source": "实时", "est_time": "15:00",
                },
                "actual": {"nav": "1", "base_nav": "0.99", "date": "2026-05-25"},
            },
            row={"is_today_real": True}, shares=400, nav="1", market_val=400, item=item,
        )
        assert r["estimated_daily_pnl"] == 10.0
        assert r["_estimated_pnl_asof"] is False

    def test_locked_snapshot_monitor_basis_skips_sell_without_nav(self):
        item = {
            "code": "A", "shares": "400", "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"},
                {"type": "sell", "date": "2026-05-26", "shares": "600"},
            ],
            "pending_sells": [],
        }
        r = self._call(
            cache_entry={
                "intraday_pnl_snapshot": {
                    "date": "20260526", "est_rate": "1", "est_nav": "1.01",
                    "daily_est_pnl": "999", "est_source": "实时", "est_time": "15:00",
                },
                "actual": {"nav": "1", "base_nav": "0.99", "date": "2026-05-25"},
            },
            row={"is_today_real": True}, shares=400, nav="1", market_val=400, item=item,
        )
        assert r["estimated_daily_pnl"] == 10.0

    @pytest.mark.parametrize("source", ["snapshot_fallback", "live_row"])
    def test_equal_today_buy_sell_still_marks_estimate_as_asof(self, source):
        """逆推份额与当前份额数值相等，也已包含同日卖出，仍须阻止补差重复计入。"""
        item = {
            "code": "A", "shares": "1000", "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"},
                {"type": "buy", "date": "2026-05-26", "shares": "100", "nav": "1"},
                {"type": "sell", "date": "2026-05-26", "shares": "100", "nav": "1"},
            ],
        }
        snapshot = ({
            "date": "20260526", "est_nav": "1.01",
            "est_source": "实时", "est_time": "15:00",
        } if source == "snapshot_fallback" else None)
        cache_entry = {"actual": {"nav": "1", "base_nav": "0.99", "date": "2026-05-25"}}
        if snapshot is not None:
            cache_entry["intraday_pnl_snapshot"] = snapshot
        row = {
            "is_today_real": True, "est_nav": "1.01",
            "est_source": "实时", "est_time": "14:30",
        }
        r = self._call(
            cache_entry=cache_entry, row=row, shares=1000, nav="1",
            market_val=1000, item=item,
        )
        assert r["estimated_daily_pnl"] == 10.0
        assert r["_estimated_pnl_asof"] is True
        assert r["_estimated_pnl_asof_date"] == "2026-05-26"

    def test_locked_snapshot_keeps_zero_stored_amount_after_actual_nav_advances(self):
        item = {
            "code": "A", "shares": "1000", "created": "2026-01-01",
            "history": [{"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"}],
        }
        r = self._call(
            cache_entry={
                "intraday_pnl_snapshot": {
                    "date": "20260526", "est_nav": "1.015", "daily_est_pnl": 0,
                    "est_source": "实时", "est_time": "15:00",
                },
                "actual": {
                    "nav": "1.02", "base_nav": "1.00", "rate": "2.00", "date": "2026-05-26",
                },
            },
            row={"is_today_real": False, "est_source": "官方"},
            shares=1000, nav="1.02", market_val=1020, item=item,
        )
        assert r["estimated_daily_pnl"] == 0.0

    def test_locked_snapshot_does_not_scale_amount_already_including_today_sell(self):
        item = {
            "code": "A", "shares": "400", "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"},
                {"type": "sell", "date": "2026-05-26", "shares": "600", "nav": "1"},
            ],
        }
        r = self._call(
            cache_entry={
                "intraday_pnl_snapshot": {
                    "date": "20260526", "est_rate": "1", "daily_est_pnl": "10",
                    "est_source": "实时", "est_time": "15:00",
                },
                "actual": {"nav": "1", "base_nav": "0.99", "date": "2026-05-25"},
            },
            row={"is_today_real": True}, shares=400, nav="1", market_val=400, item=item,
        )
        assert r["estimated_daily_pnl"] == 10.0
        assert r["_estimated_pnl_asof"] is True

    @pytest.mark.parametrize(
        ("current_shares", "history", "pending_sells"),
        [
            ("1500", [
                {"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"},
                {"type": "buy", "date": "2026-05-26", "shares": "500", "nav": "1"},
            ], []),
            ("400", [
                {"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"},
            ], [{"sell_date": "2026-05-27", "sell_shares": "600", "old_shares": "1000"}]),
        ],
    )
    def test_locked_snapshot_recomputes_when_monitor_basis_differs_from_target_shares(
        self, current_shares, history, pending_sells,
    ):
        """同日买入和下一交易日卖单都按今日目标份额重算冻结金额。"""
        item = {
            "code": "A", "shares": current_shares, "created": "2026-01-01",
            "history": history, "pending_sells": pending_sells,
        }
        r = self._call(
            cache_entry={
                "intraday_pnl_snapshot": {
                    "date": "20260526", "est_rate": "1", "daily_est_pnl": "999",
                    "est_source": "实时", "est_time": "15:00",
                },
                "actual": {"nav": "1", "base_nav": "0.99", "date": "2026-05-25"},
            },
            row={"is_today_real": True}, shares=current_shares, nav="1",
            market_val=current_shares, item=item,
        )
        assert r["estimated_daily_pnl"] == 10.0

    @pytest.mark.parametrize(
        ("current_shares", "history", "pending_sells"),
        [
            ("1500", [
                {"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"},
                {"type": "buy", "date": "2026-05-26", "shares": "500", "nav": "1.02"},
            ], []),
            ("400", [
                {"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"},
            ], [{"sell_date": "2026-05-27", "sell_shares": "600", "old_shares": "1000"}]),
        ],
    )
    def test_locked_snapshot_share_recompute_keeps_frozen_base_after_official_advance(
        self, current_shares, history, pending_sells,
    ):
        item = {
            "code": "A", "shares": current_shares, "created": "2026-01-01",
            "history": history, "pending_sells": pending_sells,
        }
        r = self._call(
            cache_entry={
                "intraday_pnl_snapshot": {
                    "date": "20260526", "est_rate": "1.5", "est_nav": "1.015",
                    "daily_est_pnl": "999", "est_source": "实时", "est_time": "15:00",
                },
                "actual": {
                    "nav": "1.02", "base_nav": "1.00", "rate": "2.00", "date": "2026-05-26",
                },
            },
            row={"is_today_real": False, "est_source": "官方"},
            shares=current_shares, nav="1.02", market_val=Decimal(current_shares) * Decimal("1.02"),
            item=item,
        )
        assert r["estimated_daily_pnl"] == 15.0

    def test_overseas_echo_estimate_uses_target_date_shares(self, monkeypatch):
        """海外留存估值也按目标净值日份额算，不能抑制卖出补差后只剩当前份额。"""
        from types import SimpleNamespace
        from web.services import daily_pnl_service as dp

        estimate = SimpleNamespace(
            detail=None, confidence="medium", reason="待确认", target_dash="2026-05-26",
            source="拟合(海外)", base=None,
            amount=lambda shares, _market_val: shares * self._D("0.01"),
        )
        monkeypatch.setattr(dp, "_overseas_display_estimate", lambda *a, **k: estimate)
        item = {
            "code": "A", "name": "纳斯达克指数", "shares": "400", "created": "2026-01-01",
            "history": [
                {"type": "buy", "date": "2026-01-01", "shares": "1000", "nav": "1"},
                {"type": "sell", "date": "2026-05-26", "shares": "600", "nav": "1"},
            ],
        }
        r = self._call(
            cache_entry={"actual": {
                "nav": "1", "base_nav": "0.99", "rate": "1", "date": "2026-05-25",
            }},
            row={"is_today_real": False, "region": "QDII"}, shares=400, nav="1",
            market_val=400, item=item, name="纳斯达克指数",
        )
        assert r["estimated_daily_pnl"] == 10.0
        assert r["_estimated_pnl_asof"] is True

    def test_summary_error_skips_unmatched_official_when_est_missing(self):
        """codex review P2:某只 est=None+official 有,另一只 est 有+official=None →
        summary.daily_pnl_error 不应把两者 official/est 加加减减,error 必须只来自
        per-position 有 daily_pnl_error 的持仓子集(可比子集)。"""
        positions = [
            # A: est 在,official 不在(act.date 是 T-1,P1 fix 让 official=None)→
            #    daily_pnl_error 自身=None,不入聚合
            {"estimated_daily_pnl": 5.0, "official_daily_pnl": None,
             "daily_pnl_error": None},
            # B: est 不在,official 在(今日新加 / 没估值)→ 同样 error=None,不入聚合
            {"estimated_daily_pnl": None, "official_daily_pnl": 3.0,
             "daily_pnl_error": None},
        ]
        s = _aggregate_summary_daily_pnl(positions, self._D("500"))
        # est_total = 5.0(A 贡献);official_total = 3.0(B 贡献);
        # 若用旧的"est_total - official_total" → 2.0,但实际无可比子集 → 必须 None
        assert s["estimated_daily_pnl"] == 5.0
        assert s["official_daily_pnl"] == 3.0
        assert s["actual_daily_pnl"] == 8.0  # A 用 est,B 用 official
        assert s["daily_pnl_error"] is None  # P2 fix:per-position 都 None → 聚合 None
        assert s["daily_pnl_error_pct"] is None

    # ---- v1.6.0:status 三态 + nav_date + 覆盖率计数 ----
    def test_official_status_confirmed_today(self):
        """act.date == today + 有 base_nav → status='confirmed_today'。"""
        r = self._call(cache_entry={
            "actual": {"nav": "1.503", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True}, today="20260526")
        assert r["official_daily_pnl_status"] == "confirmed_today"
        assert r["official_nav_date"] == "2026-05-26"
        assert r["official_daily_pnl"] is not None

    def test_official_status_stale(self):
        """act 存在但 act.date < today → status='stale',official_nav_date 仍透出。
        QDII 海外基金天然滞后场景,UI 用 nav_date 显示"最近官方净值"。"""
        r = self._call(cache_entry={
            "actual": {"nav": "1.5", "base_nav": "1.495", "rate": 0.33,
                       "date": "2026-05-22"},  # 滞后 4 天
        }, row={"is_today_real": True}, today="20260526")
        assert r["official_daily_pnl_status"] == "stale"
        assert r["official_nav_date"] == "2026-05-22"   # 即使 stale 也透出
        assert r["official_daily_pnl"] is None          # P1 fix:不算成今日确认
        assert r["official_daily_pnl_date"] is None

    def test_official_status_missing(self):
        """cache 无 actual 整段 → status='missing',nav_date=None。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "daily_est_pnl": "0.75",
            },
        }, row={"is_today_real": True}, today="20260526")
        assert r["official_daily_pnl_status"] == "missing"
        assert r["official_nav_date"] is None
        assert r["official_daily_pnl"] is None

    def test_official_status_missing_when_act_no_date(self):
        """act 有但 act.date 缺失(异常状态) → 退到 missing,不挂 nav_date。"""
        r = self._call(cache_entry={
            "actual": {"nav": "1.5", "base_nav": "1.495"},  # 没 date
        }, row={"is_today_real": True}, today="20260526")
        assert r["official_daily_pnl_status"] == "missing"
        assert r["official_nav_date"] is None

    def test_summary_coverage_counts_mutually_exclusive(self):
        """三档互斥:有 official → official_count;无 official 但有 est → estimated_count;
        都没 → missing_count;三者之和 == len(positions)。"""
        positions = [
            # A: official 在 → official_count
            {"estimated_daily_pnl": 0.75, "official_daily_pnl": 0.80,
             "daily_pnl_error": -0.05},
            # B: 只有 est → estimated_count(不入 official 即使 est 不空)
            {"estimated_daily_pnl": 1.20, "official_daily_pnl": None,
             "daily_pnl_error": None},
            # C: 都没 → missing_count
            {"estimated_daily_pnl": None, "official_daily_pnl": None,
             "daily_pnl_error": None},
            # D: 只有 official(没 est)→ official_count(优先级最高)
            {"estimated_daily_pnl": None, "official_daily_pnl": 0.30,
             "daily_pnl_error": None},
        ]
        s = _aggregate_summary_daily_pnl(positions, self._D("500"))
        assert s["daily_pnl_official_count"] == 2     # A + D
        assert s["daily_pnl_estimated_count"] == 1    # B
        assert s["daily_pnl_missing_count"] == 1      # C
        assert s["daily_pnl_error_matched_count"] == 1  # 仅 A 两者都齐有 error
        assert s["actual_daily_pnl"] is None  # C 两端都缺,不能把部分和当全组合
        # 互斥三档之和 = 持仓总数
        assert (s["daily_pnl_official_count"]
                + s["daily_pnl_estimated_count"]
                + s["daily_pnl_missing_count"]) == len(positions)

    def test_summary_coverage_counts_all_zero_when_empty(self):
        """空持仓 → 四计数全 0(类型保持 int 而非 None,前端 typed display 无 narrow 麻烦)。"""
        s = _aggregate_summary_daily_pnl([], self._D("0"))
        assert s["daily_pnl_official_count"] == 0
        assert s["daily_pnl_estimated_count"] == 0
        assert s["daily_pnl_missing_count"] == 0
        assert s["daily_pnl_error_matched_count"] == 0

    def test_actual_daily_pnl_none_when_held_fund_dropped_from_positions(self):
        """v1.8.7 review fold:某只当前持仓因无 actual 缓存被 build_positions_payload 丢出
        positions 时,actual_daily_pnl 不能把剩余 position 的部分和当完整组合收益。"""
        positions = [
            {"estimated_daily_pnl": 5.0, "official_daily_pnl": None,
             "daily_pnl_error": None},
        ]
        fund_list = [
            {"code": "A", "shares": "100"},
            {"code": "B", "shares": "50"},  # B 被上游丢出 positions
        ]
        s = _aggregate_summary_daily_pnl(positions, self._D("500"), fund_list=fund_list)
        assert s["estimated_daily_pnl"] == 5.0
        assert s["actual_daily_pnl"] is None
        assert s["actual_daily_pnl_pct"] is None

    # ---- v1.6.56 → v1.6.57:今日已 sell 当日浮动 PnL 反补 ----
    # v1.6.57:完全清仓走 _build_cleared_today_virtual_position(positions 加虚拟行);
    #         部分卖出仍走 _compute_today_realized_sell_drift(summary 反补)。
    def test_today_sell_drift_clears_position_keeps_estimated_pnl(self):

        item = {
            "code": "001234",
            "shares": "0",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "1000",
                 "nav": "1.25", "pnl": "100.0", "fee_rate": "0"},
            ],
        }
        cache = {"001234": {"actual": {"nav": "1.25", "base_nav": "1.20",
                                       "date": "2026-06-16"}}}
        virtual = _build_cleared_today_virtual_position(item, cache, None, "20260616")
        assert virtual is not None
        assert virtual["cleared_today"] is True
        assert virtual["estimated_daily_pnl_status"] == "cleared_today"
        assert abs(virtual["estimated_daily_pnl"] - 50.0) < 1e-9
        assert abs(virtual["official_daily_pnl"] - 50.0) < 1e-9
        # 端到端:虚拟行入 positions → summary 累加
        s = _aggregate_summary_daily_pnl([virtual], self._D("0"),
                                         fund_list=[item], cache=cache, today_ymd="20260616")
        assert abs(s["estimated_daily_pnl"] - 50.0) < 1e-9
        assert abs(s["official_daily_pnl"] - 50.0) < 1e-9

    def test_today_pending_sell_before_official_uses_est_rate(self):
        """盘中清仓 pending + 官方 NAV 仍是昨日:虚拟行用 act.nav 当 sell_nav 近似 +
        row.est_rate=2%。est=1000×1.20×2%/100=24,官方未确认 official=None。"""
        item = {
            "code": "001234",
            "shares": "0",
            "pending_sells": [{"sell_shares": "1000", "sell_date": "2026-06-16",
                               "is_clear": True, "fee_rate": "0", "old_cost": "1.10"}],
        }
        cache = {"001234": {"actual": {"nav": "1.20", "base_nav": "1.18",
                                       "date": "2026-06-15"}}}  # 官方还没到今日
        row_map = {"001234": {"is_today_real": True, "est_rate": 2.0}}
        virtual = _build_cleared_today_virtual_position(item, cache, row_map, "20260616")
        assert virtual is not None
        assert abs(virtual["estimated_daily_pnl"] - 24.0) < 1e-9
        assert virtual["official_daily_pnl"] is None

    def test_today_sell_estimated_uses_est_rate_not_official_drift(self):
        """即时 sell 虚拟行的 estimated 与 official 口径分开:est_rate=2% 时
        estimated=1000×1.25×2%=25(估值率路径),official=1000×(1.25−1.20)=50(NAV 差分)。"""
        item = {
            "code": "001234",
            "shares": "0",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "1000",
                 "nav": "1.25", "pnl": "100.0", "fee_rate": "0"},
            ],
        }
        cache = {"001234": {"actual": {"nav": "1.25", "base_nav": "1.20",
                                       "date": "2026-06-16"}}}
        row_map = {"001234": {"is_today_real": True, "est_rate": 2.0}}
        virtual = _build_cleared_today_virtual_position(item, cache, row_map, "20260616")
        assert virtual is not None
        assert abs(virtual["estimated_daily_pnl"] - 25.0) < 1e-9
        assert abs(virtual["official_daily_pnl"] - 50.0) < 1e-9

    def test_today_sell_zero_drift_virtual_row_still_emitted(self):
        """sell_nav == base_nav 时 drift 算下来 = 0,虚拟行仍生成(est_rate 有就出行),
        est=0.0 而非 None,coverage 计数语义清晰(数据存在 vs 缺失)。"""
        item = {
            "code": "001234",
            "shares": "0",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "1000",
                 "nav": "1.20", "pnl": "0", "fee_rate": "0"},
            ],
        }
        cache = {"001234": {"actual": {"nav": "1.20", "base_nav": "1.20",
                                       "date": "2026-06-16"}}}
        row_map = {"001234": {"is_today_real": True, "est_rate": 0.0}}
        virtual = _build_cleared_today_virtual_position(item, cache, row_map, "20260616")
        assert virtual is not None
        assert virtual["estimated_daily_pnl"] == 0.0
        assert virtual["official_daily_pnl"] == 0.0

    def test_today_partial_sell_no_virtual_row(self):
        """部分卖出(shares>0)**不**生成虚拟行,虚拟行仅服务完全清仓场景;
        部分卖的 sell drift 由 _compute_today_realized_sell_drift 反补 summary。"""
        item = {
            "code": "001234",
            "shares": "400",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "600",
                 "nav": "1.25", "pnl": "60.0", "fee_rate": "0"},
            ],
        }
        cache = {"001234": {"actual": {"nav": "1.25", "base_nav": "1.20",
                                       "date": "2026-06-16"}}}
        # virtual builder 设计上不检查 shares,但 caller(_build_positions_from_cache)只在
        # shares<=0 时才调,这里手动验证 builder 行为(它给即时 sell 算 drift 仍会返回行,
        # 但 caller 不会调它)—— 重点是 fund_ops 主路径下,部分卖不进 virtual 分支。
        # 通过 _compute_today_realized_sell_drift 验证 summary 反补部分卖路径仍有效:
        positions = [{
            "code": "001234",
            "estimated_daily_pnl": 20.0, "official_daily_pnl": 20.0,
            "daily_pnl_error": 0.0,
        }]
        s = _aggregate_summary_daily_pnl(
            positions, self._D("400"),
            fund_list=[item], cache=cache, today_ymd="20260616",
        )
        # 20 (持仓行) + 30 (drift = 600 × 0.05) = 50;snapshot 不存在 → 走兜底
        assert abs(s["estimated_daily_pnl"] - 50.0) < 1e-9
        assert abs(s["official_daily_pnl"] - 50.0) < 1e-9
        # error per-position 求和 = 0
        assert abs(s["daily_pnl_error"] - 0.0) < 1e-9

    def test_today_pending_virtual_act_today_uses_nav_diff_fallback(self):
        """pending sell(完全清仓,无 row_map)且今日官净已出时，估值与官方都补回
        卖出日收益：300 × (1.25−1.20) = 15.0。"""
        item = {
            "code": "001234",
            "shares": "0",
            "pending_sells": [{"sell_shares": "300", "sell_date": "2026-06-16",
                               "is_clear": True, "fee_rate": "0", "old_cost": "1.10"}],
        }
        cache = {"001234": {"actual": {"nav": "1.25", "base_nav": "1.20",
                                       "date": "2026-06-16"}}}
        virtual = _build_cleared_today_virtual_position(item, cache, None, "20260616")
        assert virtual is not None
        assert abs(virtual["estimated_daily_pnl"] - 15.0) < 1e-9
        assert abs(virtual["official_daily_pnl"] - 15.0) < 1e-9

    def test_today_cleared_act_stale_still_builds_virtual_row_with_null_amounts(self):
        """act.date != today(海外/QDII 滞后 / 周末)且无估值率(无 row_map):v1.12.14 起仍生成
        「今日已卖」虚拟行,金额字段全为 None(前端显示「—」),不按 0 —— 今日全部卖出的基金
        统一留在持仓页。summary _compute_today_realized_sell_drift 仍 skip cur_shares<=0,反补 0。"""
        item = {
            "code": "001234",
            "shares": "0",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "1000",
                 "nav": "1.25", "pnl": "100", "fee_rate": "0"},
            ],
        }
        cache = {"001234": {"actual": {"nav": "1.20", "base_nav": "1.18",
                                       "date": "2026-06-12"}}}  # 滞后 4 天
        virtual = _build_cleared_today_virtual_position(item, cache, None, "20260616")
        assert virtual is not None and virtual["cleared_today"] is True
        assert virtual["estimated_daily_pnl"] is None
        assert virtual["official_daily_pnl"] is None
        assert virtual["official_daily_pnl_status"] == "missing"
        assert virtual["preview_daily_pnl"] is None and virtual["preview_kind"] == "cleared"
        assert virtual["est_rate"] is None          # 不再用 0.0 冒充「今日涨跌 0%」
        assert virtual["data_status"] == "cleared_today"
        # summary 反补也跳过(cur_shares<=0)
        est_d, off_d = _compute_today_realized_sell_drift([item], cache, "20260616")
        assert est_d == 0
        assert off_d == 0
        # 空金额虚拟行进 summary:不进覆盖三档、不改任何合计
        s = _aggregate_summary_daily_pnl([virtual], self._D("0"),
                                         fund_list=[item], cache=cache, today_ymd="20260616")
        assert s["estimated_daily_pnl"] is None and s["official_daily_pnl"] is None
        assert (s["daily_pnl_official_count"], s["daily_pnl_estimated_count"],
                s["daily_pnl_missing_count"]) == (0, 0, 0)

    def test_today_pending_clear_without_today_real_estimate_builds_virtual_row(self):

        item = {
            "code": "991806",
            "shares": "0",
            "pending_sells": [{"sell_shares": "86.25", "sell_date": "2026-09-14",
                               "is_clear": True, "fee_rate": "0", "old_cost": "1.32"}],
        }
        cache = {"991806": {"actual": {"nav": "1.40", "base_nav": "1.39", "date": "2026-09-11"}}}
        row_map = {"991806": {"is_today_real": False, "est_rate": -0.18, "est_source": "均值"}}
        virtual = _build_cleared_today_virtual_position(item, cache, row_map, "20260914")
        assert virtual is not None and virtual["cleared_today"] is True
        assert virtual["estimated_daily_pnl"] is None and virtual["official_daily_pnl"] is None
        assert virtual["preview_daily_pnl"] is None and virtual["est_rate"] is None
        assert virtual["pending"] is True

    def test_today_sell_drift_skipped_when_snapshot_already_includes_adj(self):
        """codex round-5 P2 双计修补:部分卖出,剩余 shares>0 + cache 里今日 snapshot 命中
        stored_pnl 路径 → position.estimated_daily_pnl 已含 _today_sell_pnl_adj 给 sold 部分
        的 adj。summary 不能再加 est drift,否则双计。但 official drift 仍要加(official 路径
        不读 snapshot 含 adj 的值,只读 act.nav/base_nav × 当前 shares 算)。

        场景:早上 1000 份,卖 600,剩 400。monitor snapshot.daily_est_pnl 已 = 52.1(400 行
        贡献 20.85 + 600 sell adj 31.25)。position.estimated_daily_pnl=52.1。summary est 应
        保持 52.1(drift 跳过),official 应 = 20 + 30 = 50(positions 行 + drift)。"""
        positions = [{
            "code": "001234",
            "estimated_daily_pnl": 52.1, "official_daily_pnl": 20.0,
            "daily_pnl_error": None,
        }]
        fund_list = [{
            "code": "001234",
            "shares": "400",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "600",
                 "nav": "1.25", "pnl": "60.0", "fee_rate": "0"},
            ],
        }]
        cache = {"001234": {
            "actual": {"nav": "1.25", "base_nav": "1.20", "date": "2026-06-16"},
            "intraday_pnl_snapshot": {
                "date": "20260616", "est_rate": "4.166",
                "daily_est_pnl": "52.1", "est_nav": "1.25",
            },
        }}
        row_map = {"001234": {"is_today_real": True, "est_rate": 4.166}}
        s = _aggregate_summary_daily_pnl(
            positions, self._D("400"),
            fund_list=fund_list, cache=cache, today_ymd="20260616", row_map=row_map,
        )
        # est 应保持 52.1(skip drift);旧 bug 会加 600×1.25×4.166/100=31.245 = 83.345
        assert abs(s["estimated_daily_pnl"] - 52.1) < 1e-3
        # official: 20(positions 行) + 30(drift = 600×0.05) = 50
        assert abs(s["official_daily_pnl"] - 50.0) < 1e-9

    def test_echo_official_partial_sell_summary_补sell_drift(self):
        """v1.6.58 codex round-1 P2-2:partial-sell + echo_official 行漏算 sell drift 修补。

        场景:QDII 部分卖出今日(1000 卖 600 留 400)+ cache.actual 是昨日 NAV +
        snapshot 仍是今日盘前估值。主行走 echo_official 路径(estimated_daily_pnl =
        400 × (act.nav - act.base_nav) = 400×0.05=20 仅含剩余 shares 的 drift,**不含**
        今日 sold 600 shares 的 drift)。旧 _compute_today_realized_sell_drift 因
        snapshot_has_adj=True 而 skip_est_drift=True → summary 也不补 → 双方都漏算
        600 shares × 卖出 NAV × est_rate 的贡献。

        修法:_compute_today_realized_sell_drift 用 echo_in_row 守门
        (与 _compute_position_daily_pnl 顶层 echo_official_match 同步条件)→ echo
        行不 skip,summary 补 sell drift,口径恢复正确。
        """
        positions = [{
            "code": "018229",
            # 主行 echo 路径算出的 estimated_daily_pnl(剩余 400 shares 的 drift):
            # 400 × (act.nav 2.3598 - act.base_nav 2.2082) = 400 × 0.1516 = 60.64
            "estimated_daily_pnl": 60.64, "official_daily_pnl": None,
            "daily_pnl_error": None,
        }]
        fund_list = [{
            "code": "018229",
            "name": "易方达全球优质企业混合(QDII)A",  # v1.6.61:全球=隔夜市场 → echo_in_row
            "shares": "400",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "600",
                 "nav": "2.32", "pnl": "100.0", "fee_rate": "0.0025"},
            ],
        }]
        cache = {"018229": {
            # actual 仍是昨日(QDII T+1 滞后):act.date < today
            "actual": {"nav": "2.3598", "base_nav": "2.2082", "date": "2026-06-15", "rate": 6.87},
            # snapshot 是今日盘前估值,daily_est_pnl 含 sell adj(monitor 写时基于 1000 shares 算)
            "intraday_pnl_snapshot": {
                "date": "20260616", "est_rate": 0.72,
                "daily_est_pnl": "12.40", "est_nav": "2.1655",
                "est_source": "拟合(海外)", "est_time": "2026-06-16 04:00",
            },
        }}
        # row_map 是 echo 状态:is_today_real=False + est_source="官方" + effective_date<today
        # v1.6.60:region="QDII"(海外)→ 恒 echo,partial-sell 补 drift 行为不变(018229 本是 QDII)。
        row_map = {"018229": {
            "is_today_real": False, "est_source": "官方",
            "effective_date": "20260615",  # echo 守门
            "region": "QDII", "name": "易方达全球优质企业混合(QDII)A",
        }}
        s = _aggregate_summary_daily_pnl(
            positions, self._D("3000"),
            fund_list=fund_list, cache=cache, today_ymd="20260616", row_map=row_map,
        )
        # 修复前 bug: skip_est_drift=True(snapshot_has_adj) → summary 不补,只剩 60.64,漏 sell drift
        # 修复后:echo_in_row=True → 不 skip → 补 sell drift = 600 × 2.32 × 0.72 / 100 ≈ 23.59
        # 总 est = 60.64 (主行) + 23.59 (sell drift) ≈ 84.23
        # 仅滞后 1 日(next_confirm == today)时没有 pending echo 估值,仍取 snapshot.est_rate;
        # 关键是 echo 行不能因 snapshot_has_adj 跳过 sell drift。
        assert s["estimated_daily_pnl"] is not None
        assert s["estimated_daily_pnl"] > 60.64  # 必须含 sell drift 贡献,不能只是 60.64
        # 精确值:60.64 + 600 × 2.32 × 0.72 / 100 = 60.64 + 23.5910 ≈ 84.23
        assert abs(s["estimated_daily_pnl"] - (60.64 + 600 * 2.32 * 0.72 / 100)) < 1e-2

    def test_echo_estimate_partial_sell_summary_uses_pending_rate(self):
        """codex P2-3:echo_estimate 场景下,部分卖出 summary 也用 pending rate。

        held shares 主行用 06-16 pending 估值;summary 反补今日 sold shares 时若取 06-17
        snapshot,会把 held/sold 混成两个日期。本测试锁住 sold drift 也走 06-16 pending。
        """
        held_pnl = 400 * 2.3598 * 1.65 / 100
        positions = [{
            "code": "018229",
            "estimated_daily_pnl": held_pnl,
            "official_daily_pnl": None,
            "daily_pnl_error": None,
        }]
        fund_list = [{
            "code": "018229",
            "name": "易方达全球优质企业混合(QDII)A",
            "shares": "400",
            "history": [
                {"type": "sell", "date": "2026-06-17", "shares": "600",
                 "nav": "2.32", "pnl": "100.0", "fee_rate": "0.0025"},
            ],
        }]
        cache = {"018229": {
            "actual": {"nav": "2.3598", "base_nav": "2.2082", "date": "2026-06-15", "rate": 6.87},
            "intraday_pnl_snapshot": {
                "date": "20260617", "est_rate": -0.57,
                "daily_est_pnl": "-93.96", "est_nav": "2.1655",
                "est_source": "拟合(海外)", "est_time": "2026-06-17 04:00",
            },
            "pending_estimates": {
                "20260616": {"rate": 1.65, "nav_date": "20260616", "source": "拟合(海外)"},
            },
        }}
        row_map = {"018229": {
            "is_today_real": True, "est_source": "拟合(海外)",
            "region": "QDII", "name": "易方达全球优质企业混合(QDII)A",
        }}
        s = _aggregate_summary_daily_pnl(
            positions, self._D("3000"),
            fund_list=fund_list, cache=cache, today_ymd="20260617", row_map=row_map,
        )
        # held 400 + sold 600 都用 06-16 pending rate=1.65;不能用 snapshot -0.57。
        assert abs(s["estimated_daily_pnl"] - (held_pnl + 600 * 2.32 * 1.65 / 100)) < 1e-6

    def test_today_cleared_virtual_with_snapshot_uses_est_rate(self):
        """完全清仓 + snapshot 命中:虚拟行优先从 snapshot.est_rate 取(同 _resolve_today_est_rate
        优先级),est = 1000 × 1.25 × 4.166 / 100 = 52.075;official = 1000 × 0.05 = 50。"""
        item = {
            "code": "001234",
            "shares": "0",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "1000",
                 "nav": "1.25", "pnl": "100.0", "fee_rate": "0"},
            ],
        }
        cache = {"001234": {
            "actual": {"nav": "1.25", "base_nav": "1.20", "date": "2026-06-16"},
            "intraday_pnl_snapshot": {
                "date": "20260616", "est_rate": "4.166",
                "daily_est_pnl": "52.075",
            },
        }}
        virtual = _build_cleared_today_virtual_position(item, cache, None, "20260616")
        assert virtual is not None
        assert abs(virtual["estimated_daily_pnl"] - 52.075) < 1e-3
        assert abs(virtual["official_daily_pnl"] - 50.0) < 1e-9

    def test_today_cleared_virtual_row_carries_row_pending_fields(self, monkeypatch):
        """final_consistency P3-4:positions 里的 cleared_today 虚拟行与主路径 / §3.1 同一在途 helper ——
        今日清仓 + 申购在途:pending=True(旧口径只看赎回 → False)且带三个计数。"""
        from datetime import datetime, timedelta, timezone
        from web import fund_ops
        monkeypatch.setattr("core.nav_confirm_log.load_log", lambda: {})
        fixed_now = datetime(2026, 6, 16, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        monkeypatch.setattr(fund_ops, "now_bjt", lambda: fixed_now)
        item = {
            "code": "001234", "name": "清仓基金", "shares": "0", "cost": "0",
            "history": [{"type": "sell", "date": "2026-06-16", "shares": "1000",
                         "nav": "1.25", "pnl": "100.0", "fee_rate": "0"}],
            "pending_buys": [{"buy_date": "2026-06-16", "buy_amount": "300.50"}],
        }
        cache = {"001234": {"actual": {"nav": "1.25", "base_nav": "1.20", "date": "2026-06-16"}}}
        out = fund_ops._build_positions_from_cache(cache, [item], {"fund_list": [item], "results": []})
        virtual = [p for p in out["positions"] if p.get("cleared_today")]
        assert len(virtual) == 1
        v = virtual[0]
        assert v["holding_pnl_amount"] is None
        assert out["holding_pnl_amount"] is None
        assert v["pending"] is True
        assert (v["pending_sell_count"], v["pending_buy_count"]) == (0, 1)
        assert v["pending_buy_amount"] == fund_ops._row_pending_fields(item)["pending_buy_amount"]

    def test_today_cleared_no_history_today_no_virtual_row(self):
        """fund 已清仓但**今天没**做 sell(全是历史 sell)→ 虚拟行返 None,
        positions 不出现幽灵行。"""
        item = {
            "code": "001234",
            "shares": "0",
            "history": [
                {"type": "sell", "date": "2026-06-10", "shares": "500",
                 "nav": "1.18", "pnl": "40", "fee_rate": "0"},
                {"type": "sell", "date": "2026-06-15", "shares": "500",
                 "nav": "1.22", "pnl": "60", "fee_rate": "0"},
            ],
        }
        cache = {"001234": {"actual": {"nav": "1.25", "base_nav": "1.20",
                                       "date": "2026-06-16"}}}
        virtual = _build_cleared_today_virtual_position(item, cache, None, "20260616")
        assert virtual is None

    def test_summary_virtual_row_not_counted_in_coverage_three_buckets(self):
        """虚拟行 est/official 累加进 summary 总数(对账),但**不入** coverage 三档
        (N 确认 / N 预估 / N 缺失)—— 那是当前持仓的覆盖语义,已清仓不该掺。"""
        item = {
            "code": "001234",
            "shares": "0",
            "history": [
                {"type": "sell", "date": "2026-06-16", "shares": "1000",
                 "nav": "1.25", "pnl": "100", "fee_rate": "0"},
            ],
        }
        cache = {"001234": {"actual": {"nav": "1.25", "base_nav": "1.20",
                                       "date": "2026-06-16"}}}
        virtual = _build_cleared_today_virtual_position(item, cache, None, "20260616")
        assert virtual is not None

        real_pos = {
            "estimated_daily_pnl": 10.0, "official_daily_pnl": 8.0,
            "daily_pnl_error": 2.0,
        }
        s = _aggregate_summary_daily_pnl(
            [real_pos, virtual], self._D("500"),
            fund_list=[{"code": "REAL", "shares": "100"}, item], cache=cache, today_ymd="20260616",
        )
        # 总额累加:est = 10 + 50 = 60(虚拟行 est = official drift fallback),official = 8 + 50 = 58
        assert abs(s["estimated_daily_pnl"] - 60.0) < 1e-9
        assert abs(s["official_daily_pnl"] - 58.0) < 1e-9
        assert abs(s["actual_daily_pnl"] - 58.0) < 1e-9
        # 三档:只 real_pos 入(official 优先 → official_count + 1);虚拟行 cleared_today 跳过
        assert s["daily_pnl_official_count"] == 1
        assert s["daily_pnl_estimated_count"] == 0
        assert s["daily_pnl_missing_count"] == 0
        # error 仍只 real_pos 贡献
        assert abs(s["daily_pnl_error"] - 2.0) < 1e-9

    # ---- 额外:_classify_pnl_confidence 单测 ----
    def test_classify_confidence_high_default(self):
        row = {"is_today_real": True, "error_history_n": 20}
        c, r = _classify_pnl_confidence(row, snapshot_is_today=True, est_pnl=0.5)
        assert c == "high"
        assert "有效" in r or "盘中" in r

    def test_classify_confidence_anomaly_no_longer_low(self):
        # v1.9.6 P2-3(拆义,自审同类扫描收编):anomaly(跨日波动提示)不再把收益质量打成
        # low —— 与 confidence/风险计数/待办同批解耦;质量仍由 row.confidence 等驱动。
        row = {"is_today_real": True, "error_history_n": 20, "anomaly": True}
        c, _r = _classify_pnl_confidence(row, snapshot_is_today=True, est_pnl=0.5)
        assert c == "high"

    def test_classify_confidence_none_when_no_estimate(self):
        c, r = _classify_pnl_confidence({"is_today_real": False},
                                              snapshot_is_today=False, est_pnl=None)
        assert c is None
        assert "今日无实时估值" in r

    def test_classify_confidence_market_closed_reason(self):
        # v1.6.21:海外 anchor 市场休市 → est_pnl None,reason 明确"休市"(非"无实时估值"误导)
        c, r = _classify_pnl_confidence(
            {"is_today_real": False, "market_closed_today": "美股"},
            snapshot_is_today=False, est_pnl=None)
        assert c is None
        assert "美股" in r and "休市" in r

    def test_offshore_market_closed_zeroes_est_pnl(self):
        # v1.6.21 P0:休市海外基金 is_today_real=False + 陈旧(昨日)snapshot → estimated_daily_pnl 归零(None),
        # 首页当日收益不再出现 Memorial Day 那种虚构 +1115。
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {  # 上一交易日 snapshot,date != today(20260526)→ 不命中
                "date": "20260522", "est_rate": 1.4, "daily_est_pnl": "12.96",
            },
            "actual": {"nav": "1.5", "date": "2026-05-22"},  # 海外 NAV 滞后 → stale,official 也 None
        }, row={"is_today_real": False, "market_closed_today": "美股", "region": "QDII"})
        assert r["estimated_daily_pnl"] is None
        assert r["pnl_est_reason"] and "休市" in r["pnl_est_reason"]

    def test_offshore_market_open_keeps_est_pnl(self):
        # 非回归:HK QDII 当天 HK 开盘(is_today_real=True, market_closed_today=None)→ est_pnl 正常算,不被误杀
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {"date": "20260526", "est_nav": "1.515", "est_source": "拟合(海外)"},
        }, row={"is_today_real": True, "market_closed_today": None, "region": "QDII"})
        assert r["estimated_daily_pnl"] is not None

    def test_market_closed_overrides_today_snapshot(self):
        # v1.6.21 P0(codex):休市基金即便有今日 snapshot(冷启动早段判休市前写的休市前/回声值),也归零 ——
        # market_closed_today 优先级高于 snapshot;不挡的话 snapshot 路径(优先于 is_today_real)会让休市日
        # 仍显示盘中冻结收益(locked_intraday 143.5)。期望:est_pnl None / status missing / reason 含休市。
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 1.4, "daily_est_pnl": "143.5",
                "est_source": "拟合(海外)", "est_time": "10:00",
            },
        }, row={"is_today_real": False, "market_closed_today": "美股", "region": "QDII"})
        assert r["estimated_daily_pnl"] is None
        assert r["estimated_daily_pnl_status"] == "missing"
        assert r["pnl_est_reason"] and "休市" in r["pnl_est_reason"]

    def test_market_closed_echo_official_passes_through(self):
        # v1.8.15:休市压制不再盖 echo —— 隔夜市场基金 act 滞后(昨日已确认)+ 今日整日休市:
        # 行内当日收益仍显示 act.date 那天已确认官方 PnL。回归 2026-07-03 美独立日实测:
        # 018229/270023(us* 锚)北京 22:00(美东 10:00)确判休市后「当日收益」突然消失,
        # 而非 us* 锚的同类 QDII(017730)照常 echo —— 同类基金行为分叉。
        r = self._call(cache_entry={
            "actual": {"nav": "1.5", "base_nav": "1.52", "rate": -1.32, "date": "2026-05-25"},
        }, row={"is_today_real": False, "market_closed_today": "美股", "region": "QDII"},
           name="测试全球优质企业混合(QDII)A")
        # shares=100 × (1.5 - 1.52) = -2.0(act 已确认差值,非虚构今日值)
        assert r["estimated_daily_pnl"] is not None
        assert abs(r["estimated_daily_pnl"] - (-2.0)) < 1e-9
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_source"] == "官方"
        assert r["pnl_est_confidence"] == "high"
        # 休市标仍透出(前端 tooltip/解释语义不变,只是不再压数值)
        assert r["market_closed_today"] == "美股"

    def test_market_closed_echo_beats_today_snapshot(self):
        # v1.8.15:休市 + 冷启动早段已写今日 snapshot(休市前回声值)+ act 可 echo →
        # 走 echo(昨日已确认),既不透出虚构的今日 snapshot 值(v1.6.21 初衷保住),
        # 也不再整体归零(本版收窄)。
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 1.4, "daily_est_pnl": "143.5",
                "est_source": "拟合(海外)", "est_time": "10:00",
            },
            "actual": {"nav": "1.5", "base_nav": "1.52", "rate": -1.32, "date": "2026-05-25"},
        }, row={"is_today_real": False, "market_closed_today": "美股", "region": "QDII"},
           name="测试全球精选股票(QDII)")
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert abs(r["estimated_daily_pnl"] - (-2.0)) < 1e-9   # 非 snapshot 的 143.5

    def test_market_closed_echo_estimate_rolls_at_beijing_midnight(self):


        r = self._call(cache_entry={
            "actual": {"nav": "1.5", "base_nav": "1.52", "rate": -1.32, "date": "2026-07-02"},
            "pending_estimates": {"20260703": {"rate": -0.22, "source": "拟合(海外)"}},
        }, row={"is_today_real": False, "market_closed_today": "美股", "region": "QDII"},
           today="20260704", name="测试全球优质企业混合(QDII)A")
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-07-03"
        # market_val=150 × (-0.22%) = -0.33(07-03 留存估值,非 07-02 echo、非归零)
        assert abs(r["estimated_daily_pnl"] - (150.0 * -0.22 / 100)) < 1e-9
        assert r["pnl_est_confidence"] == "medium"

    def test_summary_market_closed_echo_contributes_zero_today(self):
        # 休市行的旧日回显仅供行内展示，当日组合用休市零贡献。
        closed_echo = {"official_daily_pnl": None, "estimated_daily_pnl": -881.14,
                       "estimated_daily_pnl_status": "echo_official", "estimated_daily_pnl_time": "2026-07-02",
                       "market_closed_today": "美股"}
        closed_empty = {"official_daily_pnl": None, "estimated_daily_pnl": None,
                        "market_closed_today": "美股"}
        confirmed = {"official_daily_pnl": 100.0, "estimated_daily_pnl": 90.0}
        s = _aggregate_summary_daily_pnl([closed_echo, closed_empty, confirmed], self._D("1000"),
                                         today_ymd="20260703")
        assert s["actual_daily_pnl"] == 100.0
        assert s["estimated_daily_pnl"] == 90.0
        assert s["daily_pnl_official_count"] == 1
        assert s["daily_pnl_estimated_count"] == 0
        assert s["daily_pnl_missing_count"] == 2

    @pytest.mark.parametrize("status", ["echo_estimate", "echo_official", "cleared_today"])
    def test_summary_only_counts_the_target_nav_date(self, status):
        current = {"estimated_daily_pnl": 12, "estimated_daily_pnl_status": "live_row"}
        echo = {"estimated_daily_pnl": 8, "estimated_daily_pnl_status": status,
                "estimated_daily_pnl_time": "2026-11-17", "cleared_today": status == "cleared_today"}
        def summary():
            return _aggregate_summary_daily_pnl([current, echo], self._D("1000"), today_ymd="20261118")
        assert summary()["estimated_daily_pnl"] == 12
        assert summary()["actual_daily_pnl"] is None
        assert summary()["daily_pnl_estimated_count"] == 1
        echo["estimated_daily_pnl_time"] = "2026-11-18"
        assert summary()["actual_daily_pnl"] == 20
        assert summary()["estimated_daily_pnl"] == 20

    # ---- 额外:无 actual 时 official 仍是 None ----
    def test_official_pnl_none_without_actual(self):
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5,
                "daily_est_pnl": "0.75",
            },
            # 没有 actual
        }, row={"is_today_real": True})
        assert r["estimated_daily_pnl"] == 0.75
        assert r["official_daily_pnl"] is None
        assert r["daily_pnl_error"] is None  # 缺 official 时 error 也 None

    # ---- v1.6.8 P0-2:estimated_daily_pnl_status 三态 + locked_at ----
    def test_estimated_status_locked_intraday_when_snapshot_used(self):
        """snapshot.date == today + 算出 est_pnl → status=locked_intraday + locked_at=snapshot.est_time。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "est_source": "实时拟合", "est_time": "2026-05-26 15:00:00",
                "daily_est_pnl": "0.75",
            },
            "actual": {"nav": "1.503", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True})
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        assert r["estimated_daily_pnl_locked_at"] == "2026-05-26 15:00:00"

    def test_estimated_status_live_row_when_no_snapshot_but_row_today_real(self):
        """无 snapshot(或日期不匹配)+ row.is_today_real=True → status=live_row + locked_at=None。"""
        r = self._call(cache_entry={
            # 无 intraday_pnl_snapshot
            "actual": {"nav": "1.503", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": True, "est_rate": 0.5, "est_nav": 1.508,
                "est_source": "实时拟合", "est_time": "2026-05-26 14:00:00"})
        assert r["estimated_daily_pnl"] is not None
        assert r["estimated_daily_pnl_status"] == "live_row"
        assert r["estimated_daily_pnl_locked_at"] is None  # 未锁定就不应有 locked_at

    def test_estimated_status_missing_when_no_estimate_path(self):
        """无 snapshot + row.is_today_real=False → est=None + status=missing + locked_at=None。"""
        r = self._call(cache_entry={
            "actual": {"nav": "1.5", "base_nav": "1.495", "date": "2026-05-26"},
        }, row={"is_today_real": False})
        assert r["estimated_daily_pnl"] is None
        assert r["estimated_daily_pnl_status"] == "missing"
        assert r["estimated_daily_pnl_locked_at"] is None

    def test_estimated_status_missing_when_snapshot_stale_and_row_not_today_real(self):
        """snapshot.date != today + row.is_today_real=False(节假日 / 海外 echo)→ status=missing。
        即便 snapshot 在 cache 里也不算 locked,date 不匹配相当于 snapshot 不可用。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260525", "est_rate": 0.5, "est_nav": "1.508",  # 昨日 snapshot
                "daily_est_pnl": "0.75",
            },
            "actual": {"nav": "1.5", "date": "2026-05-26"},
        }, row={"is_today_real": False}, today="20260526")
        assert r["estimated_daily_pnl"] is None
        assert r["estimated_daily_pnl_status"] == "missing"
        assert r["estimated_daily_pnl_locked_at"] is None

    # ---- v1.6.58:echo_official 短路(QDII 昨日 echo 同源) ----
    def test_echo_official_aligns_pnl_with_yesterday_actual_rate(self):
        'v1.6.58:row.is_today_real=False + est_source="官方" + act.date < today_dash。'
        r = self._call(
            code="991811",
            cache_entry={
                "actual": {"date": "2026-05-18", "nav": "2.1500", "base_nav": "2.0000", "rate": 7.5},
                "intraday_pnl_snapshot": {
                    "date": "20260519", "est_rate": 0.72, "est_nav": "2.1655",
                    "daily_est_pnl": "12.40",
                    "est_source": "拟合(海外)", "est_time": "2026-05-19 04:00",
                },
            },
            row={"is_today_real": False, "est_source": "官方",
                 "effective_date": "20260518",  # 昨日 echo:row 的 effective_date < today_ymd
                 "confidence": "high", "region": "QDII", "error_history_n": 15,
                 "est_time": "2026-05-19 04:00",
                 "name": "示例全球企业混合(QDII)A"},  # v1.6.61:全球=隔夜市场 → echo
            today="20260519",
            shares=320.50, nav="2.1500",
            market_val=320.50 * 2.1500, total_cost=610.00,
        )
        # 同源 PnL = 320.50 * (2.1500 - 2.0000) = 48.08
        assert abs(r["estimated_daily_pnl"] - 48.08) < 0.1
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_source"] == "官方"
        assert r["estimated_daily_pnl_locked_at"] == "2026-05-18"
        # v1.6.58:est_pnl_time 必须用 act.date(昨日),不能用 row.est_time(今日 04:00)
        # —— 否则 UI"估值时间"列显示今日时戳跟昨日 PnL 数值脱节(等于绕回 bug 另一面)。
        assert r["estimated_daily_pnl_time"] == "2026-05-18"
        assert r["pnl_est_confidence"] == "high"
        assert r["pnl_est_reason"] == "昨日官方 echo(同源)"
        # snapshot 不删 — official_nav_date 仍透出昨日,前端能在 DetailDrawer 看到
        assert r["official_nav_date"] == "2026-05-18"
        assert r["official_daily_pnl"] is None  # act.date < today,official_daily_pnl 仍按原契约 stale
        assert r["official_daily_pnl_status"] == "stale"

    def test_echo_official_does_not_trigger_when_act_is_today(self):
        """v1.6.58:act.date == today_dash → 不命中 echo_official(那是今日 confirmed,
        走 v1.5.0 场景 5 的 snapshot frozen 路径,official_daily_pnl 同时算)。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "daily_est_pnl": "0.75",
            },
            "actual": {"date": "2026-05-26", "nav": "1.503", "base_nav": "1.495", "rate": 0.53},
        }, row={"is_today_real": False, "est_source": "官方"}, today="20260526")
        # 走 snapshot,不走 echo_official
        assert r["estimated_daily_pnl"] == 0.75
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        # official 同时算(act.date == today)
        assert abs(r["official_daily_pnl"] - 0.8) < 1e-9
        assert r["official_daily_pnl_status"] == "confirmed_today"

    def test_echo_overrides_model_path_when_actual_lags(self):
        'v1.6.60(海外场景):monitor 重启后 QDII 走 fit 路径算出今日 estimate(is_today_real=True。'
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260526", "est_rate": 0.5, "est_nav": "1.508",
                "daily_est_pnl": "0.75", "est_source": "拟合(海外)",
            },
            "actual": {"date": "2026-05-25", "nav": "1.503", "base_nav": "1.495", "rate": 0.53},
        }, row={"is_today_real": True, "est_source": "拟合(海外)", "region": "QDII",
                "name": "易方达全球优质企业混合(QDII)A"}, today="20260526")  # v1.6.61:全球=隔夜 → echo
        # v1.6.60:海外 + actual.date < today → 命中 echo,不因 is_today_real 放行今日盘前 snapshot
        # est_pnl = shares × (actual_nav - base_nav) = 100 × (1.503 - 1.495) = 0.8
        assert abs(r["estimated_daily_pnl"] - 0.8) < 1e-9
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_time"] == "2026-05-25"
        # ★ v1.6.59 codex round-1 P2:source 必须是 "官方",不能透 row.est_source="拟合(海外)"
        assert r["estimated_daily_pnl_source"] == "官方"

    def test_echo_official_falls_back_to_rate_when_base_nav_missing(self):
        """v1.6.58:act.base_nav 缺(老数据)→ 退到 market_val * act.rate / 100,
        跟 official_daily_pnl 的 fallback 口径一致(场景 4)。"""
        r = self._call(cache_entry={
            "actual": {"date": "2026-05-25", "nav": "1.503", "rate": 0.5},  # 无 base_nav
        }, row={"is_today_real": False, "est_source": "官方",
                "effective_date": "20260525"}, today="20260526",
            market_val=150.0)
        # 150.0 * 0.5 / 100 = 0.75
        assert abs(r["estimated_daily_pnl"] - 0.75) < 1e-9
        assert r["estimated_daily_pnl_status"] == "echo_official"

    # v1.6.60:A 股盘后 settled GSZ —— 有今日 snapshot → 显示今日盘中预估,不 echo 昨日
    def test_ashare_settled_gsz_shows_today_snapshot_not_echo(self):
        """v1.6.60(纠 v1.6.59 一刀切):A 股盘后 GSZ 已定格今日估值(snapshot.date=today,
        daily_est_pnl=1.5),但天天基金 NAV cache 还停在昨天(act.date<today)。

        v1.6.59 会 echo 昨日已确认(0.8);v1.6.60 改回显示今日盘中预估(1.5,locked_intraday)
        —— A 股有今日实时估值是本看板核心,15:00~21:00 窗口显示当日 GSZ 估值,21:00 NAV 落账后
        act.date==today 自然切 official。region 缺省名→A 股,is_today_real=False 但 snapshot 是今日。
        """
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260616", "est_rate": 0.5, "daily_est_pnl": "1.5",
                "est_source": "实时", "est_time": "2026-06-16 15:00",
            },
            "actual": {"date": "2026-06-15", "nav": "1.503", "base_nav": "1.495", "rate": 0.53},
        }, row={"is_today_real": False, "est_source": "官方",
                "effective_date": "20260616", "est_rate": 0.5,
                "name": "华夏中证500ETF联接A"},  # region=A
            today="20260616")
        # v1.6.60:A 股有今日 snapshot → 走 locked_intraday,显示今日盘中预估,不 echo
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        assert abs(r["estimated_daily_pnl"] - 1.5) < 1e-9
        assert r["estimated_daily_pnl_time"] == "2026-06-16 15:00"

    def test_ashare_shows_today_intraday_not_echo(self):
        'v1.6.60 核心修复:A 股交易时段(monitor 有今日实时盘中估值)+ act 昨日 → 显示今日盘中。'
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260617", "est_rate": -0.566, "daily_est_pnl": "-38.87",
                "est_source": "实时", "est_time": "2026-06-17 10:31",
            },
            "actual": {"date": "2026-06-16", "nav": "1.7622", "base_nav": "1.7064", "rate": 3.27},
        }, row={"is_today_real": True, "est_source": "实时",
                "name": "南方中证电池主题ETF发起联接A"},  # region=A
            today="20260617")
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        assert abs(r["estimated_daily_pnl"] - (-38.87)) < 1e-9
        assert r["estimated_daily_pnl_time"] == "2026-06-17 10:31"

    def test_overseas_echoes_via_name_when_monitor_row_missing(self):
        """v1.6.60 codex P2:monitor row 抓数失败 / 新加基金 → row={} 无 region/name。
        海外基金(act 滞后 + 今日盘前 snapshot)必须靠 caller 传入的 name 兜底分类成海外、
        仍 echo 昨日已确认,不能因 classify_region(None)="A" 误判成 A 股而显示 stale snapshot。
        """
        r = self._call(
            code="018229", name="易方达全球优质企业混合(QDII)A",  # 海外 name 兜底
            cache_entry={
                "intraday_pnl_snapshot": {
                    "date": "20260617", "est_rate": -0.07, "daily_est_pnl": "-7.76",
                    "est_source": "拟合(海外)", "est_time": "2026-06-17 04:00",
                },
                "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            },
            row={},  # ★ monitor row 缺失:无 region 无 name
            today="20260617", shares=100, nav="2.3598",
        )
        # 靠 name 判为海外 → echo;est = 100 × (2.3598 - 2.2082) = 15.16(非 snapshot 的 -7.76)
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert abs(r["estimated_daily_pnl"] - 15.16) < 1e-9
        assert r["estimated_daily_pnl_source"] == "官方"
        assert r["estimated_daily_pnl_time"] == "2026-06-15"

    def test_ashare_echoes_yesterday_when_no_today_live(self):
        """v1.6.60:A 股周末 / 节假日 / 盘前 monitor 没算出今日实时(无今日 snapshot +
        is_today_real=False)→ 回退 echo 上一确认,避免「当日收益」显示空白。
        """
        r = self._call(cache_entry={
            # snapshot 停在上一交易日(非今日)
            "intraday_pnl_snapshot": {"date": "20260615", "est_rate": 0.5, "daily_est_pnl": "1.2"},
            "actual": {"date": "2026-06-15", "nav": "1.503", "base_nav": "1.495", "rate": 0.53},
        }, row={"is_today_real": False, "est_source": "官方",
                "name": "华夏中证500ETF联接A"},  # region=A
            today="20260616")
        # 无今日实时 → A 股也 echo;est_pnl = 100 × (1.503 - 1.495) = 0.8
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert abs(r["estimated_daily_pnl"] - 0.8) < 1e-9
        assert r["estimated_daily_pnl_source"] == "官方"
        assert r["estimated_daily_pnl_time"] == "2026-06-15"

    def test_ashare_slow_disclosure_lag2_echoes_official_not_snapshot(self):
        'v1.9.19:A 股慢披露基金(FOF T+2,act.date 下一交易日仍 < today)→ 即使有今日。'
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260723", "est_rate": -0.19, "daily_est_pnl": "-7.35",
                "est_source": "拟合", "est_time": "2026-07-23 16:14",
            },
            # act 07-21(周二),today 07-23(周四):next_workday(07-21)=07-22 < 07-23 → 慢披露
            "actual": {"date": "2026-07-21", "nav": "1.2093", "base_nav": "1.1856", "rate": 2.0},
        }, row={"is_today_real": True, "est_source": "拟合",
                "name": "兴全盈鑫多元配置三个月持有混合A"},  # region=A,非隔夜
            today="20260723", shares=100, nav="1.2093")
        assert r["estimated_daily_pnl_status"] == "echo_official"
        # est = 100 × (1.2093 - 1.1856) = 2.37(落账官方,非 snapshot 的 -7.35)
        assert abs(r["estimated_daily_pnl"] - 2.37) < 1e-9
        assert r["estimated_daily_pnl_source"] == "官方"
        assert r["estimated_daily_pnl_time"] == "2026-07-21"

    def test_ashare_lag1_keeps_today_snapshot(self):
        """v1.9.19 边界:普通 A 股基金 act.date = 上一交易日(lag-1,白天常态)→ 慢披露闸
        不命中,交易时段今日盘中预估(本看板核心)不受影响。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260723", "est_rate": 0.5, "daily_est_pnl": "1.5",
                "est_source": "实时", "est_time": "2026-07-23 10:31",
            },
            # act 07-22(周三)= 07-23 的上一交易日:next_workday(07-22)=07-23 == today
            "actual": {"date": "2026-07-22", "nav": "1.503", "base_nav": "1.495", "rate": 0.53},
        }, row={"is_today_real": True, "est_source": "实时",
                "name": "华夏中证500ETF联接A"},
            today="20260723")
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        assert abs(r["estimated_daily_pnl"] - 1.5) < 1e-9

    def test_ashare_monday_friday_nav_keeps_today_snapshot(self):
        """v1.9.19 边界:周一白天 act.date = 上周五(自然日差 3,交易日差 1)→ 慢披露闸
        用交易日历不用自然日,不误伤周一盘中实时。"""
        r = self._call(cache_entry={
            "intraday_pnl_snapshot": {
                "date": "20260720", "est_rate": 0.4, "daily_est_pnl": "1.2",
                "est_source": "实时", "est_time": "2026-07-20 10:00",
            },
            # act 07-17(周五),today 07-20(周一):next_workday(07-17)=07-20 == today
            "actual": {"date": "2026-07-17", "nav": "1.503", "base_nav": "1.495", "rate": 0.53},
        }, row={"is_today_real": True, "est_source": "实时",
                "name": "华夏中证500ETF联接A"},
            today="20260720")
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        assert abs(r["estimated_daily_pnl"] - 1.2) < 1e-9


class TestOverseasNextConfirmEstimateV1660:
    'v1.6.60 方案 A:海外官方 NAV 滞后 ≥2 交易日 → 显示「下一待确认 NAV 日」留存 pending 估值。'

    def _call(self, *, cache_entry, row, today, shares=100, nav="2.3598",
              market_val=235.98, total_cost=200.0, code="018229", name=None):
        # v1.6.61:name 默认 None → 走 row["name"](_should_echo_yesterday 用 name 判隔夜市场;
        # 默认给名会盖掉 row name 让 HK/日本 测试假绿)。
        from decimal import Decimal
        cache = {code: cache_entry}
        return _compute_position_daily_pnl(
            code, cache, row, today, Decimal(str(shares)), Decimal(str(nav)),
            Decimal(str(market_val)), Decimal(str(total_cost)), name=name,
        )

    def test_overseas_lag2_uses_pending_next_confirm_estimate(self):
        """act.date=06-15(滞后2日)+ pending[20260616] 留存 → 当日收益走 06-16 估值,非 echo 06-15。"""
        entry = {
            "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            "intraday_pnl_snapshot": {"date": "20260617", "est_rate": -0.57, "daily_est_pnl": "-93.96"},
            "pending_estimates": {"20260616": {"rate": 1.65, "nav_date": "20260616", "source": "拟合(海外)"}},
        }
        row = {"region": "QDII", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "易方达全球优质企业混合(QDII)A", "shares": "100"}
        r = self._call(cache_entry=entry, row=row, today="20260617", market_val=235.98)
        # est_pnl = market_val 235.98 × 1.65 / 100 = 3.89(非 echo 06-15 的 shares×(2.3598-2.2082)=15.16)
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert abs(r["estimated_daily_pnl"] - 235.98 * 1.65 / 100) < 1e-6
        assert r["estimated_daily_pnl_time"] == "2026-06-16"
        assert r["estimated_daily_pnl_source"] == "拟合(海外)"
        assert r["pnl_est_confidence"] == "medium"

    def test_overseas_lag2_pending_missing_falls_back_to_echo(self):
        """滞后 2 日但 pending[06-16] 缺失(dev 机当日没跑)→ 优雅回退 echo 最后确认日 06-15。"""
        entry = {
            "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            "pending_estimates": {"20260617": {"rate": -0.57}},  # 只有今日,无 06-16
        }
        row = {"region": "QDII", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "易方达全球优质企业混合(QDII)A", "shares": "100"}
        r = self._call(cache_entry=entry, row=row, today="20260617", shares=100)
        assert r["estimated_daily_pnl_status"] == "echo_official"
        # echo 06-15:shares 100 × (2.3598 - 2.2082) = 15.16
        assert abs(r["estimated_daily_pnl"] - 15.16) < 1e-6
        assert r["estimated_daily_pnl_time"] == "2026-06-15"

    def test_hk_daytime_shows_today_live_not_echo(self):
        'v1.6.61。'
        entry = {
            "actual": {"date": "2026-06-16", "nav": "1.1317", "base_nav": "1.1564", "rate": -2.14},
            "intraday_pnl_snapshot": {"date": "20260617", "est_rate": 0.8, "daily_est_pnl": "0.91",
                                      "est_source": "拟合(海外)", "est_time": "2026-06-17 13:34"},
        }
        row = {"region": "HK", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "华安恒生科技ETF发起式联接(QDII)", "shares": "100"}
        # 白天市场夹具须用无显式美股净值适用日配置的代码(默认 018229 在配置里,三档判据下恒隔夜)
        r = self._call(cache_entry=entry, row=row, today="20260617", nav="1.1317", code="999229")
        # 港股=白天市场 → 不 echo,显示今日 snapshot(06-17)
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        assert abs(r["estimated_daily_pnl"] - 0.91) < 1e-6
        assert r["estimated_daily_pnl_time"] == "2026-06-17 13:34"

    def test_japan_daytime_shows_today_live_not_echo(self):
        'v1.6.61:日本(东京 08-14 CST,CN 白天交易)同港股 → 06-17 有今日实时则显示今日。'
        entry = {
            "actual": {"date": "2026-06-16", "nav": "2.2655", "base_nav": "2.2663", "rate": -0.04},
            "intraday_pnl_snapshot": {"date": "20260617", "est_rate": 0.5, "daily_est_pnl": "5.66",
                                      "est_source": "拟合(海外)", "est_time": "2026-06-17 13:20"},
        }
        row = {"region": "QDII", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "摩根日本精选股票(QDII)A", "shares": "100"}
        r = self._call(cache_entry=entry, row=row, today="20260617", nav="2.2655", code="999229")
        assert r["estimated_daily_pnl_status"] == "locked_intraday"
        assert abs(r["estimated_daily_pnl"] - 5.66) < 1e-6
        assert r["estimated_daily_pnl_time"] == "2026-06-17 13:20"

    def test_is_overnight_market_classification(self):
        """v1.6.61:is_overnight_market 正向判隔夜市场 —— 美股/全球/欧洲=True;A股/港/日本/亚太=False。"""
        from core.valuation import regions
        for nm in ["国泰纳斯达克100指数", "博时标普500ETF联接A", "易方达全球优质企业混合(QDII)A",
                   "华夏国证德国30ETF", "广发道琼斯石油指数"]:
            assert regions.is_overnight_market(nm) is True, nm
        for nm in ["华夏中证500ETF联接A", "泰康香港银行指数A", "摩根日本精选股票(QDII)A",
                   "华安恒生科技ETF发起式联接(QDII)", "华宝中证港股通互联网ETF发起联接A",
                   "华安日经225ETF", "XX东证指数基金", "天弘越南市场", "工银印度基金", "华泰柏瑞韩国精选",
                   # v1.6.61(codex P2):A 股「中证油气产业」名含「油气」但 classify_region 判 A,
                   # 删裸「油气」关键字后不再被误判隔夜(否则会藏今日实时估值)。
                   "国泰中证油气产业ETF发起联接A", ""]:
            assert regions.is_overnight_market(nm) is False, nm

    def test_valuation_override_mirrors_pending_estimate(self):
        """echo_valuation_override 镜像:滞后 → est_rate=pending 估值 + time=next_confirm。"""
        entry = {
            "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            "pending_estimates": {"20260616": {"rate": 1.65, "nav_date": "20260616", "source": "拟合(海外)"}},
        }
        row = {"region": "QDII", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "易方达全球优质企业混合(QDII)A", "shares": "100"}
        o = echo_valuation_override(entry, row, "20260617")
        assert o is not None
        assert o["est_rate"] == 1.65
        assert o["est_time"] == "2026-06-16"
        assert o["est_source"] == "拟合(海外)"
        assert o["is_today_real"] is False
        assert o["est_rate_low"] is None and o["est_rate_band"] is None
        assert o["confidence"] == "medium"

    def test_valuation_override_clears_fit_amp_metadata(self):
        """v1.9.27:echo 覆盖成 pending/官方值后,β 元数据属「今日模型估值」衍生物,必须一并清。

        api_service 是**先投影再 update**,不清就会出现「昨日 echo 的数值 + 今日 β」,
        历史 pending 还可能配上另一日的 β。
        """
        entry = {
            "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            "pending_estimates": {"20260616": {"rate": 1.65, "nav_date": "20260616", "source": "拟合(海外)"}},
        }
        row = {"region": "QDII", "is_today_real": True, "est_source": "拟合·校准(海外)",
               "name": "易方达全球优质企业混合(QDII)A", "shares": "100",
               "fit_amp_beta": 0.9, "fit_amp_mae": 0.12, "fit_amp_n": 10}
        o = echo_valuation_override(entry, row, "20260617")
        assert o is not None
        assert o["fit_amp_beta"] is None
        assert o["fit_amp_mae"] is None
        assert o["fit_amp_n"] is None

    def test_valuation_override_prefers_display_pair(self):
        """v1.9.27:槽位 rate/source 是 raw 训练口径,echo 必须优先消费成对的 display 口径,
        否则回显「raw 数值 + 校准标签」。"""
        entry = {
            "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            "pending_estimates": {"20260616": {
                "rate": 1.65, "nav_date": "20260616", "source": "拟合(海外)",
                "display_rate": 1.48, "display_source": "拟合·校准(海外)", "fit_amp_beta": 0.9,
            }},
        }
        row = {"region": "QDII", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "易方达全球优质企业混合(QDII)A", "shares": "100"}
        o = echo_valuation_override(entry, row, "20260617")
        assert o is not None
        assert o["est_rate"] == 1.48, "应取展示值而非 raw"
        assert o["est_source"] == "拟合·校准(海外)"

    def test_valuation_override_falls_back_when_display_pair_incomplete(self):
        """display 对缺任一半(老槽 / 休市摘章)→ 整体回退 raw 对,不混搭。"""
        entry = {
            "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            "pending_estimates": {"20260616": {
                "rate": 1.65, "nav_date": "20260616", "source": "拟合(海外)",
                "display_rate": 1.48,        # 有值但缺 display_source
            }},
        }
        row = {"region": "QDII", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "易方达全球优质企业混合(QDII)A", "shares": "100"}
        o = echo_valuation_override(entry, row, "20260617")
        assert o is not None
        assert o["est_rate"] == 1.65 and o["est_source"] == "拟合(海外)"

    def test_valuation_override_overnight_no_pending_uses_act(self):
        """echo_valuation_override:隔夜市场(纳指)滞后但 pending 缺失 → est_rate=act.rate(已确认)。"""
        entry = {"actual": {"date": "2026-06-15", "nav": "4.6440", "base_nav": "4.5070", "rate": 3.04},
                 "pending_estimates": {}}  # 无 06-16 pending
        row = {"region": "US", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "国泰纳斯达克100指数", "shares": "100"}
        o = echo_valuation_override(entry, row, "20260617")
        assert o is not None
        assert o["est_rate"] == 3.04
        assert o["est_source"] == "官方"

    def test_valuation_override_official_echo_rate_guard(self):
        """v1.10.13 W3:act.rate 不可用时,绝不把 row.est_rate(今日模型值)挂「官方 + high」。

        旧写法 `float(rate) if isinstance(rate, (int, float)) else row.get("est_rate")` 有两个
        口径错位:① rate 缺失 / 非数 → 回落今日模型估值,却仍标 est_source=官方、
        confidence=high、reason「昨日官方 echo(同源)」;② `isinstance(True, int)` 为真,
        bool 会变成「官方 +1.00%」。
        """
        for dirty_rate in (None, "3.04", {"a": 1}, float("nan"), float("inf"), True, False, 10**309):
            entry = {"actual": {"date": "2026-06-15", "nav": "4.6440",
                                "base_nav": "4.5070", "rate": dirty_rate},
                     "pending_estimates": {}}
            row = {"region": "US", "is_today_real": True, "est_source": "拟合(海外)",
                   "name": "国泰纳斯达克100指数", "shares": "100", "est_rate": -1.23}
            o = echo_valuation_override(entry, row, "20260617")
            assert o is not None, dirty_rate
            # 选 (b):保 echo 形状(日期 / 官方净值仍是 act 那一日),只把涨幅置空并降级。
            assert o["est_rate"] is None, dirty_rate
            assert o["est_rate_raw"] is None, dirty_rate
            assert o["est_rate"] != row["est_rate"], dirty_rate
            assert o["est_source"] == "官方"
            assert o["confidence"] == "low", dirty_rate
            assert o["confidence_reason"] == "官方净值涨幅缺失,当日涨幅暂缺"
            assert o["est_time"] == "2026-06-15" and o["effective_date"] == "2026-06-15"

    def test_valuation_override_official_echo_rate_zero_still_high(self):
        """合法 0.0 是「平盘」不是「缺失」,必须照常走 high echo(不被守门误伤)。"""
        entry = {"actual": {"date": "2026-06-15", "nav": "4.6440", "base_nav": "4.5070", "rate": 0.0},
                 "pending_estimates": {}}
        row = {"region": "US", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "国泰纳斯达克100指数", "shares": "100", "est_rate": -1.23}
        o = echo_valuation_override(entry, row, "20260617")
        assert o["est_rate"] == 0.0 and o["est_rate_raw"] == 0.0
        assert o["est_source"] == "官方" and o["confidence"] == "high"
        assert o["confidence_reason"] == "昨日官方 echo(同源)"

    def test_official_echo_rate_guard_keeps_daily_pnl_mirror_on_the_same_day(self):
        """镜像不变量:估值列置空涨幅的同一行,当日收益列仍是 act.date 那天的官方已确认收益。

        这正是选 (b)(保 echo 形状)而非 (a)(return None)的理由 —— (a) 会让估值列跳回
        「今日模型估值」,当日收益列却仍是昨日官方 echo,回到 v1.6.60 要消除的日期错位。
        """
        from decimal import Decimal
        entry = {"actual": {"date": "2026-06-15", "nav": "4.6440",
                            "base_nav": "4.5070", "rate": None},
                 "pending_estimates": {}}
        row = {"region": "US", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "国泰纳斯达克100指数", "shares": "100", "est_rate": -1.23}
        o = echo_valuation_override(entry, row, "20260617")
        r = _compute_position_daily_pnl(
            "018229", {"018229": entry}, row, "20260617",
            Decimal("100"), Decimal("4.5070"), Decimal("464.40"), Decimal("400"),
            name=row["name"],
        )
        # 当日收益走 shares×(act.nav − act.base_nav),不读 row.est_rate → 天然没有标签错位。
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert abs(r["estimated_daily_pnl"] - 100 * (4.6440 - 4.5070)) < 1e-6
        assert r["estimated_daily_pnl_source"] == "官方"
        # 两列的日期归属仍然同源同日(act.date),只是估值列的涨幅格如实留空。
        assert r["estimated_daily_pnl_time"] == o["est_time"] == "2026-06-15"

    def test_valuation_override_daytime_hk_none(self):
        """v1.6.61:港股=白天市场 → echo_valuation_override 返 None(估值列显示今日实时,不覆盖)。"""
        entry = {"actual": {"date": "2026-06-16", "nav": "1.1317", "base_nav": "1.1564", "rate": -2.14},
                 "intraday_pnl_snapshot": {"date": "20260617", "est_rate": 0.8, "est_time": "2026-06-17 13:34"}}
        row = {"region": "HK", "is_today_real": True, "est_source": "拟合(海外)",
               "name": "华安恒生科技ETF发起式联接(QDII)", "shares": "100"}
        assert echo_valuation_override(entry, row, "20260617") is None

    def test_valuation_override_ashare_none_and_unheld_overseas_now_covered(self):
        'A 股 → 仍返 None。'
        entry = {"actual": {"date": "2026-06-16", "nav": "1.0", "base_nav": "0.99", "rate": 1.0},
                 "intraday_pnl_snapshot": {"date": "20260617", "daily_est_pnl": "1.0"}}
        ashare = {"region": "A", "is_today_real": True, "shares": "100", "name": "华夏中证500ETF联接A"}
        assert echo_valuation_override(entry, ashare, "20260617") is None
        unheld = {"region": "QDII", "is_today_real": True, "shares": "0", "name": "易方达全球优质企业混合(QDII)A"}
        o = echo_valuation_override(entry, unheld, "20260617")
        assert o is not None
        assert o["est_source"] == "官方" and o["est_rate"] == 1.0
        assert o["est_time"] == "2026-06-16" and o["is_today_real"] is False
        # 缺 shares 键(老 mock / 纯估值行)同样按海外规则覆盖,不因取不到份额而静默跳过。
        no_shares = {"region": "QDII", "is_today_real": True, "name": "易方达全球优质企业混合(QDII)A"}
        assert echo_valuation_override(entry, no_shares, "20260617") is not None

    def test_valuation_override_ashare_weekend_echo_still_none(self):
        """codex P2-1:A 股周末(无今日 snapshot + is_today_real=False)→ _should_echo_yesterday=True,
        但 echo_valuation_override 必须靠 overseas 闸返 None,不能把 A 股估值列改写成「官方 echo」。"""
        entry = {"actual": {"date": "2026-06-13", "nav": "1.0", "base_nav": "0.99", "rate": 1.0}}
        ashare = {"region": "A", "is_today_real": False, "shares": "100", "name": "华夏中证500ETF联接A"}
        assert echo_valuation_override(entry, ashare, "20260615") is None

    def test_valuation_override_clears_model_metadata(self):
        """codex P2-2:覆盖隔夜市场 echo 行时,清掉原 monitor row 的今日模型元数据(candidates/FX),
        避免 detail 抽屉用今日候选/FX 解释一个昨日官方或 06-16 估值的数值。"""
        entry = {"actual": {"date": "2026-06-15", "nav": "4.6440", "base_nav": "4.5070", "rate": 3.04}}
        row = {"region": "US", "is_today_real": True, "shares": "100",
               "name": "国泰纳斯达克100指数"}  # v1.6.61:纳指=隔夜市场
        o = echo_valuation_override(entry, row, "20260617")
        assert o["candidates"] is None
        assert o["fx_adjustment_pp"] == 0.0
        assert o["fx_pair"] is None

    def test_sell_drift_rate_uses_pending_not_snapshot(self):
        """codex P2-3:海外滞后 echo_estimate 行,_resolve_today_est_rate 优先返「下一待确认日」
        pending 估值率(06-16),而非今日 snapshot(06-17)→ sell drift 与主行 held shares 同源。"""
        entry = {
            "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            "intraday_pnl_snapshot": {"date": "20260617", "est_rate": -0.57, "daily_est_pnl": "-93.96"},
            "pending_estimates": {"20260616": {"rate": 1.65, "nav_date": "20260616", "source": "拟合(海外)"}},
        }
        row = {"region": "QDII", "is_today_real": True, "shares": "100",
               "name": "易方达全球优质企业混合(QDII)A"}
        rate, has = _resolve_today_est_rate(entry, row, "20260617")
        assert has is True
        assert abs(float(rate) - 1.65) < 1e-9  # pending 06-16,不是 snapshot 的 -0.57


class TestErrorHistoryRouteV166:
    """v1.6.6:/api/error-history 真实 HTTP 路由级契约测试。

    test_error_history_service.py 已在 service 层验过 shape / 排序;这一层是
    真 FastAPI TestClient + JSON 序列化 + 鉴权 dep override,捕获 service 层
    测不到的:
    - 路由真的挂在 /api/error-history(改名 / 拆路由没人发现 → 前端 404)
    - JSON 序列化保留 items[] + aggregate{} + item 各字段类型
    - verify_session dep 真的在挡未登录(失败 401)

    auth/data patch 模式同 TestDashboardRouteV16。
    """

    @classmethod
    def setup_class(cls):
        app.dependency_overrides[verify_session] = lambda: "test-user"
        # v1.9.0:store 依赖压回 None → service 走 legacy 全局路径,类内 patch 的
        # load_funds/get_monitor_result 继续生效(不读真实 data/users/)
        app.dependency_overrides[current_user_store] = lambda: STORE
        cls.client = TestClient(app)

    @classmethod
    def teardown_class(cls):
        app.dependency_overrides.pop(verify_session, None)
        app.dependency_overrides.pop(current_user_store, None)

    def _hit(self, fund_list=None, cache=None):
        fund_list = fund_list if fund_list is not None else [
            {"code": "HELD", "name": "持仓 A", "shares": "100"},
        ]
        cache = cache if cache is not None else {
            "HELD": {
                "error_history": [
                    {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": "2026-05-20", "diff": 0.5, "source": "实时"},
                    {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS), "date": "2026-05-19", "diff": -0.3, "source": "拟合(海外)"},
                ],
                "error_offset": 0.05,
            },
        }
        with _funds(fund_list), \
             patch("web.services.error_history_service.load_cache_readonly", return_value=cache):
            return self.client.get("/api/error-history")

    def test_route_returns_200_json(self):
        r = self._hit()
        assert r.status_code == 200
        assert "application/json" in r.headers["content-type"]

    def test_payload_top_level_shape(self):
        """顶层 = {items: list, aggregate: dict};锁前端 ErrorHistoryPayload 契约。"""
        payload = self._hit().json()
        assert set(payload.keys()) == {"items", "aggregate", "scope"}
        assert isinstance(payload["items"], list)
        assert isinstance(payload["aggregate"], dict)

    def test_item_required_fields(self):
        """item 每一条必须含 code/name/samples/mae_5/mae_20/latest_diff/source_dist/
        history_preview/max_abs_diff/error_offset。前端 Top N + DetailDrawer 硬依赖。"""
        payload = self._hit().json()
        assert len(payload["items"]) == 1
        item = payload["items"][0]
        required = {
            "code", "name", "error_offset",
            "samples", "mae_5", "mae_20", "max_abs_diff", "latest_diff",
            "source_dist", "history_preview",
        }
        missing = required - set(item.keys())
        assert not missing, f"item 缺字段 {missing}(前端 Top N / DetailDrawer 硬依赖)"
        assert item["code"] == "HELD"
        assert item["samples"] == 2
        assert item["error_offset"] == 0.0
        assert isinstance(item["source_dist"], dict)
        assert isinstance(item["history_preview"], list)

    def test_aggregate_required_fields(self):
        """aggregate 同时给持仓、自选与总覆盖；误差均值仍只按持仓。"""
        payload = self._hit().json()
        agg = payload["aggregate"]
        assert set(agg.keys()) == {
            "total_held", "funds_with_data", "funds_with_offset",
            "avg_mae_5", "avg_mae_20", "total_watchlist", "total_tracked",
        }
        assert agg["total_held"] == 1
        assert agg["funds_with_data"] == 1
        assert agg["funds_with_offset"] == 0

    def test_error_history_offset_requires_same_source_forward_evidence(self):
        history = [
            {"candidate_versions": dict(_CANDIDATE_FORMULA_VERSIONS),
                "date": f"2026-04-{day:02d}",
                "diff": 0.4,
                "source": "拟合(海外)",
            }
            for day in range(1, 31)
        ]
        payload = self._hit(cache={
            "HELD": {"error_history": history, "error_offset": 0.4},
        }).json()

        assert payload["items"][0]["error_offset"] == 0.4
        assert payload["aggregate"]["funds_with_offset"] == 1

    def test_watchlist_funds_are_visible_but_do_not_pollute_held_aggregate(self):
        """零份额自选进入明细积累误差，持仓汇总仍只统计正份额。"""
        payload = self._hit(
            fund_list=[
                {"code": "HELD", "name": "持仓", "shares": "100"},
                {"code": "WATCH", "name": "观察", "shares": "0"},
            ],
            cache={
                "HELD": {"error_history": [{"date": "2026-05-20", "diff": 0.3}]},
                "WATCH": {"error_history": [{"date": "2026-05-20", "diff": 99.0}]},
            },
        ).json()
        codes = {it["code"] for it in payload["items"]}
        assert codes == {"HELD", "WATCH"}
        watch = next(it for it in payload["items"] if it["code"] == "WATCH")
        assert watch["has_position"] is False
        assert payload["aggregate"]["total_held"] == 1
        assert payload["aggregate"]["total_watchlist"] == 1
        assert payload["aggregate"]["funds_with_data"] == 1

    def test_empty_payload_when_no_holdings(self):
        """无持仓时 items=[],aggregate 字段全 0 / None,不返 500。"""
        r = self._hit(fund_list=[], cache={})
        assert r.status_code == 200
        payload = r.json()
        assert payload["items"] == []
        assert payload["aggregate"] == {
            "total_held": 0, "funds_with_data": 0, "funds_with_offset": 0,
            "avg_mae_5": None, "avg_mae_20": None,
            "total_watchlist": 0, "total_tracked": 0,
        }


# v1.8.17 类的 next-day 代表基金:场景原型是 018229 的 2026-07-07 事故;v1.9.18 018229
# 入表 us_same_day 后，夹具以显式覆盖延续 us_next_day 路径（行为断言原样保留）。
_NEXT_DAY_CODE = "999229"


class TestFreshestClosedSessionEstimateV1817:


    @pytest.fixture(autouse=True)
    def _explicit_next_day_fixture(self, monkeypatch):
        from core.valuation import nav_alignment
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, _NEXT_DAY_CODE, {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-09-28T00:00:00Z",
        })

    @staticmethod
    def _pin_session(monkeypatch, ymd):
        from core.valuation import nav_alignment
        monkeypatch.setattr(nav_alignment, "last_closed_us_session", lambda now_et=None: ymd)

    def _call(self, *, cache_entry, row, today, code, market_val=235.98, inflight_session=None):
        from decimal import Decimal
        cache = {code: cache_entry}
        return _compute_position_daily_pnl(
            code, cache, row, today, Decimal("100"), Decimal("2.3598"),
            Decimal(str(market_val)), Decimal("200.0"), inflight_session=inflight_session,
        )

    @staticmethod
    def _entry_next_day():
        return {
            "actual": {"date": "2026-07-03", "nav": "2.4314", "base_nav": "2.4241", "rate": 0.3},
            "pending_estimates": {

                "20260619": {"rate": 1.08, "nav_date": "20260619", "source": "拟合(海外)"},
                # 美股 0706 session(next-day 净值日 0707)昨夜收盘冻结的估值
                "20260707": {"rate": 0.667, "nav_date": "20260707", "source": "拟合(海外)"},
            },
        }

    _ROW_NEXT_DAY = {"region": "QDII", "is_today_real": False, "shares": "100",
                   "name": "易方达全球优质企业混合(QDII)A"}

    def test_next_day_holiday_hole_shows_freshest_estimate(self, monkeypatch):
        """018229(us_next_day)0707 白天:session 0706 → 净值日 0707 槽命中 → echo_estimate,
        不再因 0706 槽缺失(0703 假日无 session)回退 echo 07-03 官方。"""
        self._pin_session(monkeypatch, "20260706")
        r = self._call(cache_entry=self._entry_next_day(), row=dict(self._ROW_NEXT_DAY),
                       today="20260707", code=_NEXT_DAY_CODE)
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-07-07"
        assert abs(r["estimated_daily_pnl"] - 235.98 * 0.667 / 100) < 1e-6
        assert r["estimated_daily_pnl_source"] == "拟合(海外)"
        assert r["pnl_est_confidence"] == "medium"

    def test_same_day_mode_picks_session_day_not_inflight_slot(self, monkeypatch):
        """016452(us_same_day)0707 白天:目标=session 当日 0706(与原 next_confirm 同槽,
        行为不变);今日 0707 槽是白天 ETF 代理在途值,不得选中。"""
        self._pin_session(monkeypatch, "20260706")
        entry = {
            "actual": {"date": "2026-07-03", "nav": "1.8000", "base_nav": "1.8011", "rate": -0.06},
            "pending_estimates": {
                "20260706": {"rate": 0.18, "nav_date": "20260706", "source": "拟合(海外)"},
                "20260707": {"rate": 0.05, "nav_date": "20260707", "source": "拟合(海外)"},
            },
        }
        row = {"region": "US", "is_today_real": True, "shares": "100", "name": "南方纳斯达克100指数发起(QDII)A"}
        r = self._call(cache_entry=entry, row=row, today="20260707", code="016452", market_val=180.0)
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-07-06"
        assert abs(r["estimated_daily_pnl"] - 180.0 * 0.18 / 100) < 1e-6

    @pytest.mark.parametrize(
        "today,closed_session,expected_date,expected_rate",
        [
            ("20260810", "20260807", "2026-08-07", 0.18),
            ("20260811", "20260810", "2026-08-10", 0.27),
        ],
    )
    def test_018229_keeps_existing_ui_date_attribution(
        self, monkeypatch, today, closed_session, expected_date, expected_rate,
    ):
        """v1.9.36 明示不改汇总归属：8/10 看 8/7，8/11 看 8/10。"""
        self._pin_session(monkeypatch, closed_session)
        entry = {
            "actual": {
                "date": "2026-08-06", "nav": "2.0000",
                "base_nav": "1.9900", "rate": 0.50,
            },
            "pending_estimates": {
                "20260807": {
                    "rate": 0.18, "nav_date": "20260807", "source": "拟合(海外)",
                },
                "20260810": {
                    "rate": 0.27, "nav_date": "20260810", "source": "拟合(海外)",
                },
            },
        }
        row = {
            "region": "QDII", "is_today_real": False, "shares": "100",
            "name": "易方达全球优质企业混合(QDII)A",
        }

        result = self._call(
            cache_entry=entry, row=row, today=today, code="018229", market_val=200.0,
        )

        assert result["estimated_daily_pnl_status"] == "echo_estimate"
        assert result["estimated_daily_pnl_time"] == expected_date
        # 海外累计版(方案 §3.3):8/11 看 8/10 时 8/7 净值日仍未确认(act 08-06)→ 起点 =
        # 08-06 官净 × (1 + 0.18%) 串接推算,不再直接套最新官净;8/10 看 8/7 起点即官净。
        chain_growth = 1.0018 if today == "20260811" else 1.0
        assert result["estimated_daily_pnl"] == pytest.approx(200.0 * chain_growth * expected_rate / 100)
        if today == "20260811":
            assert result["preview_accumulation"] is None  # 无 strategy → 非场次感知,不出明细
            assert "串接 1 个未确认日推算" in result["pnl_est_reason"]

    def test_same_day_evening_after_official_echoes_official(self, monkeypatch):
        """016452 0707 晚(美股 0707 session 在途,helper 回 0706):0706 已确认 → 目标==act
        不触发;next_confirm(0706)=0707 不滞后 → echo_official 07-06。在途 session 绝不显示。"""
        self._pin_session(monkeypatch, "20260706")
        entry = {
            "actual": {"date": "2026-07-06", "nav": "1.8020", "base_nav": "1.8000", "rate": 0.11},
            "pending_estimates": {"20260707": {"rate": 0.05, "nav_date": "20260707", "source": "拟合(海外)"}},
        }
        row = {"region": "US", "is_today_real": False, "shares": "100", "name": "南方纳斯达克100指数发起(QDII)A"}
        r = self._call(cache_entry=entry, row=row, today="20260707", code="016452")
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_time"] == "2026-07-06"
        assert r["estimated_daily_pnl_source"] == "官方"

    def test_next_day_keeps_estimate_after_older_official_arrives(self, monkeypatch):
        """018229 0707 晚:0706 官净落地(act=0706)后,最近收盘 session 估值(净值日 0707)
        仍是最新未确认 → 继续展示 echo_estimate,官方列由 act 承载。"""
        self._pin_session(monkeypatch, "20260706")
        entry = self._entry_next_day()
        entry["actual"] = {"date": "2026-07-06", "nav": "2.4310", "base_nav": "2.4314", "rate": -0.02}
        r = self._call(cache_entry=entry, row=dict(self._ROW_NEXT_DAY), today="20260707", code=_NEXT_DAY_CODE)
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-07-07"

    def test_target_slot_missing_falls_back_to_next_confirm(self, monkeypatch):
        """主选槽缺失(引擎当晚没跑等)→ 回退 v1.6.60「下一待确认日」逻辑,行为与旧版一致。"""
        self._pin_session(monkeypatch, "20260617")  # 目标净值日 0618,槽不存在
        entry = {
            "actual": {"date": "2026-06-15", "nav": "2.3598", "base_nav": "2.2082", "rate": 6.87},
            "pending_estimates": {"20260616": {"rate": 1.65, "nav_date": "20260616", "source": "拟合(海外)"}},
        }
        r = self._call(cache_entry=entry, row=dict(self._ROW_NEXT_DAY), today="20260617", code=_NEXT_DAY_CODE)
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-06-16"
        assert abs(r["estimated_daily_pnl"] - 235.98 * 1.65 / 100) < 1e-6

    def test_valuation_override_mirrors_freshest(self, monkeypatch):
        """估值列镜像同源:est_rate=0.667(raw)、est_time=净值日 0707、medium + 未出净值 reason。"""
        self._pin_session(monkeypatch, "20260706")
        o = echo_valuation_override(self._entry_next_day(), dict(self._ROW_NEXT_DAY), "20260707", code=_NEXT_DAY_CODE)
        assert o is not None
        assert o["est_rate"] == 0.667
        assert o["est_time"] == "2026-07-07"
        assert o["effective_date"] == "2026-07-07"
        assert o["confidence"] == "medium"
        assert "2026-07-07" in (o["confidence_reason"] or "")
        assert o["is_today_real"] is False

    def test_resolve_today_est_rate_uses_freshest(self, monkeypatch):
        """sell drift / 虚拟行同源:_resolve_today_est_rate 优先返最近收盘 session 估值率。"""
        from decimal import Decimal
        self._pin_session(monkeypatch, "20260706")
        rate, has = _resolve_today_est_rate(self._entry_next_day(), dict(self._ROW_NEXT_DAY),
                                            "20260707", code=_NEXT_DAY_CODE)
        assert has is True
        assert rate == Decimal("0.667")

    def test_same_day_deep_lag_shows_freshest_not_oldest(self, monkeypatch):

        self._pin_session(monkeypatch, "20260706")
        entry = {
            "actual": {"date": "2026-07-02", "nav": "1.7900", "base_nav": "1.8170", "rate": -1.49},
            "pending_estimates": {
                "20260703": {"rate": 0.42, "nav_date": "20260703", "source": "拟合(海外)"},
                "20260706": {"rate": 0.18, "nav_date": "20260706", "source": "拟合(海外)"},
            },
        }
        row = {"region": "US", "is_today_real": False, "shares": "100", "name": "建信纳斯达克100指数(QDII)A人民币"}
        r = self._call(cache_entry=entry, row=row, today="20260707", code="539001", market_val=179.0)
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-07-06"
        assert abs(r["estimated_daily_pnl"] - 179.0 * 0.18 / 100) < 1e-6

    def test_non_us_overnight_uses_us_clock_conservatively(self, monkeypatch):

        self._pin_session(monkeypatch, "20260706")
        entry = {
            "actual": {"date": "2026-07-03", "nav": "2.0000", "base_nav": "1.9900", "rate": 0.50},
            "pending_estimates": {"20260706": {"rate": -0.33, "nav_date": "20260706", "source": "拟合(海外)"}},
        }
        row = {"region": "QDII", "is_today_real": False, "shares": "100", "name": "华夏国证德国30ETF发起式联接A"}
        r = self._call(cache_entry=entry, row=row, today="20260707", code="000000", market_val=200.0)
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-07-06"
        assert abs(r["estimated_daily_pnl"] - 200.0 * -0.33 / 100) < 1e-6

    def test_get_valuation_payload_integration_applies_override(self, monkeypatch):

        from datetime import date
        self._pin_session(monkeypatch, "20260706")
        monitor = {"results": [{
            "code": "016452", "name": "南方纳斯达克100指数发起(QDII)A", "shares": 100,
            "region": "US", "is_today_real": True, "est_rate": 0.05, "est_source": "拟合(海外)",
        }], "market_times": {}, "cached": False, "server_elapsed_ms": 1.0}
        cache = {"016452": {
            "actual": {"date": "2026-07-03", "nav": "1.8000", "base_nav": "1.8011", "rate": -0.06},
            "pending_estimates": {
                "20260706": {"rate": 0.18, "nav_date": "20260706", "source": "拟合(海外)"},
                "20260707": {"rate": 0.05, "nav_date": "20260707", "source": "拟合(海外)"},
            },
        }}
        captured = []
        with patch("web.services.api_service.get_monitor_result", return_value=monitor), \
             patch("web.services.api_service.load_cache_readonly", return_value=cache), \
             _funds([]), \
             patch("web.services.api_service.display_evidence.record_display_batch",
                   side_effect=lambda rows, **_: captured.extend(rows) or True), \
             patch("web.services.api_service.today_bjt", return_value=date(2026, 7, 7)):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        assert f["est_rate"] == 0.18
        assert f["est_time"] == "2026-07-06"
        assert f["confidence"] == "medium"
        assert f["is_today_real"] is False
        assert captured[0]["effective_date"] == "2026-07-06"
        assert captured[0]["_display_pending"] is True

    def test_midnight_window_fallback_gate_blocks_inflight(self, monkeypatch):
        'codex round-2 P2-1:北京跨零点窗口(00:00~04:00,today 已 +1、美股 0707 session 在途。'
        self._pin_session(monkeypatch, "20260706")
        entry = {
            "actual": {"date": "2026-07-06", "nav": "1.8020", "base_nav": "1.8000", "rate": 0.11},
            "pending_estimates": {"20260707": {"rate": 0.05, "nav_date": "20260707", "source": "拟合(海外)"}},
        }
        row = {"region": "US", "is_today_real": False, "shares": "100", "name": "南方纳斯达克100指数发起(QDII)A"}
        r = self._call(cache_entry=entry, row=row, today="20260708", code="016452")
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_time"] == "2026-07-06"

    def test_midnight_window_proxy_anchor_rolls_when_inflight_snapshot_given(self, monkeypatch):
        '§7。'
        self._pin_session(monkeypatch, "20260706")
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "sh513100"},
            "actual": {"date": "2026-07-06", "nav": "1.8020", "base_nav": "1.8000", "rate": 0.11},
            "pending_estimates": {"20260707": {"rate": 0.05, "nav_date": "20260707", "source": "拟合(海外)"}},
        }
        row = {"region": "QDII", "is_today_real": False, "shares": "100", "name": "嘉实全球产业升级股票发起式(QDII)A"}
        midnight = self._call(cache_entry=entry, row=row, today="20260708", code="017730",
                              inflight_session="20260707")
        assert midnight["estimated_daily_pnl_status"] == "echo_estimate"
        assert midnight["estimated_daily_pnl_time"] == "2026-07-07"
        assert midnight["estimated_daily_pnl_source"] == "拟合(海外)"
        assert abs(midnight["estimated_daily_pnl"] - 235.98 * 0.05 / 100) < 1e-9
        self._pin_session(monkeypatch, "20260707")
        after_close = self._call(cache_entry=entry, row=row, today="20260708", code="017730")
        assert midnight == after_close

    def test_midnight_window_real_us_anchor_without_inflight_record_stays_blocked(self, monkeypatch):
        """对照:真外盘 us 锚同一窗口、同样拿到在途快照,但 0707 槽没有 phase=inflight 记录
        (monitor 停跑留下的旧槽)→ 不开新场(v1.10.14),仍 echo_official 0706;§7 不放宽它。"""
        self._pin_session(monkeypatch, "20260706")
        entry = {
            "strategy": {"algo_id": "INDEX", "anchor": "usIXIC"},
            "actual": {"date": "2026-07-06", "nav": "1.8020", "base_nav": "1.8000", "rate": 0.11},
            "pending_estimates": {"20260707": {"rate": 0.05, "nav_date": "20260707", "source": "拟合(海外)"}},
        }
        row = {"region": "US", "is_today_real": False, "shares": "100", "name": "南方纳斯达克100指数发起(QDII)A"}
        r = self._call(cache_entry=entry, row=row, today="20260708", code="016452",
                       inflight_session="20260707")
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_time"] == "2026-07-06"

    def test_after_us_close_midnight_window_rolls_to_new_session(self, monkeypatch):
        """同场景美股收盘后(closed_session 滚到 0707):主选目标 0707 命中,估值正常滚动。"""
        self._pin_session(monkeypatch, "20260707")
        entry = {
            "actual": {"date": "2026-07-06", "nav": "1.8020", "base_nav": "1.8000", "rate": 0.11},
            "pending_estimates": {"20260707": {"rate": 1.20, "nav_date": "20260707", "source": "拟合(海外)"}},
        }
        row = {"region": "US", "is_today_real": False, "shares": "100", "name": "南方纳斯达克100指数发起(QDII)A"}
        r = self._call(cache_entry=entry, row=row, today="20260708", code="016452")
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-07-07"


class TestOverseasInflightEstimateV11014:
    """v1.10.14 方案 A′:估值列在美股在途时段(北京 21:30 起)显示在途 session 的盘中估值。

    场景锚定 2026-09-11/12:9 只海外基金全部 us_same_day —— 美股 09-11 session 的净值日
    就是 09-11,官净 09-12 晚才发布。北京 09-11 21:30 美股开盘后,估值列改显 09-11 槽的
    盘中值(此前显示的是被隔夜 carry 冻结回今晨的 09-10 口径)。

    ★ 只动**估值列**:同一批夹具下 _compute_position_daily_pnl / _resolve_today_est_rate
      的断言在本类里逐条守住「当日收益不跟在途」。
    """

    _SAME_DAY_CODE = "016452"          # us_same_day + 真外盘 us 锚
    _NAME = "南方纳斯达克100指数发起(QDII)A"
    _NEXT_DAY_MODE_CODE = "999229"     # 测试夹具显式覆盖为 us_next_day

    @pytest.fixture(autouse=True)
    def _explicit_next_day_fixture(self, monkeypatch):
        from core.valuation import nav_alignment
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, self._NEXT_DAY_MODE_CODE, {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-09-28T00:00:00Z",
        })

    @staticmethod
    def _row(**kw):
        row = {"region": "US", "is_today_real": False, "shares": "100",
               "name": TestOverseasInflightEstimateV11014._NAME}
        row.update(kw)
        return row

    @staticmethod
    def _inflight_slot(rate, target, session, updated_at="2026-09-11 23:41", slot_updated_at=True):
        """在途槽:海外累计版起,在途展示要求该场确有 phase=inflight 的场次记录(钟点到了但
        只有上一场行情时不开新场)。slot_updated_at=False 模拟老槽无顶层 updated_at。"""
        slot = {"rate": rate, "nav_date": target, "source": "拟合(海外)",
                "sessions_version": 1, "sessions": {session: {
                    "session_date": session, "target_nav_date": target, "raw_rate": rate,
                    "raw_source": "拟合(海外)", "raw_method": "fit", "phase": "inflight",
                    "updated_at": updated_at, "compoundable": True,
                }}}
        if slot_updated_at:
            slot["updated_at"] = updated_at
        return slot

    @staticmethod
    def _entry(*, act_date="2026-09-10", anchor="usIXIC", slots=None):

        return {
            "strategy": {"anchor": anchor, "algo_id": "FIT"},
            "actual": {"date": act_date, "nav": "1.8100", "base_nav": "1.8000", "rate": 0.56},
            "pending_estimates": slots if slots is not None else {
                "20260911": TestOverseasInflightEstimateV11014._inflight_slot(
                    1.16, "20260911", "20260911"),
            },
        }

    def _override(self, entry, row=None, *, today="20260911", code=None,
                  closed="20260910", inflight="20260911"):
        return echo_valuation_override(
            entry, row if row is not None else self._row(), today,
            code=code or self._SAME_DAY_CODE,
            closed_session=closed, inflight_session=inflight,
        )

    # ---- 主路径 ----
    def test_inflight_shows_slot_intraday_value(self):
        o = self._override(self._entry())
        assert o is not None
        assert o["est_rate"] == 1.16 and o["est_rate_raw"] == 1.16
        assert o["est_source"] == "拟合·盘中(海外)"
        # 日期契约同既有 pending 分支:est_time / effective_date 都是**净值日**
        assert o["est_time"] == "2026-09-11" and o["effective_date"] == "2026-09-11"
        assert o["confidence"] == "low"
        assert o["confidence_reason"] == "2026-09-11 盘中估值(美股在途,截至 23:41)"
        assert o["is_today_real"] is False
        # band / offset / candidates / FX / β 全部按 base 清空(与其它 echo 分支同批)
        assert o["est_rate_low"] is None and o["est_rate_high"] is None
        assert o["est_rate_band"] is None and o["est_rate_band_source"] is None
        assert o["error_offset"] is None and o["candidates"] is None
        assert o["fit_amp_beta"] is None and o["fx_pair"] is None
        # 海外累计版:估算净值 = 起点净值(最近官净 1.81)× (1 + 1.16%),不再留空
        from decimal import Decimal
        assert o["est_nav"] == Decimal("1.8310")
        assert o["est_accumulation"]["base_kind"] == "official"
        assert o["est_accumulation"]["includes_inflight"] is True

    def test_inflight_without_updated_at_drops_the_time_suffix(self):
        """老槽 / 手改 cache 无 updated_at → 文案退化为不带「截至」,绝不猜时间。"""
        entry = self._entry(slots={
            "20260911": self._inflight_slot(1.16, "20260911", "20260911", slot_updated_at=False),
        })
        o = self._override(entry)
        assert o["confidence_reason"] == "2026-09-11 盘中估值(美股在途)"

    def test_inflight_ignores_malformed_updated_at(self):
        for bad in ("", 2341, None, "2026-09-11 2341", {"a": 1}, "2026-09-11 ab:cd"):
            slot = self._inflight_slot(1.16, "20260911", "20260911")
            slot["updated_at"] = bad
            entry = self._entry(slots={"20260911": slot})
            o = self._override(entry)
            assert "截至" not in o["confidence_reason"], bad

    def test_inflight_accepts_bare_hhmm_updated_at(self):
        """契约是「尾部 HH:MM」——裸 HH:MM 与完整 "YYYY-MM-DD HH:MM" 同样认。"""
        slot = self._inflight_slot(1.16, "20260911", "20260911")
        slot["updated_at"] = "23:41"
        entry = self._entry(slots={"20260911": slot})
        assert self._override(entry)["confidence_reason"].endswith("截至 23:41)")

    def test_inflight_applies_to_watchlist_rows(self):

        o = self._override(self._entry(), row=self._row(shares="0"))
        assert o is not None and o["est_source"] == "拟合·盘中(海外)"
        assert o["est_rate"] == 1.16

    def test_next_day_mode_targets_next_china_workday(self):
        'us_next_day 基金的在途目标 = next_china_workday(在途 session):09-11(周五)→ 09-14。'
        entry = self._entry(act_date="2026-09-11", slots={
            "20260914": self._inflight_slot(-0.42, "20260914", "20260911",
                                            updated_at="2026-09-12 01:05"),
        })
        row = self._row(name="易方达全球优质企业混合(QDII)A", region="QDII")
        o = self._override(entry, row=row, today="20260912", code=self._NEXT_DAY_MODE_CODE)
        assert o is not None
        assert o["est_rate"] == -0.42
        assert o["est_time"] == "2026-09-14" and o["effective_date"] == "2026-09-14"
        assert o["confidence_reason"] == "2026-09-14 盘中估值(美股在途,截至 01:05)"

    def test_next_day_mode_evening_window_stays_on_pending(self):
        '结构性结论(非 bug):next-day 基金在北京 21:30~24:00 恒不切在途。'
        entry = self._entry(act_date="2026-09-10", slots={
            "20260911": {"rate": 0.31, "nav_date": "20260911", "source": "拟合(海外)"},
            "20260914": {"rate": -0.42, "nav_date": "20260914", "source": "拟合(海外)"},
        })
        row = self._row(name="易方达全球优质企业混合(QDII)A", region="QDII")
        o = self._override(entry, row=row, code=self._NEXT_DAY_MODE_CODE)
        assert o["est_rate"] == 0.31 and o["est_time"] == "2026-09-11"
        assert o["est_source"] == "拟合(海外)" and o["confidence"] == "medium"

    # ---- 闸门:任一不过就回落现行为 ----
    def test_no_inflight_session_keeps_current_behaviour(self):
        """美股收盘后(北京 04:00 起)inflight_session=None → 现行为「净值日估值(官净未出)」。"""
        entry = self._entry(act_date="2026-09-09", slots={
            "20260910": {"rate": 0.31, "nav_date": "20260910", "source": "拟合(海外)"},
            "20260911": {"rate": 1.16, "nav_date": "20260911", "source": "拟合(海外)"},
        })
        o = self._override(entry, inflight=None)
        assert o["est_rate"] == 0.31
        assert o["est_source"] == "拟合(海外)"
        assert o["est_time"] == "2026-09-10"
        assert o["confidence"] == "medium"
        assert o["confidence_reason"] == "2026-09-10 估值(官方净值未出)"

    def test_previous_session_not_confirmed_keeps_pending_estimate(self):

        entry = self._entry(act_date="2026-09-09", slots={
            "20260910": {"rate": 0.31, "nav_date": "20260910", "source": "拟合(海外)"},
            "20260911": {"rate": 1.16, "nav_date": "20260911", "source": "拟合(海外)",
                         "updated_at": "2026-09-11 23:41"},
        })
        o = self._override(entry)
        assert o["est_time"] == "2026-09-10" and o["est_rate"] == 0.31
        assert o["est_source"] == "拟合(海外)" and o["confidence"] == "medium"

    def test_us_holiday_has_no_slot_for_that_nav_date(self):
        """美股假日:纯钟点仍判在途,但 us 锚当天拿不到行情 → 槽 key 停在上一 session 的
        净值日,目标槽缺失 → 回落现行为(echo 已确认官方)。"""
        entry = self._entry(slots={
            "20260910": {"rate": 0.31, "nav_date": "20260910", "source": "拟合(海外)"},
        })
        o = self._override(entry)
        assert o["est_source"] == "官方"
        assert o["est_rate"] == 0.56 and o["est_time"] == "2026-09-10"
        assert o["confidence"] == "high"

    def test_cn_etf_proxy_anchor_is_excluded(self):
        """CN-listed ETF 代理锚(sh513100 等)的同日槽是 **A 股**下午 15:00 就冻结的代理值,
        不是美股盘中值;美股假日当天它照样产槽。故在途分支只放行真外盘 us 锚。"""
        o = self._override(self._entry(anchor="sh513100"))
        assert o["est_source"] == "官方" and o["est_rate"] == 0.56

    def test_missing_or_dirty_strategy_is_excluded(self):
        for strategy in (None, {}, "junk", {"anchor": None}, {"anchor": "hkHSI"}):
            entry = self._entry()
            if strategy is None:
                entry.pop("strategy")
            else:
                entry["strategy"] = strategy
            o = self._override(entry)
            assert o["est_source"] == "官方", strategy

    def test_market_closed_row_flag_blocks_inflight(self):
        """monitor 已按 _us_has_today_quote 确判美股整日休市 → 在途分支立即让位。"""
        o = self._override(self._entry(), row=self._row(market_closed_today="美股"))
        assert o["est_source"] == "官方" and o["est_rate"] == 0.56

    def test_non_finite_slot_rate_falls_back(self):
        """rate 不可用(缺失 / NaN / inf / 超大整数 / 非数)→ 回落现行为。

        口径与既有 pending 分支 `_slot_result` 严格同一把尺子(都走 safe_finite):
        `"1.16"` / `True` 这类可转有限 float 的值照旧放行,不在本闸范围内 ——
        本批不单方面收紧 pending 槽的既有类型语义。
        """
        for bad in (None, float("nan"), float("inf"), 10**309, "junk", {"a": 1}):
            entry = self._entry(slots={
                "20260911": {"rate": bad, "nav_date": "20260911", "source": "拟合(海外)"},
            })
            o = self._override(entry)
            assert o["est_source"] == "官方", bad

    def test_ashare_and_daytime_market_still_none(self):
        """A 股 / 港股白天市场:在途 session 非空也不得被覆盖(隔夜闸在最前)。

        B 批起隔夜身份结构证据优先(真 us 锚即隔夜,名称只是兜底),夹具须用与市场一致的锚:
        A 股锚 sh000300 / hk 真外盘锚 hkHSTECH。旧夹具「usIXIC + A 股名」在新判据下是隔夜目标
        (真 us 锚改名后仍受保护,见 tests/test_overnight_identity.py),不再能代表白天市场。
        """
        # 白天市场对照组的基金代码不能用 016452:它有显式美股净值适用日配置(§4.3 第二档证据),
        # 三档判据下无论锚 / 名称都是隔夜目标;换一个无显式配置的代码。
        ashare = self._row(name="华夏中证500ETF联接A", region="A")
        assert self._override(self._entry(anchor="sh000300"), row=ashare, code="999228") is None
        hk = self._row(name="华安恒生科技ETF发起式联接(QDII)", region="HK", is_today_real=True)
        assert self._override(self._entry(anchor="hkHSTECH"), row=hk, code="999228") is None
        # 反向:真 us 锚 + 去关键字名 → 仍是隔夜目标,进在途分支(不再被名称漏掉)
        renamed = self._row(name="华夏100指数联接A", region="A")
        assert self._override(self._entry(anchor="usIXIC"), row=renamed, code="999228") is not None

    # ---- 非目标:当日收益 / sell drift 不跟在途 ----
    def test_daily_pnl_and_sell_drift_never_follow_inflight(self):
        """同一夹具:当日收益列仍走已收盘 session / 官方口径,不读在途值。"""
        entry = self._entry()
        row = self._row()
        r = _compute_position_daily_pnl(
            self._SAME_DAY_CODE, {self._SAME_DAY_CODE: entry}, row, "20260911",
            Decimal("100"), Decimal("1.8100"), Decimal("181.0"), Decimal("170.0"),
            name=self._NAME, closed_session="20260910",
        )
        # 09-10 官净已落账、09-11 在途 → 当日收益 echo 09-10 官方,绝不用 1.16
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_time"] == "2026-09-10"
        assert r["estimated_daily_pnl_source"] == "官方"
        rate, has = _resolve_today_est_rate(entry, row, "20260911",
                                            code=self._SAME_DAY_CODE, closed_session="20260910",
                                            name=self._NAME)
        assert (rate, has) == (None, False)

    def test_inflight_helper_is_not_wired_into_next_confirm(self):
        """_overseas_next_confirm_estimate 的既有语义不变:它永不选中在途 session。"""
        from web.services.daily_pnl_service import _overseas_next_confirm_estimate
        entry = self._entry()
        got = _overseas_next_confirm_estimate(entry, self._row(), "20260911",
                                              name=self._NAME, code=self._SAME_DAY_CODE,
                                              closed_session="20260910")
        assert got is None   # 09-10 已确认、09-11 在途 → 无可选槽

    # ---- payload 串联 ----
    def test_get_valuation_payload_applies_inflight(self, monkeypatch):
        """payload 级钟快照:同一请求内 closed / inflight 取自同一只美东钟,一起穿透下去。"""
        from datetime import date, datetime
        from core.valuation import nav_alignment
        # 美东 2026-09-11 10:00(盘中)= 北京 09-11 22:00
        monkeypatch.setattr(nav_alignment, "now_us_eastern",
                            lambda: datetime(2026, 9, 11, 10, 0))
        monitor = {"results": [{
            "code": self._SAME_DAY_CODE, "name": self._NAME, "shares": 100,
            "region": "US", "is_today_real": True, "est_rate": -0.65,
            "est_source": "拟合(海外)", "confidence": "medium",
        }], "market_times": {}, "cached": False, "server_elapsed_ms": 1.0}
        cache = {self._SAME_DAY_CODE: self._entry()}
        with patch("web.services.api_service.get_monitor_result", return_value=monitor), \
             patch("web.services.api_service.load_cache_readonly", return_value=cache), \
             _funds([]), \
             patch("web.services.api_service.today_bjt", return_value=date(2026, 9, 11)):
            payload = get_valuation_payload(STORE)
        f = payload["funds"][0]
        assert f["est_rate"] == 1.16                 # 非 monitor row 的冻结 -0.65
        assert f["est_source"] == "拟合·盘中(海外)"
        assert f["effective_date"] == "2026-09-11"
        assert f["confidence"] == "low"
        assert f["is_today_real"] is False
        # 模型质量仍取 override **之前** 的真实模型判断,不被在途标签改写
        assert f["model_confidence"] == "medium"

"""v1.9.40 UI-SEMANTICS:「模型质量」与「数据披露状态」两维拆分契约。

守三条不变量:
1. 底层模型 low + echo 覆盖后,`model_confidence` / `pnl_model_confidence` 仍是 low
   —— 官方 echo 不得把低质量模型「升级」成高质量;
2. 「官净未披露 / 沿用昨日结算」不得表达成模型低可信 —— 这类行模型质量为 N/A(None),
   数据状态由 `data_status` 承载;
3. `data_status` 是两台既有状态机的确定性投影,不引入新判断。
"""
import pytest

from web.services.valuation_semantics import (
    DATA_STATUS_AWAITING,
    DATA_STATUS_CLEARED,
    DATA_STATUS_CLOSED,
    DATA_STATUS_CONFIRMED,
    DATA_STATUS_ECHO_OFFICIAL,
    DATA_STATUS_ESTIMATE,
    DATA_STATUS_LIVE,
    DATA_STATUS_LOCKED,
    DATA_STATUS_MISSING,
    DATA_STATUS_PENDING,
    DATA_STATUS_VALUES,
    derive_data_status,
    derive_model_confidence,
    is_lifecycle_source,
)


class TestIsLifecycleSource:
    @pytest.mark.parametrize("src", [None, "", "   ", "官方"])
    def test_lifecycle_sources(self, src):
        assert is_lifecycle_source(src) is True

    @pytest.mark.parametrize("src", [
        "实时", "拟合", "拟合(海外)", "拟合·校准", "混合", "均值",
        "持仓穿透", "实时(降级)",
    ])
    def test_model_sources(self, src):
        assert is_lifecycle_source(src) is False


class TestDeriveModelConfidence:
    def test_official_published_high_is_not_a_model_verdict(self):
        """classify_confidence #2「官方已公布净值」= high —— 不是模型准,是官净出了。"""
        assert derive_model_confidence("官方", "high", "官方已公布净值") == (None, None)

    def test_official_stale_fallback_low_is_not_model_low(self):
        """★ classify_confidence #3:沿用昨日结算 = 数据缺口,不得读成「模型低可信」。"""
        assert derive_model_confidence("官方", "low", "无可用 GSZ/拟合,沿用昨日结算净值") == (None, None)

    def test_missing_source_is_not_model_low(self):
        assert derive_model_confidence(None, "low", "估值源缺失,沿用昨日结算") == (None, None)
        assert derive_model_confidence("", "low", "估值源缺失,沿用昨日结算") == (None, None)

    @pytest.mark.parametrize("conf", ["low", "medium", "high"])
    def test_real_model_sources_pass_through(self, conf):
        out = derive_model_confidence("拟合", conf, "reason-x")
        assert out == (conf, "reason-x")

    def test_bond_mean_stays_a_model_verdict(self):
        """「均值」是个弱模型,不是生命周期兜底 —— medium 原样透出。"""
        assert derive_model_confidence("均值", "medium", "债券均值兜底") == ("medium", "债券均值兜底")


class TestDeriveDataStatus:
    @pytest.mark.parametrize("est,off,closed,expected", [
        ("cleared_today", "confirmed_today", None, DATA_STATUS_CLEARED),
        ("locked_intraday", "confirmed_today", None, DATA_STATUS_CONFIRMED),
        ("echo_official", "stale", None, DATA_STATUS_ECHO_OFFICIAL),
        ("echo_estimate", "stale", None, DATA_STATUS_PENDING),
        ("locked_intraday", "stale", None, DATA_STATUS_LOCKED),
        ("live_row", "missing", None, DATA_STATUS_LIVE),
        ("mean_estimate", "stale", None, DATA_STATUS_ESTIMATE),
        ("missing", "missing", "美股", DATA_STATUS_CLOSED),
        ("missing", "stale", None, DATA_STATUS_AWAITING),
        ("missing", "missing", None, DATA_STATUS_MISSING),
        (None, None, None, DATA_STATUS_MISSING),
    ])
    def test_projection(self, est, off, closed, expected):
        assert derive_data_status(est, off, closed) == expected

    def test_official_confirmed_beats_estimate_paths(self):
        """官方最权威:今日官净确认时,不管估值链是 locked / live / echo 都落 confirmed。"""
        for est in ("locked_intraday", "live_row", "mean_estimate", "echo_official", "echo_estimate", "missing"):
            assert derive_data_status(est, "confirmed_today") == DATA_STATUS_CONFIRMED

    def test_closed_does_not_hide_a_real_estimate(self):
        """休市标只在估值链无值时生效,不覆盖真有值的 locked/live。"""
        assert derive_data_status("locked_intraday", "missing", "美股") == DATA_STATUS_LOCKED
        assert derive_data_status("missing", "missing", "美股") == DATA_STATUS_CLOSED

    def test_all_outputs_are_known_values(self):
        for est in ("cleared_today", "echo_official", "echo_estimate", "locked_intraday",
                    "live_row", "mean_estimate", "missing", None, "unknown_future_state"):
            for off in ("confirmed_today", "stale", "missing", None):
                for closed in (None, "", "美股"):
                    assert derive_data_status(est, off, closed) in DATA_STATUS_VALUES

    def test_unknown_states_degrade_safely(self):
        """后端日后新增状态名时不得炸 —— 落最保守的 missing,不冒充有数据。"""
        assert derive_data_status("brand_new_state", "missing") == DATA_STATUS_MISSING


# ─── service 层集成:echo 覆盖不得改写模型质量 ────────────────────────────

from decimal import Decimal  # noqa: E402

from web.services.daily_pnl_service import _compute_position_daily_pnl  # noqa: E402
from tests.store_helpers import FakeStore  # noqa: E402


def _pnl(*, cache_entry, row, today, code="991811", shares=100, nav="2.1500",
         market_val=235.98, total_cost=200.0, name=None):
    return _compute_position_daily_pnl(
        code, {code: cache_entry}, row, today, Decimal(str(shares)), Decimal(str(nav)),
        Decimal(str(market_val)), Decimal(str(total_cost)), name=name,
    )


_QDII_NAME = "示例全球企业混合(QDII)A"


class TestEchoDoesNotRewriteModelQuality:
    def test_echo_official_keeps_underlying_low_model(self):
        """★ 底层模型 low(近窗实测差)+ 官方 echo:
        旧 pnl_est_confidence 仍按兼容口径被拉到 high,但 pnl_model_confidence 保持 low。"""
        r = _pnl(
            cache_entry={
                "actual": {"date": "2026-05-18", "nav": "2.1500", "base_nav": "2.0000", "rate": 7.5},
                "intraday_pnl_snapshot": {"date": "20260519", "est_rate": 0.88,
                                          "daily_est_pnl": "12.40"},
            },
            # est_source 是真模型路径(拟合),confidence=low 是实测质量结论
            row={"is_today_real": False, "est_source": "拟合(海外)", "confidence": "low",
                 "confidence_reason": "中选源校正后 MAE=0.92pp,实测误差偏大",
                 "region": "QDII", "error_history_n": 15, "name": _QDII_NAME},
            today="20260519", shares=320.50, nav="2.1500",
            market_val=320.50 * 2.1500, total_cost=610.00,
        )
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["pnl_est_confidence"] == "high"            # 旧字段:兼容口径不动
        assert r["pnl_model_confidence"] == "low"           # 新字段:模型质量没被升级
        assert "MAE" in (r["pnl_model_confidence_reason"] or "")
        assert r["data_status"] == DATA_STATUS_ECHO_OFFICIAL

    def test_echo_estimate_keeps_underlying_low_model(self):
        """pending echo(官净未出)同样不改写模型判断,数据状态走 pending_disclosure。"""
        r = _pnl(
            cache_entry={
                "actual": {"date": "2026-05-18", "nav": "2.1500", "base_nav": "2.0000", "rate": 7.5},
                "pending_estimates": {"20260519": {"rate": 1.65, "nav_date": "20260519",
                                                   "source": "拟合(海外)"}},
            },
            row={"region": "QDII", "is_today_real": True, "est_source": "拟合(海外)",
                 "confidence": "low", "confidence_reason": "实测误差偏大",
                 "error_history_n": 15, "name": _QDII_NAME, "shares": "100"},
            today="20260520", market_val=235.98,
        )
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["pnl_est_confidence"] == "medium"          # 旧字段:官净未出 → medium
        assert r["pnl_model_confidence"] == "low"           # 新字段:模型仍是 low
        assert r["data_status"] == DATA_STATUS_PENDING

    def test_official_stale_fallback_reports_na_model_not_low(self):
        """est_source='官方' 的 stale fallback:模型质量 N/A,不得读成「模型低可信」。"""
        r = _pnl(
            cache_entry={
                "actual": {"date": "2026-05-18", "nav": "2.1500", "base_nav": "2.0000", "rate": 7.5},
            },
            row={"is_today_real": False, "est_source": "官方", "confidence": "low",
                 "confidence_reason": "无可用 GSZ/拟合,沿用昨日结算净值",
                 "region": "QDII", "error_history_n": 15, "name": _QDII_NAME},
            today="20260519", shares=320.50, nav="2.1500",
            market_val=320.50 * 2.1500, total_cost=610.00,
        )
        assert r["pnl_model_confidence"] is None
        assert r["pnl_model_confidence_reason"] is None
        assert r["data_status"] == DATA_STATUS_ECHO_OFFICIAL

    def test_plain_live_row_passes_model_verdict_through(self):
        r = _pnl(
            cache_entry={"actual": {"date": "2026-05-18", "nav": "1.5", "base_nav": "1.49"}},
            row={"is_today_real": True, "est_source": "混合", "est_rate": 0.8,
                 "est_nav": "1.512", "confidence": "medium", "region": "A",
                 "error_history_n": 15, "name": "沪深300指数A"},
            today="20260519", shares=100, nav="1.5", market_val=150.0, total_cost=140.0,
            code="510300",   # A 股夹具不能沿用默认 991811(有显式美股净值适用日配置,三档判据下恒隔夜)
        )
        assert r["estimated_daily_pnl_status"] == "live_row"
        assert r["pnl_model_confidence"] == r["pnl_est_confidence"]
        assert r["data_status"] == DATA_STATUS_LIVE


class TestValuationPayloadModelConfidence:
    """/api/valuation 行级 model_confidence —— 取 echo override **之前**的模型判断。"""

    def test_echo_override_does_not_upgrade_model_confidence(self, monkeypatch):
        from web.services import api_service

        row = {
            "code": "991811", "name": _QDII_NAME, "shares": "320.50",
            "est_source": "拟合(海外)", "est_rate": 0.88, "is_today_real": True,
            "confidence": "low", "confidence_reason": "实测误差偏大",
            "region": "QDII", "adapt_status": "low_confidence",
        }
        cache = {"991811": {
            "actual": {"date": "2026-05-18", "nav": "2.1500", "base_nav": "2.0000", "rate": 7.5},
        }}
        monkeypatch.setattr(api_service, "get_monitor_result",
                            lambda store=None: {"results": [row], "market_times": {}})
        monkeypatch.setattr(api_service, "load_cache_readonly", lambda: cache)
        monkeypatch.setattr(api_service, "_funds_view", lambda store, consumer: [])
        monkeypatch.setattr(api_service, "today_bjt",
                            lambda: __import__("datetime").datetime(2026, 5, 19))

        out = api_service.get_valuation_payload(FakeStore())
        f = out["funds"][0]
        # echo override 已生效:展示口径切成官方 echo
        assert f["est_source"] == "官方"
        assert f["confidence"] == "high"          # 旧字段:兼容口径不动
        assert f["model_confidence"] == "low"     # 新字段:模型质量没被 echo 升级
        assert f["model_confidence_reason"] == "实测误差偏大"

    def test_engine_stale_fallback_reports_na_model(self, monkeypatch):
        from web.services import api_service

        row = {
            "code": "017192", "name": "某债券A", "shares": "0",
            "est_source": "官方", "est_rate": 0.1, "is_today_real": False,
            "confidence": "low", "confidence_reason": "无可用 GSZ/拟合,沿用昨日结算净值",
            "region": "A",
        }
        monkeypatch.setattr(api_service, "get_monitor_result",
                            lambda store=None: {"results": [row], "market_times": {}})
        monkeypatch.setattr(api_service, "load_cache_readonly", lambda: {})
        monkeypatch.setattr(api_service, "_funds_view", lambda store, consumer: [])
        monkeypatch.setattr(api_service, "today_bjt",
                            lambda: __import__("datetime").datetime(2026, 6, 16))

        f = api_service.get_valuation_payload(FakeStore())["funds"][0]
        assert f["confidence"] == "low"           # 旧字段保留
        assert f["model_confidence"] is None      # 「沿用昨日结算」不是模型低可信
        assert f["model_confidence_reason"] is None

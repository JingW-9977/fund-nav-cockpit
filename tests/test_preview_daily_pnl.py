"""v1.9.15 组合估值预览契约回归。

这组测试只锁新 preview 真源，旧 estimated/official/actual/booked 契约继续由
tests/test_api_routes.py 与 tests/test_nav_confirm_log.py 覆盖。
"""

from datetime import date, datetime
from decimal import Decimal

import pytest

from core.timeutil import BJT
from core.portfolio_returns import SCOPE_ALL
from web.services.daily_pnl_service import (
    _aggregate_preview_daily_pnl,
    _aggregate_summary_daily_pnl,
    _apply_partial_sell_adjustments_to_positions,
    _build_cleared_today_virtual_position,
    _compute_position_daily_pnl,
    _resolve_today_est_rate,
    _with_partial_sell_adjustments,
)


def _position(*, code="000001", name="测试基金", entry=None, row=None,
              today="20260722", closed_session="20260721", shares="100",
              nav="1", market_val="100", total_cost="90", payload_now=None):
    return _compute_position_daily_pnl(
        code,
        {code: entry or {}},
        row or {},
        today,
        Decimal(shares),
        Decimal(nav),
        Decimal(market_val),
        Decimal(total_cost),
        name=name,
        closed_session=closed_session,
        payload_now=payload_now,
    )


class TestPositionPreviewKinds:
    @pytest.fixture(autouse=True)
    def _explicit_next_day_fixture(self, monkeypatch):
        from core.valuation import nav_alignment
        monkeypatch.setitem(nav_alignment._FUND_US_NAV_DAY_CONFIG, "999229", {
            "mode": nav_alignment.NAV_DAY_MODE_US_NEXT,
            "changed_at": "2026-09-28T00:00:00Z",
        })

    def test_live_locked_official_closed_missing_are_closed_enum(self):
        stale = {"actual": {"date": "2026-07-21", "nav": "1", "base_nav": "0.99", "rate": 1}}

        live = _position(
            entry=stale,
            row={"name": "测试基金", "is_today_real": True, "est_nav": "1.02", "est_rate": 2},
        )
        assert live["preview_kind"] == "live"
        assert live["preview_nav_date"] == "2026-07-22"
        assert live["preview_daily_pnl"] == pytest.approx(2.0)

        locked_entry = {
            **stale,
            "intraday_pnl_snapshot": {
                "date": "20260722", "est_rate": "2", "daily_est_pnl": "999",
                "est_time": "2026-07-22 14:55:00",
            },
        }
        locked = _position(entry=locked_entry, row={"name": "测试基金"})
        assert locked["estimated_daily_pnl"] == 999.0  # 旧字段不改
        assert locked["preview_kind"] == "locked"
        assert locked["preview_daily_pnl"] == pytest.approx(2.0)  # 预览按当前持仓重算

        official = _position(
            entry={"actual": {"date": "2026-07-22", "nav": "1.01", "base_nav": "1", "rate": 1}},
            nav="1.01", market_val="101",
        )
        assert official["preview_kind"] == "official"
        assert official["preview_daily_pnl"] == pytest.approx(1.0)

        closed = _position(entry=stale, row={"name": "测试基金", "market_closed_today": "A股"})
        assert closed["preview_kind"] == "closed"
        assert closed["preview_daily_pnl"] == 0.0

        missing = _position(entry=stale, row={"name": "测试基金"})
        assert missing["estimated_daily_pnl_status"] == "echo_official"
        assert missing["preview_kind"] == "missing"
        assert missing["preview_daily_pnl"] is None

    @pytest.mark.parametrize("today", ["20260725", "20261001"])
    def test_daytime_market_non_trading_day_is_closed_not_missing(self, today):
        """周末/法定节假日没有目标净值日：已知休市 0，不制造缺失等待。"""
        result = _position(
            today=today,
            entry={
                "actual": {
                    "date": "2026-07-24" if today == "20260725" else "2026-09-30",
                    "nav": "1.01", "base_nav": "1", "rate": 1,
                },
            },
            row={"name": "测试基金", "is_today_real": False},
            closed_session="20260724",
        )
        assert result["estimated_daily_pnl_status"] == "echo_official"
        assert result["preview_kind"] == "closed"
        assert result["preview_daily_pnl"] == 0.0
        assert result["preview_nav_date"] is None

        summary = _aggregate_preview_daily_pnl(
            [dict(result, code="000001")], Decimal("90"),
            fund_list=[{"code": "000001", "shares": "100"}],
            cache={}, today_ymd=today,
        )
        assert summary["preview_daily_pnl"] == 0.0
        assert summary["preview_closed_count"] == 1
        assert summary["preview_missing_count"] == 0

    def test_same_day_matching_echo_official_is_official_but_older_echo_is_missing(self):
        name = "南方纳斯达克100指数发起(QDII)A"
        matching = _position(
            code="016452", name=name,
            entry={"actual": {"date": "2026-07-21", "nav": "1.80", "base_nav": "1.79", "rate": 0.56}},
            row={"name": name, "is_today_real": False},
            nav="1.80", market_val="180",
        )
        assert matching["estimated_daily_pnl_status"] == "echo_official"
        assert matching["preview_kind"] == "official"
        assert matching["preview_nav_date"] == "2026-07-21"
        assert matching["preview_daily_pnl"] == pytest.approx(1.0)

        older = _position(
            code="016452", name=name,
            entry={"actual": {"date": "2026-07-20", "nav": "1.79", "base_nav": "1.78", "rate": 0.56}},
            row={"name": name, "is_today_real": False},
            nav="1.79", market_val="179",
        )
        assert older["estimated_daily_pnl_status"] == "echo_official"
        assert older["preview_kind"] == "missing"
        assert older["preview_daily_pnl"] is None

    def test_next_day_newer_pending_survives_older_official(self):
        """next-day 模式基金披露 07-21 官净后，07-22 目标估值仍留在预览，不撤销也不双计。
        (夹具显式覆盖为 next；原型 018229 已于 v1.9.18 入表 same。)"""
        name = "某次日模式全球混合(QDII)A"
        result = _position(
            code="999229", name=name,
            entry={
                "actual": {"date": "2026-07-21", "nav": "2.40", "base_nav": "2.39", "rate": 0.42},
                "pending_estimates": {
                    "20260722": {"rate": 1.25, "nav_date": "20260722", "source": "拟合(海外)"},
                },
            },
            row={"name": name, "is_today_real": False},
            nav="2.40", market_val="240",
        )
        assert result["estimated_daily_pnl_status"] == "echo_estimate"
        assert result["preview_kind"] == "pending"
        assert result["preview_nav_date"] == "2026-07-22"
        assert result["preview_daily_pnl"] == pytest.approx(3.0)

    def test_weekend_only_closes_daytime_market_not_last_closed_overseas_session(self):
        """周末 A 股归零，但 next-day 隔夜基金仍展示周五已收盘 session 对应的周一目标估值。
        (夹具显式覆盖为 next；原型 018229 已于 v1.9.18 入表 same。)"""
        name = "某次日模式全球混合(QDII)A"
        result = _position(
            code="999229", name=name, today="20260725", closed_session="20260724",
            entry={
                "actual": {
                    "date": "2026-07-24", "nav": "2.40", "base_nav": "2.39", "rate": 0.42,
                },
                "pending_estimates": {
                    "20260727": {"rate": 1.25, "nav_date": "20260727", "source": "拟合(海外)"},
                },
            },
            row={"name": name, "is_today_real": False},
            nav="2.40", market_val="240",
        )
        assert result["preview_kind"] == "pending"
        assert result["preview_nav_date"] == "2026-07-27"
        assert result["preview_daily_pnl"] == pytest.approx(3.0)


class TestPreviewAggregation:
    def test_target_date_asof_marker_prevents_overseas_sell_double_count(self):
        """海外主行已按目标日完整份额计算时，不再叠加同一笔卖出 adjustment。"""
        positions = [{
            "code": "A", "preview_daily_pnl": Decimal("10"),
            "estimated_daily_pnl": 10.0, "official_daily_pnl": None,
            "total_cost": Decimal("400"), "_estimated_pnl_asof": True,
            "_estimated_pnl_asof_date": "2026-05-26", "_official_pnl_asof": False,
        }]
        _apply_partial_sell_adjustments_to_positions(positions, {
            "A": {"amount": Decimal("6"), "estimated_amount": Decimal("6"), "kind": "pending",
                  "nav_date": "2026-05-26", "sell_date": "2026-05-26"},
        })
        assert positions[0]["preview_daily_pnl"] == Decimal("10")
        assert positions[0]["estimated_daily_pnl"] == 10.0
        assert "_estimated_pnl_asof" not in positions[0]

    def test_asof_marker_suppresses_sell_on_or_after_target_even_without_nav_date(self):
        positions = [{
            "code": "A", "preview_daily_pnl": Decimal("10"),
            "estimated_daily_pnl": 10.0, "official_daily_pnl": None,
            "total_cost": Decimal("400"), "_estimated_pnl_asof": True,
            "_estimated_pnl_asof_date": "2026-05-26", "_official_pnl_asof": False,
        }]
        _apply_partial_sell_adjustments_to_positions(positions, {
            "A": {"amount": Decimal("6"), "estimated_amount": Decimal("6"), "kind": "pending",
                  "nav_date": None, "sell_date": "2026-05-27"},
        })
        assert positions[0]["preview_daily_pnl"] == Decimal("10")
        assert positions[0]["estimated_daily_pnl"] == 10.0

    def test_asof_marker_keeps_sell_adjustment_before_target_date(self):
        positions = [{
            "code": "A", "preview_daily_pnl": Decimal("10"),
            "estimated_daily_pnl": 10.0, "official_daily_pnl": None,
            "total_cost": Decimal("400"), "_estimated_pnl_asof": True,
            "_estimated_pnl_asof_date": "2026-05-27", "_official_pnl_asof": False,
        }]
        _apply_partial_sell_adjustments_to_positions(positions, {
            "A": {"amount": Decimal("6"), "estimated_amount": Decimal("6"), "kind": "pending",
                  "nav_date": None, "sell_date": "2026-05-26"},
        })
        assert positions[0]["preview_daily_pnl"] == Decimal("16")
        assert positions[0]["estimated_daily_pnl"] == 16.0

    def test_partial_sell_is_inlined_into_holding_row_once(self):
        """snapshot 旧值已含卖出 adjustment；新预览把完整日收益放回持仓行且只计一次。"""
        code = "000001"
        item = {
            "code": code, "name": "测试基金", "shares": "400",
            "history": [
                {"type": "sell", "date": "2026-07-22", "shares": "600", "nav": "1.25"},
            ],
        }
        entry = {
            "actual": {"date": "2026-07-21", "nav": "1.25", "base_nav": "1.20", "rate": 4.166},
            "intraday_pnl_snapshot": {
                "date": "20260722", "est_rate": "4.166", "daily_est_pnl": "52.1",
                "est_time": "2026-07-22 14:55:00",
            },
        }
        row = {"name": "测试基金", "is_today_real": True, "est_rate": 4.166}
        position = _position(
            entry=entry, row=row, shares="400", nav="1.25", market_val="500", total_cost="400",
        )
        positions = [dict(position, code=code)]
        summary = _aggregate_preview_daily_pnl(
            positions, Decimal("400"),
            fund_list=[item], cache={code: entry}, today_ymd="20260722", row_map={code: row},
            closed_session="20260721",
        )
        holding = 400 * 1.25 * 4.166 / 100
        sold = 600 * 1.25 * 4.166 / 100
        assert isinstance(positions[0]["preview_daily_pnl"], Decimal)
        assert positions[0]["preview_daily_pnl"] == Decimal("20.830")  # aggregate 不改调用方
        assert summary["preview_holding_pnl"] == pytest.approx(holding + sold)
        assert "preview_holding_adjustment" not in summary
        assert "preview_sell_by_code" not in summary
        assert summary["preview_sell_pnl"] == 0.0
        assert summary["preview_daily_pnl"] == pytest.approx(holding + sold)
        assert summary["preview_daily_pnl"] == pytest.approx(
            summary["preview_holding_pnl"] + summary["preview_sell_pnl"],
        )
        assert _aggregate_preview_daily_pnl(
            positions, Decimal("400"), fund_list=[item], cache={code: entry},
            today_ymd="20260722", row_map={code: row}, closed_session="20260721",
        ) == summary  # 对同一原始列表重复聚合仍幂等

    def test_cleared_virtual_row_only_enters_sell_adjustment(self):
        item = {
            "code": "000001", "name": "测试基金", "shares": "0",
            "history": [
                {"type": "sell", "date": "2026-07-22", "shares": "1000", "nav": "1.25"},
            ],
        }
        cache = {
            "000001": {
                "actual": {"date": "2026-07-22", "nav": "1.25", "base_nav": "1.20", "rate": 4.166},
                "intraday_pnl_snapshot": {"date": "20260722", "est_rate": "4.166"},
            },
        }
        virtual = _build_cleared_today_virtual_position(
            item, cache, {"000001": {"name": "测试基金"}}, "20260722",
            closed_session="20260721",
        )
        assert virtual is not None
        assert virtual["preview_kind"] == "cleared"
        assert virtual["preview_daily_pnl"] == pytest.approx(50.0)  # 同目标日官方优先

        summary = _aggregate_preview_daily_pnl(
            [virtual], Decimal("0"), fund_list=[item], cache=cache,
            today_ymd="20260722", row_map={}, closed_session="20260721",
        )
        assert summary["preview_holding_pnl"] is None
        assert "preview_holding_adjustment" not in summary
        assert summary["preview_sell_pnl"] == pytest.approx(50.0)
        assert summary["preview_daily_pnl"] == pytest.approx(50.0)
        assert sum(summary[f"preview_{k}_count"] for k in (
            "official", "live", "locked", "pending", "closed", "missing",
        )) == 0  # 已清仓不是当前持仓

    def test_same_day_official_sell_does_not_take_new_inflight_snapshot(self):
        """same-day 目标已确认时，卖出调整也锁官方，不能偷取新一盘 snapshot。"""
        code = "016452"
        name = "南方纳斯达克100指数发起(QDII)A"
        item = {
            "code": code, "name": name, "shares": "400",
            "history": [
                {"type": "sell", "date": "2026-07-22", "shares": "600", "nav": "1.80"},
            ],
        }
        entry = {
            "actual": {"date": "2026-07-21", "nav": "1.80", "base_nav": "1.79", "rate": 0.56},
            # 07-22 北京凌晨仍在途的新一盘，旧 sell resolver 会误拿这个 9%。
            "intraday_pnl_snapshot": {
                "date": "20260722", "est_rate": "9", "daily_est_pnl": "999",
            },
        }
        row = {"name": name, "is_today_real": True, "est_rate": 9}
        position = _position(
            code=code, name=name, entry=entry, row=row,
            shares="400", nav="1.80", market_val="720", total_cost="600",
        )
        assert position["preview_kind"] == "official"
        positions = [dict(position, code=code)]
        summary = _aggregate_preview_daily_pnl(
            positions, Decimal("600"),
            fund_list=[item], cache={code: entry}, today_ymd="20260722",
            row_map={code: row}, closed_session="20260721",
        )
        assert positions[0]["preview_daily_pnl"] == Decimal("4.00")
        assert summary["preview_holding_pnl"] == pytest.approx(10.0)
        assert summary["preview_sell_pnl"] == 0.0
        assert summary["preview_daily_pnl"] == pytest.approx(10.0)

        # 完全清仓没有当前 position 可兜底；即使没有 snapshot，也必须为同一
        # 目标日官方生成 cleared 虚拟行，不能被旧「北京今日 official」闸丢掉。
        cleared_item = dict(item, shares="0")
        cleared_entry = {"actual": entry["actual"]}
        virtual = _build_cleared_today_virtual_position(
            cleared_item, {code: cleared_entry}, {code: {"name": name}}, "20260722",
            closed_session="20260721",
        )
        assert virtual is not None
        assert virtual["estimated_daily_pnl"] is None
        assert virtual["official_daily_pnl"] is None
        assert virtual["est_rate"] is None  # v1.12.14:这三项为 null 时 preview 仍按目标日官净有值
        assert virtual["preview_kind"] == "cleared"
        assert virtual["preview_nav_date"] == "2026-07-21"
        assert virtual["preview_daily_pnl"] == pytest.approx(6.0)

    def test_closed_is_known_zero_missing_is_separate_and_absent_row_counts_missing(self):
        positions = [
            {"code": "CLOSED", "preview_kind": "closed", "preview_daily_pnl": 0.0},
            {"code": "MISSING", "preview_kind": "missing", "preview_daily_pnl": None},
        ]
        fund_list = [
            {"code": "CLOSED", "shares": "1"},
            {"code": "MISSING", "shares": "1"},
            {"code": "NO_ROW", "shares": "1"},
        ]
        summary = _aggregate_preview_daily_pnl(
            positions, Decimal("100"), fund_list=fund_list, cache={}, today_ymd="20260722",
        )
        assert summary["preview_daily_pnl"] == 0.0
        assert "preview_holding_adjustment" not in summary
        assert summary["preview_closed_count"] == 1
        assert summary["preview_missing_count"] == 2


def test_positions_payload_uses_one_bjt_clock_and_exposes_preview_contract(monkeypatch):
    """preview_as_of / 业务日 / 美股已收盘 session 都由同一 payload now 派生。"""
    from web import fund_ops

    fixed = datetime(2026, 7, 22, 10, 25, 37, tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: fixed)
    monkeypatch.setattr("core.nav_confirm_log.load_log", lambda: {})
    fund_list = [{
        "code": "000001", "name": "测试基金", "shares": "100", "cost": "1",
        "created": "2026-01-01",
    }]
    cache = {
        "000001": {
            "actual": {"date": "2026-07-22", "nav": "1.1", "base_nav": "1.0", "rate": 10.0},
        },
    }
    out = fund_ops._build_positions_from_cache(
        cache,
        fund_list,
        {"fund_list": fund_list, "results": []},
    )
    position = out["positions"][0]
    assert position["preview_kind"] == "official"
    assert position["preview_nav_date"] == "2026-07-22"
    assert position["preview_daily_pnl"] == pytest.approx(10.0)
    assert out["preview_as_of"] == "2026-07-22T10:25:37+08:00"
    assert out["preview_holding_pnl"] == pytest.approx(10.0)
    assert "preview_holding_adjustment" not in out
    assert out["preview_sell_pnl"] == 0.0
    assert out["preview_daily_pnl"] == pytest.approx(
        out["preview_holding_pnl"] + out["preview_sell_pnl"],
    )
    assert out["preview_official_count"] == 1


def test_partial_pending_sell_keeps_full_day_return_in_position_and_summaries(monkeypatch):

    from web import fund_ops

    fixed = datetime(2026, 8, 4, 21, 30, 0, tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: fixed)
    monkeypatch.setattr("core.nav_confirm_log.load_log", lambda: {})
    code = "991810"
    item = {
        "code": code,
        "name": "示例香港指数A",
        "shares": "85.50",
        "cost": "1.28",
        "created": "2025-11-12",
        "pending_sells": [{
            "sell_date": "2026-08-04",
            "sell_shares": "85.50",
            "is_clear": False,
            "old_cost": "1.28",
            "fee_rate": "0.0025",
        }],
    }
    cache = {
        code: {
            "actual": {
                "date": "2026-08-04",
                "nav": "1.35",
                "base_nav": "1.30",
                "rate": 3.8462,
            },
        },
    }

    out = fund_ops._build_positions_from_cache(
        cache, [item], {"fund_list": [item], "results": []},
    )

    expected_half = Decimal("85.50") * (Decimal("1.35") - Decimal("1.30"))
    expected_full = expected_half * 2
    position = out["positions"][0]
    assert position["official_daily_pnl"] == pytest.approx(float(expected_full))
    assert position["preview_daily_pnl"] == expected_full
    assert out["official_daily_pnl"] == pytest.approx(float(expected_full))
    assert out["actual_daily_pnl"] == pytest.approx(float(expected_full))
    assert out["preview_holding_pnl"] == pytest.approx(float(expected_full))
    assert out["preview_sell_pnl"] == 0.0
    assert out["preview_daily_pnl"] == pytest.approx(float(expected_full))
    assert "preview_sell_by_code" not in out

    # 收益曲线直接消费已经补全的持仓行，不能再把同一卖出 adjustment 加一次。
    from web.services import portfolio_returns_service

    preview = portfolio_returns_service._preview_payload(
        out, [item], {}, SCOPE_ALL,
        {"points": [], "preview_covered_through_by_code": {}},
        date(2026, 8, 4),
    )
    assert preview is not None
    assert preview["daily_pnl"] == 8.55
    assert preview["contribution_count"] == 1


def test_partial_sell_live_estimate_and_official_adjustments_stay_separate(monkeypatch):
    """卖出部分的估值与官方涨幅不同时，基金行和 summary 各自按原来源计算。"""
    from web import fund_ops

    fixed = datetime(2026, 9, 1, 14, 30, 0, tzinfo=BJT)
    monkeypatch.setattr(fund_ops, "now_bjt", lambda: fixed)
    monkeypatch.setattr("core.nav_confirm_log.load_log", lambda: {})
    code = "000001"
    item = {
        "code": code, "name": "测试基金", "shares": "400", "cost": "1",
        "created": "2026-01-01",
        "pending_sells": [{
            "sell_date": "2026-09-01", "sell_shares": "600", "is_clear": False,
        }],
    }
    cache = {code: {"actual": {
        "date": "2026-09-01", "nav": "1.25", "base_nav": "1.20", "rate": "4.166",
    }}}
    monitor = {"fund_list": [item], "results": [{
        "code": code, "name": "测试基金", "success": True,
        "is_today_real": True, "est_rate": 2.0, "est_source": "实时",
    }]}

    out = fund_ops._build_positions_from_cache(cache, [item], monitor)
    position = out["positions"][0]

    assert position["estimated_daily_pnl"] == pytest.approx(25.0)
    assert position["official_daily_pnl"] == pytest.approx(50.0)
    assert position["daily_pnl_error"] == pytest.approx(-25.0)
    assert out["estimated_daily_pnl"] == pytest.approx(25.0)
    assert out["official_daily_pnl"] == pytest.approx(50.0)
    assert out["daily_pnl_error"] == pytest.approx(-25.0)


def test_overnight_source_mismatch_still_aligns_legacy_row_and_summary():
    """极端日期：preview 目标日与北京时间今日不同，legacy 两列仍共同补齐卖出份额。"""
    code = "016452"
    name = "南方纳斯达克100指数发起(QDII)A"
    item = {
        "code": code, "name": name, "shares": "400",
        "history": [{
            "type": "sell", "date": "2026-07-22", "shares": "600", "nav": "1.25",
        }],
    }
    entry = {
        "actual": {"date": "2026-07-22", "nav": "1.25", "base_nav": "1.20"},
        "intraday_pnl_snapshot": {
            "date": "20260722", "est_rate": "2", "daily_est_pnl": "25",
        },
        "pending_estimates": {
            "20260721": {"rate": "1", "nav_date": "20260721", "source": "拟合(海外)"},
        },
    }
    row = {"name": name, "is_today_real": True, "est_rate": 2}
    position = dict(_position(
        code=code, name=name, entry=entry, row=row, shares="400", nav="1.25",
        market_val="500", total_cost="400", closed_session="20260721",
    ), code=code)

    adjusted = _with_partial_sell_adjustments(
        [position], [item], {code: entry}, "20260722", row_map={code: row},
        closed_session="20260721",
    )
    summary = _aggregate_summary_daily_pnl(
        adjusted, Decimal("400"), fund_list=[item], cache={code: entry},
        today_ymd="20260722", row_map={code: row}, closed_session="20260721",
        partial_sell_adjusted=True,
    )

    assert adjusted[0]["official_daily_pnl"] == pytest.approx(50.0)
    assert adjusted[0]["estimated_daily_pnl"] == pytest.approx(25.0)  # locked 已含卖出部分
    assert adjusted[0]["daily_pnl_error"] == pytest.approx(-25.0)
    assert summary["official_daily_pnl"] == pytest.approx(50.0)
    assert summary["estimated_daily_pnl"] == pytest.approx(25.0)
    assert summary["daily_pnl_error"] == pytest.approx(-25.0)


def test_position_sell_adjustment_keeps_preview_decimal_and_separates_sources():
    position = {
        "code": "006809",
        "total_cost": 5000.0,
        "preview_daily_pnl": Decimal("43"),
        "official_daily_pnl": 43.0,
        "estimated_daily_pnl": 45.0,
    }

    _apply_partial_sell_adjustments_to_positions(
        [position],
        {"006809": {
            "amount": Decimal("40"),
            "official_amount": Decimal("40"),
            "estimated_amount": Decimal("50"),
        }},
    )

    assert position["preview_daily_pnl"] == Decimal("83")
    assert position["official_daily_pnl"] == pytest.approx(83.0)
    assert position["estimated_daily_pnl"] == pytest.approx(95.0)
    assert position["daily_pnl_error"] == pytest.approx(12.0)
    assert "preview_daily_pnl_pct" not in position


def test_position_sell_adjustment_does_not_double_count_locked_estimate():
    position = {
        "code": "006809",
        "total_cost": 5000.0,
        "preview_daily_pnl": Decimal("43"),
        "official_daily_pnl": 43.0,
        "estimated_daily_pnl": 85.0,
        "estimated_daily_pnl_status": "locked_intraday",
    }

    _apply_partial_sell_adjustments_to_positions(
        [position],
        {"006809": {
            "amount": Decimal("40"),
            "official_amount": Decimal("40"),
            # 无 estimated_amount：snapshot 的 85 已经包含卖出 adjustment。
        }},
    )

    assert position["preview_daily_pnl"] == Decimal("83")
    assert position["official_daily_pnl"] == pytest.approx(83.0)
    assert position["estimated_daily_pnl"] == pytest.approx(85.0)
    assert position["daily_pnl_error"] == pytest.approx(2.0)


class TestDaySnapshotLiveBeforeClose:
    """v1.12.34:白天市场当日快照在所属市场收盘前标「实时」，收盘后才标「锁定」；只改标签不改金额。"""

    @staticmethod
    def _entry(today="20260722", prev="2026-07-21"):
        dash = f"{today[:4]}-{today[4:6]}-{today[6:]}"
        return {
            "actual": {"date": prev, "nav": "1", "base_nav": "0.99", "rate": 1},
            "intraday_pnl_snapshot": {
                "date": today, "est_rate": "2", "daily_est_pnl": "999", "est_time": f"{dash} 10:55",
            },
        }

    @pytest.mark.parametrize(("moment", "status", "kind"), [
        ("2026-07-22T10:55:00", "live_row", "live"),
        ("2026-07-22T15:01:59", "live_row", "live"),         # 15:00 收盘 + 2 分钟落定前
        ("2026-07-22T15:02:00", "locked_intraday", "locked"),
        ("2026-07-22T21:30:00", "locked_intraday", "locked"),
    ])
    def test_a_share_snapshot_label_follows_market_close(self, moment, status, kind):
        now = datetime.fromisoformat(moment).replace(tzinfo=BJT)
        result = _position(
            entry=self._entry(),
            row={"name": "测试基金", "is_today_real": True, "anchor_code": "sh000905"},
            payload_now=now,
        )
        assert result["estimated_daily_pnl_status"] == status
        assert result["preview_kind"] == kind
        assert result["data_status"] == kind
        # 金额与时戳照旧取快照；预览仍按快照 est_rate 对当前份额重算
        assert result["estimated_daily_pnl"] == 999.0
        assert result["estimated_daily_pnl_time"] == "2026-07-22 10:55"
        assert result["preview_daily_pnl"] == pytest.approx(2.0)
        assert result["preview_nav_date"] == "2026-07-22"
        assert result["estimated_daily_pnl_locked_at"] == (
            "2026-07-22 10:55" if kind == "locked" else None
        )

    @pytest.mark.parametrize(("today", "prev", "moment", "kind"), [
        ("20260722", "2026-07-21", "2026-07-22T16:09:00", "live"),     # 港股 16:00 收盘 + 10 分钟收市竞价
        ("20260722", "2026-07-21", "2026-07-22T16:10:00", "locked"),
        ("20261224", "2026-12-23", "2026-12-24T12:09:00", "live"),     # 平安夜半日市 12:00 收盘
        ("20261224", "2026-12-23", "2026-12-24T12:10:00", "locked"),
    ])
    def test_hk_anchor_follows_hk_close_and_early_close(self, today, prev, moment, kind):
        now = datetime.fromisoformat(moment).replace(tzinfo=BJT)
        result = _position(
            entry=self._entry(today, prev), today=today,
            row={"name": "测试基金", "is_today_real": True, "anchor_code": "hkHSI"},
            payload_now=now,
        )
        assert result["preview_kind"] == kind
        assert result["estimated_daily_pnl"] == 999.0

    def test_without_aware_clock_keeps_previous_locked_semantics(self):
        row = {"name": "测试基金", "is_today_real": True, "anchor_code": "sh000905"}
        legacy = _position(entry=self._entry(), row=row)
        naive = _position(entry=self._entry(), row=row, payload_now=datetime(2026, 7, 22, 10, 55))
        for result in (legacy, naive):
            assert result["estimated_daily_pnl_status"] == "locked_intraday"
            assert result["preview_kind"] == "locked"

    @pytest.mark.parametrize(("moment", "kind"), [
        (datetime(2026, 7, 22, 10, 55, tzinfo=BJT), "live"),
        (datetime(2026, 7, 22, 15, 30, tzinfo=BJT), "locked"),
    ])
    def test_partial_sell_adjustment_matches_row_kind_on_same_clock(self, moment, kind):
        """部分卖出补差只在卖出支路 kind == 行 preview_kind 时补回：两处同一只钟，收盘前后都不漏计。"""
        code = "000001"
        item = {
            "code": code, "name": "测试基金", "shares": "400",
            "pending_sells": [{"sell_date": "2026-07-22", "sell_shares": "600", "is_clear": False}],
        }
        entry = {
            "actual": {"date": "2026-07-21", "nav": "1.2", "base_nav": "1.18", "rate": 1.69},
            "intraday_pnl_snapshot": {
                "date": "20260722", "est_rate": "2", "daily_est_pnl": "24",
                "est_time": "2026-07-22 10:55",
            },
        }
        row = {"name": "测试基金", "is_today_real": True, "est_rate": 2, "anchor_code": "sh000300"}
        # 不传 item:行级按当前 400 份计 9.6,当日卖出部分只能经补差补回(走 kind 匹配分支)
        position = dict(_position(
            code=code, entry=entry, row=row, shares="400", nav="1.2",
            market_val="480", total_cost="400", payload_now=moment,
        ), code=code)
        assert position["preview_kind"] == kind
        assert float(position["preview_daily_pnl"]) == pytest.approx(9.6)  # 行级预览保留 Decimal

        adjusted = _with_partial_sell_adjustments(
            [position], [item], {code: entry}, "20260722", row_map={code: row},
            closed_session="20260721", payload_now=moment,
        )
        # 当日卖出 600 份 × 1.2 × 2% = 14.4 补回
        assert float(adjusted[0]["preview_daily_pnl"]) == pytest.approx(24.0)
        summary = _aggregate_preview_daily_pnl(
            adjusted, Decimal("400"), fund_list=[item], cache={code: entry},
            today_ymd="20260722", row_map={code: row}, closed_session="20260721",
            partial_sell_adjusted=True, payload_now=moment,
        )
        assert summary["preview_daily_pnl"] == pytest.approx(24.0)
        assert summary["preview_live_count"] == (1 if kind == "live" else 0)
        assert summary["preview_locked_count"] == (1 if kind == "locked" else 0)

    @pytest.mark.parametrize(("moment", "status", "kind"), [
        (datetime(2026, 7, 22, 10, 55, tzinfo=BJT), "live_row", "live"),
        (datetime(2026, 7, 22, 15, 30, tzinfo=BJT), "locked_intraday", "locked"),
    ])
    def test_payload_path_uses_payload_clock(self, monkeypatch, moment, status, kind):
        """完整持仓 payload:行状态、预览档与计数都按 fund_ops 的同一只 payload 钟判定。"""
        from web import fund_ops

        monkeypatch.setattr(fund_ops, "now_bjt", lambda: moment)
        monkeypatch.setattr("core.nav_confirm_log.load_log", lambda: {})
        code = "000001"
        item = {"code": code, "name": "测试基金", "shares": "400", "cost": "1", "created": "2026-01-01"}
        cache = {code: {
            "actual": {"date": "2026-07-21", "nav": "1.2", "base_nav": "1.18", "rate": 1.69},
            "intraday_pnl_snapshot": {
                "date": "20260722", "est_rate": "2", "daily_est_pnl": "9.6",
                "est_time": "2026-07-22 10:55",
            },
        }}
        monitor = {"fund_list": [item], "results": [{
            "code": code, "name": "测试基金", "success": True, "is_today_real": True,
            "est_rate": 2.0, "est_source": "实时", "anchor_code": "sh000300",
        }]}

        out = fund_ops._build_positions_from_cache(cache, [item], monitor)
        position = out["positions"][0]

        assert position["estimated_daily_pnl_status"] == status
        assert position["preview_kind"] == kind
        assert float(position["preview_daily_pnl"]) == pytest.approx(9.6)  # 行级预览保留 Decimal
        assert out["preview_daily_pnl"] == pytest.approx(9.6)
        assert out["preview_live_count"] == (1 if kind == "live" else 0)
        assert out["preview_locked_count"] == (1 if kind == "locked" else 0)

    def test_payload_clock_reaches_row_and_sell_adjustment(self, monkeypatch):
        """fund_ops 把同一只 payload 钟交给行级与卖出补差：两处各取各的钟会让 kind 错配、补差漏计。"""
        from web import fund_ops
        from web.services import daily_pnl_service

        moment = datetime(2026, 7, 22, 10, 55, tzinfo=BJT)
        monkeypatch.setattr(fund_ops, "now_bjt", lambda: moment)
        monkeypatch.setattr("core.nav_confirm_log.load_log", lambda: {})
        seen = {}

        def spy(name, real):
            def wrapper(*args, **kwargs):
                seen.setdefault(name, []).append(kwargs.get("payload_now"))
                return real(*args, **kwargs)
            return wrapper

        names = ("_compute_position_daily_pnl", "_with_partial_sell_adjustments",
                 "_aggregate_summary_daily_pnl", "_aggregate_preview_daily_pnl")
        for name in names:
            monkeypatch.setattr(daily_pnl_service, name, spy(name, getattr(daily_pnl_service, name)))
        code = "000001"
        item = {
            "code": code, "name": "测试基金", "shares": "400", "cost": "1", "created": "2026-01-01",
            "pending_sells": [{"sell_date": "2026-07-22", "sell_shares": "600", "is_clear": False}],
        }
        cache = {code: {"actual": {"date": "2026-07-21", "nav": "1.2", "base_nav": "1.18", "rate": 1.69}}}
        monitor = {"fund_list": [item], "results": [{
            "code": code, "name": "测试基金", "success": True, "is_today_real": True,
            "est_rate": 2.0, "est_source": "实时", "anchor_code": "sh000300",
        }]}

        fund_ops._build_positions_from_cache(cache, [item], monitor)

        assert set(seen) == set(names)
        assert all(calls and all(now is moment for now in calls) for calls in seen.values())


class TestBondMeanEstimate:
    'v1.12.36。'

    TODAY = "20261019"  # 周一，A 股交易日
    STALE = {"actual": {"date": "2026-10-16", "nav": "1.2500", "base_nav": "1.2400", "rate": 0.81}}

    @staticmethod
    def _row(**over):
        row = {
            "code": "990102", "name": "示例稳健债券A", "est_source": "均值", "est_rate": 0.20,
            "is_today_real": False, "effective_date": "20261019", "confidence": "medium",
            "confidence_reason": "债券近期均值兜底", "error_history_n": 30,
        }
        row.update(over)
        return row

    def _mean_position(self, *, entry=None, row=None, today=None, name="示例稳健债券A", shares="80.00"):
        return _position(
            code="990102", name=name, entry=entry or self.STALE, row=row or self._row(),
            today=today or self.TODAY, closed_session="20261016",
            shares=shares, nav="1.2500", market_val="100.00", total_cost="96.00",
        )

    def test_trading_day_mean_becomes_today_estimate(self):
        result = self._mean_position()
        expected = Decimal("80.00") * Decimal("1.2500") * Decimal("0.20") / Decimal("100")
        assert result["estimated_daily_pnl_status"] == "mean_estimate"
        assert result["estimated_daily_pnl"] == pytest.approx(float(expected))
        assert result["estimated_daily_pnl_source"] == "均值"
        assert result["estimated_daily_pnl_time"] == "2026-10-19"
        assert result["estimated_daily_pnl_locked_at"] is None
        assert result["preview_kind"] == "estimate"
        assert float(result["preview_daily_pnl"]) == pytest.approx(float(expected))
        assert result["preview_nav_date"] == "2026-10-19"
        assert result["data_status"] == "estimate"
        assert result["official_daily_pnl"] is None
        assert result["official_daily_pnl_status"] == "stale"
        # 不冒充「有效盘中估值」；模型可信度与估值行同口径
        assert (result["pnl_est_confidence"], result["pnl_est_reason"]) == ("medium", "债券近期均值估算(无实时行情)")
        assert result["pnl_model_confidence"] == "medium"

    @pytest.mark.parametrize(("label", "entry", "row", "today", "name"), [
        ("代表日不是今日", None, {"effective_date": "20261016"}, None, "示例稳健债券A"),
        ("均值是兜底值", None, {"est_rate_raw_fallback": True}, None, "示例稳健债券A"),
        ("非有限均值", None, {"est_rate": float("nan")}, None, "示例稳健债券A"),
        ("慢披露(官净落后 ≥2 交易日)",
         {"actual": {"date": "2026-10-14", "nav": "1.2500", "base_nav": "1.2400", "rate": 0.81}}, {}, None,
         "示例稳健债券A"),
        ("隔夜债基", None, {}, None, "示例全球美元债(QDII)A"),
    ])
    def test_out_of_scope_keeps_previous_behaviour(self, label, entry, row, today, name):
        result = self._mean_position(entry=entry, row=self._row(**row), today=today, name=name)
        assert result["estimated_daily_pnl_status"] != "mean_estimate", label
        assert result["preview_kind"] != "estimate", label

    def test_non_trading_day_is_closed_not_estimate(self):
        result = self._mean_position(today="20261018", row=self._row(effective_date="20261018"))
        assert result["estimated_daily_pnl_status"] == "echo_official"
        assert result["preview_kind"] == "closed"

    def test_official_published_today_wins_preview(self):
        entry = {"actual": {"date": "2026-10-19", "nav": "1.2600", "base_nav": "1.2500", "rate": 0.80}}
        result = self._mean_position(entry=entry)
        assert result["official_daily_pnl_status"] == "confirmed_today"
        assert result["preview_kind"] == "official"
        assert result["estimated_daily_pnl_status"] == "mean_estimate"
        assert result["daily_pnl_error"] == pytest.approx(
            result["estimated_daily_pnl"] - result["official_daily_pnl"])

    def test_summary_counts_estimate_instead_of_missing(self):
        position = dict(self._mean_position(), code="990102")
        summary = _aggregate_preview_daily_pnl(
            [position], Decimal("96.00"),
            fund_list=[{"code": "990102", "shares": "80.00"}], cache={}, today_ymd=self.TODAY,
        )
        assert summary["preview_estimate_count"] == 1
        assert summary["preview_missing_count"] == 0
        assert summary["preview_daily_pnl"] == pytest.approx(float(position["preview_daily_pnl"]))

    def test_partial_sell_adjustment_uses_same_mean_rate(self):
        code = "990102"
        item = {
            "code": code, "name": "示例稳健债券A", "shares": "80.00",
            "pending_sells": [{"sell_date": "2026-10-19", "sell_shares": "15.00", "is_clear": False}],
        }
        row = self._row()
        position = dict(self._mean_position(row=row), code=code)
        adjusted = _with_partial_sell_adjustments(
            [position], [item], {code: self.STALE}, self.TODAY, row_map={code: row},
            closed_session="20261016",
        )
        sold = Decimal("15.00") * Decimal("1.2500") * Decimal("0.20") / Decimal("100")
        assert float(adjusted[0]["preview_daily_pnl"]) == pytest.approx(float(position["preview_daily_pnl"] + sold))
        assert adjusted[0]["estimated_daily_pnl"] == pytest.approx(position["estimated_daily_pnl"] + float(sold))

    def test_resolve_today_est_rate_takes_mean_only_for_daytime_funds(self):
        assert _resolve_today_est_rate(self.STALE, self._row(), self.TODAY, code="990102") == (Decimal("0.20"), True)
        overnight = self._row(name="示例全球美元债(QDII)A")
        assert _resolve_today_est_rate(self.STALE, overnight, self.TODAY, code="990102") == (None, False)

    def test_cleared_row_counts_sold_part_with_mean(self):
        code = "990102"
        item = {
            "code": code, "name": "示例稳健债券A", "shares": "0",
            "pending_sells": [{"sell_date": "2026-10-19", "sell_shares": "80.00", "is_clear": True}],
        }
        virtual = _build_cleared_today_virtual_position(
            item, {code: self.STALE}, {code: self._row()}, self.TODAY, closed_session="20261016",
        )
        expected = Decimal("80.00") * Decimal("1.2500") * Decimal("0.20") / Decimal("100")
        assert virtual["preview_kind"] == "cleared"
        assert virtual["estimated_daily_pnl"] == pytest.approx(float(expected))
        assert float(virtual["preview_daily_pnl"]) == pytest.approx(float(expected))

    LAGGING = {"actual": {"date": "2026-10-14", "nav": "1.2500", "base_nav": "1.2400", "rate": 0.81}}

    def test_slow_disclosure_sell_paths_do_not_mix_today_mean(self):
        """Review R1 P1:慢披露主行仍回显 10-14,卖出补差 / legacy 补差 / 清仓行不得混入 10-19 的均值。"""
        code = "990102"
        partial = {"code": code, "name": "示例稳健债券A", "shares": "80.00",
                   "pending_sells": [{"sell_date": "2026-10-19", "sell_shares": "15.00", "is_clear": False}]}
        cleared = {"code": code, "name": "示例稳健债券A", "shares": "0",
                   "pending_sells": [{"sell_date": "2026-10-19", "sell_shares": "80.00", "is_clear": True}]}
        assert _resolve_today_est_rate(self.LAGGING, self._row(), self.TODAY, code=code) == (None, False)

        def outcome(row):
            position = dict(self._mean_position(entry=self.LAGGING, row=row), code=code)
            adjusted = _with_partial_sell_adjustments(
                [position], [partial], {code: self.LAGGING}, self.TODAY, row_map={code: row},
                closed_session="20261016",
            )[0]
            virtual = _build_cleared_today_virtual_position(
                cleared, {code: self.LAGGING}, {code: row}, self.TODAY, closed_session="20261016",
            )
            return (position["estimated_daily_pnl_status"], position["estimated_daily_pnl_time"],
                    adjusted["estimated_daily_pnl"], adjusted["preview_daily_pnl"],
                    virtual["estimated_daily_pnl"], virtual["preview_daily_pnl"])

        with_mean = outcome(self._row())
        baseline = outcome(self._row(est_source="官方"))  # 同一行不是均值来源 = 慢披露原规则
        assert with_mean[:2] == ("echo_official", "2026-10-14")
        assert with_mean == baseline


@pytest.mark.parametrize("bad_actual", ["junk", ["x"], 5])
def test_cleared_ordinary_fund_ignores_malformed_actual(monkeypatch, bad_actual):
    from web import fund_ops

    monkeypatch.setattr(fund_ops, "now_bjt", lambda: datetime(2026, 7, 22, 14, tzinfo=BJT))
    code = "990001"
    item = {"code": code, "name": "示例普通", "shares": "0", "total_cost": "0",
            "history": [{"type": "sell", "date": "2026-07-22", "shares": "100", "nav": "1.25"}]}
    result = fund_ops._build_positions_from_cache(
        {code: {"actual": bad_actual}}, [item], {"results": [], "_nav_log_view": {}},
    )
    position, = result["positions"]
    assert position["cleared_today"] and position["code"] == code
    assert position["official_daily_pnl"] is None and position["preview_daily_pnl"] is None

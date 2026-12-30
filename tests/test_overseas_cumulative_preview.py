'海外按净值日分场累计 —— web 层统一展示派生(docs/LOGIC.md §十.11)。'
from decimal import Decimal
from unittest.mock import patch

import pytest

from core.valuation import overseas_sessions as osx
from tests.store_helpers import FakeStore
from web.services.daily_pnl_service import (
    _aggregate_preview_daily_pnl,
    _compound_block_text,
    _compute_item_preview_sell_pnl,
    _compute_position_daily_pnl,
    _preview_target_nav_date,
    _resolve_today_est_rate,
    echo_valuation_override,
)

pytestmark = pytest.mark.usefixtures("overseas_calendar_coverage_2026")

CODE = "016452"
NAME = "南方纳斯达克100指数发起(QDII)A"
ROW = {"region": "US", "is_today_real": False, "shares": "100", "name": NAME, "code": CODE}
SHARES = Decimal("100")
NAV = Decimal("1.0")           # act.nav(N0 = 09-29)
MARKET_VAL = SHARES * NAV
COST = Decimal("90.0")


def rec(session, target, rate, *, phase="closed", updated_at=None, method="fit"):
    return {
        "session_date": session, "target_nav_date": target, "nav_day_mode": "us_same_day",
        "raw_rate": rate, "raw_source": "拟合(海外)", "raw_method": method,
        "formula_version": "fit_fx_nav_v3", "phase": phase,
        "updated_at": updated_at or f"{session[:4]}-{session[4:6]}-{int(session[6:]) + 1:02d} 05:02",
        "quote_as_of": f"{session[:4]}-{session[4:6]}-{session[6:]} 16:00",
        "compoundable": method == "fit",
    }


def slot(*records, updated_at=None):
    s = {"rate": records[-1]["raw_rate"], "source": "拟合(海外)",
         "nav_date": records[-1]["target_nav_date"], "key_shifted": True}
    if updated_at:
        s["updated_at"] = updated_at
    for r in records:
        assert osx.upsert_session_record(s, dict(r))
    return s


def entry(pending, *, act_date="2026-09-29", anchor="usIXIC"):
    return {
        "strategy": {"algo_id": "INDEX", "anchor": anchor, "desc": "纳指跟踪"},
        "actual": {"date": act_date, "nav": str(NAV), "base_nav": "0.99", "rate": 1.01},
        "pending_estimates": pending,
    }


T0930 = "20260930"
T1008 = "20261008"
PRIOR = {T0930: slot(rec("20260930", T0930, 10.0))}   # 09-30 单场 +10%,未确认


def holiday_entry(*, inflight=True, prior=True):
    """10-01 已收盘 +1%;10-02 在途 +2%(北京 10-02 晚 23:30 采样)。"""
    records = [rec("20261001", T1008, 1.0)]
    if inflight:
        records.append(rec("20261002", T1008, 2.0, phase="inflight", updated_at="2026-10-02 23:30"))
    pending = dict(PRIOR) if prior else {}
    pending[T1008] = slot(*records, updated_at="2026-10-02 23:30")
    return entry(pending)


def valuation(e, *, today, closed, inflight, row=None):
    return echo_valuation_override(e, row or dict(ROW), today, code=CODE,
                                   closed_session=closed, inflight_session=inflight)


def pnl(e, *, today, closed, inflight, row=None):
    return _compute_position_daily_pnl(
        CODE, {CODE: e}, row or dict(ROW), today, SHARES, NAV, MARKET_VAL, COST,
        name=NAME, closed_session=closed, inflight_session=inflight,
    )


@pytest.mark.parametrize("damage", [
    {"sessions": "junk"}, {"sessions": {}}, {"sessions_version": 99},
    {"sessions": {"20260911": {}}, "sessions_version": 1},
    {"sessions": {}, "sessions_version": 1}, {"session_family": "us"},
    {"sessions": {"20260911": rec("20260911", "20260911", 5), "bad": {}}, "sessions_version": 1},
])
def test_damaged_new_slot_never_uses_legacy_exemption(damage):
    """损坏的新槽在本日和前序链均不可用,顶层旧值不能掩盖损坏。"""
    damaged = {"rate": 5, "source": "拟合(海外)", "nav_date": "20260911",
               "key_shifted": True, **damage}
    e = entry({"20260911": damaged}, act_date="2026-09-10")
    o = valuation(e, today="20260912", closed="20260911", inflight=None)
    assert o["est_rate"] is None
    assert not o["est_accumulation"]["legacy_slot"]
    base = osx.derive_base_chain(e, target="20260914", mode="us_same_day",
                                 act_ymd="20260910", act_nav="1")
    assert not base.available


def test_china_calendar_unknown_cannot_be_proven_by_us_record():
    """一条美股记录不能证实未知中国长假的净值日归属。"""
    e = entry({"20281003": slot(rec("20281003", "20281003", 2))}, act_date="2028-10-02")
    o = valuation(e, today="20281004", closed="20281003", inflight=None)
    assert o["est_rate"] is None
    assert o["est_accumulation"]["completeness_reason"] == "calendar_uncovered:CN"
    assert o["est_accumulation"]["base_kind"] == "unavailable"
    assert osx.multi_session_gate("20281003", "us_same_day") == "session_calendar_unknown"


@pytest.mark.parametrize("shares", ["0", "100"])
@pytest.mark.parametrize("sell_kind", ["pending", "history"])
def test_missing_base_blocks_sell_amount_and_snapshot_fallback(shares, sell_kind):
    """缺前序净值链时,清仓/部分卖出均不能靠旧官净或当日快照复活金额。"""
    from web.services.daily_pnl_service import (
        _build_cleared_today_virtual_position,
        _compute_today_realized_sell_drift,
        _with_partial_sell_adjustments,
    )

    e = entry({"20260914": slot(rec("20260914", "20260914", -10, phase="inflight"))},
              act_date="2026-09-10")
    row = dict(ROW, is_today_real=True, est_rate=9)
    item = {"code": CODE, "name": NAME, "shares": shares, "history": [],
            "pending_sells": [{"sell_date": "2026-09-15", "sell_shares": "10"}]}
    if sell_kind == "history":
        item["pending_sells"] = []
        item["history"] = [{"type": "sell", "date": "2026-09-15", "shares": "10", "nav": "1"}]
    kw = {"closed_session": "20260911", "inflight_session": "20260914"}
    with patch("web.services.daily_pnl_service._usable_intraday_snapshot",
               return_value={"date": "20260915", "est_rate": 8}):
        assert _resolve_today_est_rate(e, row, "20260915", code=CODE, **kw) == (None, False)
        amount, has_value, kind, _ = _compute_item_preview_sell_pnl(item, e, row, "20260915", **kw)
        assert amount == 0 and not has_value and kind == "missing"
        if shares == "0":
            # v1.12.14 起今日全部卖出一律生成「今日已卖」虚拟行，但金额仍不得复活。
            virtual = _build_cleared_today_virtual_position(
                item, {CODE: e}, {CODE: row}, "20260915", **kw)
            assert virtual is not None and virtual["cleared_today"] is True
            assert virtual["estimated_daily_pnl"] is None
            assert virtual["official_daily_pnl"] is None
            assert virtual["preview_daily_pnl"] is None
            assert virtual["est_rate"] is None
        else:
            assert _compute_today_realized_sell_drift(
                [item], {CODE: e}, "20260915", row_map={CODE: row}, with_presence=True,
                **kw) == (Decimal("0"), Decimal("0"), False, False)
            main = pnl(e, today="20260915", closed="20260911", inflight="20260914")
            main.update(code=CODE, name=NAME)
            adjusted = _with_partial_sell_adjustments(
                [main], [item], {CODE: e}, "20260915", row_map={CODE: row}, **kw)[0]
            assert adjusted["estimated_daily_pnl"] is None
            assert adjusted["preview_daily_pnl"] is None


def test_genuine_legacy_single_slot_remains_compatible():
    """真正没有新结构标记的旧槽保留单场展示与金额。"""
    e = entry({"20260911": {"rate": 5, "source": "拟合(海外)",
                            "nav_date": "20260911", "key_shifted": True}}, act_date="2026-09-10")
    o = valuation(e, today="20260912", closed="20260911", inflight=None)
    assert o["est_rate"] == 5 and o["est_accumulation"]["legacy_slot"]
    assert pnl(e, today="20260912", closed="20260911", inflight=None)["estimated_daily_pnl"] == 5


@pytest.mark.parametrize("target,actual,today,available", [
    ("20260911", "2026-09-10", "20260912", True),
    ("20270104", "2026-12-31", "20270105", False),
])
def test_proxy_anchor_keeps_rate_but_requires_calendar_for_amount(target, actual, today, available):

    e = entry({target: {"rate": 1.5, "source": "拟合(海外)", "nav_date": target,
                        "key_shifted": True}}, act_date=actual, anchor="sh513100")
    o = valuation(e, today=today, closed=target, inflight=None)
    assert o["est_rate"] == 1.5 and o["est_accumulation"] is None
    r = pnl(e, today=today, closed=target, inflight=None)
    if available:
        assert r["estimated_daily_pnl"] == 1.5 and r["preview_kind"] == "pending"
        assert _resolve_today_est_rate(e, ROW, today, code=CODE, closed_session=target) == (Decimal("1.5"), True)
    else:
        assert r["estimated_daily_pnl"] is None and r["preview_kind"] == "missing"
        assert _resolve_today_est_rate(e, ROW, today, code=CODE, closed_session=target) == (None, False)


class TestHolidayEvening:
    """北京 10-02 晚(在途 10-02,已收盘 10-01,同净值日 10-08)。"""

    def test_valuation_column_absorbs_inflight(self):
        o = valuation(holiday_entry(), today="20261002", closed="20261001", inflight="20261002")
        assert o["est_rate"] == pytest.approx(3.02)
        assert o["est_source"] == "拟合·累计·盘中(海外)"
        assert o["est_time"] == "2026-10-08" and o["effective_date"] == "2026-10-08"
        assert o["confidence"] == "low"
        assert o["confidence_reason"] == (
            "2026-10-08 累计估值(含 2 场,其中 1 场盘中,截至 23:30);"
            "起点净值由 2026-09-29 官净串接 1 个未确认日推算"
        )
        # 估算净值 = 1.0 × 1.10(09-30 +10%)× 1.0302
        assert o["est_nav"] == Decimal("1.1332")
        d = o["est_accumulation"]
        assert d["sessions"] == ["2026-10-01", "2026-10-02"] and d["inflight_count"] == 1
        assert d["completeness"] == "complete" and d["expected_count"] == 2
        assert d["base_kind"] == "estimated_chain" and d["base_nav"] == "1.10"
        assert d["chain"] == [{"nav_date": "2026-09-30", "growth": "1.1", "kind": "single"}]
        assert d["value_kind"] == "compound" and d["state"] == "inflight_same_nav"

    def test_daily_pnl_stops_at_closed_session(self):
        r = pnl(holiday_entry(), today="20261002", closed="20261001", inflight="20261002")
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-10-08"
        # 份额 100 × 起点 1.1 × 1%
        assert r["estimated_daily_pnl"] == pytest.approx(1.1)
        assert r["estimated_daily_pnl_source"] == "拟合·累计(海外)"
        assert r["pnl_est_confidence"] == "medium"
        assert r["pnl_est_reason"].startswith("2026-10-08 累计估值(含 1 场,官方净值未出)")
        assert "串接 1 个未确认日推算" in r["pnl_est_reason"]
        assert r["preview_kind"] == "pending" and r["preview_nav_date"] == "2026-10-08"
        assert r["preview_daily_pnl"] == Decimal("1.1")
        assert r["preview_accumulation"]["includes_inflight"] is False
        assert r["preview_accumulation"]["session_count"] == 1
        assert r["preview_note"].startswith("2026-10-08 累计估值")

    def test_sell_paths_follow_row_selection_evening(self):
        """晚间:卖出补差与主行同一选择(只到已收盘场)、同一起点链本金(1.1),Review P1-4。"""
        e = holiday_entry()
        rate, has = _resolve_today_est_rate(e, dict(ROW), "20261002", code=CODE,
                                            closed_session="20261001", name=NAME,
                                            inflight_session="20261002")
        assert has and rate == Decimal("1.0")
        item = {"code": CODE, "name": NAME, "shares": "100", "history": [
            {"type": "sell", "date": "2026-10-02", "shares": "10", "nav": "1.0"},
        ], "pending_sells": []}
        amount, any_value, kind, nav_date = _compute_item_preview_sell_pnl(
            item, e, dict(ROW), "20261002", closed_session="20261001", inflight_session="20261002",
        )
        assert any_value and kind == "pending" and nav_date == "2026-10-08"
        # 本金 = 起点净值 1.1(09-29 官净 × 09-30 +10%),与主行同源;不再用 sell_nav 1.0
        assert amount == Decimal("10") * Decimal("1.1") * Decimal("1.0") / Decimal("100")


class TestAfterMidnight:
    """北京 10-03 凌晨(在途 10-02 仍未收盘):估值列与当日收益都含在途,同源同截止。"""

    def test_both_purposes_include_inflight(self):
        e = holiday_entry()
        o = valuation(e, today="20261003", closed="20261001", inflight="20261002")
        r = pnl(e, today="20261003", closed="20261001", inflight="20261002")
        assert o["est_rate"] == pytest.approx(3.02)
        assert r["estimated_daily_pnl"] == pytest.approx(100 * 1.1 * 0.0302)
        assert r["estimated_daily_pnl_source"] == "拟合·累计·盘中(海外)"
        assert r["pnl_est_confidence"] == "low"
        assert r["preview_accumulation"]["includes_inflight"] is True
        assert r["preview_accumulation"]["state"] == "inflight_after_midnight"
        assert r["preview_nav_date"] == "2026-10-08"

    def test_preview_target_follows_inflight_only_with_record(self):
        e = holiday_entry()
        assert _preview_target_nav_date(CODE, NAME, "20261003", "20261001",
                                        inflight_session="20261002", cache_entry=e) == "2026-10-08"
        # 行情仍停上一场(无在途记录):不开新场,回落已收盘目标
        stale = holiday_entry(inflight=False)
        assert _preview_target_nav_date(CODE, NAME, "20261003", "20261001",
                                        inflight_session="20261002", cache_entry=stale) == "2026-10-08"
        e2 = entry({"20260911": slot(rec("20260911", "20260911", 1.0))}, act_date="2026-09-10")
        assert _preview_target_nav_date(CODE, NAME, "20260915", "20260911",
                                        inflight_session="20260914", cache_entry=e2) == "2026-09-11"
        # 老调用(无 cache_entry)保守退化为已收盘口径
        assert _preview_target_nav_date(CODE, NAME, "20260915", "20260911",
                                        inflight_session="20260914") == "2026-09-11"

    def test_sell_drift_follows_row_after_midnight(self):
        """零点后主行已含在途:卖出补差同样含在途、同起点,不再把上一场收益混进同一行(P1-4)。"""
        e = holiday_entry()
        rate, has = _resolve_today_est_rate(e, dict(ROW), "20261003", code=CODE,
                                            closed_session="20261001", name=NAME,
                                            inflight_session="20261002")
        assert has and rate == Decimal("3.0200")
        # 显式不传在途(正式结算类调用)→ 仍是已收盘口径
        rate_closed, _ = _resolve_today_est_rate(e, dict(ROW), "20261003", code=CODE,
                                                 closed_session="20261001", name=NAME)
        assert rate_closed == Decimal("1.0")
        item = {"code": CODE, "name": NAME, "shares": "100", "history": [],
                "pending_sells": [{"sell_date": "2026-10-03", "sell_shares": "10"}]}
        amount, any_value, kind, _ = _compute_item_preview_sell_pnl(
            item, e, dict(ROW), "20261003", closed_session="20261001", inflight_session="20261002",
        )
        assert any_value and kind == "pending"
        assert amount == Decimal("10") * Decimal("1.1") * Decimal("3.0200") / Decimal("100")

    def test_partial_sell_adjustment_uses_same_target_as_row(self):
        """Review P1-4 复现:普通交易日零点后,行 = T2 在途(含起点链),补差不得取 T1 已收盘值。"""
        from web.services.daily_pnl_service import _with_partial_sell_adjustments
        e = entry({
            "20260910": slot(rec("20260910", "20260910", 10.0)),
            "20260911": slot(rec("20260911", "20260911", -10.0, phase="inflight",
                                 updated_at="2026-09-12 01:05"), updated_at="2026-09-12 01:05"),
        }, act_date="2026-09-09")
        item = {"code": CODE, "name": NAME, "shares": "100", "cost": "0.9", "history": [
            {"type": "sell", "date": "2026-09-12", "shares": "10", "nav": "1.0"},
        ], "pending_sells": []}
        row = pnl(e, today="20260912", closed="20260910", inflight="20260911")
        row.update({"code": CODE, "name": NAME})
        assert row["estimated_daily_pnl"] == pytest.approx(-11.0)        # 100 × 1.1 × −10%
        adjusted = _with_partial_sell_adjustments(
            [row], [item], {CODE: e}, "20260912", row_map={CODE: dict(ROW)},
            closed_session="20260910", inflight_session="20260911",
        )[0]
        # 补差 = 10 × 1.1 × −10% = −1.1(同目标 T2、同起点),不是 T1 的 +1
        assert adjusted["estimated_daily_pnl"] == pytest.approx(-12.1)
        assert adjusted["preview_daily_pnl"] == Decimal("-12.1")


def proxy_entry(pending, *, act_date="2026-09-10"):

    return entry(pending, act_date=act_date, anchor="sh513100")


PROXY_0911 = {"20260911": {"rate": -0.81, "nav_date": "20260911", "source": "拟合(海外)",
                           "updated_at": "2026-09-11 15:05"}}


class TestProxyAnchorMidnightRoll:
    '§7。'

    MIDNIGHT = dict(today="20260912", closed="20260910", inflight="20260911")   # 周六 00:13
    AFTER_CLOSE = dict(today="20260912", closed="20260911", inflight=None)      # 周六 04:00 后
    EVENING = dict(today="20260911", closed="20260910", inflight="20260911")    # 周五 21:35

    def test_valuation_column_rolls_at_midnight_to_frozen_proxy_slot(self):
        o = valuation(proxy_entry(PROXY_0911), **self.MIDNIGHT)
        assert o["est_rate"] == -0.81 and o["est_rate_raw"] == -0.81
        assert o["est_source"] == "拟合(海外)"                    # 不是「拟合·盘中(海外)」
        assert o["est_time"] == "2026-09-11" and o["effective_date"] == "2026-09-11"
        assert o["confidence"] == "medium"
        assert o["confidence_reason"] == "2026-09-11 估值(官方净值未出)"
        assert o["est_nav"] == Decimal("0.9919")                 # 起点 = 09-10 官净 1.0 × (1 − 0.81%)
        assert o["est_accumulation"] is None                     # 代理锚不出累计明细
        assert o["is_today_real"] is False

    def test_midnight_equals_after_us_close_bitwise(self):
        """零点翻页 = 04:00 后主选会显示的同一槽、同一值:三条消费链逐字段相同。"""
        e = proxy_entry(PROXY_0911)
        assert valuation(e, **self.MIDNIGHT) == valuation(e, **self.AFTER_CLOSE)
        assert pnl(e, **self.MIDNIGHT) == pnl(e, **self.AFTER_CLOSE)
        assert _resolve_today_est_rate(e, dict(ROW), "20260912", code=CODE, closed_session="20260910",
                                       name=NAME, inflight_session="20260911") == (Decimal("-0.81"), True)

    def test_daily_pnl_and_sell_drift_follow_same_target(self):
        e = proxy_entry(PROXY_0911)
        r = pnl(e, **self.MIDNIGHT)
        assert r["estimated_daily_pnl_status"] == "echo_estimate"
        assert r["estimated_daily_pnl_time"] == "2026-09-11"
        assert r["estimated_daily_pnl_source"] == "拟合(海外)"
        assert r["estimated_daily_pnl"] == pytest.approx(float(MARKET_VAL) * -0.81 / 100)
        assert r["pnl_est_confidence"] == "medium"
        assert r["preview_accumulation"] is None and r["preview_kind"] == "pending"
        assert r["preview_nav_date"] == "2026-09-11"
        item = {"code": CODE, "name": NAME, "shares": "100", "history": [],
                "pending_sells": [{"sell_date": "2026-09-12", "sell_shares": "10"}]}
        amount, any_value, kind, _ = _compute_item_preview_sell_pnl(
            item, e, dict(ROW), "20260912", closed_session="20260910", inflight_session="20260911",
        )
        assert any_value and kind == "pending"
        assert amount == Decimal("10") * Decimal("1.0") * Decimal("-0.81") / Decimal("100")

    def test_evening_before_midnight_still_echoes_official(self):
        """零点前(周五 21:35 美股在途)行为不变:09-10 已确认 → 官方 echo,不提前显 09-11 代理槽。"""
        e = proxy_entry(PROXY_0911)
        o = valuation(e, **self.EVENING)
        assert o["est_source"] == "官方" and o["est_rate"] == 1.01 and o["est_time"] == "2026-09-10"
        r = pnl(e, **self.EVENING)
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_time"] == "2026-09-10"

    def test_missing_rolled_slot_falls_back_to_official_not_fabricated(self):
        """零点后目标槽缺失(引擎当日没跑)→ 不伪造,回落官方 echo;不碰其他日期的槽。"""
        e = proxy_entry({}, act_date="2026-09-10")
        o = valuation(e, **self.MIDNIGHT)
        assert o["est_source"] == "官方" and o["est_time"] == "2026-09-10"
        assert pnl(e, **self.MIDNIGHT)["estimated_daily_pnl_status"] == "echo_official"

    def test_deep_lag_rolls_to_latest_and_chains_base(self):
        """官净滞后两日(act 09-09,09-10 / 09-11 两槽都未确认):零点后翻到最新的 09-11
        (v1.8.17「深滞后改显最新收盘 session」同向),起点净值由 09-09 官净串接 09-10 槽推算。"""
        e = proxy_entry({
            "20260910": {"rate": 10.0, "nav_date": "20260910", "source": "拟合(海外)"},
            **PROXY_0911,
        }, act_date="2026-09-09")
        o = valuation(e, **self.MIDNIGHT)
        assert o["est_rate"] == -0.81 and o["est_time"] == "2026-09-11"
        assert o["est_nav"] == Decimal("1.0911")     # 1.0 × 1.1 × (1 − 0.81%) = 1.09109 → 4 位
        assert "起点净值由 2026-09-09 官净串接 1 个未确认日推算" in o["confidence_reason"]
        r = pnl(e, **self.MIDNIGHT)
        assert r["estimated_daily_pnl"] == pytest.approx(100 * 1.1 * -0.0081)

    def test_real_us_anchor_without_inflight_record_is_not_rolled(self):
        """对照:真外盘 us 锚同一夹具(槽无 phase=inflight 记录,如 monitor 停跑)零点后**不**翻页 ——
        钟点到了但只有上一场行情不开新场(v1.10.14),它的槽值可能是在途旧样本,不能当最终值。"""
        e = entry(PROXY_0911, act_date="2026-09-10", anchor="usIXIC")
        o = valuation(e, **self.MIDNIGHT)
        assert o["est_source"] == "官方" and o["est_time"] == "2026-09-10"
        assert pnl(e, **self.MIDNIGHT)["estimated_daily_pnl_status"] == "echo_official"

    def test_holiday_proxy_no_slot_for_post_holiday_target(self):
        """国庆 10-02 凌晨(已收盘 09-30、在途 10-01 → 映射 10-08):A 股未开市,10-08 代理槽不存在
        → 09-30 已确认时官方 echo;09-30 未确认时沿 next_confirm 回退显 09-30 单槽(起点 = 09-29 官净)。"""
        confirmed = proxy_entry({}, act_date="2026-09-30")
        o = valuation(confirmed, today="20261002", closed="20260930", inflight="20261001")
        assert o["est_source"] == "官方" and o["est_time"] == "2026-09-30"
        lagging = proxy_entry({T0930: {"rate": 10.0, "nav_date": T0930, "source": "拟合(海外)"}},
                              act_date="2026-09-29")
        o2 = valuation(lagging, today="20261002", closed="20260930", inflight="20261001")
        assert o2["est_rate"] == 10.0 and o2["est_time"] == "2026-09-30"
        assert o2["est_source"] == "拟合(海外)" and o2["est_nav"] == Decimal("1.1")
        assert o2["est_accumulation"] is None


class TestRegularDaySwitching:
    """常规单场日:数值与 v1.10.14 逐字相同,只是多了估算净值与明细。"""

    def _entry(self, act_date, slots):
        return entry(slots, act_date=act_date)

    def test_evening_new_nav_date_previous_unconfirmed_holds(self):
        e = self._entry("2026-09-09", {
            "20260910": slot(rec("20260910", "20260910", 0.31)),
            "20260911": slot(rec("20260911", "20260911", 1.16, phase="inflight",
                                 updated_at="2026-09-11 23:41"), updated_at="2026-09-11 23:41"),
        })
        o = valuation(e, today="20260911", closed="20260910", inflight="20260911")
        assert o["est_rate"] == 0.31 and o["est_time"] == "2026-09-10"
        assert o["est_source"] == "拟合(海外)" and o["confidence"] == "medium"
        assert o["est_nav"] == Decimal("1.0031")
        r = pnl(e, today="20260911", closed="20260910", inflight="20260911")
        assert r["estimated_daily_pnl_time"] == "2026-09-10"
        assert r["estimated_daily_pnl"] == pytest.approx(float(MARKET_VAL) * 0.31 / 100)

    def test_evening_new_nav_date_previous_confirmed(self):
        e = self._entry("2026-09-10", {
            "20260911": slot(rec("20260911", "20260911", 1.16, phase="inflight",
                                 updated_at="2026-09-11 23:41"), updated_at="2026-09-11 23:41"),
        })
        o = valuation(e, today="20260911", closed="20260910", inflight="20260911")
        assert o["est_rate"] == 1.16 and o["est_source"] == "拟合·盘中(海外)"
        assert o["confidence_reason"] == "2026-09-11 盘中估值(美股在途,截至 23:41)"
        assert o["est_nav"] == Decimal("1.0116")
        r = pnl(e, today="20260911", closed="20260910", inflight="20260911")
        assert r["estimated_daily_pnl_status"] == "echo_official"
        assert r["estimated_daily_pnl_source"] == "官方"

    def test_after_midnight_previous_unconfirmed_chains_base(self):
        """N0=09-09,T1=09-10(+0.31% 未确认),T2=09-11 在途 +1.16%:零点后两列都进 T2,
        起点 = N0 × 1.0031。"""
        e = self._entry("2026-09-09", {
            "20260910": slot(rec("20260910", "20260910", 0.31)),
            "20260911": slot(rec("20260911", "20260911", 1.16, phase="inflight",
                                 updated_at="2026-09-12 01:05"), updated_at="2026-09-12 01:05"),
        })
        o = valuation(e, today="20260912", closed="20260910", inflight="20260911")
        assert o["est_rate"] == 1.16 and o["est_time"] == "2026-09-11"
        assert o["est_accumulation"]["base_kind"] == "estimated_chain"
        assert o["est_nav"] == (NAV * Decimal("1.0031") * Decimal("1.0116")).quantize(Decimal("0.0001"))
        r = pnl(e, today="20260912", closed="20260910", inflight="20260911")
        assert r["estimated_daily_pnl"] == pytest.approx(float(SHARES * NAV * Decimal("1.0031")) * 1.16 / 100)
        assert r["estimated_daily_pnl_source"] == "拟合·盘中(海外)"

    def test_stale_inflight_quote_falls_back_to_closed(self):
        """钟点到了在途,但 09-11 槽无在途记录(行情仍停 09-10)→ 不开新场。"""
        e = self._entry("2026-09-10", {
            "20260911": {"rate": 1.16, "nav_date": "20260911", "source": "拟合(海外)",
                         "updated_at": "2026-09-11 23:41"},
        })
        o = valuation(e, today="20260911", closed="20260910", inflight="20260911")
        assert o["est_source"] == "官方" and o["est_rate"] == 1.01   # 09-10 已确认 → 官方 echo

    def test_closed_single_session_keeps_display_pair(self):
        s = slot(rec("20260911", "20260911", 1.16))
        s.update({"display_rate": 1.08, "display_source": "拟合·校准(海外)"})
        e = self._entry("2026-09-10", {"20260911": s})
        o = valuation(e, today="20260914", closed="20260911", inflight=None)
        assert o["est_rate"] == 1.08 and o["est_source"] == "拟合·校准(海外)"
        assert o["confidence_reason"] == "2026-09-11 估值(官方净值未出)"
        assert o["est_accumulation"]["value_kind"] == "single"


class TestIncompleteAndDegraded:
    def test_missing_middle_session_is_partial_not_zero(self):
        pending = dict(PRIOR)
        pending[T1008] = slot(rec("20261001", T1008, 1.0), rec("20261005", T1008, 0.2))
        e = entry(pending)
        o = valuation(e, today="20261006", closed="20261005", inflight=None)
        assert o["est_rate"] is None and o["est_rate_raw"] is None     # 主估值留空(P2-6)
        assert o["est_accumulation"]["partial_rate"] == pytest.approx(1.202)   # 已记录部分只进明细
        assert o["confidence"] == "low"
        assert o["confidence_reason"] == "2026-10-08 累计估值不完整:缺少 1 场(已记录 2 场)"
        assert o["est_nav"] is None
        assert o["est_accumulation"]["missing_sessions"] == ["2026-10-02"]
        assert o["est_accumulation"]["amount_available"] is False
        r = pnl(e, today="20261006", closed="20261005", inflight=None)
        assert r["estimated_daily_pnl"] is None and r["estimated_daily_pnl_status"] == "missing"
        assert r["preview_kind"] == "missing" and r["preview_daily_pnl"] is None
        assert r["pnl_est_reason"] == "2026-10-08 累计估值不完整:缺少 1 场(已记录 2 场)"
        assert r["preview_note"] == r["pnl_est_reason"]

    def test_prior_target_missing_leaves_amount_blank(self):
        """前序净值日 09-30 缺记录:10-08 累计率仍可显示,估算净值与金额留空。"""
        e = entry({T1008: slot(rec("20261001", T1008, 1.0), rec("20261002", T1008, 2.0))})
        o = valuation(e, today="20261003", closed="20261002", inflight=None)
        assert o["est_rate"] == pytest.approx(3.02)
        assert o["est_nav"] is None
        assert "起点净值链缺失(chain_incomplete:20260930:missing_sessions)" in o["confidence_reason"]
        r = pnl(e, today="20261003", closed="20261002", inflight=None)
        assert r["estimated_daily_pnl"] is None and r["preview_kind"] == "missing"
        assert "起点净值链缺失" in r["pnl_est_reason"]

    def test_stale_inflight_sample_after_close_is_not_final(self):
        """04:00 收盘后 monitor 尚未重跑:10-02 只剩盘中样本 → 不当最终值,标不完整。"""
        e = holiday_entry()
        o = valuation(e, today="20261003", closed="20261002", inflight=None)
        assert o["est_rate"] is None and o["confidence"] == "low"
        assert o["est_accumulation"]["partial_rate"] == pytest.approx(1.0)
        assert o["confidence_reason"] == "2026-10-08 累计估值不完整:上一场只有盘中样本,缺 1 场(已记录 1 场)"
        assert o["est_accumulation"]["issues"] == [["2026-10-02", "final_quote_missing"]]
        assert o["est_accumulation"]["completeness"] == "partial"
        r = pnl(e, today="20261003", closed="20261002", inflight=None)
        assert r["preview_kind"] == "missing"

    def test_official_t1_replaces_chain_base(self):
        pending = {T1008: slot(rec("20261001", T1008, 1.0), rec("20261002", T1008, 2.0))}
        e = entry(pending, act_date="2026-09-30")
        e["actual"]["nav"] = "1.08"
        o = valuation(e, today="20261003", closed="20261002", inflight=None)
        assert o["est_accumulation"]["base_kind"] == "official"
        assert o["est_nav"] == (Decimal("1.08") * Decimal("1.0302")).quantize(Decimal("0.0001"))
        r = _compute_position_daily_pnl(
            CODE, {CODE: e}, dict(ROW), "20261003", SHARES, Decimal("1.08"),
            SHARES * Decimal("1.08"), COST, name=NAME, closed_session="20261002",
        )
        assert r["estimated_daily_pnl"] == pytest.approx(float(SHARES * Decimal("1.08")) * 0.0302)

    def test_legacy_slot_on_multi_session_target_is_flagged(self):
        pending = dict(PRIOR)
        pending[T1008] = {"rate": 0.8, "nav_date": T1008, "source": "拟合(海外)"}
        e = entry(pending)
        o = valuation(e, today="20261006", closed="20261005", inflight=None)
        assert o["est_rate"] is None and o["confidence"] == "low"
        assert o["est_accumulation"]["partial_rate"] == 0.8
        assert o["confidence_reason"] == "2026-10-08 场次完整性待确认(升级前单场记录,应有多场;已记录 0 场)"
        assert o["est_accumulation"]["completeness"] == "unknown"
        r = pnl(e, today="20261006", closed="20261005", inflight=None)
        assert r["estimated_daily_pnl"] is None and r["preview_kind"] == "missing"

    def test_incompatible_source_leaves_main_value_blank_with_reason(self):
        """多场目标混入不可复利来源:主值留空、说明原因,不静默拼接也不冒充官方 echo。"""
        pending = {T1008: slot(rec("20261001", T1008, 1.0),
                               rec("20261002", T1008, 0.5, method="hybrid"))}
        e = entry(pending)
        o = valuation(e, today="20261003", closed="20261002", inflight=None)
        assert o["est_source"] == "拟合·累计(海外)" and o["est_rate"] is None
        assert o["confidence_reason"] == "2026-10-08 累计不可用:来源不可复利(2026-10-02)"
        assert o["est_accumulation"]["partial_rate"] is None
        r = pnl(e, today="20261003", closed="20261002", inflight=None)
        assert r["estimated_daily_pnl"] is None and r["preview_kind"] == "missing"
        assert "来源不可复利" in r["pnl_est_reason"]

    @pytest.mark.parametrize("target,closed,records,reason,text", [
        # 应有的两场都在，另有一条记录归错净值日
        (T1008, "20261002", [rec("20260930", T1008, 0.2), rec("20261001", T1008, 1.0), rec("20261002", T1008, 0.5)],
         "mapping_mismatch", "2026-10-08 累计估值不完整:有场次记录对应的净值日与现行规则不符(已记录 2 场)"),
        # 美股感恩节全天休市却有记录
        ("20261126", "20261127", [rec("20261126", "20261126", 1.0)],
         "unexpected_session", "2026-11-26 估值不完整:记录里有不属于这个净值日的场次(已记录 1 场)"),
        ("20261126", "20261127", [{**rec("20261126", "20261126", 1.0), "nav_day_mode": "us_next_cn_trading_day"}],
         "mode_mismatch", "2026-11-26 估值不完整:有场次记录的净值日口径与当前设置不同(已记录 0 场)"),
    ])
    def test_mismatched_records_are_explained_in_chinese(self, target, closed, records, reason, text):
        """不缺场、只是有记录对不上:照实说原因，不写「缺少 0 场」，也不露出内部代号。"""
        e = entry({target: slot(*records)}, act_date="2026-09-30" if target == T1008 else "2026-11-25")
        o = valuation(e, today=closed, closed=closed, inflight=None)
        assert o["est_rate"] is None and o["est_accumulation"]["completeness_reason"] == reason
        assert o["confidence_reason"] == text

    @pytest.mark.parametrize("block,text", [
        ("source_incompatible:20261001,20261002", "来源不可复利(2026-10-01、2026-10-02)"),
        ("formula_mismatch:fit_fx_nav_v3,fit_fx_nav_v4", "各场估值算法版本不一致"),
        ("anchor_mismatch:usIXIC,usINX", "各场跟踪锚不一致"),
        ("index_rate_missing", "缺少指数涨跌幅"), ("arithmetic_error", "累计计算异常"),
        ("brand_new_kind:raw", "场次记录异常"), (None, "场次记录异常"),
    ])
    def test_compound_block_never_leaks_internal_codes(self, block, text):
        assert _compound_block_text(block) == text

    def test_corrupted_sessions_structure_degrades_safely(self):
        pending = dict(PRIOR)
        pending[T1008] = {"rate": 0.8, "nav_date": T1008, "source": "拟合(海外)",
                          "sessions": "junk", "sessions_version": 1}
        e = entry(pending)
        o = valuation(e, today="20261006", closed="20261005", inflight=None)
        assert o["est_rate"] is None and o["est_accumulation"]["completeness"] == "unknown"
        assert o["est_accumulation"]["partial_rate"] is None

    def test_proxy_anchor_never_inflight_and_no_claims(self):
        """CN 上市 ETF 代理锚:不复制美股场次,沿既有单槽规则;不出累计明细。"""
        pending = {"20260911": {"rate": -0.81, "nav_date": "20260911", "source": "拟合(海外)",
                                "updated_at": "2026-09-11 15:05"}}
        e = entry(pending, act_date="2026-09-10", anchor="sh513100")
        o = valuation(e, today="20260911", closed="20260910", inflight="20260911")
        assert o["est_source"] == "官方"        # 09-10 已确认,不切在途
        o2 = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o2["est_rate"] == -0.81 and o2["est_source"] == "拟合(海外)"
        assert o2["est_accumulation"] is None
        assert o2["est_nav"] == Decimal("0.9919")
        r = pnl(e, today="20260912", closed="20260911", inflight=None)
        assert r["preview_accumulation"] is None
        assert r["estimated_daily_pnl"] == pytest.approx(float(MARKET_VAL) * -0.81 / 100)

    def test_watchlist_row_same_valuation_semantics_no_amount(self):
        o = valuation(holiday_entry(), today="20261002", closed="20261001", inflight="20261002",
                      row={**ROW, "shares": "0"})
        assert o["est_rate"] == pytest.approx(3.02)
        assert o["est_source"] == "拟合·累计·盘中(海外)"


class TestHeadlineCoverage:
    def test_preview_inflight_count(self):
        positions = [
            {"code": "a", "preview_kind": "pending", "preview_daily_pnl": Decimal("1"),
             "preview_accumulation": {"includes_inflight": True}},
            {"code": "b", "preview_kind": "pending", "preview_daily_pnl": Decimal("2"),
             "preview_accumulation": {"includes_inflight": False}},
            {"code": "c", "preview_kind": "missing", "preview_daily_pnl": None,
             "preview_accumulation": {"includes_inflight": True}},
            {"code": "d", "preview_kind": "pending", "preview_daily_pnl": Decimal("3")},
        ]
        agg = _aggregate_preview_daily_pnl(positions, Decimal("100"))
        assert agg["preview_inflight_count"] == 1
        assert agg["preview_pending_count"] == 3 and agg["preview_missing_count"] == 1
        assert agg["preview_daily_pnl"] == 6.0


class TestPayloadIntegration:
    def test_valuation_payload_carries_accumulation_detail(self, monkeypatch):
        from datetime import date, datetime
        from core.valuation import nav_alignment
        from web.services.api_service import get_valuation_payload
        # 美东 2026-10-02 11:30(在途)= 北京 10-02 23:30
        monkeypatch.setattr(nav_alignment, "now_us_eastern", lambda: datetime(2026, 10, 2, 11, 30))
        monitor = {"results": [{
            "code": CODE, "name": NAME, "shares": 100, "region": "US", "is_today_real": False,
            "est_rate": 1.0, "est_source": "拟合(海外)", "confidence": "medium",
        }], "market_times": {}, "cached": False, "server_elapsed_ms": 1.0}
        with patch("web.services.api_service.get_monitor_result", return_value=monitor), \
             patch("web.services.api_service.load_cache_readonly", return_value={CODE: holiday_entry()}), \
             patch("web.services.api_service.today_bjt", return_value=date(2026, 10, 2)):
            payload = get_valuation_payload(FakeStore([]))
        f = payload["funds"][0]
        assert f["est_rate"] == pytest.approx(3.02)
        assert f["est_source"] == "拟合·累计·盘中(海外)"
        assert f["est_accumulation"]["session_count"] == 2
        assert f["est_accumulation"]["inflight_count"] == 1
        import json
        json.dumps(f["est_accumulation"], allow_nan=False)


class TestReviewRound1Fixes:
    """独立 Review 首轮 5 P1 + 1 P2 的最小复现(修复后期望)。"""

    def test_p1_2a_single_session_stale_inflight_record_is_not_complete(self):
        """单场目标只剩盘中样本(phase=inflight 但已收盘)→ 主值留空、金额留空,不走旧槽兼容。"""
        e = entry({"20260911": slot(rec("20260911", "20260911", 1.16, phase="inflight",
                                        updated_at="2026-09-11 23:41"))}, act_date="2026-09-10")
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o is not None and o["est_rate"] is None
        assert o["est_accumulation"]["complete"] is False
        assert o["est_accumulation"]["partial_rate"] == 1.16
        r = pnl(e, today="20260912", closed="20260911", inflight=None)
        assert r["estimated_daily_pnl"] is None and r["preview_kind"] == "missing"
        assert "上一场只有盘中样本" in r["pnl_est_reason"]

    def test_p1_2b_uncovered_year_single_session_with_record_is_complete(self, monkeypatch):
        """休市表未覆盖年份的单场常规日:已记录即证实 → 仍完整、金额照常。"""
        monkeypatch.setattr(osx, "is_trading_day", lambda d: d.weekday() < 5)
        e = entry({"20280104": slot(rec("20280104", "20280104", 1.0))}, act_date="2028-01-03")
        o = valuation(e, today="20280105", closed="20280104", inflight=None)
        assert o["est_rate"] == 1.0 and o["est_accumulation"]["completeness"] == "complete"
        r = pnl(e, today="20280105", closed="20280104", inflight=None)
        assert r["estimated_daily_pnl"] == pytest.approx(1.0)

    def test_p1_2c_next_confirm_fallback_onto_multi_session_target_is_not_complete(self):
        """最新目标缺槽 → 回退到长假旧目标 10-08(只剩最后一场 −10%):不得当完整累计入账。"""
        pending = {T1008: slot(rec("20261008", T1008, -10.0))}      # 六场只记了最后一场
        e = entry(pending, act_date="2026-09-30")
        # 10-13 白天:已收盘 10-12 → 目标 10-12 无槽 → 回退 next_confirm=10-08
        o = valuation(e, today="20261013", closed="20261012", inflight=None)
        assert o["est_time"] == "2026-10-08"
        assert o["est_rate"] is None
        assert o["est_accumulation"]["partial_rate"] == pytest.approx(-10.0)
        assert o["est_accumulation"]["missing_sessions"] == [
            "2026-10-01", "2026-10-02", "2026-10-05", "2026-10-06", "2026-10-07"]
        r = pnl(e, today="20261013", closed="20261012", inflight=None)
        assert r["estimated_daily_pnl"] is None and r["preview_kind"] == "missing"

    def test_p1_3_chain_reuses_displayed_calibrated_rate(self):
        """前一笔 raw +10% 但展示(β 校准)+5%:下一笔起点必须用 1.05,估算净值 0.945。"""
        prior = slot(rec("20260930", T0930, 10.0))
        prior.update({"display_rate": 5.0, "display_source": "拟合·校准(海外)"})
        e = entry({T0930: prior, T1008: slot(rec("20261001", T1008, -10.0))})
        o_prior = valuation(e, today="20261001", closed="20260930", inflight=None)
        assert o_prior["est_rate"] == 5.0 and o_prior["est_nav"] == Decimal("1.0500")
        o = valuation(e, today="20261003", closed="20261002", inflight=None)
        assert o["est_rate"] is None            # 10-02 缺记录 → 10-08 不完整,主值留空
        from core.valuation import overseas_sessions as osx
        base = osx.derive_base_chain(e, target=T1008, mode="us_same_day", act_ymd="20260929", act_nav="1.0")
        assert base.base_kind == "estimated_chain" and base.base_nav == Decimal("1.050")
        # 单场完整目标 + 链起点:估算净值 = 1.05 × 0.9 = 0.945
        e2 = entry({T0930: prior, "20261008": slot(*[rec(s, T1008, r) for s, r in (
            ("20261001", -10.0), ("20261002", 0.0), ("20261005", 0.0),
            ("20261006", 0.0), ("20261007", 0.0), ("20261008", 0.0))])})
        o2 = valuation(e2, today="20261009", closed="20261008", inflight=None)
        assert o2["est_rate"] == pytest.approx(-10.0)
        assert o2["est_nav"] == Decimal("0.9450")

    def test_p1_5_single_record_non_compoundable_source_blocks_multi_target(self):
        """长假第一场标 holding_top10 / compoundable=false:不得进入完整累计金额。"""
        pending = dict(PRIOR)
        pending[T1008] = slot(rec("20261001", T1008, 1.0, method="holding_top10"))
        e = entry(pending)
        o = valuation(e, today="20261002", closed="20261001", inflight=None)
        assert o["est_rate"] is None
        assert o["est_accumulation"]["compound_block"] == "source_incompatible:20261001"
        r = pnl(e, today="20261002", closed="20261001", inflight=None)
        assert r["estimated_daily_pnl"] is None and r["preview_kind"] == "missing"
        # 单场常规日不受影响:来源资格只对多场目标裁决
        e_single = entry({"20260911": slot(rec("20260911", "20260911", 1.0, method="holding_top10"))},
                         act_date="2026-09-10")
        assert valuation(e_single, today="20260912", closed="20260911", inflight=None)["est_rate"] == 1.0

    def test_p2_6_partial_rate_never_occupies_main_value(self):
        pending = dict(PRIOR)
        pending[T1008] = slot(rec("20261001", T1008, 1.0), rec("20261005", T1008, 0.2))
        e = entry(pending)
        o = valuation(e, today="20261006", closed="20261005", inflight=None)
        assert o["est_rate"] is None and o["est_rate_raw"] is None and o["est_nav"] is None
        assert o["est_source"] == "拟合·累计(海外)"
        assert o["est_accumulation"]["partial_rate"] == pytest.approx(1.202)


# ---------------------------------------------------------------------------
# v1.10.23 假期 FX 保底分层:展示契约(设计稿 §7)
# ---------------------------------------------------------------------------

def _ref_rec(session, target, index_rate, *, level_before=7.00, anchor="usIXIC", **extra):
    """一条 L3「FX 未知」参考场(fx_pp 恒 0 → index_rate == raw_rate)。

    R4 P2-2:默认带 `anchor` —— `_fx_recovery_growth` 已 fail-closed(缺锚不补算),
    写侧本就始终写 anchor,fixture 必须跟上真实形状。"""
    r = rec(session, target, index_rate)
    r.update({"fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE, "fx_known": False, "fx_pp": 0.0,
              "fx_pair": None, "index_rate": index_rate, "anchor": anchor,
              "fx_level_before": level_before, "learning_block": "fx_neutral_reference"})
    r.update(extra)
    return r


def _l2_rec(session, target, raw, *, fx_pp=0.15, lag=3605, anchor="usIXIC", **extra):
    r = rec(session, target, raw)
    r.update({"fx_mode": osx.FX_MODE_CLOSE_RECOVERY, "fx_known": True, "fx_pp": fx_pp,
              "fx_pair": "USDCNH", "index_rate": round(raw - fx_pp, 4), "anchor": anchor,
              "fx_lag_seconds": lag, "fx_source": "tencent",
              "learning_block": "fx_close_recovery"})
    r.update(extra)
    return r


class TestReferenceDisplay:
    def _holiday(self, *records):
        pending = dict(PRIOR)
        pending[T1008] = slot(*records, updated_at="2026-10-09 05:02")
        return entry(pending)

    def test_multi_session_reference_label_and_confidence(self):
        """国庆 6 场全缺 FX:标「拟合·累计·参考(海外)」、confidence=low、reason 说清缺 FX 场数。"""
        e = self._holiday(*[_ref_rec(s, T1008, 1.0) for s in
                            ("20261001", "20261002", "20261005", "20261006",
                             "20261007", "20261008")])
        o = valuation(e, today="20261009", closed="20261008", inflight=None)
        assert o["est_source"] == "拟合·累计·参考(海外)"
        assert o["confidence"] == "low"
        assert "参考估值(缺汇率,按汇率不变假设;含 6 场,其中 6 场缺 FX)" in o["confidence_reason"]
        assert o["est_rate"] == pytest.approx(6.1520, abs=1e-4)    # 1.01^6 − 1
        assert o["est_accumulation"]["reference"] is True
        assert len(o["est_accumulation"]["fx_unknown_sessions"]) == 6
        assert o["est_accumulation"]["fx_recovered"] is False

    def test_fx_recovered_reason_suffix(self):
        e = self._holiday(*[_ref_rec(s, T1008, 1.0) for s in
                            ("20261001", "20261002", "20261005", "20261006",
                             "20261007", "20261008")])
        e["pending_estimates"][T1008]["fx_recovery"] = {
            "pair": "USDCNH", "level_before": 7.00, "ts_before": 1.0,
            "level_after": 7.07, "ts_after": 2.0,
        }
        o = valuation(e, today="20261009", closed="20261008", inflight=None)
        assert ";汇率按假期前后报价整段补算" in o["confidence_reason"]
        assert o["est_accumulation"]["fx_recovered"] is True
        assert o["est_accumulation"]["fx_growth"] == str(Decimal("7.07") / Decimal("7.00"))

    def test_single_session_reference_label(self):
        """常规单场日缺 FX(非长假):标「拟合·参考(海外)」、low。"""
        e = entry({"20260911": slot(_ref_rec("20260911", "20260911", 1.0))},
                  act_date="2026-09-10")
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o["est_source"] == "拟合·参考(海外)"
        assert o["confidence"] == "low"
        assert "参考估值(缺汇率,按汇率不变假设;缺 FX 1 场)" in o["confidence_reason"]
        assert o["est_rate"] == pytest.approx(1.0)

    def test_single_reference_recovery_changes_displayed_rate(self):
        """单场补算 FX 后，估值列与今日预估使用派生的整段涨幅。"""
        from core.valuation.fx_quality import us_session_close

        s = slot(_ref_rec("20260911", "20260911", 1.0))
        close = us_session_close("20260911").timestamp()
        s["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.00,
                            "ts_before": close - 86400, "level_after": 7.07, "ts_after": close}
        e = entry({"20260911": s}, act_date="2026-09-10")
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o["est_rate"] == pytest.approx(2.01)
        assert o["est_nav"] == Decimal("1.0201")
        assert o["est_accumulation"]["fx_recovered"] is True
        p = pnl(e, today="20260912", closed="20260911", inflight=None)
        assert p["preview_daily_pnl"] == Decimal("2.01")
        assert p["preview_accumulation"]["fx_recovered"] is True
        # 老缓存中已记下的次日价差同样不能进入单场累计、估算净值和今日预估金额。
        s["fx_recovery"]["ts_after"] = close + 1
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o["est_rate"] == 1.0 and o["est_nav"] == Decimal("1.01")
        assert not o["est_accumulation"]["fx_recovered"]
        p = pnl(e, today="20260912", closed="20260911", inflight=None)
        assert p["preview_daily_pnl"] == Decimal("1.00")

    def test_l2_keeps_medium_and_adds_lag_note(self):
        """L2 单场:来源与 confidence 不变(medium),reason 追加「汇率取收盘前 N 分钟报价」。"""
        e = entry({"20260911": slot(_l2_rec("20260911", "20260911", 1.15))},
                  act_date="2026-09-10")
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o["est_source"] == "拟合(海外)"
        assert o["confidence"] == "medium"
        assert ";汇率取收盘前 60 分钟报价" in o["confidence_reason"]
        assert o["est_accumulation"]["reference"] is False

    def test_mixed_known_and_unknown_marks_reference(self):

        e = self._holiday(
            _l2_rec("20261001", T1008, 1.15),
            *[_ref_rec(s, T1008, 1.0) for s in
              ("20261002", "20261005", "20261006", "20261007", "20261008")],
        )
        o = valuation(e, today="20261009", closed="20261008", inflight=None)
        assert o["est_source"] == "拟合·累计·参考(海外)"
        assert o["est_accumulation"]["reference"] is True
        assert "含 6 场,其中 5 场缺 FX" in o["confidence_reason"]
        # 已知场也按 index_rate(1.00)复利,不与整段 FX 重复叠加
        assert o["est_rate"] == pytest.approx(6.1520, abs=1e-4)

    def test_fresh_sessions_unchanged(self):
        """全 fresh(含旧记录无新键)→ 标签 / confidence 逐位沿用 v1.10.22。"""
        e = self._holiday(*[rec(s, T1008, 1.0) for s in
                            ("20261001", "20261002", "20261005", "20261006",
                             "20261007", "20261008")])
        o = valuation(e, today="20261009", closed="20261008", inflight=None)
        assert o["est_source"] == "拟合·累计(海外)"
        assert o["confidence"] == "medium"
        assert "参考估值" not in o["confidence_reason"]
        assert o["est_accumulation"]["reference"] is False

    def test_reference_amount_still_available(self):

        e = self._holiday(*[_ref_rec(s, T1008, 1.0) for s in
                            ("20261001", "20261002", "20261005", "20261006",
                             "20261007", "20261008")])
        p = pnl(e, today="20261009", closed="20261008", inflight=None)
        assert p["preview_kind"] == "pending"
        assert p["preview_daily_pnl"] is not None
        assert p["preview_accumulation"]["reference"] is True


class TestReferenceHeadlineCount:
    def test_preview_reference_count(self):
        positions = [
            {"code": "a", "preview_kind": "pending", "preview_daily_pnl": Decimal("1"),
             "preview_accumulation": {"reference": True}},
            {"code": "b", "preview_kind": "pending", "preview_daily_pnl": Decimal("2"),
             "preview_accumulation": {"reference": False, "includes_inflight": True}},
            {"code": "c", "preview_kind": "missing", "preview_daily_pnl": None,
             "preview_accumulation": {"reference": True}},
            {"code": "d", "preview_kind": "pending", "preview_daily_pnl": Decimal("3")},
        ]
        agg = _aggregate_preview_daily_pnl(positions, Decimal("100"))
        assert agg["preview_reference_count"] == 1     # 只数 pending 行
        assert agg["preview_inflight_count"] == 1


class TestReferenceBeatsInflight:
    """Review R1 P1-2:参考态优先于在途态,「缺汇率」不得被在途标签盖掉。

    最常见的假期形态就是「前几场已收盘但缺 FX + 当前这场还在途」——修前 source 走
    `拟合·累计·盘中(海外)`、reason 走普通「累计估值(含在途)」,用户完全看不出这个数
    是按汇率不变假设算出来的。
    """

    def _entry(self, *records):
        pending = dict(PRIOR)
        pending[T1008] = slot(*records, updated_at="2026-10-02 23:30")
        return entry(pending)

    def test_multi_reference_with_inflight_keeps_reference_label(self):
        e = self._entry(
            _ref_rec("20261001", T1008, 1.0),
            rec("20261002", T1008, 2.0, phase="inflight", updated_at="2026-10-02 23:30"),
        )
        o = valuation(e, today="20261003", closed="20261001", inflight="20261002")
        assert o["est_source"] == "拟合·累计·参考(海外)"          # 不再是「拟合·累计·盘中」
        assert o["confidence"] == "low"
        assert "参考估值(缺汇率,按汇率不变假设" in o["confidence_reason"]
        assert "1 场缺 FX" in o["confidence_reason"]
        assert "其中 1 场盘中" in o["confidence_reason"]          # 在途作为附加信息保留
        assert o["est_accumulation"]["reference"] is True
        assert o["est_accumulation"]["includes_inflight"] is True

    def test_amount_and_rate_still_produced(self):

        e = self._entry(
            _ref_rec("20261001", T1008, 1.0),
            rec("20261002", T1008, 2.0, phase="inflight", updated_at="2026-10-02 23:30"),
        )
        o = valuation(e, today="20261003", closed="20261001", inflight="20261002")
        assert o["est_rate"] is not None
        p = pnl(e, today="20261003", closed="20261001", inflight="20261002")
        # 当日收益口径晚间只到已收盘场 —— 两条 purpose 走同一函数、同一参考分支
        assert p["preview_accumulation"]["reference"] is True
        assert "参考估值(缺汇率" in (p["pnl_est_reason"] or "")
        assert p["pnl_est_confidence"] == "low"

    def test_after_midnight_both_columns_reference(self):
        """北京零点后两列同源含在途:两边都必须是参考标签。"""
        e = self._entry(
            _ref_rec("20261001", T1008, 1.0),
            rec("20261002", T1008, 2.0, phase="inflight", updated_at="2026-10-03 01:30"),
        )
        o = valuation(e, today="20261003", closed="20261001", inflight="20261002")
        p = pnl(e, today="20261003", closed="20261001", inflight="20261002")
        assert o["est_source"] == "拟合·累计·参考(海外)"
        assert o["est_accumulation"]["includes_inflight"] is True
        assert p["preview_accumulation"]["reference"] is True

    def test_no_reference_inflight_label_unchanged(self):
        """全 fresh + 在途 → 逐位沿用 v1.10.22 的「拟合·累计·盘中(海外)」。"""
        e = self._entry(
            rec("20261001", T1008, 1.0),
            rec("20261002", T1008, 2.0, phase="inflight", updated_at="2026-10-02 23:30"),
        )
        o = valuation(e, today="20261003", closed="20261001", inflight="20261002")
        assert o["est_source"] == "拟合·累计·盘中(海外)"
        assert "参考估值" not in o["confidence_reason"]
        assert o["est_accumulation"]["reference"] is False

    def test_headline_counts_reference_and_inflight_together(self):
        """同一只基金既在途又缺汇率时,两个计数都要记上(tooltip 两句并列)。"""
        positions = [
            {"code": "a", "preview_kind": "pending", "preview_daily_pnl": Decimal("1"),
             "preview_accumulation": {"reference": True, "includes_inflight": True}},
        ]
        agg = _aggregate_preview_daily_pnl(positions, Decimal("100"))
        assert agg["preview_reference_count"] == 1
        assert agg["preview_inflight_count"] == 1


class TestFallbackSwitchReadSide:
    'Review R3 P1:`FC_FX_FALLBACK=0` 的**读侧**语义。'

    def _l3_entry(self):
        """开关开启时会写出的完整 L3 cache fixture:fx_known=False + learning_block +
        fx_recovery 齐全(6 场国庆全缺 FX,节后已补算)。"""
        records = [_ref_rec(s, T1008, 1.0) for s in
                   ("20261001", "20261002", "20261005", "20261006", "20261007", "20261008")]
        pending = dict(PRIOR)
        s = slot(*records, updated_at="2026-10-09 05:02")
        s["fx_recovery"] = {"pair": "USDCNH", "level_before": 7.00, "ts_before": 1.0,
                            "level_after": 7.07, "ts_after": 2.0}
        s["learning_block"] = "fx_neutral_reference"
        pending[T1008] = s
        return entry(pending)

    # —— 对照组:开关开启(默认)——

    def test_switch_on_shows_reference(self):
        e = self._l3_entry()
        o = valuation(e, today="20261009", closed="20261008", inflight=None)
        assert o["est_rate"] is not None
        assert o["est_source"] == "拟合·累计·参考(海外)"
        assert o["est_accumulation"]["reference"] is True
        assert o["est_accumulation"]["fx_recovered"] is True

    # —— 关闭组 ——

    def test_switch_off_valuation_column_blank(self, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._l3_entry()
        o = valuation(e, today="20261009", closed="20261008", inflight=None)
        assert o["est_rate"] is None                      # 展示留空(v1.10.22 口径)
        acc = o["est_accumulation"]
        assert acc["reference"] is False
        assert acc["fx_recovered"] is False
        assert acc["fx_growth"] is None
        assert acc["fx_unknown_sessions"] == []
        assert acc["session_count"] == 0                  # L3 场一条都没进 used
        # 拒收原因独立可诊断;R6 P1 起 reason 用**专门文案**(不再借用「缺 N 场」——
        # 拒收发生在数场次之前,那个 N 是拼出来的)
        assert acc["fallback_rejected"] is True
        assert acc["completeness_reason"] == "fx_fallback_disabled"
        assert "参考估值" not in o["confidence_reason"]
        assert o["confidence_reason"] == "2026-10-08 保底估值已关闭,该日不展示"
        assert o["confidence"] == "low"

    def test_switch_off_daily_pnl_blank_too(self, monkeypatch):
        """当日收益与估值列同源同口径:两条 purpose 都走同一派生函数。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._l3_entry()
        p = pnl(e, today="20261009", closed="20261008", inflight=None)
        assert p["preview_daily_pnl"] is None
        assert p["preview_kind"] == "missing"
        assert p["preview_accumulation"]["reference"] is False
        assert "参考估值" not in (p["pnl_est_reason"] or "")

    def test_switch_off_learning_block_still_applies(self, monkeypatch):
        """③ 已写入的保底样本永不进学习 —— 槽级 learning_block 关闭时继续生效。"""
        from core.engine.monitor import LiveMonitorEngine
        from unittest.mock import patch as _patch
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._l3_entry()
        assert e["pending_estimates"][T1008]["learning_block"] == "fx_neutral_reference"
        with _patch.object(LiveMonitorEngine, "_multi_session_gate_reasons", return_value=()):
            LiveMonitorEngine._record_error_history(
                e, T1008, 1.23, "拟合·累计·参考(海外)", code=CODE, name=NAME,
                act={"rate": 1.23, "date": "2026-10-08", "nav": 1.52},
            )
        assert not e.get("error_history")
        assert not e.get("candidate_errors")
        assert not e.get("shadow_errors")
        assert not e.get("model_shadow_errors")
        assert T1008 not in e.get("pending_estimates", {})     # 槽照常弹出

    def test_switch_off_headline_reference_count_zero(self, monkeypatch):
        """头条 preview_reference_count 在关闭时归 0(行级 detail 已无 reference)。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._l3_entry()
        p = pnl(e, today="20261009", closed="20261008", inflight=None)
        agg = _aggregate_preview_daily_pnl([{**p, "code": CODE}], Decimal("100"))
        assert agg["preview_reference_count"] == 0

    def test_switch_off_l2_session_also_rejected(self, monkeypatch):
        """L2 回补场(fx_known=True)同属保底产物,关闭时一并退出展示。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = entry({"20260911": slot(_l2_rec("20260911", "20260911", 1.15))},
                  act_date="2026-09-10")
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o["est_rate"] is None
        assert o["est_accumulation"]["session_count"] == 0
        assert "汇率取收盘前" not in o["confidence_reason"]

    def test_switch_off_fresh_sessions_unaffected(self, monkeypatch):
        """全 fresh(与旧记录)不受开关影响 —— 开关只管保底产物。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        pending = dict(PRIOR)
        pending[T1008] = slot(*[rec(s, T1008, 1.0) for s in
                                ("20261001", "20261002", "20261005", "20261006",
                                 "20261007", "20261008")], updated_at="2026-10-09 05:02")
        o = valuation(entry(pending), today="20261009", closed="20261008", inflight=None)
        assert o["est_source"] == "拟合·累计(海外)"
        assert o["est_rate"] == pytest.approx(6.1520, abs=1e-4)
        assert o["est_accumulation"]["session_count"] == 6

    def test_switch_off_base_chain_also_constrained(self, monkeypatch):
        """起点链的前序日同样受约束 —— 否则主目标留空而链还在串 L3 场,两处口径分叉。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        # 前序 09-30 是 L3 参考场,目标 10-08 全 fresh
        pending = {T0930: slot(_ref_rec("20260930", T0930, 10.0))}
        pending[T1008] = slot(*[rec(s, T1008, 1.0) for s in
                                ("20261001", "20261002", "20261005", "20261006",
                                 "20261007", "20261008")], updated_at="2026-10-09 05:02")
        o = valuation(entry(pending), today="20261009", closed="20261008", inflight=None)
        # 前序日不可用 → 起点链 unavailable → 金额与估算净值留空(不套最新官净)
        assert o["est_accumulation"]["base_kind"] == "unavailable"
        assert o["est_accumulation"]["amount_available"] is False


class TestFallbackRejectedValueNeverLeaks:
    """R4 P1:开关关闭时,被 `fx_fallback_disabled` 拒收的 L2/L3 值不得经 `partial_rate` 泄露。

    泄露路径:单场分支的 candidate 来自 `_legacy_closed_estimate`(读槽**顶层** rate /
    display 对),它绕过了场次派生的拒收;`partial_rate, rate = rate, None` 把被拒的值
    降级成「已记录部分」送到前端,`accumulation.ts` 会渲染成
    「已记录部分 +x%(仅供参考,不进主估值)」—— 等于开关关了、数还在页面上。
    """

    def _l3_single(self):
        return entry({"20260911": slot(_ref_rec("20260911", "20260911", 1.0))},
                     act_date="2026-09-10")

    def _l2_single(self):
        return entry({"20260911": slot(_l2_rec("20260911", "20260911", 1.15))},
                     act_date="2026-09-10")

    # —— 对照组:开启时照常出主值 ——

    @pytest.mark.parametrize("kind", ["l3", "l2"])
    def test_switch_on_still_shows_main_rate(self, kind):
        e = self._l3_single() if kind == "l3" else self._l2_single()
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o["est_rate"] is not None
        assert o["est_accumulation"]["partial_rate"] is None    # 完整 → 本就无 partial

    # —— 关闭组:主值与明细都不得有值 ——

    @pytest.mark.parametrize("kind", ["l3", "l2"])
    def test_switch_off_valuation_leaks_nothing(self, kind, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._l3_single() if kind == "l3" else self._l2_single()
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        acc = o["est_accumulation"]
        assert o["est_rate"] is None
        assert acc["partial_rate"] is None, "被拒的值不得降级成「已记录部分」"
        assert acc["session_count"] == 0
        # R5 P1 起:拒收在进入场次循环前整体发生,原因落在 completeness_reason /
        # fallback_rejected(消费方唯一该看的字段),不再逐场记 issues。
        assert acc["fallback_rejected"] is True
        assert acc["completeness_reason"] == "fx_fallback_disabled"
        assert acc["estimated_nav"] is None
        assert acc["amount_available"] is False

    @pytest.mark.parametrize("kind", ["l3", "l2"])
    def test_switch_off_daily_pnl_leaks_nothing(self, kind, monkeypatch):
        """当日收益是另一条 purpose,同样不得带出被拒的值。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._l3_single() if kind == "l3" else self._l2_single()
        p = pnl(e, today="20260912", closed="20260911", inflight=None)
        assert p["preview_daily_pnl"] is None
        assert p["preview_accumulation"]["partial_rate"] is None
        assert p["preview_kind"] == "missing"

    def test_switch_off_multi_session_partial_also_blocked(self, monkeypatch):
        """多场分支的三条 partial 兜底(acc.rate / candidate / 唯一一场 raw)一并封口。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        pending = dict(PRIOR)
        pending[T1008] = slot(*[_ref_rec(s, T1008, 1.0) for s in
                                ("20261001", "20261002", "20261005", "20261006",
                                 "20261007", "20261008")], updated_at="2026-10-09 05:02")
        o = valuation(entry(pending), today="20261009", closed="20261008", inflight=None)
        assert o["est_rate"] is None
        assert o["est_accumulation"]["partial_rate"] is None

    def test_non_fallback_incomplete_keeps_partial_rate(self, monkeypatch):
        """反向守门:**其它**不完整原因(缺场)的 partial_rate 语义不变,没被误伤。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        pending = dict(PRIOR)
        # 全 fresh、但只记了 6 场里的 2 场 → partial(缺场),与开关无关
        pending[T1008] = slot(rec("20261001", T1008, 1.0), rec("20261002", T1008, -0.5),
                              updated_at="2026-10-09 05:02")
        o = valuation(entry(pending), today="20261009", closed="20261008", inflight=None)
        acc = o["est_accumulation"]
        assert o["est_rate"] is None                       # 不完整,主值仍留空
        assert acc["partial_rate"] is not None, "缺场场景的「已记录部分」不该被本次改动误伤"
        assert acc["completeness"] == "partial"


class TestFallbackProvenanceNoBypass:
    """R5 P1:两类绕过关闭开关的槽,在 valuation / PnL / 起点链三条路径上都必须全空。

    (a) 无 `sessions` 但槽级带 `fx_mode` / `learning_block=fx_*`(被判 legacy_slot,
        issues 恒空,legacy 单场路径读槽顶层 rate/display 直接出值);
    (b) L2/L3 记录先命中 mapping_mismatch / mode_mismatch,issues 里没有
        fx_fallback_disabled,从 issues 反推的判据失效。
    """

    def _marked_legacy(self):
        """(a) 槽级标记但无 sessions —— 正是 monitor 整槽替换后可能留下的形状。"""
        return entry({"20260911": {"rate": 1.23, "source": "拟合(海外)",
                                   "nav_date": "20260911", "key_shifted": True,
                                   "fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE,
                                   "learning_block": "fx_neutral_reference"}},
                     act_date="2026-09-10")

    def _mismatched(self):
        """(b) L3 记录的 target_nav_date 漂移 → mapping_mismatch 会先命中。"""
        r = _ref_rec("20260911", "20260911", 1.0)
        r["target_nav_date"] = "20260914"
        return entry({"20260911": {"rate": 1.0, "source": "拟合(海外)",
                                   "nav_date": "20260911", "key_shifted": True,
                                   osx.SESSIONS_KEY: {"20260911": r},
                                   osx.SESSIONS_VERSION_KEY: 1}},
                     act_date="2026-09-10")

    @pytest.mark.parametrize("which", ["marked_legacy", "mismatched"])
    def test_valuation_fully_blank_when_disabled(self, which, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._marked_legacy() if which == "marked_legacy" else self._mismatched()
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        if o is None:
            return                     # 完全回落官方 echo 也算「没透出保底值」
        acc = o["est_accumulation"]
        assert o["est_rate"] is None, which
        assert o["est_rate_raw"] is None, which
        assert o["est_nav"] is None, which
        assert acc["partial_rate"] is None, which
        assert acc["estimated_nav"] is None, which
        assert acc["amount_available"] is False, which
        assert acc["fallback_rejected"] is True, which

    @pytest.mark.parametrize("which", ["marked_legacy", "mismatched"])
    def test_daily_pnl_fully_blank_when_disabled(self, which, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._marked_legacy() if which == "marked_legacy" else self._mismatched()
        p = pnl(e, today="20260912", closed="20260911", inflight=None)
        assert p["preview_daily_pnl"] is None, which
        detail = p.get("preview_accumulation")
        if detail is not None:
            assert detail["partial_rate"] is None, which
            assert detail["fallback_rejected"] is True, which

    @pytest.mark.parametrize("which", ["marked_legacy", "mismatched"])
    def test_headline_counts_zero_when_disabled(self, which, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = self._marked_legacy() if which == "marked_legacy" else self._mismatched()
        p = pnl(e, today="20260912", closed="20260911", inflight=None)
        agg = _aggregate_preview_daily_pnl([{**p, "code": CODE}], Decimal("100"))
        assert agg["preview_reference_count"] == 0, which
        assert agg["preview_daily_pnl"] is None, which

    def test_marked_legacy_still_shows_when_enabled(self):
        """对照组:开关开启时槽级标记槽照常出值(本次改动只在关闭时生效)。"""
        o = valuation(self._marked_legacy(), today="20260912", closed="20260911",
                      inflight=None)
        assert o is not None and o["est_rate"] is not None
        assert o["est_accumulation"]["fallback_rejected"] is False

    def test_unmarked_legacy_slot_unaffected_when_disabled(self, monkeypatch):
        """反向守门:没有任何新字段的旧槽在关闭时仍照常出值。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e = entry({"20260911": {"rate": 1.23, "source": "拟合(海外)",
                                "nav_date": "20260911", "key_shifted": True}},
                  act_date="2026-09-10")
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o is not None and o["est_rate"] == pytest.approx(1.23)
        assert o["est_accumulation"]["fallback_rejected"] is False

    def test_base_chain_blocked_by_marked_prior_day(self, monkeypatch):
        """起点链:前序日带保底出身 → 起点不可用,目标金额与估算净值留空。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        pending = {T0930: {"rate": 10.0, "source": "拟合(海外)", "nav_date": T0930,
                           "key_shifted": True,
                           "learning_block": "fx_neutral_reference"}}
        pending[T1008] = slot(*[rec(s, T1008, 1.0) for s in
                                ("20261001", "20261002", "20261005", "20261006",
                                 "20261007", "20261008")], updated_at="2026-10-09 05:02")
        o = valuation(entry(pending), today="20261009", closed="20261008", inflight=None)
        acc = o["est_accumulation"]
        assert acc["base_kind"] == "unavailable"
        assert acc["amount_available"] is False
        assert acc["estimated_nav"] is None


class TestProvenanceBeatsEarlyReturnsDisplay:
    """R6 P1:三类此前绕过关闭开关的形态,在 valuation / PnL / 头条 / 起点链上都必须全空。

    ① 日历未覆盖(2028 目标)+ 槽级标记;
    ② 当前策略已是代理锚(session_aware=False)+ 历史 L3 槽;
    ③ 无效(缺必填字段)的 fallback 场次记录 —— 会被 `_valid_record` 滤掉,
       但出身仍在。
    """

    MARK = {"fx_mode": osx.FX_MODE_NEUTRAL_REFERENCE,
            "learning_block": "fx_neutral_reference"}

    def _calendar_uncovered(self):
        return entry({"20281003": {"rate": 1.23, "source": "拟合(海外)",
                                   "nav_date": "20281003", "key_shifted": True,
                                   **self.MARK}}, act_date="2028-10-02")

    def _proxy_anchor(self):
        """基金改锚到 CN 上市 ETF 代理锚后,槽里仍是历史 L3 出身。"""
        return entry({"20260911": {"rate": 1.23, "source": "拟合(海外)",
                                   "nav_date": "20260911", "key_shifted": True,
                                   **self.MARK}},
                     act_date="2026-09-10", anchor="sh513100")

    def _invalid_record(self):
        bad = _ref_rec("20260911", "20260911", 1.0)
        bad.pop("updated_at", None)          # 缺必填字段 → _valid_record 滤掉
        return entry({"20260911": {"rate": 1.23, "source": "拟合(海外)",
                                   "nav_date": "20260911", "key_shifted": True,
                                   osx.SESSIONS_KEY: {"20260911": bad},
                                   osx.SESSIONS_VERSION_KEY: 1}},
                     act_date="2026-09-10")

    def _case(self, which):
        return {"calendar": (self._calendar_uncovered(), "20281004", "20281003"),
                "proxy": (self._proxy_anchor(), "20260912", "20260911"),
                "invalid": (self._invalid_record(), "20260912", "20260911")}[which]

    @pytest.mark.parametrize("which", ["calendar", "proxy", "invalid"])
    def test_valuation_blank_when_disabled(self, which, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e, today, closed = self._case(which)
        o = valuation(e, today=today, closed=closed, inflight=None)
        if o is None:
            return                          # 回落官方 echo 也算没透出保底值
        assert o["est_rate"] is None, which
        assert o["est_rate_raw"] is None, which
        assert o["est_nav"] is None, which
        acc = o["est_accumulation"]
        if acc is not None:                 # 代理锚可能不带 accumulation 明细
            assert acc["partial_rate"] is None, which
            assert acc["estimated_nav"] is None, which
            assert acc["amount_available"] is False, which
            assert acc["fallback_rejected"] is True, which

    @pytest.mark.parametrize("which", ["calendar", "proxy", "invalid"])
    def test_daily_pnl_blank_when_disabled(self, which, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e, today, closed = self._case(which)
        p = pnl(e, today=today, closed=closed, inflight=None)
        assert p["preview_daily_pnl"] is None, which
        detail = p.get("preview_accumulation")
        if detail is not None:
            assert detail["partial_rate"] is None, which

    @pytest.mark.parametrize("which", ["calendar", "proxy", "invalid"])
    def test_headline_counts_zero_when_disabled(self, which, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e, today, closed = self._case(which)
        p = pnl(e, today=today, closed=closed, inflight=None)
        agg = _aggregate_preview_daily_pnl([{**p, "code": CODE}], Decimal("100"))
        assert agg["preview_reference_count"] == 0, which
        assert agg["preview_daily_pnl"] is None, which

    @pytest.mark.parametrize("which", ["calendar", "proxy", "invalid"])
    def test_still_shows_when_enabled(self, which):
        """对照组:开关开启时三类形态照常按各自既有规则处理(本次只改关闭时)。"""
        e, today, closed = self._case(which)
        o = valuation(e, today=today, closed=closed, inflight=None)
        if o is not None and o["est_accumulation"] is not None:
            assert o["est_accumulation"]["fallback_rejected"] is False, which

    def test_rejection_reason_is_dedicated_wording(self, monkeypatch):
        """拒收文案独立,不借用「缺 N 场」(拒收发生在数场次之前)。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        e, today, closed = self._case("invalid")
        o = valuation(e, today=today, closed=closed, inflight=None)
        assert o is not None
        assert o["confidence_reason"] == "2026-09-11 保底估值已关闭,该日不展示"
        assert "缺少" not in o["confidence_reason"]

    def test_base_chain_blocked_by_invalid_fallback_prior_day(self, monkeypatch):
        """起点链:前序日是「无效 fallback 记录」槽 → 起点不可用。"""
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        bad = _ref_rec("20260930", T0930, 10.0)
        bad.pop("updated_at", None)
        pending = {T0930: {"rate": 10.0, "source": "拟合(海外)", "nav_date": T0930,
                           "key_shifted": True,
                           osx.SESSIONS_KEY: {"20260930": bad},
                           osx.SESSIONS_VERSION_KEY: 1}}
        pending[T1008] = slot(*[rec(s, T1008, 1.0) for s in
                                ("20261001", "20261002", "20261005", "20261006",
                                 "20261007", "20261008")], updated_at="2026-10-09 05:02")
        o = valuation(entry(pending), today="20261009", closed="20261008", inflight=None)
        acc = o["est_accumulation"]
        assert acc["base_kind"] == "unavailable"
        assert acc["amount_available"] is False
        assert acc["estimated_nav"] is None


class TestIllegalFxModeEndToEnd:
    """R7 P2 端到端:显式非法 fx_mode 的脏记录,关闭时展示链必须全空。

    修前实测:`fx_mode="bogus"` + `fx_known=True` 被当 fresh 完整展示
    (est_rate=1.23 / est_nav=1.0123)。
    """

    def _entry(self, bad_mode):
        r = rec("20260911", "20260911", 1.23)
        r.update({"fx_known": True, "fx_mode": bad_mode, "anchor": "usIXIC"})
        return entry({"20260911": {"rate": 1.23, "source": "拟合(海外)",
                                   "nav_date": "20260911", "key_shifted": True,
                                   osx.SESSIONS_KEY: {"20260911": r},
                                   osx.SESSIONS_VERSION_KEY: 1}},
                     act_date="2026-09-10")

    @pytest.mark.parametrize("bad_mode", ["bogus", None, ""])
    def test_valuation_blank_when_disabled(self, bad_mode, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        o = valuation(self._entry(bad_mode), today="20260912", closed="20260911",
                      inflight=None)
        assert o is not None
        assert o["est_rate"] is None, repr(bad_mode)
        assert o["est_rate_raw"] is None, repr(bad_mode)
        assert o["est_nav"] is None, repr(bad_mode)
        acc = o["est_accumulation"]
        assert acc["partial_rate"] is None, repr(bad_mode)
        assert acc["estimated_nav"] is None, repr(bad_mode)
        assert acc["amount_available"] is False, repr(bad_mode)
        assert acc["fallback_rejected"] is True, repr(bad_mode)

    @pytest.mark.parametrize("bad_mode", ["bogus", None, ""])
    def test_daily_pnl_blank_when_disabled(self, bad_mode, monkeypatch):
        monkeypatch.setenv("FC_FX_FALLBACK", "0")
        p = pnl(self._entry(bad_mode), today="20260912", closed="20260911", inflight=None)
        assert p["preview_daily_pnl"] is None, repr(bad_mode)
        assert p["preview_accumulation"]["partial_rate"] is None, repr(bad_mode)
        agg = _aggregate_preview_daily_pnl([{**p, "code": CODE}], Decimal("100"))
        assert agg["preview_reference_count"] == 0, repr(bad_mode)
        assert agg["preview_daily_pnl"] is None, repr(bad_mode)

    def test_explicit_fresh_still_shows_when_disabled(self):
        """反向守门:显式 fresh 是正常 L1 记录,关闭时照常出值。"""
        import os
        os.environ["FC_FX_FALLBACK"] = "0"
        try:
            o = valuation(self._entry(osx.FX_MODE_FRESH), today="20260912",
                          closed="20260911", inflight=None)
            assert o["est_rate"] == pytest.approx(1.23)
            assert o["est_accumulation"]["fallback_rejected"] is False
        finally:
            os.environ.pop("FC_FX_FALLBACK", None)

    @pytest.mark.parametrize("field,bad", [
        ("fx_mode", "bogus"), ("fx_mode", None), ("fx_mode", []),
        ("fx_mode", {"x": 1}), ("fx_known", "false"), ("fx_known", None),
        ("fx_known", 0), ("fx_known", {"x": 1}),
    ])
    def test_enabled_malformed_fx_is_reference(self, field, bad):
        """估值列与今日预估均按参考态展示损坏的显式 FX 元数据。"""
        e = self._entry(osx.FX_MODE_FRESH)
        r = e["pending_estimates"]["20260911"][osx.SESSIONS_KEY]["20260911"]
        r.update({"raw_rate": 1.23, "index_rate": 1.0, "fx_pp": 0.23})
        r[field] = bad
        o = valuation(e, today="20260912", closed="20260911", inflight=None)
        assert o["est_rate"] == pytest.approx(1.0)
        assert o["est_source"] == "拟合·参考(海外)"
        assert o["confidence"] == "low"
        assert o["est_accumulation"]["reference"] is True
        p = pnl(e, today="20260912", closed="20260911", inflight=None)
        assert p["preview_accumulation"]["reference"] is True
        assert p["preview_daily_pnl"] == Decimal("1.0")


def test_legacy_post_close_fx_does_not_leak_into_value_or_base_chain():
    from core.valuation.fx_quality import us_session_close

    day = "20260911"
    record = dict(rec(day, day, 1.2), anchor="usIXIC", fx_pair="USDCNH", fx_pp=.2)
    e = entry({day: slot(record)}, act_date="2026-09-10")
    close = us_session_close(day).timestamp()
    e["session_fx_quotes"] = {"usIXIC": {
        "session_date": day, "anchor_change_pct": 1.0, "captured_at": close + 60,
        "quote": {"ts": close + 1, "change_pct": .2},
    }}
    view = valuation(e, today="20260912", closed=day, inflight=None)
    assert view["est_rate"] is None and view["est_accumulation"]["partial_rate"] is None
    assert not osx.derive_base_chain(e, target="20260914", mode="us_same_day",
                                     act_ymd="20260910", act_nav="1").available
    e["session_fx_quotes"]["usIXIC"]["quote"]["ts"] = close
    assert valuation(e, today="20260912", closed=day, inflight=None)["est_rate"] == 1.2

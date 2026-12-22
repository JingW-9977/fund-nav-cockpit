"""资金流调整后的组合官方 TWR / 收益金额回归。"""

from datetime import date
from decimal import Decimal

import pytest

from core.data import DataFetcher
from core.portfolio_returns import (
    PRECISION_EXACT,
    PRECISION_INFERRED,
    PRECISION_UNAVAILABLE,
    QUALITY_NO_EXPOSURE,
    QUALITY_OFFICIAL,
    QUALITY_PARTIAL,
    QUALITY_UNAVAILABLE,
    SCOPE_A_SHARE,
    SCOPE_ALL,
    SCOPE_OVERSEAS,
    build_portfolio_return_series,
    build_share_timeline,
    nav_series_from_total_return_rows,
)


D = Decimal
DAY_1 = date(2026, 8, 25)
DAY_2 = date(2026, 8, 26)
DAY_3 = date(2026, 8, 27)
DAY_4 = date(2026, 8, 28)
DAY_5 = date(2026, 8, 29)


def _nav(*rows):
    records = [
        {
            "FSRQ": day.isoformat(),
            "DWJZ": str(nav),
            **extra,
        }
        for day, nav, extra in rows
    ]
    return nav_series_from_total_return_rows(
        DataFetcher._build_total_return_series(records)
    )


def _fund(code, shares, history=(), *, created=DAY_1, **extra):
    return {
        "code": code,
        "name": code,
        "shares": D(str(shares)),
        "created": created.isoformat(),
        "history": list(history),
        **extra,
    }


def _buy(day, shares):
    return {"type": "buy", "date": day.isoformat(), "shares": D(str(shares))}


def _sell(day, shares):
    return {"type": "sell", "date": day.isoformat(), "shares": D(str(shares))}


def _build(
    funds,
    nav_by_code,
    *,
    scope_by_code=None,
    requested_scope=SCOPE_ALL,
    calendar_days=None,
    fallback_nav_by_code=None,
):
    return build_portfolio_return_series(
        funds,
        nav_by_code,
        scope_by_code or {fund["code"]: SCOPE_A_SHARE for fund in funds},
        requested_scope=requested_scope,
        requested_start=DAY_1,
        end_day=DAY_5,
        calendar_days=calendar_days,
        fallback_nav_by_code=fallback_nav_by_code,
    )


def _point(result, day):
    return next(point for point in result["points"] if point["date"] == day.isoformat())


def test_flat_nav_purchase_does_not_create_return():
    fund = _fund("A", 100, [_buy(DAY_2, 100)])
    result = _build([fund], {"A": _nav((DAY_1, 1, {}), (DAY_2, 1, {}), (DAY_3, 1, {}))})

    purchase_day = _point(result, DAY_2)
    assert purchase_day["quality"] == QUALITY_NO_EXPOSURE
    assert purchase_day["daily_return"] == D("0")
    assert purchase_day["daily_pnl"] == D("0")
    assert purchase_day["cumulative_return"] == D("0")
    assert purchase_day["events"] == ["buy"]
    assert _point(result, DAY_3)["actual_exposure"] == D("100")


def test_flat_nav_redemption_does_not_create_return_and_d_day_still_earns():
    fund = _fund("A", 60, [_buy(DAY_1, 100), _sell(DAY_2, 40)])
    result = _build([fund], {"A": _nav((DAY_1, 1, {}), (DAY_2, 1, {}), (DAY_3, 1, {}))})

    redemption_day = _point(result, DAY_2)
    assert redemption_day["actual_exposure"] == D("100")
    assert redemption_day["daily_return"] == D("0")
    assert redemption_day["daily_pnl"] == D("0")
    assert redemption_day["events"] == ["sell"]
    assert _point(result, DAY_3)["actual_exposure"] == D("60")
    assert redemption_day["closing_exposure"] == D("60")


def test_single_fund_without_cash_flow_matches_adjusted_nav_return():
    fund = _fund("A", 100)
    result = _build(
        [fund],
        {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}), (DAY_3, D("1.21"), {}))},
    )

    assert _point(result, DAY_2)["daily_return"] == D("10.0")
    assert _point(result, DAY_2)["daily_pnl"] == D("10.00")
    assert _point(result, DAY_2)["closing_exposure"] == D("110.0")
    assert _point(result, DAY_3)["daily_return"] == D("10.0")
    assert result["summary"]["period_return"] == D("21.00")
    assert result["summary"]["period_pnl"] == D("21.00")
    assert result["summary"]["precision"] == PRECISION_INFERRED


def test_daily_pnl_shadows_existing_earnings_calendar_truth_on_same_dates():
    """同基金、同日期、同流水下，收益走势的日收益金额须与收益日历(月度收益)逐日对平。"""

    from core.monthly_earnings import DAY_COMPLETE, EarningsFund, build_monthly_earnings

    history = [
        _buy(DAY_1, 100),
        _buy(DAY_3, 50),
        _sell(DAY_4, 20),
    ]
    fund = _fund("A", 130, history)
    values = [D("1.00"), D("1.10"), D("1.20"), D("1.30"), D("1.25")]
    days = [DAY_1, DAY_2, DAY_3, DAY_4, DAY_5]
    nav = _nav(*((day, value, {}) for day, value in zip(days, values, strict=True)))
    result = _build([fund], {"A": nav})
    timeline = build_share_timeline(fund, nav)
    assert timeline.precision == PRECISION_EXACT
    calendar = build_monthly_earnings(
        [EarningsFund("A", timeline, nav)], end_day=DAY_5,
    )
    calendar_by_day = {day["date"]: day for day in calendar["days"]}

    for day in days[1:]:
        assert calendar_by_day[day]["status"] == DAY_COMPLETE
        assert _point(result, day)["daily_pnl"] == pytest.approx(
            calendar_by_day[day]["pnl"],
            abs=D("0.000001"),
        )


def test_multi_fund_daily_return_is_weighted_by_actual_exposure():
    funds = [
        _fund("A", 100, [_buy(DAY_1, 100)]),
        _fund("B", 200, [_buy(DAY_1, 200)]),
    ]
    result = _build(
        funds,
        {
            "A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
            "B": _nav((DAY_1, 2, {}), (DAY_2, D("1.90"), {})),
        },
    )

    point = _point(result, DAY_2)
    assert point["actual_exposure"] == D("500")
    assert point["covered_exposure"] == D("500")
    assert point["daily_pnl"] == D("-10.00")
    assert point["daily_return"] == D("-2.00")


def test_clear_and_reenter_keeps_curve_flat_while_no_exposure():
    history = [
        _buy(DAY_1, 100),
        _sell(DAY_2, 100),
        _buy(DAY_4, 50),
    ]
    fund = _fund("A", 50, history)
    result = _build(
        [fund],
        {"A": _nav(
            (DAY_1, 1, {}),
            (DAY_2, D("1.10"), {}),
            (DAY_3, D("1.20"), {}),
            (DAY_4, D("1.20"), {}),
            (DAY_5, D("1.32"), {}),
        )},
    )

    assert _point(result, DAY_2)["daily_pnl"] == D("10.0")
    assert _point(result, DAY_2)["closing_exposure"] == D("0")
    for day in (DAY_3, DAY_4):
        point = _point(result, day)
        assert point["quality"] == QUALITY_NO_EXPOSURE
        assert point["cumulative_return"] == D("10.0")
        assert point["cumulative_pnl"] == D("10.0")
    assert _point(result, DAY_5)["cumulative_return"] == D("21.00")
    assert _point(result, DAY_5)["cumulative_pnl"] == D("16.00")


def test_cash_dividend_counts_as_return_without_changing_shares():
    fund = _fund("A", 100, [_buy(DAY_1, 100)])
    nav = _nav(
        (DAY_1, 1, {}),
        (DAY_2, D("0.90"), {"FHFCZ": "0.20", "FHFCBZ": "0"}),
        (DAY_3, D("0.99"), {}),
    )
    timeline = build_share_timeline(fund, nav)
    result = _build([fund], {"A": nav})

    assert timeline.precision == PRECISION_EXACT
    assert timeline.shares_at(DAY_2) == D("100")
    dividend_day = _point(result, DAY_2)
    assert dividend_day["daily_return"] == D("10.00")
    assert dividend_day["daily_pnl"] == D("10.00")
    assert dividend_day["events"] == ["cash_dividend"]


def test_corporate_action_marker_requires_interval_exposure():
    fund = _fund("A", 100, [_buy(DAY_2, 100)])
    nav = _nav(
        (DAY_1, 1, {}),
        (DAY_2, D("0.90"), {"FHFCZ": "0.10", "FHFCBZ": "0"}),
        (DAY_3, D("0.99"), {}),
    )

    result = _build([fund], {"A": nav})

    assert _point(result, DAY_2)["events"] == ["buy"]


def test_dividend_reinvestment_updates_future_shares_and_is_marked_inferred():
    reinvested_shares = D("100") * (D("1") + D("0.10") / D("0.90"))
    fund = _fund("A", reinvested_shares, [_buy(DAY_1, 100)])
    nav = _nav(
        (DAY_1, 1, {}),
        (DAY_2, D("0.90"), {"FHFCZ": "0.10", "FHFCBZ": "0"}),
        (DAY_3, D("0.99"), {}),
    )
    timeline = build_share_timeline(fund, nav)
    result = _build([fund], {"A": nav})

    assert timeline.precision == PRECISION_INFERRED
    assert timeline.reason == "dividend_reinvestment_inferred"
    assert timeline.shares_at(DAY_1) == D("100")
    assert timeline.shares_at(DAY_2) == reinvested_shares
    assert _point(result, DAY_2)["daily_pnl"] == D("0.00")
    assert _point(result, DAY_3)["daily_pnl"] == pytest.approx(D("10.00"), abs=D("1e-24"))


def test_share_conversion_updates_future_shares_without_fake_return():
    fund = _fund("A", 150, [_buy(DAY_1, 100)])
    nav = _nav(
        (DAY_1, D("1.50"), {}),
        (
            DAY_2,
            D("1.00"),
            {"FHFCZ": "1.50", "FHFCBZ": "106", "JZZZL": "0"},
        ),
        (DAY_3, D("1.10"), {}),
    )
    timeline = build_share_timeline(fund, nav)
    result = _build([fund], {"A": nav})

    assert timeline.precision == PRECISION_EXACT
    assert timeline.shares_at(DAY_1) == D("100")
    assert timeline.shares_at(DAY_2) == D("150.00")
    conversion_day = _point(result, DAY_2)
    assert conversion_day["daily_return"] == D("0.00")
    assert conversion_day["daily_pnl"] == D("0.00")
    assert conversion_day["events"] == ["share_conversion"]
    assert _point(result, DAY_3)["daily_pnl"] == D("15.00")


def test_malformed_share_conversion_invalidates_official_nav_series():
    rows = [
        {
            "date": DAY_1.isoformat(),
            "_nav_decimal": D("1.50"),
            "wealth": D("1.50"),
            "_event": None,
        },
        {
            "date": DAY_2.isoformat(),
            "_nav_decimal": D("1.00"),
            "wealth": D("1.50"),
            "_event": "share_conversion",
            "_share_multiplier": None,
        },
    ]

    assert nav_series_from_total_return_rows(rows).points == ()


def test_pending_purchase_does_not_enter_exposure_early():
    held = _fund("A", 100, [_buy(DAY_1, 100)])
    pending = _fund(
        "B",
        0,
        [],
        pending_buys=[{"buy_date": DAY_1.isoformat(), "buy_amount": D("100000")}],
    )
    result = _build(
        [held, pending],
        {
            "A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
            "B": _nav((DAY_1, 1, {}), (DAY_2, 2, {})),
        },
    )

    point = _point(result, DAY_2)
    assert point["actual_exposure"] == D("100")
    assert point["covered_exposure"] == D("100")
    assert point["daily_pnl"] == D("10.0")


def test_pending_redemption_is_included_in_reverse_share_timeline():
    fund = _fund(
        "A",
        60,
        [_buy(DAY_1, 100)],
        pending_sells=[{"sell_date": DAY_2.isoformat(), "sell_shares": D("40")}],
    )
    result = _build(
        [fund],
        {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}), (DAY_3, D("1.10"), {}))},
    )

    assert _point(result, DAY_2)["actual_exposure"] == D("100")
    assert _point(result, DAY_2)["daily_pnl"] == D("10.0")
    assert _point(result, DAY_2)["closing_exposure"] == D("66.0")
    assert _point(result, DAY_3)["actual_exposure"] == D("66.0")


@pytest.mark.parametrize(
    ("covered_weight", "expected_quality", "has_value"),
    [
        (D("95"), QUALITY_OFFICIAL, True),
        (D("80"), QUALITY_PARTIAL, True),
        (D("79"), QUALITY_UNAVAILABLE, False),
    ],
)
def test_coverage_threshold_boundaries(covered_weight, expected_quality, has_value):
    missing_weight = D("100") - covered_weight
    funds = [
        _fund("A", covered_weight, [_buy(DAY_1, covered_weight)]),
        _fund("B", missing_weight, [_buy(DAY_1, missing_weight)]),
    ]
    result = _build(
        funds,
        {
            "A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
            "B": _nav((DAY_1, 1, {})),
        },
    )

    point = _point(result, DAY_2)
    assert point["coverage_pct"] == covered_weight
    assert point["quality"] == expected_quality
    assert (point["daily_return"] is not None) is has_value


def test_delayed_qdii_tail_is_not_silently_counted_as_zero_return():
    funds = [
        _fund("CN", 70, [_buy(DAY_1, 70)]),
        _fund("QDII", 30, [_buy(DAY_1, 30)]),
    ]
    result = _build(
        funds,
        {
            "CN": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
            "QDII": _nav((DAY_1, 1, {})),
        },
        scope_by_code={"CN": SCOPE_A_SHARE, "QDII": SCOPE_OVERSEAS},
    )

    point = _point(result, DAY_2)
    assert point["coverage_pct"] == D("70.0")
    assert point["quality"] == QUALITY_UNAVAILABLE
    assert point["daily_return"] is None
    assert point["cumulative_return"] is None


def test_market_bucket_pnl_reconciles_on_shared_calendar():
    funds = [
        _fund("CN", 100, [_buy(DAY_1, 100)]),
        _fund("QDII", 50, [_buy(DAY_1, 50)]),
    ]
    nav_by_code = {
        "CN": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}), (DAY_3, D("1.10"), {})),
        "QDII": _nav((DAY_1, 2, {}), (DAY_3, D("2.20"), {})),
    }
    scopes = {"CN": SCOPE_A_SHARE, "QDII": SCOPE_OVERSEAS}
    combined = _build(funds, nav_by_code, scope_by_code=scopes)
    calendar = [date.fromisoformat(point["date"]) for point in combined["points"]]
    domestic = _build(
        funds,
        nav_by_code,
        scope_by_code=scopes,
        requested_scope=SCOPE_A_SHARE,
        calendar_days=calendar,
    )
    overseas = _build(
        funds,
        nav_by_code,
        scope_by_code=scopes,
        requested_scope=SCOPE_OVERSEAS,
        calendar_days=calendar,
    )

    # DAY_2 的海外 NAV 缺失，组合覆盖不足与海外桶都必须留空，不能把缺失当 0。
    assert _point(combined, DAY_2)["daily_pnl"] is None
    assert _point(overseas, DAY_2)["daily_pnl"] is None
    # DAY_3 海外 NAV 补齐后，金额按统一日期恢复严格可加。
    assert _point(combined, DAY_3)["daily_pnl"] == (
        _point(domestic, DAY_3)["daily_pnl"] + _point(overseas, DAY_3)["daily_pnl"]
    )


def test_interior_missing_nav_is_not_zero_and_cumulative_recovers_when_disclosed():
    funds = [
        _fund("A", 80, [_buy(DAY_1, 80)]),
        _fund("B", 20, [_buy(DAY_1, 20)]),
    ]
    result = _build(
        funds,
        {
            "A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}), (DAY_3, D("1.10"), {})),
            # last_day 在 DAY_3，DAY_2 是内部缺口；不能因“未来还有点”就在 DAY_2 carry 0。
            "B": _nav((DAY_1, 1, {}), (DAY_3, D("1.10"), {})),
        },
    )

    partial = _point(result, DAY_2)
    assert partial["quality"] == QUALITY_PARTIAL
    assert partial["coverage_pct"] == D("80.0")
    assert partial["daily_pnl"] == D("8.0")
    assert partial["daily_return"] == D("8.00")
    assert partial["actual_exposure"] == D("100")
    assert partial["covered_exposure"] == D("80")
    recovered = _point(result, DAY_3)
    assert recovered["quality"] == QUALITY_OFFICIAL
    assert recovered["cumulative_pnl"] == D("10.00")
    assert recovered["cumulative_return"] == pytest.approx(D("10.00"), abs=D("1e-24"))


def test_partial_point_retains_each_codes_last_day_already_in_cumulative_chain():
    funds = [
        _fund("A", 80, [_buy(DAY_1, 80)]),
        _fund("B", 20, [_buy(DAY_1, 20)]),
    ]
    result = _build(
        funds,
        {
            "A": _nav((DAY_1, 1, {}), (DAY_2, 1, {}), (DAY_3, D("1.10"), {})),
            "B": _nav((DAY_1, 1, {}), (DAY_2, 1, {})),
        },
    )

    assert _point(result, DAY_3)["quality"] == QUALITY_PARTIAL
    assert result["preview_covered_through_by_code"] == {
        "A": DAY_3.isoformat(),
        "B": DAY_2.isoformat(),
    }


def test_historical_non_nav_day_cash_flow_moves_to_next_official_day():
    fund = _fund("A", 100, [_buy(DAY_2, 100)])
    result = _build(
        [fund],
        {"A": _nav(
            (DAY_1, 1, {}),
            (DAY_3, D("1.10"), {}),
            (DAY_4, D("1.21"), {}),
        )},
    )

    timeline = build_share_timeline(fund, _nav(
        (DAY_1, 1, {}),
        (DAY_3, D("1.10"), {}),
        (DAY_4, D("1.21"), {}),
    ))
    assert timeline.precision == PRECISION_INFERRED
    assert timeline.reason == "cash_flow_date_adjusted"
    assert timeline.events == ((DAY_3, "buy"),)
    assert _point(result, DAY_3)["quality"] == QUALITY_NO_EXPOSURE
    assert _point(result, DAY_3)["daily_return"] == D("0")
    assert _point(result, DAY_4)["daily_return"] == D("10.0")
    assert result["summary"]["precision"] == PRECISION_INFERRED


def test_recent_cash_flow_without_next_official_nav_stays_fail_closed():
    fund = _fund("A", 100, [_buy(DAY_4, 100)])
    result = _build(
        [fund],
        {"A": _nav((DAY_1, 1, {}), (DAY_3, D("1.10"), {}))},
    )

    point = _point(result, DAY_4)
    assert point["quality"] == QUALITY_UNAVAILABLE
    assert point["daily_return"] is None
    assert result["summary"]["precision"] == PRECISION_UNAVAILABLE
    assert result["degraded_reasons"] == {"A": "cash_flow_nav_missing"}


def test_small_nav_unavailable_fund_uses_fallback_exposure_for_coverage():
    funds = [_fund("A", 99), _fund("B", 1)]
    result = _build(
        funds,
        {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))},
        fallback_nav_by_code={"B": D("1")},
    )

    point = _point(result, DAY_2)
    assert point["quality"] == QUALITY_OFFICIAL
    assert point["coverage_pct"] == D("99.00")
    assert point["actual_exposure"] == D("100")
    assert point["covered_exposure"] == D("99")
    assert point["daily_pnl"] == D("9.90")
    assert point["daily_return"] == D("9.900")
    assert result["summary"]["precision"] == PRECISION_INFERRED
    assert result["degraded_reasons"]["B"] == "nav_history_unavailable_fallback_exposure"


def test_nav_unavailable_fund_with_window_cash_flow_still_uses_fallback_coverage():
    funds = [
        _fund("A", 99, [_buy(DAY_1, 99)]),
        _fund("B", 1, [_buy(DAY_1, 1)]),
    ]
    result = _build(
        funds,
        {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))},
        fallback_nav_by_code={"B": D("1")},
    )

    point = _point(result, DAY_2)
    assert point["quality"] == QUALITY_OFFICIAL
    assert point["coverage_pct"] == D("99.00")
    assert point["actual_exposure"] == D("100")
    assert point["covered_exposure"] == D("99")
    assert point["daily_pnl"] == D("9.90")
    assert result["degraded_reasons"]["B"] == (
        "nav_history_unavailable_fallback_exposure"
    )


def test_large_nav_unavailable_fund_obeys_low_coverage_blank_rule():
    funds = [_fund("A", 75), _fund("B", 25)]
    result = _build(
        funds,
        {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))},
        fallback_nav_by_code={"B": D("1")},
    )

    point = _point(result, DAY_2)
    assert point["coverage_pct"] == D("75.00")
    assert point["quality"] == QUALITY_UNAVAILABLE
    assert point["daily_pnl"] is None
    assert point["cumulative_pnl"] is None


def test_only_nav_unavailable_fund_without_fallback_reports_unavailable_precision():
    result = _build([_fund("A", 100)], {})

    assert result["points"] == []
    assert result["summary"]["precision"] == PRECISION_UNAVAILABLE
    assert result["degraded_reasons"] == {"A": "nav_history_unavailable"}


@pytest.mark.parametrize("fallback", [None, {"B": D("1")}])
def test_unreadable_flow_reason_is_not_replaced_by_missing_nav(fallback):
    """流水读不出又缺历史官净:整条曲线算不出来的真正原因是流水，不能只说净值没取到。"""
    broken = {**_fund("B", 100), "history": [{"type": "buy", "date": "bad", "shares": D("100")}]}
    result = _build([_fund("A", 100), broken], {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))},
                    fallback_nav_by_code=fallback)
    assert result["degraded_reasons"]["B"] == "history_entry_invalid"
    assert result["summary"]["precision"] == PRECISION_UNAVAILABLE


def test_closing_exposure_does_not_backfill_before_a_normal_nav_series_starts():
    result = _build(
        [_fund("A", 100)],
        {"A": _nav((DAY_2, 1, {}), (DAY_3, D("1.10"), {}))},
        calendar_days=[DAY_1, DAY_2, DAY_3],
        fallback_nav_by_code={"A": D("1.10")},
    )

    assert _point(result, DAY_1)["closing_exposure"] is None


def test_positive_sub_cent_share_seed_is_not_erased_as_rounding_dust():
    timeline = build_share_timeline(_fund("A", D("0.001")))

    assert timeline.current_shares == D("0.001")
    assert timeline.steps == ((DAY_1, D("0.001")),)
    assert timeline.precision == PRECISION_INFERRED


def test_empty_market_scope_does_not_fabricate_zero_return_line():
    fund = _fund("A", 100, [_buy(DAY_1, 100)])
    nav_by_code = {
        "A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {})),
    }
    combined = _build(
        [fund],
        nav_by_code,
        scope_by_code={"A": SCOPE_A_SHARE},
    )
    calendar = [date.fromisoformat(point["date"]) for point in combined["points"]]

    overseas = _build(
        [fund],
        nav_by_code,
        scope_by_code={"A": SCOPE_A_SHARE},
        requested_scope=SCOPE_OVERSEAS,
        calendar_days=calendar,
    )

    assert overseas["points"] == []
    assert overseas["official_as_of"] is None
    assert overseas["summary"]["period_return"] is None
    assert overseas["summary"]["period_pnl"] is None


def test_incomplete_transaction_timeline_is_explicitly_unavailable():
    fund = _fund("A", 100)
    fund["history"] = None
    result = _build([fund], {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))})

    assert result["summary"]["precision"] == PRECISION_UNAVAILABLE
    assert result["degraded_codes"] == ["A"]
    assert result["degraded_reasons"] == {"A": "history_container_invalid"}
    point = _point(result, DAY_2)
    assert point["quality"] == QUALITY_UNAVAILABLE
    assert point["daily_return"] is None


def test_cleared_fund_with_invalid_history_is_not_silently_dropped():
    fund = _fund("A", 0)
    fund["history"] = None
    result = _build([fund], {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.10"), {}))})

    assert result["summary"]["precision"] == PRECISION_UNAVAILABLE
    assert result["degraded_codes"] == ["A"]
    assert _point(result, DAY_2)["quality"] == QUALITY_UNAVAILABLE


@pytest.mark.parametrize("shares", [1, 5, 10, 50, 500])
@pytest.mark.parametrize("scope", [SCOPE_ALL, SCOPE_OVERSEAS])
def test_missing_mutual_history_is_explicit_in_coverage(shares, scope):
    funds = [_fund("A", 100)]
    code = "968998"
    scopes = {"A": SCOPE_OVERSEAS, code: SCOPE_OVERSEAS}
    nav = {"A": _nav((DAY_1, 1, {}), (DAY_2, D("1.01"), {}), (DAY_3, D("1.02"), {}))}
    expected = _build(funds, nav, scope_by_code=scopes, requested_scope=scope)
    assert _point(expected, DAY_2)["coverage_pct"] == D("100")
    for fallback in ({}, {code: D("1")}):
        result = _build([*funds, _fund(code, shares)], nav, scope_by_code=scopes, requested_scope=scope,
                        fallback_nav_by_code=fallback)
        assert code in result["degraded_codes"]
        row = _point(result, DAY_2)
        if fallback:
            assert row["actual_exposure"] == D(100 + shares)
            assert row["coverage_pct"] < D("100")
        else:
            assert row["quality"] == QUALITY_UNAVAILABLE
            assert row["daily_pnl"] is None

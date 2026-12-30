from core.valuation import holding_basket as hb
from tests.valuation_fixtures import session_timestamp


def _usd(pct, day="20260626"):
    ts = session_timestamp(day)
    return {"USDCNH": {"change_pct": pct, "ts": ts}, "_fx_now": ts}


def test_markz_nav_contribution_formula_with_multiplicative_fx():
    stocks = [
        {"code": "600519", "name": "A", "position_pct": 10.0, "market": "CN", "change_pct": 2.0, "quote_date": "20260626"},
        {"code": "00700", "name": "HK", "position_pct": 8.0, "market": "HK", "change_pct": 1.0, "quote_date": "20260626", "currency": "HKD"},
    ]
    out = hb.build_holding_top10_candidate(stocks, fx_rates={"HKDCNH": {"change_pct": 0.5}})
    # CN contribution: 10*2/100 = 0.2pp.
    # HK RMB return: (1.01*1.005-1)*100 = 1.505pp; contribution = 8*1.505/100 = 0.1204pp.
    assert out["formula_version"] == "holding_top10_jzbl_nav_v2"
    assert out["rate"] == 0.3204
    assert out["eligible"] is True
    assert out["quote_coverage_ratio"] == 1.0
    assert out["nav_covered_pct"] == 18.0
    assert out["basket_nav_date"] == "20260626"
    assert out["sleeves"]["HK"]["contribution_pp"] == 0.1204


def test_explicit_next_mode_shifts_us_quote_date_to_next_china_workday():
    from core.valuation import nav_alignment

    stocks = [
        {"code": "NVDA", "position_pct": 12.0, "market": "US", "change_pct": 3.0, "quote_date": "20260626", "currency": "USD"},
    ]
    out = hb.build_holding_top10_candidate(
        stocks, fx_rates=_usd(-0.2),
        us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_NEXT,
    )
    assert out["basket_nav_date"] == "20260629"  # 2026-06-26 is Friday.
    assert out["eligible"] is True


def test_us_quote_date_same_day_mode_keeps_session_calendar_day():
    # v1.8.16:us_same_day 模式(实证口径)下 US 腿会计日 = session 日历日本身(周五交易日)。
    from core.valuation import nav_alignment

    stocks = [
        {"code": "NVDA", "position_pct": 12.0, "market": "US", "change_pct": 3.0, "quote_date": "20260626", "currency": "USD"},
    ]
    out = hb.build_holding_top10_candidate(
        stocks, fx_rates=_usd(-0.2),
        us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_SAME)
    assert out["basket_nav_date"] == "20260626"
    assert out["eligible"] is True
    # 周六 session 输入(防御边界)→ 顺延周一
    assert hb.accounting_nav_date("20260627", "US",
                                  us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_SAME) == "20260629"


def test_mixed_accounting_dates_are_diagnostics_only():
    from core.valuation import nav_alignment

    stocks = [
        {"code": "600519", "position_pct": 10.0, "market": "CN", "change_pct": 1.0, "quote_date": "20260629"},
        {"code": "NVDA", "position_pct": 10.0, "market": "US", "change_pct": 1.0, "quote_date": "20260626", "currency": "USD"},
    ]
    out = hb.build_holding_top10_candidate(
        stocks, fx_rates=_usd(0.0),
        us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_NEXT,
    )
    assert out["basket_nav_date"] == "20260629"
    assert out["rate"] == 0.2
    assert out["eligible"] is True

    stale = [
        {"code": "600519", "position_pct": 10.0, "market": "CN", "change_pct": 1.0, "quote_date": "20260630"},
        {"code": "NVDA", "position_pct": 10.0, "market": "US", "change_pct": 1.0, "quote_date": "20260626", "currency": "USD"},
    ]
    out = hb.build_holding_top10_candidate(
        stale, fx_rates=_usd(0.0),
        us_nav_day_mode=nav_alignment.NAV_DAY_MODE_US_NEXT,
    )
    assert out["rate"] is None
    assert out["mixed_nowcast_rate"] == 0.2
    assert out["accounting_nav_dates"] == ["20260629", "20260630"]
    assert out["eligible"] is False
    assert "mixed_nav_dates" in out["diagnostics"]


def test_missing_fx_and_low_coverage_block_mae_eligibility():
    stocks = [
        {"code": "NVDA", "position_pct": 20.0, "market": "US", "change_pct": 2.0, "quote_date": "20260626", "currency": "USD"},
        {"code": "MSFT", "position_pct": 20.0, "market": "US"},
    ]
    out = hb.build_holding_top10_candidate(stocks, fx_rates={})
    assert out["rate"] is None
    assert out["eligible"] is False
    assert out["quote_coverage_ratio"] == 0.0
    assert {m["reason"] for m in out["missing_quotes"]} == {"missing_fx", "missing_quote"}

    with_fx = hb.build_holding_top10_candidate(stocks, fx_rates=_usd(0.0))
    assert with_fx["rate"] == 0.4
    assert with_fx["quote_coverage_ratio"] == 0.5
    assert with_fx["eligible"] is False
    assert "coverage_below_threshold" in with_fx["diagnostics"]


def test_basket_fingerprint_tracks_composition_not_quotes():
    base = [
        {"code": "NVDA", "position_pct": 12.0, "market": "US", "currency": "USD",
         "change_pct": 1.0, "quote_date": "20260710"},
        {"code": "00700", "position_pct": 8.0, "market": "HK", "currency": "HKD",
         "change_pct": -1.0, "quote_date": "20260710"},
    ]
    repriced = [
        {**base[1], "change_pct": 9.0, "quote_date": "20260711"},
        {**base[0], "change_pct": -9.0, "quote_date": "20260711"},
    ]
    changed = [{**base[0], "position_pct": 11.9}, base[1]]
    partial_quote_identity = [
        {k: v for k, v in row.items() if k not in {"market", "currency", "change_pct", "quote_date"}}
        for row in base
    ]

    assert hb.basket_fingerprint(base) == hb.basket_fingerprint(repriced)
    assert hb.basket_fingerprint(base) == hb.basket_fingerprint(partial_quote_identity)
    assert hb.basket_fingerprint(base) != hb.basket_fingerprint(changed)


def test_fresh_quote_coverage_is_separate_from_formula_coverage():
    stocks = [
        {"code": "NVDA", "position_pct": 6.0, "market": "US", "currency": "USD",
         "change_pct": 1.0, "quote_date": "20260710", "_quote_refreshed": True,
         "_quote_refresh_ts": 123.0},
        {"code": "MSFT", "position_pct": 4.0, "market": "US", "currency": "USD",
         "change_pct": 1.0, "quote_date": "20260710"},
    ]

    out = hb.build_holding_top10_candidate(
        stocks, fx_rates=_usd(0.0, "20260710"),
    )

    assert out["quote_coverage_ratio"] == 1.0
    assert out["fresh_quote_coverage_ratio"] == 0.6
    assert out["quote_refresh_oldest_ts"] == 123.0


def test_historical_changes_need_no_live_quote_metadata():
    # 经核验的区间中间价可能涵盖多日，不适用实时场次、时效和日内涨幅上限。
    for change, expected in ((.2, 1.202), (2.0, 3.02)):
        rates = {"USDCNH": {"change_pct": change}}
        rate, pair = hb.rmb_change_pct(1.0, currency="USD", fx_rates=rates)
        assert pair == "USDCNH" and round(rate, 6) == expected
    for missing in ({}, {"USDCNH": {"change_pct": None}}, {"USDCNH": {"change_pct": float("nan")}}):
        assert hb.rmb_change_pct(1.0, currency="USD", fx_rates=missing) == (None, "USDCNH")


def test_us_leg_requires_original_session_and_actual_close():
    day = "20261224"
    close = session_timestamp(day) + 3 * 3600  # 提前收盘日，美东 13:00
    for ts, now, change, allowed in (
        (close, close, .2, True),
        (close, close, 2.0, False),
        (close + 1, close + 1, .2, False),
        (None, close, .2, False),
        (close, close + 901, .2, False),
        (session_timestamp("20261223"), session_timestamp("20261223"), .2, False),
    ):
        rates = {"USDCNH": {"ts": ts, "change_pct": change}, "_fx_now": now}
        rows = [{"code": "A", "market": "US", "position_pct": 20, "change_pct": 1, "quote_date": day}]
        for snap in (
            hb.build_holding_top10_candidate(rows, fx_rates=rates),
            hb.build_holding_top10_v2_candidate(rows, fx_rates=rates, target_nav_date=day),
        ):
            if allowed:
                assert snap["rate"] == .2404 and snap["nav_covered_pct"] == 20
                assert snap["us_fx"]["ts"] == ts
            else:
                assert snap["rate"] is None and snap["nav_covered_pct"] == 0
                assert snap["missing_quotes"][0]["fx_pair"] == "USDCNH"
                assert hb.us_fx_issue(snap, rates) == "missing_fx"


def test_us_component_dates_are_checked_individually():
    rows = [{"code": "A", "market": "US", "position_pct": 8, "change_pct": 1, "quote_date": "20260626"},
            {"code": "B", "market": "US", "position_pct": 2, "change_pct": 1, "quote_date": "20260625"}]
    rates = _usd(0.2)
    snap = hb.build_holding_top10_candidate(rows, fx_rates=rates)
    assert snap["sleeves"]["US"]["quote_count"] == 1
    assert snap["missing_quotes"][0]["code"] == "B"
    assert hb.us_fx_issue(snap, rates) == "missing_fx"


def test_us_recovery_half_day_validates_every_leg_and_original_capture():
    from core.valuation import candidates

    day = "20261224"
    close = session_timestamp(day) + 3 * 3600  # 当日美东 13:00
    for lag, capture_delay, stamp, delta, ok in (
        (7500, 60, "1300", 0, True),
        (7501, 60, "1300", 2, False),
        (7200, 901, "1300", 2, False),
        (7200, 60, "1259", 2, False),
        (7200, 60, "1300", -1, False),
        (7200, 60, "1315", 2, False),
        (-1, 0, "1300", 2, False),
    ):
        ts = close - lag
        history = {candidates.LAST_FRESH_FX_KEY: {"USDCNH": {
            "ts": ts, "captured_at": ts + capture_delay, "change_pct": .1, "et_date": day, "price": 7.1,
        }}}
        rates = {"_us_close_history": history, "_fx_now": close + delta}
        leg = {"code": "A", "position_pct": 8, "market": "US", "quote_date": day, "change_pct": 1.5,
               "quote_time": "1300", "_quote_refreshed": True, "_quote_refresh_ts": close + delta}
        rows = [leg, dict(leg, code="B", position_pct=2, quote_time=stamp)]
        for snap in (
            hb.build_holding_top10_candidate(rows, fx_rates=rates),
            hb.build_holding_top10_v2_candidate(rows, fx_rates=rates, target_nav_date=day),
        ):
            if ok:
                assert snap["rate"] == .1601 and snap["us_final"]
                assert snap["us_fx"]["lag_seconds"] == 7500
                assert hb.us_fx_issue(snap, rates) is None
                assert hb.us_fx_issue(snap, {}) == "usdcnh_session_mismatch"
            else:
                assert hb.us_fx_issue(snap, rates) == "missing_fx"


def test_proxy_anchor_can_save_usd_prices_only_for_its_own_basket():
    from core.valuation import candidates

    day = "20261103"
    ts = session_timestamp(day) + 4 * 3600
    live = {"USDCNH": {"ts": ts, "price": 7.1, "change_pct": .1}, "_fx_now": ts}
    other, basket = {}, {}
    candidates.bind_last_fresh_fx(other, live, {"sh513100"})
    candidates.bind_last_fresh_fx(basket, live, {"sh513100"}, holding_usd=True)
    assert not other and "_us_close_history" not in live
    assert candidates.us_close_recovery_fx(basket, day, now=ts + 7200)["ts"] == ts
    assert candidates.close_recovery_fx(basket, "sh513100", day, now=ts + 7200) is None

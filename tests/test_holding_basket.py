from core.valuation import holding_basket as hb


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
        stocks, fx_rates={"USDCNH": {"change_pct": -0.2}},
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
        stocks, fx_rates={"USDCNH": {"change_pct": -0.2}},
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
        stocks, fx_rates={"USDCNH": {"change_pct": 0.0}},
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
        stale, fx_rates={"USDCNH": {"change_pct": 0.0}},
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

    with_fx = hb.build_holding_top10_candidate(stocks, fx_rates={"USDCNH": {"change_pct": 0.0}})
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
        stocks, fx_rates={"USDCNH": {"change_pct": 0.0}},
    )

    assert out["quote_coverage_ratio"] == 1.0
    assert out["fresh_quote_coverage_ratio"] == 0.6
    assert out["quote_refresh_oldest_ts"] == 123.0

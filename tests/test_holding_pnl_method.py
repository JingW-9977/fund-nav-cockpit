"""v1.10.16 E 批:持有收益「数值 + 方法 + 回退原因」同源产出(方案 §7 / §7.1)。

契约:`pnl_method ∈ {dividend_adjusted, cost_based, unavailable}`,`pnl_fallback_reason` 可空且只来自
真实执行分支。金额公式、70% 覆盖阈值、分红判断阈值全部不动 —— 每组用例都拿旧版公式(下方
`_legacy_rate` 逐字抄自 v1.10.15 的分红修正收益率实现)对照,新增字段前后金额必须完全一致。
v1.12.58 起分红金额取官方分红记录(`div_events`),累计净值差只作触发:记录与累计净值差一致时
金额仍与旧版逐字相同(下方用例按此构造);两者不一致的场景见 tests/test_dividend_events.py。
"""
from decimal import Decimal

import pytest

from web import fund_ops
from web.fund_ops import (
    PNL_METHOD_COST_BASED,
    PNL_METHOD_DIVIDEND_ADJUSTED,
    PNL_METHOD_UNAVAILABLE,
    PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT,
    PNL_REASON_BUY_NAV_INVALID,
    PNL_REASON_COST_INVALID,
    PNL_REASON_CURRENT_LJJZ_MISSING,
    PNL_REASON_NAV_MISSING,
    PNL_REASON_NO_BUY_RECORDS,
    _calc_holding_pnl,
    _weighted_buy_navs_details,
    normalize_fund,
)

D = Decimal
_HUNDRED = D("100")


def _legacy_rate(nav, cost, act, weighted_navs):
    """v1.10.15 分红修正收益率实现原样(已预算 weighted_navs 的分支),作金额对照基准。"""
    nav_d = D(nav) if nav is not None else None
    cost_d = D(cost)
    if nav_d is None or cost_d <= 0:
        return 0.0
    ljjz_now_raw = act.get("ljjz")
    ljjz_now = D(ljjz_now_raw) if ljjz_now_raw is not None else None
    weighted_buy_ljjz, weighted_buy_dwjz = weighted_navs
    if ljjz_now is None or weighted_buy_ljjz is None or weighted_buy_dwjz is None or weighted_buy_ljjz <= 0:
        return float((nav_d - cost_d) / cost_d * _HUNDRED)
    div_since_buy = (ljjz_now - nav_d) - (weighted_buy_ljjz - weighted_buy_dwjz)
    rel_threshold = weighted_buy_dwjz * Decimal("0.0001")
    if div_since_buy < rel_threshold:
        return float((nav_d - cost_d) / cost_d * _HUNDRED)
    return float((nav_d + div_since_buy - cost_d) / cost_d * _HUNDRED)


def _item(shares="1000", cost="1.5", history=None, created="2024-01-01", code="100001"):
    return {"code": code, "name": "测试基金", "shares": D(shares), "cost": D(cost),
            "total_cost": D(shares) * D(cost),
            "created": created, "history": history if history is not None else []}


def _buy(date, shares):
    return {"type": "buy", "date": date, "shares": D(shares), "nav": D("1.0")}


def _cache_with_navs(code, navs):
    """navs: {date: (ljjz, dwjz)} → cache[code]['buy_ljjz_map']。"""
    return {code: {"buy_ljjz_map": {d: {"ljjz": D(lj), "dwjz": D(dw)} for d, (lj, dw) in navs.items()}}}


def _div_records(code, cash, *, day="2025-06-02", start="2024-01-01"):
    """持有期官方分红记录(v1.12.58):一笔每份现金分红 `cash`,与用例的累计净值差相等。"""
    return {code: {"div_events": {"from": start, "to": "2026-10-27", "full": False,
                                  "events": [[day, "cash", cash]]}}}


class TestWeightedBuyNavsDetails:
    def test_no_buy_records(self):
        item = _item(history=[], created=None)
        assert _weighted_buy_navs_details(item, {}) == (None, None, PNL_REASON_NO_BUY_RECORDS)

    def test_coverage_boundary_69_vs_70(self):
        # 两笔买入 69 / 31 份:只命中 69 份 → 69% < 70% 覆盖不足;命中 70 份(70/30)→ 恰好 70% 通过。
        for hit, miss, expect_ok in ((69, 31, False), (70, 30, True)):
            item = _item(history=[_buy("2024-01-02", hit), _buy("2024-01-03", miss)])
            cache = _cache_with_navs("100001", {"2024-01-02": ("2.0", "1.0")})
            ljjz, dwjz, reason = _weighted_buy_navs_details(item, cache)
            if expect_ok:
                assert (ljjz, dwjz, reason) == (D("2.0"), D("1.0"), None), (hit, miss)
            else:
                assert (ljjz, dwjz, reason) == (None, None, PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT), (hit, miss)

    def test_zero_matched_is_coverage_insufficient(self):
        # 一条都没取到(从未预取 / 本轮请求失败,分不清也不推测)= 0% 覆盖,同一原因。
        item = _item(history=[_buy("2024-01-02", 100)])
        assert _weighted_buy_navs_details(item, {}) == (None, None, PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT)

    def test_cached_navs_used_without_network(self):
        # 买入净值已在 cache(buy_ljjz_map),不依赖本轮任何网络结果。
        item = _item(history=[_buy("2024-01-02", 100)])
        cache = _cache_with_navs("100001", {"2024-01-02": ("2.5", "1.2")})
        assert _weighted_buy_navs_details(item, cache) == (D("2.5"), D("1.2"), None)


class TestCalcHoldingPnl:
    ACT = {"ljjz": D("10.413")}

    def test_dividend_adjusted_normal(self):
        weighted = (D("8.949"), D("8.449"), None)
        got = _calc_holding_pnl(D("4.113"), D("3.0"), self.ACT, _item(), _div_records("100001", "5.8"),
                                weighted_navs=weighted)
        assert got.method == PNL_METHOD_DIVIDEND_ADJUSTED and got.fallback_reason is None
        assert got.rate == _legacy_rate(D("4.113"), D("3.0"), self.ACT, weighted[:2])
        assert got.rate == pytest.approx(float((D("4.113") + D("5.8") - D("3")) / D("3") * 100))

    def test_cost_based_without_dividend_has_no_reason(self):
        # 无实质分红 = 成本法正常适用,不是回退:原因必须为空。
        weighted = (D("1.5"), D("1.5"), None)
        act = {"ljjz": D("2.0")}
        got = _calc_holding_pnl(D("2.0"), D("1.5"), act, _item(), {}, weighted_navs=weighted)
        assert got.method == PNL_METHOD_COST_BASED and got.fallback_reason is None
        assert got.rate == _legacy_rate(D("2.0"), D("1.5"), act, weighted[:2])

    def test_fallback_reasons_come_from_real_branch(self):
        act = {"ljjz": D("2.0")}
        for reason in (PNL_REASON_NO_BUY_RECORDS, PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT):
            got = _calc_holding_pnl(D("2.0"), D("1.5"), act, _item(), {}, weighted_navs=(None, None, reason))
            assert got.method == PNL_METHOD_COST_BASED and got.fallback_reason == reason
            assert got.rate == _legacy_rate(D("2.0"), D("1.5"), act, (None, None))

    def test_current_ljjz_missing(self):
        weighted = (D("8.949"), D("8.449"), None)
        got = _calc_holding_pnl(D("2.0"), D("1.5"), {}, _item(), {}, weighted_navs=weighted)
        assert got.method == PNL_METHOD_COST_BASED
        assert got.fallback_reason == PNL_REASON_CURRENT_LJJZ_MISSING
        assert got.rate == _legacy_rate(D("2.0"), D("1.5"), {}, weighted[:2])

    def test_buy_record_reason_wins_over_missing_current_ljjz(self):
        got = _calc_holding_pnl(D("2.0"), D("1.5"), {}, _item(), {},
                                weighted_navs=(None, None, PNL_REASON_NO_BUY_RECORDS))
        assert got.fallback_reason == PNL_REASON_NO_BUY_RECORDS

    def test_defensive_non_positive_weighted_ljjz(self):
        got = _calc_holding_pnl(D("2.0"), D("1.5"), self.ACT, _item(), {}, weighted_navs=(D("0"), D("1"), None))
        assert got.method == PNL_METHOD_COST_BASED and got.fallback_reason == PNL_REASON_BUY_NAV_INVALID
        assert got.rate == _legacy_rate(D("2.0"), D("1.5"), self.ACT, (D("0"), D("1")))

    def test_unavailable_keeps_zero_return_contract(self):
        got = _calc_holding_pnl(None, D("1.5"), self.ACT, _item(), {}, weighted_navs=(None, None, None))
        assert got == fund_ops.HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_NAV_MISSING)
        got = _calc_holding_pnl(D("2.0"), D("0"), self.ACT, _item(shares="0"), {}, weighted_navs=(None, None, None))
        assert got == fund_ops.HoldingPnl(0.0, PNL_METHOD_UNAVAILABLE, PNL_REASON_COST_INVALID)
        assert _legacy_rate(None, D("1.5"), self.ACT, (None, None)) == 0.0


    def test_float_wrapper_identical_across_scenarios(self):
        # 逐组比较:新增字段前后金额完全一致(含 unavailable / 各回退 / 分红 / 无分红)。
        # 分红场景附上与累计净值差相等的官方记录(v1.12.58),金额仍与旧版逐字相同。
        scenarios = [
            (D("4.113"), D("3.0"), {"ljjz": D("10.413")}, (D("8.949"), D("8.449")), "5.8"),
            (D("2.0"), D("1.5"), {"ljjz": D("2.0")}, (D("1.5"), D("1.5")), None),
            (D("2.0"), D("1.5"), {"ljjz": D("2.0")}, (None, None), None),
            (D("2.0"), D("1.5"), {}, (D("8.949"), D("8.449")), None),
            (D("1"), D("1.01"), {"ljjz": D("2.1")}, (D("2"), D("1")), "0.1"),
            (None, D("1.5"), {"ljjz": D("2.0")}, (None, None), None),
            (D("2.0"), D("0"), {}, (None, None), None),
        ]
        for nav, cost, act, weighted, cash in scenarios:
            cache = _div_records("100001", cash) if cash else {}
            assert _calc_holding_pnl(nav, cost, act, _item(), cache, weighted_navs=(*weighted, None)).rate \
                == _legacy_rate(nav, cost, act, weighted), (nav, cost, act, weighted)


class TestPayloadFieldsSameSource:
    """列表(normalize_fund)与持仓(_build_positions_from_cache)同源:同一基金同一 cache 出同一方法 / 原因。"""

    def _fixture(self, with_navs):
        fund_list = [{"code": "000001", "name": "测试基金", "shares": "100", "cost": "1",
                      "total_cost": "100",
                      "created": "2026-01-01",
                      "history": [{"type": "buy", "date": "2026-01-01", "shares": "100", "nav": "1.0"}]}]
        cache = {"000001": {"actual": {"nav": "1.1", "ljjz": "2.6", "base_nav": "1.0",
                                       "date": "2026-07-20", "rate": 10.0}}}
        if with_navs:
            cache["000001"]["buy_ljjz_map"] = {"2026-01-01": {"ljjz": "2.0", "dwjz": "1.0"}}
            cache["000001"].update(_div_records("000001", "0.5", day="2026-03-02", start="2026-01-01")["000001"])
        return fund_list, cache

    @pytest.mark.parametrize("with_navs", [True, False])
    def test_funds_and_positions_agree(self, monkeypatch, with_navs):
        monkeypatch.setattr("core.nav_confirm_log.load_log", lambda: {})
        fund_list, cache = self._fixture(with_navs)
        fund_row = normalize_fund(fund_list[0], cache)
        out = fund_ops._build_positions_from_cache(cache, fund_list, {"fund_list": fund_list, "results": []})
        pos = out["positions"][0]
        expected_method = PNL_METHOD_DIVIDEND_ADJUSTED if with_navs else PNL_METHOD_COST_BASED
        expected_reason = None if with_navs else PNL_REASON_BUY_NAV_COVERAGE_INSUFFICIENT
        for row in (fund_row, pos):
            assert row["pnl_method"] == expected_method
            assert row["pnl_fallback_reason"] == expected_reason
        assert fund_row["pnl_rate"] == pos["pnl_rate"]
        # 分红修正:ljjz_now 2.6 − nav 1.1 − (2.0 − 1.0) = 0.5 分红增量 → (1.1 + 0.5 − 1) / 1 = 60%
        assert pos["pnl_rate"] == pytest.approx(60.0 if with_navs else 10.0)
        assert fund_row["holding_pnl_amount"] == pos["holding_pnl_amount"] == ("60.00" if with_navs else "10.00")


class TestFixedHoldingAmount:
    def _portfolio(self, monkeypatch, navs):
        from fastapi.encoders import jsonable_encoder
        from web.services.api_service import portfolio_from_positions

        monkeypatch.setattr("core.nav_confirm_log.load_log", lambda: {})
        items = [_item("50", "1.03", code=str(990001 + i)) for i in range(len(navs))]
        cache = {item["code"]: {"actual": {"nav": nav, "date": "2026-07-20"}, "estimate": {"nav": "99"}}
                 for item, nav in zip(items, navs, strict=True)}
        data = fund_ops._build_positions_from_cache(cache, items, {"fund_list": items, "results": []})
        payload = jsonable_encoder(portfolio_from_positions(data))
        for row, item in zip(payload["positions"], items, strict=True):
            assert row["holding_pnl_amount"] == normalize_fund(item, cache)["holding_pnl_amount"]
        return payload

    @pytest.mark.parametrize(("nav", "expected"), [
        ("1.0301", "0.01"), ("1.0299", "-0.01"), ("1.0300", "0.00"),
        ("1.030099", "0.00"), ("1.029901", "0.00"),
    ])
    def test_half_cent(self, monkeypatch, nav, expected):
        out = self._portfolio(monkeypatch, [nav])
        row = out["positions"][0]
        assert row["holding_pnl_amount"] == out["summary"]["holding_pnl_amount"] == expected
        assert row["pnl_rate"] == pytest.approx(float((D(nav) - D("1.03")) / D("1.03") * 100))
        assert out["summary"]["total_rate"] == row["pnl_rate"]

    def test_sum_rounded_rows(self, monkeypatch):
        out = self._portfolio(monkeypatch, ["1.0301", "1.0301", "1.0301", "1.0299", "1.0300"])
        assert [p["holding_pnl_amount"] for p in out["positions"]] == ["0.01", "0.01", "0.01", "-0.01", "0.00"]
        assert out["summary"]["holding_pnl_amount"] == "0.02"

    def test_unavailable_and_legacy(self, monkeypatch):
        from web.services.api_service import portfolio_from_positions

        assert normalize_fund(_item(), {})["holding_pnl_amount"] is None
        assert normalize_fund(_item(cost="0"), {"100001": {"actual": {"nav": "1"}}})["holding_pnl_amount"] is None
        assert self._portfolio(monkeypatch, [])["summary"]["holding_pnl_amount"] is None
        assert "holding_pnl_amount" not in portfolio_from_positions({})["summary"]

    def test_recorded_cash_at_half_cent(self):
        item = dict(_item("50", "1.03"), cash_dividend="0.50", cash_dividend_date="2026-07-20")
        actual = {"nav": "1.0201", "date": "2026-07-20"}
        row = normalize_fund(item, {"100001": {"actual": actual}})
        assert row["holding_pnl_amount"] == "0.01"

    def test_dividend_weighted_by_lot_before_rounding(self):
        # 仅首批一份参与分红，0.01 / 3 为循环小数。三份官净 2.985 + 分红 0.01 - 成本 2.99。
        item = _item("3", "1", history=[_buy("2024-01-01", "1"), _buy("2025-12-01", "2")])
        item["total_cost"] = D("2.99")
        cache = _div_records("100001", "0.01")
        cache["100001"]["actual"] = {"nav": "0.995", "ljjz": "1.005", "date": "2026-07-20"}
        row = normalize_fund(item, cache, weighted_navs=(D("1"), D("1"), None))
        assert row["pnl_method"] == PNL_METHOD_DIVIDEND_ADJUSTED
        assert row["holding_pnl_cash_adjustment"] == "0.01"
        assert row["holding_pnl_amount"] == "0.01"


class TestMissingOpeningRecordShape:
    """§7.1:「部分合法 buy + 缺期初记录 + 当前份额显著较大 + 已收集净值全部命中」。

    方法标签只说明本次计算用了分红修正,不等于资料完整;三种回退原因不得被凭空触发;
    覆盖率分母仍是所收集买入份额(151.90),不是当前聚合份额(1750.25)。
    """

    def _fixture(self):
        buys = [_buy(f"2026-06-{d:02d}", "21.700") for d in range(22, 29)]   # 7 笔 ≈ 151.90 份
        item = _item(shares="1750.25", cost="1.45", history=buys, code="991803")
        navs = {b["date"]: ("3.0", "2.0") for b in buys}
        cache = _cache_with_navs("991803", navs)
        cache["991803"].update(_div_records("991803", "0.7", day="2026-07-04", start="2026-06-22")["991803"])
        return item, cache

    def test_dividend_path_still_taken_and_no_fallback_reason(self):
        item, cache = self._fixture()
        ljjz, dwjz, reason = _weighted_buy_navs_details(item, cache)
        assert (ljjz, dwjz, reason) == (D("3.0"), D("2.0"), None)
        got = _calc_holding_pnl(D("1.2"), D("1.45"), {"ljjz": D("2.9")}, item, cache)
        # ljjz_now 2.9 − nav 1.2 − (3.0 − 2.0) = 0.7 > 阈值 → 分红修正;原因为空
        assert got.method == PNL_METHOD_DIVIDEND_ADJUSTED and got.fallback_reason is None
        assert got.rate == _legacy_rate(D("1.2"), D("1.45"), {"ljjz": D("2.9")}, (D("3.0"), D("2.0")))

    def test_collected_shares_are_the_denominator_not_current_shares(self):
        item, cache = self._fixture()
        collected = sum((sh for _d, sh in fund_ops._collect_buy_dates(item)), D("0"))
        assert collected == D("151.900")
        assert item["shares"] > collected * 8       # 当前份额显著大于流水之和(缺期初记录形状)
        # 净值资料只缺其中一笔(21.700 / 151.900 ≈ 14% 缺失)仍 ≥70% → 走分红修正;
        # 若按当前份额当分母(151.900 / 1750.25 ≈ 8.7%)早就应该回退 —— 证明分母是所收集买入份额。
        cache["991803"]["buy_ljjz_map"].pop("2026-06-28")
        assert _weighted_buy_navs_details(item, cache)[2] is None

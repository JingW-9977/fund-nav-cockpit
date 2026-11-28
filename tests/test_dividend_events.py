"""用虚构交易验证分红归属、份额折算和期初批次的起算日期。"""
from datetime import date, timedelta
from decimal import Decimal

import pytest

from core import config, dividend_events
from core.user_store import UserStore
from web import fund_ops
from web.fund_ops import (
    PNL_METHOD_COST_BASED,
    PNL_METHOD_DIVIDEND_ADJUSTED,
    PNL_REASON_DIVIDEND_RECORDS_MISSING,
    PNL_REASON_SHARE_CONVERSION,
    _calc_holding_pnl,
)

D = Decimal


def _rec(day, fhfcz="", fhfcbz=""):
    return {"FSRQ": day, "DWJZ": "1.0000", "JZZZL": "0.00", "FHFCZ": fhfcz, "FHFCBZ": fhfcbz}


def _records_cache(code, events, *, start="2023-09-11", end="2026-07-08", full=False):
    return {"from": start, "to": end, "full": full,
            "events": [[day, kind, value] for day, kind, value in events]}


@pytest.fixture(autouse=True)
def _reset_retry():
    fund_ops._reset_div_events_retry()
    yield
    fund_ops._reset_div_events_retry()


class TestParseRecords:
    def test_cash_conversion_and_plain_rows(self):
        parsed = dividend_events.parse_records([
            _rec("2026-07-08"),
            _rec("2026-07-01", "0.11", "0"),
            _rec("2026-05-12", "1.4178", "106"),
            _rec("2026-04-11", "", ""),
        ], full=False)
        assert parsed.start == "2026-04-11" and parsed.end == "2026-07-08" and parsed.full is False
        assert parsed.events == (("2026-05-12", "conversion", D("1.4178")), ("2026-07-01", "cash", D("0.11")))

    @pytest.mark.parametrize("bad", [
        _rec("2026-07-01", "0.11", "7"),        # 未知标记
        _rec("2026-07-01", "abc", "0"),         # 分红值坏
        _rec("2026-07-01", "-0.1", "0"),        # 负分红
        _rec("2026-07-01", "", "106"),          # 折算缺比例
        _rec("20260701", "0.11", "0"),          # 非规范日期
        {"FSRQ": None},
    ])
    def test_any_bad_row_rejects_whole_series(self, bad):
        assert dividend_events.parse_records([_rec("2026-07-08"), bad], full=False) is None

    def test_duplicate_dates_and_empty_rejected(self):
        assert dividend_events.parse_records([_rec("2026-07-08"), _rec("2026-07-08")], full=False) is None
        assert dividend_events.parse_records([], full=True) is None


class TestCacheForm:
    def test_round_trip(self):
        parsed = dividend_events.parse_records([_rec("2026-07-08"), _rec("2026-07-01", "0.11", "0")], full=True)
        stored = parsed.to_cache()
        assert stored == {"from": "2026-07-01", "to": "2026-07-08", "full": True,
                          "events": [["2026-07-01", "cash", "0.11"]]}
        assert dividend_events.from_cache(stored) == parsed

    @pytest.mark.parametrize("raw", [
        None, [], {"from": "2025-09-11", "to": "2026-07-08", "events": []},          # 缺 full
        {"from": "2026-07-08", "to": "2025-09-11", "full": False, "events": []},     # 起止颠倒
        {"from": "2025-09-11", "to": "2026-07-08", "full": False, "events": [["2024-09-11", "cash", "1"]]},
        {"from": "2025-09-11", "to": "2026-07-08", "full": False, "events": [["2025-10-12", "cash", 1]]},
        {"from": "2025-09-11", "to": "2026-07-08", "full": False, "events": [["2025-10-12", "split", "1"]]},
        {"from": "2025-09-11", "to": "2026-07-08", "full": False,
         "events": [["2025-11-09", "cash", "1"], ["2025-10-12", "cash", "1"]]},
    ])
    def test_dirty_cache_is_missing(self, raw):
        assert dividend_events.from_cache(raw) is None


class TestMerge:
    OLD = dividend_events.DividendEvents("2025-09-15", "2026-06-30", False, (("2025-11-09", "cash", D("0.1")),))

    def test_appends_overlapping_newer_window(self):
        new = dividend_events.DividendEvents("2026-05-31", "2026-07-08", False, (("2026-07-01", "cash", D("0.11")),))
        merged = dividend_events.merge(self.OLD, new)
        assert merged.start == "2025-09-15" and merged.end == "2026-07-08"
        assert [e[0] for e in merged.events] == ["2025-11-09", "2026-07-01"]

    def test_gap_or_stale_window_rejected(self):
        gap = dividend_events.DividendEvents("2026-07-02", "2026-07-08", False, ())
        stale = dividend_events.DividendEvents("2026-05-12", "2026-06-20", False, ())
        assert dividend_events.merge(self.OLD, gap) is None
        assert dividend_events.merge(self.OLD, stale) is None


class TestPerShareDividend:
    EVENTS = dividend_events.DividendEvents("2025-09-11", "2026-07-08", False, (
        ("2026-05-27", "cash", D("0.005")), ("2026-06-26", "cash", D("0.005")),
    ))

    def test_ex_date_must_be_after_lot_start(self):
        # 10-15 买入拿 10-16 分红;10-16 当天买入(除息日净值)拿不到 —— 与旧累计净值差口径一致
        div, conversion = dividend_events.per_share_dividend(
            [("2026-06-25", D("100")), ("2026-06-26", D("100"))], self.EVENTS, end_date="2026-07-08")
        assert (div, conversion) == (D("0.0025"), False)

    def test_end_date_bounds_events(self):
        div, _ = dividend_events.per_share_dividend([("2026-05-12", D("1"))], self.EVENTS, end_date="2026-06-25")
        assert div == D("0.005")

    def test_conversion_in_window_flagged(self):
        events = dividend_events.DividendEvents("2025-09-11", "2026-07-08", False,
                                                (("2026-01-09", "conversion", D("1.4")),))
        assert dividend_events.per_share_dividend([("2025-12-10", D("1"))], events, end_date=None)[1] is True
        assert dividend_events.per_share_dividend([("2026-02-09", D("1"))], events, end_date=None)[1] is False


def _converted_fund():
    """用两笔虚构买入验证折算后净值下跌时的分红判断。"""
    history = [{"type": "buy", "date": "2026-03-10", "shares": "80.25", "nav": "1.40"},
               {"type": "buy", "date": "2026-06-24", "shares": "40.75", "nav": "1.35"}]
    item = {"code": "991802", "name": "示例联接基金", "shares": D("121.00"),
            "cost": D("1.3832"), "total_cost": D("167.3625"), "created": "2026-03-09", "history": history}
    cache = {"991802": {
        "actual": {"date": "2026-07-08", "nav": "1.20", "ljjz": "2.60"},
        "buy_ljjz_map": {"2026-03-10": {"ljjz": "2.70", "dwjz": "1.40"},
                         "2026-06-24": {"ljjz": "2.675", "dwjz": "1.35"}},
    }}
    return item, cache


class TestConvertedFund:
    def test_gap_triggers_but_no_records_is_records_missing(self):
        item, cache = _converted_fund()
        assert fund_ops._needs_dividend_records(item, cache)          # 净值下跌让累计净值差变大
        got = _calc_holding_pnl(D("1.20"), item["total_cost"] / item["shares"], cache["991802"]["actual"],
                                item, cache)
        assert got.method == PNL_METHOD_COST_BASED and got.fallback_reason == PNL_REASON_DIVIDEND_RECORDS_MISSING

    def test_records_without_dividend_fall_back_to_plain_cost(self):
        item, cache = _converted_fund()
        cache["991802"]["div_events"] = _records_cache("991802", [], start="2026-03-10")
        cost = item["total_cost"] / item["shares"]
        got = _calc_holding_pnl(D("1.20"), cost, cache["991802"]["actual"], item, cache)
        assert got.method == PNL_METHOD_COST_BASED and got.fallback_reason is None
        assert got.rate == pytest.approx(float((D("1.20") - cost) / cost * 100))

    def test_conversion_inside_holding_is_reported(self):
        item, cache = _converted_fund()
        cache["991802"]["div_events"] = _records_cache(
            "991802", [["2026-04-13", "conversion", "1.4"]], start="2026-03-10")
        got = _calc_holding_pnl(D("1.20"), D("1.3832"), cache["991802"]["actual"], item, cache)
        assert got.method == PNL_METHOD_COST_BASED and got.fallback_reason == PNL_REASON_SHARE_CONVERSION

    def test_records_not_reaching_first_lot_are_missing(self):
        item, cache = _converted_fund()
        cache["991802"]["div_events"] = _records_cache("991802", [], start="2026-03-11")
        got = _calc_holding_pnl(D("1.20"), D("1.3832"), cache["991802"]["actual"], item, cache)
        assert got.fallback_reason == PNL_REASON_DIVIDEND_RECORDS_MISSING


def _opening_fund(src="opening"):
    """期初批次与后续定投分开记录。"""
    history = [{"type": "buy", "date": "2024-06-27", "shares": "1450.25", "nav": "2.0000", "src": src},
               {"type": "buy", "date": "2026-02-05", "shares": "83.75", "nav": "2.1000", "src": "dca"}]
    item = {"code": "991801", "name": "示例海外指数", "shares": D("1534.00"), "cost": D("2.0250"),
            "total_cost": D("3106.35"), "created": "2024-06-27", "history": history}
    cache = {"991801": {
        "actual": {"date": "2026-07-07", "nav": "2.4000", "ljjz": "4.1000"},
        "buy_ljjz_map": {"2024-06-27": {"ljjz": "2.0000", "dwjz": "2.0000"},
                         "2026-02-05": {"ljjz": "3.8000", "dwjz": "2.1000"}},
        "div_events": _records_cache("991801", [
            ["2024-09-19", "cash", "1.0"], ["2025-01-21", "cash", "0.12"],
            ["2025-04-30", "cash", "0.23"], ["2025-08-05", "cash", "0.35"],
        ], start="2024-06-27"),
    }}
    return item, cache


class TestOpeningLot:
    def test_opening_lot_counts_dividends_only_after_it_was_recorded(self):
        item, cache = _opening_fund()
        assert fund_ops._dividend_lots(item) == [("2026-02-05", D("1450.25")), ("2026-02-05", D("83.75"))]
        cost = item["total_cost"] / item["shares"]
        got = _calc_holding_pnl(D("2.4"), cost, cache["991801"]["actual"], item, cache)
        assert got.method == PNL_METHOD_COST_BASED and got.fallback_reason is None
        assert got.rate == pytest.approx(float((D("2.4") - cost) / cost * 100))

    def test_real_buy_on_same_date_keeps_its_dividends(self):
        item, cache = _opening_fund(src="pending")
        cost = item["total_cost"] / item["shares"]
        got = _calc_holding_pnl(D("2.4"), cost, cache["991801"]["actual"], item, cache)
        assert got.method == PNL_METHOD_DIVIDEND_ADJUSTED
        div = D("1.70") * D("1450.25") / D("1534.00")
        assert got.rate == pytest.approx(float((D("2.4") + div - cost) / cost * 100))

    def test_opening_without_later_rows_starts_on_its_own_date(self):
        item, _cache = _opening_fund()
        item["history"] = item["history"][:1]
        item["shares"] = D("1450.25")
        assert fund_ops._dividend_lots(item) == [("2024-06-27", D("1450.25"))]

    def test_pending_sell_also_marks_recording(self):
        # Review R1 P1:只有未落账卖出、history 里没有后续流水时，期初也已在系统里，录入前分红不能再计
        item, _cache = _opening_fund()
        item["history"] = item["history"][:1]
        item["shares"] = D("1350.25")
        item["pending_sells"] = [{"sell_date": "2025-11-10", "sell_shares": "100"}]
        assert fund_ops._dividend_lots(item) == [("2025-11-10", D("1350.25"))]   # v1.14.2:批次份额取卖出后剩余

    def test_later_sell_also_marks_recording(self):
        item, _cache = _opening_fund()
        item["history"] = [item["history"][0],
                           {"type": "sell", "date": "2025-11-10", "shares": "100", "nav": "4.0"}]
        item["shares"] = D("1350.25")
        assert fund_ops._dividend_lots(item) == [("2025-11-10", D("1350.25"))]   # v1.14.2:批次份额取卖出后剩余


def _sold_then_rebought(dividend_day, *, pending_sell=False):
    """买 1000 份 → 卖 900 份 → 再买 1000 份,期间每份分红 0.10 元一次。当前 1100 份。

    仍持有的 1100 份里只有最早那批剩下的 100 份赶上过这次分红,归属当前持仓的分红是 10 元。"""
    history = [{"type": "buy", "date": "2025-09-15", "shares": "1000", "nav": "1.0000"},
               {"type": "buy", "date": "2026-02-09", "shares": "1000", "nav": "1.0000"}]
    item = {"code": "000002", "name": "测试分红基金", "shares": D("1100"), "cost": D("1.0000"),
            "total_cost": D("1100"), "created": "2025-09-15", "history": history}
    sell = {"date": "2025-11-10", "shares": "900"}
    if pending_sell:
        item["pending_sells"] = [{"sell_date": sell["date"], "sell_shares": sell["shares"]}]
    else:
        history.insert(1, {"type": "sell", "nav": "1.0000", **sell})
    cache = {"000002": {
        "actual": {"date": "2026-07-08", "nav": "1.0000", "ljjz": "1.1000"},
        "buy_ljjz_map": {"2025-09-15": {"ljjz": "1.0000", "dwjz": "1.0000"},
                         "2026-02-09": {"ljjz": "1.1000", "dwjz": "1.0000"}},
        "div_events": _records_cache("000002", [[dividend_day, "cash", "0.10"]], start="2025-09-15"),
    }}
    return item, cache


class TestPartialSellLots:
    """v1.14.2:分红批次随部分卖出按均摊口径同比例缩减。

    此前批次份额恒为买入时的整批份额:卖出 900 份后再买 1000 份,早已卖掉的 900 份仍在摊分红,
    例中算出约 55 元,应归属当前持仓的只有 10 元。"""

    @pytest.mark.parametrize("pending_sell", [False, True], ids=["settled-sell", "pending-sell"])
    @pytest.mark.parametrize("dividend_day", ["2025-10-21", "2025-12-19"], ids=["before-sell", "after-sell"])
    def test_dividend_counts_only_shares_still_held(self, dividend_day, pending_sell):
        item, cache = _sold_then_rebought(dividend_day, pending_sell=pending_sell)
        assert fund_ops._dividend_lots(item) == [("2025-09-15", D("100")), ("2026-02-09", D("1000"))]
        cost = item["total_cost"] / item["shares"]
        got = _calc_holding_pnl(D("1.0000"), cost, cache["000002"]["actual"], item, cache)
        assert got.method == PNL_METHOD_DIVIDEND_ADJUSTED
        per_share = D("0.10") * D("100") / D("1100")
        assert got.rate == pytest.approx(float(per_share / cost * 100))
        amount = D(str(got.rate)) * item["total_cost"] / 100          # 持有收益金额 = 收益率 × 总成本
        assert float(amount) == pytest.approx(10.0, abs=1e-6)          # 修复前约 55 元

    def test_partial_sell_alone_keeps_per_share_dividend(self):
        """卖出本身不改变每份分红:各批次同比例缩减,加权结果与卖出前相同。"""
        events = dividend_events.DividendEvents("2025-09-11", "2026-07-08", False, (
            ("2025-10-21", "cash", D("0.10")), ("2026-01-18", "cash", D("0.20")),
        ))
        history = [{"type": "buy", "date": "2025-09-15", "shares": "300"},
                   {"type": "buy", "date": "2025-11-09", "shares": "700"}]
        before = {"code": "000002", "shares": D("1000"), "created": "2025-09-15", "history": list(history)}
        after = {"code": "000002", "shares": D("250"), "created": "2025-09-15",
                 "history": [*history, {"type": "sell", "date": "2026-02-09", "shares": "750"}]}
        lots_before, lots_after = fund_ops._dividend_lots(before), fund_ops._dividend_lots(after)
        assert lots_after == [("2025-09-15", D("75")), ("2025-11-09", D("175"))]
        assert sum(shares for _day, shares in lots_after) == after["shares"]
        assert (dividend_events.per_share_dividend(lots_after, events, end_date="2026-07-08")
                == dividend_events.per_share_dividend(lots_before, events, end_date="2026-07-08"))

    @pytest.mark.parametrize("sale_mode", ["buy_first", "sell_first", "pending"])
    @pytest.mark.parametrize("sold,expected", [
        ("100", [("2025-11-10", D("100"))]),
        ("40", [("2025-09-15", D("60")), ("2025-11-10", D("100"))]),
    ])
    def test_same_day_sell_only_reduces_previous_lots(self, sale_mode, sold, expected):
        old = {"type": "buy", "date": "2025-09-15", "shares": "100"}
        buy = {"type": "buy", "date": "2025-11-10", "shares": "100"}
        sell = {"type": "sell", "date": buy["date"], "shares": sold}
        item = {"shares": D("200") - D(sold), "history": [old, buy]}
        if sale_mode == "pending":
            item["pending_sells"] = [{"sell_date": buy["date"], "sell_shares": sold}]
        else:
            item["history"].insert(1 if sale_mode == "sell_first" else 2, sell)
        assert fund_ops._dividend_lots(item) == expected

    def test_same_day_unexplained_sale_has_no_dividend_lots(self):
        item = {"shares": D("15"), "history": [
            {"type": "buy", "date": "2025-09-15", "shares": "100"},
            {"type": "buy", "date": "2025-11-10", "shares": "20"},
            {"type": "sell", "date": "2025-11-10", "shares": "105"},
        ]}
        assert fund_ops._dividend_lots(item) == []

    @pytest.mark.parametrize("sale_date", ["2025-09-15", "2025-10-13"])
    def test_old_clearance_without_same_day_new_purchase(self, sale_date):
        item = {"shares": D("5"), "history": [
            {"type": "buy", "src": "opening", "date": "2025-09-15", "shares": "100"},
            {"type": "sell", "date": sale_date, "shares": "105"},
            {"type": "buy", "date": "2025-11-10", "shares": "10"},
        ]}
        assert fund_ops._dividend_lots(item) == [("2025-11-10", D("10"))]

    def test_repeated_partial_sells_compound(self):
        item = {"code": "000002", "shares": D("330"), "created": "2025-09-15", "history": [
            {"type": "buy", "date": "2025-09-15", "shares": "1000"},
            {"type": "sell", "date": "2025-10-12", "shares": "500"},      # 第一批剩 500
            {"type": "buy", "date": "2025-11-09", "shares": "100"},
            {"type": "sell", "date": "2025-12-10", "shares": "270"},      # 600 → 330:两批各乘 0.55
        ]}
        assert fund_ops._dividend_lots(item) == [("2025-09-15", D("275")), ("2025-11-09", D("55"))]

    def test_weights_for_the_gap_trigger_are_unchanged(self):
        """`_collect_buy_dates`(累计净值差触发与覆盖率分母)仍是买入时的整批份额,本次只改分红批次。"""
        item, _cache = _sold_then_rebought("2025-10-21")
        assert fund_ops._collect_buy_dates(item) == [("2025-09-15", D("1000")), ("2026-02-09", D("1000"))]

    def test_inconsistent_history_is_not_scaled(self):
        item = {"code": "000002", "shares": D("10"), "created": "2025-09-11", "history": [
            {"type": "buy", "date": "2025-09-12", "shares": "50"},
            {"type": "buy", "date": "2025-11-09", "shares": "30"},
        ]}
        tl = fund_ops._share_timeline(item)
        assert tl.consistent is False
        assert tl.collected_remaining == [D("50"), D("30")]


class TestRecordsTail:
    """Review R1 / R2 / R3 P2:记录末日早于当前官净日时这段尾巴无从核对，一律按缺记录。

    累计净值差不能证明尾巴里没有事件：份额折算基金净值上涨会把差值往下拉，逐日容差也可能把小幅
    波动的折算基金误判为标准口径(R3)。"""

    def _calc(self, records):
        item, cache = _opening_fund(src="pending")
        cache["991801"]["div_events"] = records
        cost = item["total_cost"] / item["shares"]
        return _calc_holding_pnl(D("2.4"), cost, cache["991801"]["actual"], item, cache)

    _EVENTS = [["2024-09-19", "cash", "1.0"], ["2025-01-21", "cash", "0.12"],
               ["2025-04-30", "cash", "0.23"], ["2025-08-05", "cash", "0.35"]]

    def test_records_short_of_nav_date_are_records_missing(self):
        got = self._calc(_records_cache("991801", self._EVENTS, start="2024-06-27", end="2026-07-04"))
        assert got.method == PNL_METHOD_COST_BASED and got.fallback_reason == PNL_REASON_DIVIDEND_RECORDS_MISSING

    def test_full_history_short_of_nav_date_is_still_missing(self):
        item, cache = _converted_fund()
        cache["991802"]["div_events"] = _records_cache("991802", [], start="2019-09-12", end="2026-07-07",
                                                       full=True)
        got = _calc_holding_pnl(D("1.20"), D("1.3832"), cache["991802"]["actual"], item, cache)
        assert got.fallback_reason == PNL_REASON_DIVIDEND_RECORDS_MISSING

    def test_records_reaching_nav_date_need_no_baseline(self):
        got = self._calc(_records_cache("991801", self._EVENTS, start="2024-06-27", end="2026-07-07"))
        assert got.method == PNL_METHOD_DIVIDEND_ADJUSTED


class TestShareTimelineStarts:
    def test_starts_follow_sort_and_clearance(self):
        item = {"code": "000001", "shares": D("30"), "created": "2025-09-11", "history": [
            {"type": "buy", "date": "2025-11-09", "shares": "30"},
            {"type": "buy", "date": "2025-09-12", "shares": "50"},
            {"type": "sell", "date": "2025-10-12", "shares": "50"},     # 清仓点
        ]}
        tl = fund_ops._share_timeline(item)
        assert tl.collected == [("2025-11-09", D("30"))]
        assert tl.collected_div_starts == ["2025-11-09"]
        assert tl.collected_remaining == [D("30")]                      # 清仓点之前的批次随清仓出清

    def test_inconsistent_history_keeps_buy_order(self):
        item = {"code": "000001", "shares": D("10"), "created": "2025-09-11", "history": [
            {"type": "buy", "date": "2025-11-09", "shares": "30", "src": "opening"},
            {"type": "buy", "date": "2025-09-12", "shares": "50"},
        ]}
        tl = fund_ops._share_timeline(item)
        assert tl.consistent is False
        assert tl.collected_div_starts == ["2025-11-09", "2025-09-12"]

    def test_synthetic_lot_uses_created(self):
        tl = fund_ops._share_timeline({"code": "000001", "shares": D("10"), "created": "2025-09-11", "history": []})
        assert tl.collected_div_starts == ["2025-09-11"]
        assert tl.collected_remaining == [D("10")]


class TestNeedAndFetch:
    def test_need_modes(self):
        item, cache = _converted_fund()
        assert fund_ops._collect_div_events_need([item], cache) == [
            ("991802", "deep", "2026-03-10", None, "2026-07-08")]
        cache["991802"]["div_events"] = _records_cache("991802", [], start="2026-03-10", end="2026-07-07")
        assert fund_ops._collect_div_events_need([item], cache) == [
            ("991802", "incremental", "2026-03-10", "2026-07-07", "2026-07-08")]
        cache["991802"]["div_events"]["to"] = "2026-07-08"
        assert fund_ops._collect_div_events_need([item], cache) == []

    def test_no_gap_signal_means_no_request(self):
        item, cache = _converted_fund()
        cache["991802"]["actual"]["ljjz"] = "2.20"      # 累计净值差没有变大
        assert fund_ops._collect_div_events_need([item], cache) == []

    def test_deep_fetch_and_coverage(self, monkeypatch):
        calls = []

        def fake(code, **kwargs):
            calls.append(kwargs["max_pages"])
            return [_rec("2026-07-08"), _rec("2026-03-10"), _rec("2026-03-09")]
        monkeypatch.setattr(fund_ops.FETCHER, "get_nav_full", fake)
        out = fund_ops._fetch_div_events_network([("991802", "deep", "2026-03-10", None, "2026-07-08")])
        mode, parsed = out["991802"]
        assert mode == "deep" and parsed.full is True and parsed.end == "2026-07-08"
        assert calls and calls[0] >= 2

    def test_incremental_without_overlap_escalates_to_deep(self, monkeypatch):
        pages = []

        def fake(code, **kwargs):
            pages.append(kwargs["max_pages"])
            if kwargs["max_pages"] == fund_ops._DIV_EVENTS_INCREMENTAL_PAGES:
                # 整两页(非全部历史),最早一天晚于已缓存末日 08-01:中间可能漏事件
                first = date(2026, 9, 19)
                return [_rec((first + timedelta(days=i)).isoformat()) for i in range(40)]
            return [_rec("2026-07-08"), _rec("2026-03-10")]
        monkeypatch.setattr(fund_ops.FETCHER, "get_nav_full", fake)
        out = fund_ops._fetch_div_events_network([("991802", "incremental", "2026-03-10", "2026-04-11", "2026-07-08")])
        assert out["991802"][0] == "deep" and len(pages) == 2

    def test_incremental_skips_process_cache(self, monkeypatch):
        seen = []

        def fake(code, **kwargs):
            seen.append(kwargs)
            return [_rec("2026-07-08"), _rec("2026-06-30")]
        monkeypatch.setattr(fund_ops.FETCHER, "get_nav_full", fake)
        out = fund_ops._fetch_div_events_network([("991802", "incremental", "2026-03-10", "2026-06-30", "2026-07-08")])
        assert out["991802"][0] == "incremental"
        assert seen[0]["skip_cache_read"] is True and seen[0]["cache_result"] is False

    @staticmethod
    def _fake_clock(monkeypatch, costs):
        """假时钟:每次调 get_nav_full 按 costs[code] 推进秒数后返回(失败 [] / 成功记录)。"""
        now = [1000.0]
        monkeypatch.setattr(fund_ops.time, "monotonic", lambda: now[0])

        def fake(code, **kwargs):
            seconds, records = costs[code]
            now[0] += seconds
            return records
        monkeypatch.setattr(fund_ops.FETCHER, "get_nav_full", fake)
        return now

    def test_slow_fund_hits_own_limit_and_backs_off_others_still_fetched(self, monkeypatch):
        # Review R2 P2:慢基金不能每轮占满整批预算、让后面的基金永远轮不到
        good = [_rec("2026-07-08"), _rec("2026-03-09")]
        now = self._fake_clock(monkeypatch, {"SLOW01": (fund_ops._DIV_EVENTS_FUND_BUDGET_SEC, []),
                                             "991802": (1.0, good)})
        out = fund_ops._fetch_div_events_network([("SLOW01", "deep", "2026-03-10", None, "2026-07-08"),
                                                 ("991802", "deep", "2026-03-10", None, "2026-07-08")])
        assert set(out) == {"991802"}
        assert fund_ops._DIV_EVENTS_RETRY_AFTER["SLOW01"] > now[0]          # 超自己的时限:按失败退避

    def test_batch_budget_cut_does_not_back_off(self, monkeypatch):
        # Review R1 P2:前面基金用掉整批预算后被截断 / 没轮到的基金不算失败，下一轮照常取
        monkeypatch.setattr(fund_ops, "_DIV_EVENTS_BUDGET_SEC", fund_ops._DIV_EVENTS_FUND_BUDGET_SEC + 2)
        self._fake_clock(monkeypatch, {"A00001": (fund_ops._DIV_EVENTS_FUND_BUDGET_SEC, []),
                                       "B00002": (5.0, []), "C00003": (1.0, [])})
        need = [(code, "deep", "2026-03-10", None, "2026-07-08") for code in ("A00001", "B00002", "C00003")]
        assert fund_ops._fetch_div_events_network(need) == {}
        assert set(fund_ops._DIV_EVENTS_RETRY_AFTER) == {"A00001"}

    def test_failure_and_lag_back_off(self, monkeypatch):
        item, cache = _converted_fund()
        monkeypatch.setattr(fund_ops.FETCHER, "get_nav_full", lambda code, **kw: [])
        need = fund_ops._collect_div_events_need([item], cache)
        assert fund_ops._fetch_div_events_network(need) == {}
        assert fund_ops._collect_div_events_need([item], cache) == []          # 退避期内不再取
        fund_ops._reset_div_events_retry()
        monkeypatch.setattr(fund_ops.FETCHER, "get_nav_full",
                            lambda code, **kw: [_rec("2026-07-07"), _rec("2026-03-09")])
        out = fund_ops._fetch_div_events_network(fund_ops._collect_div_events_need([item], cache))
        assert out["991802"][1].end == "2026-07-07"                            # 进度照样落
        assert fund_ops._collect_div_events_need([item], cache) == []          # lsjz 未到官净日:退避

    def test_cache_only_raises(self, monkeypatch):
        from web import cache_only
        with cache_only.cache_only_reads(), pytest.raises(cache_only.CacheOnlyMiss):
            fund_ops._fetch_div_events_network([("991802", "deep", "2026-03-10", None, "2026-07-08")])


class TestApply:
    def test_incremental_merges_onto_fresh(self):
        cache = {"991802": {"div_events": _records_cache("991802", [], start="2026-03-10", end="2026-06-30")}}
        new = dividend_events.DividendEvents("2026-05-31", "2026-07-08", False,
                                             (("2026-07-01", "cash", D("0.1")),))
        assert fund_ops._apply_div_events_to_cache(cache, {"991802": ("incremental", new)}) is True
        stored = cache["991802"]["div_events"]
        assert stored["from"] == "2026-03-10" and stored["to"] == "2026-07-08"
        assert stored["events"] == [["2026-07-01", "cash", "0.1"]]
        assert fund_ops._apply_div_events_to_cache(cache, {"991802": ("incremental", new)}) is False

    def test_incremental_without_fresh_entry_is_skipped(self):
        cache = {"991802": {}}
        new = dividend_events.DividendEvents("2026-05-31", "2026-07-08", False, ())
        assert fund_ops._apply_div_events_to_cache(cache, {"991802": ("incremental", new)}) is False
        assert fund_ops._apply_div_events_to_cache({"991802": "junk"}, {"991802": ("deep", new)}) is False

    def test_deep_not_joining_newer_cache_keeps_cache(self):
        # Review R1 P2:深取段与更新的缓存不相接时，不能拿旧段覆盖更新的缓存
        current = _records_cache("991802", [["2026-07-09", "cash", "0.2"]], start="2026-07-05", end="2026-07-09")
        cache = {"991802": {"div_events": current}}
        deep = dividend_events.DividendEvents("2026-03-10", "2026-07-04", False, ())
        assert fund_ops._apply_div_events_to_cache(cache, {"991802": ("deep", deep)}) is False
        assert cache["991802"]["div_events"] == current

    def test_deep_keeps_newer_tail_from_fresh(self):
        cache = {"991802": {"div_events": _records_cache(
            "991802", [["2026-07-09", "cash", "0.2"]], start="2026-06-11", end="2026-07-09")}}
        deep = dividend_events.DividendEvents("2026-03-10", "2026-07-08", False, ())
        fund_ops._apply_div_events_to_cache(cache, {"991802": ("deep", deep)})
        stored = cache["991802"]["div_events"]
        assert (stored["from"], stored["to"]) == ("2026-03-10", "2026-07-09")
        assert stored["events"] == [["2026-07-09", "cash", "0.2"]]


class TestPersistence:
    @pytest.fixture
    def tmp_all(self, monkeypatch, tmp_path):
        monkeypatch.setattr(config, "DATA_DIR", tmp_path)
        monkeypatch.setattr(config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
        monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
        return tmp_path

    def test_div_events_written_to_user_cache_not_global(self, tmp_all):
        s = UserStore("alice")
        fund_list = [{"code": "005827", "name": "x", "shares": "10", "cost": "1.0", "total_cost": "10.00",
                      "history": [{"type": "buy", "date": "2025-09-15", "shares": "10"}]}]
        with s.lock:
            s.save_funds(fund_list)
        fund_list = s.load_funds()
        with config.CACHE_LOCK:
            cache = config.load_cache()
            cache.setdefault("005827", {})["actual"] = {"date": "2026-07-08", "nav": "1.0", "ljjz": "1.2"}
            config.save_cache(cache)
        parsed = dividend_events.DividendEvents("2025-09-15", "2026-07-08", False,
                                                (("2025-11-10", "cash", D("0.1")),))
        with config.CACHE_LOCK:
            view = fund_ops._prefetch_buy_ljjz_locked(fund_list, {}, store=s,
                                                      fetched_events={"005827": ("deep", parsed)})
        assert view["005827"]["div_events"]["events"] == [["2025-11-10", "cash", "0.1"]]
        assert s.load_user_cache()["005827"]["div_events"]["to"] == "2026-07-08"
        assert "div_events" not in config.read_cache_at(config.CACHE_FILE).get("005827", {})

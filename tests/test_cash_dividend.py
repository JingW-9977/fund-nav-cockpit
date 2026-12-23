"""用虚构申购与现金分红验证持有收益的分子、原始投入和截至日。"""
from contextlib import ExitStack
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from core import funds_schema
from tests.store_helpers import FakeStore
from web import fund_ops
from web.fund_ops import (
    CASH_DIVIDEND_INVALID,
    PNL_METHOD_RECORDED_DIVIDEND,
    PNL_METHOD_UNAVAILABLE,
    PNL_REASON_CASH_DIVIDEND_INVALID,
    PNL_REASON_DIVIDEND_RECORDS_MISSING,
    PNL_REASON_NO_BUY_RECORDS,
    PNL_REASON_SHARE_CONVERSION,
    RecordedCashDividend,
    _calc_holding_pnl,
    recorded_cash_dividend,
    sell_fund,
)
from web.schemas import FundUpdatePayload
from web.services.fund_service import update_fund_entry

D = Decimal


@pytest.fixture(autouse=True)
def _reset_retry():
    fund_ops._reset_div_events_retry()
    yield
    fund_ops._reset_div_events_retry()


def _records(events, *, start="2024-06-27", end="2026-07-07"):
    return {"from": start, "to": end, "full": False,
            "events": [[day, kind, value] for day, kind, value in events]}


def _dividend_fixture(act_date="2026-07-07"):

    history = [{"type": "buy", "date": "2024-06-27", "shares": "1450.25", "nav": "2.0000", "src": "opening"},
               {"type": "buy", "date": "2026-02-05", "shares": "150.50", "nav": "2.1000", "src": "dca"}]
    item = {"code": "991801", "name": "示例海外指数", "shares": D("1600.75"), "cost": D("2.0515"),
            "total_cost": D("3284.00"), "created": "2024-06-27", "history": history,
            "cash_dividend": "82.50000000", "cash_dividend_date": "2026-07-08"}
    cache = {"991801": {
        "actual": {"date": act_date, "nav": "2.4000", "ljjz": "4.1000"},
        "buy_ljjz_map": {"2024-06-27": {"ljjz": "2.0000", "dwjz": "2.0000"},
                         "2026-02-05": {"ljjz": "3.8000", "dwjz": "2.1000"}},
        "div_events": _records([["2024-09-19", "cash", "1.0"], ["2025-01-21", "cash", "0.12"],
                                ["2025-04-30", "cash", "0.23"], ["2025-08-05", "cash", "0.35"]]),
    }}
    return item, cache


def _calc(item, cache, nav="2.4000"):
    cost = item["total_cost"] / item["shares"]
    return _calc_holding_pnl(D(nav), cost, cache[item["code"]]["actual"], item, cache)


class TestRecordedField:
    def test_absent_is_none(self):
        assert recorded_cash_dividend({"code": "000001"}) is None

    def test_valid_and_legacy_date(self):
        assert recorded_cash_dividend({"cash_dividend": "12.5", "cash_dividend_date": "2026-07-08"}) == \
            RecordedCashDividend(D("12.5"), "2026-07-08")
        assert recorded_cash_dividend({"cash_dividend": D("0"), "cash_dividend_date": "20260708"}) == \
            RecordedCashDividend(D("0"), "2026-07-08")

    @pytest.mark.parametrize("item", [
        {"cash_dividend": "12.5"},                                        # 只有金额
        {"cash_dividend_date": "2026-07-08"},                             # 只有日期
        {"cash_dividend": "-1", "cash_dividend_date": "2026-07-08"},      # 负数
        {"cash_dividend": "abc", "cash_dividend_date": "2026-07-08"},
        {"cash_dividend": None, "cash_dividend_date": "2026-07-08"},
        {"cash_dividend": "1", "cash_dividend_date": 20260708},           # 整数日期
        {"cash_dividend": "1", "cash_dividend_date": "2026-13-01"},
    ])
    def test_half_or_dirty_is_invalid(self, item):
        assert recorded_cash_dividend(item) is CASH_DIVIDEND_INVALID


class TestHoldingPnl:
    def test_991801_uses_original_investment(self):
        item, cache = _dividend_fixture()
        got = _calc(item, cache)
        assert got.method == PNL_METHOD_RECORDED_DIVIDEND and got.fallback_reason is None
        pnl = D("1600.75") * D("2.4000") + D("82.50") - D("3284.00")
        assert got.rate == pytest.approx(float(pnl / D("3284.00") * 100))
        assert round(got.rate * 3284 / 100, 2) == pytest.approx(float(pnl.quantize(D("0.01"))))
        assert round(got.rate, 2) == pytest.approx(19.50)
        # 截至日不晚于当前官净日之前不取记录(不看累计净值差)
        assert not fund_ops._needs_dividend_records(item, cache)

    def test_zero_recorded_dividend_ignores_records_before_as_of(self):
        item, cache = _dividend_fixture()
        item["cash_dividend"] = "0"
        item["total_cost"] = D("3201.50")
        got = _calc(item, cache)
        assert got.method == PNL_METHOD_RECORDED_DIVIDEND and got.fallback_reason is None
        assert got.rate == pytest.approx(float((D("1600.75") * D("2.4") - D("3201.50")) / D("3201.50") * 100))

    def test_dividend_after_as_of_comes_from_records(self):
        item, cache = _dividend_fixture(act_date="2026-08-11")
        item["cash_dividend_date"] = "2026-06-30"
        cache["991801"]["div_events"] = _records(
            [["2025-08-05", "cash", "0.9"], ["2026-06-30", "cash", "9"], ["2026-07-21", "cash", "0.5"]],
            end="2026-08-11")
        assert fund_ops._needs_dividend_records(item, cache)
        assert fund_ops._dividend_lots(item, since="2026-06-30") == [("2026-06-30", D("1450.25")),
                                                                     ("2026-06-30", D("150.50"))]
        got = _calc(item, cache)
        assert got.method == PNL_METHOD_RECORDED_DIVIDEND and got.fallback_reason is None
        # 截至日当天的分红已包含在填写值内，只追加之后的每份分红。
        pnl = D("1600.75") * (D("2.4") + D("0.5")) + D("82.50") - D("3284.00")
        assert got.rate == pytest.approx(float(pnl / D("3284.00") * 100))
        # Review R1 P1:计入的分红合计随行透出(填写值 + 截至日后官方记录),调整弹窗据此回填
        assert got.dividend_counted == D("82.50") + D("0.5") * D("1600.75")
        out = fund_ops.normalize_fund(item, cache)
        assert out["cash_dividend_counted"] == D("882.875")
        assert out["holding_pnl_amount"] == "1440.68"  # 含截至日后的分红，1440.675 元
        assert out["cash_dividend"] == D("82.50")
        # 合计的截止日应为当前官方净值日。
        assert out["cash_dividend_counted_date"] == "2026-08-11"

    def test_lot_bought_after_as_of_starts_on_its_buy_date(self):
        item, cache = _dividend_fixture(act_date="2026-08-11")
        item["cash_dividend_date"] = "2025-09-11"
        assert fund_ops._dividend_lots(item, since="2025-09-11") == [("2026-02-05", D("1450.25")),
                                                                     ("2026-02-05", D("150.50"))]
        cache["991801"]["div_events"] = _records([["2025-11-10", "cash", "1"]], end="2026-08-11")
        got = _calc(item, cache)
        pnl = D("1600.75") * D("2.4") + D("82.50") - D("3284.00")       # 示例日 分红早于两批起算日
        assert got.rate == pytest.approx(float(pnl / D("3284.00") * 100))

    def test_counted_equals_recorded_without_later_records(self):
        item, cache = _dividend_fixture()
        got = _calc(item, cache)
        assert got.dividend_counted == D("82.50")
        assert got.dividend_counted_date == "2026-07-08"
        item2, cache2 = _dividend_fixture(act_date="2026-08-11")
        cache2["991801"]["div_events"] = _records([], end="2026-07-31")    # 记录没到官净日：只核到截至日
        got2 = _calc(item2, cache2)
        assert (got2.dividend_counted, got2.dividend_counted_date) == (D("82.50"), "2026-07-08")
        plain = {"code": "000001", "shares": D("10"), "total_cost": D("10"), "created": "2025-09-11", "history": []}
        out = fund_ops.normalize_fund(plain, {"000001": {"actual": {"date": "2026-07-07", "nav": "1.0"}}})
        assert out["cash_dividend_counted"] is None

    def test_missing_records_after_as_of_keep_recorded_amount(self):
        item, cache = _dividend_fixture(act_date="2026-08-11")
        cache["991801"]["div_events"] = _records([], end="2026-07-31")       # 没到当前官净日
        got = _calc(item, cache)
        assert got.method == PNL_METHOD_RECORDED_DIVIDEND
        assert got.fallback_reason == PNL_REASON_DIVIDEND_RECORDS_MISSING
        pnl = D("1600.75") * D("2.4") + D("82.50") - D("3284.00")
        assert got.rate == pytest.approx(float(pnl / D("3284.00") * 100))
        del cache["991801"]["div_events"]
        assert _calc(item, cache).fallback_reason == PNL_REASON_DIVIDEND_RECORDS_MISSING

    def test_conversion_after_as_of_is_reported(self):
        item, cache = _dividend_fixture(act_date="2026-08-11")
        cache["991801"]["div_events"] = _records([["2026-07-16", "conversion", "2"],
                                                  ["2026-07-21", "cash", "0.5"]], end="2026-08-11")
        got = _calc(item, cache)
        assert got.method == PNL_METHOD_RECORDED_DIVIDEND and got.fallback_reason == PNL_REASON_SHARE_CONVERSION
        pnl = D("1600.75") * D("2.4") + D("82.50") - D("3284.00")
        assert got.rate == pytest.approx(float(pnl / D("3284.00") * 100))

    def test_dirty_history_after_as_of_is_no_buy_records(self):
        item, cache = _dividend_fixture(act_date="2026-08-11")
        item["history"].append({"type": "buy", "date": "2026-07-12", "shares": "bad"})
        got = _calc(item, cache)
        assert got.method == PNL_METHOD_RECORDED_DIVIDEND and got.fallback_reason == PNL_REASON_NO_BUY_RECORDS

    def test_invalid_field_is_unavailable(self):
        item, cache = _dividend_fixture()
        del item["cash_dividend_date"]
        got = _calc(item, cache)
        assert got.method == PNL_METHOD_UNAVAILABLE and got.fallback_reason == PNL_REASON_CASH_DIVIDEND_INVALID
        assert not fund_ops._needs_dividend_records(item, cache)

    def test_need_starts_from_as_of(self):
        item, cache = _dividend_fixture(act_date="2026-08-11")
        del cache["991801"]["div_events"]
        assert fund_ops._collect_div_events_need([item], cache) == [
            ("991801", "deep", "2026-07-08", None, "2026-08-11")]

    def test_row_fields_exposed(self):
        item, cache = _dividend_fixture()
        out = fund_ops.normalize_fund(item, cache)
        assert out["cash_dividend"] == D("82.50") and out["cash_dividend_date"] == "2026-07-08"
        assert out["pnl_method"] == PNL_METHOD_RECORDED_DIVIDEND
        item["cash_dividend"] = "bad"
        out = fund_ops.normalize_fund(item, cache)
        assert out["cash_dividend"] is None and out["cash_dividend_date"] is None
        assert out["pnl_fallback_reason"] == PNL_REASON_CASH_DIVIDEND_INVALID


def _sell_item(**extra):
    return {"code": "100001", "name": "测试", "shares": D("1000"), "cost": D("2.0"),
            "total_cost": D("2000"), "created": "2023-09-11", "history": [], **extra}


class TestSell:
    def _payload(self, **kw):
        base = dict(all=False, percent=None, shares=None, nav=D("3.0"), date="2023-10-12",
                    redeem_fee_rate=D("0"))
        base.update(kw)
        return SimpleNamespace(**base)

    def test_partial_sell_scales_recorded_dividend(self):
        item = _sell_item(cash_dividend="300", cash_dividend_date="2023-09-30")
        sell_fund(item, self._payload(shares=D("250")))
        assert item["cash_dividend"] == D("225.00000000")
        assert item["total_cost"] == D("1500")
        row = fund_ops.normalize_fund(item, {"100001": {"actual": {"nav": "2.0001", "date": "2023-10-12"}}})
        assert D(row["holding_pnl_cash_adjustment"]) == D("225")
        assert row["holding_pnl_amount"] == "225.08"  # 仅剩余 750 份，含按比例缩减的分红
        assert item["cash_dividend_date"] == "2023-09-30"

    def test_pending_partial_sell_scales_too(self):
        item = _sell_item(cash_dividend="300", cash_dividend_date="2023-09-30")
        result = sell_fund(item, self._payload(shares=D("400"), nav=None))
        assert result["pending"] is True
        assert item["cash_dividend"] == D("180.00000000")

    @pytest.mark.parametrize("nav", [D("3.0"), None])
    def test_clear_removes_recorded_dividend(self, nav):
        item = _sell_item(cash_dividend="300", cash_dividend_date="2023-09-30")
        sell_fund(item, self._payload(all=True, nav=nav))
        assert "cash_dividend" not in item and "cash_dividend_date" not in item

    def test_invalid_blocks_partial_sell_before_mutation(self):
        item = _sell_item(cash_dividend="300")
        with pytest.raises(HTTPException) as exc:
            sell_fund(item, self._payload(shares=D("250")))
        assert exc.value.status_code == 409
        assert item["shares"] == D("1000") and "history" in item and item["history"] == []

    def test_unfilled_untouched(self):
        item = _sell_item()
        sell_fund(item, self._payload(shares=D("250")))
        assert "cash_dividend" not in item


class TestUpdatePayload:
    def test_valid(self):
        p = FundUpdatePayload(cash_dividend={"amount": "82.50", "date": "2026-07-08"})
        assert p.cash_dividend == {"amount": D("82.50000000"), "date": "2026-07-08"}
        assert FundUpdatePayload(cash_dividend={}).cash_dividend == {}

    @pytest.mark.parametrize("raw", [
        {"amount": "-1", "date": "2026-07-08"},
        {"amount": "abc", "date": "2026-07-08"},
        {"amount": 12.5, "date": "2026-07-08"},             # 二进制浮点
        {"amount": "1", "date": "2999-01-01"},              # 未来日期
        {"amount": "1", "date": "20260708"},
        {"amount": "1"},
        {"amount": "1", "date": "2026-07-08", "x": 1},
        "82.50",
    ])
    def test_invalid(self, raw):
        with pytest.raises(ValidationError):
            FundUpdatePayload(cash_dividend=raw)


class TestExpectedHolding:
    """v1.14.2:调整持仓的写入前提 —— 请求折算所依据的持仓与盘上不一致即 409,不做任何修改。"""

    def _update(self, item, payload):
        store = FakeStore()
        store.funds = [item]
        with ExitStack() as stack:
            save = stack.enter_context(patch.object(store, "save_funds"))
            stack.enter_context(patch("web.services.fund_service.invalidate_read_cache"))
            stack.enter_context(patch("web.services.fund_service.invalidate_today_snapshot"))
            stack.enter_context(patch("web.services.fund_service.normalize_fund", side_effect=lambda it, **kw: it))
            stack.enter_context(patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"))
            stack.enter_context(patch("web.services.fund_service._keep_pages_after_soft_write"))
            try:
                update_fund_entry(item["code"], payload, store=store)
            finally:
                self.saved = save.called

    def test_matching_basis_is_written(self):
        item = _sell_item(total_cost=D("4323.57884175"), cash_dividend=D("300.00"),
                          cash_dividend_date="2023-09-30")
        # 依据按 JSON 数字下发后的写法送回:尾零、精度写法不同不算变化
        self._update(item, FundUpdatePayload(shares="1200", total_cost="36000", expected={
            "shares": "1000", "total_cost": "4323.57884175", "cash_dividend": "300",
            "cash_dividend_date": "2023-09-30"}))
        assert item["shares"] == D("1200.00") and item["total_cost"] == D("36000")
        assert self.saved is True

    @pytest.mark.parametrize("expected", [
        {"shares": "900", "total_cost": "2000"},                        # 别处卖出 / 买入改了份额
        {"shares": "1000", "total_cost": "1800"},                       # 定投落账改了总成本
        {"shares": "1000", "total_cost": "2000", "cash_dividend": "300", "cash_dividend_date": "2023-09-30"},
        {"shares": "1000", "total_cost": "2000", "cash_dividend": None, "cash_dividend_date": "2023-09-30"},
    ], ids=["shares", "total-cost", "dividend-added-in-basis", "dividend-date-only"])
    def test_stale_basis_is_rejected_without_touching_the_holding(self, expected):
        item = _sell_item()
        before = dict(item)
        with pytest.raises(HTTPException) as exc:
            self._update(item, FundUpdatePayload(shares="1200", total_cost="2400", name="改名", expected=expected))
        assert exc.value.status_code == 409 and "持仓已在别处变化" in exc.value.detail
        assert item == before and self.saved is False

    def test_stale_recorded_dividend_is_rejected(self):
        item = _sell_item(cash_dividend=D("250.00"), cash_dividend_date="2023-09-30")   # 盘上已被部分卖出缩减
        with pytest.raises(HTTPException) as exc:
            self._update(item, FundUpdatePayload(shares="1000", total_cost="2100", expected={
                "shares": "1000", "total_cost": "2000", "cash_dividend": "300",
                "cash_dividend_date": "2023-09-30"}))
        assert exc.value.status_code == 409
        assert item["total_cost"] == D("2000") and item["cash_dividend"] == D("250.00")

    def test_stored_date_in_legacy_form_matches_the_normalized_date_the_client_was_given(self):
        """持仓行下发的截至日是规范化过的;盘上是 `20230930`(备份恢复 / 手改)时不能每次保存都 409。"""
        item = _sell_item(cash_dividend=D("300.00"), cash_dividend_date="20230930")
        self._update(item, FundUpdatePayload(shares="1000", total_cost="2100", expected={
            "shares": "1000", "total_cost": "2000", "cash_dividend": "300", "cash_dividend_date": "2023-09-30"}))
        assert item["total_cost"] == D("2100") and self.saved is True

    def test_invalid_recorded_dividend_is_seen_as_not_filled(self):
        """资料异常(只有金额、没有截至日)的行下发的两个字段都是 null:依据带 null 也能保存、重填。"""
        item = _sell_item(cash_dividend=D("300.00"))
        self._update(item, FundUpdatePayload(
            shares="1000", total_cost="2300", cash_dividend={"amount": "300", "date": "2023-09-30"},
            expected={"shares": "1000", "total_cost": "2000", "cash_dividend": None, "cash_dividend_date": None}))
        assert item["cash_dividend_date"] == "2023-09-30" and self.saved is True

    def test_dirty_stored_shares_never_match(self):
        item = _sell_item(shares="坏值")
        with pytest.raises(HTTPException) as exc:
            self._update(item, FundUpdatePayload(total_cost="2100", expected={"shares": "1000"}))
        assert exc.value.status_code == 409

    @pytest.mark.parametrize("row", [
        {"shares": D("0"), "cost": D("0"), "total_cost": D("0")},
        {"shares": "0", "cost": "0"},
        {"shares": None},                      # 没有份额字段 / 显式 null:从没有过持仓
        {"shares": "坏值", "cost": "0"},         # 读不出的脏值:页面同样显示为没有持仓,录入是它的修复入口
        {"shares": "-5"},
    ])
    def test_entering_a_holding_checks_that_the_row_still_has_none(self, row):
        """v1.15.5:录入持仓(原来没有持仓的行)带依据 {shares: 0} —— 盘上仍没有持仓才写。"""
        item = {"code": "100001", "name": "测试", "created": "2023-09-11", "history": [],
                **{k: v for k, v in row.items() if v is not None}}
        self._update(item, FundUpdatePayload(shares="1200", total_cost="2400", expected={"shares": "0"}))
        assert item["shares"] == D("1200.00") and self.saved is True

    def test_entering_a_holding_is_rejected_when_one_was_created_elsewhere(self):
        item = _sell_item()                    # 编辑期间别处已建了持仓(1000 份)
        with pytest.raises(HTTPException) as exc:
            self._update(item, FundUpdatePayload(shares="1200", total_cost="2400", expected={"shares": "0"}))
        assert exc.value.status_code == 409 and item["shares"] == D("1000") and self.saved is False

    UNREADABLE_COST = {"shares": "1000", "total_cost": None}      # 依据:有 1000 份、总成本读不出

    @pytest.mark.parametrize("stored", ["坏值", D("0"), "0", None])
    def test_unreadable_cost_basis_lets_the_cost_be_fixed(self, stored):
        """v1.15.5(Review P2):有份额但总成本读不出的行可以在弹窗里补正 —— 盘上仍没有可用的正总成本、份额没变就写。"""
        item = _sell_item(total_cost=stored)
        if stored is None:
            del item["total_cost"]
        self._update(item, FundUpdatePayload(shares="1000", total_cost="2400", expected=self.UNREADABLE_COST))
        assert item["total_cost"] == D("2400") and self.saved is True

    def test_unreadable_cost_basis_is_rejected_once_the_cost_was_fixed_elsewhere(self):
        """v1.15.5(第二轮 Review P1):打开时成本缺失,另一设备已补成 2000;这里再提交 1000 不能覆盖它。"""
        item = _sell_item()                                    # 盘上已是 1000 份、总成本 2000
        with pytest.raises(HTTPException) as exc:
            self._update(item, FundUpdatePayload(shares="1000", total_cost="1000", expected=self.UNREADABLE_COST))
        assert exc.value.status_code == 409 and item["total_cost"] == D("2000") and self.saved is False

    def test_unreadable_cost_basis_still_checks_the_shares(self):
        item = _sell_item(total_cost="坏值")
        with pytest.raises(HTTPException) as exc:
            self._update(item, FundUpdatePayload(shares="1000", total_cost="2400",
                                                 expected={"shares": "900", "total_cost": None}))
        assert exc.value.status_code == 409 and item["total_cost"] == "坏值" and self.saved is False

    @pytest.mark.parametrize("basis", [
        {"shares": "0.01", "total_cost": "0.0000001"},      # 前端把科学计数展开成普通十进制后的写法
        {"shares": 0.01, "total_cost": 1e-07},              # JSON 数字原样送回
        {"shares": "1E-2", "total_cost": "1e-7"},
    ])
    def test_tiny_but_valid_amounts_match_their_basis(self, basis):
        """v1.15.5(第三轮 Review P2):0.01 份、总成本 0.00000010 —— 很小但合法,依据与盘上一致就写。"""
        item = _sell_item(shares=D("0.01"), total_cost=D("0.00000010"))
        self._update(item, FundUpdatePayload(shares="0.01", total_cost="0.01", expected=basis))
        assert item["total_cost"] == D("0.01") and self.saved is True

    def test_a_tiny_but_valid_cost_is_not_an_unreadable_one(self):
        """同一行若被声明成「总成本读不出」(此前前端认不得 1e-7 时就是这样送的)→ 409:盘上的成本是有效的。"""
        item = _sell_item(shares=D("0.01"), total_cost=D("0.00000010"))
        with pytest.raises(HTTPException) as exc:
            self._update(item, FundUpdatePayload(shares="0.01", total_cost="0.01",
                                                 expected={"shares": "0.01", "total_cost": None}))
        assert exc.value.status_code == 409 and self.saved is False

    def test_null_basis_values_other_than_cost_and_dividend_are_invalid(self):
        assert FundUpdatePayload(expected={"shares": "1", "total_cost": None}).expected == {"shares": D("1"), "total_cost": None}
        with pytest.raises(ValidationError):
            FundUpdatePayload(expected={"shares": None, "total_cost": None})

    def test_without_expected_nothing_is_checked(self):
        item = _sell_item()
        self._update(item, FundUpdatePayload(shares="1200", total_cost="2400"))
        assert item["shares"] == D("1200.00") and self.saved is True

    @pytest.mark.parametrize("raw", [
        {}, [], "x", {"shares": "abc"}, {"shares": "-1"}, {"shares": True}, {"shares": None},
        {"total_cost": "0E-999999999"}, {"cash_dividend_date": "20230930"}, {"shares": "1", "x": 1},
    ])
    def test_malformed_expected_is_a_validation_error(self, raw):
        with pytest.raises(ValidationError):
            FundUpdatePayload(expected=raw)


class TestUpdateEntry:
    def _run(self, item, payload):
        store = FakeStore()
        store.funds = [item]
        with ExitStack() as stack:
            stack.enter_context(patch.object(store, "save_funds"))
            stack.enter_context(patch("web.services.fund_service.invalidate_read_cache"))
            snap = stack.enter_context(patch("web.services.fund_service.invalidate_today_snapshot"))
            stack.enter_context(patch("web.services.fund_service.normalize_fund", side_effect=lambda it, **kw: it))
            inv = stack.enter_context(patch("web.services.fund_service.invalidate_intraday_pnl_snapshot"))
            stack.enter_context(patch("web.services.fund_service._keep_pages_after_soft_write"))
            update_fund_entry(item["code"], payload, store=store)
        return snap, inv

    def test_set_with_shares_and_total_cost(self):
        item = _sell_item()
        snap, inv = self._run(item, FundUpdatePayload(
            shares="1600.75", total_cost="3284.00", cash_dividend={"amount": "82.50", "date": "2026-07-08"}))
        assert item["cash_dividend"] == D("82.50") and item["cash_dividend_date"] == "2026-07-08"
        assert item["total_cost"] == D("3284.00")
        inv.assert_called_once()
        snap.assert_called_once()

    def test_dividend_only_is_money_change(self):
        item = _sell_item()
        with patch("web.services.fund_service._soft_write_token") as soft:
            _snap, inv = self._run(item, FundUpdatePayload(cash_dividend={"amount": "1", "date": "2026-07-08"}))
        soft.assert_not_called()          # 不是只改元信息:首页金额依据硬失效
        inv.assert_called_once()

    def test_clear_with_empty_dict(self):
        item = _sell_item(cash_dividend="1", cash_dividend_date="2026-07-08")
        self._run(item, FundUpdatePayload(cash_dividend={}))
        assert "cash_dividend" not in item and "cash_dividend_date" not in item

    def test_zero_shares_clears(self):
        item = _sell_item(cash_dividend="1", cash_dividend_date="2026-07-08")
        self._run(item, FundUpdatePayload(shares="0", total_cost="0", expected={
            "shares": "1000", "total_cost": "2000", "cash_dividend": "1", "cash_dividend_date": "2026-07-08",
        }))
        assert "cash_dividend" not in item and "cash_dividend_date" not in item

    def test_other_updates_keep_it(self):
        item = _sell_item(cash_dividend="1", cash_dividend_date="2026-07-08")
        self._run(item, FundUpdatePayload(shares="900", total_cost="1800"))
        assert item["cash_dividend"] == "1"

    @pytest.mark.parametrize("payload", [
        FundUpdatePayload(shares="0", total_cost="0", cash_dividend={"amount": "1", "date": "2026-07-08"}),
        FundUpdatePayload(cash_dividend={"amount": "1", "date": "2026-07-08"}),
    ])
    def test_zero_holding_rejected_before_mutation(self, payload):
        item = _sell_item()
        if payload.shares is None:
            item["shares"] = D("0")
            item["total_cost"] = D("0")
        before = dict(item)
        with pytest.raises(HTTPException) as exc:
            self._run(item, payload)
        assert exc.value.status_code == 400
        assert item == before


class TestSnapshotAndCacheKeys:
    """Review R1 P1 / P2:只改已收现金分红也必须让旧 monitor 结果 / 今日快照失配；历史回补计入填写值。"""

    _ROW = {"code": "000001", "name": "甲", "shares": "100", "cost": "1.0", "total_cost": "100",
            "created": "2025-09-11"}

    def test_fingerprints_track_dividend_fields(self):
        from web.services import monitor_service, snapshot_service
        base = dict(self._ROW)
        filled = {**base, "cash_dividend": "20", "cash_dividend_date": "2026-07-08"}
        redated = {**filled, "cash_dividend_date": "2026-07-07"}
        # Review R2 P2:未填写与显式 null(资料异常)口径不同，指纹也要分开
        null_amount = {**base, "cash_dividend": None}
        null_date = {**base, "cash_dividend_date": None}
        null_both = {**base, "cash_dividend": None, "cash_dividend_date": None}
        rewritten = {**filled, "cash_dividend": D("20.00000000")}        # 同值不同写法仍同指纹
        for fp in (snapshot_service._funds_fingerprint, monitor_service._fund_list_key):
            assert len({fp([row]) for row in (base, filled, redated, null_amount, null_date, null_both)}) == 6
            assert fp([rewritten]) == fp([filled])

    def test_backfill_counts_recorded_dividend_from_as_of(self):
        from web.services import snapshot_service as snap
        held = [{**self._ROW, "cash_dividend": "20", "cash_dividend_date": "2026-07-07"}]
        dates = ["2026-07-06", "2026-07-07", "2026-07-08"]
        all_nav = {"000001": dict.fromkeys(dates, 1.0)}
        series = (dates, [1.0, 1.0, 1.0])
        points = {p["date"]: p for p in snap._build_daily_snapshots(held, all_nav, {"000001": series},
                                                                    {"000001": series}, "2026-07-06")}
        assert "2026-07-06" not in points                       # 截至日前收到多少无从还原：不产点
        assert points["2026-07-07"]["pnl_rate"] == pytest.approx(20.0)
        assert points["2026-07-08"]["market_val"] == pytest.approx(100.0)   # 市值不含现金分红
        held[0]["cash_dividend_date"] = 20260707                # 资料异常：整段跳过
        assert snap._build_daily_snapshots(held, all_nav, {"000001": series}, {"000001": series}, "2026-07-06") == []


class TestFundsSchema:
    def _issues(self, row):
        table = funds_schema.validate_rows([{"code": "000001", "name": "X", "shares": "1", "cost": "1",
                                             "total_cost": "1", "created": "2025-09-11", **row}])
        return [i for i in table.issues if "cash_dividend" in i.field]

    def test_valid_pair_has_no_issue(self):
        assert self._issues({"cash_dividend": "1.5", "cash_dividend_date": "2026-07-08"}) == []

    @pytest.mark.parametrize("row", [
        {"cash_dividend": "1.5"},
        {"cash_dividend_date": "2026-07-08"},
        {"cash_dividend": "-1", "cash_dividend_date": "2026-07-08"},
        {"cash_dividend": "1", "cash_dividend_date": "坏"},
        # final_consistency P2:显式 null 与整数日期，运行时判 cash_dividend_invalid,体检也须报错
        {"cash_dividend": None},
        {"cash_dividend": None, "cash_dividend_date": None},
        {"cash_dividend": "1", "cash_dividend_date": None},
        {"cash_dividend": "1", "cash_dividend_date": 20260708},
    ])
    def test_half_or_dirty_reported(self, row):
        assert any(i.severity == funds_schema.SEV_ERROR for i in self._issues(row))
        assert recorded_cash_dividend(row) is CASH_DIVIDEND_INVALID     # 与运行时口径一致

    def test_legacy_string_date_is_usable_both_sides(self):
        row = {"cash_dividend": "1", "cash_dividend_date": "20260708"}
        assert not any(i.severity == funds_schema.SEV_ERROR for i in self._issues(row))
        assert recorded_cash_dividend(row) == RecordedCashDividend(D("1"), "2026-07-08")

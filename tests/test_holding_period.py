"""持有天数按本轮持仓展示；赎回费计费与兜底不受影响。全部为虚构基金与流水。"""
import copy
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from core import redeem_fee
from core.redeem_fee import RedeemSchedule, RedeemTier
from tests.store_helpers import FakeStore
from web import fund_ops
from web.fund_ops import HoldingPeriod, _holding_period, _share_timeline, sell_fund

TODAY = date(2026, 6, 30)
CREATED = "2026-01-01"
OPENING = "opening_shares_inferred"
UNRECONCILED = "transactions_do_not_reconcile"
ROUNDED = "rounding_residue_inferred"
UNORDERED = "same_day_order_unknown"


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr("web.fund_ops.today_bjt", lambda: TODAY)


def buy(day, shares, **extra):
    return {"type": "buy", "date": day, "shares": D(shares), "nav": D("1"), **extra}


def sell(day, shares, **extra):
    return {"type": "sell", "date": day, "shares": D(shares), "nav": D("1"), "pnl": D("0"), **extra}


def queued(day, shares):
    return {"sell_date": day, "sell_shares": D(shares), "old_shares": D(shares), "old_cost": D("1"),
            "is_clear": False, "fee_rate": D("0")}


def item(shares, history=(), *, created=CREATED, code="990801", **extra):
    shares = D(shares)
    return {"code": code, "name": "示例基金", "shares": shares, "cost": D("1"), "total_cost": shares,
            "created": created, "history": list(history), **extra}


@pytest.mark.parametrize("row,start,reason", [
    # 加自选当天写入的 created 早于首次实际买入
    (item("100", [buy("2026-03-02", "100")]), "2026-03-02", None),
    # 分批加仓、部分卖出都保持本轮起算日
    (item("300", [buy("2026-03-02", "100"), buy("2026-04-07", "200")]), "2026-03-02", None),
    (item("120", [buy("2026-03-02", "100"), buy("2026-04-07", "100"), sell("2026-05-06", "80")]), "2026-03-02", None),
    # 全部清仓后重新买入，从重买首日算
    (item("70", [buy("2026-03-02", "100"), sell("2026-04-07", "100"), buy("2026-05-06", "50"), buy("2026-06-01", "20")]),
     "2026-05-06", None),
    # 可信的期初记录保留建仓日；期初卖完后重买从重买日算
    (item("150", [buy("2026-02-02", "100", src="opening"), buy("2026-04-07", "50")]), "2026-02-02", None),
    (item("50", [sell("2026-04-07", "100"), buy("2026-05-06", "50")]), "2026-05-06", None),
    # 只有导入持仓、没有买入流水
    (item("100"), CREATED, None),
    # 份额比流水多出 3.5 份 / 少 3.5 份:超过逐笔舍入，保守处理并标近似
    (item("103.5", [buy("2026-03-02", "100")]), CREATED, OPENING),
    (item("96.5", [buy("2026-03-02", "100")]), "2026-03-02", UNRECONCILED),
    # 流水与份额精确对平:剩 0.01、0.02 份也是真的还持有，加仓不重置起算日
    (item("50.01", [buy("2026-03-02", "100"), sell("2026-04-07", "99.99"), buy("2026-05-06", "50")]), "2026-03-02", None),
    (item("50.02", [buy("2026-03-02", "100.02"), sell("2026-04-07", "100"), buy("2026-05-06", "50")]), "2026-03-02", None),
    # 流水比实际份额正好多出这点残留:当时已卖完、只是流水有舍入差，从重买日算并标近似
    (item("50", [buy("2026-03-02", "100.02"), sell("2026-04-07", "100"), buy("2026-05-06", "50")]), "2026-05-06", ROUNDED),
    (item("49.99", [buy("2026-03-02", "100"), sell("2026-04-07", "99.98"), buy("2026-05-06", "49.99")]), "2026-05-06", ROUNDED),
    # 连着三轮清仓各多记 0.01 份:按每一轮新添的残留判断，起算日是最后一轮
    (item("30", [buy("2026-01-05", "100"), sell("2026-02-02", "99.99"), buy("2026-03-02", "100"), sell("2026-04-07", "99.99"),
                 buy("2026-05-06", "100"), sell("2026-05-20", "99.99"), buy("2026-06-01", "30")]), "2026-06-01", ROUNDED),
    # 差额只有 0.01 份，盖不住剩下的 0.02 份
    (item("50.01", [buy("2026-03-02", "100.02"), sell("2026-04-07", "100"), buy("2026-05-06", "50")]), "2026-03-02", None),
    # 之后又真正清仓一次:不再带近似
    (item("20", [buy("2026-03-02", "100"), sell("2026-04-07", "99.99"), buy("2026-05-06", "50"), sell("2026-05-20", "50.01"),
                 buy("2026-06-01", "20")]), "2026-06-01", None),
    (item("0.05", [buy("2026-03-02", "100"), sell("2026-04-07", "99.95")]), "2026-03-02", None),
    # 差额盖得住剩下的，却超过真实舍入(多半手工改过份额):说不准，仍按原来那一轮并标近似;当天开仓当天卖的同样
    (item("50", [buy("2026-03-02", "10"), sell("2026-04-07", "9.98"), buy("2026-05-06", "50")]), "2026-03-02", ROUNDED),
    (item("50", [buy("2026-03-02", "10"), sell("2026-03-02", "9.97"), buy("2026-05-06", "50")]), "2026-03-02", ROUNDED),
])
def test_start_of_current_round(row, start, reason):
    days = (TODAY - date.fromisoformat(start)).days
    assert _holding_period(row) == HoldingPeriod(days, start, reason is not None, reason)
    # 互认份额同一口径
    assert _holding_period({**row, "code": "968998"}) == _holding_period(row)


def test_real_trades_leaving_a_cent_of_shares_keep_the_first_day(monkeypatch):
    """真实买卖函数走一遍:卖到剩 0.01 份再加仓，持有天数从第一次买入算，先进先出批次与费率照旧。"""
    row = item("0", created=None)
    fund_ops.buy_fund(row, D("100"), D("1"), fee_rate=D("0"), buy_date="2026-03-02")
    payload = SimpleNamespace(all=False, percent=None, shares=D("99.99"), nav=D("1"), date="2026-04-07",
                              redeem_fee_rate=None, cutoff_mode=None)
    sell_fund(row, payload, schedule=SCHEDULE)
    assert row["shares"] == D("0.01")
    fund_ops.buy_fund(row, D("50"), D("1"), fee_rate=D("0"), buy_date="2026-05-06")
    assert _holding_period(row) == HoldingPeriod(120, "2026-03-02")
    lots = fund_ops._redeem_fifo_lots(row)
    assert [(str(lot.day), lot.shares) for lot in lots.lots] == [("2026-03-02", D("0.01")), ("2026-05-06", D("50"))]
    sell_fund(row, SimpleNamespace(**{**vars(payload), "all": True, "shares": None, "date": "2026-06-01"}), schedule=SCHEDULE)
    fund_ops.buy_fund(row, D("10"), D("1"), fee_rate=D("0"), buy_date="2026-06-01")
    assert _holding_period(row) == HoldingPeriod(29, "2026-06-01")


@pytest.mark.parametrize("residual,approx", [("0.02", False), ("0.021", True), ("-0.02", False), ("-0.021", True)])
def test_rounding_tolerance_is_per_transaction(residual, approx):
    history = [buy("2026-03-02", "100"), buy("2026-04-07", "100")]         # 两笔流水 → 容差 0.02 份
    assert _holding_period(item(D("200") + D(residual), history)).approx is approx


@pytest.mark.parametrize("count", [50, 130, 400])
def test_small_frequent_buys_start_from_the_first_one(count):
    """小额高频定投:流水逐笔对平，起算日不随笔数漂移，剩下的两三份也不当成清仓。"""
    first = date(2025, 1, 6)
    days = [str(date.fromordinal(first.toordinal() + n)) for n in range(count)]
    history = [buy(day, "1.25") for day in days]
    whole = D("1.25") * count
    assert _holding_period(item(whole, history)) == HoldingPeriod((TODAY - first).days, str(first))
    # 卖到只剩一点再继续定投，对得平就仍是原来那一轮；流水多出的正好是这点残留，才当成已经清仓
    for left in ("2.5", "0.02", "0.01"):
        rows = [*history, sell("2026-04-07", whole - D(left)), buy("2026-05-06", "1.25")]
        assert _holding_period(item(D(left) + D("1.25"), rows)) == HoldingPeriod((TODAY - first).days, str(first))
        cleared = left != "2.5"            # 2.5 份的差额远超真实舍入，不拿它推断清仓
        assert _holding_period(item("1.25", rows)).start_date == ("2026-05-06" if cleared else str(first))


def trade(row, kind, shares, day):
    """真实买卖函数各走一笔，流水、编号与份额都由它们自己写。"""
    if kind == "buy":
        fund_ops.buy_fund(row, D(shares), D("1"), fee_rate=D("0"), buy_date=day)
    else:
        nav = None if kind == "queue" else D("1")
        sell_fund(row, SimpleNamespace(all=False, percent=None, shares=D(shares), nav=nav, date=day,
                                       redeem_fee_rate=None, cutoff_mode=None), schedule=SCHEDULE)


@pytest.mark.parametrize("trades,left,start", [
    ([("buy", "50"), ("sell", "100")], "50", "2026-03-02"),                    # 先加仓再卖:从头到尾都持有
    ([("sell", "100"), ("buy", "50")], "50", "2026-05-06"),                    # 先卖空再买:新一轮
    ([("buy", "50"), ("queue", "100")], "50", "2026-03-02"),                   # 待结算卖出按提交时已扣份额参与
    ([("queue", "100"), ("buy", "50")], "50", "2026-05-06"),
    ([("sell", "60"), ("buy", "50"), ("sell", "40")], "50", "2026-03-02"),     # 分两笔卖、中间加过仓
    ([("sell", "60"), ("sell", "40"), ("buy", "50")], "50", "2026-05-06"),
    ([("buy", "50"), ("sell", "150"), ("buy", "20")], "20", "2026-05-06"),     # 加仓后全部卖空、当天又买
    ([("buy", "50"), ("sell", "149.99"), ("buy", "20")], "20.01", "2026-03-02"),  # 差 0.01 份没卖空
    ([("sell", "100"), ("buy", "50"), ("sell", "20")], "30", "2026-05-06"),
])
def test_same_day_trades_follow_their_real_order(trades, left, start):
    row = item("0", created=None)
    trade(row, "buy", "100", "2026-03-02")
    for kind, shares in trades:
        trade(row, kind, shares, "2026-05-06")
    assert row["shares"] == D(left)
    days = (TODAY - date.fromisoformat(start)).days
    assert _holding_period(row) == HoldingPeriod(days, start)
    # 流水换个排列、待结算卖出后来落账，都不影响:只认编号
    settled = copy.deepcopy(row)
    for pending in settled.pop("pending_sells", []):
        settled["history"].append(sell("2026-05-06", pending["sell_shares"], cost_seq=pending["cost_seq"]))
    for history in (settled["history"], settled["history"][::-1]):
        assert _holding_period({**settled, "history": history}) == HoldingPeriod(days, start)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("numbers", [(None, None), (2, None), (None, 2), (2, 2)])
def test_unknown_same_day_order_is_marked_and_uses_sell_first(numbers, reverse):
    """旧流水没有编号、只有一笔有、编号重复:分不清先后，按先卖后买推断并标近似；列表先后不能当依据。"""
    flows = [sell("2026-05-06", "100"), buy("2026-05-06", "40")]
    for flow, number in zip(flows, numbers):
        if number:
            flow["cost_seq"] = number
    row = item("40", [buy("2026-03-02", "100"), *(flows[::-1] if reverse else flows)])
    assert _holding_period(row) == HoldingPeriod(55, "2026-05-06", True, UNORDERED)
    # 之后又真正清仓重买:与那天的先后无关了
    later = [*row["history"], sell("2026-05-20", "40"), buy("2026-06-01", "10")]
    assert _holding_period(item("10", later)) == HoldingPeriod(29, "2026-06-01")


@pytest.mark.parametrize("flows,left,start,reason", [
    # 没有编号，但先后不影响结论:不标近似
    ([sell("2026-05-06", "60"), buy("2026-05-06", "40")], "80", "2026-03-02", None),       # 没卖够原来持有的
    ([buy("2026-05-06", "50"), sell("2026-05-06", "150")], "0", None, None),               # 当天收盘就是空的
    # 卖得比原来持有的多:当天先买过，按一直持有算，标近似
    ([sell("2026-05-06", "120"), buy("2026-05-06", "50")], "30", "2026-03-02", UNORDERED),
    ([sell("2026-05-06", "120"), buy("2026-05-06", "20"), buy("2026-05-06", "40")], "40", "2026-03-02", UNORDERED),
    # 编号说先卖后买、卖出却比流水推出的多:原来的都卖空了，只是流水没记全
    ([sell("2026-05-06", "120", cost_seq=2), buy("2026-05-06", "50", cost_seq=3)], "30", "2026-05-06", UNORDERED),
    # 一天十几笔
    ([sell("2026-05-06", "100"), *[buy("2026-05-06", "1")] * 12], "12", "2026-05-06", UNORDERED),
])
def test_same_day_order_only_matters_when_it_changes_the_answer(flows, left, start, reason):
    period = _holding_period(item(left, [buy("2026-03-02", "100"), *flows]))
    assert (period.start_date, period.reason) == (start, reason)


def correct(row, shares):
    row["shares"] = D(shares)                # 手工校正份额:不留流水


def test_selling_everything_after_a_manual_correction_still_ends_the_round():
    """校正过份额再全部卖出、当天又买:卖出比流水推出的多，仍是卖空了;之后不相干的定投不会让起算日跳回上一轮。"""
    row = item("0", created=None)
    trade(row, "buy", "100", "2026-03-02")
    correct(row, "100.05")
    trade(row, "sell", "100.05", "2026-05-06")
    trade(row, "buy", "20", "2026-05-06")
    for day in ("2026-06-01", "2026-06-02", "2026-06-03", "2026-06-04"):
        assert _holding_period(row).start_date == "2026-05-06"
        trade(row, "buy", "5", day)
    assert _holding_period(row).start_date == "2026-05-06"
    # 差得更多(100 份校正成 120 份、最后又校正回来):同样算卖空，标近似
    row = item("0", created=None)
    trade(row, "buy", "100", "2026-03-02")
    correct(row, "120")
    trade(row, "sell", "120", "2026-05-06")
    trade(row, "buy", "50", "2026-05-06")
    correct(row, "30")
    assert _holding_period(row) == HoldingPeriod(55, "2026-05-06", True, UNORDERED)


def test_rounding_residue_counts_shares_added_that_morning():
    """原持仓很小、当天大额加仓后全部卖空再重买:舍入残留按当天加仓后的规模判断，与前一天加仓同一结论。"""
    for added in ("2026-05-05", "2026-05-06"):
        row = item("0", created=None)
        trade(row, "buy", "5", "2026-03-02")
        correct(row, "4.98")
        trade(row, "buy", "1000", added)
        trade(row, "sell", "1004.98", "2026-05-06")
        trade(row, "buy", "20", "2026-05-06")
        assert _holding_period(row) == HoldingPeriod(55, "2026-05-06", True, ROUNDED)


def test_round_opened_and_cleared_on_the_same_day_leaves_no_residue():
    row = item("0", created=None)
    trade(row, "buy", "100", "2026-03-02")
    correct(row, "99.99")
    trade(row, "sell", "99.99", "2026-03-02")
    trade(row, "buy", "20", "2026-05-06")
    assert _holding_period(row) == HoldingPeriod(55, "2026-05-06", True, ROUNDED)
    # 对得平时那 0.01 份是真的还持有
    exact = [buy("2026-03-02", "100"), sell("2026-03-02", "99.99"), buy("2026-05-06", "20")]
    assert _holding_period(item("20.01", exact)) == HoldingPeriod(120, "2026-03-02")


def test_actual_shares_above_the_records_are_never_silently_dropped():
    """实际份额比流水多 0.01 份:可能是清仓前校正的(当时还剩一点)，也可能是之后校正的，流水上分不开，标近似。"""
    row = item("0", created=None)
    trade(row, "buy", "100", "2026-03-02")
    correct(row, "100.01")
    trade(row, "sell", "100", "2026-05-06")
    trade(row, "buy", "50", "2026-06-01")
    assert _holding_period(row) == HoldingPeriod(29, "2026-06-01", True, ROUNDED)


@pytest.mark.parametrize("trades", [
    [("sell", "199.99", "2026-04-07"), ("buy", "20", "2026-05-06")],
    [("sell", "199.99", "2026-05-06"), ("buy", "50", "2026-05-06"), ("sell", "30", "2026-05-06")],
])
def test_imported_opening_shares_do_not_hide_a_later_rounding_gap(trades):
    """最早一轮靠导入、没有买入流水:期初份额不算流水误差，后一轮差 0.01 份照样认得出来。"""
    row = item("100", created="2026-01-01")
    trade(row, "sell", "100", "2026-02-02")
    trade(row, "buy", "200", "2026-03-02")
    correct(row, "199.99")
    for kind, shares, day in trades:
        trade(row, kind, shares, day)
    assert _holding_period(row) == HoldingPeriod(55, "2026-05-06", True, ROUNDED)


@pytest.mark.parametrize("numbers", [(None, None), (2, None)])
def test_emptied_day_without_an_order_leaves_no_doubt(numbers):
    """旧流水没有编号、当天加仓后全部卖出:收盘就是空的，先后不影响结论，之后重买不标近似。"""
    flows = [buy("2026-05-06", "50"), sell("2026-05-06", "150")]
    for flow, number in zip(flows, numbers):
        if number:
            flow["cost_seq"] = number
    for rows in (flows, flows[::-1]):
        row = item("20", [buy("2026-03-02", "100"), *rows, buy("2026-06-01", "20")])
        assert _holding_period(row) == HoldingPeriod(29, "2026-06-01")
    legacy = item("20", [buy("2026-03-02", "100"), flows[0], buy("2026-06-01", "20")], pending_sell=queued("2026-05-06", "150"))
    assert _holding_period(legacy) == HoldingPeriod(29, "2026-06-01")


def test_correcting_a_mutual_sale_day_keeps_the_day_the_shares_left(monkeypatch):
    """互认卖出按回单更正成交日:份额早在提交那天就扣完了，已经重买的持仓不会跳回上一轮。"""
    from web.services import fund_service
    row = item("50", [buy("2026-03-02", "100", cost_seq=1), buy("2026-05-07", "50", cost_seq=3)], code="968990")
    pending = {**queued("2026-05-06", "100"), "cost_seq": 2}
    payload = SimpleNamespace(date="2026-05-08", redeem_fee_rate=D("0"))
    corrected = fund_service._correct_mutual_order(row, "sell_date", pending, payload, "2026-05-09")
    assert (corrected["sell_date"], corrected["mutual_original_date"]) == ("2026-05-08", "2026-05-06")
    settled = sell("2026-05-08", "100", cost_seq=2, mutual_original_date="2026-05-06")
    for rows in ({"pending_sells": [pending]}, {"pending_sells": [corrected]}, {"history": [*row["history"], settled]}):
        assert _holding_period({**row, **rows}) == HoldingPeriod(54, "2026-05-07")


def test_deferred_settlement_keeps_the_day_the_shares_left():
    """清仓提交后遇到没有净值的日子、顺延两天才成交:份额是提交那天扣的，结算前后起算日不变。"""
    row = item("50", [buy("2026-03-02", "100", cost_seq=1), buy("2026-05-06", "50", cost_seq=3)],
               pending_sells=[{**queued("2026-05-06", "100"), "cost_seq": 2}])
    settled = item("50", [*row["history"], sell("2026-05-08", "100", cost_seq=2, applied_date="2026-05-06")])
    assert _holding_period(row) == _holding_period(settled) == HoldingPeriod(55, "2026-05-06")
    assert _share_timeline(settled).events[-1][0] == "2026-05-08"      # 分红、计费仍按成交日


def test_first_day_never_needs_an_order():
    """本来就没有持仓的那天买了又卖:起算日就是当天，先后分不清也不算近似；期初份额恒在当天最前。"""
    flows = [buy("2026-05-06", "100"), sell("2026-05-06", "100"), buy("2026-05-06", "40")]
    assert _holding_period(item("40", flows, created=None)) == HoldingPeriod(55, "2026-05-06")
    opening = [sell("2026-05-06", "30"), sell("2026-05-06", "20"), buy("2026-05-06", "100", src="opening")]
    assert _holding_period(item("50", opening, created=None)) == HoldingPeriod(55, "2026-05-06")


@pytest.mark.parametrize("where", [
    {"pending_sells": [queued("2026-04-07", "100")]},
    {"failed_pending": [queued("2026-04-07", "100")]},
    {"pending_sell": queued("2026-04-07", "100")},
])
def test_shares_already_deducted_by_unsettled_sell_count_as_cleared(where):
    row = item("50", [buy("2026-03-02", "100"), buy("2026-05-06", "50")], **where)
    assert _holding_period(row) == HoldingPeriod(55, "2026-05-06")


def test_unconfirmed_buy_never_starts_the_clock_early():
    pending = [{"buy_date": "2026-03-02", "buy_amount": D("100"), "fee_rate": D("0")}]
    assert _holding_period(item("0", pending_buys=pending)) == HoldingPeriod()
    assert _holding_period(item("50", [buy("2026-05-06", "50")], pending_buys=pending)).start_date == "2026-05-06"


def test_no_shares_shows_nothing_and_buy_day_is_zero(monkeypatch):
    assert _holding_period(item("0", [buy("2026-03-02", "10"), sell("2026-04-07", "10")])) == HoldingPeriod()
    row = item("10", [buy(str(TODAY), "10")])
    assert _holding_period(row).days == 0
    monkeypatch.setattr("web.fund_ops.today_bjt", lambda: date(2026, 7, 1))
    assert _holding_period(row).days == 1


@pytest.mark.parametrize("broken", [
    {"history": [{"type": "buy", "date": "bad", "shares": D("100")}]}, {"history": 7}, {"history": [7]},
    {"history": [buy("2026-03-02", "100")], "pending_sells": "bad"},
])
def test_unreadable_records_fall_back_and_are_marked(broken):
    period = _holding_period(item("100") | broken)
    assert period.approx and period.reason == "records_unreadable"
    assert period.start_date == CREATED
    assert _holding_period(item("100", created="2026-07-02")) == HoldingPeriod(approx=True, reason="records_unreadable")


def test_agrees_with_dividend_lots_when_records_reconcile():
    """对得平的流水，起算日就是分红 / 加权净值所用批次里最早的一笔，不另立一套清仓判断。"""
    history = [buy("2026-02-02", "10"), sell("2026-02-10", "4"), buy("2026-03-02", "6"), sell("2026-04-07", "12"),
               buy("2026-05-06", "8"), sell("2026-05-20", "3")]
    row = item("5", history)
    assert _holding_period(row).start_date == _share_timeline(row).collected[0][0] == "2026-05-06"


def test_payloads_expose_same_period_and_never_touch_created(monkeypatch):
    rows = [item("103.5", [buy("2026-03-02", "100")]),
            item("50", [buy("2026-03-02", "100"), sell("2026-04-07", "100"), buy("2026-05-06", "50")], code="990802")]
    before = copy.deepcopy(rows)
    cache = {row["code"]: {"actual": {"date": "2026-06-29", "nav": "1.1", "rate": 0.5}} for row in rows}
    monkeypatch.setattr(fund_ops, "load_cache", lambda *a, **k: cache)
    for row, (days, approx) in zip(rows, ((180, True), (55, False))):
        out = fund_ops.normalize_fund(row, cache, store=FakeStore())
        assert (out["holding_days"], out["holding_days_approx"]) == (days, approx)
        assert out["created"] == CREATED
    assert rows == before


# ── 计费隔离 ────────────────────────────────────────────────────────────────

SCHEDULE = RedeemSchedule((RedeemTier(0, 7, D("0.015")), RedeemTier(7, 365, D("0.005")), RedeemTier(365, None, D("0"))))
HOLDINGS = {
    "exact": item("1000", [buy("2026-05-06", "1000")], created="2025-01-01"),
    "opening": item("1003.5", [buy("2026-05-06", "1000")], created="2025-01-01"),
    "oversold": item("996.5", [buy("2026-05-06", "1000")], created="2025-01-01"),
    "dirty": item("1000", [buy("2026-05-06", "1000"), {"type": "buy", "date": "bad", "shares": D("1")}], created="2025-01-01"),
    "imported": item("1000", created="2025-01-01"),
}


@pytest.mark.parametrize("name,own,generic,basis,approx,note", [
    ("exact", "0.005", "0.0025", "fund_schedule_fifo", False, False),
    ("opening", "0.00465", "0.002325", "fund_schedule_fifo", True, True),
    ("oversold", "0.005", "0.0025", "approx_large", True, True),
    ("dirty", "0", "0", "generic_first_buy", True, True),              # created 2025-01-01 已满一年 → 0
    ("imported", "0", "0", "fund_schedule_fifo", False, False),
])
def test_fee_rates_and_basis_are_unchanged(name, own, generic, basis, approx, note):
    """费率与依据是改动前的取值；展示起算日变了，计费仍按批次与 created 兜底。"""
    row = HOLDINGS[name]
    payload = SimpleNamespace(redeem_fee_rate=None)

    def fee(schedule):
        return fund_ops._resolve_redeem_fee(row, payload, "2026-06-30", D("50"), schedule)

    got = fee(SCHEDULE)
    assert (got.fee_rate, got.basis) == (D(own), basis)
    assert fee(None).fee_rate == D(generic)
    assert fee(RedeemSchedule((), exchange_traded=True)).fee_rate == 0
    assert ("赎回费为近似估算" in (redeem_fee.fee_note(got) or "")) is note
    assert fund_ops._holding_data_fields(row)["redeem_fee_approx"] is approx
    explicit = fund_ops._resolve_redeem_fee(row, SimpleNamespace(redeem_fee_rate=D("0.012")), "2026-06-30", D("50"), SCHEDULE)
    assert (explicit.fee_rate, explicit.basis, redeem_fee.fee_note(explicit)) == (D("0.012"), "explicit", None)


def test_fallback_fee_still_uses_created_while_display_uses_first_buy():
    # 同日先记卖出、再记买入且卖出超过原批次:当天先买过，按没有清仓算并标近似；批次对不上，费率仍按 created 走原兜底。
    row = item("15", [buy("2026-06-01", "100"), sell("2026-06-22", "105"), buy("2026-06-22", "20")], created="2026-05-20")
    got = fund_ops._resolve_redeem_fee(row, SimpleNamespace(redeem_fee_rate=None), "2026-06-30", D("15"), SCHEDULE)
    assert (got.basis, got.fee_rate) == ("generic_first_buy", D("0.0025"))      # 05-20 起 41 天
    assert _holding_period(row) == HoldingPeriod(29, "2026-06-01", True, UNORDERED)
    assert fund_ops._holding_days_until(row, "2026-06-30") == 41


@pytest.mark.parametrize("nav", [D("1.2"), None])
def test_insufficient_lots_never_block_the_sale_or_add_stored_fields(nav, monkeypatch):
    row = copy.deepcopy(HOLDINGS["oversold"])
    payload = SimpleNamespace(all=False, percent=None, shares=D("96.5"), nav=nav, date="2026-06-30",
                              redeem_fee_rate=None, cutoff_mode=None)
    result = sell_fund(row, payload, schedule=SCHEDULE)
    assert row["shares"] == D("900") and result["fee"].fee_rate == D("0.005")
    if nav is None:
        entry = row["pending_sells"][0]
        assert (entry["fee_rate"], entry["fee_basis"]) == (D("0.005"), "approx_large")
    else:
        entry = row["history"][-1]
        assert entry["pnl"] == (D("96.5") * nav * D("0.995") - D("96.5")).quantize(D("0.01"))
    assert not {"fee_note", "redeem_fee_approx", "holding_days"} & set(entry)


def test_inferred_opening_lot_only_adds_a_note():
    """批次少于当前份额:差额按期初倒推，只多一句提示；期初那段已卖完、或只有导入持仓时不提示。"""
    payload = SimpleNamespace(redeem_fee_rate=None)
    row = item("200", [buy("2026-06-10", "100")], created="2025-01-01")
    got = fund_ops._resolve_redeem_fee(row, payload, "2026-06-30", D("100"), SCHEDULE)
    assert (got.fee_rate, got.basis, got.lot_quality, got.opening_inferred) == (D("0"), "fund_schedule_fifo", "exact", True)
    assert redeem_fee.fee_note(got) == "买入流水少于当前份额，差额按期初持仓倒推，赎回费为近似估算"
    generic = redeem_fee.fee_note(fund_ops._resolve_redeem_fee(row, payload, "2026-06-30", D("100"), None))
    assert generic.startswith("未取到本基金赎回费率表") and generic.endswith("赎回费为近似估算")
    assert redeem_fee.fee_note(replace(got, basis=redeem_fee.BASIS_CHANNEL_SCHEDULE_FIFO)) is None
    sold_out = item("100", [sell("2026-02-02", "50"), buy("2026-06-10", "100")], created="2025-01-01")
    for clean in (sold_out, item("1000")):
        assert fund_ops._holding_data_fields(clean)["redeem_fee_approx"] is False
        assert redeem_fee.fee_note(fund_ops._resolve_redeem_fee(clean, payload, "2026-06-30", D("10"), SCHEDULE)) is None


def test_row_hint_is_off_for_mutual_and_empty_rows():
    for row in (item("96.5", [buy("2026-03-02", "100")], code="968998"), item("0")):
        assert fund_ops._holding_data_fields(row)["redeem_fee_approx"] is False

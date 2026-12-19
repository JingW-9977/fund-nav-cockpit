"""人民币互认份额：从两处来源的原始读数一路算到入账金额的整链场景。仅用虚构份额。

每个场景都走真实的整理链：分红判据 → 官方记录 → 入账账本 → 页面聚合算式，按 1 万份折成金额。
"""
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from core import hk_mutual, nav_confirm_log
from core.engine import official_fetch
from web.services import daily_pnl_service

CNY = "968998"
SHARES = Decimal("10000")
D = Decimal


def nav_days(count, start=date(2025, 3, 3)):
    days, day = [], start
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days


class Chain:
    """逐日喂主源单价、主源分红和副源读数，账本每轮写盘再读回。"""

    def __init__(self):
        self.funds = {}
        self.known = {}

    def see(self, prices, today, events=(), secondary="flat"):
        """``events=None`` 表示主源分红表不可用；``secondary=None`` 表示副源这一轮没有读数。

        已核实结论与主流程一样逐轮落盘再读回：本轮沿用的是上一轮落盘的结论。
        """
        days = sorted(prices)[-21:]
        prices = {day: prices[day] for day in days}
        if secondary == "flat":
            secondary = {day: (nav, nav) for day, nav in prices.items()}
        window = None if secondary is None else {
            day: (D(nav), None if total is None else D(total)) for day, (nav, total) in secondary.items()
            if day in prices}
        events = None if events is None else list(events)
        before = self.known
        self.known = json.loads(json.dumps(hk_mutual.evidence_after(before, prices, events, window)))
        rows = hk_mutual.official_rows(prices, events, window, before)
        act = official_fetch.parse_official_records(rows, today=date.fromisoformat(today), mutual=True)[0]
        plan = nav_confirm_log.plan_events(self.funds, {CNY: act}, today)
        self.funds = json.loads(json.dumps({**self.funds, **plan.baseline}, default=str))
        return plan.events_by_code.get(CNY, [])

    def amount(self, events=None):
        events = self.funds.get(CNY, {}).get("events", []) if events is None else events
        return sum((daily_pnl_service._booked_event_delta(item) * SHARES for item in events), D(0))


def test_rising_fund_books_each_day_while_window_rolls():
    days = nav_days(26)
    prices = {day: format(D("1.0000") + D("0.01") * index, "f") for index, day in enumerate(days)}
    chain = Chain()
    for upto in range(3, 26):
        seen = {day: prices[day] for day in days[:upto + 1]}
        added = chain.see(seen, days[upto])
        if upto > 3:
            # 每天每份涨 0.01 元：当天入账 +100 元，不夹带对旧账的冲销。
            assert chain.amount(added) == D("100"), days[upto]
    assert chain.amount() == D("2200")


def test_secondary_outage_does_not_reverse_booked_income():
    days = nav_days(8)
    prices = {day: format(D("1.0000") + D("0.01") * index, "f") for index, day in enumerate(days)}
    chain = Chain()
    for upto in range(3, 6):
        chain.see({day: prices[day] for day in days[:upto + 1]}, days[upto])
    assert chain.amount() == D("200")
    # 副源整个取不到：已入账的两笔旧收益原样保留。
    added = chain.see({day: prices[day] for day in days[:7]}, days[6], secondary=None)
    assert chain.amount(added) == D("0") and chain.amount() == D("200")


def test_verified_dividend_survives_catching_up_a_missed_day():
    days = nav_days(7)
    prices = dict(zip(days, ["1.2000", "1.2000", "1.2000", "1.2000", "1.2000", "1.1900", "1.1900"]))
    chain = Chain()
    chain.see({day: prices[day] for day in days[:5]}, days[4])
    # 隔了一天才看到：第 6 个净值日 1.20 → 1.19，每份分红 0.01 元两处都已记录，含息收益为 0。
    stepped = {day: (nav, nav) for day, nav in prices.items()}
    for day in days[5:]:
        stepped[day] = (prices[day], format(D(prices[day]) + D("0.01"), "f"))
    chain.see(prices, days[6], events=[(days[5], "0.0100")], secondary=stepped)
    assert chain.amount() == D("0")
    assert sorted(item["nav_date"] for item in chain.funds[CNY]["events"]) == days[5:]


def test_revised_history_with_same_first_and_last_price_nets_to_zero():
    days = nav_days(9)
    prices = dict(zip(days, ["1.0000"] * 9))
    chain = Chain()
    for upto in range(4, 8):
        chain.see({day: prices[day] for day in days[:upto + 1]}, days[upto])
    assert chain.amount() == D("0")
    # 两天前那个净值日的净值从 1.00 修订为 1.04，次日仍是 1.00，全程没有分红：首尾净值相同，合计仍是 0。
    revised = {**prices, days[6]: "1.0400"}
    chain.see(revised, days[8])
    assert chain.amount() == D("0")
    by_day = {day: chain.amount([item for item in chain.funds[CNY]["events"] if item["nav_date"] == day])
              for day in days[6:8]}
    assert by_day == {days[6]: D("400"), days[7]: D("-400")}


# ── 官方撤日：结论不复活，窗口边缘不少算一整天 ─────────────────────────────────

def test_withdrawn_day_is_not_rebooked_from_the_conclusion_made_before_withdrawal():
    days = nav_days(7)
    prices = dict(zip(days, ["1.0000"] * 5 + ["0.9900"] * 2))
    chain = Chain()
    for upto in range(2, 7):
        chain.see({day: prices[day] for day in days[:upto + 1]}, days[upto])
    # 第 6 个净值日单价跌了 0.01，当时两处来源都没有分红：1 万份记 −100 元。
    assert chain.amount() == D("-100") and chain.known[days[5]] == ["0.9900", days[4], "1.0000", "0"]
    # 官方把这一天撤掉了，主源分红表补出每份 0.0100，副源这一轮没取到：冲销。
    paid = [(days[5], "0.0100")]
    chain.see({day: nav for day, nav in prices.items() if day != days[5]}, days[6], events=paid, secondary=None)
    assert chain.amount() == D("0") and days[5] not in chain.known
    # 这一天回到列表，分红表过期、副源仍不可用：撤掉之前的「没有分红」不能再拿出来入账。
    added = chain.see(prices, days[6], events=None, secondary=None)
    assert added == [] and chain.amount() == D("0")
    # 两处来源重新核实出这笔分红：按含息涨幅入账，这一天实际没有涨跌。
    stepped = {day: (nav, nav if day < days[5] else "1.0000") for day, nav in prices.items()}
    added = chain.see(prices, days[6], events=paid, secondary=stepped)
    booked = [item for item in added if item["nav_date"] == days[5]]
    assert len(booked) == 1 and booked[0]["dividend"] == "0.0100" and booked[0]["catchup"] is True
    assert chain.amount() == D("0")


def test_withdrawal_at_window_edge_keeps_the_full_price_change():
    days = nav_days(31)
    prices = {day: format(D("1.0000") + D("0.01") * index, "f") for index, day in enumerate(days)}
    chain = Chain()
    for upto in range(2, 28):
        chain.see({day: prices[day] for day in days[:upto + 1]}, days[upto])
    assert chain.amount() == D("2500")
    # 官方撤掉第 9 个净值日；它的后一天成了列表里第二早的，前值从 1.08 变成 1.07，而且再也核实不了。
    left = {day: nav for day, nav in prices.items() if day != days[8]}
    added = chain.see({day: left[day] for day in days[:29] if day in left}, days[28])
    assert sorted(day for day in days[:29] if day in left)[-21:][:2] == [days[7], days[9]]
    # 两天是一组：只冲销撤掉的那天、后一天照旧，合计会永久少 100 元。两天的旧账都留着，只多了当天的 +100 元。
    assert [item["nav_date"] for item in added] == [days[28]] and chain.amount() == D("2600")
    # 再过两个净值日，这两天都滚出列表：合计始终等于首见日以来的全部净值变化。
    for upto in (29, 30):
        added = chain.see({day: left[day] for day in days[:upto + 1] if day in left}, days[upto])
        assert [item["nav_date"] for item in added] == [days[upto]]
    assert sorted(left)[-21:][0] == days[10]
    assert chain.amount() == (D(prices[days[30]]) - D(prices[days[2]])) * SHARES == D("2800")


def test_withdrawal_inside_window_is_reversed_and_folded_into_the_next_day():
    days = nav_days(12)
    prices = {day: format(D("1.0000") + D("0.01") * index, "f") for index, day in enumerate(days)}
    chain = Chain()
    for upto in range(2, 11):
        chain.see({day: prices[day] for day in days[:upto + 1]}, days[upto])
    # 列表里面的撤日：后一天还能核实，冲销撤掉的那天、后一天按新前值更正，合计不变。
    left = {day: nav for day, nav in prices.items() if day != days[6]}
    added = chain.see({day: left[day] for day in days[:12] if day in left}, days[11])
    assert sorted((item["nav_date"], "revision_of" in item, "nav" in item) for item in added) == [
        (days[6], True, False), (days[7], True, True), (days[11], False, True)]
    assert chain.amount() == (D(prices[days[11]]) - D(prices[days[2]])) * SHARES


def test_withdrawal_and_outage_do_not_lose_the_successor_at_the_boundary():
    days = nav_days(30)
    prices = {day: format(D("1.0000") + D("0.01") * i, "f") for i, day in enumerate(days)}
    chain = Chain()
    for end in range(2, 30):
        present = {day: prices[day] for day in days[:end + 1] if end < 24 or day != days[5]}
        chain.see(present, days[end], secondary=None if end == 24 else "flat")
        if end == 24:
            assert chain.amount() == D("2100")  # 当天待核，原来两天已经确认的 200 元仍在
            assert chain.funds[CNY]["mutual_rechecks"]
        if end == 25:
            assert chain.amount() == D("2300")
    assert chain.amount() == D("2700")
    assert chain.funds[CNY]["mutual_rechecks"]


def test_restored_day_at_boundary_does_not_split_a_verified_group_in_half():
    days = nav_days(30)
    prices = {day: format(D("1.0000") + D("0.01") * i, "f") for i, day in enumerate(days)}
    chain = Chain()
    for end in range(2, 30):
        present = {day: prices[day] for day in days[:end + 1] if end != 23 or day != days[5]}
        chain.see(present, days[end])
        assert chain.amount() == D("100") * (end - 2)
        assert chain.see(present, days[end]) == []
    assert chain.funds[CNY]["mutual_rechecks"]


def test_pending_withdrawal_can_resolve_or_reverse_before_window_rolls():
    days = nav_days(14)
    prices = {day: format(D("1.0000") + D("0.01") * i, "f") for i, day in enumerate(days)}
    for restore in (False, True):
        chain = Chain()
        for end in range(2, 10):
            chain.see({day: prices[day] for day in days[:end + 1]}, days[end])
        left = {day: prices[day] for day in days[:11] if day not in days[5:7]}
        chain.see(left, days[10], secondary=None)
        assert chain.amount() == D("700")
        assert chain.funds[CNY]["mutual_rechecks"]
        final = prices if restore else {d: v for d, v in prices.items() if d not in days[5:7]}
        chain.see(final, days[13])
        assert chain.amount() == D("1100") and not chain.funds[CNY].get("mutual_rechecks")
        assert chain.see(final, days[13]) == []


@pytest.mark.parametrize("withdraw_at, revised, outage, restore", [
    (24, 4, True, False), (24, 6, True, False), (25, 6, False, False), (22, 4, True, True),
])
def test_withdrawal_with_repriced_neighbor_keeps_both_sides_of_the_revision(withdraw_at, revised, outage, restore):
    # 撤掉第 6 天的同时改动前一天或后一天，每份增加 0.0005。改价两边应抵消。
    days = nav_days(30)
    chain = Chain()
    for end in range(2, 30):
        prices = {d: format(D("1.0000") + D(i) * D("0.01"), "f") for i, d in enumerate(days[:end + 1])}
        if end >= withdraw_at:
            if not restore or end == withdraw_at:
                prices.pop(days[5])
            prices[days[revised]] = format(D(prices[days[revised]]) + D("0.0005"), "f")
        blocked = outage and end == withdraw_at
        chain.see(prices, days[end], secondary=None if blocked else "flat")
        # 断数时只缺尚未核实的当日。后续窗口继续滚动，不能只更正改价的一侧。
        assert chain.amount() == D(100) * (end - 2 - int(blocked))
    assert chain.amount() == D("2700")


def test_repriced_withdrawal_is_replaced_after_the_entire_segment_is_verified():
    days = nav_days(12)
    chain = Chain()
    prices = {d: format(D("1.0000") + D(i) * D("0.01"), "f") for i, d in enumerate(days)}
    for end in range(2, 10):
        chain.see({d: prices[d] for d in days[:end + 1]}, days[end])
    prices.pop(days[5])
    prices[days[6]] = "1.0605"
    chain.see(prices, days[11], secondary=None)
    assert chain.amount() == D("700")
    added = chain.see(prices, days[11])
    assert {e["nav_date"]: chain.amount([e]) for e in added if "revision_of" in e} == {
        days[5]: D("-100"), days[6]: D("105"), days[7]: D("-5")}
    assert chain.amount() == D("900") and not chain.funds[CNY].get("mutual_rechecks")
    assert chain.see(prices, days[11]) == []


@pytest.mark.parametrize("revised, secondary", [(4, "flat"), (4, None), (5, None), (15, "stale")])
def test_reprice_without_withdrawal_keeps_both_bookings_through_rollover(revised, secondary):
    days = nav_days(30)
    chain = Chain()
    for end in range(2, 30):
        prices = {d: format(D("1.0000") + D(i) * D("0.01"), "f") for i, d in enumerate(days[:end + 1])}
        other = "flat"
        if end >= 23:
            if secondary == "stale":
                other = {d: (v, v) for d, v in prices.items()}
            elif end == 23:
                other = secondary
            # 同一轮只修订单价。最后一组用超过舍入容差的差额，让副源一直停在旧价。
            delta = D("0.0010" if secondary == "stale" else "0.0005")
            prices[days[revised]] = format(D(prices[days[revised]]) + delta, "f")
        added = chain.see(prices, days[end], secondary=other)
        assert not any("revision_of" in e for e in added)
        assert chain.amount() == D(100) * (end - 2 - int(other is None))
        assert not chain.see(prices, days[end], secondary=other)
    assert chain.amount() == D("2700")
    assert chain.funds[CNY]["mutual_rechecks"][days[revised + 1]]["held"]


def test_price_group_does_not_depend_on_a_previous_withdrawal_marker():
    days = nav_days(12)
    prices = {d: format(D("1.0000") + D(i) * D("0.01"), "f") for i, d in enumerate(days)}
    chain = Chain()
    for end in range(2, 12):
        chain.see({d: prices[d] for d in days[:end + 1]}, days[end])
    prices[days[6]] = "1.0620"
    assert chain.see(prices, days[-1], secondary=None) == []
    # 影子与主流程先前看过的中间状态可以不同，只要当前原账相同，两边就要做同一决定。
    mirror = Chain()
    mirror.funds = json.loads(json.dumps(chain.funds))
    mirror.funds[CNY].pop("mutual_rechecks")
    mirror.known = dict(chain.known)
    partial = {d: (v, v) for d, v in prices.items() if d != days[5]}
    for observer in (mirror, chain):
        assert observer.see(prices, days[-1], secondary=partial) == []
        assert observer.amount() == D("900")
        fixes = observer.see(prices, days[-1])
        assert [(e["revision_of"], observer.amount([e])) for e in fixes] == [
            (days[6], D("20")), (days[7], D("-20"))]
        assert not observer.funds[CNY].get("mutual_rechecks")
        assert not observer.see(prices, days[-1])


@pytest.mark.parametrize("reported, keep", [("0.0050", True), ("0.0100", False)])
def test_withdrawal_checks_announced_cash_without_paying_it_early(reported, keep):
    days = nav_days(10)
    chain = Chain()
    prices = {d: format(D("1.0000") + D(i) * D("0.01") - (D("0.0050") if i >= 5 else 0), "f")
              for i, d in enumerate(days)}
    for end in range(2, 10):
        current = {d: prices[d] for d in days[:end + 1]}
        secondary = {d: (v, str(D(v) + (D("0.0050") if d >= days[5] else 0))) for d, v in current.items()}
        chain.see(current, days[end], events=[(days[5], "0.0050")], secondary=secondary)
    assert chain.amount() == D("700")
    # 撤掉除息日，公告归到后一天。金额不符时不能用原段填补，也不能凭公告发放新金额。
    prices.pop(days[5])
    events = [(days[5], reported)]
    added = chain.see(prices, days[-1], events=events, secondary=None)
    assert chain.funds[CNY]["mutual_rechecks"][days[6]]["held"] is keep
    assert all("nav" not in e for e in added)
    assert chain.amount() == D("700" if keep else "500")
    secondary = {d: (v, str(D(v) + (D(reported) if d >= days[5] else 0))) for d, v in prices.items()}
    chain.see(prices, days[-1], events=events, secondary=secondary)
    assert chain.amount() == D("700" if keep else "750")
    assert not chain.see(prices, days[-1], events=events, secondary=secondary)

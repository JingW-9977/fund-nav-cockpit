"""人民币互认份额：从两处来源的原始读数一路算到入账金额的整链场景。仅用虚构份额。

每个场景都走真实的整理链：分红判据 → 官方记录 → 入账账本 → 页面聚合算式，按 1 万份折成金额。
"""
import json
from datetime import date, timedelta
from decimal import Decimal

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

    def see(self, prices, today, events=(), secondary="flat", known=None):
        days = sorted(prices)[-21:]
        prices = {day: prices[day] for day in days}
        if secondary == "flat":
            secondary = {day: (nav, nav) for day, nav in prices.items()}
        window = None if secondary is None else {
            day: (D(nav), None if total is None else D(total)) for day, (nav, total) in secondary.items()
            if day in prices}
        rows = hk_mutual.official_rows(prices, list(events), window)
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

"""人民币互认份额：入账账本逐日对账。仅用虚构份额和手工构造的官方记录。"""
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from core import mutual_identity, nav_confirm_log
from core.valuation import official_sanity
from web.services import daily_pnl_service

CNY = "968998"
SHARES = Decimal("10000")
D = Decimal


def nav_days(count, start=date(2025, 3, 3)):
    """连续的工作日，足够当作虚构份额的净值日。"""
    days, day = [], start
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days


def record(rows, asof=1.0):
    """rows: [(净值日, 单价, 状态, 每份分红)]，旧 → 新。整理成取数层给账本的官方记录。"""
    evidence = {}
    for index, (day, nav, state, cash) in enumerate(rows):
        info = {"nav": nav, "state": state if index else "boundary"}
        if index:
            info.update(base_date=rows[index - 1][0], base_nav=rows[index - 1][1])
            if state == "verified":
                info["dividend"] = cash
        evidence[day] = info
    day, nav, state, cash = rows[-1]
    act = {"date": day, "nav": D(nav), "rate": None, "ljjz": None,
           mutual_identity.OFFICIAL_SOURCE_KEY: mutual_identity.OFFICIAL_SOURCE,
           mutual_identity.MUTUAL_DAYS_KEY: evidence, mutual_identity.MUTUAL_ASOF_KEY: asof}
    if state == "verified" and len(rows) > 1:
        base = D(rows[-2][1])
        act.update(rate=float(((D(nav) + D(cash)) / base - 1) * 100), base_nav=base, base_date=rows[-2][0],
                   dividend=cash)
    else:
        act["rate_pending"] = state
    return act


class Ledger:
    """按顺序喂观测，模拟每轮写盘再读回（重启后内存里什么都不剩）。"""

    def __init__(self):
        self.funds = {}

    def see(self, act, today):
        plan = nav_confirm_log.plan_events(self.funds, {CNY: act}, today)
        merged = {**self.funds, **plan.baseline}
        self.funds = json.loads(json.dumps(merged, default=str))
        return plan.events_by_code.get(CNY, [])

    @property
    def events(self):
        return self.funds[CNY]["events"]

    def total(self):
        """账本里全部事件折成 1 万份的金额：与页面聚合同一算式。"""
        return sum((daily_pnl_service._booked_event_delta(item) * SHARES for item in self.events), D(0))

    def day_total(self, day):
        return sum((daily_pnl_service._booked_event_delta(item) * SHARES
                    for item in self.events if item["nav_date"] == day), D(0))


def window(days, navs, states, upto, size=21):
    """到第 upto 天为止最近 size 个净值日的窗口行。"""
    first = max(0, upto + 1 - size)
    return [(days[i], navs[i], states.get(days[i], "verified"), "0") for i in range(first, upto + 1)]


# ── 窗口滚动、证据暂缺都不撤销旧账 ───────────────────────────────────────────

def test_rolling_window_never_reverses_booked_days():
    days = nav_days(30)
    navs = [format(D("1.0000") + D("0.01") * i, "f") for i in range(30)]
    ledger = Ledger()
    for upto in range(2, 30):
        rows = window(days, navs, {}, upto)
        # 取数层没有沿用落盘结论时，窗口里第二早那天只能给「边界」：它不是推翻旧账的证据。
        rows[1] = (*rows[1][:2], "boundary", "0")
        added = ledger.see(record(rows, asof=upto), days[upto])
        assert not any("revision_of" in item for item in added)
        if upto > 2:
            assert [item["nav_date"] for item in added] == [days[upto]]
            assert ledger.day_total(days[upto]) == D("100")
    # 首见日（第 3 个净值日）只记基线，之后 27 个净值日每天 +100 元，一笔不少。
    assert ledger.total() == D("2700") and len(ledger.events) == 27


def test_secondary_outage_keeps_bookings_and_books_missed_days_after_recovery():
    days = nav_days(8)
    navs = [format(D("1.0000") + D("0.01") * i, "f") for i in range(8)]
    ledger = Ledger()
    for upto in range(2, 5):
        ledger.see(record(window(days, navs, {}, upto), asof=upto), days[upto])
    assert ledger.total() == D("200")
    # 副源中断两天：窗口里每一天都只剩「覆盖不足」。旧账一笔不动，新的两天不入账。
    outage = {day: "coverage" for day in days}
    for upto in (5, 6):
        assert ledger.see(record(window(days, navs, outage, upto), asof=upto), days[upto]) == []
    assert ledger.total() == D("200")
    # 恢复后把中断期间的两天补上，带补记标记；最新一天照常入账。
    added = ledger.see(record(window(days, navs, {}, 7), asof=7), days[7])
    assert [(item["nav_date"], item.get("catchup", False)) for item in added] == [
        (days[5], True), (days[6], True), (days[7], False)]
    assert ledger.total() == D("500")
    # 重复观测同一批证据不再产生事件。
    assert ledger.see(record(window(days, navs, {}, 7), asof=7.5), days[7]) == []


# ── 迟到的分红证据：存疑不动旧账，核实后更正；撤回的日子可以恢复 ─────────────

def test_doubt_holds_booking_until_late_dividend_is_verified():
    d0, d1, d2, d3 = nav_days(4)
    ledger = Ledger()
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]), d1)
    # d2 当天两处都还没有分红记录：先按没有分红入账，1 万份 +100 元。
    base = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]
    ledger.see(record([*base, (d2, "1.0100", "verified", "0")], asof=2), d2)
    assert ledger.day_total(d2) == D("100")
    # 同一天稍后两处对不上：最新一天待核，账上那一笔不动。
    assert ledger.see(record([*base, (d2, "1.0100", "dividend", "0")], asof=3), d2) == []
    # 日期前进后仍然对不上：旧账还是不动，新的一天也不入账。
    doubt = [*base, (d2, "1.0100", "dividend", "0"), (d3, "1.0100", "dividend", "0")]
    assert ledger.see(record(doubt, asof=4), d3) == []
    assert ledger.day_total(d2) == D("100")
    # 主源补上这笔每份 0.01 元的分红，两处对上：d2 更正为 +200 元，d3 入账。
    settled = [*base, (d2, "1.0100", "verified", "0.0100"), (d3, "1.0100", "verified", "0")]
    fix, new_day = ledger.see(record(settled, asof=5), d3)
    assert fix["revision_of"] == d2 and fix["dividend"] == "0.0100" and fix["rate_basis"] == "event"
    assert "dividend" not in fix["replaces"] or fix["replaces"]["dividend"] == "0"
    assert new_day["nav_date"] == d3 and "catchup" not in new_day
    assert ledger.day_total(d2) == D("200") and ledger.day_total(d3) == D("0")
    # 重复刷新、重启后再观测都不再变化。
    assert ledger.see(record(settled, asof=6), d3) == []
    assert ledger.total() == D("200")


def test_withdrawn_day_is_reversed_and_restored_when_it_returns():
    d0, d1, d2, d3 = nav_days(4)
    ledger = Ledger()
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]), d1)
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
                       (d2, "1.0200", "verified", "0")], asof=2), d2)
    assert ledger.total() == D("200")
    # 官方把 d2 这一行撤掉了，d3 直接接在 d1 后面：d2 那笔事实不成立，冲销；d3 按新前值入账。
    gone = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"), (d3, "1.0300", "verified", "0")]
    undo, booked = ledger.see(record(gone, asof=3), d3)
    assert undo["revision_of"] == d2 and "nav" not in undo and booked["base_nav"] == "1.0000"
    assert ledger.total() == D("300")
    # d2 又回来了：按核实的事实重新入账（补记），d3 的前值随之改回，合计不变。
    back = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
            (d2, "1.0200", "verified", "0"), (d3, "1.0300", "verified", "0")]
    added = ledger.see(record(back, asof=4), d3)
    assert sorted((item["nav_date"], "revision_of" in item, item.get("catchup", False)) for item in added) == [
        (d2, False, True), (d3, True, False)]
    assert ledger.day_total(d2) == D("200") and ledger.day_total(d3) == D("100") and ledger.total() == D("300")
    assert ledger.see(record(back, asof=5), d3) == []


# ── 历史净值修订按逐日事实更正，不靠涨幅猜分红 ───────────────────────────────

def test_revised_history_nets_to_zero_without_inventing_dividend():
    d0, d1, d2, d3 = nav_days(4)
    ledger = Ledger()
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]), d1)
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
                       (d2, "1.0000", "verified", "0")], asof=2), d2)
    # d2 的净值被修订成 1.04，次日回到 1.00，全程没有分红：首尾净值相同，合计必须是 0。
    revised = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
               (d2, "1.0400", "verified", "0"), (d3, "1.0000", "verified", "0")]
    fix, booked = ledger.see(record(revised, asof=3), d3)
    assert fix["revision_of"] == d2 and fix["rate_basis"] == "nav" and fix["dividend"] == "0"
    assert ledger.day_total(d2) == D("400") and ledger.day_total(d3) == D("-400") and ledger.total() == D("0")


def test_unverified_reprice_preserves_the_original_until_verified():
    d0, d1, d2, d3 = nav_days(4)
    ledger = Ledger()
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]), d1)
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
                       (d2, "1.0000", "verified", "0")], asof=2), d2)
    # d2 仍待核，只保留已确认过的那一笔。d3 首次出现，按它自己的核实结果记账。
    pending = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
               (d2, "1.0400", "coverage", "0"), (d3, "1.0000", "verified", "0")]
    booked, = ledger.see(record(pending, asof=3), d3)
    assert booked["nav_date"] == d3 and ledger.day_total(d3) == D("-400")
    verified = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
                (d2, "1.0400", "verified", "0"), (d3, "1.0000", "verified", "0")]
    restored, = ledger.see(record(verified, asof=4), d3)
    assert restored["revision_of"] == d2 and ledger.total() == D("0")


def test_late_revision_at_window_edge_keeps_booking_instead_of_losing_the_day():
    days = nav_days(28)
    navs = [format(D("1.0000") + D("0.01") * i, "f") for i in range(28)]
    ledger = Ledger()
    for upto in range(2, 24):
        ledger.see(record(window(days, navs, {}, upto), asof=upto), days[upto])
    assert ledger.total() == D("2100")
    # 披露近一个月后上游才改了第 6 个净值日的单价（1.05 → 1.0505），这一天此时是窗口里第二早的：
    # 改了净值的日子取数层没法沿用落盘结论，只能给「边界」，而且再也核实不出来。
    late = list(navs)
    late[5] = "1.0505"
    rows = window(days, late, {days[5]: "boundary"}, 24)
    assert [row[0] for row in rows[:2]] == [days[4], days[5]]
    added = ledger.see(record(rows, asof=24), days[24])
    # 前后两天一起保留，避免只把后一笔从 +100 改为 +95，永久少 5 元。
    assert [item["nav_date"] for item in added] == [days[24]]
    assert ledger.day_total(days[5]) == ledger.day_total(days[6]) == D("100")
    assert ledger.total() == D("2200")
    for upto in (25, 26, 27):
        rows = window(days, late, {days[5]: "boundary"}, upto)
        added = ledger.see(record(rows, asof=upto), days[upto])
        assert [item["nav_date"] for item in added] == [days[upto]]
    assert rows[0][0] > days[5]
    assert ledger.day_total(days[5]) == D("100") and ledger.total() == D("2500")


def test_unverified_revision_inside_window_waits_for_both_days():
    days = nav_days(8)
    navs = [format(D("1.0000") + D("0.01") * i, "f") for i in range(8)]
    ledger = Ledger()
    for upto in range(2, 7):
        ledger.see(record(window(days, navs, {}, upto), asof=upto), days[upto])
    late = list(navs)
    late[4] = "1.0405"
    # 先核实后一天，仍然不能单独改其中一笔。完整核实后两笔在同一次规划里更正。
    added = ledger.see(record(window(days, late, {days[4]: "coverage"}, 7), asof=7), days[7])
    assert [item["nav_date"] for item in added] == [days[7]]
    assert ledger.day_total(days[4]) == ledger.day_total(days[5]) == D("100")
    verified = record(window(days, late, {}, 7), asof=8)
    assert [e["revision_of"] for e in ledger.see(verified, days[7])] == days[4:6]
    assert ledger.day_total(days[4]) == D("105") and ledger.day_total(days[5]) == D("95")
    assert not ledger.see(verified, days[7])


def test_unverified_last_price_keeps_a_nonzero_booking_until_confirmation():
    days = nav_days(5)
    navs = ["1.0000"] * 4 + ["1.0100"]
    ledger = Ledger()
    ledger.see(record(window(days, navs, {}, 3)), days[3])
    ledger.see(record(window(days, navs, {}, 4), asof=2), days[4])
    navs[4] = "1.0150"
    assert ledger.see(record(window(days, navs, {days[4]: "coverage"}, 4), asof=3), days[4]) == []
    assert ledger.total() == D("100")
    fix, = ledger.see(record(window(days, navs, {}, 4), asof=4), days[4])
    assert fix["revision_of"] == days[4] and ledger.total() == D("150")


# ── 已核实的分红按金额加回：补记、小额都不漏 ─────────────────────────────────

def test_catchup_day_keeps_verified_dividend():
    d0, d1, d2, d3 = nav_days(4)
    ledger = Ledger()
    ledger.see(record([(d0, "1.2000", "verified", "0"), (d1, "1.2000", "verified", "0")]), d1)
    # 隔了一天才看到：d2 净值 1.20 → 1.19、每份分红 0.01 已核实，含息收益为 0，不能记成亏 100 元。
    rows = [(d0, "1.2000", "verified", "0"), (d1, "1.2000", "verified", "0"),
            (d2, "1.1900", "verified", "0.0100"), (d3, "1.1900", "verified", "0")]
    ex_day, latest = ledger.see(record(rows, asof=2), d3)
    assert ex_day["nav_date"] == d2 and ex_day["catchup"] is True and "gap_from" not in ex_day
    assert ledger.day_total(d2) == D("0") and ledger.total() == D("0")


@pytest.mark.parametrize("nav, cash", [("0.9996", "0.0004"), ("0.99992", "0.00008")])
def test_small_verified_dividend_is_not_dropped_by_rate_threshold(nav, cash):
    booked = {"nav": nav, "base_nav": "1.0000", "rate": "0.0000", "rate_basis": "event", "dividend": cash}
    assert official_sanity.official_per_share_delta(booked) == D("0")
    # 没有显式分红的记录（普通基金）仍走原来按涨幅反推的逻辑。
    plain = {key: value for key, value in booked.items() if key != "dividend"}
    assert official_sanity.official_per_share_delta(plain) == D(nav) - D("1.0000")
    assert official_sanity.official_per_share_delta({**booked, "dividend": "坏值"}) is None
    assert official_sanity.official_per_share_delta({**booked, "dividend": "-0.01"}) is None


# ── 基线、过期证据与坏证据 ───────────────────────────────────────────────────

def test_first_sight_and_legacy_entry_only_set_baseline():
    days = nav_days(6)
    rows = [(day, "1.0000", "verified", "0") for day in days]
    ledger = Ledger()
    assert ledger.see(record(rows), days[-1]) == []
    assert ledger.funds[CNY]["mutual_floor"] == days[-1] and ledger.events == []
    # 旧版本留下的账本项没有首见日：同样只立基线，不把窗口里的存量净值补记成今天的收益。
    legacy = Ledger()
    legacy.funds = {CNY: {"last_seen_date": days[1], "last_seen_nav": "1.0000", "events": []}}
    assert legacy.see(record(rows), days[-1]) == []
    assert legacy.funds[CNY]["mutual_floor"] == days[-1] and legacy.funds[CNY]["last_seen_date"] == days[-1]


def test_stale_regressed_or_unreadable_evidence_is_ignored():
    d0, d1, d2, d3 = nav_days(4)
    ledger = Ledger()
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]), d1)
    paid = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
            (d2, "0.9900", "verified", "0.0100")]
    ledger.see(record(paid, asof=10), d2)
    before = json.dumps(ledger.funds, sort_keys=True)
    # 另一个进程手里更旧的证据（那时还没看到分红）不能把新结论改回去。
    stale = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"), (d2, "0.9900", "verified", "0")]
    assert ledger.see(record(stale, asof=9), d2) == []
    # 净值日回退、晚于今天的日期整笔跳过。
    assert ledger.see(record(paid[:2], asof=11), d2) == []
    assert ledger.see(record([*paid, (d3, "1.0000", "verified", "0")], asof=12), d2) == []
    # 逐日事实缺失或读不懂：整批不用。
    broken = record([*paid, (d3, "1.0000", "verified", "0")], asof=13)
    for damage in ({"state": "猜的"}, {"nav": "-1"}, {"dividend": "x"}, {"base_date": d3}):
        bad = json.loads(json.dumps(broken, default=str))
        bad[mutual_identity.MUTUAL_DAYS_KEY][d2].update(damage)
        assert ledger.see(bad, d3) == []
    missing = {key: value for key, value in broken.items() if key != mutual_identity.MUTUAL_DAYS_KEY}
    assert ledger.see(missing, d3) == []
    assert json.dumps(ledger.funds, sort_keys=True) == before
    # 只有单价的记录不入账。
    assert ledger.see({"date": d3, "nav": D("1.00"), "nav_only": True}, d3) == []


def test_pending_latest_day_is_booked_once_verified():
    d0, d1, d2 = nav_days(3)
    ledger = Ledger()
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]), d1)
    base = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]
    for state in ("coverage", "dividend", "boundary"):
        assert ledger.see(record([*base, (d2, "1.0100", state, "0")], asof=2), d2) == []
    booked, = ledger.see(record([*base, (d2, "1.0100", "verified", "0")], asof=3), d2)
    assert booked["nav_date"] == d2 and "catchup" not in booked and booked["rate"] == "1.0000"
    assert ledger.total() == D("100")


def test_catchup_bookings_do_not_feed_disclosure_timing():
    d0, d1, d2, d3 = nav_days(4)
    ledger = Ledger()
    ledger.see(record([(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]), d1)
    rows = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0"),
            (d2, "1.0100", "verified", "0"), (d3, "1.0200", "verified", "0")]
    ledger.see(record(rows, asof=2), d3)
    later = (date.fromisoformat(d3) + timedelta(days=3)).isoformat()
    assert nav_confirm_log.booking_pairs_from(ledger.funds and {"funds": ledger.funds}, later) == {CNY: [(d3, d3)]}


# ── 写盘路径：只有历史某天的证据变了也要处理，重复观测不重写 ─────────────────

def test_history_only_evidence_change_is_not_skipped_by_fast_path(tmp_path, monkeypatch):
    monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", tmp_path / "nav_confirm_log.json")
    nav_confirm_log._reset_mem_cache()
    d0, d1, d2, d3 = nav_days(4)
    base = [(d0, "1.0000", "verified", "0"), (d1, "1.0000", "verified", "0")]
    assert nav_confirm_log.observe_batch({CNY: record(base)}, d1) == 0
    first = [*base, (d2, "0.9900", "verified", "0"), (d3, "0.9900", "verified", "0")]
    assert nav_confirm_log.observe_batch({CNY: record(first, asof=2)}, d3) == 2
    stamp = (tmp_path / "nav_confirm_log.json").stat().st_mtime_ns
    assert nav_confirm_log.observe_batch({CNY: record(first, asof=2)}, d3) == 0
    assert (tmp_path / "nav_confirm_log.json").stat().st_mtime_ns == stamp
    # 最新两天的净值、涨幅、前值都没变，只有 d2 补上了每份 0.01 元的分红。
    late = [*base, (d2, "0.9900", "verified", "0.0100"), (d3, "0.9900", "verified", "0")]
    assert nav_confirm_log.observe_batch({CNY: record(late, asof=3)}, d3) == 1
    events = nav_confirm_log.load_log()["funds"][CNY]["events"]
    assert events[-1]["revision_of"] == d2 and events[-1]["dividend"] == "0.0100"
    # 进程重启（内存镜像清空）后再观测同一批证据：不重复入账。
    nav_confirm_log._reset_mem_cache()
    assert nav_confirm_log.observe_batch({CNY: record(late, asof=3)}, d3) == 0
    assert len(nav_confirm_log.load_log()["funds"][CNY]["events"]) == 3


def test_booked_income_matches_page_aggregation():
    days = nav_days(24)
    navs = [format(D("1.0000") + D("0.01") * i, "f") for i in range(24)]
    ledger = Ledger()
    for upto in range(2, 24):
        rows = window(days, navs, {}, upto)
        rows[1] = (*rows[1][:2], "boundary", "0")
        ledger.see(record(rows, asof=upto), days[upto])
    item = {"code": CNY, "shares": "10000", "cost": "10000", "created": days[0], "history": []}
    result = daily_pnl_service.compute_booked_daily_pnl([item], {"funds": ledger.funds}, days[23])
    # 连续滚动超过一个窗口后，最新一天入账 +100 元，没有夹带对旧账的冲销。
    assert result["booked_date"] == days[23] and result["booked_missing_count"] == 0
    assert result["per_code"][CNY] == {"amount": D("100"), "nav_dates": [days[23]]}

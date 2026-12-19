"""互认份额的逐日证据：分红判据、证据状态、已核实结论落盘沿用、记录整理与参照指数资格。仅用虚构份额和离线数据。"""
import json
from datetime import date, timedelta
from decimal import Decimal

import pytest

from core import config, hk_mutual, mutual_identity
from core.engine import official_fetch
from core.valuation import official_window

CNY = "968998"
KEY = "9999999998"
ROW = {"FCODE": CNY, "HKFCODE": KEY}
TODAY = date(2025, 6, 30)
D = Decimal


def workdays(count, start=date(2025, 1, 2)):
    days, cursor = [], start
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


def flat(days, nav="1.0000", total="1.0500"):
    """单价不变、副源累计净值恒比单价高 0.05 的窗口。"""
    return {day: nav for day in days}, {day: (D(nav), D(total)) for day in days}


def states(rows):
    return {row["FSRQ"]: row.get("PENDING", "verified") for row in rows}


def rates(rows):
    return {row["FSRQ"]: row["JZZZL"] for row in rows}


# ── 分红判据（发现 09）──────────────────────────────────────────────────────

def test_two_equal_dividends_with_one_step_verify_neither():
    days = workdays(10)
    prices, secondary = flat(days)
    # 副源在第 6 天起抬高 0.01，只有一个台阶；主源却在第 6、7 天各记一笔 0.01。
    for day in days[5:]:
        secondary[day] = (D("1.0000"), D("1.0600"))
    events = [(days[5], "0.0100"), (days[6], "0.0100")]
    got = states(hk_mutual.official_rows(prices, events, secondary))
    assert got[days[5]] == got[days[6]] == "dividend"


def test_two_equal_dividends_with_two_steps_verify_both():
    days = workdays(10)
    prices, secondary = flat(days)
    for day in days[5:]:
        secondary[day] = (D("1.0000"), D("1.0600"))
    for day in days[6:]:
        secondary[day] = (D("1.0000"), D("1.0700"))
    events = [(days[5], "0.0100"), (days[6], "0.0100")]
    rows = hk_mutual.official_rows(prices, events, secondary)
    got = states(rows)
    assert got[days[5]] == got[days[6]] == "verified"
    by_day = {row["FSRQ"]: row for row in rows}
    assert by_day[days[5]]["FHFCZ"] == by_day[days[6]]["FHFCZ"] == "0.0100"
    assert by_day[days[5]]["JZZZL"] == "1.0000"


def test_cent_sized_up_down_steps_are_not_rounding_noise():
    days = workdays(10)
    prices, secondary = flat(days)
    secondary[days[5]] = (D("1.0000"), D("1.0600"))     # +0.01 再 −0.01：不是四位小数的舍入
    got = states(hk_mutual.official_rows(prices, [], secondary))
    assert got[days[5]] == got[days[6]] == "dividend"
    assert got[days[9]] == "verified"


def test_last_digit_flicker_is_still_rounding_noise():
    days = workdays(10)
    prices, secondary = flat(days)
    secondary[days[5]] = (D("1.0000"), D("1.0501"))
    got = states(hk_mutual.official_rows(prices, [], secondary))
    assert all(state == "verified" for day, state in got.items() if day >= days[2])


def test_secondary_gap_spanning_record_date_still_matches():
    days = workdays(10)
    prices, secondary = flat(days)
    # 第 7 天除息 0.01；登记日第 6 天副源缺读数，台阶落在 (第 5 天, 第 7 天]。
    for day in days[6:]:
        prices[day] = "0.9900"
        secondary[day] = (D("0.9900"), D("1.0500"))
    del secondary[days[5]]
    rows = hk_mutual.official_rows(prices, [(days[6], "0.0100")], secondary)
    got = states(rows)
    assert got[days[5]] == got[days[6]] == "coverage"      # 自己或前一天没有副源读数
    assert got[days[7]] == "verified" and rates(rows)[days[7]] == "0.0000"


def test_large_negative_step_is_an_anomaly():
    days = workdays(10)
    prices, secondary = flat(days)
    for day in days[5:]:
        secondary[day] = (D("1.0000"), D("1.0400"))     # 累计分红不会减少
    got = states(hk_mutual.official_rows(prices, [], secondary))
    assert got[days[5]] == got[days[6]] == "dividend"
    assert got[days[9]] == "verified"


def test_anomalous_drop_also_disqualifies_its_paired_rise():
    days = workdays(12)
    prices, secondary = flat(days)
    secondary[days[6]] = (D("1.0000"), D("1.0600"))     # 第 7 天 +0.01、第 8 天 −0.01
    # 主源恰好在第 7 天记了一笔等额分红：成对的正台阶不能拿来核实它。
    got = states(hk_mutual.official_rows(prices, [(days[6], "0.0100")], secondary))
    assert got[days[6]] == "dividend"


# ── 逐日证据状态（发现 01）─────────────────────────────────────────────────

def test_states_distinguish_boundary_coverage_and_dividend():
    days = workdays(8)
    prices, secondary = flat(days)
    rows = hk_mutual.official_rows(prices, [], secondary)
    assert len(rows) == 8 and rows[-1]["FSRQ"] == days[0]
    got = states(rows)
    assert got[days[0]] == got[days[1]] == "boundary"
    assert all(got[day] == "verified" for day in days[2:])
    assert set(states(hk_mutual.official_rows(prices, None, secondary)).values()) == {"boundary", "coverage"}
    assert states(hk_mutual.official_rows(prices, [], None))[days[5]] == "coverage"
    conflict = {**secondary, days[4]: (D("1.1000"), D("1.1500"))}
    got = states(hk_mutual.official_rows(prices, [], conflict))
    assert got[days[4]] == got[days[5]] == "dividend"


def test_full_window_keeps_earliest_day_as_base_row():
    days = workdays(21)
    prices, secondary = flat(days)
    rows = hk_mutual.official_rows(prices, [], secondary)
    assert len(rows) == 21 and rows[-1] == {"FSRQ": days[0], "DWJZ": "1.0000", "LJJZ": "", "JZZZL": "",
                                             "PENDING": "boundary"}


# ── 已核实结论沿用（发现 01 / 06 / 10）─────────────────────────────────────

def test_verified_days_survive_secondary_outage():
    days = workdays(10)
    prices, secondary = flat(days)
    events = []
    known = hk_mutual.evidence_after({}, prices, events, secondary)
    assert sorted(known) == days[2:]
    assert known[days[5]] == ["1.0000", days[4], "1.0000", "0"]
    fresh = hk_mutual.official_rows(prices, events, secondary)
    outage = hk_mutual.official_rows(prices, events, None, known)
    # 第二早那天从没核实过：只是这次的原因从窗口边界变成了副源缺数。
    assert outage[:-2] == fresh[:-2] and states(outage)[days[1]] == "coverage"
    # 证据不足的日子不改写落盘记录。
    assert hk_mutual.evidence_after(known, prices, events, None) == known
    # 恢复后仍是同样的行。
    assert hk_mutual.official_rows(prices, events, secondary, known) == fresh


def test_rolling_window_keeps_rates_at_boundary():
    days = workdays(46)
    known = {}
    for end in range(21, 47):
        window = days[end - 21:end]
        prices, secondary = flat(window)
        rows = hk_mutual.official_rows(prices, [], secondary, known)
        known = hk_mutual.evidence_after(known, prices, [], secondary)
        got = states(rows)
        assert got[window[0]] == "boundary"
        if end > 22:
            assert got[window[1]] == "verified"     # 第二早那天此前已核实，滚到边界仍给涨幅
        assert all(got[day] == "verified" for day in window[2:])
    assert sorted(known) == days[2:46]


def test_evidence_is_trimmed_to_recent_days():
    days = workdays(70)
    known = {}
    for end in range(21, 71):
        prices, secondary = flat(days[end - 21:end])
        known = hk_mutual.evidence_after(known, prices, [], secondary)
    assert len(known) == hk_mutual._EVIDENCE_DAYS and max(known) == days[-1]


def test_revised_previous_nav_blocks_reuse():
    days = workdays(10)
    prices, secondary = flat(days)
    known = hk_mutual.evidence_after({}, prices, [], secondary)
    revised = {**prices, days[4]: "1.0010"}
    got = states(hk_mutual.official_rows(revised, [], None, known))
    assert got[days[5]] == "coverage" and got[days[4]] == "coverage"
    assert got[days[6]] == "verified"


def test_dividend_amount_change_blocks_reuse_unless_table_unavailable():
    days = workdays(10)
    prices, secondary = flat(days)
    for day in days[5:]:
        prices[day] = "0.9900"
        secondary[day] = (D("0.9900"), D("1.0500"))
    events = [(days[5], "0.0100")]
    known = hk_mutual.evidence_after({}, prices, events, secondary)
    assert known[days[5]][3] == "0.0100"
    # 分红表过期（不可用）：已核实的日子照常沿用，分红取落盘值。
    expired = {row["FSRQ"]: row for row in hk_mutual.official_rows(prices, None, None, known)}
    assert expired[days[5]]["JZZZL"] == "0.0000" and expired[days[5]]["FHFCZ"] == "0.0100"
    # 分红表改了金额：不沿用，副源没有覆盖时只算证据不全。
    changed = states(hk_mutual.official_rows(prices, [(days[5], "0.0200")], None, known))
    assert changed[days[5]] == "coverage"


def test_doubtful_day_invalidates_saved_evidence():
    days = workdays(10)
    prices, secondary = flat(days)
    known = hk_mutual.evidence_after({}, prices, [], secondary)
    stepped = {**secondary, **{day: (D("1.0000"), D("1.0600")) for day in days[6:]}}
    rows = hk_mutual.official_rows(prices, [], stepped, known)
    assert states(rows)[days[6]] == "dividend"
    after = hk_mutual.evidence_after(known, prices, [], stepped)
    assert days[6] not in after and days[9] in after


def test_overturned_evidence_is_not_revived_when_dividend_table_expires():
    days = workdays(10)
    prices, secondary = flat(days)
    for day in days[5:]:                       # 单价 1.0000 → 0.9900，两处来源当时都还没有这笔分红
        prices[day] = "0.9900"
        secondary[day] = (D("0.9900"), D("1.0400"))
    known = hk_mutual.evidence_after({}, prices, [], secondary)
    assert known[days[5]] == ["0.9900", days[4], "1.0000", "0"]
    # 主源分红表补上了这一天的 0.0100，当轮副源超时：这一天只算证据没取全，但落盘的「没有分红」已被推翻。
    paid = [(days[5], "0.0100")]
    assert states(hk_mutual.official_rows(prices, paid, None, known))[days[5]] == "coverage"
    known = hk_mutual.evidence_after(known, prices, paid, None)
    assert days[5] not in known and days[4] in known and days[6] in known
    # 之后分红表缓存过期、副源仍没恢复：不能把「没有分红、跌 1%」再拿出来（1 万份会凭空多亏 100 元）。
    expired = {row["FSRQ"]: row for row in hk_mutual.official_rows(prices, None, None, known)}
    assert expired[days[5]]["JZZZL"] == "" and expired[days[5]]["PENDING"] == "coverage"
    assert expired[days[6]]["JZZZL"] == "0.0000"
    # 两处来源都恢复后按含息涨幅核实。
    stepped = {**secondary, **{day: (D("0.9900"), D("1.0500")) for day in days[5:]}}
    final = {row["FSRQ"]: row for row in hk_mutual.official_rows(prices, paid, stepped, known)}
    assert final[days[5]]["JZZZL"] == "0.0000" and final[days[5]]["FHFCZ"] == "0.0100"


def test_revised_nav_drops_saved_evidence_even_without_secondary():
    days = workdays(10)
    prices, secondary = flat(days)
    known = hk_mutual.evidence_after({}, prices, [], secondary)
    # 副源缺数的一轮里 days[4] 的单价被修订：它自己和后一天（前值变了）的落盘结论都不再成立。
    revised = {**prices, days[4]: "1.0010"}
    after = hk_mutual.evidence_after(known, revised, [], None)
    assert days[4] not in after and days[5] not in after
    assert {day: after[day] for day in after} == {day: known[day] for day in known if day not in (days[4], days[5])}
    # 单价又改回去时不凭旧结论直接给涨幅，等两处来源重新核实。
    assert states(hk_mutual.official_rows(prices, [], None, after))[days[5]] == "coverage"
    # 分红表不可用的一轮不比金额：事实没变的日子照常保留。
    assert hk_mutual.evidence_after(known, prices, None, None) == known


def test_earliest_day_never_reused():
    days = workdays(10)
    prices, secondary = flat(days)
    known = hk_mutual.evidence_after({}, prices, [], secondary)
    got = states(hk_mutual.official_rows({d: prices[d] for d in days[3:]}, [], None, known))
    assert got[days[3]] == "boundary" and got[days[4]] == "verified"


# ── 落盘、重启与影子 ─────────────────────────────────────────────────────

@pytest.fixture()
def source(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    days = workdays(10)
    prices, secondary = flat(days)
    state = {"prices": prices, "secondary": secondary, "events": [["", days[5], "", "0.0100"]]}
    for day in days[5:]:
        prices[day] = "0.9900"
        secondary[day] = (D("0.9900"), D("1.0500"))
    monkeypatch.setattr(hk_mutual, "_prices", lambda *a, **k: dict(state["prices"]))
    monkeypatch.setattr(hk_mutual, "_secondary_window",
                        lambda *a, **k: None if state["secondary"] is None else dict(state["secondary"]))
    monkeypatch.setattr(hk_mutual, "dividends", lambda *a, **k: state["events"])
    state["days"] = days
    state["path"] = tmp_path / "hk_mutual" / f"{CNY}.evidence.json"
    return state


def restart(monkeypatch):
    monkeypatch.setattr(hk_mutual, "_catalog_memory", None)
    monkeypatch.setattr(hk_mutual, "_catalog_retry", None)
    monkeypatch.setattr(hk_mutual, "_dividend_retry", {})
    monkeypatch.setattr(hk_mutual, "_history_retry", {})


def test_evidence_survives_restart_and_secondary_outage(source, monkeypatch):
    fresh = hk_mutual._official(None, ROW, None)
    saved = json.loads(source["path"].read_text())
    assert saved["code"] == CNY and saved["key"] == KEY and isinstance(saved["ts"], (int, float))
    day = source["days"][5]
    assert saved["days"][day] == ["0.9900", source["days"][4], "1.0000", "0.0100"]
    restart(monkeypatch)
    source["secondary"] = None
    # 主流程副源中断：落盘结论沿用，涨幅与分红逐字相同（第二早那天本来就没核实过）。
    outage = hk_mutual._official(None, ROW, None)
    assert outage[:-2] == fresh[:-2] and json.loads(source["path"].read_text()) == saved
    # 影子读主轮此前落盘的副源快照，与首轮一致。
    restart(monkeypatch)
    assert hk_mutual._official(None, ROW, None, shadow=True) == fresh
    # 副源快照也没有了：影子照样按落盘结论给出涨幅。
    source["path"].with_name(f"{CNY}.secondary.json").unlink()
    assert hk_mutual._official(None, ROW, None, shadow=True) == outage


def test_shadow_is_read_only_and_matches_main(source, monkeypatch):
    shadow_first = hk_mutual._official(None, ROW, None, shadow=True)
    assert not source["path"].exists()
    assert set(states(shadow_first).values()) == {"boundary", "coverage"}
    main = hk_mutual._official(None, ROW, None)
    before = source["path"].read_bytes()
    stamp = source["path"].stat().st_mtime_ns
    assert hk_mutual._official(None, ROW, None, shadow=True) == main
    assert source["path"].read_bytes() == before and source["path"].stat().st_mtime_ns == stamp
    # 内容没变时主流程也不重写。
    hk_mutual._official(None, ROW, None)
    assert source["path"].stat().st_mtime_ns == stamp


def test_corrupt_or_foreign_evidence_is_ignored(source):
    hk_mutual._official(None, ROW, None)
    data = json.loads(source["path"].read_text())
    source["secondary"] = None
    for bad in ({**data, "key": "9999999997"}, {**data, "days": {source["days"][5]: [1, 2, 3, 4]}},
                {**data, "days": {source["days"][5]: ["0.9900", source["days"][4], "1.0000", "abc"]}}):
        source["path"].write_text(json.dumps(bad))
        source["path"].with_name(f"{CNY}.secondary.json").unlink(missing_ok=True)
        assert set(states(hk_mutual._official(None, ROW, None, shadow=True)).values()) == {"boundary", "coverage"}


def test_empty_secondary_window_keeps_previous_snapshot(source):
    hk_mutual._official(None, ROW, None)
    path = source["path"].with_name(f"{CNY}.secondary.json")
    before = path.read_bytes()
    source["secondary"] = {}
    hk_mutual._official(None, ROW, None)
    assert path.read_bytes() == before


# ── 记录整理 ─────────────────────────────────────────────────────────────

def test_parse_carries_daily_facts_and_dividend():
    days = workdays(6)
    prices, secondary = flat(days)
    rows = hk_mutual.official_rows(prices, [], secondary)
    act, _ = official_fetch.parse_official_records(rows, today=TODAY, mutual=True)
    facts = act[mutual_identity.MUTUAL_DAYS_KEY]
    assert sorted(facts) == days
    assert facts[days[0]] == {"nav": "1.0000", "state": "boundary"}
    assert facts[days[1]] == {"nav": "1.0000", "base_date": days[0], "base_nav": "1.0000", "state": "boundary"}
    assert facts[days[5]] == {"nav": "1.0000", "base_date": days[4], "base_nav": "1.0000", "state": "verified",
                              "dividend": "0"}
    assert act[mutual_identity.OFFICIAL_DIVIDEND_KEY] == "0" and "rate_pending" not in act
    assert json.loads(json.dumps(facts)) == facts
    assert isinstance(act[mutual_identity.MUTUAL_ASOF_KEY], float)
    public = official_window.public_actual(act)
    assert mutual_identity.MUTUAL_DAYS_KEY not in public and mutual_identity.MUTUAL_ASOF_KEY not in public
    assert public[mutual_identity.OFFICIAL_DIVIDEND_KEY] == "0"


def test_parse_asof_never_decreases():
    days = workdays(6)
    prices, secondary = flat(days)
    rows = hk_mutual.official_rows(prices, [], secondary)
    first = official_fetch.parse_official_records(rows, today=TODAY, mutual=True)[0][mutual_identity.MUTUAL_ASOF_KEY]
    second = official_fetch.parse_official_records(rows, today=TODAY, mutual=True)[0][mutual_identity.MUTUAL_ASOF_KEY]
    assert second >= first
    only, _ = official_fetch.parse_official_records(rows[:1], today=TODAY, mutual=True)
    assert mutual_identity.MUTUAL_ASOF_KEY not in only and mutual_identity.MUTUAL_DAYS_KEY not in only


def test_parse_pending_latest_reports_boundary_and_hides_baseline():
    days = workdays(2)
    prices, secondary = flat(days)
    act, _ = official_fetch.parse_official_records(hk_mutual.official_rows(prices, [], secondary),
                                                   today=TODAY, mutual=True)
    assert act["rate_pending"] == "boundary" and "base_nav" not in act
    assert mutual_identity.OFFICIAL_DIVIDEND_KEY not in act
    assert act[mutual_identity.MUTUAL_DAYS_KEY][days[1]]["base_nav"] == "1.0000"


def test_parse_window_still_twenty_days_and_ordinary_funds_unchanged():
    days = workdays(21)
    prices, secondary = flat(days)
    act, _ = official_fetch.parse_official_records(hk_mutual.official_rows(prices, [], secondary),
                                                   today=TODAY, mutual=True)
    assert len(act[official_window.OFFICIAL_WINDOW_KEY]) == 20 and len(act[mutual_identity.MUTUAL_DAYS_KEY]) == 21
    ordinary = [{"FSRQ": "2025-01-03", "DWJZ": "1.01", "LJJZ": "1.01", "JZZZL": "1.00"},
                {"FSRQ": "2025-01-02", "DWJZ": "1.00", "LJJZ": "1.00", "JZZZL": ""}]
    plain, _ = official_fetch.parse_official_records(ordinary, today=TODAY)
    assert not {mutual_identity.MUTUAL_DAYS_KEY, mutual_identity.MUTUAL_ASOF_KEY,
                mutual_identity.OFFICIAL_DIVIDEND_KEY, "rate_pending"} & set(plain)


# ── 参照指数登记资格（发现 11）──────────────────────────────────────────────

GOOD = {"algo_id": "INDEX", "anchor": "usNDX", "anchor_source": "manual", "fx_hedged": True}


@pytest.mark.parametrize("strategy, ready", [
    (GOOD, True),
    ({**GOOD, "fx_hedged": False}, True),
    ({key: value for key, value in GOOD.items() if key != "fx_hedged"}, False),
    ({**GOOD, "fx_hedged": "yes"}, False),
    ({**GOOD, "anchor": "sh000300"}, False),
    ({**GOOD, "anchor_source": "keyword"}, False),
    ({**GOOD, "algo_id": "BASIC"}, False),
    ({**GOOD, "anchor": "usNOPE"}, False),
    ("usNDX", False),
    (None, False),
])
def test_strategy_ready(strategy, ready):
    assert hk_mutual.strategy_ready(strategy) is ready


def test_daily_excluded_uses_strategy_ready():
    days = workdays(6)
    prices, secondary = flat(days)
    act, _ = official_fetch.parse_official_records(hk_mutual.official_rows(prices, [], secondary),
                                                   today=TODAY, mutual=True)
    assert not hk_mutual.daily_excluded({"actual": act, "strategy": GOOD}, CNY)
    assert hk_mutual.daily_excluded({"actual": act, "strategy": {"anchor": "sh000300"}}, CNY)
    assert hk_mutual.daily_excluded({"actual": act, "strategy": {**GOOD, "anchor": "sh000300"}}, CNY)
    assert not hk_mutual.daily_excluded({"strategy": {"anchor": "sh000300"}}, "990001")

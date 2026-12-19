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


def test_withdrawn_day_loses_its_saved_evidence():
    days = workdays(10)
    prices, secondary = flat(days)
    known = hk_mutual.evidence_after({}, prices, [], secondary)
    assert sorted(known) == days[2:]
    # 官方把列表中间的一天撤掉：那一天的结论作废；后一天的前值变了，也作废。
    gone = {day: nav for day, nav in prices.items() if day != days[5]}
    after = hk_mutual.evidence_after(known, gone, [], None)
    assert days[5] not in after and days[6] not in after and sorted(after) == days[2:5] + days[7:]
    # 这一天回到列表、两处来源都不可用：只算证据没取全，不凭撤掉之前的结论给涨幅。
    back = states(hk_mutual.official_rows(prices, None, None, after))
    assert back[days[5]] == "coverage" and back[days[6]] == "coverage" and back[days[7]] == "verified"
    # 最新一天被撤掉也一样。
    assert days[9] not in hk_mutual.evidence_after(known, {day: prices[day] for day in days[:9]}, [], None)
    # 比列表最早一天更早的是正常滚出去的历史：照旧保留，滚动窗口的沿用不受影响。
    rolled = hk_mutual.evidence_after(known, {day: prices[day] for day in days[4:]}, [], None)
    assert days[2] in rolled and days[3] in rolled and sorted(rolled) == days[2:]
    # 写盘再读回（重启）后结论不变。
    assert hk_mutual.evidence_after(json.loads(json.dumps(after)), gone, [], None) == after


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
    assert outage[:-2] == fresh[:-2] and json.loads(source["path"].read_text())["days"] == saved["days"]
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
    # 主流程再取一次：结论内容不变，只把「哪一次取数写的」推进到这一次（迟到的旧响应据此作废）。
    assert hk_mutual._official(None, ROW, None) == main
    again = json.loads(source["path"].read_text())
    assert again["days"] == json.loads(before)["days"] and again["ts"] >= json.loads(before)["ts"]


def interleaved(source, monkeypatch, *, late_window, newer_secondary):
    """先发出的取数（带 ``late_window``）在等副源时，后发出的取数（副源读数 ``newer_secondary``）先整个跑完。"""
    real = hk_mutual._secondary_window
    state = {"nested": None, "busy": False}

    def slow(*args, **kwargs):
        if state["busy"]:
            return real(*args, **kwargs)
        state["busy"] = True
        source["secondary"] = newer_secondary
        state["nested"] = hk_mutual._official(None, ROW, None)
        return late_window

    monkeypatch.setattr(hk_mutual, "_secondary_window", slow)
    try:
        with pytest.raises(ValueError):
            hk_mutual._official(None, ROW, None)
    finally:
        monkeypatch.setattr(hk_mutual, "_secondary_window", real)
    return state["nested"]


def test_late_older_response_cannot_write_back_an_overturned_conclusion(source, monkeypatch):
    days = source["days"]
    source["events"] = []                                   # 主源没有这笔分红
    flat_total = {day: (nav, nav + D("0.06")) for day, (nav, _total) in source["secondary"].items()}
    source["secondary"] = dict(flat_total)                 # 副源起初也没有台阶：两处都说没有分红
    first = hk_mutual._official(None, ROW, None)
    assert rates(first)[days[5]] == "-1.0000"
    assert json.loads(source["path"].read_text())["days"][days[5]][3] == "0"
    # 后发出的取数先返回：副源补上了分红台阶，与主源对不上，这一天的结论作废。
    stepped = {**flat_total, **{day: (D("0.9900"), D("1.0600")) for day in days[5:]}}
    newer = interleaved(source, monkeypatch, late_window=dict(flat_total), newer_secondary=stepped)
    assert states(newer)[days[5]] == "dividend"
    # 先发出的取数带着旧的副源读数晚到：整次作废，结论和副源快照都还是后一次写下的。
    saved = json.loads(source["path"].read_text())
    assert days[5] not in saved["days"]
    snapshot = json.loads(source["path"].with_name(f"{CNY}.secondary.json").read_text())
    assert snapshot["rows"][days[5]] == ["0.9900", "1.0600"]
    # 重启后副源中断：这一天只算证据没取全，不会回到「没有分红、跌 1%」。
    restart(monkeypatch)
    source["secondary"] = None
    outage = hk_mutual._official(None, ROW, None)
    assert states(outage)[days[5]] == "coverage" and rates(outage)[days[5]] == ""
    # 影子读到的副源快照和结论与主流程是同一份，不分叉。
    assert states(hk_mutual._official(None, ROW, None, shadow=True))[days[5]] == "dividend"
    source["secondary"] = stepped
    assert hk_mutual._official(None, ROW, None, shadow=True) == hk_mutual._official(None, ROW, None)


def test_late_older_response_is_dropped_even_when_newer_one_had_no_secondary(source, monkeypatch):
    days = source["days"]
    first = hk_mutual._official(None, ROW, None)
    before = json.loads(source["path"].read_text())
    # 后发出的取数没取到副源、结论内容也没变，但它已经把时刻推进；先发出的那次晚到时照样作废。
    newer = interleaved(source, monkeypatch, late_window=dict(source["secondary"]), newer_secondary=None)
    assert newer[:-2] == first[:-2]
    after = json.loads(source["path"].read_text())
    assert after["days"] == before["days"] and after["ts"] > before["ts"]
    # 作废的是迟到的那一次；之后正常发出的取数照常工作。
    source["secondary"] = {day: (D(nav), D("1.0500")) for day, nav in source["prices"].items()}
    assert hk_mutual._official(None, ROW, None) == first
    assert days[5] in json.loads(source["path"].read_text())["days"]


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


def test_rejected_late_fetch_does_not_publish_a_secondary_snapshot(source, monkeypatch):
    # 更晚的轮次没有副源读数。被拒的旧响应也不能给影子留下一个新快照。
    source["events"] = []
    old = {d: (nav, nav) for d, (nav, _) in source["secondary"].items()}
    interleaved(source, monkeypatch, late_window=old, newer_secondary=None)
    target = source["days"][5]
    assert states(hk_mutual._official(None, ROW, None, shadow=True))[target] == "coverage"


def test_overlapping_dividend_requests_cannot_publish_the_older_verdict(source, monkeypatch):
    # 先发的请求已经拿到副源，等待分红表时后发的请求也取得副源，还没有提交结论。
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    old_waiting, new_waiting, old_done = Event(), Event(), Event()
    stepped = source["secondary"]
    flat_total = {d: (nav, nav) for d, (nav, _) in stepped.items()}

    def bonus(session, *args, **kwargs):
        if session == "old":
            old_waiting.set()
            assert new_waiting.wait(5)
        else:
            new_waiting.set()
            assert old_done.wait(5)
        return []

    monkeypatch.setattr(hk_mutual, "dividends", bonus)
    monkeypatch.setattr(hk_mutual, "_secondary_window",
                        lambda session, *args: flat_total if session == "old" else stepped)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(hk_mutual._official, "old", ROW, None)
        assert old_waiting.wait(5)
        new = pool.submit(hk_mutual._official, "new", ROW, None)
        try:
            with pytest.raises(ValueError):
                old.result(timeout=6)
        finally:
            old_done.set()
        assert states(new.result(timeout=6))[source["days"][5]] == "dividend"


def test_clock_rollback_never_discards_committed_days(source, monkeypatch):
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    hk_mutual._official(None, ROW, None)
    saved = source["path"].read_bytes()
    source["secondary"] = None
    now -= 0.5
    with pytest.raises(ValueError):
        hk_mutual._official(None, ROW, None)
    assert source["path"].read_bytes() == saved
    now += 1
    assert rates(hk_mutual._official(None, ROW, None))[source["days"][5]] == "0.0000"


@pytest.mark.parametrize("failed", ["evidence", "secondary"])
def test_revocation_survives_failed_evidence_write_and_restart(source, monkeypatch, failed):
    target = source["days"][5]
    source["events"] = []
    stepped = source["secondary"]
    source["secondary"] = {day: (nav, nav) for day, (nav, _) in stepped.items()}
    assert rates(hk_mutual._official(None, ROW, None))[target] == "-1.0000"
    source["secondary"] = stepped
    save = config.save_json_file

    def fail(path, data, **kwargs):
        if path == source["path"].with_name(f"{CNY}.{failed}.json"):
            raise OSError("模拟提交中断")
        save(path, data, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(config, "save_json_file", fail)
        with pytest.raises(OSError):
            hk_mutual._official(None, ROW, None)
    restart(monkeypatch)
    source["secondary"] = None
    assert states(hk_mutual._official(None, ROW, None))[target] == "coverage"
    assert target not in json.loads(source["path"].read_text())["days"]
    assert states(hk_mutual._official(None, ROW, None, shadow=True))[target] in {"dividend", "coverage"}


def test_equal_clock_ticks_use_request_order(source, monkeypatch):
    now = hk_mutual.time.time()
    monkeypatch.setattr(hk_mutual.time, "time", lambda: now)
    interleaved(source, monkeypatch, late_window=source["secondary"], newer_secondary=None)
    assert json.loads(source["path"].read_text())["seq"] == 1


@pytest.mark.parametrize("filename, bad, reason", [
    ("evidence", b'{"secret-data":', "JSON"),
    ("secondary", b'\xff', "JSON"),
    ("evidence.request", b'{"ts":1,"seq":-1}', "序号"),
    ("evidence", b'{"ts":true}', "时间戳"),
    ("secondary", b'{"ts":99999999999}', "时钟"),
])
def test_unreadable_order_record_reports_what_to_check_without_overwriting(
        source, monkeypatch, caplog, filename, bad, reason):
    monkeypatch.setattr(hk_mutual, "catalog", lambda *a: {CNY: ROW})
    good = hk_mutual.latest(None, CNY)
    assert good
    path = source["path"].with_name(f"{CNY}.{filename}.json")
    saved = path.read_bytes()
    path.write_bytes(bad)
    for _ in range(3):
        restart(monkeypatch)
        assert hk_mutual.latest(None, CNY) == []
        assert path.read_bytes() == bad
    assert path.name in caplog.text and reason in caplog.text
    assert "secret-data" not in caplog.text and str(path.parent) not in caplog.text
    # 用本次测试留存的同批原件恢复，副源断数也能继续沿用，既有结论不会被覆盖为空。
    path.write_bytes(saved)
    source["secondary"] = None
    restart(monkeypatch)
    assert rates(hk_mutual.latest(None, CNY))[source["days"][5]] == "0.0000"


def test_shadow_explains_corrupt_record_and_leaves_it_untouched(source, monkeypatch, caplog):
    monkeypatch.setattr(hk_mutual, "_local_catalog", lambda *a: ({CNY: ROW}, None))
    hk_mutual._official(None, ROW, None)
    path = source["path"]
    path.write_bytes(b"{")
    assert hk_mutual.shadow_latest(None, CNY, None) == []
    assert path.name in caplog.text and "JSON" in caplog.text and path.read_bytes() == b"{"


def test_order_record_read_error_is_distinct_from_corruption(source, monkeypatch, caplog):
    from pathlib import Path

    monkeypatch.setattr(hk_mutual, "catalog", lambda *a: {CNY: ROW})
    assert hk_mutual.latest(None, CNY)
    path = source["path"]
    saved = path.read_bytes()
    original = Path.open

    def deny(self, *args, **kwargs):
        if self == path:
            raise PermissionError("secret-data")
        return original(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "open", deny)
        assert hk_mutual.latest(None, CNY) == []
    assert path.name in caplog.text and "PermissionError" in caplog.text
    assert "损坏" not in caplog.text and "secret-data" not in caplog.text
    assert path.read_bytes() == saved and hk_mutual.latest(None, CNY)

"""更新档位:入账账本回算、看一眼、正式类型起步档,以及落盘、重启与换进程续接。"""
import json
from datetime import date, datetime, timedelta

import pytest

from core import disclosure_timing as timing
from core import nav_confirm_log


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=timing.CN)


MON, TUE = date(2026, 11, 16), date(2026, 11, 17)      # 相邻两个交易日;11-13 是周五,11-14 / 15 是周末
FRI, THU, WED = date(2026, 11, 13), date(2026, 11, 12), date(2026, 11, 11)


def row(day, nav="1.2345"):
    return {"FSRQ": day.isoformat(), "DWJZ": nav}


CLOCK = {"now": None}       # world 夹具把 timing._now 换成读它;None = 真实时钟


def look(code, rows, moment, seconds=1):
    """在给定时刻取到净值列表:请求开始于 ``moment``、``seconds`` 秒后结束(不落到真实时钟)。
    文件锁内判新旧用的「此刻」也拨到这一刻(真实运行里两者本来就是同一个时钟)。"""
    CLOCK["now"] = moment + timedelta(seconds=seconds)
    return timing.observe(code, rows, moment.timestamp(), moment.timestamp() + seconds)


def trading_days(end, count):
    out, cursor = [], end
    while len(out) < count:
        if timing.trading_calendar.is_trading_day(cursor):
            out.append(cursor)
        cursor -= timedelta(days=1)
    return list(reversed(out))


def booked_events(end, count, lag):
    """最近 ``count`` 个交易日各入账一条、净值日落后 ``lag`` 个交易日。"""
    days = trading_days(end, count + lag)
    return [{"nav_date": days[i].isoformat(), "booked_date": days[i + lag].isoformat(), "nav": "1", "base_nav": "1"}
            for i in range(count)]


@pytest.fixture
def world(tmp_path, monkeypatch):
    """独立的数据目录:入账账本、档位文件、正式资料都在 tmp 下;进程内缓存清空。"""
    monkeypatch.setattr(timing.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", tmp_path / "nav_confirm_log.json")
    monkeypatch.delenv("FC_DISCLOSURE_TIMING", raising=False)
    monkeypatch.setitem(CLOCK, "now", None)
    monkeypatch.setattr(timing, "_now", lambda: CLOCK["now"] or datetime.now(timing.CN))
    nav_confirm_log._reset_mem_cache()
    timing._reset_memo()

    class World:
        root = tmp_path

        @staticmethod
        def ledger(funds):
            (tmp_path / "nav_confirm_log.json").write_text(
                json.dumps({"funds": {code: {"events": events} for code, events in funds.items()}}), encoding="utf-8")

        @staticmethod
        def state():
            return json.loads((tmp_path / "disclosure_lag.json").read_text(encoding="utf-8"))

        @staticmethod
        def new_process():
            nav_confirm_log._reset_mem_cache()
            timing._reset_memo()

    yield World
    nav_confirm_log._reset_mem_cache()
    timing._reset_memo()


# 香港互认份额不共用境内交易日和类型起步档。
def test_mutual_disclosure_learns_only_common_sessions_and_survives_restart(world):
    code = "968999"
    day = date(2026, 7, 2)
    # 香港 7 月 1 日休市，7 月 2 日 T+1 回到 6 月 30 日。
    assert timing.target_day(day, 1, mutual=True) == "2026-06-30"
    assert timing.target_day(day, 1) == "2026-07-01"
    assert timing.target_day(date(2026, 7, 1), 0, mutual=True) is None
    assert timing.next_trading_day(date(2026, 6, 30), mutual=True) == day
    assert timing.ledger_lags([("2026-06-30", "2026-07-02"), ("2026-07-01", "2026-07-02")],
                              mutual=True) == [1]
    assert timing.read_profiles([code], day)[code]["status"] == "learning"
    assert timing.offline_lag(timing.offline_tables(world.root, day), code, ftype="股票型") is None
    assert not look(code, [row(date(2026, 7, 1))], at(day, 23))
    assert look(code, [row(date(2026, 6, 30))], at(day, 23))
    world.new_process()
    state = timing.capture_profiles([code], day)
    assert state["profiles"][code]["lag"] == 1
    assert state["identity"][0][0] == code
    with pytest.raises(NotImplementedError):
        timing.target_day(date(2039, 3, 10), 1, mutual=True)


def test_mutual_disclosure_remembers_ledger_without_using_catchup(world):
    code = "968998"
    events = booked_events(MON, 6, 2)
    events.append(dict(events[-1], nav_date=FRI.isoformat(), catchup=True))
    world.ledger({code: events})
    assert look(code, [row(FRI)], at(TUE, 9))
    assert world.state()["funds"][code]["ledger"]["sample_count"] == 6
    world.ledger({})
    world.new_process()
    profile = timing.read_profiles([code], TUE)[code]
    assert (profile["source"], profile["lag"]) == ("ledger_saved", 2)


def test_mutual_fetch_observes_only_main_results(monkeypatch):
    from core.data import FETCHER
    code = "968997"
    calls = []
    monkeypatch.setattr("core.hk_mutual.latest", lambda *_: [row(FRI)])
    monkeypatch.setattr(timing, "observe", lambda code, rows, _ts: calls.append((code, rows)))
    assert FETCHER.get_nav_raw(code) == [row(FRI)]
    FETCHER.get_nav_raw(code, on_request=lambda: True)
    assert calls == [(code, [row(FRI)])]


# ── 看一眼 ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("latest,lag", [(MON, 0), (FRI, 1), (THU, 2)])
def test_morning_look_counts_trading_days_behind_previous_session(latest, lag):
    assert timing.snapshot_lag(latest.isoformat(), at(TUE, 9)) == {
        "lag": lag, "window": "morning", "ref_day": MON.isoformat()}


@pytest.mark.parametrize("latest,lag", [(TUE, 0), (MON, 1), (FRI, 2)])
def test_night_look_uses_today_as_reference(latest, lag):
    assert timing.snapshot_lag(latest.isoformat(), at(TUE, 23)) == {
        "lag": lag, "window": "night", "ref_day": TUE.isoformat()}


def test_weekend_look_uses_last_session_before_the_weekend():
    saturday = date(2026, 11, 14)
    assert timing.snapshot_lag(FRI.isoformat(), at(saturday, 10))["lag"] == 0
    assert timing.snapshot_lag(THU.isoformat(), at(saturday, 10)) == {
        "lag": 1, "window": "closed_day", "ref_day": FRI.isoformat()}


def test_publishing_hours_only_decide_when_today_is_already_out():
    assert timing.snapshot_lag(TUE.isoformat(), at(TUE, 19)) == {
        "lag": 0, "window": "same_day", "ref_day": TUE.isoformat()}
    assert timing.snapshot_lag(MON.isoformat(), at(TUE, 19)) is None, "可能是当天档还没出,也可能是 T+1 已出"


def test_window_edges():
    assert timing.snapshot_lag(MON.isoformat(), at(TUE, 13, 29))["window"] == "morning"
    assert timing.snapshot_lag(MON.isoformat(), at(TUE, 13, 30)) is None
    assert timing.snapshot_lag(MON.isoformat(), at(TUE, 22, 29)) is None
    assert timing.snapshot_lag(MON.isoformat(), at(TUE, 22, 30))["window"] == "night"


def test_look_refuses_to_guess():
    assert timing.snapshot_lag(WED.isoformat(), at(TUE, 9)) is None, "落后超过两个交易日"
    assert timing.snapshot_lag(TUE.isoformat(), at(TUE, 9)) is None, "上午就有今天的净值,不在三档的正常情形里"
    assert timing.snapshot_lag((TUE + timedelta(days=1)).isoformat(), at(TUE, 23)) is None, "未来日期"


def test_look_skips_the_morning_after_a_long_holiday_but_not_that_night():
    day = date(2026, 1, 5)
    found = None
    while day < date(2026, 12, 31):
        if timing.trading_calendar.is_trading_day(day) and (day - timing.previous_trading_day(day)).days > timing.MAX_GAP_DAYS:
            found = day
            break
        day += timedelta(days=1)
    assert found is not None, "2026 年应当有长假"
    previous = timing.previous_trading_day(found)
    assert timing.snapshot_lag(previous.isoformat(), at(found, 9)) is None, "假期里可能有基金补公布,上午不看"
    assert timing.snapshot_lag(previous.isoformat(), at(found, 23))["lag"] == 1


# ── 入账账本 ─────────────────────────────────────────────────────────────────

def test_ledger_lags_follow_booking_order_and_skip_weekend_bookings():
    pairs = [("2026-11-12", "2026-11-13"), ("2026-11-13", "2026-11-14"), ("2026-11-13", "2026-11-16"),
             ("2026-11-17", "2026-11-16"), ("bad", "2026-11-16")]
    assert timing.ledger_lags(pairs) == [1, 1]
    many = [(d.isoformat(), d.isoformat()) for d in trading_days(MON, 30)]
    assert timing.ledger_lags(many) == [0] * timing.LEDGER_WINDOW


def test_booking_pairs_from_drops_revisions_bridges_today_and_expired():
    data = {"funds": {"021189": {"events": [
        {"nav_date": "2026-09-01", "booked_date": "2026-09-02"},                                   # 超出保留期
        {"nav_date": "2026-11-11", "booked_date": "2026-11-12"},
        {"nav_date": "2026-11-10", "booked_date": "2026-11-12", "gap_from": "2026-11-06"},          # 跨多日补记
        {"nav_date": "2026-11-11", "booked_date": "2026-11-13", "revision_of": "2026-11-11"},       # 修订
        {"nav_date": "2026-11-12", "booked_date": "2026-11-13"},
        {"nav_date": "2026-11-16", "booked_date": "2026-11-17"},                                   # 今天入账的不看
        {"nav_date": "9999-99-99", "booked_date": "2026-11-13"}, "junk"]}, "x": "junk"}}
    assert nav_confirm_log.booking_pairs_from(data, "2026-11-17") == {
        "021189": [("2026-11-11", "2026-11-12"), ("2026-11-12", "2026-11-13")]}
    assert nav_confirm_log.booking_pairs_from(data, "not-a-day") == {}
    assert nav_confirm_log.booking_pairs_from([], "2026-11-17") == {}


def test_backdated_booking_changes_the_profile_only_from_the_next_day(world):
    """官净流跨零点补写的一笔(入账日早于写入当天)在写入当天不改档,次日起计入,且间隔按入账日算。"""
    world.ledger({"270042": booked_events(FRI, 4, 0)})                  # 4 条当天档:还不够单独定档
    # 周一的净值周一 23:40 已可入账,周二 00:05 才写入
    result = nav_confirm_log.observe_codes(
        {"270042": {"date": MON.isoformat(), "nav": "1.01", "base_nav": "1.00", "rate": 1.0,
                    "base_date": FRI.isoformat()}},
        today_iso=TUE.isoformat(), booked_days={"270042": MON.isoformat()})
    assert result.appended == 1
    same_day = timing.read_profiles(("270042",), TUE)["270042"]
    assert (same_day["status"], same_day["sample_count"]) == ("learning", 4), "写入当天不改档"
    world.new_process()
    next_day = timing.read_profiles(("270042",), TUE + timedelta(days=1))["270042"]
    assert (next_day["lag"], next_day["status"], next_day["source"], next_day["sample_count"]) == (
        0, "identified", "ledger", 5)


def test_retention_floor_matches_the_ledger_prune():
    """账本剪旧事件用的下限与读取用的下限相同:剪掉的本来就不看,剪不剪结果一样。"""
    floor = (TUE - timedelta(days=nav_confirm_log._RETENTION_DAYS)).isoformat()
    before = (TUE - timedelta(days=nav_confirm_log._RETENTION_DAYS + 1)).isoformat()
    funds = {"a": {"events": [{"nav_date": before, "booked_date": before}, {"nav_date": floor, "booked_date": floor}]}}
    kept = nav_confirm_log.booking_pairs_from({"funds": funds}, TUE.isoformat())
    assert nav_confirm_log._prune(funds, TUE.isoformat()) is True
    assert nav_confirm_log.booking_pairs_from({"funds": funds}, TUE.isoformat()) == kept == {"a": [(floor, floor)]}


# ── 起步档 ───────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("ftype,names,expected", [
    ("指数型-股票", "鹏华国证石油天然气ETF联接C", 0),
    ("债券型-混合二级", "", 0), ("混合型-偏股", "", 0), ("股票型", "", 0), ("商品", "黄金ETF联接", 0),
    ("QDII-普通股票", "嘉实全球互联网", 1), ("QDII-商品", "易方达黄金主题", 1), ("QDII-纯债", "华夏大中华信用债", 1),
    ("QDII-普通股票", "摩根日本精选股票(QDII)A", 0),
    ("指数型-海外股票", "国泰纳斯达克100指数", 1),
    ("指数型-海外股票", "天弘恒生科技ETF联接C 恒生科技指数", 0),
    ("指数型-海外股票", "华泰柏瑞中韩半导体ETF联接 中证韩交所中韩半导体指数", 0),
    ("FOF-稳健型", "", None), ("QDII-FOF", "", None), ("货币型", "", None), ("基金", "", None),
    ("", "x", None), (None, "x", None),
])
def test_official_type_prior(ftype, names, expected):
    assert timing.official_prior(ftype, names) == expected


# ── 三个来源合成 ─────────────────────────────────────────────────────────────

def test_ledger_alone_decides_with_enough_history():
    assert timing.resolve([1] * 10)["lag"] == 1
    found = timing.resolve([0] * 9 + [1] + [0] * 8 + [1, 0])
    assert (found["lag"], found["status"], found["source"], found["sample_count"]) == (0, "identified", "ledger", 20)
    assert found["counts"] == {"0": 18, "1": 2}
    assert timing.resolve([2] * 5)["lag"] == 2


def test_one_late_day_does_not_shake_an_established_fund():
    assert timing.resolve([1] * 17 + [2, 1, 1])["lag"] == 1
    assert timing.resolve([1] * 19 + [2])["lag"] == 1, "最近一条晚出也不留缺"


def test_rhythm_change_is_followed_after_five_consecutive_days():
    assert timing.resolve([0] * 15 + [1] * 5)["lag"] == 1
    mid = timing.resolve([0] * 16 + [1] * 4)
    assert (mid["lag"], mid["status"]) == (None, "unstable"), "换档途中不到九成也不到连续五条"


def test_mixed_history_is_unstable():
    found = timing.resolve([0, 1] * 8)
    assert (found["lag"], found["status"], found["source"]) == (None, "unstable", "ledger")


def test_look_and_prior_fill_in_until_the_ledger_has_history():
    look = {"lag": 1, "window": "morning"}
    assert timing.resolve([], look, 0) == {**timing.resolve([], look), "lag": 1, "source": "snapshot"}
    assert timing.resolve([], None, 0)["source"] == "official_type"
    empty = timing.resolve([], None, None)
    assert (empty["lag"], empty["status"], empty["source"]) == (None, "learning", None)
    assert timing.resolve([1, 1], {"lag": 0})["lag"] == 0, "两条不够推翻看一眼"
    assert timing.resolve([0, 0, 1, 0, 0, 0], {"lag": 0})["lag"] == 0, "容一条晚出"
    assert timing.resolve([0, 1, 1, 0, 0, 0], {"lag": 0})["status"] == "unstable"
    assert timing.resolve([0, 1, 0, 0, 1, 0])["status"] == "learning", "没有起步值、账本又不一致:继续等"


def test_ledger_corrects_a_wrong_first_look_within_three_days():
    found = timing.resolve([1, 1, 1], {"lag": 0}, 0)
    assert (found["lag"], found["source"]) == (1, "ledger")


@pytest.mark.parametrize("count", [3, 4])
def test_a_few_ledger_rows_alone_do_not_decide(count):
    """Review A-3:没有看一眼、起步档或已存档位时,账本不满 5 条不单独定档(3 条只用于推翻已有依据)。"""
    found = timing.resolve([2] * count)
    assert (found["lag"], found["status"], found["source"], found["sample_count"]) == (None, "learning", None, count)
    assert timing.resolve([2] * 5)["lag"] == 2


def test_saved_ledger_verdict_outranks_the_first_look_and_the_prior():
    """Review A-1:账本以前定出来、另存下来的档位排在看一眼和起步档前面。"""
    saved = {"lag": 1, "sample_count": 12, "confirmed_on": "2026-09-28"}
    found = timing.resolve([], {"lag": 0}, 0, saved)
    assert (found["lag"], found["status"], found["source"], found["sample_count"]) == (1, "identified", "ledger_saved", 0)
    assert timing.resolve([1, 1], {"lag": 0}, 0, saved)["source"] == "ledger_saved"
    changed = timing.resolve([0, 0, 0], {"lag": 0}, 0, saved)
    assert (changed["lag"], changed["source"]) == (0, "ledger"), "节奏真换了:新入账记录三条一致即推翻已存档位"
    assert timing.resolve([1, 0, 0, 1, 0, 0], None, None, saved)["status"] == "unstable"
    for junk in ({"lag": True}, {"lag": 3}, {"lag": "1"}, "junk", None):
        assert timing.resolve([], {"lag": 0}, None, junk)["source"] == "snapshot"


def test_bool_or_out_of_range_inputs_never_become_a_lag():
    assert timing.resolve([], {"lag": True}, True)["status"] == "learning"
    assert timing.resolve([3] * 12)["status"] == "unstable"
    assert timing.resolve([3] * 5, {"lag": 1})["status"] == "unstable"


# ── 看一眼落盘、重启与换进程 ─────────────────────────────────────────────────

def test_new_fund_is_decided_on_the_spot_in_stable_hours(world):
    assert look("021189", [row(FRI), row(THU)], at(TUE, 9))
    saved = world.state()["funds"]["021189"]["snapshot"]
    assert saved == {"lag": 1, "window": "morning", "ref_day": MON.isoformat(), "nav_date": FRI.isoformat(),
                     "observed_at": "2026-11-17T09:00:01+08:00"}
    profile = timing.read_profiles(("021189",), TUE)["021189"]
    assert (profile["lag"], profile["status"], profile["source"]) == (1, "identified", "snapshot")


def test_first_look_is_kept_across_restart_and_other_processes(world):
    look("021189", [row(FRI)], at(TUE, 9))
    before = (world.root / "disclosure_lag.json").read_bytes()
    world.new_process()                                             # 重启 / 构建子进程新起:内存清空
    assert timing.read_profiles(("021189",), TUE)["021189"]["lag"] == 1
    assert look("021189", [row(TUE)], at(TUE, 23)) is False, "已有记录不再看,也不覆盖"
    world.new_process()
    assert look("021189", [row(MON)], at(TUE, 23)) is False
    assert (world.root / "disclosure_lag.json").read_bytes() == before


def test_publishing_hours_wait_for_the_night_round(world):
    assert look("021189", [row(MON)], at(TUE, 16)) is False
    assert not (world.root / "disclosure_lag.json").exists()
    assert timing.read_profiles(("021189",), TUE)["021189"]["status"] == "learning"
    assert look("021189", [row(MON)], at(TUE, 22, 35))      # 当晚定时刷新后再看一眼
    assert timing.read_profiles(("021189",), TUE)["021189"]["lag"] == 1


def test_same_day_net_value_decides_even_in_publishing_hours(world):
    assert look("110020", [row(TUE)], at(TUE, 19, 30))
    assert world.state()["funds"]["110020"]["snapshot"]["window"] == "same_day"


def test_request_straddling_a_window_edge_is_not_recorded(world):
    assert look("021189", [row(MON)], at(TUE, 13, 29), seconds=61) is False


def test_funds_the_ledger_already_decides_are_not_looked_at(world):
    world.ledger({"110020": booked_events(MON, 12, 0)})
    assert look("110020", [row(MON)], at(TUE, 9)) is True, "账本定出来的档位另存一份"
    saved = world.state()["funds"]["110020"]
    assert saved == {"ledger": {"lag": 0, "sample_count": 12, "confirmed_on": TUE.isoformat()}}, "不记看一眼"
    profile = timing.read_profiles(("110020",), TUE)["110020"]
    assert (profile["lag"], profile["source"], profile["sample_count"]) == (0, "ledger", 12)
    before = (world.root / "disclosure_lag.json").read_bytes()
    world.new_process()
    assert look("110020", [row(TUE)], at(TUE, 23)) is False, "档位没变不再写盘"
    assert (world.root / "disclosure_lag.json").read_bytes() == before


def test_three_or_four_ledger_rows_still_get_a_first_look(world):
    """Review A-3:账本只有三四条时还算不上「自己能定档」,照常看一眼留依据。"""
    world.ledger({"110020": booked_events(MON, 4, 0)})
    assert timing.read_profiles(("110020",), TUE)["110020"]["status"] == "learning"
    assert look("110020", [row(MON)], at(TUE, 9)) is True
    assert world.state()["funds"]["110020"]["snapshot"]["lag"] == 0


SEP_FRI, SEP_MON = date(2026, 9, 25), date(2026, 9, 28)      # 账本 45 天保留期之外的一段


def test_ledger_verdict_survives_after_the_ledger_rows_expire(world):
    """Review A-1:长时间停机 / 暂停跟踪后账本记录过期,已经定出来的档位不消失。"""
    world.ledger({"161128": booked_events(SEP_FRI, 12, 2)})
    assert timing.read_profiles(("161128",), SEP_MON)["161128"]["source"] == "ledger"
    assert look("161128", [row(SEP_FRI)], at(SEP_MON, 9)) is True
    world.new_process()
    later = timing.read_profiles(("161128",), TUE)["161128"]      # 11-17:那 12 条都已超过保留期
    assert (later["lag"], later["status"], later["source"], later["sample_count"]) == (2, "identified", "ledger_saved", 0)
    assert timing.offline_lag(timing.offline_tables(world.root, TUE), "161128") == 2, "离线口径一致"


def test_a_first_look_the_ledger_overruled_does_not_come_back(world):
    """Review A-1:看一眼看错、被账本纠正过;账本记录过期后不得退回那次看一眼。"""
    days = trading_days(SEP_FRI, 14)
    assert look("270042", [row(days[0])], at(days[1], 9)) is True          # 最早那天上午:最新净值就是上一交易日 → 看成当天档
    assert world.state()["funds"]["270042"]["snapshot"]["lag"] == 0
    world.ledger({"270042": booked_events(SEP_FRI, 12, 1)})                 # 之后账本攒出来的是 T+1
    assert look("270042", [row(SEP_FRI)], at(SEP_MON, 9)) is True
    assert world.state()["funds"]["270042"]["ledger"]["lag"] == 1
    assert world.state()["funds"]["270042"]["snapshot"]["lag"] == 0, "看一眼的原始记录不改"
    world.new_process()
    later = timing.read_profiles(("270042",), TUE)["270042"]
    assert (later["lag"], later["source"]) == (1, "ledger_saved")
    # 账本后来又定出别的档位:存档跟着换
    world.ledger({"270042": booked_events(MON, 12, 0)})
    world.new_process()
    assert look("270042", [row(MON)], at(TUE, 9)) is True
    assert world.state()["funds"]["270042"]["ledger"] == {"lag": 0, "sample_count": 12, "confirmed_on": TUE.isoformat()}


def test_three_rows_that_overrule_the_first_look_are_saved_too(world):
    """账本只有三条、还不够单独定档,但已经否掉了那次看一眼:这也是账本的结论,同样存档,过期后看一眼不回来。"""
    days = trading_days(SEP_FRI, 5)
    assert look("270042", [row(days[0])], at(days[1], 9)) is True          # 看成当天档
    world.ledger({"270042": booked_events(SEP_FRI, 3, 1)})                 # 账本三条都是 T+1
    assert timing.resolve([1, 1, 1])["status"] == "learning", "三条还不够单独定档"
    profile = timing.read_profiles(("270042",), SEP_MON)["270042"]
    assert (profile["lag"], profile["source"], profile["sample_count"]) == (1, "ledger", 3)
    assert look("270042", [row(SEP_FRI)], at(SEP_MON, 9)) is True
    assert world.state()["funds"]["270042"]["ledger"] == {
        "lag": 1, "sample_count": 3, "confirmed_on": SEP_MON.isoformat()}
    assert look("270042", [row(SEP_FRI)], at(SEP_MON, 10)) is False, "档位没变不再写盘"
    world.new_process()
    later = timing.read_profiles(("270042",), TUE)["270042"]              # 那三条已超过保留期
    assert (later["lag"], later["status"], later["source"], later["sample_count"]) == (1, "identified", "ledger_saved", 0)


def _switching_ledger():
    """一只基金先当天入账 20 条,之后改成 T+1 入账 6 条;返回 (账本事件, 旧结论那天, 新结论那天, 最后一个净值日)。"""
    days = trading_days(SEP_MON, 8)
    events = booked_events(days[0], 20, 0) + [
        {"nav_date": days[i - 1].isoformat(), "booked_date": days[i].isoformat(), "nav": "1", "base_nav": "1"}
        for i in range(1, 7)]
    return events, days[1], days[7], days[6]


def test_a_late_older_verdict_does_not_overwrite_a_newer_one(world):
    """复审 A:取数任务算完旧结论后挂起,别的任务已经存下更新的档位;旧任务回来不得把它盖回去。"""
    events, old_day, new_day, last_nav = _switching_ledger()
    world.ledger({"270042": events})
    assert timing.read_profiles(("270042",), old_day)["270042"]["lag"] == 0, "旧的那天:账本说当天"
    assert look("270042", [row(last_nav)], at(new_day, 9)) is True
    newer = {"lag": 1, "sample_count": 20, "confirmed_on": new_day.isoformat()}
    assert world.state()["funds"]["270042"]["ledger"] == newer
    before = (world.root / "disclosure_lag.json").read_bytes()

    world.new_process()
    assert look("270042", [row(old_day)], at(old_day, 9)) is False, "晚到的旧结论:放弃"
    assert timing._remember_ledger("270042") is False
    assert (world.root / "disclosure_lag.json").read_bytes() == before

    world.ledger({})                                                      # 账本记录过期 + 重启
    world.new_process()
    later = timing.read_profiles(("270042",), TUE)["270042"]
    assert (later["lag"], later["status"], later["source"]) == (1, "identified", "ledger_saved")


def test_the_ledger_verdict_is_judged_again_inside_the_lock(world, monkeypatch):
    """锁外看到「要存档」,进文件锁时别的进程已经先写了:按盘上最新内容重新判,不拿锁外的结论去盖。"""
    world.ledger({"161128": booked_events(SEP_FRI, 12, 2), "270042": booked_events(SEP_FRI, 12, 1)})
    real = timing._update_state
    other = {}

    def another_process_writes_first(code, key, value, **kwargs):
        if key == "ledger" and code in other:
            real(code, key, other.pop(code), keep_existing=False)
        return real(code, key, value, **kwargs)

    monkeypatch.setattr(timing, "_update_state", another_process_writes_first)

    # 别的进程刚存下同一档位:不重写(存档日期保持它写的那个)
    other["161128"] = {"lag": 2, "sample_count": 11, "confirmed_on": SEP_FRI.isoformat()}
    assert look("161128", [row(SEP_FRI)], at(SEP_MON, 9)) is False
    assert world.state()["funds"]["161128"]["ledger"] == {
        "lag": 2, "sample_count": 11, "confirmed_on": SEP_FRI.isoformat()}

    # 别的进程存下的是日期更晚的另一档:这一次的结论过时了,放弃
    newer = {"lag": 0, "sample_count": 12, "confirmed_on": TUE.isoformat()}
    other["270042"] = dict(newer)
    assert look("270042", [row(SEP_FRI)], at(SEP_MON, 9)) is False
    assert world.state()["funds"]["270042"]["ledger"] == newer

    # 盘上是日期更早的另一档:照常按当前账本改写
    world.ledger({"161128": booked_events(SEP_FRI, 12, 1)})
    world.new_process()
    assert look("161128", [row(SEP_FRI)], at(SEP_MON, 9)) is True
    assert world.state()["funds"]["161128"]["ledger"] == {
        "lag": 1, "sample_count": 12, "confirmed_on": SEP_MON.isoformat()}


def test_an_older_task_resuming_after_an_unchanged_reconfirmation_writes_nothing(world, monkeypatch):
    """复审 A 第二轮:存档是 T+1;旧任务按当时的账本算出当天档、进锁前挂起;之后账本又攒出 T+1,
    新任务复核「档位没变」所以什么都没写。旧任务回来时不能凭自己那天的结论写回当天档——
    文件锁内一律拿进锁那一刻的日期和盘上当前的账本重新判。"""
    days = trading_days(SEP_MON, 14)
    early = booked_events(days[1], 12, 1) + [
        {"nav_date": days[i].isoformat(), "booked_date": days[i].isoformat(), "nav": "1", "base_nav": "1"}
        for i in range(2, 7)]                                            # 之后 5 条当天入账
    later = early + [
        {"nav_date": days[i - 1].isoformat(), "booked_date": days[i].isoformat(), "nav": "1", "base_nav": "1"}
        for i in range(7, 13)]                                           # 再之后 6 条 T+1
    saved = {"lag": 1, "sample_count": 12, "confirmed_on": days[0].isoformat()}
    timing._update_state("270042", "ledger", saved, keep_existing=False)
    world.ledger({"270042": early})
    world.new_process()
    assert timing.read_profiles(("270042",), days[7])["270042"]["lag"] == 0, "旧任务那天:账本最近五条都是当天"
    real, paused = timing._update_state, []

    def old_task_is_suspended_before_the_lock(code, key, value, **kwargs):
        if not paused:
            paused.append(True)
            world.ledger({"270042": later})                               # 挂起期间账本继续攒
            world.new_process()
            assert look("270042", [row(days[12])], at(days[13], 9)) is False, "新任务:档位没变,不写"
        return real(code, key, value, **kwargs)

    monkeypatch.setattr(timing, "_update_state", old_task_is_suspended_before_the_lock)
    before = (world.root / "disclosure_lag.json").read_bytes()
    old_task_started = at(days[7], 9)
    assert timing.observe("270042", [row(days[6])], old_task_started.timestamp(),
                          old_task_started.timestamp() + 1) is False, "旧任务恢复:此刻账本说 T+1,与存档相同"
    assert paused and (world.root / "disclosure_lag.json").read_bytes() == before
    assert world.state()["funds"]["270042"]["ledger"] == saved

    monkeypatch.setattr(timing, "_update_state", real)
    world.ledger({})                                                      # 账本过期 + 重启
    world.new_process()
    later_profile = timing.read_profiles(("270042",), TUE)["270042"]
    assert (later_profile["lag"], later_profile["source"]) == (1, "ledger_saved")


def test_the_saved_verdict_is_dated_by_the_moment_of_the_lock(world, monkeypatch):
    """存档的日期是进锁那一刻的日期,结论是账本那一刻的结论——不是任务动身那天的。"""
    days = trading_days(SEP_MON, 8)
    world.ledger({"161128": booked_events(days[7], 12, 2)})
    real = timing._update_state

    def lock_is_taken_days_later(code, key, value, **kwargs):
        CLOCK["now"] = at(TUE, 9)                                         # 任务挂起到 11-17 才拿到锁
        return real(code, key, value, **kwargs)

    monkeypatch.setattr(timing, "_update_state", lock_is_taken_days_later)
    started = at(days[7], 9)
    wrote = timing.observe("161128", [row(days[5])], started.timestamp(), started.timestamp() + 1)
    assert wrote is False, "到进锁时那些入账记录都已过保留期,账本此刻不定档:不写"
    assert not (world.root / "disclosure_lag.json").exists()


def test_a_late_older_official_type_does_not_overwrite_a_newer_one(world, monkeypatch):
    """复审 A 第二轮:盘上 09:00 是 QDII;09:05 抓到「境内」的旧任务挂起;09:06 的新任务再次确认 QDII
    (内容没变,但把确认时刻推进到 09:06);旧任务回来时盘上那条不早于它,放弃。"""
    def clock(hour, minute):
        CLOCK["now"] = at(TUE, hour, minute)

    clock(9, 0)
    assert timing.record_official("021189", "QDII-普通股票", "纳指") is True
    real, paused = timing._update_state, []

    def old_task_is_suspended_before_the_lock(code, key, value, **kwargs):
        if not paused:
            paused.append(True)
            clock(9, 6)
            assert timing.record_official("021189", "QDII-普通股票", "纳指") is True, "同内容的新确认也留痕"
        return real(code, key, value, **kwargs)

    monkeypatch.setattr(timing, "_update_state", old_task_is_suspended_before_the_lock)
    clock(9, 5)
    assert timing.record_official("021189", "指数型-股票", "旧资料") is False
    assert world.state()["funds"]["021189"]["official"] == {
        "ftype": "QDII-普通股票", "names": "纳指", "fetched_at": "2026-11-17T09:06:00+08:00"}

    monkeypatch.setattr(timing, "_update_state", real)
    clock(9, 6)
    assert timing.record_official("021189", "指数型-股票", "同一秒") is False, "同一时刻:先写的为准"
    clock(9, 7)
    assert timing.record_official("021189", "指数型-股票", "真换了") is True
    assert world.state()["funds"]["021189"]["official"]["ftype"] == "指数型-股票"
    long_type = "指数型-" + "股" * 200
    assert timing.record_official("999999", long_type, "x") is True
    assert len(world.state()["funds"]["999999"]["official"]["ftype"]) == 80


def test_three_rows_that_agree_with_the_first_look_change_nothing(world):
    """账本三条与看一眼一致:没有新结论,不存档、不重写文件,来源仍是看一眼。"""
    days = trading_days(SEP_FRI, 5)
    assert look("270042", [row(days[0])], at(days[1], 9)) is True
    before = (world.root / "disclosure_lag.json").read_bytes()
    world.ledger({"270042": booked_events(SEP_FRI, 3, 0)})
    assert look("270042", [row(SEP_FRI)], at(SEP_MON, 9)) is False
    assert (world.root / "disclosure_lag.json").read_bytes() == before
    assert timing.read_profiles(("270042",), SEP_MON)["270042"]["source"] == "snapshot"


@pytest.mark.parametrize("rows", [[], [{"FSRQ": "2026-11-16", "DWJZ": "--"}, row(FRI)], [{"FSRQ": "bad", "DWJZ": "1"}],
                                  "junk", [row(MON, nav=True)]])
def test_unreadable_latest_row_is_ignored(world, rows):
    assert look("021189", rows, at(TUE, 9)) is False
    assert not (world.root / "disclosure_lag.json").exists()


def test_switched_off_does_nothing(world, monkeypatch):
    monkeypatch.setenv("FC_DISCLOSURE_TIMING", "0")
    assert look("021189", [row(FRI)], at(TUE, 9)) is False
    assert timing.record_official("021189", "QDII-普通股票", "x") is False

    class Fetcher:
        def get_nav_raw(self, *_a, **_k):
            raise AssertionError("关闭后不应出网")

        search_funds = get_nav_raw

    timing.adapt_new_fund("021189", "x", Fetcher())
    assert not (world.root / "disclosure_lag.json").exists()


def test_invalid_mode_is_treated_as_off(world, monkeypatch):
    monkeypatch.setenv("FC_DISCLOSURE_TIMING", "secret-value")
    assert timing.mode() == "0"


def test_corrupt_file_is_never_trusted_or_silently_overwritten(world):
    path = world.root / "disclosure_lag.json"
    path.write_text("{broken", encoding="utf-8")
    assert timing.read_profiles(("021189",), TUE)["021189"]["status"] == "learning"
    assert path.read_text(encoding="utf-8") == "{broken", "只读路径不写回"
    assert look("021189", [row(FRI)], at(TUE, 9))
    assert [p.read_text(encoding="utf-8") for p in world.root.glob("disclosure_lag.json.invalid-*")] == ["{broken"]
    assert world.state()["funds"]["021189"]["snapshot"]["lag"] == 1


def _fail_reads_of(monkeypatch, name, times=1):
    """让名为 ``name`` 的文件接下来 ``times`` 次读取抛 I/O 错误(文件本身完好)。"""
    from pathlib import Path
    real = Path.read_bytes
    left = {"n": times}

    def flaky(self):
        if self.name == name and left["n"] > 0:
            left["n"] -= 1
            raise OSError("temporary I/O failure")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", flaky)
    return left


def test_a_failed_read_is_not_treated_as_a_corrupt_file(world, monkeypatch):
    """Review A-2:文件完好、只是这一次读不出来 —— 写路径不隔离、不重建、不写,原记录都在。"""
    assert look("021189", [row(FRI)], at(TUE, 9))
    path = world.root / "disclosure_lag.json"
    before = path.read_bytes()
    world.new_process()
    left = _fail_reads_of(monkeypatch, "disclosure_lag.json", times=99)   # 这一轮里只读路径与锁内的读取全部失败
    assert look("161128", [row(THU)], at(TUE, 9)) is False, "读不出来就不写"
    assert left["n"] < 99, "确实读过、也确实失败了"
    left["n"] = 0                                                           # 读盘恢复
    assert path.read_bytes() == before
    assert not list(world.root.glob("disclosure_lag.json.invalid-*"))
    assert look("161128", [row(THU)], at(TUE, 9)) is True, "读盘恢复后照常记"
    assert sorted(world.state()["funds"]) == ["021189", "161128"]


def test_only_the_locked_read_failing_still_writes_nothing(world, monkeypatch):
    """只读路径读到了、轮到锁内那一次读失败:同样不写、不隔离;已有记录原样留着。"""
    assert look("021189", [row(FRI)], at(TUE, 9))
    path = world.root / "disclosure_lag.json"
    before = path.read_bytes()
    real = timing._update_state

    def locked_read_fails(*args, **kwargs):
        left = _fail_reads_of(monkeypatch, "disclosure_lag.json", times=1)
        try:
            return real(*args, **kwargs)
        finally:
            left["n"] = 0

    monkeypatch.setattr(timing, "_update_state", locked_read_fails)
    assert look("161128", [row(THU)], at(TUE, 9)) is False
    assert path.read_bytes() == before
    assert not list(world.root.glob("disclosure_lag.json.invalid-*"))


def test_a_failed_read_is_not_cached_as_an_empty_answer(world, monkeypatch):
    """Review A-2:读盘失败那一次按没有记录处理,但不能把空结论钉在进程里。"""
    assert look("021189", [row(FRI)], at(TUE, 9))
    world.new_process()
    left = _fail_reads_of(monkeypatch, "disclosure_lag.json")
    assert timing.read_profiles(("021189",), TUE)["021189"]["status"] == "learning"
    assert left["n"] == 0
    found = timing.read_profiles(("021189",), TUE)["021189"]
    assert (found["lag"], found["status"], found["source"]) == (1, "identified", "snapshot"), "同一进程下一次读就恢复"


def test_a_failed_read_of_the_official_file_is_not_cached_either(world, monkeypatch):
    (world.root / "valuation_profile.json").write_text(json.dumps({"funds": {
        "270042": {"name": "广发纳斯达克100", "facts": {"ftype": "指数型-海外股票", "short_name": "广发纳指100ETF联接"}},
    }}), encoding="utf-8")
    world.ledger({})
    _fail_reads_of(monkeypatch, "valuation_profile.json")
    assert timing.read_profiles(("270042",), TUE)["270042"]["status"] == "learning"
    found = timing.read_profiles(("270042",), TUE)["270042"]
    assert (found["lag"], found["source"]) == (1, "official_type")


@pytest.mark.parametrize("payload", [
    {"schema": 2, "funds": {}}, {"schema": True, "funds": {}}, {"schema": 1, "funds": []},
    {"schema": 1, "funds": {"021189": {"snapshot": {"lag": 3, "window": "night", "nav_date": "2026-11-13",
                                                    "ref_day": "2026-11-16", "observed_at": "2026-11-17T09:00:00+08:00"}}}},
    {"schema": 1, "funds": {"021189": {"snapshot": {"lag": 1, "window": "night", "nav_date": "2026-11-13",
                                                    "ref_day": "2026-11-16", "observed_at": "2026-11-17T09:00:00"}}}},
    {"schema": 1, "funds": {"021189": {"extra": 1}}},
    {"schema": 1, "funds": {"021189": {"official": {"ftype": 1, "names": "", "fetched_at": "2026-11-17T09:00:00+08:00"}}}},
    {"schema": 1, "funds": {"021189": {"ledger": {"lag": 3, "sample_count": 12, "confirmed_on": "2026-11-17"}}}},
    {"schema": 1, "funds": {"021189": {"ledger": {"lag": True, "sample_count": 12, "confirmed_on": "2026-11-17"}}}},
    {"schema": 1, "funds": {"021189": {"ledger": {"lag": 1, "sample_count": -1, "confirmed_on": "2026-11-17"}}}},
    {"schema": 1, "funds": {"021189": {"ledger": {"lag": 1, "sample_count": 12, "confirmed_on": "20261117"}}}},
    {"schema": 1, "funds": {"021189": {"ledger": {"lag": 1, "sample_count": 12}}}},
])
def test_bad_shapes_are_rejected(payload):
    with pytest.raises((ValueError, TypeError, KeyError)):
        timing._valid_state(payload)


# ── 读取、身份与一天之内不变 ─────────────────────────────────────────────────

def test_profile_does_not_move_within_the_day(world):
    """今天入账的记录今天不算,明天才算:改档从下一天生效。"""
    events = booked_events(MON, 12, 0)
    world.ledger({"110020": events})
    before = timing.read_profiles(("110020",), TUE)["110020"]
    late = [{"nav_date": d.isoformat(), "booked_date": TUE.isoformat(), "nav": "1", "base_nav": "1"} for d in (THU, FRI)]
    world.ledger({"110020": events + late})
    assert timing.read_profiles(("110020",), TUE)["110020"] == before
    tomorrow = timing.read_profiles(("110020",), TUE + timedelta(days=1))["110020"]
    assert tomorrow["sample_count"] == 14 and tomorrow["counts"] == {"0": 12, "2": 1, "3": 1}


def test_identity_only_changes_with_the_verdict(world, monkeypatch):
    from core import timeutil
    monkeypatch.setattr(timeutil, "today_bjt", lambda: TUE)
    world.ledger({"110020": booked_events(MON, 12, 0)})
    before = timing.file_identities(("110020", "021189"))
    assert before == (("021189", (None, "learning", None)), ("110020", (0, "identified", "ledger")))
    look("270023", [row(FRI)], at(TUE, 9))           # 别的基金被看一眼
    world.ledger({"110020": booked_events(MON, 12, 0) + [{"nav_date": TUE.isoformat(), "booked_date": TUE.isoformat()}]})
    assert timing.file_identities(("110020", "021189")) == before
    look("021189", [row(FRI)], at(TUE, 9))
    assert timing.file_identities(("110020", "021189"))[0] == ("021189", (1, "identified", "snapshot"))


def test_capture_detects_a_change_during_the_read(world, monkeypatch):
    from core import timeutil
    monkeypatch.setattr(timeutil, "today_bjt", lambda: TUE)
    snapshot = timing.capture_profiles(("021189",), TUE)
    assert snapshot == {"identity": (("021189", (None, "learning", None)),),
                        "profiles": {"021189": timing.read_profiles(("021189",), TUE)["021189"]}}
    real = timing.read_profiles

    def racing(codes, day):
        out = real(codes, day)
        look("021189", [row(FRI)], at(TUE, 9))
        return out

    monkeypatch.setattr(timing, "read_profiles", racing)
    with pytest.raises(timing.ProfileSnapshotChanged):
        timing.capture_profiles(("021189",), TUE)


def test_returned_profiles_are_private_copies(world):
    world.ledger({"110020": booked_events(MON, 12, 0)})
    first = timing.read_profiles(("110020",), TUE)
    first["110020"]["lag"] = 9
    first["110020"]["counts"]["0"] = 0
    assert timing.read_profiles(("110020",), TUE)["110020"]["lag"] == 0


def test_unreadable_inputs_degrade_to_unavailable(world, monkeypatch):
    def boom(_today):
        raise OSError("disk")
    monkeypatch.setattr(nav_confirm_log, "booking_pairs", boom)
    found = timing.read_profiles(("110020",), TUE)["110020"]
    assert (found["lag"], found["status"]) == (None, "unavailable")


def test_missing_ledger_is_not_cached_as_an_answer(world):
    assert timing.read_profiles(("110020",), TUE)["110020"]["status"] == "learning"
    world.ledger({"110020": booked_events(MON, 12, 0)})
    assert timing.read_profiles(("110020",), TUE)["110020"]["lag"] == 0


# ── 正式类型:加基金时记下的优先,其次正式分类资料 ─────────────────────────────

def test_prior_comes_from_add_time_record_then_from_the_profile_file(world):
    (world.root / "valuation_profile.json").write_text(json.dumps({"funds": {
        "270042": {"name": "广发纳斯达克100", "facts": {"ftype": "指数型-海外股票", "short_name": "广发纳指100ETF联接"}},
        "012349": {"name": "自己起的名字", "facts": {"ftype": "指数型-海外股票", "index_name": "恒生科技指数"}},
        "005216": {"name": "南方全天候策略(FOF)C", "facts": {"ftype": "FOF-稳健型"}},
        "bad": "junk"}}), encoding="utf-8")
    found = timing.read_profiles(("270042", "012349", "005216", "999999"), TUE)
    assert [(found[c]["lag"], found[c]["source"]) for c in ("270042", "012349", "005216", "999999")] == [
        (1, "official_type"), (0, "official_type"), (None, None), (None, None)]
    CLOCK["now"] = at(TUE, 9)
    assert timing.record_official("999999", "指数型-股票", "某境内指数")
    assert timing.record_official("999999", "指数型-股票", "某境内指数") is False, "同一时刻的重复记录不写盘"
    CLOCK["now"] = at(TUE, 9, 1)
    assert timing.read_profiles(("999999",), TUE)["999999"]["lag"] == 0
    assert timing.record_official("270042", "FOF-稳健型", "") and timing.read_profiles(("270042",), TUE)["270042"]["lag"] == 1, \
        "加基金时记下的类型给不出起步档时,退回正式分类资料"


def test_adding_a_fund_pulls_latest_net_value_and_official_type(world):
    calls = []

    class Fetcher:
        def get_nav_raw(self, code, page_size=5):
            calls.append(("nav", code, page_size))
            look(code, [row(MON)], at(TUE, 16))     # 公布时段:看一眼定不了
            return []

        def search_funds(self, keyword, limit=20):
            calls.append(("search", keyword, limit))
            return [{"code": "000001", "name": "别的基金", "category": "股票型"},
                    {"code": keyword, "name": "国泰纳斯达克100指数", "category": "QDII-普通股票"}]

    timing.adapt_new_fund("160213", "国泰纳指", Fetcher())
    assert calls == [("nav", "160213", 3), ("search", "160213", 5)]
    official = world.state()["funds"]["160213"]["official"]
    assert (official["ftype"], official["names"]) == ("QDII-普通股票", "国泰纳斯达克100指数")
    found = timing.read_profiles(("160213",), TUE)["160213"]
    assert (found["lag"], found["source"]) == (1, "official_type")
    look("160213", [row(MON)], at(TUE, 23, 5))           # 当晚复核
    found = timing.read_profiles(("160213",), TUE)["160213"]
    assert (found["lag"], found["source"]) == (1, "snapshot")


def test_adding_a_fund_survives_upstream_failures(world, caplog):
    class Fetcher:
        def get_nav_raw(self, *_a, **_k):
            raise RuntimeError("upstream")

        def search_funds(self, *_a, **_k):
            raise RuntimeError("upstream")

    timing.adapt_new_fund("160213", "国泰纳指", Fetcher())
    assert not (world.root / "disclosure_lag.json").exists()


def test_net_value_fetch_feeds_the_look(world, monkeypatch):
    from core import data as core_data
    seen = []
    monkeypatch.setattr(timing, "observe", lambda code, rows, started: seen.append((code, rows)))

    class Response:
        status_code = 200
        headers = {}
        content = json.dumps({"Data": {"LSJZList": [row(MON), {"FSRQ": "2026-11-13", "DWJZ": ""}]}}).encode()

        def json(self):
            return json.loads(self.content)

    class Session:
        def get(self, *_a, **_k):
            return Response()

    fetcher = core_data.DataFetcher()
    rows = fetcher.get_nav_raw("021189", page_size=3, session=Session())
    assert seen and seen[0][0] == "021189" and seen[0][1][0] == row(MON)
    assert all(isinstance(item, dict) for item in rows)

    class Failing:
        def get(self, *_a, **_k):
            raise OSError("down")

    seen.clear()
    assert fetcher.get_nav_raw("021189", page_size=3, session=Failing()) == []
    assert seen == [], "取数失败不看"


# ── 离线脚本入口 ─────────────────────────────────────────────────────────────

def test_offline_tables_read_plain_files_without_touching_caches(world):
    world.ledger({"110020": booked_events(MON, 12, 0), "021189": booked_events(MON, 2, 1)})
    look("270023", [row(FRI)], at(TUE, 9))
    tables = timing.offline_tables(world.root, TUE)
    assert timing.offline_lag(tables, "110020") == 0
    assert timing.offline_lag(tables, "270023") == 1
    assert timing.offline_lag(tables, "021189") is None
    assert timing.offline_lag(tables, "021189", ftype="QDII-普通股票", names="南方亚太精选") == 1
    assert timing.offline_lag(timing.offline_tables(world.root / "missing", TUE), "110020") is None

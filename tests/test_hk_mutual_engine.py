"""人民币互认份额 · 估值引擎与官净流影子：同日官净复用、影子重启续接、标签更正、参照指数资格。仅用虚构份额与离线数据。"""
import copy
import json
from decimal import Decimal

import pytest

from core import config, hk_mutual, mutual_identity, nav_confirm_log
from core.data import FETCHER
from core.engine import monitor as monitor_mod
from core.engine import official_fetch
from core.engine import official_stream as osm
from core.engine.monitor import LiveMonitorEngine
from core.valuation import evaluation

CNY = "968998"
PLAIN = "990001"
D = Decimal
SRC = {mutual_identity.OFFICIAL_SOURCE_KEY: mutual_identity.OFFICIAL_SOURCE}
READY = {"algo_id": "INDEX", "anchor": "hkHSI", "desc": "示例参照", "anchor_source": "manual", "fx_hedged": True}


def verified(day="2025-01-08", nav="1.2100", base_day="2025-01-07", base_nav="1.2000", rate=0.8333, window=None):
    act = {"date": day, "nav": D(nav), "ljjz": None, "rate": rate, "base_nav": D(base_nav), "base_date": base_day,
           **SRC}
    act["official_window"] = window if window is not None else {base_day.replace("-", ""): 0.0,
                                                                  day.replace("-", ""): rate}
    return act


def pending(reason, day="2025-01-08", nav="1.2100", window=None):
    act = {"date": day, "nav": D(nav), "ljjz": None, "rate": None, "rate_pending": reason, **SRC}
    act["official_window"] = window if window is not None else {"20250107": 0.0, day.replace("-", ""): None}
    return act


# ── 06 同日官净：互认份额不再整份沿用旧记录 ───────────────────────────────────────

@pytest.mark.parametrize("reason", ["coverage", "boundary", "dividend"])
def test_pending_mutual_record_is_returned_as_fetched(reason, monkeypatch):
    fetched = pending(reason)
    monkeypatch.setattr(FETCHER, "get_nav_raw", lambda code, page_size=3: [{"FSRQ": "2025-01-08"}])
    monkeypatch.setattr(official_fetch, "parse_official_records",
                        lambda records, today, mutual: (copy.deepcopy(fetched), {"unusable": ()}))
    engine = LiveMonitorEngine()
    # 盘上与进程里都有同一净值日、同一单价的已核实版本，但前值可能已被修正：不能整份拿来顶替。
    old = verified(base_nav="1.1900", rate=1.6807)
    engine._nav_cache[CNY] = old
    engine._nav_cache_ts[CNY] = 0
    got = engine.get_actual_nav(CNY, cache={CNY: {"actual": copy.deepcopy(old)}})
    assert got == fetched
    poll = engine._nav_polls[CNY]
    # 不进普通基金的涨幅等待期；净值照常给出，五分钟后按短周期重取。
    assert poll.deadline_m is None and poll.retry_m is None
    assert engine._official_ttl(got) == engine._NAV_CACHE_TTL_STALE


def test_same_mutual_nav_special_case_is_gone():
    assert not hasattr(monitor_mod, "_same_mutual_nav")


# ── 07 / 10 影子：重取间隔与主流程同一套，重启后不丢待核状态 ───────────────────────

@pytest.fixture
def fresh_ttl(monkeypatch):
    # 净值日按「此刻已是最新」处理：普通情况下是 24 小时长周期。
    monkeypatch.setattr(LiveMonitorEngine, "_nav_cache_ttl", lambda self, day: self._NAV_CACHE_TTL_FRESH)


class Clock:
    def __init__(self):
        self.w = 1_736_300_000.0
        self.m = 5000.0

    def wall(self):
        return self.w

    def mono(self):
        return self.m


def shadow(tmp_path, clock):
    stream = osm.OfficialStream(fetch_raw=lambda code: [], wall=clock.wall, mono=clock.mono,
                                today=lambda: "2025-01-10", path_fn=lambda: tmp_path / "official_stream.json")
    stream._loaded = True
    return stream


def fetched_state(act, clock):
    st = osm._CodeState(act=act, fetched_m=clock.m, last_fetch_wall=clock.w,
                        last={**osm._jsonable(osm._actual_view(act)), "seen_at": clock.w})
    st.seen_dates.add(osm._ymd(act["date"]))
    return st


def restart(tmp_path, clock, states, *, drop_flags=False):
    before = shadow(tmp_path, clock)
    before._codes.update(states)
    assert before._persist(before._generation, final=True)
    if drop_flags:          # 升级前的旧文件：只记了净值日和抓取时刻
        data = json.loads((tmp_path / "official_stream.json").read_text(encoding="utf-8"))
        for row in data["codes"].values():
            row.pop("act_flags", None)
        (tmp_path / "official_stream.json").write_text(json.dumps(data), encoding="utf-8")
    after = shadow(tmp_path, clock)
    with after._lock:
        after._install(after._load_file())
    return before, after


@pytest.mark.parametrize("act, short", [
    (pending("coverage"), True),
    (pending("boundary"), True),
    (pending("dividend"), True),
    ({"date": "2025-01-08", "nav": D("1.2100"), "nav_only": True}, True),
    (verified(), False),
])
def test_shadow_due_time_survives_restart(act, short, tmp_path, fresh_ttl):
    clock = Clock()
    before, after = restart(tmp_path, clock, {CNY: fetched_state(act, clock)})
    expected = LiveMonitorEngine._NAV_CACHE_TTL_STALE if short else LiveMonitorEngine._NAV_CACHE_TTL_FRESH
    # 影子与主流程同一个判据：重启前后的下次到期一致。
    assert before._due_m(before._codes[CNY]) - clock.m == expected == LiveMonitorEngine()._official_ttl(act)
    assert after._due_m(after._codes[CNY]) - clock.m == expected


def test_old_shadow_file_without_flags_polls_mutual_share_on_short_cycle(tmp_path, fresh_ttl):
    clock = Clock()
    plain = {"date": "2025-01-08", "nav": D("1.1"), "rate": 0.5, "base_nav": D("1.0945"), "base_date": "2025-01-07"}
    _, after = restart(tmp_path, clock, {CNY: fetched_state(verified(), clock), PLAIN: fetched_state(plain, clock)},
                       drop_flags=True)
    # 读不出来源与待核状态：互认份额宁可五分钟后多取一次；普通基金照旧。
    assert after._due_m(after._codes[CNY]) - clock.m == LiveMonitorEngine._NAV_CACHE_TTL_STALE
    assert after._due_m(after._codes[PLAIN]) - clock.m == LiveMonitorEngine._NAV_CACHE_TTL_FRESH
    assert after._codes[PLAIN].act == {"date": "2025-01-08"}


def test_older_pending_day_keeps_both_flows_on_the_short_cycle(tmp_path, fresh_ttl):
    clock, engine = Clock(), LiveMonitorEngine()
    days = [("2025-01-02", "1.1900"), ("2025-01-03", "1.1900"), ("2025-01-06", "1.2000"), ("2025-01-07", "1.2100"),
            ("2025-01-08", "1.2200"), ("2025-01-09", "1.2300")]

    def record(states):
        return ledger_record([(day, nav, states.get(day, "verified"), "0") for day, nav in days])

    # 最新一天已核实，窗口里 01-07 的分红还对不上：主流程和影子都按五分钟取，不各睡各的一整天。
    waiting = record({"2025-01-07": "dividend"})
    assert waiting["rate"] is not None and engine._official_ttl(waiting) == engine._NAV_CACHE_TTL_STALE
    assert engine._official_ttl(record({"2025-01-08": "coverage"})) == engine._NAV_CACHE_TTL_STALE
    # 全部核实，或只剩最早两天没核实（它们不可能再核实出来）：照旧长周期。
    assert engine._official_ttl(record({})) == engine._NAV_CACHE_TTL_FRESH
    assert engine._official_ttl(record({"2025-01-03": "boundary"})) == engine._NAV_CACHE_TTL_FRESH
    # 影子重启后只还原到期标记，没有逐日事实：结论随标记续接，下次到期不变。
    before, after = restart(tmp_path, clock, {CNY: fetched_state(waiting, clock)})
    assert before._due_m(before._codes[CNY]) - clock.m == engine._NAV_CACHE_TTL_STALE
    assert after._due_m(after._codes[CNY]) - clock.m == engine._NAV_CACHE_TTL_STALE
    assert mutual_identity.MUTUAL_DAYS_KEY not in after._codes[CNY].act
    _, settled = restart(tmp_path, clock, {CNY: fetched_state(record({}), clock)})
    assert settled._due_m(settled._codes[CNY]) - clock.m == engine._NAV_CACHE_TTL_FRESH
    # 普通基金的记录里出现同名字段也不受影响。
    plain = {"date": "2025-01-09", "nav": D("1.1"), "rate": 0.5, "days_pending": True}
    assert engine._official_ttl(plain) == engine._NAV_CACHE_TTL_FRESH


# ── 10 影子与主流程共用同一条入账基线 ──────────────────────────────────────────

def ledger_record(rows, asof=1.0):
    """rows: [(净值日, 单价, 状态, 每份分红)]，旧 → 新。整理成取数层给账本的官方记录（同账本专测）。"""
    evidence = {}
    for index, (day, nav, state, cash) in enumerate(rows):
        info = {"nav": nav, "state": state if index else "boundary"}
        if index:
            info.update(base_date=rows[index - 1][0], base_nav=rows[index - 1][1])
            if state == "verified":
                info["dividend"] = cash
        evidence[day] = info
    day, nav, state, cash = rows[-1]
    act = {"date": day, "nav": D(nav), "rate": None, "ljjz": None, **SRC,
           mutual_identity.MUTUAL_DAYS_KEY: evidence, mutual_identity.MUTUAL_ASOF_KEY: asof}
    base = D(rows[-2][1])
    act.update(rate=float(((D(nav) + D(cash)) / base - 1) * 100), base_nav=base, base_date=rows[-2][0], dividend=cash)
    return act


ROWS = [("2025-01-06", "1.2000", "verified", "0"), ("2025-01-07", "1.2100", "verified", "0"),
        ("2025-01-08", "1.2200", "verified", "0"), ("2025-01-09", "1.2300", "verified", "0")]


class Main:
    """主流程的账本：每次观测写盘再读回。"""

    def __init__(self, funds=None):
        self.funds = funds or {}

    def see(self, act, today="2025-01-10"):
        plan = nav_confirm_log.plan_events(self.funds, {CNY: act}, today)
        self.funds = json.loads(json.dumps({**self.funds, **plan.baseline}, default=str))
        return osm._jsonable(plan.events_by_code.get(CNY, []))

    @property
    def entry(self):
        return copy.deepcopy(self.funds.get(CNY))


def shadow_sees(stream, st, act, disk_ledger):
    """影子的一次账本干跑：读到的盘上账本项是 `disk_ledger`，结果按调用方的做法写回镜像。"""
    disk = osm._DiskView(entry=None, entry_ts=None, ledger=disk_ledger, rows={}, unreadable=set(),
                         actual=None, actual_fresh=False)
    with stream._lock:
        out = stream._decide_ledger(CNY, act, disk, st)
    st.mirror_ready, st.ledger_mirror = True, out["mirror"]
    st.mirror_wm = osm._mirror_wm(st.ledger_mirror)
    return out["events"]


def test_shadow_seeing_the_share_first_waits_for_the_main_baseline(tmp_path):
    stream, st, main = shadow(tmp_path, Clock()), osm._CodeState(), Main()
    # 影子先看到：主流程还没给这只份额写下首见日，影子只记基线。
    assert shadow_sees(stream, st, ledger_record(ROWS[:2]), None) == []
    # 净值日前进了，主流程仍没看到：影子不抢先预测 01-08（主流程之后首见在 01-08，这一天它不会记）。
    assert shadow_sees(stream, st, ledger_record(ROWS[:3], asof=2.0), None) == []
    assert main.see(ledger_record(ROWS[:3], asof=2.0)) == [] and main.entry["mutual_floor"] == "2025-01-08"
    # 主流程有了首见日之后，两边对同一份证据给出同样的事件：只有 01-09。
    latest = ledger_record(ROWS, asof=3.0)
    predicted = shadow_sees(stream, st, latest, main.entry)
    assert [event["nav_date"] for event in predicted] == ["2025-01-09"]
    assert predicted == main.see(latest)
    # 主流程写下之后再看一遍：没有新的预测。
    assert shadow_sees(stream, st, latest, main.entry) == []


def test_shadow_adopts_the_main_baseline_when_both_start_after_an_upgrade(tmp_path):
    stream, st = shadow(tmp_path, Clock()), osm._CodeState()
    # 升级后影子先建了基线（首见 01-07），主流程晚一拍、净值日已到 01-08 才首次看到。
    assert shadow_sees(stream, st, ledger_record(ROWS[:2]), None) == []
    main = Main()
    assert main.see(ledger_record(ROWS[:3], asof=2.0)) == []
    # 影子这一次读到盘上的首见日 01-08：改用它，不把 01-08 当成可入账的日子。
    assert shadow_sees(stream, st, ledger_record(ROWS[:3], asof=2.0), main.entry) == []
    assert st.ledger_mirror["mutual_floor"] == "2025-01-08"
    latest = ledger_record(ROWS, asof=3.0)
    assert shadow_sees(stream, st, latest, main.entry) == main.see(latest) != []


def test_shadow_follows_main_when_old_ledger_entry_has_no_baseline_yet(tmp_path):
    stream, st = shadow(tmp_path, Clock()), osm._CodeState()
    # 旧版本留下的账本项没有首见日：主流程下一次观测才补，影子同样只记基线。
    old = {"last_seen_date": "2025-01-07", "last_seen_nav": "1.2100", "last_seen_rate": None, "events": []}
    main = Main({CNY: copy.deepcopy(old)})
    act = ledger_record(ROWS[:3], asof=2.0)
    assert shadow_sees(stream, st, act, copy.deepcopy(old)) == [] == main.see(act)
    latest = ledger_record(ROWS, asof=3.0)
    assert shadow_sees(stream, st, latest, main.entry) == main.see(latest) != []


def test_shadow_baseline_survives_restart_without_its_own_copy(tmp_path):
    clock = Clock()
    stream, st, main = shadow(tmp_path, clock), fetched_state(verified(), clock), Main()
    assert main.see(ledger_record(ROWS[:3], asof=2.0)) == []
    assert shadow_sees(stream, st, ledger_record(ROWS[:3], asof=2.0), main.entry) == []
    st.baseline_done = True
    # 影子状态里不另存首见日：重启后照样从盘上取，普通基金的水位也没有多出字段。
    assert "floor" not in st.mirror_wm
    _, after = restart(tmp_path, clock, {CNY: st})
    restored = after._codes[CNY]
    assert not restored.mirror_ready and "floor" not in restored.mirror_wm
    latest = ledger_record(ROWS, asof=3.0)
    assert shadow_sees(after, restored, latest, main.entry) == main.see(latest) != []


def test_restarted_shadow_still_predicts_what_main_wrote_from_newer_evidence(tmp_path):
    clock = Clock()
    stream, st, main = shadow(tmp_path, clock), fetched_state(verified(), clock), Main()
    first = ledger_record(ROWS[:3], asof=2.0)
    assert main.see(first) == [] and shadow_sees(stream, st, first, main.entry) == []
    st.baseline_done = True
    _, after = restart(tmp_path, clock, {CNY: st})
    restored = after._codes[CNY]
    # 影子停机期间主流程先看到 01-09 并记下，它那份记录整理得更晚。
    written = main.see(ledger_record(ROWS, asof=4.0))
    assert [event["nav_date"] for event in written] == ["2025-01-09"]
    assert D(main.entry[mutual_identity.MUTUAL_ASOF_KEY]) == 4
    # 影子重启后第一次拿到的记录整理得稍早（锁外先抓、锁内后读盘）：照常预测出同一笔，
    # 不因为盘上的整理时间更新就整笔跳过、之后被判成漏记。
    assert shadow_sees(after, restored, ledger_record(ROWS, asof=3.5), main.entry) == written
    # 镜像从这次起记影子自己的整理时间，更旧的记录照样忽略。
    assert D(restored.ledger_mirror[mutual_identity.MUTUAL_ASOF_KEY]) == D("3.5")
    assert shadow_sees(after, restored, ledger_record(ROWS[:3], asof=3.0), main.entry) == []
    assert restored.ledger_mirror["last_seen_date"] == "2025-01-09"


# 影子先看到、主流程用更早的净值日建基线：真实的周末时钟、到期调度、扫描唤醒与重启续接。

WEEK = [("2026-12-14", "1.2000"), ("2026-12-15", "1.2100"), ("2026-12-16", "1.2200"), ("2026-12-17", "1.2300"),
        ("2026-12-18", "1.2400")]


def week_rows(upto):
    """到第 upto 个净值日为止的官方记录（新 → 旧），两处来源都没有分红。"""
    prices = dict(WEEK[:upto])
    return hk_mutual.official_rows(prices, [], {day: (D(nav), D(nav)) for day, nav in prices.items()},
                                   {day: [prices[day], WEEK[i - 1][0], WEEK[i - 1][1], "0"]
                                    for i, (day, _nav) in enumerate(WEEK[:upto]) if i})


class Weekend:
    """周六上午起的时钟，影子流的到期、扫描和落盘都走真实路径；盘上数据在临时目录。"""

    def __init__(self, tmp_path, monkeypatch):
        from datetime import datetime
        from core import quant_cache_store
        from core.timeutil import BJT

        root = tmp_path / "data"
        root.mkdir()
        monkeypatch.setattr(config, "DATA_DIR", root)
        monkeypatch.setattr(config, "CACHE_FILE", root / "quant_engine_cache.json")
        monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
        quant_cache_store._memo.clear()
        quant_cache_store._manifest_memo.clear()
        monkeypatch.setattr(nav_confirm_log, "_LOG_FILE", root / "nav_confirm_log.json")
        nav_confirm_log._reset_mem_cache()
        monkeypatch.setenv(osm.MODE_ENV, "shadow")
        self.clock = Clock()
        self.clock.w = datetime(2026, 12, 19, 10, 0, tzinfo=BJT).timestamp()
        self.now = lambda: datetime.fromtimestamp(self.clock.w, BJT)
        monkeypatch.setattr(monitor_mod, "_now_bjt", self.now)
        self.records = week_rows(5)
        self.path = root / "official_stream.json"
        self.stream = self.new_stream()

    def new_stream(self):
        stream = osm.OfficialStream(fetch_raw=lambda code: copy.deepcopy(self.records), wall=self.clock.wall,
                                    mono=self.clock.mono, today=lambda: self.now().strftime("%Y-%m-%d"),
                                    path_fn=lambda: self.path)
        stream._bucket = osm._TokenBucket(1000.0, self.clock.m)
        with stream._lock:
            stream._loaded = True
        return stream

    def advance(self, seconds):
        self.clock.w += seconds
        self.clock.m += seconds

    def fetch(self):
        gen = self.stream._generation
        assert gen.admission.try_acquire()
        self.stream._fetch_task(gen, CNY)

    def due_in(self):
        return self.stream._due_m(self.stream._codes[CNY]) - self.clock.m

    def main_sees(self, upto):
        act, _ = official_fetch.parse_official_records(week_rows(upto), today=self.now().date(), mutual=True)
        nav_confirm_log.observe_batch({CNY: act}, self.now().strftime("%Y-%m-%d"))
        return nav_confirm_log.load_log_view((CNY,))["funds"][CNY]

    def ledger_decisions(self):
        return [(d["status"], d.get("reason"), [e["booked_date"] for e in d.get("events") or []])
                for d in self.stream._decisions if d["kind"] == "ledger"]


@pytest.fixture
def weekend(tmp_path, monkeypatch):
    from core import quant_cache_store

    env = Weekend(tmp_path, monkeypatch)
    yield env
    # 进程内的账本与缓存镜像指着临时目录，用完清掉，不留给同一进程里的其它用例。
    nav_confirm_log._reset_mem_cache()
    quant_cache_store._memo.clear()
    quant_cache_store._manifest_memo.clear()


def reverse_first_sight(env):
    with env.stream._lock:
        env.stream._apply_codes({CNY})
    # 周六上午影子先取到已核实的周五净值，盘上还没有这只份额的首见日：不出预测，手里已是最新，按长周期等。
    env.fetch()
    st = env.stream._codes[CNY]
    assert st.act["date"] == "2026-12-18" and st.act["rate"] is not None
    assert env.ledger_decisions() == [] and st.baseline_wait is True
    assert env.due_in() == LiveMonitorEngine._NAV_CACHE_TTL_FRESH
    # 主流程随后用先前取到的周四净值建基线（首见日 12-17），同一天再取到周五净值并入账：入账日是周六。
    assert env.main_sees(4)["mutual_floor"] == "2026-12-17"
    booked = env.main_sees(5)["events"]
    assert [(e["nav_date"], e["booked_date"]) for e in booked] == [("2026-12-18", "2026-12-19")]


def test_shadow_wakes_when_main_baseline_appears_so_the_booking_day_matches(weekend):
    env = weekend
    reverse_first_sight(env)
    # 十分钟后的全量扫描看到主流程的首见日：立即到期重取，不睡到周日。
    env.advance(600)
    env.stream._full_scan(env.stream._generation)
    st = env.stream._codes[CNY]
    assert st.baseline_wait is True and env.due_in() <= 0
    env.fetch()
    assert not st.baseline_wait
    # 影子预测的入账日与主流程同是周六，对账一致。
    assert env.ledger_decisions() == [("match", None, ["2026-12-19"])]
    # 之后回到原来的节奏：手里已是最新净值、没有待核的日子，按长周期。
    assert env.due_in() == LiveMonitorEngine._NAV_CACHE_TTL_FRESH and st.retry_m is None


def test_shadow_baseline_wait_survives_restart(weekend):
    env = weekend
    reverse_first_sight(env)
    # 影子在看到首见日之前重启：等待标记随影子文件落盘，新进程第一次扫描照样唤醒。
    assert env.stream._persist(env.stream._generation, final=True)
    assert json.loads(env.path.read_text(encoding="utf-8"))["codes"][CNY]["baseline_wait"] is True
    env.advance(120)
    env.stream = env.new_stream()
    with env.stream._lock:
        env.stream._install(env.stream._load_file())
    st = env.stream._codes[CNY]
    assert st.baseline_wait is True and env.due_in() > 3600
    env.stream._full_scan(env.stream._generation)
    assert st.baseline_wait is True and env.due_in() <= 0
    env.fetch()
    assert not st.baseline_wait
    assert env.ledger_decisions() == [("match", None, ["2026-12-19"])]


def test_share_without_main_baseline_is_not_polled_more_often(weekend):
    env = weekend
    with env.stream._lock:
        env.stream._apply_codes({CNY})
    env.fetch()
    # 主流程一直没给这只份额写首见日（比如只在别处出现过）：扫描多少次都不唤醒，仍按长周期。
    for _ in range(3):
        env.advance(600)
        env.stream._full_scan(env.stream._generation)
    assert env.stream._codes[CNY].baseline_wait is True
    assert env.due_in() == LiveMonitorEngine._NAV_CACHE_TTL_FRESH - 1800
    # 普通基金从不进入等待。
    assert osm._CodeState().baseline_wait is False


def test_first_sight_with_the_same_latest_day_on_both_sides_gives_the_same_events(tmp_path):
    # 只核账本干跑本身（不涉及时钟和到期调度）：影子先看到，主流程随后用同一个净值日建基线，
    # 之后两边对新净值日给出同样的事件。主流程用更早的净值日建基线的情形见上面带时钟的三条。
    stream, st, main = shadow(tmp_path, Clock()), osm._CodeState(), Main()
    first = ledger_record(ROWS[:3], asof=1.0)
    assert shadow_sees(stream, st, first, None) == []
    assert main.see(first, today="2025-01-11") == [] and main.entry["mutual_floor"] == "2025-01-08"
    assert shadow_sees(stream, st, ledger_record(ROWS[:3], asof=2.0), main.entry) == []
    later = ledger_record(ROWS, asof=3.0)
    assert shadow_sees(stream, st, later, main.entry) == main.see(later) != []


# ── 08 分红证据迟到：已配对的标签失效，用当时的预测重配 ─────────────────────────────
# 学习闸不打桩：用美股指数作参照、两地与美股都开市的平常日，配对走真实的场次与身份核验。

DAY, BASE = "2026-12-09", "2026-12-08"
YMD = DAY.replace("-", "")
US_READY = {**READY, "anchor": "usINX"}


def v8(**kw):
    return verified(day=DAY, base_day=BASE, **kw)


def p8(reason):
    return pending(reason, day=DAY, window={BASE.replace("-", ""): 0.0, YMD: None})


def slot(rate=0.0):
    return {"rate": rate, "nav_date": YMD, "source": "拟合(海外)", "display_rate": rate,
            "candidates": {"fit": rate}, "candidate_versions": copy.deepcopy(evaluation._CANDIDATE_FORMULA_VERSIONS)}


def paired_entry():
    entry = {"strategy": dict(US_READY), "pending_estimates": {YMD: slot()}}
    first = v8(rate=-0.8333, base_nav="1.2201")     # 漏算了分红的涨幅
    assert LiveMonitorEngine._multi_session_gate_reasons(CNY, None, YMD, anchor="usINX") == ()
    assert LiveMonitorEngine._record_error_history(entry, YMD, first["rate"], "拟合(海外)",
                                                   code=CNY, act=first)
    row = entry["error_history"][0]
    assert row["official"] == -0.8333 and row["diff"] == 0.8333
    return entry


def reload(entry):
    """模拟写盘、重启后读回。"""
    return json.loads(json.dumps(entry))


def test_late_dividend_relabels_paired_sample_with_original_prediction():
    entry = paired_entry()
    corrected = v8(rate=0.0, base_nav="1.2201")      # 分红核实后的含息涨幅
    assert LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    row = entry["error_history"][0]
    assert (row["est_raw"], row["official"], row["diff"]) == (0.0, 0.0, 0.0)
    assert row["est_display"] == 0.0 and row["diff_display"] == 0.0
    assert row["label_history"] == [{"official": -0.8333, "diff": 0.8333, "diff_display": 0.8333}]
    fit = entry["candidate_errors"]["fit"][0]
    assert (fit["official"], fit["diff"]) == (0.0, 0.0) and fit["label_history"][0]["official"] == -0.8333
    # 再配对入口照常：这一天已有标签，不重复写。
    assert not LiveMonitorEngine._record_error_history(entry, YMD, 0.0, "拟合(海外)", code=CNY, act=corrected)
    assert len(entry["error_history"]) == 1
    # 学习统计只看到新标签。
    assert evaluation._recent_finite_diffs(entry["error_history"], 10) == [0.0]


def test_disputed_dividend_voids_label_then_restores_after_verification():
    entry = paired_entry()
    disputed = p8("dividend")
    assert LiveMonitorEngine._relabel_mutual_samples(entry, disputed, CNY)
    assert entry["error_history"] == [] and entry["candidate_errors"]["fit"] == []
    kept = entry[evaluation.LABEL_VOIDED_KEY]
    assert {item["table"] for item in kept} == {"error_history", "candidate_errors"}
    assert all(item["row"]["official"] == -0.8333 and item["reason"] == "dividend_disputed" for item in kept)
    # 作废期间：证据只是没取全，不动缺口；不会被配对入口补出一条诊断。
    entry = reload(entry)
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, p8("coverage"), CNY)
    assert not LiveMonitorEngine._record_error_history(entry, YMD, -0.8333, "拟合(海外)", code=CNY,
                                                       act=v8(rate=-0.8333))
    assert "pending_missing_diag" not in entry and entry["error_history"] == []
    # 核实后用当时记下的预测重配放回。
    assert LiveMonitorEngine._relabel_mutual_samples(entry, v8(rate=0.0), CNY)
    row = entry["error_history"][0]
    assert (row["official"], row["diff"]) == (0.0, 0.0)
    assert row["label_history"] == [{"official": -0.8333, "diff": 0.8333, "diff_display": 0.8333,
                                     "voided": "dividend_disputed"}]
    assert entry["candidate_errors"]["fit"][0]["official"] == 0.0
    assert evaluation.LABEL_VOIDED_KEY not in entry


def test_unverified_coverage_or_boundary_keeps_existing_label():
    entry = paired_entry()
    before = copy.deepcopy(entry)
    for reason in ("coverage", "boundary"):
        assert not LiveMonitorEngine._relabel_mutual_samples(entry, p8(reason), CNY)
    assert entry == before


def test_relabel_is_idempotent_across_restart():
    entry = paired_entry()
    corrected = v8(rate=0.0, base_nav="1.2201")
    LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    once = reload(entry)
    restarted = reload(once)
    assert not LiveMonitorEngine._relabel_mutual_samples(restarted, corrected, CNY)
    assert restarted == once
    # 作废 → 重启 → 核实：同样只放回一条。
    entry = paired_entry()
    LiveMonitorEngine._relabel_mutual_samples(entry, p8("dividend"), CNY)
    entry = reload(entry)
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, p8("dividend"), CNY)
    LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    entry = reload(entry)
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    assert len(entry["error_history"]) == 1 and len(entry["candidate_errors"]["fit"]) == 1


def test_ordinary_fund_labels_are_never_rewritten():
    entry = paired_entry()
    before = copy.deepcopy(entry)
    act = {k: v for k, v in v8(rate=0.0).items() if k != mutual_identity.OFFICIAL_SOURCE_KEY}
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, act, PLAIN)
    assert entry == before


def test_relabel_does_not_revive_days_the_learning_gate_blocked():
    # 2026-07-01 香港放假、内地开市：07-02 的净值含两场，学习闸不让这一天进任何学习表。
    day, base = "2026-07-02", "2026-06-30"
    ymd = day.replace("-", "")
    entry = {"strategy": dict(US_READY), "pending_estimates": {ymd: {**slot(), "nav_date": ymd}}}
    first = verified(day=day, base_day=base, rate=-0.8333, base_nav="1.2201")
    assert not LiveMonitorEngine._record_error_history(entry, ymd, first["rate"], "拟合(海外)", code=CNY, act=first)
    assert "error_history" not in entry and entry["multi_session_diag"][0]["block"] == "multi_session_target"
    before = copy.deepcopy(entry)
    # 之后标签被更正或存疑：没有已配对的样本可改，也不会凭空补出一条。
    corrected = verified(day=day, base_day=base, rate=0.0, base_nav="1.2201")
    disputed = pending("dividend", day=day, window={base.replace("-", ""): 0.0, ymd: None})
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    assert not LiveMonitorEngine._relabel_mutual_samples(entry, disputed, CNY)
    assert entry == before


def test_shadow_dry_run_pairing_sees_the_same_relabel():
    entry = paired_entry()
    copy_for_shadow = copy.deepcopy(entry)
    corrected = v8(rate=0.0, base_nav="1.2201")
    LiveMonitorEngine._relabel_mutual_samples(entry, corrected, CNY)
    osm._ShadowEngine._relabel_mutual_samples(copy_for_shadow, corrected, CNY)
    assert copy_for_shadow == entry
    assert evaluation.LABEL_VOIDED_KEY in osm._PAIR_TRACE_TABLES


def pair_decision(code, row):
    return {"id": 1, "kind": "pair", "code": code, "status": "pending", "date": YMD, "seen_at": 1.0,
            "rows": [osm._jsonable(row)], "popped": [YMD]}


def reconciled(tmp_path, decision, entry):
    stream = shadow(tmp_path, Clock())
    history = [row for row in entry.get("error_history") or []]
    with stream._lock:
        stream._reconcile_pair(decision, entry, history, 2.0)
    return decision["status"], decision.get("reason")


def test_shadow_pair_decision_survives_main_relabel_before_reconcile(tmp_path):
    # 影子按当时已核实的 -0.8333 预测了配对；对账之前主流程因为分红证据迟到把这一行更正成 0.0。
    entry = paired_entry()
    predicted = copy.deepcopy(entry["error_history"][0])
    assert LiveMonitorEngine._relabel_mutual_samples(entry, v8(rate=0.0, base_nav="1.2201"), CNY)
    assert entry["error_history"][0]["official"] == 0.0
    assert reconciled(tmp_path, pair_decision(CNY, predicted), reload(entry)) == ("match", None)


def test_shadow_pair_decision_survives_main_void_and_later_restore(tmp_path):
    entry = paired_entry()
    predicted = copy.deepcopy(entry["error_history"][0])
    # 分红存疑：整行移进作废记录。预测的那一笔确实写过，不算对不上，也不一直挂着。
    assert LiveMonitorEngine._relabel_mutual_samples(entry, p8("dividend"), CNY)
    assert not entry.get("error_history") and entry[evaluation.LABEL_VOIDED_KEY]
    assert reconciled(tmp_path, pair_decision(CNY, predicted), reload(entry)) == ("match", None)
    # 核实后按新标签放回，旧标签在更正记录里：同样对得上。
    assert LiveMonitorEngine._relabel_mutual_samples(entry, v8(rate=0.0, base_nav="1.2201"), CNY)
    assert entry["error_history"][0]["official"] == 0.0
    assert reconciled(tmp_path, pair_decision(CNY, predicted), reload(entry)) == ("match", None)


def test_shadow_pair_decision_still_flags_a_real_difference(tmp_path):
    entry = paired_entry()
    predicted = copy.deepcopy(entry["error_history"][0])
    assert LiveMonitorEngine._relabel_mutual_samples(entry, v8(rate=0.0, base_nav="1.2201"), CNY)
    # 影子预测的标签从没在盘上出现过：照旧判对不上。
    other = {**predicted, "official": -0.5}
    assert reconciled(tmp_path, pair_decision(CNY, other), reload(entry)) == ("mismatch", "pair_differs")
    # 预测值不同也一样，更正记录只放过「同一笔预测、标签后来被更正」。
    shifted = {**predicted, "est_raw": 0.3}
    assert reconciled(tmp_path, pair_decision(CNY, shifted), reload(entry)) == ("mismatch", "pair_differs")
    # 普通基金的行里即使带着同名字段也不放过。
    assert reconciled(tmp_path, pair_decision(PLAIN, predicted), reload(entry)) == ("mismatch", "pair_differs")
    # 还没写下的仍旧等着。
    assert reconciled(tmp_path, pair_decision(CNY, predicted), {})[0] == "pending"


def popped_only(code=CNY):
    """影子判「弹槽、不写样本」（标签被学习闸拒收）的配对决定。"""
    return {"id": 1, "kind": "pair", "code": code, "status": "pending", "date": YMD, "seen_at": 1.0,
            "rows": [], "popped": [YMD]}


def test_shadow_pop_only_decision_is_compared_against_what_main_really_wrote(tmp_path):
    # 真实拒收：主流程也只弹了槽、没写样本，盘上这一天什么都没有：对上。
    assert reconciled(tmp_path, popped_only(), {"strategy": dict(US_READY)}) == ("match", None)
    # 主流程按 -0.8333 写过样本，随后因分红存疑整行移进作废记录；影子拿到的标签却被拒收、判不写样本。
    # 表里看不到这一行，但两边做的事不同：不能记成对上。
    entry = paired_entry()
    assert LiveMonitorEngine._relabel_mutual_samples(entry, p8("dividend"), CNY)
    assert not entry.get("error_history") and entry[evaluation.LABEL_VOIDED_KEY]
    assert reconciled(tmp_path, popped_only(), reload(entry)) == ("mismatch", "pair_differs")
    # 作废后按新标签放回：表里又有这一行，同样对不上。
    assert LiveMonitorEngine._relabel_mutual_samples(entry, v8(rate=0.0, base_nav="1.2201"), CNY)
    assert reconciled(tmp_path, popped_only(), reload(entry)) == ("mismatch", "pair_differs")
    # 正常更正（影子预测的就是当时写下的那一笔）仍然对上。
    fresh = paired_entry()
    predicted = copy.deepcopy(fresh["error_history"][0])
    assert LiveMonitorEngine._relabel_mutual_samples(fresh, v8(rate=0.0, base_nav="1.2201"), CNY)
    assert reconciled(tmp_path, pair_decision(CNY, predicted), reload(fresh)) == ("match", None)
    # 槽还在盘上时继续等；普通基金的作废记录键不看。
    waiting = {"strategy": dict(US_READY), "pending_estimates": {YMD: slot()}}
    assert reconciled(tmp_path, popped_only(), waiting)[0] == "pending"
    plain = {"strategy": dict(US_READY), evaluation.LABEL_VOIDED_KEY: [
        {"date": DAY, "table": "error_history", "key": None,
         "row": {"date": DAY, "est_raw": 0.0, "official": -0.8333}, "reason": "dividend_disputed"}]}
    assert reconciled(tmp_path, popped_only(PLAIN), plain) == ("match", None)


# ── 11 参照指数资格读写一致；换指数保留官方净值 ─────────────────────────────────

@pytest.mark.parametrize("strategy", [
    {**READY, "anchor": "sh000300"},                               # 旧缓存里的境内指数
    {k: v for k, v in READY.items() if k != "fx_hedged"},          # 缺对冲方式
    {**READY, "fx_hedged": "yes"},
    {**READY, "anchor_source": "f10"},
])
def test_unready_legacy_strategy_does_not_estimate(strategy, monkeypatch):
    from datetime import date
    monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: date(2025, 1, 9))
    engine = LiveMonitorEngine()
    history = [{"date": "2025-01-07", "est_raw": 0.1, "official": 0.0, "diff": 0.1, "source": "拟合(海外)"}]
    cache = {CNY: {"actual": verified(), "strategy": dict(strategy), "error_history": copy.deepcopy(history)}}
    quote = {q: {"date": "20250109", "time": "1430", "change_pct": 3.0, "volume": 1} for q in ("hkHSI", "sh000300")}
    fund = {"code": CNY, "name": "示例环球人民币对冲", "shares": D("100"), "cost": D("1"), "total_cost": D("100")}
    row = engine._estimate_fund(fund, cache, quote, {}, "20250109", set())
    assert row["no_estimate"] and row["est_source"] == "官方" and "参照指数" in row["confidence_reason"]
    assert "pending_estimates" not in cache[CNY]
    # 样本不删，等管理员改登记。
    assert cache[CNY]["error_history"] == history and cache[CNY]["strategy"] == strategy
    assert hk_mutual.strategy_ready(READY) and not hk_mutual.strategy_ready(strategy)


def test_ready_strategy_still_estimates(monkeypatch):
    from datetime import datetime
    from core.timeutil import BJT
    now = datetime(2026, 1, 9, 14, 30, tzinfo=BJT)
    monkeypatch.setattr(monitor_mod, "_now_bjt", lambda: now)
    monkeypatch.setattr(monitor_mod, "today_bjt", lambda: now.date())
    engine = LiveMonitorEngine()
    cache = {CNY: {"actual": verified(day="2026-01-08", base_day="2026-01-07"), "strategy": dict(READY)}}
    quote = {"hkHSI": {"date": "20260109", "time": "1430", "change_pct": 1.0, "volume": 1}}
    fund = {"code": CNY, "name": "示例环球人民币对冲", "shares": D("100"), "cost": D("1"), "total_cost": D("100")}
    row = engine._estimate_fund(fund, cache, quote, {}, "20260109", set())
    assert not row["no_estimate"] and row["est_rate"] == 1.0


@pytest.mark.parametrize("override", [
    {"anchor": "usINX", "fx_hedge": "hedged"},          # 换参照指数
    {"anchor": "hkHSI", "fx_hedge": "unhedged"},        # 改对冲方式
])
def test_changing_reference_keeps_official_nav_when_fetch_fails(override, monkeypatch, tmp_path):
    from core import anchor_overrides
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(anchor_overrides, "load_overrides", lambda: {CNY: dict(override)})
    engine = LiveMonitorEngine()
    official = verified()
    cache = {CNY: {"actual": copy.deepcopy(official), "actual_ts": 123.0, "strategy": dict(READY),
                   "error_history": [{"date": "2025-01-07", "diff": 0.1}], "pending_estimates": {"20250109": {}}}}
    engine._init_strategies([{"code": CNY, "name": "示例环球人民币"}], cache)
    entry = cache[CNY]
    assert entry["strategy"]["anchor"] == override["anchor"]
    assert entry["strategy"]["fx_hedged"] is (override["fx_hedge"] == "hedged")
    # 与参照指数有关的累积清掉，官方净值与时间戳原样保留。
    assert "error_history" not in entry and "pending_estimates" not in entry
    assert entry["actual"] == official and entry["actual_ts"] == 123.0

    # 随后取数失败（断网）：仍按盘上官方净值展示。
    def offline(*args, **kwargs):
        raise OSError("offline")

    monkeypatch.setattr(FETCHER, "get_nav_raw", offline)
    assert engine.get_actual_nav(CNY, cache=cache) == official


@pytest.mark.parametrize("cut", ["restart", "disk", "ledger", "inflight"])
def test_baseline_wakeup_is_not_consumed_before_success(weekend, monkeypatch, cut):
    env = weekend
    reverse_first_sight(env)
    env.advance(600)
    st = env.stream._codes[CNY]
    st.inflight = cut == "inflight"
    env.stream._full_scan(env.stream._generation)
    if cut == "restart":
        assert env.stream._persist(env.stream._generation, final=True)
        env.stream = env.new_stream()
        with env.stream._lock:
            env.stream._install(env.stream._load_file())
    else:
        def fail(*args, **kwargs):
            raise OSError("模拟对账中断")

        with monkeypatch.context() as m:
            m.setattr(env.stream, "_decide_ledger" if cut == "ledger" else "_read_disk", fail)
            env.fetch()
    env.advance(600)
    env.stream._full_scan(env.stream._generation)
    assert env.due_in() <= 0
    env.fetch()
    assert env.ledger_decisions() == [("match", None, ["2026-12-19"])]
    assert not env.stream._codes[CNY].baseline_wait
    assert env.due_in() == LiveMonitorEngine._NAV_CACHE_TTL_FRESH

"""写权模式写入流水线(`core/engine/official_writer.py`):先记后做、逐步核实、重启续做、版本冲突、到期结算与续期。

全部离线:数据根指到 tmp,上游官净与结算净值走注入的假函数。官净流调度线程不启动,直接调 `handle` / `tick`。
"""
import copy
import json
import time
from datetime import datetime
from decimal import Decimal

import pytest

from core import config
from core import nav_confirm_log as ncl
from core import quant_cache_store as qstore
from core.engine import official_events
from core.engine import official_mode
from core.engine import official_stream as osm
from core.engine import official_write_journal as owj
from core.engine import official_writer as ow
from core.money import D
from core.timeutil import BJT
from core.user_store import UserStore

CODE = "000001"
TODAY = "2026-10-13"


def _wall(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT).timestamp()


class Clock:
    def __init__(self, start="2026-10-12 21:00"):
        self.now = _wall(start)

    def __call__(self):
        return self.now


@pytest.fixture
def data_root(tmp_path, monkeypatch):
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(config, "DATA_DIR", root)
    monkeypatch.setattr(config, "CACHE_FILE", root / "quant_engine_cache.json")
    monkeypatch.setattr(config, "_mem_cache", {"data": None, "ts": 0})
    qstore._memo.clear()
    qstore._manifest_memo.clear()
    monkeypatch.setattr(ncl, "_LOG_FILE", root / "nav_confirm_log.json")
    ncl._reset_mem_cache()
    monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_WRITE)
    monkeypatch.delenv(official_mode.BUILD_ROLE_ENV, raising=False)
    yield root
    ncl._reset_mem_cache()
    qstore._memo.clear()
    qstore._manifest_memo.clear()


@pytest.fixture
def ledger_calls(monkeypatch):
    """记下入账调用的归日;账本照常经严格入口 `observe_codes` 落盘。"""
    calls = []
    real = ncl.observe_codes

    def observe_codes(acts, *, today_iso, booked_days):
        calls.append({"acts": dict(acts), "today": today_iso, "booked": dict(booked_days)})
        return real(acts, today_iso=today_iso, booked_days=booked_days)

    monkeypatch.setattr(ncl, "observe_codes", observe_codes)
    return calls


def _ledger_events(root, code=CODE):
    log = json.loads((root / "nav_confirm_log.json").read_text(encoding="utf-8"))
    return log["funds"][code].get("events") or []


def _act(day="2026-10-12", nav="1.1000", rate=0.5, base_day="2026-10-09", base_nav="1.0945"):
    return {"date": day, "nav": D(nav), "ljjz": D(nav), "rate": rate, "base_nav": D(base_nav), "base_date": base_day}


def _save_cache(entries):
    config.save_cache(copy.deepcopy(entries))
    qstore._memo.clear()


def _disk_entry(code=CODE):
    return config.load_cache_raw_view((code,)).get(code)


def _entry_version(code=CODE):
    view = config.load_cache_view((code,))
    return view.versions.get(code)


def _store(name, rows):
    store = UserStore(name)
    store.ensure_dirs()
    with store.lock:
        store.save_funds(copy.deepcopy(rows))
    return store


def _row(code=CODE, **extra):
    row = {"code": code, "name": "测试基金", "shares": Decimal("100"), "cost": Decimal("1.0000"),
           "total_cost": Decimal("100")}
    row.update(extra)
    return row


def _writer(clock, published, **kw):
    writer = ow.OfficialWriter(wall=clock, today=lambda: TODAY, publish=published.append, **kw)
    assert writer.start()
    return writer


def _seed(prev=None, pending=None):
    entry = {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}}
    if prev is not None:
        entry["actual"] = prev
        entry["actual_ts"] = time.time()
    if pending is not None:
        entry["pending_estimates"] = pending
    _save_cache({CODE: entry})


class TestPipeline:
    def test_new_nav_writes_books_pairs_and_notifies(self, data_root, ledger_calls):
        _seed(prev=_act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934"),
              pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
        clock, published = Clock("2026-10-12 21:00"), []
        writer = _writer(clock, published)
        result = writer.handle(CODE, _act(), owners=["alice"], name="测试基金")
        assert result["status"] == "written"
        disk = _disk_entry()
        assert disk["actual"]["date"] == "2026-10-12"
        assert [row["date"] for row in disk["error_history"]] == ["2026-10-12"]
        assert "20261012" not in (disk.get("pending_estimates") or {})
        assert ledger_calls[-1]["booked"] == {CODE: "2026-10-12"}
        (event,) = published
        assert event.owners == frozenset({"alice"}) and event.codes == frozenset({CODE})
        assert {"actual", "ledger", "pair"} <= set(event.kinds)
        assert owj.Journal.open_tasks(owj.Journal().read()) == []

    def test_repeat_arrival_writes_nothing(self, data_root, ledger_calls):
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        before = _entry_version()
        assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "unchanged"
        assert _entry_version() == before and published == [] and ledger_calls == []
        assert owj.Journal().read()["tasks"] == {}

    def test_older_nav_is_rejected_without_task(self, data_root, ledger_calls):
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        result = writer.handle(CODE, _act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934"))
        assert result["status"] == "rejected"
        assert _disk_entry()["actual"]["date"] == "2026-10-12"
        assert owj.Journal().read()["tasks"] == {} and published == []

    def test_same_day_correction_is_a_new_event(self, data_root, ledger_calls):
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        fixed = _act(nav="1.1010", rate=0.6)
        assert writer.handle(CODE, fixed)["status"] == "written"
        assert _disk_entry()["actual"]["nav"] in ("1.1010", D("1.1010"))
        tasks = owj.Journal().read()["tasks"]
        assert len(tasks) == 1 and next(iter(tasks.values()))["prior"]["nav"] == "1.1"

    def test_same_value_written_differently_is_not_a_new_event(self, data_root, ledger_calls):
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        before = _entry_version()
        same = dict(_act(), nav=D("1.1"), base_nav="1.09450", rate="0.50", date="20261012")
        assert writer.handle(CODE, same)["status"] == "unchanged"
        assert _entry_version() == before and published == [] and owj.Journal().read()["tasks"] == {}


class TestCrashAndResume:
    def test_restart_after_partial_write_resumes_without_rewrite(self, data_root, ledger_calls, monkeypatch):
        prev = _act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934")
        _seed(prev=prev, pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
        # 账本已见过上一净值日(首见只记基线),这次前进才产入账事件。
        ncl.observe_codes({CODE: prev}, today_iso="2026-10-09", booked_days={CODE: "2026-10-09"})
        clock, published = Clock("2026-10-12 23:32"), []
        writer = _writer(clock, published)
        real = ncl.observe_codes

        def crash(*a, **k):
            raise OSError("磁盘写入失败")

        monkeypatch.setattr(ncl, "observe_codes", crash)
        assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "pending"
        (task,) = owj.Journal.open_tasks(owj.Journal().read())
        assert task["steps"]["actual"] == "done" and task["steps"]["ledger"] is None
        assert task["eligible_day"] == "2026-10-12" and task["attempts"] == 1
        version_after_actual = _entry_version()
        # 模拟进程崩溃(不标停)后新一代在零点后接手。
        monkeypatch.setattr(ncl, "observe_codes", real)
        clock.now = _wall("2026-10-13 00:05")
        fresh = _writer(clock, published)
        assert fresh.resume_all() == 1
        assert ledger_calls[-1]["booked"] == {CODE: "2026-10-12"}, "跨午夜续做仍按首次可入账那天归日"
        assert ledger_calls[-1]["today"] == TODAY
        (event,) = [e for e in _ledger_events(data_root) if e.get("nav_date") == "2026-10-12"]
        assert event["booked_date"] == "2026-10-12" and event.get("written_date") == "2026-10-13"
        disk = _disk_entry()
        assert [row["date"] for row in disk["error_history"]] == ["2026-10-12"]
        assert owj.Journal.open_tasks(owj.Journal().read()) == []
        gaps = owj.Journal().read()["gaps"]
        assert [g["kind"] for g in gaps] == ["writer_unclean_exit"]
        # 官净不重写:续做只配对改了误差表,官净本身与写入时相同。
        assert disk["actual"]["date"] == "2026-10-12" and _entry_version() >= version_after_actual
        # 再续一次是空操作:不新增误差行、不再通知。
        n_published = len(published)
        assert fresh.resume_all() == 0 and len(published) == n_published

    def test_old_generation_cannot_write_after_takeover(self, data_root, ledger_calls):
        _seed(prev=_act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934"))
        clock, published = Clock(), []
        old = _writer(clock, published)
        _writer(clock, published)                     # 新一代登记
        before = _disk_entry()
        assert old.handle(CODE, _act())["status"] in ("unavailable", "pending")
        assert not old.available()
        assert _disk_entry()["actual"] == before["actual"]

    def test_unreadable_journal_blocks_start(self, data_root):
        path = data_root / owj.FILE_NAME
        path.write_text("{oops", encoding="utf-8")
        writer = ow.OfficialWriter(today=lambda: TODAY, publish=lambda e: None)
        assert writer.start() is False and not writer.available()
        assert writer.handle(CODE, _act())["status"] == "unavailable"
        assert path.read_text(encoding="utf-8") == "{oops"


class TestCasConflict:
    def test_concurrent_cache_write_is_not_overwritten(self, data_root, ledger_calls, monkeypatch):
        _seed(prev=_act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934"))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        real_save = config.save_cache
        state = {"interfered": False}

        def racing_save(view):
            if not state["interfered"]:
                state["interfered"] = True
                other = config.load_cache_view((CODE,))
                other[CODE]["pending_estimates"] = {"20261013": {"rate": 0.3, "nav_date": "20261013",
                                                                 "source": "拟合"}}
                assert real_save(other) == set()
            return real_save(view)

        monkeypatch.setattr(config, "save_cache", racing_save)
        assert writer.handle(CODE, _act())["status"] == "written"
        disk = _disk_entry()
        assert disk["actual"]["date"] == "2026-10-12"
        assert "20261013" in disk["pending_estimates"], "别人的并发写入不能被覆盖"
        assert writer.stats().get("cas_conflicts", 0) >= 1


class TestSettlement:
    def test_two_same_day_same_amount_sells_both_settle(self, data_root, ledger_calls):
        _seed(prev=_act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934"))
        sell = {"sell_date": "2026-10-12", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[dict(sell), dict(sell)])])
        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store])
        assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "written"
        (row,) = store.load_funds_table().rows
        assert "pending_sells" not in row or row["pending_sells"] == []
        assert [h["type"] for h in row["history"]].count("sell") == 2
        assert published[-1].funds_changed == frozenset({"alice"})

    def test_missing_exact_nav_retries_on_ladder_then_settles(self, data_root, ledger_calls):
        # 多日 gap(净值日 10-12、前值日 10-09,交易日 10-08)要精确净值;第一次取不到。
        _seed(prev=_act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934"))
        sell = {"sell_date": "2026-10-08", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[sell])])
        answers = {"value": None}
        calls = []

        def fetch(code, day, **kw):
            calls.append((code, day))
            return answers["value"]

        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store], fetch_settle_nav=fetch)
        writer.handle(CODE, _act(), owners=["alice"])
        (item,) = owj.Journal().read()["settle"].values()
        assert item["trade_day"] == "20261008" and item["next_at"] - clock.now == 60.0
        assert store.load_funds_table().rows[0]["pending_sells"]
        # 未到 1 分钟不重试;到点重试仍取不到 → 2 分钟后。
        writer._settle_due_items(clock.now + 30)
        assert len(calls) == 1
        clock.now += 61
        writer._settle_due_items(clock.now)
        assert len(calls) == 2
        (item,) = owj.Journal().read()["settle"].values()
        assert item["next_at"] - clock.now == 120.0
        # 精确净值到了:结算并关闭重试项。
        answers["value"] = ("2026-10-08", D("1.0934"))
        clock.now += 121
        writer._settle_due_items(clock.now)
        (row,) = store.load_funds_table().rows
        assert "pending_sells" not in row or row["pending_sells"] == []
        assert row["history"][-1]["nav"] == D("1.0934")
        (item,) = owj.Journal().read()["settle"].values()
        assert item["done_at"] is not None


class TestKeepalive:
    def test_renews_aging_actual_without_changing_value(self, data_root):
        entry = {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}, "actual": _act(),
                 "actual_ts": time.time() - 3 * 3600}
        _save_cache({CODE: entry})
        clock, published = Clock(), []
        clock.now = time.time()
        writer = _writer(clock, published)
        assert writer.keepalive([CODE], now=clock.now) == 1
        disk = _disk_entry()
        assert disk["actual_ts"] == clock.now and disk["actual"]["date"] == "2026-10-12"
        assert writer.keepalive([CODE], now=clock.now) == 0

    def test_expired_actual_is_not_resurrected(self, data_root):
        entry = {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}, "actual": _act(),
                 "actual_ts": time.time() - 5 * 3600}
        _save_cache({CODE: entry})
        clock, published = Clock(), []
        clock.now = time.time()
        writer = _writer(clock, published)
        assert writer.keepalive([CODE], now=clock.now) == 0
        assert writer.stats().get("keepalive_expired") == 1


class TestStreamWiring:
    def test_write_mode_dispatches_to_writer_and_skips_shadow_file(self, data_root, monkeypatch):
        handled = []

        class FakeWriter:
            def __init__(self, stream):
                self.started = False

            def start(self):
                self.started = True
                return True

            def stop(self):
                self.started = False

            def handle(self, code, act, owners=()):
                handled.append((code, act["date"], tuple(owners)))

            def tick(self, codes):
                pass

            def stats(self):
                return {}

        records = [{"FSRQ": "2026-10-12", "DWJZ": "1.1000", "LJJZ": "1.1000", "JZZZL": "0.50"},
                   {"FSRQ": "2026-10-09", "DWJZ": "1.0945", "LJJZ": "1.0945", "JZZZL": "0.10"},
                   {"FSRQ": "2026-10-08", "DWJZ": "1.0934", "LJJZ": "1.0934", "JZZZL": "0.20"}]
        stream = osm.OfficialStream(fetch_raw=lambda code: copy.deepcopy(records), today=lambda: TODAY,
                                    writer_factory=FakeWriter)
        _store("alice", [_row()])
        assert stream.start() is True
        try:
            gen = stream._generation
            with stream._lock:
                stream._owner_codes = {"alice": {CODE}}
                stream._apply_codes({CODE})
            assert gen.admission.try_acquire()
            stream._fetch_task(gen, CODE)
            assert handled and handled[0][0] == CODE and handled[0][2] == ("alice",)
            assert stream.stats()["mode"] == official_mode.MODE_WRITE
        finally:
            stream.stop(timeout=3.0)
        assert not (data_root / osm.SHADOW_FILE_NAME).exists(), "写权模式不写影子文件"

    def test_unavailable_writer_refuses_to_start(self, data_root):
        class Broken:
            def __init__(self, stream):
                pass

            def start(self):
                return False

            def stats(self):
                return {"unavailable": "journal_unreadable"}

        stream = osm.OfficialStream(writer_factory=Broken)
        assert stream.start() is False and not stream.is_running()

    def test_builder_never_starts_in_write_mode(self, data_root, monkeypatch):
        monkeypatch.setenv(official_mode.BUILD_ROLE_ENV, "builder")
        stream = osm.OfficialStream(writer_factory=lambda s: pytest.fail("builder 不得登记写者"))
        assert stream.start() is False


def test_events_publish_isolates_callback_failures():
    seen = []

    def bad(event):
        raise RuntimeError("boom")

    official_events.subscribe(bad)
    official_events.subscribe(seen.append)
    try:
        event = official_events.OfficialWritten(owners=frozenset({"a"}), codes=frozenset({CODE}),
                                                kinds=frozenset({"actual"}))
        official_events.publish(event)
        assert seen == [event]
    finally:
        official_events.unsubscribe(bad)
        official_events.unsubscribe(seen.append)


class TestRecoveryAndRollback:
    def test_cancelled_order_is_not_resurrected(self, data_root, ledger_calls):
        _seed(prev=_act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934"))
        sell = {"sell_date": "2026-10-12", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[sell])])
        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store])
        real_settle = writer._engine.settle_codes

        def cancel_then_settle(st, codes, cache, exact, **kw):
            # 取价之后、进锁之前用户撤了单:锁内重读的资金表里已没有这笔。
            with st.lock:
                st.save_funds([_row()])
            return real_settle(st, codes, cache, exact, **kw)

        writer._engine.settle_codes = cancel_then_settle
        writer.handle(CODE, _act(), owners=["alice"])
        (row,) = store.load_funds_table().rows
        assert not row.get("history") and not row.get("pending_sells")
        assert published[-1].funds_changed == frozenset()

    def test_midnight_sweep_settles_without_new_official_event(self, data_root, ledger_calls):
        _seed(prev=_act())
        sell = {"sell_date": "2026-10-12", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[sell])])
        clock, published = Clock("2026-10-13 00:00"), []
        writer = _writer(clock, published, stores=lambda: [store])
        writer.tick([CODE])
        (row,) = store.load_funds_table().rows
        assert not row.get("pending_sells") and row["history"][-1]["type"] == "sell"
        assert published and published[-1].kinds == frozenset({"settle"})

    def test_notify_failure_is_resumed_once(self, data_root, ledger_calls):
        _seed(prev=_act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934"))
        clock, seen = Clock(), []
        state = {"fail": True}

        def publish(event):
            if state["fail"]:
                raise RuntimeError("页面暂不可用")
            seen.append(event)

        writer = ow.OfficialWriter(wall=clock, today=lambda: TODAY, publish=publish)
        assert writer.start()
        assert writer.handle(CODE, _act())["status"] == "pending"
        (task,) = owj.Journal.open_tasks(owj.Journal().read())
        assert [s for s, v in task["steps"].items() if v is None] == ["notify"]
        state["fail"] = False
        assert writer.resume_all() == 1 and len(seen) == 1
        assert writer.resume_all() == 0 and len(seen) == 1

    def test_rollback_to_cycle_does_not_duplicate_ledger_or_pairs(self, data_root, ledger_calls, monkeypatch):
        from core.engine.monitor import LiveMonitorEngine
        prev = _act("2026-10-09", "1.0945", 0.1, "2026-10-08", "1.0934")
        _seed(prev=prev, pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
        ncl.observe_codes({CODE: prev}, today_iso="2026-10-09", booked_days={CODE: "2026-10-09"})
        clock, published = Clock(), []
        writer = _writer(clock, published)
        writer.handle(CODE, _act(), owners=["alice"])
        writer.stop()
        events_before = _ledger_events(data_root)
        history_before = _disk_entry()["error_history"]
        # 回到旧流程:周期照常观测同一官净、跑配对,不得重复入账或重复计误差。
        monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_SHADOW)
        ncl._reset_mem_cache()
        assert ncl.observe_batch({CODE: _act()}, today_iso=TODAY) == 0
        view = config.load_cache_view((CODE,))
        entry = view[CODE]
        assert LiveMonitorEngine.pair_official(entry, code=CODE, name="测试基金", act=entry["actual"]) == []
        assert _ledger_events(data_root) == events_before
        assert entry["error_history"] == history_before

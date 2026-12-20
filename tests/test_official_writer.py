"""写权模式写入流水线(`core/engine/official_writer.py`):围栏、事件顺序、完整事实比较、官净保留、重启续做、
到期结算与逐订单重试。含独立重审首轮(02127687)复现的各个错账 / 漏账场景。

全部离线:数据根指到 tmp,上游官净与结算净值走注入的假函数。官净流调度线程不启动,直接调 `handle` / `tick`。
"""
import copy
import json
import time
from datetime import datetime
from decimal import Decimal

import pytest

from core import cache_schema, config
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
from core.valuation import official_sanity

CODE = "000001"
TODAY = "2026-10-13"


def _wall(text):
    fmt = "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M"
    return datetime.strptime(text, fmt).replace(tzinfo=BJT).timestamp()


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


def _fail(*_a, **_k):
    raise OSError("账本只读")


def _act(day="2026-10-12", nav="1.1000", rate=0.5, base_day="2026-10-09", base_nav="1.0000", **extra):
    out = {"date": day, "nav": D(nav), "ljjz": D(nav), "rate": rate, "base_nav": D(base_nav), "base_date": base_day}
    out.update(extra)
    return out


PREV = dict(day="2026-10-09", nav="1.0000", rate=0.1, base_day="2026-10-08", base_nav="0.9990")


def _save_cache(entries):
    config.save_cache(copy.deepcopy(entries))
    qstore._memo.clear()


def _disk_entry(code=CODE):
    return config.load_cache_raw_view((code,)).get(code)


def _disk_nav(code=CODE):
    return D(str(_disk_entry(code)["actual"]["nav"]))


def _ledger(root, code=CODE):
    log = json.loads((root / "nav_confirm_log.json").read_text(encoding="utf-8"))
    return log["funds"][code]


def _ledger_nav(root, code=CODE):
    return D(str(_ledger(root, code)["last_seen_nav"]))


def _entry_version(code=CODE):
    return config.load_cache_view((code,)).versions.get(code)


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
    kw.setdefault("stores", lambda: [])
    writer = ow.OfficialWriter(wall=clock, today=lambda: TODAY, publish=published.append, **kw)
    assert writer.start()
    return writer


def _seed(prev=None, pending=None, actual_ts=None, ledger=True, **extra):
    entry = {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}, **extra}
    if prev is not None:
        entry["actual"] = prev
        entry["actual_ts"] = time.time() if actual_ts is None else actual_ts
    if pending is not None:
        entry["pending_estimates"] = pending
    _save_cache({CODE: entry})
    if prev is not None and ledger:
        # 账本已见过盘上这份官净(首见只记基线),之后的前进才产入账事件。
        ncl.observe_codes({CODE: prev}, today_iso=prev["date"], booked_days={CODE: prev["date"]})


def _journal():
    return owj.Journal().read()


class TestPipeline:
    def test_new_nav_writes_books_pairs_and_notifies(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV), pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
        clock, published = Clock("2026-10-12 21:00"), []
        writer = _writer(clock, published)
        result = writer.handle(CODE, _act(), owners=["alice"], name="测试基金")
        assert result["status"] == "written"
        disk = _disk_entry()
        assert disk["actual"]["date"] == "2026-10-12"
        assert [row["date"] for row in disk["error_history"]] == ["2026-10-12"]
        assert "20261012" not in (disk.get("pending_estimates") or {})
        assert ledger_calls[-1]["booked"] == {CODE: "2026-10-12"}
        assert _ledger_nav(data_root) == D("1.1")
        (event,) = published
        assert event.owners == frozenset({"alice"}) and {"actual", "ledger", "pair"} <= set(event.kinds)
        data = _journal()
        assert owj.open_tasks(data) == [] and data["codes"][CODE]["trusted"]["nav"] == "1.1000"

    def test_repeat_arrival_and_format_variants_write_nothing(self, data_root, ledger_calls):
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        before = _entry_version()
        n_calls = len(ledger_calls)
        same = dict(_act(), nav=D("1.1"), base_nav="1.00000", rate="0.50", date="20261012")
        for act in (_act(), same):
            assert writer.handle(CODE, act, owners=["alice"])["status"] == "unchanged"
        assert _entry_version() == before and published == [] and len(ledger_calls) == n_calls
        assert _journal()["tasks"] == {}

    def test_older_nav_is_rejected_without_task(self, data_root, ledger_calls):
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        result = writer.handle(CODE, _act(**PREV))
        assert result["status"] == "rejected"
        assert _disk_entry()["actual"]["date"] == "2026-10-12"
        assert _journal()["tasks"] == {} and published == []


class TestEventOrder:
    """重审 P0-2 / P0-3:旧事件不得覆盖新事实;同一天来回更正每一轮都生效。"""

    def test_failed_old_event_cannot_roll_back_newer_correction(self, data_root, ledger_calls, monkeypatch):
        _seed(prev=_act(**PREV))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        real = ncl.observe_codes
        monkeypatch.setattr(ncl, "observe_codes", _fail)
        assert writer.handle(CODE, _act(nav="1.1000"))["status"] == "pending"
        assert _disk_nav() == D("1.1") and _ledger_nav(data_root) == D("1.0")
        monkeypatch.setattr(ncl, "observe_codes", real)
        clock.now += 60
        assert writer.handle(CODE, _act(nav="1.1100", rate=0.6))["status"] == "written"
        assert _disk_nav() == D("1.11") and _ledger_nav(data_root) == D("1.11")
        # 恢复先前失败的事件:它已被取代,不得把账本退回 1.10。
        writer.resume_all()
        assert _disk_nav() == D("1.11") and _ledger_nav(data_root) == D("1.11")
        assert writer.handle(CODE, _act(nav="1.1100", rate=0.6))["status"] == "unchanged"
        assert _ledger_nav(data_root) == D("1.11")
        first = _journal()["tasks"][f"{CODE}|1"]
        assert first["steps"]["ledger"] == owj.STEP_SKIPPED
        assert first["extra"]["superseded_reason"].startswith("superseded_by:")

    def test_back_and_forth_corrections_all_take_effect(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        for nav, rate in (("1.1000", 0.5), ("1.1100", 0.6), ("1.1000", 0.5), ("1.1100", 0.6)):
            clock.now += 60
            assert writer.handle(CODE, _act(nav=nav, rate=rate))["status"] == "written"
            assert _disk_nav() == D(nav) and _ledger_nav(data_root) == D(nav)
        data = _journal()
        assert data["codes"][CODE]["seq"] == 4 and len({t["act_sig"] for t in data["tasks"].values()}) == 2

    def test_duplicate_delivery_reuses_open_event(self, data_root, ledger_calls, monkeypatch):
        _seed(prev=_act(**PREV))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        real = ncl.observe_codes
        monkeypatch.setattr(ncl, "observe_codes", _fail)
        writer.handle(CODE, _act())
        monkeypatch.setattr(ncl, "observe_codes", real)
        clock.now += 30
        assert writer.handle(CODE, _act())["status"] == "written"
        data = _journal()
        assert data["codes"][CODE]["seq"] == 1 and owj.open_tasks(data) == []


    def test_upstream_revert_supersedes_unwritten_event(self, data_root, ledger_calls):
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        real = writer._step_actual
        writer._step_actual = lambda task, source=None: _fail()
        assert writer.handle(CODE, _act(nav="1.1100", rate=0.6))["status"] == "pending"
        writer._step_actual = real
        # 上游又回到盘上这份:未写成的 1.11 事件作废,之后的续做不得把它写回。
        assert writer.handle(CODE, _act())["status"] == "unchanged"
        writer.resume_all()
        assert _disk_nav() == D("1.1")
        task = _journal()["tasks"][f"{CODE}|1"]
        assert task["extra"]["superseded_reason"] == "upstream_reverted"

    def test_takeover_remembers_trusted_fact_from_disk(self, data_root, ledger_calls):
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        assert writer.handle(CODE, _act())["status"] == "unchanged"
        assert _journal()["codes"][CODE]["trusted"]["date"] == "2026-10-12"


class TestFullFacts:
    """重审 P0-4:按业务实际消费的全部字段判断官方事实是否变化。"""

    def test_dividend_evidence_change_alone_is_a_new_event(self, data_root, ledger_calls):
        base = _act(**{official_sanity.NAV_EVENT_KEY: False})
        _seed(prev=_act(**PREV))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        assert writer.handle(CODE, base)["status"] == "written"
        n_calls = len(ledger_calls)
        changed = dict(base, ljjz=D("1.3000"), **{official_sanity.NAV_EVENT_KEY: True})
        clock.now += 60
        assert writer.handle(CODE, changed)["status"] == "written"
        assert len(ledger_calls) == n_calls + 1 and ledger_calls[-1]["acts"][CODE]["ljjz"] == D("1.3000")
        disk = _disk_entry()["actual"]
        assert D(str(disk["ljjz"])) == D("1.3") and disk[official_sanity.NAV_EVENT_KEY] is True

    def test_volatile_fetch_time_alone_is_not_a_change(self, data_root, ledger_calls):
        from core.mutual_identity import MUTUAL_ASOF_KEY
        _seed(prev=_act(**{MUTUAL_ASOF_KEY: 1.0}))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        assert writer.handle(CODE, _act(**{MUTUAL_ASOF_KEY: 2.0}))["status"] == "unchanged"

    def test_window_evidence_change_is_a_new_event(self, data_root, ledger_calls):
        from core.valuation.official_window import OFFICIAL_WINDOW_KEY
        _seed(prev=_act(**{OFFICIAL_WINDOW_KEY: {"20261012": 0.5}}))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        later = _act(**{OFFICIAL_WINDOW_KEY: {"20261012": 0.5, "20261009": 0.1}})
        assert writer.handle(CODE, later)["status"] == "written"

    def test_first_takeover_repairs_missing_ledger_baseline(self, data_root, ledger_calls):
        _seed(prev=_act(), ledger=False)       # 旧流程写了官净,账本还没跟上
        clock, published = Clock(), []
        writer = _writer(clock, published)
        assert writer.handle(CODE, _act())["status"] == "repaired"
        assert _ledger(data_root)["last_seen_date"] == "2026-10-12"
        assert writer.handle(CODE, _act())["status"] == "unchanged"


class TestOfficialRetention:
    """重审 P0-5:写权模式下官净不过期、不随换锚清除;过期后的更旧净值不被接受。"""

    def test_expired_timestamp_and_reanchor_keep_actual(self, data_root):
        _seed(prev=_act(), actual_ts=time.time() - 10 * 3600)
        view = config.load_cache_view((CODE,))
        assert view[CODE]["actual"]["date"] == "2026-10-12", "写权模式下官净不按 4 小时过期"
        entry = view[CODE]
        cache_schema.invalidate_dependents(entry, cache_schema.STRATEGY)
        assert entry["actual"]["date"] == "2026-10-12", "换锚不连带清除官净"

    def test_other_modes_keep_old_expiry_and_cascade(self, data_root, monkeypatch):
        monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_SHADOW)
        _seed(prev=_act(), actual_ts=time.time() - 10 * 3600)
        assert "actual" not in config.load_cache_view((CODE,))[CODE]
        entry = {"actual": _act(), "actual_ts": time.time(), "strategy": {}}
        cache_schema.invalidate_dependents(entry, cache_schema.STRATEGY)
        assert "actual" not in entry

    def test_older_nav_after_long_gap_is_rejected(self, data_root, ledger_calls):
        _seed(prev=_act(), actual_ts=time.time() - 10 * 3600)
        clock, published = Clock(), []
        writer = _writer(clock, published)
        assert writer.handle(CODE, _act(**PREV))["status"] == "rejected"
        assert _disk_entry()["actual"]["date"] == "2026-10-12"

    def test_trusted_fact_guards_even_if_cache_lost_actual(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        writer.handle(CODE, _act())
        # 缓存里的官净被外部清掉:可信官净仍挡住更旧的净值,同一净值重新到达则写回。
        view = config.load_cache_view((CODE,))
        view[CODE].pop("actual", None)
        view[CODE].pop("actual_ts", None)
        config.save_cache(view)
        assert writer.handle(CODE, _act(**PREV))["status"] == "rejected"
        assert writer.handle(CODE, _act())["status"] == "written"
        assert _disk_entry()["actual"]["date"] == "2026-10-12"


class TestFence:
    """重审 P0-1:新代接管之后,旧代不能再写任何正式数据。"""

    def test_takeover_between_register_and_write_blocks_old_writer(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        clock, published = Clock(), []
        old = _writer(clock, published)
        real_register = old._register

        def register_then_takeover(*a, **k):
            task = real_register(*a, **k)
            owj.Journal().claim(pid=999, now=clock.now)       # 新进程完成接管
            return task

        old._register = register_then_takeover
        result = old.handle(CODE, _act())
        assert result["status"] in ("pending", "unavailable")
        assert _disk_nav() == D("1.0") and _ledger_nav(data_root) == D("1.0"), "旧代不得改缓存或账本"
        assert not old.available()

    def test_stop_waits_for_inflight_and_then_fences(self, data_root, ledger_calls):
        import threading
        _seed(prev=_act(**PREV))
        clock, published = Clock(), []
        writer = _writer(clock, published)
        entered, release = threading.Event(), threading.Event()
        real = writer._step_ledger

        def slow_ledger(task):
            entered.set()
            release.wait(5)
            return real(task)

        writer._step_ledger = slow_ledger
        worker = threading.Thread(target=writer.handle, args=(CODE, _act()))
        worker.start()
        assert entered.wait(5)
        stopper = threading.Thread(target=writer.stop)
        stopper.start()
        time.sleep(0.1)
        assert stopper.is_alive(), "停止要等在途写入退出"
        release.set()
        worker.join(5)
        stopper.join(5)
        assert _journal()["writer"]["stopped_at"] is not None
        assert writer.handle(CODE, _act(nav="1.2000"))["status"] == "unavailable"


class TestAttribution:
    def test_waiting_for_lock_does_not_push_eligible_day(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        clock, published = Clock("2026-10-13 00:00:01"), []
        writer = _writer(clock, published)
        writer.handle(CODE, _act(), observed_at=_wall("2026-10-12 23:59:59"))
        assert ledger_calls[-1]["booked"] == {CODE: "2026-10-12"}

    def test_restart_after_partial_write_books_first_eligible_day(self, data_root, ledger_calls, monkeypatch):
        _seed(prev=_act(**PREV), pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
        clock, published = Clock("2026-10-12 23:32"), []
        writer = _writer(clock, published)
        real = ncl.observe_codes
        monkeypatch.setattr(ncl, "observe_codes", _fail)
        assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "pending"
        (task,) = owj.open_tasks(_journal())
        assert task["steps"]["actual"] == "done" and task["steps"]["ledger"] is None and task["attempts"] == 1
        monkeypatch.setattr(ncl, "observe_codes", real)
        clock.now = _wall("2026-10-13 00:05")
        fresh = _writer(clock, published)
        assert fresh.resume_all() == 1
        assert ledger_calls[-1]["booked"] == {CODE: "2026-10-12"}
        event = [e for e in _ledger(data_root)["events"] if e.get("nav_date") == "2026-10-12"][-1]
        assert event["booked_date"] == "2026-10-12" and event.get("written_date") == TODAY
        assert [row["date"] for row in _disk_entry()["error_history"]] == ["2026-10-12"]
        assert [g["kind"] for g in _journal()["gaps"]] == ["writer_unclean_exit"]
        n = len(published)
        assert fresh.resume_all() == 0 and len(published) == n


class TestRateGrace:
    def test_missing_rate_reuses_disk_rate_of_same_nav(self, data_root, ledger_calls):
        """重审 P1-7:宽限期结束仍缺涨幅时沿用盘上同一笔净值的涨幅,不把有效涨幅覆盖为空。"""
        _seed(prev=_act())
        clock, published = Clock(), []
        writer = _writer(clock, published)
        assert writer.handle(CODE, _act(rate=None))["status"] == "unchanged"
        assert _disk_entry()["actual"]["rate"] == 0.5


class TestSettlement:
    def test_two_same_day_same_amount_sells_both_settle(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        sell = {"sell_date": "2026-10-12", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[dict(sell), dict(sell)])])
        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store])
        assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "written"
        (row,) = store.load_funds_table().rows
        assert not row.get("pending_sells")
        assert [h["type"] for h in row["history"]].count("sell") == 2
        assert published[-1].funds_changed == frozenset({"alice"})

    def test_ledger_failure_blocks_sweep_settlement(self, data_root, ledger_calls, monkeypatch):
        """重审 P0-2:入账一直失败时,启动扫描也不得结算。"""
        _seed(prev=_act(**PREV))
        sell = {"sell_date": "2026-10-12", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[sell])])
        monkeypatch.setattr(ncl, "observe_codes", _fail)
        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store])
        writer.handle(CODE, _act(), owners=["alice"])
        writer.sweep_settlements(reason="test")
        writer.tick([CODE])
        (row,) = store.load_funds_table().rows
        assert row["pending_sells"] and not any(h["type"] == "sell" for h in row.get("history", []))
        items = list(_journal()["settle"].values())
        assert items and all(i["reason"] == "facts_unconfirmed" for i in items)

    def test_missing_exact_nav_retries_per_order_then_settles(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        sell = {"sell_date": "2026-10-08", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[sell])])
        answers = {"value": None}
        calls = []

        def fetch(code, day, **kw):
            calls.append((code, day, sorted(kw)))
            return answers["value"]

        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store], fetch_settle_nav=fetch,
                         before_request=lambda: True)
        writer.handle(CODE, _act(), owners=["alice"])
        (item,) = _journal()["settle"].values()
        assert item["owner"] == "alice" and item["order"].startswith("sell|20261008|10|")
        assert item["next_at"] - clock.now == 60.0
        assert calls[0][2] == ["on_request"], "精确取价逐请求限速"
        writer._settle_due_items(clock.now + 30)
        assert len(calls) == 1
        clock.now += 61
        writer._settle_due_items(clock.now)
        assert len(calls) == 2
        (item,) = _journal()["settle"].values()
        assert item["next_at"] - clock.now == 120.0
        answers["value"] = ("2026-10-08", D("0.9990"))
        clock.now += 121
        writer._settle_due_items(clock.now)
        (row,) = store.load_funds_table().rows
        assert not row.get("pending_sells") and row["history"][-1]["nav"] == D("0.9990")
        (item,) = _journal()["settle"].values()
        assert item["done_at"] is not None

    def test_table_read_failure_keeps_retry_items(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        sell = {"sell_date": "2026-10-08", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        real = _store("alice", [_row(pending_sells=[sell])])

        class Flaky:
            fail = False

            def __getattr__(self, name):
                return getattr(real, name)

            def load_funds_table(self):
                if self.fail:
                    raise OSError("暂时读不出")
                return real.load_funds_table()

        store = Flaky()
        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store], fetch_settle_nav=lambda *a, **k: None)
        writer.handle(CODE, _act(), owners=["alice"])
        (key,) = _journal()["settle"]
        store.fail = True
        clock.now += 61
        writer._settle_due_items(clock.now)
        item = _journal()["settle"][key]
        assert item["done_at"] is None and item["reason"] == "table_unreadable"

    def test_restart_does_not_consume_retry_attempts(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        sell = {"sell_date": "2026-10-08", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[sell])])
        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store], fetch_settle_nav=lambda *a, **k: None)
        writer.handle(CODE, _act(), owners=["alice"])
        before = dict(next(iter(_journal()["settle"].values())))
        writer.stop()
        fresh = _writer(clock, published, stores=lambda: [store], fetch_settle_nav=lambda *a, **k: None)
        fresh.resume_all()
        after = next(iter(_journal()["settle"].values()))
        assert after["attempts"] == before["attempts"] and after["next_at"] == before["next_at"]

    def test_backfilled_order_during_start_is_found_by_identity_change(self, data_root, ledger_calls):
        _seed(prev=_act())
        store = _store("alice", [_row()])
        clock, published = Clock("2026-10-13 09:00"), []
        writer = _writer(clock, published, stores=lambda: [store])
        writer.tick([CODE])                         # 建身份基线 + 启动补扫(此时没有待结算)
        sell = {"sell_date": "2026-10-12", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        with store.lock:
            store.save_funds([_row(pending_sells=[sell])])
        clock.now += 31
        writer.tick([CODE])
        (row,) = store.load_funds_table().rows
        assert not row.get("pending_sells") and row["history"][-1]["type"] == "sell"

    def test_cancelled_order_is_not_resurrected(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        sell = {"sell_date": "2026-10-12", "sell_shares": "10", "old_cost": "1.0000", "fee_rate": "0"}
        store = _store("alice", [_row(pending_sells=[sell])])
        clock, published = Clock(), []
        writer = _writer(clock, published, stores=lambda: [store])
        real_settle = writer._engine.settle_codes

        def cancel_then_settle(st, codes, cache, exact, **kw):
            with st.lock:
                st.save_funds([_row()])
            return real_settle(st, codes, cache, exact, **kw)

        writer._engine.settle_codes = cancel_then_settle
        writer.handle(CODE, _act(), owners=["alice"])
        (row,) = store.load_funds_table().rows
        assert not row.get("history") and not row.get("pending_sells")


class TestEvidencePairing:
    """重审 P1-4:证据账本的正式配对归官净流,用已提交的全部官方值;启动时补配切换前未配上的。"""

    def test_pair_step_pairs_evidence_with_committed_rates(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV), pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
        calls = []
        clock, published = Clock(), []
        writer = _writer(clock, published, pair_evidence=lambda rates: calls.append(rates) or {"paired": 1})
        writer.handle(CODE, _act())
        assert calls and CODE in calls[-1]
        assert any("2026-10-12" in str(day) or "20261012" in str(day) for day in calls[-1][CODE])

    def test_evidence_failure_keeps_pair_step_open(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV), pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
        state = {"fail": True}

        def pair(rates):
            if state["fail"]:
                raise OSError("账本暂不可写")
            return {"paired": 1}

        clock, published = Clock(), []
        writer = _writer(clock, published, pair_evidence=pair)
        assert writer.handle(CODE, _act())["status"] == "pending"
        (task,) = owj.open_tasks(_journal())
        assert task["steps"]["pair"] is None
        state["fail"] = False
        assert writer.resume_all() == 1 and owj.open_tasks(_journal()) == []
        assert len(_disk_entry()["error_history"]) == 1, "重做配对步骤不重复计误差"

    def test_startup_sweep_pairs_pre_switch_rows_once(self, data_root, ledger_calls):
        entry = {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}, "actual": _act(), "actual_ts": time.time(),
                 "error_history": [{"date": "2026-10-12", "est_raw": 0.8, "official": 0.5, "diff": 0.3,
                                    "source": "拟合"}]}
        _save_cache({CODE: entry})
        calls = []
        clock, published = Clock(), []
        writer = _writer(clock, published, pair_evidence=lambda rates: calls.append(rates) or {"paired": 2})
        writer.tick([CODE])
        clock.now += 31
        writer.tick([CODE])
        assert len(calls) == 1 and CODE in calls[0]


class TestMaintenance:
    def test_tick_prunes_old_finished_events(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        clock, published = Clock("2026-10-01 09:00"), []
        writer = _writer(clock, published)
        writer.handle(CODE, _act(day="2026-10-10", base_day="2026-10-09"))
        writer.handle(CODE, _act())
        assert len(_journal()["tasks"]) == 2
        clock.now = _wall("2026-10-20 09:00")
        writer.tick([CODE])
        assert list(_journal()["tasks"]) == [f"{CODE}|2"]

    def test_notify_failure_is_resumed_once(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        clock, seen = Clock(), []
        state = {"fail": True}

        def publish(event):
            if state["fail"]:
                raise RuntimeError("页面暂不可用")
            seen.append(event)

        writer = ow.OfficialWriter(wall=clock, today=lambda: TODAY, publish=publish, stores=lambda: [])
        assert writer.start()
        assert writer.handle(CODE, _act())["status"] == "pending"
        (task,) = owj.open_tasks(_journal())
        assert [s for s, v in task["steps"].items() if v is None] == ["notify"]
        state["fail"] = False
        assert writer.resume_all() == 1 and len(seen) == 1
        assert writer.resume_all() == 0 and len(seen) == 1

    def test_rollback_to_cycle_does_not_duplicate_ledger_or_pairs(self, data_root, ledger_calls, monkeypatch):
        from core.engine.monitor import LiveMonitorEngine
        _seed(prev=_act(**PREV), pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
        clock, published = Clock(), []
        writer = _writer(clock, published)
        writer.handle(CODE, _act(), owners=["alice"])
        writer.stop()
        events_before = _ledger(data_root)["events"]
        history_before = _disk_entry()["error_history"]
        monkeypatch.setenv(official_mode.MODE_ENV, official_mode.MODE_SHADOW)
        ncl._reset_mem_cache()
        assert ncl.observe_batch({CODE: _act()}, today_iso=TODAY) == 0
        view = config.load_cache_view((CODE,))
        entry = view[CODE]
        assert LiveMonitorEngine.pair_official(entry, code=CODE, name="测试基金", act=entry["actual"]) == []
        assert _ledger(data_root)["events"] == events_before and entry["error_history"] == history_before


class TestStreamWiring:
    def _records(self):
        return [{"FSRQ": "2026-10-12", "DWJZ": "1.1000", "LJJZ": "1.1000", "JZZZL": "0.50"},
                {"FSRQ": "2026-10-09", "DWJZ": "1.0000", "LJJZ": "1.0000", "JZZZL": "0.10"},
                {"FSRQ": "2026-10-08", "DWJZ": "0.9990", "LJJZ": "0.9990", "JZZZL": "0.20"}]

    def test_write_mode_dispatches_with_first_observation_and_skips_shadow_file(self, data_root):
        handled = []

        class FakeWriter:
            def __init__(self, stream):
                pass

            def start(self):
                return True

            def stop(self):
                pass

            def handle(self, code, act, owners=(), observed_at=None):
                handled.append((code, act["date"], tuple(owners), observed_at))
                return {"status": "pending" if len(handled) == 1 else "written"}

            def tick(self, codes):
                pass

            def stats(self):
                return {}

        records = self._records()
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
            st = stream._codes[CODE]
            assert st.retry_m is not None and st.retry_m - stream._mono() <= osm.WRITE_RETRY_SECONDS + 1, \
                "步骤未完成时短间隔重抓,不按长 TTL"
            time.sleep(0.01)
            assert gen.admission.try_acquire()
            stream._fetch_task(gen, CODE)
            assert handled[0][2] == ("alice",) and handled[1][3] == handled[0][3], "重抓沿用首次观测时刻"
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


def _sell(day="2026-10-12", amount="10"):
    return {"sell_date": day, "sell_shares": amount, "old_cost": "1.0000", "fee_rate": "0"}


def test_previous_fetch_cannot_borrow_restarted_writer(data_root, monkeypatch):
    import threading

    _seed(prev=_act(**PREV))
    clock = Clock()
    stream = osm.OfficialStream(
        wall=clock, today=lambda: TODAY, fetch_raw=lambda code: TestStreamWiring()._records(),
        writer_factory=lambda _: ow.OfficialWriter(wall=clock, today=lambda: TODAY, stores=lambda: []),
    )
    monkeypatch.setattr(stream, "_collect_codes", lambda: ({"alice": {CODE}}, set()))
    monkeypatch.setattr(stream, "_run", lambda gen: gen.stop_event.wait(5))
    entered, release = threading.Event(), threading.Event()
    original = stream._write_one

    def pause(*args, **kw):
        entered.set()
        assert release.wait(5)
        return original(*args, **kw)

    monkeypatch.setattr(stream, "_write_one", pause)
    try:
        assert stream.start()
        gen = stream._generation
        assert gen.admission.try_acquire()
        future = gen.pool("fetch", 1, "test").submit(stream._fetch_task, gen, CODE)
        assert entered.wait(5)
        stream.stop()
        assert stream.start()
        stream._writer.handle(CODE, _act(nav="1.11"))
        release.set()
        future.result(timeout=5)
        assert _disk_nav() == _ledger_nav(data_root) == D("1.11")
        assert len(_journal()["tasks"]) == 1
    finally:
        release.set()
        stream.stop()


@pytest.mark.parametrize("change,booked", [
    ({}, "2026-10-12"),
    ({"prev_rate": 0.15}, "2026-10-12"),
    ({"nav": "1.11", "rate": 0.6}, "2026-10-13"),
])
def test_register_raises_short_retry_keeps_observed_day(data_root, monkeypatch, change, booked):
    _seed(prev=_act(**PREV))
    clock = Clock("2026-10-12 23:59:55")
    stream = osm.OfficialStream(wall=clock, mono=clock, today=lambda: TODAY)
    writer = stream._writer = _writer(clock, [])
    stream._apply_codes([CODE])
    with monkeypatch.context() as scoped:
        scoped.setattr(writer._journal, "_save", _fail)
        stream._handle_success(stream._generation, CODE, _act(), clock.now, 0.)
    assert stream._due_m(stream._codes[CODE]) == clock.now + 60
    clock.now += 61
    stream._handle_success(stream._generation, CODE, _act(**change), clock.now, 0.)
    assert _ledger(data_root)["events"][-1]["booked_date"] == booked


@pytest.mark.parametrize("correction", [False, True])
def test_older_cache_cannot_lower_trusted_date(data_root, correction):
    _seed(prev=_act(**PREV))
    writer = _writer(Clock(), [])
    writer.handle(CODE, _act())
    _seed(prev=_act(**PREV), ledger=False)
    candidate = _act(**PREV)
    if correction:
        candidate["nav"] = D("1.02")
    assert writer.handle(CODE, candidate)["status"] == "rejected"
    assert _journal()["codes"][CODE]["trusted"]["date"] == "2026-10-12"
    assert _ledger_nav(data_root) == D("1.1")


@pytest.mark.parametrize("change,booked", [
    ({"prev_rate": 0.15}, "2026-10-12"),
    ({"nav": "1.11", "rate": 0.6}, "2026-10-13"),
])
def test_midnight_replacement_preserves_only_same_booking(data_root, monkeypatch, change, booked):
    _seed(prev=_act(**PREV))
    clock = Clock("2026-10-12 23:59:55")
    writer = _writer(clock, [])
    with monkeypatch.context() as scoped:
        scoped.setattr(ncl, "observe_codes", _fail)
        assert writer.handle(CODE, _act())["status"] == "pending"
    clock.now += 61
    assert _writer(clock, []).handle(CODE, _act(**change))["status"] == "written"
    assert _ledger(data_root)["events"][-1]["booked_date"] == booked


def test_disk_rate_can_be_merged_with_network_history(data_root):
    _seed(prev=_act())
    writer = _writer(Clock(), [])
    assert writer.handle(CODE, _act(rate=None, prev_rate=1.01))["status"] == "written"
    assert _disk_entry()["actual"]["prev_rate"] == 1.01
    assert _disk_entry()["actual"]["rate"] == 0.5


def test_takeover_repairs_mutual_label_without_new_pairs(data_root):
    from core import mutual_identity

    code = "968998"
    actual = dict(_act(rate=0., base_nav="1.10"), official_window={"20261012": 0.},
                  **{mutual_identity.OFFICIAL_SOURCE_KEY: mutual_identity.OFFICIAL_SOURCE})
    _save_cache({code: {"actual": actual, "actual_ts": time.time(),
                        "strategy": {"algo_id": "INDEX", "anchor": "usINX"},
                        "error_history": [{"date": "2026-10-12", "est_raw": 0., "official": -0.8333,
                                           "diff": 0.8333, "source": "拟合"}]}})
    writer = _writer(Clock(), [], pair_evidence=lambda _: {})
    assert writer.handle(code, actual)["status"] == "repaired"
    assert _disk_entry(code)["error_history"][0]["official"] == 0.
    assert writer.handle(code, actual)["status"] == "unchanged"



def test_settle_request_disables_hidden_network_retries(monkeypatch):
    requests = []

    def fake(code, day, *, session, on_request):
        assert session.get_adapter("https://").max_retries.total == 0
        on_request()
        return code, day

    monkeypatch.setattr(ow.FETCHER, "get_settle_nav", fake)
    result = ow.OfficialWriter._request_settle_nav(CODE, TODAY, on_request=lambda: requests.append(1))
    assert result == (CODE, TODAY)
    assert requests == [1]


def test_startup_requires_real_ledger_before_settlement(data_root):
    _seed(prev=_act(**PREV))
    _seed(prev=_act(), ledger=False)
    store = _store("alice", [_row(pending_sells=[_sell()])])
    writer = _writer(Clock(), [], stores=lambda: [store])
    writer.tick([CODE])
    assert store.load_funds_table().rows[0]["pending_sells"]
    assert writer.handle(CODE, _act())["status"] == "repaired"
    assert _ledger_nav(data_root) == _disk_nav()
    assert len(store.load_funds_table().rows[0]["history"]) == 1


def test_resume_drift_skips_before_settlement_and_persists_skip(data_root, monkeypatch):
    _seed(prev=_act(**PREV))
    store = _store("alice", [_row(pending_sells=[_sell()])])
    clock = Clock()
    writer = _writer(clock, [], stores=lambda: [store])
    monkeypatch.setattr(writer, "_settle_code", _fail)
    first = writer.handle(CODE, _act())
    assert first["status"] == "pending"
    writer.stop()
    _seed(prev=_act(nav="1.11"), ledger=False)
    fresh = _writer(clock, [], stores=lambda: [store])
    fresh.tick([CODE])
    task = _journal()["tasks"][first["task"]]
    assert task["steps"]["settle"] == owj.STEP_SKIPPED
    assert owj.finished(task)
    assert store.load_funds_table().rows[0]["pending_sells"]
    assert fresh.handle(CODE, _act(nav="1.11"))["status"] == "repaired"
    assert _ledger_nav(data_root) == _disk_nav()
    assert len(store.load_funds_table().rows[0]["history"]) == 1


def test_retry_deadlines_survive_startup_and_are_per_owner_and_order(data_root):
    _seed(prev=_act(**PREV))
    alice = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])])
    bob = _store("bob", [_row()])
    clock, requests = Clock(), []

    def start():
        return _writer(clock, [], stores=lambda: [alice, bob],
                       fetch_settle_nav=lambda code, day: requests.append(str(day)))

    writer = start()
    writer.handle(CODE, _act())
    (before,) = _journal()["settle"].values()
    writer.stop()
    clock.now += 10
    fresh = start()
    fresh.tick([CODE])
    assert len(requests) == 1
    assert list(_journal()["settle"].values()) == [before]
    with alice.lock:
        alice.save_funds([_row(pending_sells=[_sell("2026-10-08"), _sell("2026-09-30")])])
    with bob.lock:
        bob.save_funds([_row(pending_sells=[_sell("2026-10-08")])])
    clock.now += 31
    fresh.tick()
    assert len(requests) == 3
    clock.now += 31
    fresh.tick()
    assert len(requests) == 4
    assert requests[-1] == requests[0]
    attempts = {(i["owner"], i["trade_day"]): i["attempts"] for i in _journal()["settle"].values()}
    assert attempts == {("alice", "20261008"): 2, ("alice", "20260930"): 1, ("bob", "20261008"): 1}


@pytest.mark.parametrize("during_event", [True, False])
def test_first_table_read_failure_retried_without_file_change(data_root, monkeypatch, during_event):
    _seed(prev=_act(**PREV) if during_event else _act())
    store = _store("alice", [_row(pending_sells=[_sell()])])
    clock = Clock()
    writer = _writer(clock, [], stores=lambda: [store])
    if during_event:
        writer.tick()
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "load_funds_table", _fail)
        if during_event:
            writer.handle(CODE, _act(), name="测试")
        else:
            writer.tick()
    clock.now += 61
    writer.tick()
    assert len(store.load_funds_table().rows[0].get("history", [])) == 1


@pytest.mark.parametrize("crash_at", ["pair", "receipt"])
def test_settled_account_notified_after_restart(data_root, monkeypatch, crash_at):
    _seed(prev=_act(**PREV))
    store = _store("alice", [_row(pending_sells=[_sell()])])
    clock, published = Clock(), []
    writer = _writer(clock, published, stores=lambda: [store])
    if crash_at == "pair":
        monkeypatch.setattr(writer, "_step_pair", _fail)
    else:
        real = writer._engine.settle_codes

        def crash_after_save(*args, **kwargs):
            assert real(*args, **kwargs).saved
            raise OSError("资金已写，回执未写")

        monkeypatch.setattr(writer._engine, "settle_codes", crash_after_save)
    assert writer.handle(CODE, _act())["status"] == "pending"
    assert not published
    writer.stop()
    fresh = _writer(clock, published, stores=lambda: [store])
    fresh.resume_all()
    assert published[-1].funds_changed == published[-1].owners == frozenset({"alice"})
    assert "settle" in published[-1].kinds
    assert len(store.load_funds_table().rows[0]["history"]) == 1


def test_new_order_same_price_does_not_settle_another_early(data_root):
    _seed(prev=_act(**PREV))
    pending = _sell("2026-10-08")
    store = _store("alice", [_row(pending_sells=[pending])])
    clock = Clock()
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda *args: None)
    writer.handle(CODE, _act())
    writer._fetch_settle_nav = lambda code, day: (day, D("0.9990"))
    with store.lock:
        store.save_funds([_row(pending_sells=[pending, _sell("2026-10-08", "15")])])
    clock.now += 10
    writer.tick()
    row = store.load_funds_table().rows[0]
    assert [o["sell_shares"] for o in row["pending_sells"]] == [D("10")]
    assert len(row["history"]) == 1
    clock.now += 51
    writer.tick()
    row = store.load_funds_table().rows[0]
    assert not row.get("pending_sells") and len(row["history"]) == 2


def test_new_event_resets_existing_backoff_even_when_table_unreadable(data_root, monkeypatch):
    _seed(prev=_act(**PREV))
    store = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])])
    clock = Clock()
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda *args: None)
    writer.handle(CODE, _act())
    clock.now += 60
    writer.tick()
    (item,) = _journal()["settle"].values()
    assert item["next_at"] == clock.now + 120
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "load_funds_table", _fail)
        writer.handle(CODE, _act(nav="1.11"), name="测试")
    writer._fetch_settle_nav = lambda code, day: (day, D("0.9990"))
    clock.now += 61
    writer.tick()
    assert len(store.load_funds_table().rows[0].get("history", [])) == 1


@pytest.mark.parametrize("source,exact,expected", [
    ({"nav_only": True}, ("2026-10-12", "1.10"), True),
    ({"official_source": "hk_mutual"}, ("2026-10-12", "1.10"), True),
    ({"official_source": "hk_mutual", "mutual_days": {"2026-10-09": {"state": "boundary", "nav": "1"}}},
     ("2026-10-12", "1.10"), True),
    ({"nav_only": True}, ("2026-10-12", "1.11"), False),
    ({"nav_only": True}, ("2026-10-13", "1.10"), False),
    ({}, ("2026-10-12", "1.10"), False),
    ({"official_source": "hk_mutual", "mutual_days": {"2026-10-12": {"state": "boundary", "nav": "1.10"}}},
     ("2026-10-12", "1.10"), False),
])
def test_mutual_exact_price_settles_without_inventing_bookings(data_root, monkeypatch, source, exact, expected):
    code = "968998"
    key = "9999999998"
    act = {"date": "2026-10-12", "nav": D("1.10"), **source}
    _save_cache({code: {"actual": act, "actual_ts": time.time()}})
    monkeypatch.setattr(ow.hk_mutual, "local_profile", lambda _: {"currency": "CNY", "hk_code": key})
    store = _store("alice", [_row(code, pending_sells=[dict(_sell(), mutual_hk=key)])])
    writer = _writer(Clock(), [], stores=lambda: [store], fetch_settle_nav=lambda *a, **kw: (exact[0], D(exact[1])))
    writer.tick()
    row = store.load_funds_table().rows[0]
    assert bool(row.get("history")) is expected
    assert bool(row.get("pending_sells")) is not expected
    if expected:
        assert row["history"][0]["nav"] == D("1.10")
    assert not (ncl.load_log_view((code,)).get("funds") or {}).get(code)


def test_unreadable_table_advances_only_due_retries_across_restart(data_root, monkeypatch):
    _seed(prev=_act(**PREV))
    store = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])])
    clock = Clock()

    def start():
        return _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda *a: None)

    writer = start()
    writer.handle(CODE, _act())
    clock.now += 60
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "load_funds_table", _fail)
        writer._settle_due_items(clock.now)
        (waiting,) = _journal()["settle"].values()
        assert waiting["next_at"] == clock.now + 120 and waiting["attempts"] == 2
        clock.now += 31
        writer.stop()
        writer = start()
        writer.tick()
        assert list(_journal()["settle"].values()) == [waiting]
        clock.now += 89
        writer.tick()
        (waiting,) = _journal()["settle"].values()
        assert waiting["next_at"] == clock.now + 300 and waiting["attempts"] == 3
    writer._fetch_settle_nav = lambda code, day: (day, D("0.9990"))
    clock.now += 300
    writer.tick()
    assert len(store.load_funds_table().rows[0]["history"]) == 1


def test_unreadable_account_first_sweep_backs_off(data_root, monkeypatch):
    _seed(prev=_act())
    store = _store("alice", [_row(pending_sells=[_sell()])])
    clock, reads = Clock(), []
    writer = _writer(clock, [], stores=lambda: [store])

    def unreadable(*args):
        reads.append(clock.now)
        raise OSError("暂时不可读")

    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "load_funds_table", unreadable)
        for elapsed in (0, 30, 30, 30):
            clock.now += elapsed
            writer.tick()
        assert len(reads) == 2
    clock.now += 90
    writer.tick()
    assert len(store.load_funds_table().rows[0]["history"]) == 1


@pytest.mark.parametrize("stage", ["discard", "scan_save", "scan_notify", "retry_notify"])
def test_settlement_refresh_survives_discard_and_sweep_crashes(data_root, monkeypatch, stage):
    clock, seen = Clock(), []
    event = stage == "discard"
    _seed(prev=_act(**PREV) if event else _act())
    sell = _sell("2026-10-08") if stage == "retry_notify" else _sell()
    store = _store("alice", [_row(pending_sells=[sell])])

    def start():
        return _writer(clock, seen, stores=lambda: [store], fetch_settle_nav=lambda *a: None)

    writer = start()
    if event:
        monkeypatch.setattr(writer, "_step_pair", _fail)
        assert writer.handle(CODE, _act())["status"] == "pending"
        _seed(prev=_act(nav="1.11"), ledger=False)
    elif stage == "scan_save":
        real = writer._engine.settle_codes

        def after_save(*args, **kwargs):
            assert real(*args, **kwargs).saved
            raise OSError("已写资金，回执中断")

        monkeypatch.setattr(writer._engine, "settle_codes", after_save)
        writer.tick()
    else:
        if stage == "retry_notify":
            writer.tick()
            assert not _journal().get("settle_notify")
            clock.now += 61
            writer._fetch_settle_nav = lambda code, day: (day, D("0.9990"))
        monkeypatch.setattr(writer, "_notify_settle", _fail)
        writer.tick()
    assert not seen
    assert len(store.load_funds_table().rows[0]["history"]) == 1
    writer.stop()
    if event:
        # 作废和登记补发要在同一次原子写里；此时既没有后继事件，页面又暂时不可用。
        writer = start()
        monkeypatch.setattr(writer, "_notify_settle", _fail)
        writer.resume_all()
        assert not owj.open_tasks(_journal())
        writer.stop()
    fresh = start()
    fresh.resume_all()
    fresh.tick()
    fresh.resume_all()
    assert len(seen) == 1
    assert seen[0].owners == seen[0].funds_changed == frozenset({"alice"})
    assert seen[0].kinds == frozenset({"settle"}) and seen[0].nav_dates == {}
    assert not _journal().get("settle_notify")
    assert len(store.load_funds_table().rows[0]["history"]) == 1


def test_invalid_outgoing_fact_halts_without_blame_on_disk(data_root, caplog):
    _seed(prev=_act(**PREV))
    clock, seen = Clock(), []
    writer = _writer(clock, seen)
    before = writer._journal.path().read_bytes()
    bad = _act(official_window={"20261012": float("nan")}, note="private-test-marker")
    assert writer.handle(CODE, bad)["status"] == "unavailable"
    assert writer.stats()["unavailable"].startswith("journal_write_invalid:")
    assert "严格 JSON" in caplog.text and "损坏" not in caplog.text
    assert "private-test-marker" not in caplog.text
    assert writer.handle(CODE, _act())["status"] == "unavailable"
    assert writer._journal.path().read_bytes() == before
    assert _ledger_nav(data_root) == _disk_nav() == D("1.0") and not seen
    writer.stop()
    fresh = _writer(clock, seen)
    assert fresh.handle(CODE, _act())["status"] == "written"
    assert _ledger_nav(data_root) == _disk_nav() == D("1.1")


def test_invalid_writer_registration_is_not_a_corrupt_file(data_root):
    clock = Clock()
    writer = _writer(clock, [])
    writer.stop()
    before = writer._journal.path().read_bytes()
    bad = ow.OfficialWriter(wall=lambda: float("nan"))
    assert not bad.start()
    assert bad.stats()["unavailable"].startswith("journal_write_invalid:")
    assert writer._journal.path().read_bytes() == before
    assert ow.OfficialWriter(wall=clock).start()

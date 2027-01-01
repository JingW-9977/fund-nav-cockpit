"""写权模式写入流水线(`core/engine/official_writer.py`):围栏、事件顺序、完整事实比较、官净保留、重启续做、
到期结算与逐订单重试。含独立重审首轮(02127687)复现的各个错账 / 漏账场景。

全部离线:数据根指到 tmp,上游官净与结算净值走注入的假函数。官净流调度线程不启动,直接调 `handle` / `tick`。
"""
import copy
import json
import threading
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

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
from web.services import official_status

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


class _Crash(BaseException):
    """进程被强杀:不是普通业务异常,不该被逐账户隔离接住。"""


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

    def test_takeover_with_lagging_disk_never_trusts_an_older_date(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        ncl.observe_codes({CODE: _act()}, today_iso=TODAY, booked_days={CODE: TODAY})
        ncl._reset_mem_cache()
        writer = _writer(Clock(), [])
        result = writer.handle(CODE, _act(**PREV))
        assert result == {"status": "rejected", "reason": "older_than_ledger"}
        assert not _journal()["codes"].get(CODE, {}).get("trusted")
        assert writer.handle(CODE, _act())["status"] == "written"
        assert _disk_entry()["actual"]["date"] == _act()["date"]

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
    def test_reissued_flat_day_auto_settles_once(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        day = "2026-10-12"
        clock = Clock("2026-10-13 21:00")
        stores = []
        writer = _writer(clock, [], stores=lambda: stores)
        assert writer.handle(CODE, _act(nav="1.0000", rate=0))["status"] == "written"
        assert writer.handle(CODE, _act(day=TODAY))["status"] == "written"
        assert day in ncl.settlement_index()[CODE][1]
        store = _store("sample", [_row(pending_buys=[
            {"buy_date": day, "buy_amount": "50.00", "fee_rate": "0"}])])
        stores.append(store)
        writer.sweep_settlements(reason="startup")
        assert store.load_funds_table().rows[0]["pending_buys"]
        restored = _act(day=TODAY, base_day=day, prev_rate=0)
        assert writer.handle(CODE, restored, owners=["sample"])["status"] == "written"
        after, = store.load_funds_table().rows
        assert not after.get("pending_buys") and after["history"][-1]["date"] == day
        assert after["shares"] == Decimal("150")
        assert writer.handle(CODE, restored, owners=["sample"])["status"] == "unchanged"
        assert store.load_funds_table().rows == [after]

    def test_retracted_day_flags_completed_trade_without_any_pending_order(self, data_root, ledger_calls):
        _seed(prev=_act(**PREV))
        store = _store("sample", [_row(pending_buys=[
            {"buy_date": "2026-10-12", "buy_amount": "50.00", "fee_rate": "0"}])])
        writer = _writer(Clock(), [], stores=lambda: [store])
        assert writer.handle(CODE, _act(nav="1.0000", rate=0), owners=["sample"])["status"] == "written"
        before, = store.load_funds_table().rows
        assert before["history"][-1]["date"] == "2026-10-12" and not before.get("pending_buys")
        assert writer.handle(CODE, _act(day=TODAY), owners=["sample"])["status"] == "written"
        after, = store.load_funds_table().rows
        assert after["cost_review"] == {"retracted": ["2026-10-12"]}
        assert after["history"] == before["history"] and after["shares"] == before["shares"]
        ncl._reset_mem_cache()
        writer.sweep_settlements(reason="startup")
        assert store.load_funds_table().rows == [after]
        restored = _act(day=TODAY, base_day="2026-10-12", prev_rate=0)
        assert writer.handle(CODE, restored, owners=["sample"])["status"] == "written"
        assert store.load_funds_table().rows == [after]  # 已经入账的仍须本人核对

    def test_retraction_without_open_orders_retries_failed_review_save(self, data_root, ledger_calls, monkeypatch):
        _seed(prev=_act(**PREV))
        day = "2026-10-12"
        store = _store("sample", [_row(history=[dict(type="sell", date=day, nav="1", shares="10", pnl="0")])])
        clock = Clock()
        writer = _writer(clock, [], stores=lambda: [store])
        writer.handle(CODE, _act(nav="1.0000", rate=0), owners=["sample"])
        with monkeypatch.context() as patch:
            patch.setattr(UserStore, "save_funds", _fail)
            writer.handle(CODE, _act(day=TODAY), owners=["sample"])
        assert "cost_review" not in store.load_funds_table().rows[0]
        retry, = [r for r in _journal()["settle"].values() if not r.get("done_at")]
        assert retry["order"] == ow.RESCAN and retry["reason"] == ow.SETTLE_SAVE_FAILED
        clock.now = retry["next_at"] + 1
        writer._settle_due_items(clock.now)
        assert store.load_funds_table().rows[0]["cost_review"]["retracted"] == [day]
        assert all(r.get("done_at") for r in _journal()["settle"].values())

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

    def fake(code, day, *, session, on_request, raise_errors):
        assert raise_errors is True              # 请求失败要传出来,不能当成「净值还没到」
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
            raise _Crash("资金已写，回执未写")

        monkeypatch.setattr(writer._engine, "settle_codes", crash_after_save)
    if crash_at == "receipt":
        with pytest.raises(_Crash):
            writer.handle(CODE, _act())
    else:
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


# ── 单只 / 单账户异常隔离与恢复 ───────────────────────────────────────────────
CODES = ("990901", "990902", "990903")
LADDER = (60, 120, 300, 900, 1800, 3600)


def _seed_many(codes=CODES, act=None):
    """几只虚构基金都已有官净并入过账:到期项只等结算。"""
    act = act or _act()
    _save_cache({code: {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}, "actual": act,
                        "actual_ts": time.time()} for code in codes})
    ncl.observe_codes({code: act for code in codes}, today_iso=act["date"], booked_days=dict.fromkeys(codes, act["date"]))


def _break(writer, bad, error=ValueError):
    """`bad(账户, 代码)` 为真时结算抛异常;返回开关,置空即恢复。"""
    switch, real, tried = {"on": True}, writer._engine.settle_codes, []

    def settle(store, codes, *args, **kwargs):
        (code,) = codes
        tried.append((store.username, code))
        if switch["on"] and bad(store.username, code):
            raise error("虚构坏数据 12345.67")
        return real(store, codes, *args, **kwargs)

    writer._engine.settle_codes = settle
    return switch, tried


def _open_items():
    return {key: item for key, item in _journal()["settle"].items() if item.get("done_at") is None}


def _done(store, code):
    row = next(row for row in store.load_funds_table().rows if row["code"] == code)
    return len(row.get("history", [])) == 1 and not row.get("pending_sells")


def _pending_rows(codes=CODES):
    return [_row(code, pending_sells=[_sell()]) for code in codes]


def test_one_broken_fund_never_blocks_others_and_retries_on_the_ladder(data_root):
    """没有资金文件变化、没有新官净:失败的那只按 1/2/5/15/30 分钟、之后每小时自己重试,恢复后只成交一次。"""
    _seed_many()
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [store])
    switch, tried = _break(writer, lambda owner, code: code == CODES[1])
    before = store.load_funds_table().rows[1]
    writer.tick()
    assert [_done(store, code) for code in CODES] == [True, False, True]
    assert store.load_funds_table().rows[1] == before
    (key, item), = _open_items().items()
    assert key == f"alice|{CODES[1]}|sell|20261012|10|#1" and item["faults"] == {"settle_error": clock.now}
    assert item["last_error"] == "ValueError"              # 异常正文可能带金额,不进待办
    stats = writer.stats()
    assert stats["settle_failed"] == stats["settle_errors"] == 1 and stats["settle_failed_since"] == clock.now
    clock.now += 31
    writer.tick()                                          # 资金表因 1、3 成交而变化:复扫会再试一次,但不消耗失败项的次数
    assert tried[-1] == ("alice", CODES[1]) and _open_items()[key] == item
    clock.now -= 31
    for step, delay in enumerate(LADDER, start=1):
        item = _open_items()[key]
        assert (item["ladder_attempts"], item["next_at"]) == (step, clock.now + delay)
        clock.now += delay - 1
        tried.clear()
        writer._last_tick = None
        writer.tick()
        assert tried == []
        clock.now += 1
        writer._last_tick = None
        writer.tick()
        assert tried == [("alice", CODES[1])]
    switch["on"] = False
    clock.now += 3600
    writer.tick()
    assert _done(store, CODES[1]) and not _open_items()
    assert writer.stats()["settle_recovered"] == 1 and "settle_failed" not in writer.stats()


def _run_ticks(writer, clock, hours):
    for _ in range(int(hours * 120)):
        clock.now += 30
        writer.tick()


def test_unsaved_settlement_is_a_failure_until_it_really_settles(data_root, monkeypatch, caplog):
    """先抛一次异常、随后资金表一直存不进去:失败时刻从头算起，不能因为补扫项换成逐笔登记就报「恢复」。"""
    caplog.set_level("INFO")
    _seed_many((CODE,))
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [store])
    switch, _tried = _break(writer, lambda owner, code: True)
    writer.tick()
    first, switch["on"] = clock.now, False
    save = type(store).save_funds
    monkeypatch.setattr(type(store), "save_funds", _fail)
    _run_ticks(writer, clock, 1)
    (item,) = _open_items().values()
    assert (item["order"] != "rescan", item["reason"], item["since"]) == (True, "save_failed", first)
    stats = writer.stats()
    assert (stats["settle_failed"], stats["settle_failed_since"]) == (1, first) and "settle_recovered" not in stats
    # 重启续接:失败时刻在待办里，不重新计时
    writer.stop()
    writer = _writer(clock, [], stores=lambda: [store])
    _run_ticks(writer, clock, 0.1)
    assert writer.stats()["settle_failed_since"] == first
    monkeypatch.setattr(type(store), "save_funds", save)
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and not _open_items()
    assert writer.stats()["settle_recovered"] == 1 and "settle_failed" not in writer.stats()
    recovered = [record.getMessage() for record in caplog.records if "官净流结算恢复" in record.getMessage()]
    assert len(recovered) == 1 and recovered[0].endswith("(save_failed/settle_error)")


def test_waiting_order_that_keeps_raising_never_counts_as_recovered(data_root):
    """已有自己等待时间的订单反复抛异常:补扫项先到期、那笔没到期被跳过，不能算恢复，失败时长也不清零。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_buys=[_buy("100")])]), Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: None)
    _run_ticks(writer, clock, 0.6)                              # 净值未到:正常等待，不算失败
    assert writer.stats()["settle_waiting"] == 1 and "settle_failed" not in writer.stats()
    real, broken = writer._engine.settle_codes, {"on": True}

    def settle(target, codes, view, exact, **kwargs):
        if broken["on"] and not kwargs["skip_orders"](target.load_funds_table().writable):
            raise ValueError("虚构坏数据")
        return real(target, codes, view, exact, **kwargs)

    writer._engine.settle_codes = settle
    writer._fetch_settle_nav = lambda code, day: (day, Decimal("1.0"))
    _run_ticks(writer, clock, 1)
    first = writer.stats()["settle_failed_since"]
    _run_ticks(writer, clock, 4)
    stats = writer.stats()
    assert (stats["settle_failed"], stats["settle_failed_since"]) == (1, first) and "settle_recovered" not in stats
    broken["on"] = False
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and writer.stats()["settle_recovered"] == 1 and "settle_failed" not in writer.stats()


def test_entry_that_never_gets_booked_is_reported_and_survives_restart(data_root, monkeypatch):
    """入账账本一直写不进去:事件保留续做，并给出从什么时候开始失败；重启后接着算。"""
    _seed(prev=_act(**PREV))
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [store])
    observe = ncl.observe_codes
    monkeypatch.setattr(ncl, "observe_codes", _fail)
    first = clock.now
    writer.handle(CODE, _act(), owners=["alice"])
    _run_ticks(writer, clock, 1)
    assert (writer.stats()["tasks_failed"], writer.stats()["tasks_failed_since"]) == (1, first)
    writer.stop()
    again = _writer(clock, [], stores=lambda: [store])
    _run_ticks(again, clock, 0.1)
    assert again.stats()["tasks_failed_since"] == first
    monkeypatch.setattr(ncl, "observe_codes", observe)
    _run_ticks(again, clock, 1.1)
    assert _done(store, CODE) and not {"open_tasks", "tasks_failed", "settle_failed"} & set(again.stats())


# ── 停写:一处读写待办出错,本进程随即不再提交任何业务写入 ──────────────────────────
def _facts(stores):
    """资金表、官净、入账账本此刻的盘上内容。"""
    return ([store.funds_file.read_bytes() for store in stores], _disk_entry(), ncl.load_log())


def _flaky_read(writer, times):
    """待办文件接下来 `times` 次读不出来(None = 一直)，之后恢复。"""
    real, left = writer._journal._read_locked, {"n": times}

    def read():
        if left["n"] is None or left["n"] > 0:
            left["n"] = None if left["n"] is None else left["n"] - 1
            raise owj.JournalUnreadable("待办文件读不出来: 虚构 I/O 错误")
        return real()

    writer._journal._read_locked = read
    return left


@pytest.mark.parametrize("times", [1, None])
@pytest.mark.parametrize("entry", ["start", "due", "handle", "resume"])
def test_unreadable_journal_stops_every_later_write(data_root, entry, times):
    """只失败一次、之后又读得出来，也不能接着结算:本轮后面的步骤与之后每一拍都停写。"""
    _seed(prev=_act(**PREV) if entry in ("handle", "resume") else _act())
    store, clock, published = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 09:00"), []
    writer = _writer(clock, published, stores=lambda: [store])
    if entry == "due":
        switch, _ = _break(writer, lambda owner, code: True)
        writer.tick()
        switch["on"] = False
        clock.now += 61
    elif entry == "resume":
        observe, ncl.observe_codes = ncl.observe_codes, _fail
        try:
            writer.handle(CODE, _act(), owners=["alice"])
        finally:
            ncl.observe_codes = observe
        clock.now += 61
    published.clear()
    before, sweep_day, identities = _facts([store]), writer._sweep_day, dict(writer._funds_identities)
    raw = writer._journal.path().read_bytes()
    _flaky_read(writer, times)
    if entry == "handle":
        assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "unavailable"
    else:
        writer.tick()
    assert not writer.available() and writer.stats()["unavailable"].startswith("journal_unreadable")
    _run_ticks(writer, clock, 0.1)
    assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "unavailable" and writer.resume_all() == 0
    assert _facts([store]) == before and published == []
    assert (writer._sweep_day, writer._funds_identities) == (sweep_day, identities)
    assert writer._journal.path().read_bytes() == raw          # 原件保留
    if times == 1:
        # 停写不丢写权的释放:正常停止照常标停，下一代不记异常退出，并把积压结完
        writer.stop()
        assert _journal()["writer"]["stopped_at"] == clock.now
        clock.now += 61
        fresh = _writer(clock, [], stores=lambda: [store])
        if entry == "handle":
            fresh.handle(CODE, _act(), owners=["alice"])
        fresh.tick()
        assert _done(store, CODE) and _journal()["gaps"] == []


@pytest.mark.parametrize("failure", ["unreadable", "invalid_outgoing"])
@pytest.mark.parametrize("route", ["settle", "handle"])
def test_worker_already_inside_is_rejected_at_commit(data_root, monkeypatch, route, failure):
    """另一条线程停写时，已经进来、正在锁外取价或抓取的任务,到正式提交那一步必须被拒。"""
    _seed(prev=_act() if route == "settle" else _act(**PREV))
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [store])
    before = _facts([store])
    inside, go = threading.Event(), threading.Event()

    def pause(result):
        inside.set()
        assert go.wait(10)
        return result

    if route == "settle":
        writer._fetch_settle_nav = lambda code, day: pause((day, D("0.9990")))
        worker = threading.Thread(target=writer.tick)
    else:
        view = config.load_cache_view
        monkeypatch.setattr(config, "load_cache_view", lambda codes: pause(view(codes))
                            if threading.current_thread() is worker and not go.is_set() else view(codes))
        worker = threading.Thread(target=writer.handle, args=(CODE, _act()), kwargs={"owners": ["alice"]})
    worker.start()
    assert inside.wait(10) and writer._active == 1
    if failure == "unreadable":
        _flaky_read(writer, 1)
        with pytest.raises(owj.JournalUnreadable):
            writer._read_journal()
    else:
        with pytest.raises(owj.JournalWriteInvalid), writer._fenced() as data:
            data["settle"]["坏键"] = {"owner": "alice"}
    go.set()
    worker.join(10)
    assert not worker.is_alive() and not writer.available() and writer._active == 0
    assert _facts([store]) == before and _journal()["tasks"] == {} and not _journal()["settle"]


def test_halt_is_decided_under_the_journal_lock(data_root):
    """停写状态在待办锁内落下:围栏里正在提交的那笔先完成,停写之后没有任何提交能插进来。"""
    _seed(prev=_act())
    writer = _writer(Clock(), [])
    held = []
    mark = writer._on_fence_error

    def marked(exc):
        if writer._unavailable is None:
            held.append(writer._journal.lock()._owner == threading.get_ident())
        mark(exc)

    writer._on_fence_error = marked
    _flaky_read(writer, 1)
    with pytest.raises(owj.JournalUnreadable):
        writer._read_journal()
    assert held == [True]
    with pytest.raises(owj.JournalDataError, match="已停写"), writer._fenced():
        raise AssertionError("停写后不得进入围栏")


# ── 整个账户读不出:失败时长落盘,重启不清零 ─────────────────────────────────────
def _readiness(monkeypatch, writer, clock):
    stream = osm.OfficialStream()
    stream._writer = writer
    monkeypatch.setattr(osm, "STREAM", SimpleNamespace(is_running=lambda: True, write_state=stream.write_state))
    monkeypatch.setattr(official_status.time, "time", clock)
    official_status.record_startup(True)
    return official_status.readiness_check()


@pytest.fixture
def unreadable(monkeypatch):
    """这些账户的资金表读不出来。"""
    owners, real = set(), UserStore.load_funds_table

    def load(self):
        if self.username in owners:
            raise OSError("虚构 I/O 错误")
        return real(self)

    monkeypatch.setattr(UserStore, "load_funds_table", load)
    return owners


@pytest.mark.parametrize("minutes,before,after", [(29, "ok", "warning"), (31, "warning", "warning")])
@pytest.mark.parametrize("clean_stop", [True, False])
def test_unreadable_account_keeps_its_clock_across_restart(data_root, monkeypatch, unreadable, minutes, before, after, clean_stop):
    _seed_many((CODE,))
    stores = [_store(name, [_row(pending_sells=[_sell()])]) for name in ("alice", "bob")]
    clock = Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: stores)
    unreadable.add("alice")
    first = clock.now
    writer.tick()
    assert _done(stores[1], CODE)                               # 其它账户照常
    _run_ticks(writer, clock, minutes / 60)
    saved = _journal()["account_rescan"]["alice"]
    assert saved["since"] == first and saved["attempts"] == 5 and saved["next_at"] > clock.now
    if clean_stop:
        writer.stop()
    writer = _writer(clock, [], stores=lambda: stores)
    assert _readiness(monkeypatch, writer, clock)["status"] == before      # 第一拍之前就看得见
    writer.tick()
    assert _journal()["account_rescan"]["alice"] == saved       # 还没到重试时刻:次数与时刻原样接着算
    clock.now += 120
    writer.tick()
    check = _readiness(monkeypatch, writer, clock)
    assert (check["status"], writer.stats()["settle_failed_since"]) == (after, first)
    unreadable.clear()
    _run_ticks(writer, clock, 1.1)
    assert _done(stores[0], CODE) and "account_rescan" not in _journal()
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok" and "settle_failed" not in writer.stats()


@pytest.mark.parametrize("next_fault", ["save", "raise", "nav", "event"])
def test_account_failure_hands_its_start_to_the_fund_retry(data_root, monkeypatch, unreadable, next_fault):
    """账户读得出来了、但结算仍出错:连续失败从账户第一次读不出算起；真正结完才清掉。"""
    _seed(prev=_act(**PREV) if next_fault == "event" else _act())
    day = "2026-10-08" if next_fault == "nav" else "2026-10-12"
    store, clock = _store("alice", [_row(pending_sells=[_sell(day)])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: (day, D("0.9990")))
    unreadable.add("alice")
    first = clock.now
    writer.tick()
    clock.now += 1200
    unreadable.clear()
    switch = {"on": False}
    save = UserStore.save_funds
    if next_fault in ("save", "event"):
        monkeypatch.setattr(UserStore, "save_funds", _fail)
    elif next_fault == "raise":
        switch, _ = _break(writer, lambda owner, code: True)
    else:
        writer._fetch_settle_nav = _fail
    if next_fault == "event":
        writer.stop()
        writer = _writer(clock, [], stores=lambda: [store])
        writer.handle(CODE, _act(), owners=["alice"])           # 重启后官净事件比第一拍先到
    writer.tick()
    (item,) = _open_items().values()
    assert item["since"] == first and "account_rescan" not in _journal()
    clock.now += 601
    writer.tick()
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    switch["on"] = False
    monkeypatch.setattr(UserStore, "save_funds", save)
    writer._fetch_settle_nav = lambda code, day: (day, D("0.9990"))
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_account_rescan_retries_from_memory_when_it_cannot_be_saved(data_root, unreadable):
    _seed_many((CODE,))
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    unreadable.add("alice")
    save, writer._journal._save = writer._journal._save, _fail
    first = clock.now
    writer.tick()
    assert writer.available() and writer.stats()["settle_failed_since"] == first and "account_rescan" not in _journal()
    writer._journal._save = save
    clock.now += 31
    writer.tick()                                               # 磁盘恢复后补写，起点不变
    assert _journal()["account_rescan"]["alice"]["since"] == first
    # 一个账户都列不出来(目录暂时不可见):不当成账户被删，恢复后照原起点重试
    writer._stores_fn = lambda: []
    clock.now += 3601
    writer.tick()
    assert _journal()["account_rescan"]["alice"]["since"] == first
    writer._stores_fn = lambda: [store]
    clock.now += 31
    writer.tick()
    assert writer.stats()["settle_failed_since"] == first
    # 别的账户还在、只有它没了:确实删掉了，登记随之撤销
    other = _store("bob", [_row()])
    writer._stores_fn = lambda: [other]
    clock.now += 3601
    writer.tick()
    assert "account_rescan" not in _journal() and "settle_failed" not in writer.stats()


def test_first_failure_is_saved_before_other_accounts_settle(data_root, unreadable):
    """别的账户取价要好几分钟，其间进程退出也不能丢掉这个账户第一次失败的时刻。"""
    _seed_many((CODE,))
    stores, clock = [_store(name, [_row(pending_sells=[_sell()])]) for name in ("alice", "bob")], Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: stores)
    unreadable.add("alice")
    first = clock.now

    def crash(*_args, **_kwargs):
        raise _Crash

    writer._engine.settle_codes = crash
    with pytest.raises(_Crash):
        writer.tick()
    assert _journal()["account_rescan"]["alice"]["since"] == first


# ── 真实故障与正常等待分开 ──────────────────────────────────────────────────
def test_failing_nav_requests_are_reported_and_waiting_for_disclosure_is_not(data_root, monkeypatch):
    _seed(prev=_act())
    orders = [_sell("2026-10-08"), _sell("2026-09-30")]
    store, clock = _store("alice", [_row(pending_sells=orders)]), Clock("2026-10-13 10:00")
    asked, broken = [], {"on": True}

    def fetch(code, day):
        asked.append(day)
        if broken["on"] and day == "2026-10-08":
            raise OSError("虚构网络错误")
        return None                                             # 另一天只是还没披露

    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=fetch)
    first = clock.now
    _run_ticks(writer, clock, 0.05)
    first = min(item["since"] for item in _open_items().values() if "since" in item)
    _run_ticks(writer, clock, 40 / 60)
    items = {item["trade_day"]: item for item in _open_items().values()}
    assert (items["20261008"]["reason"], items["20261008"]["since"]) == ("nav_fetch_failed", first)
    assert items["20260930"]["reason"] == "nav_missing" and "since" not in items["20260930"]
    assert asked.count("2026-10-08") >= 3
    check = _readiness(monkeypatch, writer, clock)
    assert (check["status"], check["cause"], check["settle_failed"]) == ("warning", "settle_retry_backlog", 1)
    # 重启接着算;请求恢复但净值还没披露:解除告警，继续正常等待
    writer.stop()
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=fetch)
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    broken["on"] = False
    _run_ticks(writer, clock, 1.1)
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
    assert {item["reason"] for item in _open_items().values()} == {"nav_missing"}
    assert store.load_funds_table().rows[0].get("history", []) == []


def test_rate_limited_nav_request_is_neither_a_failure_nor_a_recovery(data_root):
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 10:00")
    allowed = {"on": False}

    def fetch(code, day, *, on_request):
        if not on_request():
            return None
        raise OSError("虚构网络错误")

    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=fetch, before_request=lambda: allowed["on"])
    _run_ticks(writer, clock, 0.7)
    (item,) = _open_items().values()
    assert item["reason"] == "nav_missing" and "since" not in item and "settle_failed" not in writer.stats()
    allowed["on"] = True
    _run_ticks(writer, clock, 1.1)
    first = writer.stats()["settle_failed_since"]
    allowed["on"] = False
    _run_ticks(writer, clock, 1.1)                              # 没问成不算恢复，失败时长不清零
    assert writer.stats()["settle_failed_since"] == first


@pytest.mark.parametrize("fault", ["io", "corrupt", "not_object", "entry"])
def test_unreadable_ledger_is_reported_but_unconfirmed_facts_only_wait(data_root, monkeypatch, fault):
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    path, good = data_root / "nav_confirm_log.json", (data_root / "nav_confirm_log.json").read_bytes()
    with monkeypatch.context() as patch:
        if fault == "io":
            real = ncl.load_json_file
            patch.setattr(ncl, "load_json_file",
                          lambda file, default: _fail() if Path(file) == path else real(file, default))
            ncl._LOG_MEMO.clear()
        else:
            path.write_text({"corrupt": '{"funds":', "not_object": "[]", "entry": json.dumps({"funds": {CODE: [1]}})}[fault])
        _run_ticks(writer, clock, 40 / 60)
        (item,) = _open_items().values()
        assert item["reason"] == "ledger_unreadable" and item["since"] <= clock.now - 1800
        assert _readiness(monkeypatch, writer, clock)["status"] == "warning" and not _done(store, CODE)
    if fault == "io":
        # 账本恢复可读、但这份官净确实还没入账:解除告警，订单继续等，不放宽核对
        log = json.loads(good)
        log["funds"][CODE]["last_seen_date"] = "2026-10-09"
        path.write_text(json.dumps(log))
        _run_ticks(writer, clock, 1.1)
        (item,) = _open_items().values()
        assert item["reason"] == "facts_unconfirmed" and "since" not in item and not _done(store, CODE)
        assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
    path.write_bytes(good)
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_unsaved_settlement_is_not_cleared_by_a_later_normal_wait(data_root, monkeypatch):
    """存不进去之后又变成等官净核对:保存有没有恢复还不知道，失败时长照旧。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    first = clock.now
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
    monkeypatch.setattr(writer, "_facts_confirmed", lambda *args: False)
    clock.now += 61
    writer.tick()
    (item,) = _open_items().values()
    assert (item["reason"], item["faults"], item["since"]) == ("facts_unconfirmed", {"save_failed": first}, first)


@pytest.mark.parametrize("restart", [False, True])
def test_later_faults_never_hide_an_unproven_one(data_root, monkeypatch, restart):
    """资金表一直存不进去，其间账本、资金表读取、取价又各出过一次错并恢复:保存从没成功过，告警就不能解除、也不重新计时。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 10:00")
    nav = {"fetch": lambda code, day: (day, D("0.9990"))}

    def start():
        return _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: nav["fetch"](code, day))

    writer, first = start(), clock.now
    path = data_root / "nav_confirm_log.json"
    good = path.read_bytes()
    save = UserStore.save_funds
    monkeypatch.setattr(UserStore, "save_funds", _fail)

    def later(minutes, reason):
        nonlocal writer
        if restart:
            writer.stop()
            writer = start()
        _run_ticks(writer, clock, minutes / 60)
        (item,) = _open_items().values()
        assert (item["reason"], item["since"], item["faults"]["save_failed"]) == (reason, first, first)
        assert writer.stats()["settle_failed_since"] == first and "settle_recovered" not in writer.stats()
        return _readiness(monkeypatch, writer, clock)["status"]

    writer.tick()
    assert later(20, "save_failed") == "ok"
    assert later(35, "save_failed") == "warning"
    path.write_text('{"funds":')                               # 账本读不出
    assert later(65, "ledger_unreadable") == "warning"
    log = json.loads(good)
    log["funds"][CODE]["last_seen_date"] = "2026-10-09"
    path.write_text(json.dumps(log))                            # 账本读得出来，只是官净还没入账
    assert later(65, "facts_unconfirmed") == "warning"
    path.write_bytes(good)
    nav["fetch"] = _fail                                        # 取价请求失败
    assert later(65, "nav_fetch_failed") == "warning"
    nav["fetch"] = lambda code, day: None                       # 请求恢复、这一次却没有价:没走到保存那一步
    assert later(65, "nav_missing") == "warning"
    nav["fetch"] = lambda code, day: (day, D("0.9990"))
    assert later(65, "save_failed") == "warning"
    monkeypatch.setattr(UserStore, "save_funds", save)
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("fault", ["save", "raise"])
def test_unproven_fault_ends_for_orders_that_never_had_a_price(data_root, monkeypatch, fault):
    """同一只基金两笔:有价的那笔成交或保存出错。恢复后有价的结掉、没价的正常等，不留告警；有价的那笔撤单也算了结。"""
    _seed(prev=_act())
    orders = [_sell("2026-10-08"), _sell("2026-09-30", "5")]
    for cancel in (False, True):
        store, clock = _store("alice", [_row(pending_sells=orders)]), Clock("2026-10-13 10:00")
        writer = _writer(clock, [], stores=lambda: [store],
                         fetch_settle_nav=lambda code, day: (day, D("0.9990")) if day == "2026-10-08" else None)
        with monkeypatch.context() as patch:
            switch = {}
            if fault == "save":
                patch.setattr(UserStore, "save_funds", _fail)
            else:
                switch, _ = _break(writer, lambda owner, code: True)
            _run_ticks(writer, clock, 40 / 60)
            assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
            switch["on"] = False
        if cancel:
            with store.lock:
                row = store.load_funds_table().rows[0]
                row["pending_sells"] = [row["pending_sells"][1]]
                store.save_funds([row])
        _run_ticks(writer, clock, 1.1)
        (item,) = _open_items().values()
        assert (item["trade_day"], item["reason"]) == ("20260930", "nav_missing") and "faults" not in item
        assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
        writer.stop()
        owj.journal_path().unlink()


def test_order_that_fails_with_its_price_in_hand_is_reported(data_root, monkeypatch):
    """价已取到、这一笔自己成交时出错(引擎只加重试次数，不抛出来):算故障，不当成在等净值;另一笔照常成交。"""
    _seed(prev=_act())
    bad = {**_sell(), "old_cost": "读不懂"}
    store, clock = _store("alice", [_row(pending_sells=[bad, _sell(amount="5")])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    first = clock.now
    writer.tick()
    (item,) = _open_items().values()
    assert (item["reason"], item["faults"]) == ("order_error", {"order_error": first})
    assert [row["shares"] for row in store.load_funds_table().rows[0]["history"]] == [D("5")]
    writer.stop()
    writer = _writer(clock, [], stores=lambda: [store])
    _run_ticks(writer, clock, 40 / 60)
    check = _readiness(monkeypatch, writer, clock)
    assert (check["status"], check["cause"], writer.stats()["settle_failed_since"]) == ("warning", "settle_retry_backlog", first)
    with store.lock:
        row = store.load_funds_table().rows[0]
        row["pending_sells"][0]["old_cost"] = "1.0000"
        store.save_funds([row])
    _run_ticks(writer, clock, 1.1)
    assert len(store.load_funds_table().rows[0]["history"]) == 2 and not _open_items()
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("restart", [False, True])
def test_failure_that_could_not_be_registered_is_kept_until_proven(data_root, monkeypatch, restart):
    """结算抛异常时待办也写不进去:失败记在账户补扫项里，能登记时交给那只基金;只是转入等官净不算恢复，也不摊给别的基金。"""
    _seed_many(CODES[:2])
    store, clock = _store("alice", _pending_rows(CODES[:2])), Clock("2026-10-13 10:00")
    writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
    with monkeypatch.context() as patch:
        def raises(target, codes, *args, **kwargs):
            patch.setattr(writer._journal, "_save", _fail)
            raise ValueError("虚构坏数据")
        patch.setattr(writer._engine, "settle_codes", raises)
        writer.tick()
        (record,) = writer._rescan_owners["alice"]["codes"][CODES[0]].values()
        assert not _open_items() and record["faults"] == {"settle_error": first}
    with monkeypatch.context() as patch:
        patch.setattr(ow.OfficialWriter, "_facts_confirmed", lambda *args: False)
        clock.now += 31
        writer.tick()                                           # 待办恢复可写:还没到重试时刻，先把账户补扫项存下
        assert set(_journal()["account_rescan"]["alice"]["codes"]) == set(CODES[:2])
        if restart:
            writer.stop()
            writer = _writer(clock, [], stores=lambda: [store])
        _run_ticks(writer, clock, 40 / 60)
        items = {item["code"]: item for item in _open_items().values()}
        assert "account_rescan" not in _journal()
        assert (items[CODES[0]]["reason"], items[CODES[0]]["since"]) == ("facts_unconfirmed", first)
        assert "since" not in items[CODES[1]]                   # 第二只当时只是没登记下，准备步骤已走通
        assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _run_ticks(writer, clock, 1.1)
    assert all(_done(store, code) for code in CODES[:2]) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_correction_inherits_the_failure_clock_of_the_unfinished_event(data_root, monkeypatch):
    """官净一直入不了账，其间又来一次更正:失败时长接着算，不因换了事件就从头计时。"""
    _seed(prev=_act(**PREV))
    clock = Clock("2026-10-13 10:00")
    writer = _writer(clock, [])
    with monkeypatch.context() as patch:
        patch.setattr(ncl, "observe_codes", _fail)
        first = clock.now
        writer.handle(CODE, _act())
        clock.now += 1500
        writer.handle(CODE, _act(nav="1.1100", rate=0.6))
        _run_ticks(writer, clock, 6 / 60)
        check = _readiness(monkeypatch, writer, clock)
        assert (check["status"], check["cause"], writer.stats()["tasks_failed_since"]) == ("warning", "write_task_backlog", first)
    _run_ticks(writer, clock, 0.1)
    assert _ledger_nav(data_root) == D("1.11") and _readiness(monkeypatch, writer, clock)["status"] == "ok"
    writer.handle(CODE, _act(nav="1.1200", rate=0.7))
    assert "failed_since" not in owj.head_task(_journal(), CODE)


def _edit_orders(store, change):
    """改这个账户第一只基金的待结算卖出。"""
    with store.lock:
        (row, *rest) = store.load_funds_table().rows
        row["pending_sells"] = change(list(row.get("pending_sells", [])))
        store.save_funds([row, *rest])


def test_unsaved_manual_review_is_not_cleared_by_a_throttled_round(data_root, monkeypatch):
    """互认成交日确认没有净值、该转人工，资金表却一直存不进去:其间一轮取价被限速，没走到保存，不算恢复。"""
    code, key, throttled = "968998", "9999999998", {"on": False}
    from core import hk_mutual, mutual_trades
    monkeypatch.setattr(hk_mutual, "local_profile", lambda _: {"currency": "CNY", "hk_code": key})
    _save_cache({code: {"actual": {"date": "2026-10-12", "nav": D("1.10"), "nav_only": True}, "actual_ts": time.time()}})
    store = _store("alice", [_row(code, pending_sells=[dict(_sell("2026-10-09"), mutual_hk=key)])])
    clock = Clock("2026-10-13 10:00")

    def fetch(code, day, on_request=None, **_kw):
        return mutual_trades.MissingNav(day, "2026-09-01", "2026-10-12", D("1.10")) if on_request() else None

    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=fetch, before_request=lambda: not throttled["on"])
    first = clock.now
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        _run_ticks(writer, clock, 25 / 60)
        first = writer.stats()["settle_failed_since"]
        throttled["on"] = True
        _run_ticks(writer, clock, 65 / 60)
        assert writer.stats()["settle_failed_since"] == first
        assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    throttled["on"] = False
    _run_ticks(writer, clock, 1.1)
    assert len(store.load_funds_table().rows[0]["failed_pending"]) == 1
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_untried_twin_keeps_its_own_fault(data_root, monkeypatch):
    """同日同额两笔，坏的那笔还没到重试时刻，另一笔成交离队:坏的那笔这次没试过，故障起点不变。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[{**_sell(), "old_cost": "读不懂"}])]), Clock("2026-10-13 10:00")
    writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
    _run_ticks(writer, clock, 40 / 60)
    first = writer.stats()["settle_failed_since"]
    _edit_orders(store, lambda rows: [*rows, _sell()])
    with monkeypatch.context() as patch:
        patch.setattr(writer, "_facts_confirmed", lambda *args: False)
        clock.now += 31
        writer.tick()                                           # 第二笔先正常等一轮，登记在案
    clock.now += 61
    writer.tick()
    row = store.load_funds_table().rows[0]
    assert len(row["history"]) == len(row["pending_sells"]) == 1
    (item,) = _open_items().values()
    assert item["faults"] == {"order_error": first} and _readiness(monkeypatch, writer, clock)["status"] == "warning"


@pytest.mark.parametrize("minutes", [25, 45])
def test_event_failure_survives_an_unwritable_journal(data_root, monkeypatch, minutes):
    """新官净到了、结算一直抛异常，同时待办写不进:待办恢复后仍从第一次失败算起，结算侧与入账侧都一样。"""
    for side in ("settle", "ledger"):
        _seed(prev=_act(**PREV))
        store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
        writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
        save = writer._journal._save

        def broken(*_args, **_kwargs):
            writer._journal._save = _fail
            raise ValueError("虚构坏数据")

        with monkeypatch.context() as patch:
            if side == "settle":
                patch.setattr(writer._engine, "settle_codes", broken)
            else:
                patch.setattr(ncl, "observe_codes", broken)
            assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "pending"
            _run_ticks(writer, clock, minutes / 60)
            writer._journal._save = save
            if side == "settle":
                patch.setattr(writer._engine, "settle_codes", _fail)
            else:
                patch.setattr(ncl, "observe_codes", _fail)
            _run_ticks(writer, clock, 3 / 60)
            assert writer.stats()[f"{'settle' if side == 'settle' else 'tasks'}_failed_since"] == first
            _run_ticks(writer, clock, 5 / 60)
            assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
        _run_ticks(writer, clock, 1.1)
        assert _done(store, CODE) and _readiness(monkeypatch, writer, clock)["status"] == "ok"
        writer.stop()
        owj.journal_path().unlink()
        ncl._LOG_FILE.unlink()
        ncl._reset_mem_cache()


def test_new_fault_is_noted_even_before_the_rescan_is_due(data_root, monkeypatch):
    """这只基金只登记过准备阶段的故障、还没到重试时刻，新录入的单引发结算抛异常:当场记下，之后转入等官净不算恢复。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    with monkeypatch.context() as patch:
        patch.setattr(config, "load_cache_view", _fail)
        _run_ticks(writer, clock, 20 / 60)
    assert [item["reason"] for item in _open_items().values()] == ["prepare_error"]
    _edit_orders(store, lambda rows: [*rows, _sell(amount="5")])
    with monkeypatch.context() as patch:
        patch.setattr(writer._engine, "settle_codes", _fail)
        clock.now += 31
        writer.tick()
        raised = clock.now
        patch.setattr(writer, "_facts_confirmed", lambda *args: False)
        _run_ticks(writer, clock, 35 / 60)
        assert {item["reason"] for item in _open_items().values()} == {"facts_unconfirmed"}
        assert writer.stats()["settle_failed_since"] == raised
        assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _run_ticks(writer, clock, 1.1)
    assert not _open_items() and _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_unregistered_failure_is_only_dropped_once_handed_over(data_root, monkeypatch):
    """没登记下来的失败要交出去时资金表又读失败一次、已有的登记项都没到期:交给出错的那一笔，不能就此丢掉、也不摊给别的单。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-09-30")])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: None)
    _run_ticks(writer, clock, 3)                                # 第一笔正常等净值，已退到每小时一次
    _edit_orders(store, lambda rows: [*rows, _sell(amount="5")])
    save = writer._journal._save
    with monkeypatch.context() as patch:
        def broken(*_args, **_kwargs):
            writer._journal._save = _fail
            raise ValueError("虚构坏数据")
        patch.setattr(writer._engine, "settle_codes", broken)
        clock.now += 31
        writer.tick()
        first = clock.now
    writer._journal._save = save
    load, calls = UserStore.load_funds_table, []

    def flaky(self):
        calls.append(1)
        if len(calls) == 2:                                     # 扫描读得出，紧接着逐只结算再读时失败
            raise OSError("虚构读失败")
        return load(self)

    clock.now += 61
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "load_funds_table", flaky)
        writer.tick()
    faults = {item["order"].split("|")[2]: item.get("faults", {}) for item in _open_items().values()}
    assert faults["5"]["settle_error"] == first and faults["10"] == {} and "account_rescan" not in _journal()
    _run_ticks(writer, clock, 5 / 60)
    assert len(store.load_funds_table().rows[0]["history"]) == 1
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok" and "settle_failed" not in writer.stats()


@pytest.mark.parametrize("restart", [False, True])
def test_handed_over_failure_goes_back_to_the_ladder(data_root, monkeypatch, restart):
    """失败先没登记下来、后来交给了登记项:账户补扫项随即撤掉。那只基金继续出错也按梯度退到每小时一次，不带着整个账户每拍重扫。"""
    _seed_many()
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 06:00")
    writer = _writer(clock, [], stores=lambda: [store])
    save, tried = writer._journal._save, []

    def broken(target, codes, *_args, **_kwargs):
        tried.append(clock.now)
        if len(tried) == 1:
            writer._journal._save = _fail
        raise ValueError("虚构坏数据")

    monkeypatch.setattr(writer._engine, "settle_codes", broken)
    first = clock.now
    writer.tick()
    assert writer._rescan_owners["alice"]["codes"]
    writer._journal._save = save
    _run_ticks(writer, clock, 0.1)
    assert "account_rescan" not in _journal() and not writer._rescan_owners
    if restart:
        writer.stop()
        writer = _writer(clock, [], stores=lambda: [store])
        monkeypatch.setattr(writer._engine, "settle_codes", broken)
    _run_ticks(writer, clock, 3)
    before = len(tried)
    _run_ticks(writer, clock, 2)
    assert len(tried) - before == 2 * len(CODES)                # 每只每小时一次
    assert (writer.stats()["settle_failed"], writer.stats()["settle_failed_since"]) == (len(CODES), first)


def test_unregistered_failure_reaches_an_order_that_is_not_due(data_root, monkeypatch):
    """每小时等一次的单，新官净到时存不进资金表、待办也写不进;待办恢复后先轮到账户补扫、这笔还没到期:故障起点仍要留住。"""
    _seed(prev=_act(**PREV))
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-09-30")])]), Clock("2026-10-13 06:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: None)
    _run_ticks(writer, clock, 3)
    writer._fetch_settle_nav = lambda code, day: (day, D("0.9990"))
    save, first = writer._journal._save, clock.now
    with monkeypatch.context() as patch:
        def unsaved(self, _rows):
            writer._journal._save = _fail
            raise OSError("虚构:存不进去")
        patch.setattr(UserStore, "save_funds", unsaved)
        assert writer.handle(CODE, _act(), owners=["alice"])["status"] == "pending"
        _run_ticks(writer, clock, 40 / 60)
        writer._journal._save = save
        patch.setattr(UserStore, "save_funds", _fail)
        writer._last_resume = clock.now                         # 这一拍不续做事件，只做账户补扫
        writer.sweep_settlements(reason="funds_changed", only_owners={"alice"})
        (item,) = _open_items().values()
        assert item["faults"]["save_failed"] == first and "account_rescan" not in _journal()
        clock.now += 31
        writer.tick()
        assert writer.stats()["settle_failed_since"] == first
        assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("damage", [{"history": "虚构"}, {"failed_pending": 7}, {"cost_review": {}}])
def test_row_the_engine_skips_is_a_fault_not_a_wait(data_root, monkeypatch, damage):
    """这一行别的字段坏了，引擎整行跳过:价一直在手也成交不了，不能当成在等净值，更不能算先前的保存故障已恢复。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
    writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        _run_ticks(writer, clock, 0.6)
    first = writer.stats()["settle_failed_since"]
    good = store.load_funds_table().rows[0]
    with store.lock:
        store.save_funds([{**good, **damage}])
    _run_ticks(writer, clock, 2)
    (item,) = _open_items().values()
    assert item["reason"] == "order_error" and item["faults"]["save_failed"] == first and "order_error" in item["faults"]
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning" and store.load_funds_table().rows[0]["pending_sells"]
    with store.lock:
        store.save_funds([good])
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_new_order_is_retried_soon_after_one_unreadable_table(data_root, monkeypatch):
    """已有一笔退到每小时等一次，新录入的单赶上资金表读失败一次:一两分钟内重试成交，不跟着旧单等一小时。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-09-30")])]), Clock("2026-10-13 06:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: None)
    _run_ticks(writer, clock, 3)
    _edit_orders(store, lambda rows: [*rows, _sell(amount="5")])
    load, calls = UserStore.load_funds_table, []

    def flaky(self):
        calls.append(1)
        if len(calls) == 2:
            raise OSError("虚构读失败")
        return load(self)

    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "load_funds_table", flaky)
        clock.now += 31
        writer.tick()
    _run_ticks(writer, clock, 2 / 60)
    assert len(store.load_funds_table().rows[0]["history"]) == 1
    (item,) = _open_items().values()
    assert item["reason"] == "nav_missing" and "faults" not in item


@pytest.mark.parametrize("other", ["ledger", "save", "journal"])
def test_faults_of_the_same_round_are_all_kept(data_root, monkeypatch, other):
    """取价请求一直失败，同时账本读不出、资金表或待办写不进:后者恢复后又遇限速，取价的故障起点仍在。"""
    _seed(prev=_act())
    store = _store("alice", [_row(pending_sells=[_sell("2026-10-08"), _sell("2026-10-09", "5")])])
    clock, allowed = Clock("2026-10-13 10:00"), {"on": True}

    def fetch(code, day, *, on_request):
        if on_request():
            raise OSError("虚构网络错误")

    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=fetch, before_request=lambda: allowed["on"])
    path, save = data_root / "nav_confirm_log.json", writer._journal._save
    good, first = path.read_bytes(), clock.now
    with monkeypatch.context() as patch:
        if other == "ledger":
            path.write_text('{"funds":')
        elif other == "save":
            patch.setattr(UserStore, "save_funds", _fail)
        else:
            writer._journal._save = _fail
        writer.tick()
        clock.now += 31
    path.write_bytes(good)
    writer._journal._save = save
    allowed["on"] = False
    _run_ticks(writer, clock, 40 / 60)
    item = next(item for item in _open_items().values() if item["trade_day"] == "20261008")
    assert item["reason"] == "nav_missing" and item["faults"] == {"nav_fetch_failed": first}
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"


def test_reverted_correction_keeps_the_booking_failure_clock(data_root, monkeypatch):
    """一直入不了账，其间来了更正又被上游改回:补核的还是那笔没入成的账，失败时长不从头算。"""
    _seed(prev=_act(**PREV))
    clock = Clock("2026-10-13 10:00")
    writer, first = _writer(clock, []), clock.now
    with monkeypatch.context() as patch:
        patch.setattr(ncl, "observe_codes", _fail)
        writer.handle(CODE, _act())
        _run_ticks(writer, clock, 25 / 60)
        with monkeypatch.context() as inner:
            inner.setattr(writer, "_step_actual", _fail)
            writer.handle(CODE, _act(nav="1.1200", rate=0.7))
        writer.handle(CODE, _act())
        _run_ticks(writer, clock, 6 / 60)
        assert writer.stats()["tasks_failed_since"] == first and _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _run_ticks(writer, clock, 0.1)
    assert _ledger_nav(data_root) == D("1.1") and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("fault", ["ledger", "fetch", "raise"])
def test_one_blip_during_hourly_waiting_recovers_within_minutes(data_root, monkeypatch, fault):
    """正常等净值已退到每小时一次，某次重试恰好出一次错:从一分钟起重试，几分钟内恢复，不告警;之后照旧慢慢等。"""
    _seed(prev=_act())
    store, clock, nav = _store("alice", [_row(pending_sells=[_sell("2026-09-30")])]), Clock("2026-10-13 06:00"), {}
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: nav.get("fetch", lambda: None)())
    _run_ticks(writer, clock, 3)
    (item,) = _open_items().values()
    assert item["ladder_attempts"] > 5 and "faults" not in item
    clock.now = item["next_at"]
    path = data_root / "nav_confirm_log.json"
    good = path.read_bytes()
    with monkeypatch.context() as patch:
        if fault == "ledger":
            path.write_text('{"funds":')
        elif fault == "fetch":
            nav["fetch"] = _fail
        else:
            patch.setattr(writer._engine, "settle_codes", _fail)
        writer.tick()
        (item,) = _open_items().values()
        assert item["faults"] and item["next_at"] == clock.now + 60
    path.write_bytes(good)
    nav.clear()
    _run_ticks(writer, clock, 2 / 60)
    (item,) = _open_items().values()
    assert item["reason"] == "nav_missing" and "faults" not in item
    for _ in range(4):
        _run_ticks(writer, clock, 15 / 60)
        assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_one_damaged_ledger_entry_never_blocks_other_funds_from_booking(data_root, monkeypatch):
    """一只的账本项坏了:别的基金来了新官净照常入账、结算，坏的那项原样留着、它自己报故障。"""
    _seed_many(CODES[:2], act=_act(**PREV))
    path = data_root / "nav_confirm_log.json"
    log = json.loads(path.read_bytes())
    log["funds"][CODES[1]]["events"] = damaged = {"虚构": "损坏"}
    path.write_text(json.dumps(log))
    store, clock = _store("alice", _pending_rows(CODES[:2])), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    assert writer.handle(CODES[0], _act(), owners=["alice"])["status"] == "written"
    assert writer.handle(CODES[1], _act(), owners=["alice"])["status"] == "pending"
    assert [_done(store, code) for code in CODES[:2]] == [True, False]
    assert _ledger(data_root, CODES[1])["events"] == damaged and _ledger_nav(data_root, CODES[0]) == D("1.1")
    _run_ticks(writer, clock, 40 / 60)
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning" and not _done(store, CODES[1])


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("damage,reason", [
    ({"events": {}}, "ledger_unreadable"), ({"events": None}, "ledger_unreadable"), ([], "ledger_unreadable"),
    (None, "ledger_unreadable"), ("", "ledger_unreadable"),
    ("absent", "facts_unconfirmed"), ("empty", "facts_unconfirmed"),      # 没有这只、合法空记录:只是还没入账
])
def test_damaged_ledger_entry_never_settles_and_is_reported(data_root, monkeypatch, damage, reason, warm):
    _seed_many()
    path = data_root / "nav_confirm_log.json"
    good = path.read_bytes()
    log = json.loads(good)
    entry = log["funds"].pop(CODES[1])
    if damage != "absent":
        log["funds"][CODES[1]] = ({} if damage == "empty" else {**entry, **damage} if isinstance(damage, dict) else damage)
    path.write_text(json.dumps(log))
    if warm:
        ncl.load_log_view(CODES)                                # 页面先读过一次:严格读取命中的是内存缓存
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    _run_ticks(writer, clock, 40 / 60)
    assert [_done(store, code) for code in CODES] == [True, False, True]
    (item,) = _open_items().values()
    assert (item["code"], item["reason"]) == (CODES[1], reason)
    broken = reason == "ledger_unreadable"
    assert _readiness(monkeypatch, writer, clock)["status"] == ("warning" if broken else "ok")
    path.write_bytes(good)
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODES[1]) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("fault", ["save", "raise"])
def test_throttled_round_does_not_clear_an_unproven_fault(data_root, monkeypatch, fault):
    """一直存不进去或结算抛异常，其间有一轮取价被限速挡下:这一笔没走到成交与保存，不能当成恢复。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 10:00")
    allowed = {"on": True}

    def fetch(code, day, *, on_request):
        return (day, D("0.9990")) if on_request() else None

    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=fetch, before_request=lambda: allowed["on"])
    if fault == "save":
        monkeypatch.setattr(UserStore, "save_funds", _fail)
    else:
        _break(writer, lambda owner, code: True)
    _run_ticks(writer, clock, 40 / 60)
    first = writer.stats()["settle_failed_since"]
    allowed["on"] = False
    _run_ticks(writer, clock, 1.1)
    stats = writer.stats()
    assert stats["settle_failed_since"] == first and "settle_recovered" not in stats
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"


@pytest.mark.parametrize("fault", ["shard", "journal"])
def test_one_transient_error_before_settlement_never_lingers(data_root, monkeypatch, fault):
    """取分片或写登记时出过一次错，之后一切正常、只是在等官净:解除，不一直告警，也不传给别的基金。"""
    _seed_many((CODES[0],))
    rows = [_row(CODES[0], pending_sells=[_sell()]), _row(CODES[1], pending_sells=[_sell()])]     # 第二只还没有官净
    store, clock = _store("alice", rows), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    with monkeypatch.context() as patch:
        if fault == "shard":
            patch.setattr(config, "load_cache_view", _fail)
        else:
            patch.setattr(writer._journal, "_save", _fail)
        writer.tick()
        assert writer.stats()["settle_failed"] >= 1
    _run_ticks(writer, clock, 2.2)
    assert _done(store, CODES[0])
    (item,) = _open_items().values()
    assert (item["code"], item["reason"]) == (CODES[1], "facts_unconfirmed") and "since" not in item
    assert "account_rescan" not in _journal() and _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_new_official_event_does_not_hide_a_broken_ledger(data_root, monkeypatch):
    """账本一直读不出，其间又来了新官净:新事件也记不了账，原来的失败时长照旧。"""
    _seed(prev=_act(**PREV))
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-09")])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    path = data_root / "nav_confirm_log.json"
    good = path.read_bytes()
    path.write_text('{"funds":')
    _run_ticks(writer, clock, 40 / 60)
    first = writer.stats()["settle_failed_since"]
    writer.handle(CODE, _act(), owners=["alice"])
    _run_ticks(writer, clock, 0.5)
    assert writer.stats()["settle_failed_since"] == first
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    path.write_bytes(good)
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_editing_an_order_keeps_the_running_fault_clock(data_root, monkeypatch):
    """取价一直失败时改了订单数量:同一个成交日的故障接着算；另一个成交日新出的故障从自己第一次算起。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_fail)
    first = clock.now
    _run_ticks(writer, clock, 40 / 60)
    first = writer.stats()["settle_failed_since"]
    with store.lock:
        row = store.load_funds_table().rows[0]
        row["pending_sells"] = [_sell("2026-10-08", "11"), _sell("2026-09-30", "5")]
        store.save_funds([row])
    clock.now += 31
    writer.tick()
    since = {item["trade_day"]: item["since"] for item in _open_items().values()}
    assert since == {"20261008": first, "20260930": clock.now}


@pytest.mark.parametrize("fault", ["lock", "stores"])
def test_round_that_cannot_run_is_reported_without_halting(data_root, monkeypatch, fault):
    """待办锁拿不到、账户列表读不出:不停写，但到期结算全停在这里，半小时后要告警，恢复后自动结完。"""
    _seed_many()
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 10:00")
    broken = {"on": True}

    def stores():
        if broken["on"] and fault == "stores":
            raise OSError("账户目录暂时读不出")
        return [store]

    writer = _writer(clock, [], stores=stores)
    real = writer._journal.lock

    def lock():
        if broken["on"] and fault == "lock":
            raise RuntimeError("JSON 跨进程锁获取失败")
        return real()

    monkeypatch.setattr(writer._journal, "lock", lock)
    before = store.funds_file.read_bytes()
    _run_ticks(writer, clock, 29 / 60)
    assert writer.available() and _readiness(monkeypatch, writer, clock)["status"] == "ok"
    if fault == "lock":
        assert writer.handle(CODES[0], _act(day="2026-10-13", base_day="2026-10-12"))["status"] == "unavailable"
    _run_ticks(writer, clock, 3 / 60)
    check = _readiness(monkeypatch, writer, clock)
    assert (check["status"], check["cause"], check["takeover"]) == ("warning", "settle_schedule_stuck", "active")
    assert store.funds_file.read_bytes() == before
    broken["on"] = False
    clock.now += 31
    writer.tick()
    assert all(_done(store, code) for code in CODES) and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("where", ["journal", "funds"])
def test_round_blocked_on_a_lock_is_reported_from_outside(data_root, monkeypatch, where):
    """定时工作一直等不到锁:线程没机会自己报告，探活按上次做完的时刻判断;不另起一轮，放开后只结算一次。"""
    _seed_many()
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    held, release, saves = threading.Event(), threading.Event(), []
    save = UserStore.save_funds
    monkeypatch.setattr(UserStore, "save_funds", lambda self, rows: (saves.append(1), save(self, rows))[1])

    def hold():
        with writer._journal.lock() if where == "journal" else store.lock:
            held.set()
            release.wait(20)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    round_ = threading.Thread(target=writer.tick)
    round_.start()
    try:
        round_.join(0.2)
        assert round_.is_alive()
        assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
        clock.now += 1860
        started = time.monotonic()
        writer.tick()                                           # 又到一拍:上一轮还没完，不并发再起一轮
        check = _readiness(monkeypatch, writer, clock)
        assert time.monotonic() - started < 1 and round_.is_alive() and not saves
        assert (check["status"], check["cause"], check["takeover"]) == ("warning", "settle_schedule_stuck", "active")
    finally:
        release.set()
        round_.join(20)
        holder.join(20)
    assert not round_.is_alive() and _readiness(monkeypatch, writer, clock)["status"] == "ok"
    _run_ticks(writer, clock, 0.1)
    assert all(_done(store, code) for code in CODES) and len(saves) == len(CODES)


def test_lock_failure_mid_round_ends_that_round(data_root, monkeypatch):
    _seed_many()
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    real, calls = writer._journal.lock, []

    def lock():
        calls.append(1)
        if len(calls) == 8:
            raise RuntimeError("JSON 跨进程锁获取失败")
        return real()

    monkeypatch.setattr(writer._journal, "lock", lock)
    writer.tick()
    settled = [_done(store, code) for code in CODES]
    assert settled != [True, True, True] and len(calls) == 8 and writer.available() and writer._sweep_day is None
    clock.now += 61
    writer.tick()
    assert all(_done(store, code) for code in CODES)


@pytest.mark.parametrize("stage", ["registered_order", "registered_event", "new_event"])
def test_journal_that_cannot_be_written_is_reported(data_root, monkeypatch, stage):
    """待办一直写不进去(磁盘满):登记过的订单、登记过的事件、刚到的新官净都推进不了，半小时后要告警;恢复后各自做完。"""
    _seed(prev=_act() if stage == "registered_order" else _act(**PREV))
    day = "2026-10-08" if stage == "registered_order" else "2026-10-12"
    nav = {"ready": False}
    store, clock = _store("alice", [_row(pending_sells=[_sell(day)])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store],
                     fetch_settle_nav=lambda code, day: (day, D("0.9990")) if nav["ready"] else None)
    writer.tick()
    if stage == "registered_event":
        with monkeypatch.context() as patch:
            patch.setattr(ncl, "observe_codes", _fail)
            writer.handle(CODE, _act(), owners=["alice"])
    save, writer._journal._save = writer._journal._save, _fail
    nav["ready"] = True
    before = _facts([store])

    def arrive():
        if stage == "new_event":
            try:
                writer.handle(CODE, _act(), owners=["alice"])
            except OSError:
                pass                                            # 官净流会短间隔重抓重试

    arrive()
    _run_ticks(writer, clock, 0.4)
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
    arrive()
    _run_ticks(writer, clock, 0.2)
    check = _readiness(monkeypatch, writer, clock)
    assert (check["status"], check["cause"], check["takeover"]) == ("warning", "journal_write_failing", "active")
    # 资金表始终没有写过:回执登记不下就不动钱。(官净与账本在回执之前已落盘的，由续做核实后补回执)
    assert _facts([store])[0] == before[0]
    writer._journal._save = save
    arrive()
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and _readiness(monkeypatch, writer, clock)["status"] == "ok"
    assert not {"journal_save_failed", "settle_failed", "tasks_failed", "open_tasks"} & set(writer.stats())


def test_order_falling_due_during_a_slow_fetch_is_left_untouched(data_root, monkeypatch):
    """给另一笔取价的几十秒里才到期的订单:既没问价也没结算，不能清掉它的故障时刻、推后重试，更不能算恢复。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 10:00")
    asked, slow = [], {"on": False}

    def fetch(code, day):
        asked.append(day)
        if slow["on"]:
            clock.now += 20
            return None
        raise OSError("虚构网络错误")

    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=fetch)
    _run_ticks(writer, clock, 40 / 60)
    (key, item), = _open_items().items()
    clock.now = item["next_at"] - 10
    with store.lock:
        row = store.load_funds_table().rows[0]
        row["pending_sells"].append(_sell("2026-10-07", "5"))
        store.save_funds([row])
    slow["on"] = True
    asked.clear()
    writer._last_tick = None
    monkeypatch.setattr(writer, "_settle_due_items", lambda now: None)         # 只看补扫这一段
    writer.tick()
    assert asked == ["2026-10-07"] and _open_items()[key] == item
    assert "settle_recovered" not in writer.stats()


def test_invisible_user_directory_keeps_the_alarm(data_root, monkeypatch):
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 10:00")
    listed = {"stores": [store]}
    writer = _writer(clock, [], stores=lambda: listed["stores"], fetch_settle_nav=_fail)
    _run_ticks(writer, clock, 40 / 60)
    listed["stores"] = []
    _run_ticks(writer, clock, 0.1)
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"


@pytest.mark.parametrize("how", ["deleted", "taken_over"])
def test_losing_the_journal_is_noticed_on_the_next_round(data_root, monkeypatch, how):
    """待办文件被移走或换成别的写者:读到的不是自己的待办，下一拍就停写，不当成「没有待办」。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_fail)
    writer.tick()
    before = _facts([store])
    if how == "deleted":
        writer._journal.path().unlink()
    else:
        owj.Journal().claim(pid=1, now=clock.now)
    clock.now += 31
    writer.tick()
    assert not writer.available() and writer.stats()["unavailable"] == "stale_writer"
    assert _readiness(monkeypatch, writer, clock)["takeover"] == "halted" and _facts([store]) == before


def test_pruning_obeys_the_same_halt(data_root):
    _seed(prev=_act())
    clock = Clock("2026-10-13 10:00")
    writer = _writer(clock, [])
    real = writer._settle_due_items

    def halted_by_another_thread(now):
        real(now)
        with pytest.raises(owj.JournalWriteInvalid), writer._fenced() as data:
            data["settle"]["坏键"] = {"owner": "alice"}

    writer._settle_due_items = halted_by_another_thread
    raw = writer._journal.path().read_bytes()
    writer.tick()
    assert not writer.available() and writer._journal.path().read_bytes() == raw


def test_unreadable_right_after_claim_never_starts(data_root):
    _seed_many((CODE,))
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
    writer = ow.OfficialWriter(wall=clock, today=lambda: TODAY, publish=lambda event: None, stores=lambda: [store])
    claim = writer._journal.claim

    def claimed(**kwargs):
        gen = claim(**kwargs)
        _flaky_read(writer, 1)
        return gen

    writer._journal.claim = claimed
    assert writer.start() is False and writer.stats()["unavailable"].startswith("journal_unreadable")
    clock.now += 31
    writer.tick()
    assert not _done(store, CODE) and _journal()["writer"]["stopped_at"] is not None


def test_items_written_without_a_fault_kind_are_still_understood(data_root):
    """早先只记 `since`、没记是哪一种故障的登记项:照样接过起点，结清后照样解除。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell("2026-10-08")])]), Clock("2026-10-13 10:00")
    nav = {"value": None}
    writer = _writer(clock, [], stores=lambda: [store],
                     fetch_settle_nav=lambda code, day, **_: nav["value"] and (day, nav["value"]),
                     before_request=None)
    with writer._fenced() as data:
        for order in ("rescan", "sell|20261008|9|#1"):
            data["settle"][owj.settle_item_id("alice", CODE, order)] = {
                "owner": "alice", "code": CODE, "order": order, "trade_day": "20261008", "since": clock.now - 600,
                "attempts": 1, "ladder_attempts": 1, "ladder_day": TODAY, "next_at": clock.now, "reason": "settle_error"}
    writer.tick()
    (item,) = _open_items().values()
    assert item["reason"] == "nav_missing" and "since" not in item and writer.available()
    assert "settle_errors" not in writer.stats()


def test_mutual_throttle_is_not_mistaken_for_an_upstream_failure(data_root, monkeypatch):
    """互认的历史请求被本地限速挡下:同一轮的下一个成交日同样算没问成，不进失败退避。"""
    from core import hk_mutual
    from core.data import FETCHER
    monkeypatch.setattr(hk_mutual, "catalog", lambda *args: {"968998": {"FCODE": "968998", "HKFCODE": "1000000001"}})
    monkeypatch.setattr(hk_mutual, "_history_retry", {})
    asked = []

    def denied():
        asked.append(1)
        return False

    for day in ("2026-10-08", "2026-10-09"):
        assert not hk_mutual._history_retry
        with pytest.raises(ow.FETCHER.get_settle_nav.__globals__["SettleNavError"]):
            FETCHER.get_settle_nav("968998", day, on_request=denied, report_mutual_gap=True, raise_errors=True)
    assert len(asked) == 2


@pytest.mark.parametrize("route", ["sweep", "event"])
def test_one_broken_account_never_blocks_another_account(data_root, route):
    stores = [_store(name, [_row(pending_sells=[_sell()])]) for name in ("alice", "bob")]
    if route == "sweep":
        _seed_many((CODE,))
    else:
        _seed(prev=_act(**PREV), pending={"20261012": {"rate": 0.8, "nav_date": "20261012", "source": "拟合"}})
    clock, published = Clock("2026-10-13 09:00"), []
    writer = _writer(clock, published, stores=lambda: stores)
    switch, _ = _break(writer, lambda owner, code: owner == "alice")
    if route == "sweep":
        writer.tick()
    else:
        # 一个账户的坏数据不拖住这只基金的误差配对与通知
        assert writer.handle(CODE, _act(), owners=["alice", "bob"])["status"] == "written"
        assert [row["date"] for row in _disk_entry()["error_history"]] == ["2026-10-12"]
        assert owj.open_tasks(_journal()) == [] and "bob" in published[-1].funds_changed
    assert [_done(store, CODE) for store in stores] == [False, True]
    assert [(item["owner"], item["code"], item["reason"]) for item in _open_items().values()] == [("alice", CODE, "settle_error")]
    switch["on"] = False
    clock.now += 61
    writer.tick()
    assert _done(stores[0], CODE) and not _open_items()
    assert "settle_notify" not in _journal()


@pytest.mark.parametrize("route", ["start", "midnight", "funds_changed", "timer"])
def test_every_entry_isolates_registers_and_recovers(data_root, monkeypatch, route):
    """启动补扫、北京零点、资金表变化、定时重试四条入口:失败的那只登记重试,其余照常,60 秒后恢复。"""
    clock = Clock("2026-10-13 09:00")
    _seed_many(act=_act("2026-10-13", base_day="2026-10-12") if route == "midnight" else None)
    order = _sell("2026-10-13") if route == "midnight" else _sell()
    rows = [_row(code, pending_sells=[order]) for code in CODES]
    store = _store("alice", [_row(code) for code in CODES] if route == "funds_changed" else rows)
    writer = _writer(clock, [], stores=lambda: [store])
    if route == "midnight":
        clock.now = _wall("2026-10-13 23:59")
        writer._today_fn = lambda: owj.beijing_day(clock.now)
        monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: datetime.fromtimestamp(clock.now, BJT).date())
        writer.tick()
        assert not any(_done(store, code) for code in CODES)
        clock.now = _wall("2026-10-14 00:00:30")
    elif route == "funds_changed":
        writer.tick()
        with store.lock:
            store.save_funds(rows)
        clock.now += 31
    elif route == "timer":
        writer._engine.settle_codes = _fail
        writer.tick()                                       # 三只都登记在等
        del writer._engine.settle_codes
        clock.now += 61
    # 代码最小的那只持续失败,排在后面的不能一直轮不到
    switch, _ = _break(writer, lambda owner, code: code == CODES[0])
    writer.tick()
    assert [_done(store, code) for code in CODES] == [False, True, True]
    assert [(item["code"], item["reason"]) for item in _open_items().values()] == [(CODES[0], "settle_error")]
    switch["on"] = False
    clock.now += 121
    writer.tick()
    assert all(_done(store, code) for code in CODES) and not _open_items()


def test_marks_follow_the_scan_result(data_root, monkeypatch):
    """当日标记和资金表身份只在扫描完成、失败项已登记之后才更新。"""
    _seed_many()
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 09:00")
    boxes = {"fail": True}

    def stores():
        if boxes["fail"]:
            raise OSError("账户目录暂时读不出")
        return [store]

    writer = _writer(clock, [], stores=stores)
    writer.tick()
    assert writer._sweep_day is None and writer.available()
    boxes["fail"] = False
    # 连补扫项都写不进待办:改按账户补扫,当日标记可以前进,但账户仍在重试
    save = writer._journal._save
    writer._journal._save = _fail
    clock.now += 31
    writer.tick()
    assert writer._sweep_day == TODAY and set(writer._rescan_owners) == {"alice"}
    assert writer.stats()["settle_failed"] == 1 and not any(_done(store, code) for code in CODES)
    writer._journal._save = save
    clock.now += 61
    writer.tick()
    assert all(_done(store, code) for code in CODES) and not writer._rescan_owners


def test_order_added_while_scanning_is_found_next_tick(data_root):
    _seed_many()
    store, clock = _store("alice", [_row(CODES[0], pending_sells=[_sell()]), _row(CODES[1])]), Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [store])
    real = writer._engine.settle_codes

    def settle(*args, **kwargs):
        outcome = real(*args, **kwargs)
        with store.lock:
            rows = store.load_funds_table().rows
            rows[1].setdefault("pending_sells", []).append(_sell())
            store.save_funds(rows)
        writer._engine.settle_codes = real
        return outcome

    writer._engine.settle_codes = settle
    writer.tick()
    assert _done(store, CODES[0]) and not _done(store, CODES[1])
    clock.now += 31
    writer.tick()
    assert _done(store, CODES[1])


@pytest.mark.parametrize("route", ["sweep", "event"])
def test_crash_between_funds_and_receipt_never_trades_or_books_twice(data_root, route):
    _seed_many((CODE,)) if route == "sweep" else _seed(prev=_act(**PREV))
    store, clock, published = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 09:00"), []
    writer = _writer(clock, published, stores=lambda: [store])
    real = writer._engine.settle_codes

    def crash(*args, **kwargs):
        assert real(*args, **kwargs).saved
        raise _Crash

    writer._engine.settle_codes = crash
    with pytest.raises(_Crash):
        writer.tick() if route == "sweep" else writer.handle(CODE, _act(), owners=["alice"])
    saved, booked = store.load_funds_table().rows, _ledger(data_root)["events"]
    assert _done(store, CODE) and not published
    fresh = _writer(clock, published, stores=lambda: [store])       # 没有 stop:上一代没正常收尾
    for _ in range(3):
        clock.now += 61
        fresh.tick()
    assert [gap["kind"] for gap in _journal()["gaps"]] == ["writer_unclean_exit"]
    assert store.load_funds_table().rows == saved and _ledger(data_root)["events"] == booked
    assert len(published) == 1 and published[0].funds_changed == frozenset({"alice"})
    assert not _open_items() and "settle_notify" not in _journal()


@pytest.mark.parametrize("damage", ["stale", "unreadable"])
def test_global_failures_still_stop_the_whole_writer(data_root, damage):
    """写者代次失效、待办读不出来不是「单只异常」:立即停写,后面的基金不再动,原件保留。"""
    _seed_many()
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [store])
    path, real, calls = owj.journal_path(), writer._exact_navs, []

    def lose_control(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            if damage == "stale":
                owj.Journal().claim(pid=999, now=clock.now)
            else:
                path.write_text("{broken", encoding="utf-8")
        return real(*args, **kwargs)

    writer._exact_navs = lose_control
    writer.tick()
    assert [_done(store, code) for code in CODES] == [True, False, False]
    assert not writer.available() and writer._sweep_day is None and len(calls) == 2
    clock.now += 3600
    writer.tick()
    assert writer.handle(CODES[1], _act(nav="1.2"))["status"] == "unavailable"
    assert [_done(store, code) for code in CODES] == [True, False, False]
    if damage == "unreadable":
        assert writer.stats()["unavailable"].startswith("journal_unreadable")
        assert path.read_text(encoding="utf-8") == "{broken"
    else:
        assert writer.stats()["unavailable"] == "stale_writer" and _journal()["writer"]["pid"] == 999


def test_resume_failure_of_one_fund_does_not_skip_due_settlements(data_root, monkeypatch):
    _seed_many()
    store, clock = _store("alice", [_row(code) for code in CODES]), Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [store])
    with owj.Journal().fenced(writer._gen) as data:
        writer._queue_settle(data, CODES[0], {"alice"})
    writer.tick()
    with owj.Journal().fenced(writer._gen) as data:
        writer._queue_settle(data, CODES[0], {"alice"})
    with store.lock:
        store.save_funds(_pending_rows(CODES[1:]))
    monkeypatch.setattr(writer, "_deliver_settle", lambda code, owners: _fail() if code == CODES[0] else None)
    clock.now += 61
    writer.tick()
    assert all(_done(store, code) for code in CODES[1:]) and writer.stats()["resume_errors"] == 1


# ── 申购订单身份与旧待办续接 ───────────────────────────────────────────────────
AT = "2026-10-08T10:00:00+08:00"


def _buy(amount="100", day="2026-10-08", at=AT, **extra):
    return {"buy_date": day, "buy_amount": Decimal(amount), "fee_rate": Decimal("0"), "submitted_at": at,
            "retry_count": 0, "last_error": None, **extra}


def _waiting_buys(orders):
    """订单日早于上一次官净,精确净值一直取不到:每笔按自己的梯度等。"""
    _seed(prev=_act())
    store, clock, asked = _store("alice", [_row(pending_buys=orders)]), Clock("2026-10-13 09:00"), []

    def missing(code, day):
        asked.append(day)

    return store, clock, asked, _writer(clock, [], stores=lambda: [store], fetch_settle_nav=missing)


def _save_buys(store, orders):
    with store.lock:
        store.save_funds([_row(pending_buys=orders)])


def _advance(writer, clock, seconds):
    clock.now += seconds
    writer._last_tick = None
    writer.tick()


def _ladder():
    return {item["order"].split("|")[2] + "#" + item["order"].rpartition("#")[2]: (item["ladder_attempts"], item["next_at"])
            for item in _open_items().values()}


@pytest.mark.parametrize("row", [
    {"pending_buys": [_buy("100.00"), _buy("250.50"), _buy("100")]},
    {"pending_buys": [_buy(), {**_buy("100.5"), "submitted_at": None}]},
    {"pending_sells": [_sell(), _sell("2026-10-08", "15")], "pending_buys": [_buy("15")]},
    {"pending_sell": _sell()},
])
def test_writer_and_shadow_agree_on_order_identity(row):
    """写权的逐笔身份去掉「第几笔」就是影子身份;同秒同额两笔各有自己的身份。"""
    from collections import Counter
    keys = [key for key, _entry, _day in ow._order_keys(_row(**row))]
    assert len(keys) == len(set(keys))
    shadow = Counter({f"{kind}|{day.replace('-', '')}|{rest}": n for (kind, day, rest), n in
                      ((tuple(pid.split("|", 2)), n) for pid, n in osm._pending_ids(_row(**row)).items())})
    assert Counter(ow._order_base(key) for key in keys) == shadow


def test_same_second_buys_of_different_amounts_wait_independently(data_root):
    store, clock, _asked, writer = _waiting_buys([_buy("100")])
    writer.tick()
    _advance(writer, clock, 60)
    assert _ladder() == {"100#1": (2, clock.now + 120)}
    _save_buys(store, [_buy("100"), _buy("250.50")])
    _advance(writer, clock, 31)
    first = clock.now + 89
    assert _ladder() == {"100#1": (2, first), "250.5#1": (1, clock.now + 60)}
    second = clock.now + 60
    _save_buys(store, [_buy("250.50")])                     # 前一笔撤销:后一笔仍按自己的时刻等
    _advance(writer, clock, 31)
    assert _ladder() == {"250.5#1": (1, second)}


@pytest.mark.parametrize("left", ["settled", "voided", "corrected"])
def test_identical_buys_stay_two_and_survivor_never_inherits(data_root, left):
    orders = [_buy("100"), _buy("100"), _buy("250.5")]
    store, clock, asked, writer = _waiting_buys(orders)
    writer.tick()
    _advance(writer, clock, 60)
    _advance(writer, clock, 120)
    deadline = clock.now + 300
    assert _ladder() == {"100#1": (3, deadline), "100#2": (3, deadline), "250.5#1": (3, deadline)}
    if left == "settled":
        row = _row(pending_buys=orders[1:], history=[{"type": "buy", "date": "2026-10-08", "shares": D("100"), "nav": D("1")}],
                   shares=D("200"), total_cost=D("200"))
        with store.lock:
            store.save_funds([row])
    else:
        _save_buys(store, orders[1:] if left == "voided" else [{**orders[0], "buy_date": "2026-10-07"}, *orders[1:]])
    asked.clear()
    _advance(writer, clock, 31)
    ladder = _ladder()
    assert ladder["250.5#1"] == (3, deadline)
    assert (1, clock.now + 60) == ladder["100#1"]           # 留下的那笔从头等,不接前一笔的 5 分钟
    assert asked[0] == "2026-10-08" or left == "corrected"
    # 取到净值后每笔各成交一次
    writer._fetch_settle_nav = lambda code, day: (day, D("1.0000"))
    _advance(writer, clock, 3600)
    history = store.load_funds_table().rows[0]["history"]
    assert sorted(row["shares"] for row in history) == ([D("100"), D("100"), D("250.5")] if left != "voided"
                                                        else [D("100"), D("250.5")])
    assert not _open_items()


def test_order_without_submit_time_never_reuses_a_closed_wait(data_root):
    legacy = {**_buy("100"), "submitted_at": None}
    store, clock, _asked, writer = _waiting_buys([legacy])
    writer.tick()
    _advance(writer, clock, 60)
    _save_buys(store, [])
    _advance(writer, clock, 31)
    assert not _open_items()
    _save_buys(store, [legacy])                             # 同日又录一笔同额:新的一笔从第一档起
    _advance(writer, clock, 31)
    assert _ladder() == {"100#1": (1, clock.now + 60)}


@pytest.mark.parametrize("reset", ["event", "midnight"])
def test_buy_ladder_restarts_on_new_nav_and_midnight(data_root, reset):
    _store_, clock, _asked, writer = _waiting_buys([_buy("100")])
    writer.tick()
    _advance(writer, clock, 60)
    assert _ladder()["100#1"][0] == 2
    if reset == "event":
        clock.now += 1
        writer.handle(CODE, _act(nav="1.12"), name="测试")
    else:
        clock.now = _wall("2026-10-14 00:00:05")
        writer._today_fn = lambda: "2026-10-14"
        _advance(writer, clock, 0)
    assert _ladder() == {"100#1": (1, clock.now + 60)}


def _plant_legacy(clock, *items, owner="alice"):
    """v1.17.0 写下的在途申购重试项:金额一律记成 None。"""
    journal = owj.Journal()
    gen = journal.claim(pid=1, now=clock.now)
    with journal.fenced(gen) as data:
        for number, attempts, wait, done in items:
            order = f"buy|20261008|None|{AT}#{number}"
            data["settle"][owj.settle_item_id(owner, CODE, order)] = {
                "owner": owner, "code": CODE, "order": order, "trade_day": "20261008", "attempts": attempts,
                "ladder_attempts": attempts, "ladder_day": "2026-10-13", "reset_sig": f"{CODE}|1", "reason": "nav_missing",
                "last_error": "nav_missing", "last_try_at": clock.now, "next_at": clock.now + wait,
                "done_at": clock.now if done else None}
    journal.release(gen, now=clock.now)


@pytest.mark.parametrize("items,orders,expected", [
    # 逐笔对得上:次数与下一次时刻原样续接,不提前也不重来
    ([(1, 3, 300, False), (2, 1, 45, False)], ["100", "250.5"], {"100#1": (3, 300), "250.5#1": (1, 45)}),
    ([(1, 3, 300, False), (2, 2, 100, False)], ["100", "100"], {"100#1": (3, 300), "100#2": (2, 100)}),
    # 有一笔已离队 / 旧组里已有关闭项:分不清属于谁,不沿用,立即试一次
    ([(1, 3, 300, False), (2, 1, 45, False)], ["250.5"], {"250.5#1": (1, 60)}),
    ([(1, 3, 300, False), (2, 2, 100, True)], ["250.5"], {"250.5#1": (1, 60)}),
])
def test_waiting_buys_from_previous_version_are_carried_over(data_root, items, orders, expected):
    clock = Clock("2026-10-13 09:00")
    _plant_legacy(clock, *items)
    _plant_legacy(clock, *items, owner="bob")
    others = {key: item for key, item in _journal()["settle"].items() if key.startswith("bob|")}
    store, _c, asked, writer = _waiting_buys([_buy(amount) for amount in orders])
    start = clock.now
    writer.tick()
    assert _ladder() == {key: (n, start + wait) for key, (n, wait) in expected.items()} | (
        {} if not others else {k: v for k, v in _ladder().items() if k.startswith("None#")})
    data = _journal()
    assert data["schema"] == 2
    kept = [item for key, item in data["settle"].items() if key.startswith("alice|") and "|None|" in key]
    assert len(kept) == len(items) and all(item["done_at"] is not None for item in kept)      # 留底,不清空
    assert {key: data["settle"][key] for key in others} == others                             # 别的账户不动
    assert (asked == []) is (len(orders) == 2)


def test_buy_booking_is_identical_to_direct_settlement(data_root):
    """身份只决定何时重试:份额、成本与流水同直接结算逐项相等。"""
    from core.engine.monitor import LiveMonitorEngine
    orders = [_buy("100"), _buy("100"), _buy("250.50", fee_rate=Decimal("0.0012"))]
    _seed(prev=_act())
    ours, direct = _store("alice", [_row(pending_buys=orders)]), _store("bob", [_row(pending_buys=orders)])
    clock = Clock("2026-10-13 09:00")
    writer = _writer(clock, [], stores=lambda: [ours], fetch_settle_nav=lambda code, day: (day, D("1.2345")))
    writer.tick()
    view = config.load_cache_view((CODE,))
    LiveMonitorEngine().settle_codes(direct, {CODE}, view, {(CODE, "20261008"): ("20261008", D("1.2345"))})
    assert ours.load_funds_table().rows == direct.load_funds_table().rows
    assert len(ours.load_funds_table().rows[0]["history"]) == 3


# ── 每笔走到哪一步由引擎报告:取到价格不等于重新试过成交与保存 ───────────────────────────
def _dca(day="2026-09-29", **extra):
    return _buy("100", day, src="dca_prediction", **extra)


def _next_day_nav(code, day):
    """虚构:定投扣款日 09-29 没有净值、顺延到 09-30;更早的 09-28 暂时取不到。"""
    return ("2026-09-30", D("1.0")) if day == "2026-09-29" else None


def _set_row(store, **fields):
    with store.lock:
        (row,) = store.load_funds_table().rows
        row.update(fields)
        store.save_funds([row])


def _restart(writer, clock, store, fetch):
    writer.stop()
    return _writer(clock, [], stores=lambda: [store], fetch_settle_nav=fetch)


def _item(kind, day="2026", items=None):
    return next(item for item in (items or _open_items()).values() if item["order"].startswith(f"{kind}|{day}"))


@pytest.mark.parametrize("restart", [False, True])
def test_waiting_for_another_order_never_clears_an_unsaved_settlement(data_root, monkeypatch, restart):
    """定投已取到价、资金表却一直存不进去;其间补录一笔更早的申购还没有价，定投转为等它定下落点:没有再试过保存，
    告警不能解除，起点不变。真正存进去才恢复。"""
    _seed(prev=_act())
    store, clock, saves = _store("alice", [_row(pending_buys=[_dca()])]), Clock("2026-10-13 10:00"), []
    writer, first = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav), clock.now
    with monkeypatch.context() as patch:
        def broken(self, rows):
            saves.append(clock.now)
            raise OSError("虚构:存不进去")
        patch.setattr(UserStore, "save_funds", broken)
        writer.tick()
        _run_ticks(writer, clock, 30.5 / 60)
        assert len(saves) == 5 and _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _set_row(store, pending_buys=[_dca(), _buy("50", "2026-09-28")])
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", broken)
        for minute in range(90):
            if restart and minute == 5:
                writer = _restart(writer, clock, store, _next_day_nav)
            _run_ticks(writer, clock, 1 / 60)
            assert _readiness(monkeypatch, writer, clock)["status"] == "warning", minute
    assert len(saves) == 5
    held, manual = _item("buy", "20260929"), _item("buy", "20260928")
    assert (held["reason"], held["faults"]) == ("waiting_other_order", {"save_failed": first})
    assert manual["reason"] == "nav_missing" and "faults" not in manual
    writer._fetch_settle_nav = lambda code, day: _next_day_nav(code, day) or (day, D("1.0"))
    _run_ticks(writer, clock, 2.1)
    assert not _open_items() and len(store.load_funds_table().rows[0]["history"]) == 2
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_waiting_for_another_order_is_not_a_fault(data_root, monkeypatch):
    """等另一笔定下落点是正常等待:不告警，别的订单存不进资金表时也不算到它头上。"""
    _seed(prev=_act())
    rows = [_row(pending_buys=[_dca(), _buy("50", "2026-09-28")])]
    store, clock = _store("alice", rows), Clock("2026-10-13 08:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav)
    _run_ticks(writer, clock, 1.1)
    assert {item["reason"] for item in _open_items().values()} == {"waiting_other_order", "nav_missing"}
    _set_row(store, pending_sells=[_sell()])
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        _run_ticks(writer, clock, 2)
        assert _item("sell")["reason"] == "save_failed" and _readiness(monkeypatch, writer, clock)["status"] == "warning"
        assert all("faults" not in _item("buy", day) for day in ("20260929", "20260928"))
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and len(_open_items()) == 2 and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("day", ["2026-10-13", "2026-10-12"])
def test_blocked_dca_is_reported_before_nav_catches_up(data_root, monkeypatch, day):
    """当天或隔天官净尚未到，撤销资料损坏都要当场计时。旁边的普通申购正常等待。"""
    _seed(prev=_act(**PREV))
    row = _row(pending_buys=[_dca(day), _buy("50", day)], dca_accounted=None)
    store, clock = _store("alice", [row]), Clock("2026-10-13 10:00")
    before = store.load_funds_table().rows
    writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
    writer.tick()
    (item,) = _open_items().values()
    assert "|100|" in item["order"] and item["faults"] == {"order_error": first}
    _run_ticks(writer, clock, 0.25)
    writer = _restart(writer, clock, store, _next_day_nav)
    _run_ticks(writer, clock, 0.25)
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    assert _item("buy")["since"] == first and store.load_funds_table().rows == before
    _set_row(store, dca_accounted=[])
    _run_ticks(writer, clock, 1.1)
    assert not _open_items() and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("before", [False, True])
@pytest.mark.parametrize("damage", [{"dca_accounted": None}, {"dca_voided": ["2026-09-31"]}])
def test_damaged_dca_exclusions_are_a_fault(data_root, monkeypatch, damage, before):
    """定投撤销资料损坏:照旧不猜、不成交，但要登记故障并在重启后接着算;先前存不进资金表的故障也不能因此清掉。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_buys=[_dca()])]), Clock("2026-10-13 10:00")
    writer, first = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav), clock.now
    if before:
        with monkeypatch.context() as patch:
            patch.setattr(UserStore, "save_funds", _fail)
            writer.tick()
    _set_row(store, **damage)
    clock.now += 31
    broken_at = None
    for minute in range(29):
        writer.tick()
        broken_at = broken_at or _item("buy")["faults"].get("order_error")
        assert _readiness(monkeypatch, writer, clock)["status"] == "ok", minute
        clock.now += 60
    writer = _restart(writer, clock, store, _next_day_nav)
    _run_ticks(writer, clock, 3 / 60)
    item = _item("buy")
    assert item["reason"] == "order_error" and _readiness(monkeypatch, writer, clock)["status"] == "warning"
    assert item["faults"] == {"order_error": broken_at, **({"save_failed": first} if before else {})}
    row = store.load_funds_table().rows[0]
    assert row["pending_buys"][0]["retry_count"] == 0 and "history" not in row
    _set_row(store, dca_accounted=[], dca_voided=[])
    # 资料修好了、只是又没有价:这一步已核实正常，回到正常等待;先前真的试过保存的故障不跟着清，也不把它留住
    writer._fetch_settle_nav = lambda code, day: None
    _run_ticks(writer, clock, 1.1)
    assert (_item("buy")["reason"], _item("buy").get("faults")) == ("nav_missing", {"save_failed": first} if before else None)
    assert _readiness(monkeypatch, writer, clock)["status"] == ("warning" if before else "ok")
    writer._fetch_settle_nav = _next_day_nav
    _run_ticks(writer, clock, 1.1)
    assert not _open_items() and _readiness(monkeypatch, writer, clock)["status"] == "ok"


# ── 成交日读不出、条目或队列损坏的订单也有身份:按梯度重试，出故障有处登记 ─────────────────────
_LADDER_AT = [0, 60, 180, 480, 1380, 3180, 6780, 10380, 13980, 17580]


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("day", ["2026-12-32", "", None, "absent"])
def test_unreadable_trade_day_follows_the_ladder(data_root, monkeypatch, caplog, side, day):
    """成交日读不出:引擎每次都会记一次重试并写资金表，不能因为这次写入又立刻重扫;同一只的正常订单照常成交，重启不重来。"""
    caplog.set_level("INFO")
    _seed(prev=_act())
    pending, failed, key = (("pending_buys", "failed_pending_buys", "buy_date") if side == "buy"
                            else ("pending_sells", "failed_pending", "sell_date"))
    bad, good = (_buy("7", day), _buy("5", "2026-10-12")) if side == "buy" else (_sell(day, "7"), _sell(amount="5"))
    if day == "absent":
        del bad[key]
    store, clock = _store("alice", [_row(**{pending: [bad, good]})]), Clock("2026-10-13 10:00")
    writer, start, tried = _writer(clock, [], stores=lambda: [store]), clock.now, []
    for step in range(int(17700 / 30)):
        if step == 40:
            writer = _restart(writer, clock, store, None)
        writer.tick()
        row = store.load_funds_table().rows[0]
        entries = row.get(pending) or row[failed]
        if len(tried) < entries[0]["retry_count"]:
            tried.append(clock.now - start)
        assert len(entries) == 1 and len(tried) == entries[0]["retry_count"]
        assert len(row["history"]) == 1                         # 正常那笔第一轮就成交，之后不重复
        expected = "warning" if 1800 <= clock.now - start < _LADDER_AT[-1] else "ok"
        assert _readiness(monkeypatch, writer, clock)["status"] == expected, clock.now - start
        clock.now += 30
    # 每次写回资金表都会触发重扫，仍只在梯度的时刻重试(定时器 30 秒一拍)
    assert [round(at / 60) for at in tried] == [at // 60 for at in _LADDER_AT]
    assert pending not in row and row[failed][0].get(key) == bad.get(key) and not _open_items()
    assert "settle_recovered" not in writer.stats() and "已转人工处理" in caplog.text


@pytest.mark.parametrize("bad", ["day", "entry", "legacy"])
def test_damaged_order_that_cannot_be_saved_is_reported(data_root, monkeypatch, bad):
    """成交日读不出或条目不是对象，资金表又存不进去:按梯度重试、登记故障，不是每 30 秒一次，也不是没人管。"""
    _seed(prev=_act())
    row = _row(**({"pending_sell": "虚构坏条目"} if bad == "legacy" else
                  {"pending_sells": [_sell("2026-12-32") if bad == "day" else "虚构坏条目"]}))
    store, clock, saves = _store("alice", [row]), Clock("2026-10-13 10:00"), []
    writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", lambda self, rows: (saves.append(clock.now), _fail()))
        writer.tick()
        _run_ticks(writer, clock, 40 / 60)
        assert [round((at - first) / 60) for at in saves] == [0, 1, 3, 8, 23]
        (item,) = _open_items().values()
        assert item["faults"] == {"save_failed": first, "order_error": first}
        assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _run_ticks(writer, clock, 1.1)
    row = store.load_funds_table().rows[0]
    if bad == "day":
        assert row["pending_sells"][0]["retry_count"] == 1 and _item("sell", "invalid")["since"] == first
        assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    else:
        assert "虚构坏条目" in row["failed_pending"][0]["raw"] and not _open_items()
        assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("before", [False, True])
def test_unreadable_queue_is_a_fault_until_it_reads_again(data_root, monkeypatch, before):
    """整个队列不是列表:引擎不敢动。登记过的各笔没有办完也没有撤销，故障仍记在自己名下;没登记过的由队列自己记一项。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
    writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
    if before:
        with monkeypatch.context() as patch:
            patch.setattr(UserStore, "save_funds", _fail)
            writer.tick()
    _set_row(store, pending_sells={"虚构": "损坏"})
    _run_ticks(writer, clock, 0.6)
    (item,) = _open_items().values()
    assert item["order"] == ("sell|20261012|10|#1" if before else "sell|invalid|*|#1")
    assert item["reason"] == "order_error" and set(item["faults"]) == {"order_error", *(["save_failed"] if before else [])}
    assert not before or item["since"] == first
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    assert store.load_funds_table().rows[0]["pending_sells"] == {"虚构": "损坏"}
    _set_row(store, pending_sells=[_sell()])
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and not _open_items() and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("mended", ["both", "one_removed"])
def test_mended_queue_does_not_spread_faults_to_waiting_orders(data_root, monkeypatch, mended):
    """同一个队列里一笔出过错、另一笔只是在等净值;队列坏过又修好，出错的那笔成交或删掉后，在等的那笔不该背着故障告警。"""
    _seed(prev=_act())
    failing = _buy("5", "2026-10-12") if mended == "both" else _buy("5", "2026-12-32")
    waiting = _buy("50", "2026-09-28")
    store, clock = _store("alice", [_row(pending_buys=[failing, waiting])]), Clock("2026-10-13 08:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav)
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
    _set_row(store, pending_buys={"虚构": "损坏"})
    _run_ticks(writer, clock, 5 / 60)
    assert len(_open_items()) == 2 and all("order_error" in item["faults"] for item in _open_items().values())
    _set_row(store, pending_buys=[failing, waiting] if mended == "both" else [waiting])
    _run_ticks(writer, clock, 3)
    (item,) = _open_items().values()
    assert item["reason"] == "nav_missing" and "faults" not in item
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


def _blip_inside_settlement(monkeypatch):
    """结算进资金锁之后重读资金表时出一次 I/O 错误，其余都正常。返回锁内读表次数。"""
    real_settle, load, inside, reads = ow.LiveMonitorEngine.settle_codes, UserStore.load_funds_table, [], []

    def settle(self, *args, **kwargs):
        inside.append(1)
        try:
            return real_settle(self, *args, **kwargs)
        finally:
            inside.pop()

    def flaky(self):
        if inside:
            reads.append(1)
            if len(reads) == 1:
                raise OSError("虚构:一次性读错误")
        return load(self)

    monkeypatch.setattr(ow.LiveMonitorEngine, "settle_codes", settle)
    monkeypatch.setattr(UserStore, "load_funds_table", flaky)
    return reads


@pytest.mark.parametrize("wait", ["other_order", "trade_day"])
def test_one_blip_never_sticks_to_an_order_that_was_not_attempted(data_root, monkeypatch, wait):
    """价格在手、但还不该成交(等另一笔定下落点;当天的单要等零点)的订单，结算只瞬时失败一次:之后引擎正常跑完就算恢复。"""
    _seed(prev=_act())
    if wait == "trade_day":
        monkeypatch.setattr("core.engine.monitor.today_bjt", lambda: datetime(2026, 10, 13).date())
    row = _row(pending_buys=[_dca(), _buy("50", "2026-09-28")]) if wait == "other_order" else _row(pending_sells=[_sell(TODAY)])
    store, clock = _store("alice", [row]), Clock("2026-10-13 20:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav)
    reads = _blip_inside_settlement(monkeypatch)
    writer.handle(CODE, _act(TODAY, "1.2000", base_day="2026-10-12", base_nav="1.1000"), owners=["alice"])
    assert len(reads) == 1 and all("settle_error" in item["faults"] for item in _open_items().values())
    _run_ticks(writer, clock, 5 / 60)
    assert len(reads) > 1 and not any("faults" in item for item in _open_items().values())
    _run_ticks(writer, clock, 3)
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok" and "history" not in store.load_funds_table().rows[0]


@pytest.mark.parametrize("change", ["voided_dca", "legacy_sell"])
@pytest.mark.parametrize("other", [False, True])
def test_unsaved_change_before_the_settlement_window_is_reported(data_root, monkeypatch, change, other):
    """还没到结算窗，引擎也可能改资金表(撤掉已排除日的定投、搬旧单值卖出);一直存不进去同样要登记、重试、告警。"""
    _seed(prev=_act())
    row = (_row(pending_buys=[_dca("2026-10-13")], dca_voided=["2026-10-13"]) if change == "voided_dca"
           else _row(pending_sell=_sell("2026-10-13")))
    if other:
        row.setdefault("pending_buys", []).append(_buy("50", "2026-09-28"))
    store, clock, saves = _store("alice", [row]), Clock("2026-10-13 10:00"), []
    writer, first = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav), clock.now
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", lambda self, rows: (saves.append(clock.now), _fail()))
        writer.tick()
        _run_ticks(writer, clock, 40 / 60)
        assert len(saves) == 5 and _readiness(monkeypatch, writer, clock)["status"] == "warning"
        assert _item("buy" if change == "voided_dca" else "sell", "20261013")["faults"] == {"save_failed": first}
        # 没被引擎动过的那笔不背这个故障(只搬旧字段时说不清是哪一笔，都算上)
        assert not other or ("faults" in _item("buy", "20260928")) is (change == "legacy_sell")
    _run_ticks(writer, clock, 1.1)
    row = store.load_funds_table().rows[0]
    assert "pending_sell" not in row and len(row.get("pending_buys", [])) == other and len(_open_items()) == other
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("damaged", [False, True])
def test_other_save_clears_only_the_save_fault_before_retry(data_root, monkeypatch, damaged):
    """第 24 分钟另一笔卖出写成，原定投第 53 分钟才到期。第 30 分钟不应因保存失败报警。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_buys=[_dca()])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav)
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
        _run_ticks(writer, clock, 23 / 60)
    due = _item("buy")["next_at"]
    _set_row(store, pending_buys=[_dca(), _buy("50", "2026-09-28")], pending_sells=[_sell()],
             dca_accounted=None if damaged else [])
    clock.now += 60
    writer.tick()
    assert _done(store, CODE)
    item = _item("buy", "20260929")
    assert item.get("faults", {}) == ({"order_error": clock.now} if damaged else {})
    assert item.get("since") == (clock.now if damaged else None)
    assert not item.get("attempted") and item["reason"] != "save_failed"
    if not damaged:
        assert item["next_at"] == due
    writer = _restart(writer, clock, store, _next_day_nav)
    _run_ticks(writer, clock, 6 / 60)
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
    _run_ticks(writer, clock, 24 / 60)
    assert _readiness(monkeypatch, writer, clock)["status"] == ("warning" if damaged else "ok")


@pytest.mark.parametrize("failures", [1, 2, 20])
def test_receipt_failure_after_funds_saved_does_not_revive_save_alarm(data_root, monkeypatch, failures):
    """资金表先写成，待办一次或连续多次写不进去。恢复后不重复成交，也不把旧保存告警留给在等的那笔。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_buys=[_dca()])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav)
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
        _run_ticks(writer, clock, 23 / 60)
    prior = _item("buy")
    assert prior["reason"] == "save_failed"
    _set_row(store, pending_buys=[_dca(), _buy("50", "2026-09-28")], pending_sells=[_sell()])
    save, missed = writer._journal._save, []

    def fail_after_sale(path, data):
        if len(missed) < failures and _done(store, CODE):
            missed.append(clock.now)
            raise OSError("虚构:回执写失败")
        return save(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(writer._journal, "_save", fail_after_sale)
        _advance(writer, clock, 60)
        assert _done(store, CODE) and missed
        _run_ticks(writer, clock, 3 / 60)
    _run_ticks(writer, clock, 2 / 60)
    assert len(missed) == failures
    item = _item("buy", "20260929")
    assert "save_failed" not in item.get("faults", {}) and item["next_at"] == prior["next_at"]
    writer = _restart(writer, clock, store, _next_day_nav)
    _run_ticks(writer, clock, 0.6)
    assert _done(store, CODE) and _item("buy", "20260929")["reason"] == "waiting_other_order"
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
    # 恢复事实只用一次。后来同一只基金写失败，从这一次重新计时。
    _set_row(store, pending_sells=[_sell(amount="5")])
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        _advance(writer, clock, 30)
        first = clock.now
        _run_ticks(writer, clock, 0.5)
    assert _item("sell")["faults"] == {"save_failed": first}
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"


def test_receipt_failure_after_funds_saved_is_scoped_to_owner_and_code(data_root, monkeypatch):
    """回执暂时写不进，随后另一个账户或基金提交待办，只能解除真写成的那一只。"""
    _seed_many()
    first, other = CODES[:2]
    alice = _store("alice", [_row(first, pending_sells=[_sell()]), _row(other, pending_sells=[_sell()])])
    bob = _store("bob", [_row(first, pending_sells=[_sell()])])
    clock = Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [alice, bob])
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
    start = clock.now
    assert len(_open_items()) == 3
    clock.now += 60
    save = writer._journal._save

    def missed(path, data):
        if _done(alice, first):
            raise OSError("虚构:待办暂时写不进")
        return save(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(writer._journal, "_save", missed)
        with pytest.raises(ow._Unregistered):
            writer._settle_code(first, only_owners={"alice"})
    assert _done(alice, first)
    with writer._fenced() as data:
        data["settle_tries"] += 1
    assert {(x["owner"], x["code"]): x["since"] for x in _open_items().values() if x.get("faults")} == {
        ("bob", first): start, ("alice", other): start}


@pytest.mark.parametrize("other", [False, True])
def test_a_successful_save_proves_the_save_step_recovered(data_root, monkeypatch, other):
    """定投存不进去、之后转为等别的订单:资金表恢复后，同一份表由另一笔成交写成过，保存故障就算核实恢复;没写成过不解除。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_buys=[_dca()])]), Clock("2026-10-13 08:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=_next_day_nav)
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
        _run_ticks(writer, clock, 0.55)
    _set_row(store, pending_buys=[_dca(), _buy("50", "2026-09-28")], **({"pending_sells": [_sell()]} if other else {}))
    _run_ticks(writer, clock, 1.1)
    assert _item("buy", "20260929")["reason"] == "waiting_other_order" and bool(store.load_funds_table().rows[0].get("history")) is other
    assert _readiness(monkeypatch, writer, clock)["status"] == ("ok" if other else "warning")


@pytest.mark.parametrize("order", [_buy("7", "2026-12-32"), {**_buy("7", "2026-10-12"), "fee_rate": "虚构"}])
@pytest.mark.parametrize("nth", [0, 1, 2])
def test_unwritable_journal_never_burns_the_retries(data_root, monkeypatch, order, nth):
    """待办从第几次写起写不进、资金表还能写:重试次数存了、退避没存，资金表的变化又触发重扫，坏单几分钟就会耗尽重试。
    每次结算前先真正写成一次待办，写不进就不动资金表。"""
    _seed(prev=_act())
    store, clock, writes = _store("alice", [_row(pending_buys=[order])]), Clock("2026-10-13 08:00"), []
    writer = _writer(clock, [], stores=lambda: [store])
    save = writer._journal._save

    def full(path, data):
        writes.append(1)
        return save(path, data) if len(writes) <= nth else _fail()

    writer._journal._save = full
    writer.tick()
    _run_ticks(writer, clock, 40 / 60)
    assert store.load_funds_table().rows[0]["pending_buys"][0]["retry_count"] == (1 if nth else 0)
    check = _readiness(monkeypatch, writer, clock)
    assert (check["status"], check["cause"], check["takeover"]) == ("warning", "journal_write_failing", "active")
    writer._journal._save = save
    _run_ticks(writer, clock, 0.4)
    (item,) = _open_items().values()                            # 写得进之后按梯度接着试，没有把次数一口气用完
    assert item["faults"]["order_error"] and store.load_funds_table().rows[0]["pending_buys"][0]["retry_count"] <= 5


def test_identical_damaged_entries_are_handled_together(data_root, monkeypatch):
    """两个相同的坏条目(都是 null)是同一个对象:一个在退避、又多出一个时一起处理，不会一直挂着、每拍空跑。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=[None])]), Clock("2026-10-13 08:00")
    writer = _writer(clock, [], stores=lambda: [store])
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
        _run_ticks(writer, clock, 53 / 60)
    _set_row(store, pending_sells=[None, None])
    _run_ticks(writer, clock, 1 / 60)
    row = store.load_funds_table().rows[0]
    assert "pending_sells" not in row and len(row["failed_pending"]) == 2 and not _open_items()


def test_damaged_orders_are_reported_even_without_an_official_nav(data_root, monkeypatch):
    """基金还没有任何官净、走不到结算:成交日读不出、队列读不懂照样登记故障，正常的订单只是在等。"""
    _save_cache({CODE: {"strategy": {"algo_id": "INDEX", "anchor": "sh000300"}}})
    row = _row(pending_buys=[_buy("7", "2026-12-32"), _buy("5")], pending_sells={"虚构": "损坏"})
    store, clock = _store("alice", [row]), Clock("2026-10-13 08:00")
    writer = _writer(clock, [], stores=lambda: [store])
    _run_ticks(writer, clock, 0.6)
    assert {item["order"].split("|", 2)[1]: (item["reason"], "faults" in item) for item in _open_items().values()} == {
        "invalid": ("order_error", True), "20261008": ("facts_unconfirmed", False)}
    assert len(_open_items()) == 3 and _readiness(monkeypatch, writer, clock)["status"] == "warning"
    assert store.load_funds_table().rows[0]["pending_buys"][0]["retry_count"] == 0


def test_legacy_buy_keeps_identity_while_queue_is_unreadable(data_root, monkeypatch):
    """升级时读不到原申购队列，不能把旧待办当成已撤销。读得到后再匹配新身份。"""
    clock = Clock("2026-10-13 09:00")
    _plant_legacy(clock, (1, 3, 300, False))
    _seed(prev=_act())
    store = _store("alice", [_row(pending_buys=None)])
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: (day, D("1")))
    writer.tick()
    item = _item("buy")
    assert "|None|" in item["order"] and item["faults"] == {"order_error": clock.now}
    _set_row(store, pending_buys=[_buy()])
    _advance(writer, clock, 30)
    restored = _item("buy")
    assert "|100|" in restored["order"] and "since" not in restored
    assert (restored["attempts"], restored["next_at"]) == (item["attempts"], item["next_at"])
    _run_ticks(writer, clock, 1.1)
    assert not _open_items() and len(store.load_funds_table().rows[0]["history"]) == 1
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("bad", [None, {}])
def test_dca_damage_without_any_nav(data_root, bad):
    _seed()
    row = _row(pending_buys=[_dca(), _buy("50")], dca_voided=bad)
    store, clock = _store("alice", [row]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    writer.tick()
    assert _item("buy", "20260929")["faults"] == {"order_error": clock.now}
    assert "faults" not in _item("buy", "20261008")


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("broken", [None, {}, {"虚构": 1}])
def test_invalid_queue_keeps_known_order_until_repaired(data_root, monkeypatch, side, broken):
    """显式空的坏容器也不能证明待办已撤销。修复后能继续按原身份成交一次。"""
    _seed(prev=_act())
    field = f"pending_{side}s"
    orders = [_sell()] if side == "sell" else [_buy("100", "2026-10-12")]
    store, clock = _store("alice", [_row(**{field: orders})]), Clock("2026-10-13 10:00")
    writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
    with monkeypatch.context() as patch:
        patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
        _run_ticks(writer, clock, 0.5)
    order = _item(side)["order"]
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _set_row(store, **{field: broken})
    clock.now += 30
    writer.tick()
    item = _item(side)
    assert item["order"] == order and item["faults"] == {"save_failed": first, "order_error": clock.now}
    writer = _restart(writer, clock, store, _next_day_nav)
    _run_ticks(writer, clock, 1 / 60)
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning" and _item(side)["since"] == first
    assert store.load_funds_table().rows[0][field] == broken
    _set_row(store, **{field: orders})
    _run_ticks(writer, clock, 1.1)
    assert not _open_items() and len(store.load_funds_table().rows[0]["history"]) == 1


@pytest.mark.parametrize("unbooked", [False, True])
@pytest.mark.parametrize("field,bad", [
    ("dca_accounted", None), ("dca_voided", ["坏日期"]),
    ("pending_buys", None), ("pending_buys", {"虚构": 1}), ("pending_sells", {}), ("pending_sells", {"虚构": 1}),
])
def test_repaired_order_data_recovers_without_confirmed_nav(data_root, monkeypatch, unbooked, field, bad):
    """首次官净没到或账本没核对上。修好资料的下一拍解除这一项，保留原单和等待时间。"""
    _seed(prev=_act(**PREV) if unbooked else None, ledger=False)
    side = "sell" if field == "pending_sells" else "buy"
    row = _row(**{f"pending_{side}s": [_sell() if side == "sell" else _dca("2026-10-12")]})
    store, clock = _store("alice", [row]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    writer.tick()
    order = _item(side)["order"]
    _set_row(store, **{field: bad})
    _advance(writer, clock, 30)
    first = clock.now
    _run_ticks(writer, clock, 0.6)
    assert _item(side)["faults"] == {"order_error": first}
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    due = _item(side)["next_at"]
    assert due > clock.now + 30
    writer = _restart(writer, clock, store, _next_day_nav)
    _set_row(store, **{field: row.get(field, [])})
    before = store.load_funds_table().rows
    _advance(writer, clock, 30)
    (item,) = _open_items().values()
    assert (item["order"], item["next_at"], item["reason"]) == (order, due, "facts_unconfirmed")
    assert "faults" not in item and "since" not in item
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
    _run_ticks(writer, clock, 3.6)
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"
    assert store.load_funds_table().rows == before and _item(side)["order"] == order


def test_damaged_queue_then_engine_block_keeps_the_alarm(data_root, monkeypatch):
    """先登记资料损坏，队列恢复时引擎又因流水损坏整行跳过。再丢失官净时仍须等引擎核实。"""
    _seed()
    store, clock = _store("alice", [_row(pending_sells=[_sell()])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    writer.tick()
    _set_row(store, pending_sells=None)
    _advance(writer, clock, 30)
    _run_ticks(writer, clock, 0.6)
    first = _item("sell")["since"]
    _seed(prev=_act())
    _set_row(store, pending_sells=[_sell()], history=None)
    _advance(writer, clock, 30)
    _seed()
    writer = _restart(writer, clock, store, _next_day_nav)
    _run_ticks(writer, clock, 1.1)
    assert _item("sell")["faults"] == {"order_error": first}
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _seed(prev=_act())
    _set_row(store, history=[])
    _run_ticks(writer, clock, 1.1)
    assert _done(store, CODE) and not _open_items()


@pytest.mark.parametrize("fault", ["history", "attempt", "save"])
def test_repaired_data_does_not_clear_unverified_engine_fault(data_root, monkeypatch, fault):
    """同一单先被引擎拦下、成交出错或存不进去，再遇到队列损坏。只修队列不能证明原故障已恢复。"""
    _seed(prev=_act())
    order = {**_sell(), "old_cost": "坏成本"} if fault == "attempt" else _sell()
    row = _row(pending_sells=[order], **({"history": None} if fault == "history" else {}))
    store, clock = _store("alice", [row]), Clock("2026-10-13 10:00")
    writer, first = _writer(clock, [], stores=lambda: [store]), clock.now
    with monkeypatch.context() as patch:
        if fault == "save":
            patch.setattr(UserStore, "save_funds", _fail)
        writer.tick()
    original = store.load_funds_table().rows[0]["pending_sells"]
    _seed()
    _set_row(store, pending_sells=None)
    _run_ticks(writer, clock, 0.6)
    assert "order_error" in _item("sell")["faults"]
    writer = _restart(writer, clock, store, _next_day_nav)
    _set_row(store, pending_sells=original)
    _run_ticks(writer, clock, 1.1)
    cause = "save_failed" if fault == "save" else "order_error"
    assert _item("sell")["faults"] == {cause: first}
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_known_queue_damage_before_first_nav(data_root, monkeypatch, side):
    """无官净时还走不到引擎，坏字典容器仍须在资金表变化那一拍登记。合法空队列才关闭。"""
    _seed()
    field = f"pending_{side}s"
    store = _store("alice", [_row(**{field: [_sell() if side == "sell" else _buy()]})])
    clock = Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    writer.tick()
    _run_ticks(writer, clock, 2)
    prior = _item(side)
    assert prior["reason"] == "facts_unconfirmed" and prior["next_at"] > clock.now + 1800
    _set_row(store, **{field: {"虚构": 1}})
    clock.now += 30
    writer.tick()
    item = _item(side)
    assert item["order"] == prior["order"] and item["faults"] == {"order_error": clock.now}
    assert item["next_at"] == clock.now + 60
    _run_ticks(writer, clock, 0.5)
    assert _readiness(monkeypatch, writer, clock)["status"] == "warning"
    _set_row(store, **{field: []})
    _run_ticks(writer, clock, 1 / 60)
    assert not _open_items() and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("empty", [None, {}, []])
def test_empty_queue_never_raises_an_alarm(data_root, monkeypatch, empty):
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_sells=empty, pending_buys=[_buy("5", "2026-10-12")])]), Clock("2026-10-13 10:00")
    writer = _writer(clock, [], stores=lambda: [store])
    _run_ticks(writer, clock, 0.7)
    assert len(store.load_funds_table().rows[0]["history"]) == 1 and not _open_items()
    assert _readiness(monkeypatch, writer, clock)["status"] == "ok"


def test_engine_reports_how_far_each_order_got(data_root, monkeypatch):
    _seed(prev=_act())
    engine, trace, seen = ow.LiveMonitorEngine(), {}, {}
    buys = {"held": _dca(), "waiting": _buy("50", "2026-09-28"), "closed": _buy("5", "2026-10-12"),
            "failed": _buy("6", "2026-12-32"), "archived": {**_buy("7", None), "retry_count": 9},
            "skipped": _buy("8", "2026-10-12")}
    store = _store("alice", [_row(pending_buys=list(buys.values())), _row("000002", dca_voided=7, pending_buys=[_dca()]),
                             _row("000003", history=7, pending_buys=[_buy("5", "2026-10-12")])])
    _save_cache({code: {"strategy": {}, "actual": _act()} for code in (CODE, "000002", "000003")})

    def skip(fresh):
        seen["rows"] = [list(row["pending_buys"]) for row in fresh]
        return {id(seen["rows"][0][-1])}

    view = config.load_cache_view((CODE, "000002", "000003"))
    exact = {(code, "20260929"): ("20260930", D("1.0")) for code in (CODE, "000002")}
    monkeypatch.setattr(UserStore, "save_funds", _fail)
    outcome = engine.settle_codes(store, {CODE, "000002", "000003"}, view, exact, skip_orders=skip, trace=trace)
    assert outcome.status == "save_failed"
    first, blocked, untouched = seen["rows"]
    assert [trace[id(entry)] for entry in first] == [*list(buys)[:-1], "waiting"]
    assert trace[id(blocked[0])] == "blocked" and id(untouched[0]) not in trace


@pytest.mark.parametrize("damage", [{"history": 7}, {"pending_buys": {"虚构": "损坏"}}, {"dca_accounted": None}])
def test_damage_during_hourly_waiting_is_noticed_at_once(data_root, monkeypatch, damage):
    """正常等净值已退到每小时一次，这时资料才损坏:资金表一变就登记故障、从头按梯度重试，半小时后告警，不用等到下一个整点。"""
    _seed(prev=_act())
    store, clock = _store("alice", [_row(pending_buys=[_dca()])]), Clock("2026-10-13 06:00")
    writer = _writer(clock, [], stores=lambda: [store], fetch_settle_nav=lambda code, day: None)
    _run_ticks(writer, clock, 3)
    assert _item("buy")["next_at"] - clock.now > 1800 and "faults" not in _item("buy")
    good = store.load_funds_table().rows[0]
    _set_row(store, **damage)
    clock.now += 31
    writer.tick()
    item = _item("buy")
    assert (item["faults"], item["next_at"]) == ({"order_error": clock.now}, clock.now + 60)
    _run_ticks(writer, clock, 0.51)
    assert _item("buy")["ladder_attempts"] == 5 and _readiness(monkeypatch, writer, clock)["status"] == "warning"
    with store.lock:
        store.save_funds([good])
    _run_ticks(writer, clock, 1.1)
    assert _item("buy")["reason"] == "nav_missing" and _readiness(monkeypatch, writer, clock)["status"] == "ok"


@pytest.mark.parametrize("day", ["2026-12-32", "2026-10-12"])
def test_unencodable_order_text_never_halts_the_writer(data_root, monkeypatch, day):
    """手改文件带进来存不成 UTF-8 的字符:成交日正常就照常成交;读不出时整份资金表都存不回去，各自登记故障、告警，写者不停写。"""
    _seed_many()
    store, clock = _store("alice", _pending_rows()), Clock("2026-10-13 08:00")
    text = json.dumps(json.loads(store.funds_file.read_text(encoding="utf-8")))
    store.funds_file.write_text(text.replace('"sell_date": "2026-10-12"', f'"sell_date": "{day}", "submitted_at": "\\ud800"', 1))
    assert store.load_funds_table().rows[0]["pending_sells"][0]["submitted_at"] == "\ud800"
    writer = _writer(clock, [], stores=lambda: [store])
    _run_ticks(writer, clock, 0.6)
    fine = day == "2026-10-12"
    assert writer.available() and [_done(store, code) for code in CODES] == [fine] * 3
    assert sorted("ud800" in item["order"] for item in _open_items().values()) == ([] if fine else [False, False, True])
    assert _readiness(monkeypatch, writer, clock)["status"] == ("ok" if fine else "warning")

"""DCA 锚快照并发守门：全部文件写入 pytest 临时目录。"""
import json
import threading
from copy import deepcopy
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import anchor_overrides, quant_cache_store
from scripts import dca_reconcile as dca
from web.decimal_utils import D


class MemoryStore:
    """内存持仓，锁序与 UserStore 一致，保存次数可观测。"""

    username = "isolated"

    def __init__(self, row):
        self.rows = [deepcopy(row)]
        self.lock = threading.RLock()
        self.saved = 0

    def load_funds(self):
        return deepcopy(self.rows)

    def save_funds(self, rows):
        self.rows = deepcopy(rows)
        self.saved += 1


def row(code="005052"):
    """有游标、零持仓的日定投。"""
    return {
        "code": code, "name": "摩根标普港股通低波红利指数A",
        "shares": D("0"), "cost": D("0"), "total_cost": D("0"),
        "history": [], "pending_buys": [], "created": "2026-07-01",
        "dca_last": "2026-07-27", "dca": {"amount": "100", "freq": "daily"},
    }


def write_v6(cache_file: Path, code: str, anchor: str):
    """创建真实 v6 manifest 与 entry5.1 原件。"""
    root = quant_cache_store.directory(cache_file)
    entries = root / "entries"
    entries.mkdir(parents=True, exist_ok=True)
    (root / "_manifest.json").write_text(json.dumps({
        "layout": 6, "entry_schema": quant_cache_store.ENTRY_SCHEMA,
        "tombstones": {},
    }))
    quant_cache_store.entry_path(cache_file, code).write_text(json.dumps({
        "version": 1, "entry": {"strategy": {"anchor": anchor}},
    }))


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    """缓存、覆盖、锁文件均落在临时目录。"""
    monkeypatch.setattr(dca.config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(dca.config, "CACHE_FILE", tmp_path / "quant_engine_cache.json")
    monkeypatch.setattr(dca, "today_bjt", lambda: date(2026, 7, 29))
    monkeypatch.setattr(
        dca, "_fetch_nav_records", lambda code, start, end: [
            {"date": "2026-07-27", "dwjz": D("2")},
            {"date": "2026-07-28", "dwjz": D("2")},
            {"date": "2026-07-29", "dwjz": D("2")},
        ],
    )
    return tmp_path


def execute(store):
    """运行一次写入模式，便于线程调用。"""
    return dca._process_user(
        store, SimpleNamespace(execute=True, code=None, user=None))


def test_reads_real_v6_manifest_and_entry(isolated):
    """不 mock 缓存入口，确认真实分片布局能读出执行锚。"""
    write_v6(dca.config.CACHE_FILE, "005052", "sh513630")
    assert dca._effective_anchors([row()]) == {"005052": "sh513630"}


def test_real_mixed_layout_is_rejected_as_read_failure(isolated):
    """旧单文件与 v6 同在时拒绝混读，诊断不误称普通并发变化。"""
    write_v6(dca.config.CACHE_FILE, "005052", "sh513630")
    dca.config.CACHE_FILE.write_text(json.dumps({"005052": {"strategy": {"anchor": "usINX"}}}))
    with pytest.raises(RuntimeError, match="缓存读取失败"):
        dca._effective_anchors([row()])


@pytest.mark.parametrize(
    ("old_anchor", "new_anchor", "change_during_nav"),
    [
        ("sh513630", "usINX", True),
        ("usINX", "sh513630", False),
    ],
)
def test_anchor_changed_between_plan_and_execute_skips_without_cursor(
    isolated, monkeypatch, capsys, old_anchor, new_anchor, change_during_nav,
):
    """双向换锚都丢弃旧市场计划，不写 history/pending，也不推进游标。"""
    write_v6(dca.config.CACHE_FILE, "005052", old_anchor)
    store = MemoryStore(row())
    changed = [False]

    def change():
        if not changed[0]:
            anchor_overrides.set_override("005052", {"anchor": new_anchor})
            changed[0] = True

    if change_during_nav:
        def fetch(code, start, end):
            change()
            return [
                {"date": "2026-07-27", "dwjz": D("2")},
                {"date": "2026-07-28", "dwjz": D("2")},
                {"date": "2026-07-29", "dwjz": D("2")},
            ]
        monkeypatch.setattr(dca, "_fetch_nav_records", fetch)
    else:
        class ChangeBeforeStoreLock:
            def __enter__(self):
                change()
                return self

            def __exit__(self, *exc):
                return False
        store.lock = ChangeBeforeStoreLock()
    before = deepcopy(store.rows)
    assert execute(store) == 1
    assert changed[0]
    assert store.saved == 0
    assert store.rows == before
    assert "锚或市场身份在计划后变化" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("old_name", "new_name", "change_during_nav"),
    [
        ("摩根标普港股通低波红利指数A", "某某标普石油基金", True),
        ("某某标普石油基金", "摩根标普港股通低波红利指数A", False),
    ],
)
def test_name_change_alone_changes_market_and_skips(
    isolated, monkeypatch, old_name, new_name, change_during_nav,
):
    """同一 sh513630 锚下，普通用户改名使日间例外与隔夜名称双向切换。"""
    write_v6(dca.config.CACHE_FILE, "005052", "sh513630")
    initial = row()
    initial["name"] = old_name
    store = MemoryStore(initial)
    if change_during_nav:
        def fetch(code, start, end):
            with store.lock:
                store.rows[0]["name"] = new_name
            return [
                {"date": "2026-07-27", "dwjz": D("2")},
                {"date": "2026-07-28", "dwjz": D("2")},
                {"date": "2026-07-29", "dwjz": D("2")},
            ]
        monkeypatch.setattr(dca, "_fetch_nav_records", fetch)
    else:
        inner = store.lock

        class ChangedNameLock:
            def __enter__(self):
                inner.acquire()
                store.rows[0]["name"] = new_name
                return self

            def __exit__(self, *exc):
                inner.release()
                return False
        store.lock = ChangedNameLock()
    assert execute(store) == 1
    assert store.saved == 0
    current = store.rows[0]
    assert current["name"] == new_name
    assert current["dca_last"] == "2026-07-27"
    assert current["history"] == []
    assert current["pending_buys"] == []
    assert dca._effective_anchors([current]) == {"005052": "sh513630"}


def test_quant_strategy_changed_during_nav_fetch_skips(isolated, monkeypatch):
    """monitor 式 cache 提交落在抓净值窗口时，旧市场计划不能进资金账。"""
    write_v6(dca.config.CACHE_FILE, "005052", "sh513630")
    store = MemoryStore(row())

    def fetch(code, start, end):
        dca.config.save_cache({"005052": {"strategy": {"anchor": "usINX"}}})
        return [
            {"date": "2026-07-27", "dwjz": D("2")},
            {"date": "2026-07-28", "dwjz": D("2")},
            {"date": "2026-07-29", "dwjz": D("2")},
        ]

    monkeypatch.setattr(dca, "_fetch_nav_records", fetch)
    before = deepcopy(store.rows)
    assert execute(store) == 1
    assert store.rows == before
    assert store.saved == 0
    assert dca._effective_anchors([row()]) == {"005052": "usINX"}


def test_cache_and_override_writers_wait_until_dca_saves(isolated, monkeypatch):
    """锁内复核至保存期间，真实缓存与覆盖写者均不能插队。"""
    write_v6(dca.config.CACHE_FILE, "005052", "sh513630")
    store = MemoryStore(row())
    entered, release = threading.Event(), threading.Event()
    real_compute = dca.compute_planned
    calls = [0]

    def paused_compute(*args, **kwargs):
        calls[0] += 1
        if calls[0] == 2:
            entered.set()
            assert release.wait(3)
        return real_compute(*args, **kwargs)

    monkeypatch.setattr(dca, "compute_planned", paused_compute)
    results, errors = [], []

    def dca_run():
        try:
            results.append(execute(store))
        except Exception as exc:
            errors.append(exc)

    reconciler = threading.Thread(target=dca_run, name="dca")
    reconciler.start()
    assert entered.wait(3)
    started = [threading.Event(), threading.Event()]
    completed = [threading.Event(), threading.Event()]

    def cache_writer():
        started[0].set()
        try:
            dca.config.save_cache({"005052": {"strategy": {"anchor": "usINX"}}})
        except Exception as exc:
            errors.append(exc)
        finally:
            completed[0].set()

    def override_writer():
        started[1].set()
        try:
            anchor_overrides.set_override("005052", {"anchor": "usINX"})
        except Exception as exc:
            errors.append(exc)
        finally:
            completed[1].set()

    writers = [threading.Thread(target=cache_writer), threading.Thread(target=override_writer)]
    try:
        for writer in writers:
            writer.start()
        assert all(event.wait(3) for event in started)
        assert not completed[0].wait(0.1)
        assert not completed[1].wait(0.1)
    finally:
        release.set()
        reconciler.join(3)
        for writer in writers:
            writer.join(3)
    assert not reconciler.is_alive()
    assert all(not writer.is_alive() for writer in writers)
    assert not errors
    assert results == [0]
    assert store.saved == 1
    assert [entry["date"] for entry in store.rows[0]["history"]] == [
        "2026-07-28", "2026-07-29"]


def test_admin_store_then_override_has_no_lock_inversion(isolated):
    """管理员持用户锁时可拿覆盖锁；DCA 等用户锁不应先拿覆盖锁。"""
    write_v6(dca.config.CACHE_FILE, "005052", "usINX")
    store = MemoryStore(row())
    admin_holds = threading.Event()
    dca_waits_store = threading.Event()
    errors, results = [], []

    class ObservedLock:
        def __enter__(self):
            if threading.current_thread().name == "dca":
                dca_waits_store.set()
            store_inner.acquire()
            return self

        def __exit__(self, *exc):
            store_inner.release()
            return False

    store_inner = threading.RLock()
    store.lock = ObservedLock()

    def admin_run():
        try:
            with store.lock:
                admin_holds.set()
                assert dca_waits_store.wait(3)
                anchor_overrides.set_override("005052", {"anchor": "sh513630"})
        except Exception as exc:
            errors.append(exc)

    def dca_run():
        try:
            results.append(execute(store))
        except Exception as exc:
            errors.append(exc)

    admin = threading.Thread(target=admin_run, name="admin")
    reconciler = threading.Thread(target=dca_run, name="dca")
    admin.start()
    assert admin_holds.wait(3)
    reconciler.start()
    admin.join(3)
    reconciler.join(3)
    assert not admin.is_alive() and not reconciler.is_alive()
    assert not errors
    assert results == [1]
    assert store.saved == 0

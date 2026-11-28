"""v1.10.12:结算写盘监听(`core.engine.monitor.observe_funds_writes`)的契约。

- `_try_settle_pending` 只在 `save_funds` **成功**之后回调一次;保存失败不回调;
- 无监听者零开销;监听者抛异常不影响结算;
- 退出 `with` 后监听者解除(不会串到下一次调用)。
"""
from decimal import Decimal as D

from core.engine import monitor as monitor_mod
from core.engine.monitor import LiveMonitorEngine, observe_funds_writes
import pytest
from tests.store_helpers import FakeStore

# ── v1.10.18 T57:业务链 store 必传。本模块用内存 FakeStore,每个测试刷新一份。
STORE = FakeStore()


@pytest.fixture(autouse=True)
def _fresh_store():
    global STORE
    STORE = FakeStore()


def _legacy_pending_fixture(monkeypatch, *, save=lambda fl: None):
    """legacy `pending_sell` 单值 → 迁移即 dirty=True → 触发 save_funds(与既有 codex P2 用例同法)。"""
    legacy_entry = {"sell_date": "2099-12-31", "sell_shares": "5", "old_cost": "1.0"}
    item = {"code": "C9", "name": "listener", "pending_sell": dict(legacy_entry)}
    monkeypatch.setattr(STORE, "load_funds",
                        lambda: [{"code": "C9", "name": "listener", "pending_sell": dict(legacy_entry)}])
    monkeypatch.setattr(STORE, "save_funds", save)
    cache = {"C9": {"actual": {"date": "2099-12-30", "base_nav": D("1.0"), "nav": D("1.0"), "rate": 0.0}}}
    return [item], cache


def test_listener_phases_fire_around_a_successful_save(monkeypatch):
    calls = []
    fund_list, cache = _legacy_pending_fixture(monkeypatch, save=lambda fl: calls.append("save"))
    with observe_funds_writes(lambda: calls.append("after"), before_write=lambda: calls.append("before")):
        LiveMonitorEngine()._try_settle_pending(fund_list, cache, store=STORE)
    assert calls == ["before", "save", "after"]
    # with 退出后解除:再结算一次两个阶段都不再回调
    fund_list, cache = _legacy_pending_fixture(monkeypatch, save=lambda fl: calls.append("save2"))
    LiveMonitorEngine()._try_settle_pending(fund_list, cache, store=STORE)
    assert calls == ["before", "save", "after", "save2"]


def test_listener_not_called_when_save_fails(monkeypatch):
    def broken(fl):
        raise OSError("disk full")

    fund_list, cache = _legacy_pending_fixture(monkeypatch, save=broken)
    calls = []
    with observe_funds_writes(lambda: calls.append("after"), before_write=lambda: calls.append("before")):
        assert LiveMonitorEngine()._try_settle_pending(fund_list, cache, store=STORE) == []
    assert calls == ["before"]                      # 写前已通知,写后不通知


def test_listener_error_does_not_break_settlement(monkeypatch):
    saved = []
    fund_list, cache = _legacy_pending_fixture(monkeypatch, save=lambda fl: saved.append(1))

    def boom():
        raise RuntimeError("listener bug")

    with observe_funds_writes(boom):
        LiveMonitorEngine()._try_settle_pending(fund_list, cache, store=STORE)
    assert saved == [1]
    assert "pending_sell" not in fund_list[0]      # merge 仍完成


def test_no_listener_is_a_noop():
    monitor_mod.note_funds_writing()                # 不抛、零副作用
    monitor_mod.note_funds_written()


def test_before_phase_is_optional(monkeypatch):
    fund_list, cache = _legacy_pending_fixture(monkeypatch)
    calls = []
    with observe_funds_writes(lambda: calls.append("after")):
        LiveMonitorEngine()._try_settle_pending(fund_list, cache, store=STORE)
    assert calls == ["after"]

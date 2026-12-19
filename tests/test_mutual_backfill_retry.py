"""本币因子长历史的每日额度与重启续接。临时实例不发网络请求。"""
from datetime import date, timedelta

import pytest

from core.candidate_lab import contract, local_backfill
from core.candidate_lab import overseas as ov
from core.candidate_lab.store import LabStore, StoreError
from scripts import candidate_lab_ov as job

DAY = date(2026, 11, 12)


def _repair(monkeypatch, tmp_path, *, count, market="us"):
    lab = ov.LABS[market]
    codes = sorted(ov.US_ETF if market == "us" else ov.HK_INDEX)[:count]
    old = job._span(DAY, contract.TRAIN_MIN_ROWS)
    history = {code: dict.fromkeys(old, 1.0) for code in codes}
    calls = {"recent": [], "long": [], "succeeds": set(), "crash": False, "history": history}

    def fill(session, lab, history, group, last_due, nav_days, today, *, local_only, **options):
        if local_only:
            calls["long"].append(list(group))
            assert nav_days == job.BACKFILL_DAYS
            if calls["crash"]:
                raise OSError("请求中断")
            for code in calls["succeeds"].intersection(group):
                history["local:" + code] = dict.fromkeys(old, 1.5)
        else:
            calls["recent"].append(list(group))
            assert nav_days == job.REPAIR_NAV_DAYS
        failed = {code: "fetch_failed" for code in group if local_only and code not in calls["succeeds"]}
        return {"failed": failed, "partial": {}, "reference_requests": 0, "written": 0, "removed": 0}

    monkeypatch.setattr(job, "_fill_factor_history", fill)
    monkeypatch.setattr(job, "fetch_mid", lambda *a, **k: ({}, None))

    def run(offset):
        store = LabStore(tmp_path, lab.store_name)
        with store.job_lock():
            return job._repair_factor_history(
                None, lab, history, codes, DAY, DAY + timedelta(days=offset), {}, None, store=store, include_local=True)

    return run, calls, codes


def test_restart_caps_requests_rotates_failed_names_and_restores_success(tmp_path, monkeypatch):
    run, calls, codes = _repair(monkeypatch, tmp_path, count=6)
    first = run(0)
    assert first["local_backfill"] == codes[:4] and first["local_deferred"] == codes[4:]
    assert set(first["failed_codes"]) == set(codes[:4])
    assert not run(0)["local_backfill"]
    assert len(calls["long"]) == 1
    calls["succeeds"].update(codes[4:])
    second = run(1)
    assert second["local_backfill"] == codes[4:] + codes[:2]
    assert second["local_retry_after"] == dict.fromkeys(codes[:2], "2026-11-15")
    assert not run(1)["local_backfill"]
    assert run(2)["local_backfill"] == codes[2:4]
    calls["succeeds"].update(codes)
    assert run(3)["local_backfill"] == codes[:2]
    assert run(4)["local_backfill"] == codes[2:4]
    assert run(5)["local_backfill"] == []
    assert not LabStore(tmp_path, ov.LABS["us"].store_name).load_local_backfill()["retry"]
    assert calls["recent"] == [codes] * 8


def test_reserved_before_first_request_clock_rollback_and_market_isolation(tmp_path, monkeypatch):
    run, calls, codes = _repair(monkeypatch, tmp_path, count=6)
    calls["crash"] = True
    with pytest.raises(OSError, match="请求中断"):
        run(0)
    assert run(0)["local_used"] == codes[:4]
    assert run(-1)["local_backfill"] == []
    assert len(calls["long"]) == 1
    other_run, _, other_codes = _repair(monkeypatch, tmp_path, count=2, market="hk")
    assert other_codes and other_run(0)["local_backfill"] == other_codes


def test_three_empty_fetches_stop_until_new_local_date_or_explicit_backfill(tmp_path, monkeypatch):
    run, calls, codes = _repair(monkeypatch, tmp_path, count=2)
    assert run(0)["local_backfill"] == run(1)["local_backfill"] == codes
    assert run(2)["local_backfill"] == []
    assert run(3)["local_stopped"] == codes
    for offset in (4, 12, 50):
        report = run(offset)
        assert report["local_stopped"] == codes and not report["local_deferred"]
        assert not report["local_backfill"]
    assert len(calls["long"]) == 3 and len(calls["recent"]) == 7
    calls["history"]["local:" + codes[0]] = {"2026-12-30": 0.0}
    calls["history"]["local:" + codes[1]] = {"2026-12-30": None}
    report = run(51)
    assert report["local_backfill"] == codes[:1] and report["local_stopped"] == codes[1:]
    store = LabStore(tmp_path, ov.LABS["us"].store_name)
    state = store.load_local_backfill()
    local_backfill.forget(state, codes)
    store.save_local_backfill(state)
    assert run(51)["local_backfill"] == codes[1:]


def test_partial_long_fetch_resets_failures_without_resetting_daily_budget():
    code = "usNDX"
    waiting = {code: set()}
    _, first = local_backfill.reserve(None, waiting, DAY, 1)
    selected, second = local_backfill.reserve(first, waiting, DAY + timedelta(days=1), 1)
    local_backfill.settle(second, {"local:" + code: {"2026-11-10": 0.1}}, waiting, selected)
    assert second["used"] == [code] and not second["retry"]
    assert not local_backfill.reserve(second, waiting, DAY + timedelta(days=1), 1)[0]


def test_new_listings_only_grow_at_the_right_edge_and_release_quota(tmp_path, monkeypatch):
    run, calls, codes = _repair(monkeypatch, tmp_path, count=1)
    code, = codes
    local = calls["history"]["local:" + code] = {}
    # 模拟每晚近期重算添加当日行情，重启后仍应只发三次长请求。
    days = job._span(DAY, contract.TRAIN_MIN_ROWS)[1:]
    for offset, day in enumerate(days):
        local[day] = 0.0
        report = run(offset)
        assert report["local_backfill"] == (codes if offset in (0, 1, 3) else [])
        if 3 <= offset < len(days) - 1:
            assert report["local_stopped"] == codes
    assert len(calls["long"]) == 3
    assert not report["local_deferred"] and not report["local_stopped"]
    assert not LabStore(tmp_path, ov.LABS["us"].store_name).load_local_backfill()["stopped"]


def test_filled_old_gap_reopens_only_that_factor_after_restart(tmp_path, monkeypatch):
    run, calls, codes = _repair(monkeypatch, tmp_path, count=2)
    for code in codes:
        calls["history"]["local:" + code] = {"2026-11-06": 0, "2026-11-10": 1}
    for offset in (0, 1, 3):
        run(offset)
    calls["history"]["local:" + codes[0]]["2026-11-09"] = 0
    calls["history"]["local:" + codes[1]]["2026-11-11"] = 1
    report = run(4)
    assert report["local_backfill"] == codes[:1] and report["local_stopped"] == codes[1:]


def test_long_request_returning_only_new_quotes_does_not_reset_failures():
    code = "usNDX"
    days = job._span(DAY, 4)
    history = {"local:" + code: {days[0]: 0.1}}
    state = None
    for index, offset in enumerate((0, 1, 3), start=1):
        waiting = {code: local_backfill.usable_days(history, code)}
        selected, state = local_backfill.reserve(state, waiting, DAY + timedelta(days=offset), 1)
        assert selected == [code]
        history["local:" + code][days[index]] = 0.1
        assert not local_backfill.settle(state, history, waiting, selected)
    assert code in state["stopped"]
    waiting = {code: local_backfill.usable_days(history, code)}
    assert not local_backfill.reserve(state, waiting, DAY + timedelta(days=4), 1)[0]


@pytest.mark.parametrize("content", [
    "{", '{"schema":1,"day":"bad","used":[],"retry":{}}',
    '{"schema":true,"day":"2026-11-12","used":[],"retry":{},"stopped":{}}',
    pytest.param("[" * 5000, id="too-deep"),
])
def test_broken_quota_is_not_replaced(tmp_path, monkeypatch, content):
    run, calls, codes = _repair(monkeypatch, tmp_path, count=6)
    store = LabStore(tmp_path, ov.LABS["us"].store_name)
    store.root.mkdir(parents=True)
    store.local_backfill_path.write_text(content)
    with pytest.raises(StoreError, match="本币回填"):
        store.load_local_backfill()
    for _ in range(2):
        report = run(0)
        assert report["local_backfill_error"] == "quota_unreadable"
        assert report["local_deferred"] == codes and report["local_backfill"] == []
        assert "local_used" not in report
    assert not calls["long"] and calls["recent"] == [codes, codes]
    assert store.local_backfill_path.read_text() == content
    # 恢复原额度后只取当天剩余的一只。
    store.save_local_backfill({"schema": 1, "day": DAY.isoformat(), "used": codes[:3], "retry": {}, "stopped": {}})
    assert run(0)["local_backfill"] == codes[3:4]


@pytest.mark.parametrize("stage", ["reserve", "settle"])
def test_quota_write_failure_does_not_spend_an_unreserved_slot(tmp_path, monkeypatch, stage):
    run, calls, codes = _repair(monkeypatch, tmp_path, count=4)
    calls["succeeds"].update(codes)
    original = LabStore.save_local_backfill

    def failed(store, state):
        if bool(state["retry"]) == (stage == "reserve"):
            raise OSError("模拟落盘中断")
        original(store, state)

    monkeypatch.setattr(LabStore, "save_local_backfill", failed)
    report = run(0)
    assert report["local_backfill_error"] == f"quota_{stage}_failed"
    assert report["local_backfill"] == ([] if stage == "reserve" else codes)
    assert calls["long"] == ([] if stage == "reserve" else [codes])
    monkeypatch.setattr(LabStore, "save_local_backfill", original)
    again = run(0)
    assert again["local_used"] == codes and len(calls["long"]) == 1
    assert not LabStore(tmp_path, ov.LABS["us"].store_name).load_local_backfill()["retry"]

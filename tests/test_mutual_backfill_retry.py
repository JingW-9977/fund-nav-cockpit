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


@pytest.mark.parametrize("content", ["{", '{"schema":1,"day":"bad","used":[],"retry":{}}'])
def test_broken_quota_is_not_replaced(tmp_path, monkeypatch, content):
    run, calls, _ = _repair(monkeypatch, tmp_path, count=6)
    store = LabStore(tmp_path, ov.LABS["us"].store_name)
    store.root.mkdir(parents=True)
    store.local_backfill_path.write_text(content)
    with pytest.raises(StoreError, match="本币回填"):
        run(0)
    assert not calls["long"]
    assert store.local_backfill_path.read_text() == content

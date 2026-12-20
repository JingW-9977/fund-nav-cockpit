"""官净流写权模式的持久待办(`core/engine/official_write_journal.py`)。全部离线,数据根指到 tmp。"""
import json
from datetime import datetime

import pytest

from core import config
from core.engine import official_write_journal as owj
from core.timeutil import BJT


def _wall(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=BJT).timestamp()


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    return owj.Journal()


ACT = {"date": "2026-10-12", "nav": "1.1000", "rate": 0.5, "base_nav": "1.0945", "base_date": "2026-10-09"}
PRIOR = {"date": "2026-10-09", "nav": "1.0945", "rate": 0.1}


def test_claim_fences_older_generation(journal):
    first = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    second = journal.claim(pid=2, now=_wall("2026-10-12 09:01"))
    assert second == first + 1
    with pytest.raises(owj.StaleWriter):
        journal.open_task(first, code="000001", nav_date="2026-10-12", act=ACT, prior=PRIOR,
                          eligible_at=_wall("2026-10-12 21:00"))
    # 上一代没有正常收尾,新一代登记时只记缺口。
    gaps = journal.read()["gaps"]
    assert [g["kind"] for g in gaps] == ["writer_unclean_exit"] and gaps[0]["gen"] == first


def test_release_then_new_claim_has_no_gap(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    assert journal.release(gen, now=_wall("2026-10-12 10:00"))
    assert not journal.release(gen, now=_wall("2026-10-12 10:01"))
    with pytest.raises(owj.StaleWriter):
        journal.note_gap(gen, {"kind": "x"})
    journal.claim(pid=2, now=_wall("2026-10-12 11:00"))
    assert journal.read()["gaps"] == []


def test_open_task_is_idempotent_and_keeps_first_eligible_time(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    first = journal.open_task(gen, code="000001", nav_date="2026-10-12", act=ACT, prior=PRIOR,
                              eligible_at=_wall("2026-10-12 23:32"), accounts=["b", "a", "a"])
    again = journal.open_task(gen, code="000001", nav_date="2026-10-12", act=ACT, prior=PRIOR,
                              eligible_at=_wall("2026-10-13 00:05"))
    assert again["id"] == first["id"]
    assert again["eligible_day"] == "2026-10-12" and again["accounts"] == ["a", "b"]
    assert [t["id"] for t in owj.Journal.open_tasks(journal.read())] == [first["id"]]


def test_same_day_correction_and_revert_are_distinct_events(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    fixed = dict(ACT, nav="1.1010")
    a = journal.open_task(gen, code="000001", nav_date="2026-10-12", act=ACT, prior=PRIOR,
                          eligible_at=_wall("2026-10-12 21:00"))
    b = journal.open_task(gen, code="000001", nav_date="2026-10-12", act=fixed, prior=ACT,
                          eligible_at=_wall("2026-10-12 22:00"))
    c = journal.open_task(gen, code="000001", nav_date="2026-10-12", act=ACT, prior=fixed,
                          eligible_at=_wall("2026-10-12 23:00"))
    assert len({a["id"], b["id"], c["id"]}) == 3


def test_steps_resume_after_restart(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    task = journal.open_task(gen, code="000001", nav_date="2026-10-12", act=ACT, prior=PRIOR,
                             eligible_at=_wall("2026-10-12 21:00"))
    journal.mark_step(gen, task["id"], "actual", now=_wall("2026-10-12 21:00"))
    journal.mark_step(gen, task["id"], "ledger", now=_wall("2026-10-12 21:00"))
    journal.mark_step(gen, task["id"], "settle", None, now=_wall("2026-10-12 21:01"), error="nav_missing")
    # 模拟换进程:新一代从盘上读出未完成事件,只缺 settle / pair / notify。
    fresh = owj.Journal()
    gen2 = fresh.claim(pid=2, now=_wall("2026-10-12 21:05"))
    (open_task,) = owj.Journal.open_tasks(fresh.read())
    assert open_task["steps"] == {"actual": "done", "ledger": "done", "settle": None, "pair": None, "notify": None}
    assert open_task["attempts"] == 1 and open_task["last_error"] == "nav_missing"
    for step in ("settle", "pair", "notify"):
        fresh.mark_step(gen2, open_task["id"], step, now=_wall("2026-10-12 21:06"))
    assert owj.Journal.open_tasks(fresh.read()) == []


def test_unreadable_file_is_kept_and_blocks_writes(journal, tmp_path):
    path = tmp_path / owj.FILE_NAME
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(owj.JournalUnreadable):
        journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    assert path.read_text(encoding="utf-8") == "{broken"
    path.write_text(json.dumps({"schema": 99}), encoding="utf-8")
    with pytest.raises(owj.JournalUnreadable):
        journal.read()


def test_failed_transaction_does_not_commit(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    before = journal.read()["version"]

    def boom(data):
        data["tasks"]["x"] = {}
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        journal.transact(gen, boom)
    after = journal.read()
    assert after["version"] == before and "x" not in after["tasks"]


def test_prune_keeps_open_tasks(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-01 09:00"))
    done = journal.open_task(gen, code="000001", nav_date="2026-10-01", act=ACT, prior=None,
                             eligible_at=_wall("2026-10-01 21:00"))
    for step in owj.STEPS:
        journal.mark_step(gen, done["id"], step, now=_wall("2026-10-01 21:00"))
    open_one = journal.open_task(gen, code="000002", nav_date="2026-10-01", act=ACT, prior=None,
                                 eligible_at=_wall("2026-10-01 21:00"))
    assert journal.prune(gen, now=_wall("2026-10-20 09:00")) == 1
    assert list(journal.read()["tasks"]) == [open_one["id"]]


def test_settle_ladder_resets_at_midnight_and_on_new_official_event():
    item = {}
    now = _wall("2026-10-12 21:00")
    delays = []
    for _ in range(7):
        owj.settle_item_failed(item, now, code_event_sig="s1", error="nav_missing")
        delays.append(item["next_at"] - now)
        now = item["next_at"]
    assert delays[:5] == [60.0, 120.0, 300.0, 900.0, 1800.0]
    assert delays[5] == 3600.0
    # 第 7 次:下一次时刻不越过北京零点。
    assert item["next_at"] <= _wall("2026-10-13 00:00")
    assert not owj.settle_item_due(item, item["last_try_at"] + 1, code_event_sig="s1")
    # 跨零点:当日梯度结束,立即到期,失败后梯度从 1 分钟重起。
    midnight = _wall("2026-10-13 00:00")
    assert owj.settle_item_due(item, midnight + 1, code_event_sig="s1")
    owj.settle_item_failed(item, midnight + 1, code_event_sig="s1", error="nav_missing")
    assert item["ladder_attempts"] == 1 and item["next_at"] - (midnight + 1) == 60.0
    # 新官净事件:立即到期,梯度重起。
    owj.settle_item_failed(item, midnight + 61, code_event_sig="s1", error="nav_missing")
    assert item["ladder_attempts"] == 2
    assert owj.settle_item_due(item, midnight + 62, code_event_sig="s2")
    owj.settle_item_failed(item, midnight + 62, code_event_sig="s2", error="nav_missing")
    assert item["ladder_attempts"] == 1 and item["attempts"] == 10
    item["done_at"] = midnight + 100
    assert not owj.settle_item_due(item, midnight + 10_000, code_event_sig="s3")

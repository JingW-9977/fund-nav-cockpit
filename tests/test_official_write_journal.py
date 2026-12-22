"""官净流写权模式的持久待办(`core/engine/official_write_journal.py`)。全部离线,数据根指到 tmp。"""
import json
from datetime import datetime
from decimal import Decimal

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


def _task(code="000001", seq=1, gen=1, steps=None, eligible="2026-10-12 21:00"):
    return {
        "code": code, "seq": seq, "nav_date": "2026-10-12", "act": {"date": "2026-10-12", "nav": "1.1"},
        "prior": None, "act_sig": owj.facts_sig({"date": "2026-10-12", "nav": "1.1"}),
        "prior_sig": owj.facts_sig(None), "eligible_at": _wall(eligible),
        "eligible_day": eligible[:10], "accounts": ["alice"], "shard": None,
        "steps": steps or {step: None for step in owj.STEPS}, "repair": False,
        "created_gen": gen, "updated_at": _wall(eligible), "attempts": 0, "last_error": None,
    }


def _add(journal, gen, task):
    def apply(data):
        tid = owj.task_id(task["code"], task["seq"])
        data["tasks"][tid] = task
        entry = data["codes"].setdefault(task["code"], {"seq": 0, "head": None, "trusted": None, "trusted_at": None})
        entry["seq"], entry["head"] = task["seq"], tid
        return tid
    return journal.transact(gen, apply)


def test_claim_fences_older_generation(journal):
    first = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    second = journal.claim(pid=2, now=_wall("2026-10-12 09:01"))
    assert second == first + 1
    with pytest.raises(owj.StaleWriter):
        with journal.fenced(first):
            pytest.fail("旧代不得进入围栏")
    gaps = journal.read()["gaps"]
    assert [g["kind"] for g in gaps] == ["writer_unclean_exit"] and gaps[0]["gen"] == first


def test_release_closes_fence_and_new_claim_has_no_gap(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    assert journal.release(gen, now=_wall("2026-10-12 10:00"))
    assert not journal.release(gen, now=_wall("2026-10-12 10:01"))
    with pytest.raises(owj.StaleWriter):
        journal.note_gap(gen, {"kind": "x"})
    journal.claim(pid=2, now=_wall("2026-10-12 11:00"))
    assert journal.read()["gaps"] == []


def test_fence_blocks_takeover_until_commit_finishes(journal):
    """接管取同一把锁:围栏内的业务提交与回执要么整段先于接管,要么被拒,不会穿插。"""
    import threading
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    order = []
    inside = threading.Event()
    release = threading.Event()

    def commit():
        with journal.fenced(gen) as data:
            inside.set()
            release.wait(5)
            order.append("commit")
            data["gaps"].append({"kind": "probe"})

    worker = threading.Thread(target=commit)
    worker.start()
    assert inside.wait(5)

    def takeover():
        journal.claim(pid=2, now=_wall("2026-10-12 09:01"))
        order.append("claim")

    taker = threading.Thread(target=takeover)
    taker.start()
    release.set()
    worker.join(5)
    taker.join(5)
    assert order == ["commit", "claim"]
    with pytest.raises(owj.StaleWriter):
        with journal.fenced(gen):
            pass


def test_failed_fence_block_does_not_commit(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    before = journal.read()["version"]
    with pytest.raises(RuntimeError):
        with journal.fenced(gen) as data:
            data["gaps"].append({"kind": "x"})
            raise RuntimeError("boom")
    after = journal.read()
    assert after["version"] == before and after["gaps"] == []


def test_unchanged_fence_block_does_not_rewrite(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    before = journal.read()["version"]
    with journal.fenced(gen):
        pass
    assert journal.read()["version"] == before


@pytest.mark.parametrize("mutate", [
    lambda d: d.pop("writer"),
    lambda d: d.update(settle_notify={"000001": "alice"}),
    lambda d: d.update(settle_notify={"000001": ["alice", None]}),
    lambda d: d.update(settle_notify={"": ["alice"]}),
    lambda d: d["writer"].pop("stopped_at"),
    lambda d: d["tasks"]["000001|1"].update(settling=[None]),
    lambda d: d["tasks"]["000001|1"].update(funds_changed="alice"),
    lambda d: d["codes"]["000001"].update(trusted_sig="stale"),
    lambda d: d.__setitem__("writer", None),
    lambda d: d["tasks"]["000001|1"]["act"].update(nav="9.999"),
    lambda d: d["tasks"]["000001|1"].update(prior={"date": "2026-10-09"}),
    lambda d: d["tasks"]["000001|1"].update(created_gen=2),
    lambda d: d["tasks"]["000001|1"].update(nav_date="2026-10-11"),
    lambda d: d["tasks"]["000001|1"].update(eligible_day="2026-10-11"),
    lambda d: d["tasks"]["000001|1"]["steps"].update(ledger="done"),
    lambda d: d["codes"]["000001"].update(head=None),
    lambda d: d["tasks"]["000001|1"].pop("steps"),
    lambda d: d["tasks"]["000001|1"]["steps"].pop("ledger"),
    lambda d: d["tasks"]["000001|1"]["steps"].__setitem__("ledger", "half"),
    lambda d: d["tasks"]["000001|1"].__setitem__("eligible_day", "2026-13-40"),
    lambda d: d["tasks"]["000001|1"].__setitem__("seq", 2),
    lambda d: d["codes"]["000001"].__setitem__("head", "000001|9"),
    lambda d: d["codes"].pop("000001"),
    lambda d: d["settle"].__setitem__("x", {"owner": "a"}),
    lambda d: d.__setitem__("writer", {"gen": "1"}),
    lambda d: d.__setitem__("schema", 1),
])
def test_corrupt_inner_structure_is_unreadable_and_kept(journal, tmp_path, mutate):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    _add(journal, gen, _task())
    path = tmp_path / owj.FILE_NAME
    data = json.loads(path.read_text(encoding="utf-8"))
    mutate(data)
    path.write_text(json.dumps(data), encoding="utf-8")
    original = path.read_text(encoding="utf-8")
    with pytest.raises(owj.JournalUnreadable):
        journal.read()
    with pytest.raises(owj.JournalUnreadable):
        journal.claim(pid=2, now=_wall("2026-10-12 09:05"))
    assert path.read_text(encoding="utf-8") == original


def test_unparsable_file_is_kept(journal, tmp_path):
    path = tmp_path / owj.FILE_NAME
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(owj.JournalUnreadable):
        journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    assert path.read_text(encoding="utf-8") == "{broken"


def test_head_and_open_task_helpers(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    _add(journal, gen, _task(seq=1))
    _add(journal, gen, _task(seq=2))
    data = journal.read()
    assert owj.head_task(data, "000001")["id"] == "000001|2"
    assert [t["id"] for t in owj.open_tasks(data, "000001")] == ["000001|1", "000001|2"]


def test_prune_keeps_heads_and_open_tasks(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-01 09:00"))
    done = {step: owj.STEP_DONE for step in owj.STEPS}
    _add(journal, gen, _task(seq=1, steps=dict(done), eligible="2026-10-01 21:00"))
    _add(journal, gen, _task(seq=2, steps=dict(done), eligible="2026-10-01 22:00"))
    _add(journal, gen, _task(code="000002", seq=1, eligible="2026-10-01 21:00"))
    assert journal.prune(gen, now=_wall("2026-10-20 09:00")) == 1
    assert sorted(journal.read()["tasks"]) == ["000001|2", "000002|1"]


@pytest.mark.parametrize("invalid", [{"order_data_only": "true"}, {"faults": {}}, {"attempted": ["order_error"]}])
def test_order_data_proof_cannot_override_an_engine_failure(journal, invalid):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    order = "buy|20261012|100|#1"
    key = owj.settle_item_id("alice", "999123", order)
    record = {"owner": "alice", "code": "999123", "trade_day": "20261012", "order": order,
              "faults": {"order_error": 1}, "since": 1}
    with journal.fenced(gen) as data:
        data["settle"][key] = record  # 旧记录没有来源标记，仍可读
    with pytest.raises(owj.JournalWriteInvalid), journal.fenced(gen) as data:
        data["settle"][key].update({"order_data_only": True, **invalid})
    assert journal.read()["settle"][key] == record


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
    assert item["next_at"] <= _wall("2026-10-13 00:00")
    assert not owj.settle_item_due(item, item["last_try_at"] + 1, code_event_sig="s1")
    midnight = _wall("2026-10-13 00:00")
    assert owj.settle_item_due(item, midnight + 1, code_event_sig="s1")
    owj.settle_item_failed(item, midnight + 1, code_event_sig="s1", error="nav_missing")
    assert item["ladder_attempts"] == 1 and item["next_at"] - (midnight + 1) == 60.0
    owj.settle_item_failed(item, midnight + 61, code_event_sig="s1", error="nav_missing")
    assert item["ladder_attempts"] == 2
    assert owj.settle_item_due(item, midnight + 62, code_event_sig="s2")
    owj.settle_item_failed(item, midnight + 62, code_event_sig="s2", error="nav_missing")
    assert item["ladder_attempts"] == 1 and item["attempts"] == 10
    item["done_at"] = midnight + 100
    assert not owj.settle_item_due(item, midnight + 10_000, code_event_sig="s3")


def test_stat_cannot_turn_existing_journal_into_empty(journal, monkeypatch):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    _add(journal, gen, _task())
    path = journal.path()
    real_exists = type(path).exists
    monkeypatch.setattr(type(path), "exists", lambda p: False if p == path else real_exists(p))
    assert journal.claim(pid=2, now=_wall("2026-10-12 09:05")) == gen + 1
    assert "000001|1" in journal.read()["tasks"]


def test_receipt_reuses_only_unchanged_records(journal, monkeypatch):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    for seq in range(1, 5):
        _add(journal, gen, _task(seq=seq))
    calls = []
    real = owj._validate_task

    def count(tid, *args, **kwargs):
        calls.append(tid)
        return real(tid, *args, **kwargs)

    monkeypatch.setattr(owj, "_validate_task", count)
    with journal.fenced(gen) as data:
        data["tasks"]["000001|4"]["steps"]["actual"] = "done"
    snapshot = journal.read()
    snapshot["tasks"]["000001|1"]["act"]["nav"] = "9.9"
    assert journal.read()["tasks"]["000001|1"]["act"]["nav"] == "1.1"
    assert calls == ["000001|4"]
    with pytest.raises(owj.JournalWriteInvalid, match="待办结构校验"):
        with journal.fenced(gen) as data:
            data["tasks"]["000001|1"]["act"]["nav"] = "2.1"
    assert journal.read()["tasks"]["000001|1"]["act"]["nav"] == "1.1"


def test_external_same_version_and_length_corruption_is_not_cached(journal):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    _add(journal, gen, _task())
    _add(journal, gen, _task(seq=2))
    journal.read()
    path = journal.path()
    original = path.read_bytes()
    damaged = original.replace(b'"1.1"', b'"9.9"', 1)
    assert damaged != original and len(damaged) == len(original)
    path.write_bytes(damaged)
    with pytest.raises(owj.JournalUnreadable):
        with journal.fenced(gen):
            pytest.fail("已损坏的历史事件不能进入写入区")
    assert path.read_bytes() == damaged


def test_failed_write_never_poisons_validation_or_hides_takeover(journal, monkeypatch):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    _add(journal, gen, _task())
    path = journal.path()
    original = path.read_bytes()

    def fail(*_args):
        raise OSError("模拟写入失败")

    with monkeypatch.context() as patch:
        patch.setattr(journal, "_save", fail)
        with pytest.raises(OSError):
            with journal.fenced(gen) as data:
                data["tasks"]["000001|1"]["steps"]["actual"] = "done"
    assert path.read_bytes() == original
    assert journal.read()["tasks"]["000001|1"]["steps"]["actual"] is None
    other = owj.Journal(lambda: path)
    other.claim(pid=2, now=_wall("2026-10-12 10:00"))
    with pytest.raises(owj.StaleWriter):
        with journal.fenced(gen):
            pytest.fail("旧代不得跨进程接管后写入")


@pytest.mark.parametrize(("value", "kind"), [
    (Decimal("1.2345"), "TypeError"), (float("nan"), "ValueError"), (float("inf"), "ValueError"),
])
@pytest.mark.parametrize("location", ["task", "metadata", "save"])
def test_invalid_json_rejects_only_the_proposed_write(journal, value, kind, location):
    gen = journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    _add(journal, gen, _task())
    path = journal.path()
    original = path.read_bytes()
    with pytest.raises(owj.JournalWriteInvalid) as error:
        if location == "save":
            journal._save_compact(path, {"probe": value})
        else:
            with journal.fenced(gen) as data:
                target = data["tasks"]["000001|1"] if location == "task" else data
                target["probe"] = value
    assert "严格 JSON" in str(error.value) and kind in str(error.value)
    assert "损坏" not in str(error.value) and "1.2345" not in str(error.value)
    assert path.read_bytes() == original
    assert journal.read() == json.loads(original)
    journal.note_gap(gen, {"kind": "valid"})
    assert journal.read()["gaps"] == [{"kind": "valid"}]


def test_nonfinite_value_already_on_disk_is_unreadable(journal):
    journal.claim(pid=1, now=_wall("2026-10-12 09:00"))
    path = journal.path()
    damaged = json.dumps({**journal.read(), "invalid": float("nan")}).encode()
    path.write_bytes(damaged)
    with pytest.raises(owj.JournalUnreadable):
        journal.claim(pid=2, now=_wall("2026-10-12 10:00"))
    assert path.read_bytes() == damaged

"""候选记账台的只追加记录层:校验链、链头、另存的链头,以及各种不一致时的拒写与收拾。"""
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from core.candidate_lab.chainlog import GENESIS, ChainError, ChainLog, record_hash

T0 = datetime(2026, 11, 18, 7, 5, 0, tzinfo=timezone.utc)


def _log(tmp_path):
    return ChainLog(tmp_path / "ledger", mirror=tmp_path / "head_mirror.json")


def _segment(log):
    return log.segments()[-1]


def _raw_line(seq, prev, ts, kind, body):
    row = {"seq": seq, "prev": prev, "ts": ts, "kind": kind, "body": body}
    row["hash"] = record_hash(seq, prev, ts, kind, body)
    return (json.dumps(row, ensure_ascii=True, sort_keys=True, separators=(",", ":")) + "\n").encode(), row


def test_append_builds_a_verifiable_chain(tmp_path):
    log = _log(tmp_path)
    assert log.verify() == {"records": 0, "seq": 0, "hash": GENESIS, "segments": 0}
    first = log.append([("batch", {"n": 1}), ("fund_prediction", {"code": "000001"})], now=T0)
    second = log.append([("fund_pair", {"code": "000001"})], now=T0 + timedelta(hours=9))
    assert [row["seq"] for row in first + second] == [1, 2, 3]
    assert first[0]["prev"] == GENESIS and first[1]["prev"] == first[0]["hash"]
    assert second[0]["prev"] == first[1]["hash"]
    assert first[0]["hash"] == record_hash(1, GENESIS, first[0]["ts"], "batch", {"n": 1})
    report = log.verify()
    assert report["records"] == 3 and report["seq"] == 3 and report["hash"] == second[0]["hash"]
    assert [row["kind"] for row in log.iter_records()] == ["batch", "fund_prediction", "fund_pair"]
    assert [row["seq"] for row in log.iter_records(kinds=("fund_pair",))] == [3]
    assert log.read_head() == log.read_mirror()
    assert log.ensure_consistent() == {"seq": 3, "hash": second[0]["hash"], "recovered": False, "orphans": []}


def test_batch_hash_survives_nightly_append_and_old_heads_upgrade_on_capture(tmp_path):
    log = _log(tmp_path)
    first = log.append([("batch", {"n": 1})], now=T0)[0]
    assert log.read_head()["batch_hash"] == first["hash"]
    old = log.read_head()
    del old["batch_hash"]
    for path in (log.head_path, log.mirror):
        path.write_text(json.dumps(old))
    log.append([("nav_obs", {"rows": []})], now=T0)
    assert "batch_hash" not in log.read_head()
    assert log.verify()["records"] == 2
    new = log.append([("batch", {"n": 2}), ("fund_prediction", {})], now=T0)[0]
    log.append([("nav_obs", {"rows": []})], now=T0)
    assert log.read_head()["batch_hash"] == log.read_mirror()["batch_hash"] == new["hash"]
    wrong = {**log.read_head(), "batch_hash": first["hash"]}
    for path in (log.head_path, log.mirror):
        path.write_text(json.dumps(wrong))
    with pytest.raises(ChainError, match="批次"):
        log.verify()


def test_empty_append_writes_nothing(tmp_path):
    log = _log(tmp_path)
    assert log.append([], now=T0) == []
    assert not (tmp_path / "ledger").exists()
    assert list(log.iter_records()) == []


def test_mirror_must_live_outside_the_ledger_directory(tmp_path):
    with pytest.raises(ValueError):
        ChainLog(tmp_path / "ledger", mirror=tmp_path / "ledger" / "mirror.json")


def test_changed_record_is_detected(tmp_path):
    log = _log(tmp_path)
    log.append([("batch", {"rate": 1.0}), ("batch", {"rate": 2.0})], now=T0)
    path = _segment(log)
    path.write_bytes(path.read_bytes().replace(b'"rate":1.0', b'"rate":9.0'))
    with pytest.raises(ChainError, match="校验值不对"):
        log.verify()
    with pytest.raises(ChainError):
        list(log.iter_records())
    with pytest.raises(ChainError):
        log.recover()


def test_last_record_rewritten_with_a_fresh_hash_is_caught_before_any_write(tmp_path):
    """只改最后一条并重算它自己的校验值(长度不变,两份链头都不动):写入前就要发现。"""
    log = _log(tmp_path)
    rows = log.append([("a", {"v": 1}), ("b", {"v": 2})], now=T0)
    path = _segment(log)
    first_line = path.read_bytes().split(b"\n")[0] + b"\n"
    forged_line, forged = _raw_line(2, rows[0]["hash"], rows[1]["ts"], "b", {"v": 7})
    path.write_bytes(first_line + forged_line)
    assert path.stat().st_size == log.read_head()["offset"] and forged["hash"] != rows[1]["hash"]
    with pytest.raises(ChainError, match="对不上"):
        log.append([("c", {})], now=T0 + timedelta(minutes=1))
    with pytest.raises(ChainError, match="对不上"):
        list(log.iter_records())
    with pytest.raises(ChainError):
        log.ensure_consistent()
    with pytest.raises(ChainError):
        log.verify()
    assert path.read_bytes() == first_line + forged_line                # 不改动现场


def test_deleted_middle_record_is_detected(tmp_path):
    log = _log(tmp_path)
    log.append([("a", {}), ("b", {}), ("c", {})], now=T0)
    path = _segment(log)
    lines = path.read_bytes().split(b"\n")
    path.write_bytes(b"\n".join([lines[0], lines[2], b""]))
    with pytest.raises(ChainError):
        log.verify()
    with pytest.raises(ChainError):
        log.append([("d", {})], now=T0 + timedelta(minutes=1))


def test_truncated_committed_tail_blocks_writes_and_cannot_be_recovered(tmp_path):
    log = _log(tmp_path)
    log.append([("a", {}), ("b", {})], now=T0)
    path = _segment(log)
    lines = path.read_bytes().split(b"\n")
    path.write_bytes(lines[0] + b"\n")
    with pytest.raises(ChainError, match="截断"):
        log.append([("c", {})], now=T0 + timedelta(minutes=1))
    with pytest.raises(ChainError, match="截断"):
        log.recover()
    with pytest.raises(ChainError):
        log.ensure_consistent()
    assert path.read_bytes() == lines[0] + b"\n" and log.orphans() == []


def test_uncommitted_partial_line_is_set_aside_not_adopted(tmp_path):
    log = _log(tmp_path)
    log.append([("a", {})], now=T0)
    path = _segment(log)
    committed = path.read_bytes()
    with path.open("ab") as handle:
        handle.write(b'{"seq":2,"prev"')
    with pytest.raises(ChainError, match="没提交"):
        log.append([("b", {})], now=T0 + timedelta(minutes=1))
    with pytest.raises(ChainError, match="没提交"):
        log.verify()
    report = log.recover()
    assert report["action"] == "discarded_uncommitted" and report["seq"] == 1
    assert path.read_bytes() == committed
    assert [orphan.read_bytes() for orphan in log.orphans()] == [b'{"seq":2,"prev"']
    assert [orphan.name for orphan in log.orphans()] == report["orphans"]
    assert log.verify()["records"] == 1
    log.append([("b", {})], now=T0 + timedelta(minutes=1))
    assert log.verify()["records"] == 2


def test_uncommitted_complete_lines_are_never_adopted_as_records(tmp_path):
    """一次追加只落盘了前几条(每条都是完整的一行、链也接得上),链头没更新:这些不是已提交的记录。"""
    log = _log(tmp_path)
    rows = log.append([("snapshot", {})], now=T0)
    head_before = log.read_head()
    line, _row = _raw_line(2, rows[0]["hash"], "2026-11-18T07:06:00.000000Z", "batch", {"funds": 2})
    with _segment(log).open("ab") as handle:        # 批次那一条落盘了,它声明的两条基金预测没有
        handle.write(line)
    state = log.ensure_consistent()
    assert state["recovered"] is True and len(state["orphans"]) == 1 and state["seq"] == 1
    assert log.read_head() == head_before
    assert [row["kind"] for row in log.iter_records()] == ["snapshot"]
    assert log.orphans()[0].read_bytes() == line
    assert log.ensure_consistent() == {"seq": 1, "hash": rows[0]["hash"], "recovered": False, "orphans": []}
    log.append([("batch", {"funds": 2}), ("fund_prediction", {}), ("fund_prediction", {})], now=T0 + timedelta(minutes=7))
    assert log.verify()["records"] == 4


def test_recover_fixes_a_mirror_left_one_step_behind(tmp_path):
    log = _log(tmp_path)
    log.append([("a", {})], now=T0)
    stale = log.mirror.read_bytes()
    log.append([("b", {})], now=T0 + timedelta(minutes=1))
    log.mirror.write_bytes(stale)                   # 模拟:链头已更新,另存的那份还没更新
    with pytest.raises(ChainError, match="另存的链头"):
        log.verify()
    report = log.recover()
    assert report["action"] == "mirror_updated" and report["orphans"] == []
    assert log.verify()["records"] == 2
    assert log.recover()["action"] == "consistent"


def test_missing_mirror_blocks_writes(tmp_path):
    log = _log(tmp_path)
    log.append([("a", {})], now=T0)
    log.mirror.unlink()
    with pytest.raises(ChainError, match="另存的链头"):
        log.append([("b", {})], now=T0 + timedelta(minutes=1))
    with pytest.raises(ChainError, match="无法自动恢复"):
        log.recover()


def test_mirror_ahead_of_head_is_refused(tmp_path):
    """链头被改回更早的位置(另存的链头还在后面):不能把后面的已提交记录当成没提交的拿掉。"""
    log = _log(tmp_path)
    log.append([("a", {})], now=T0)
    early_head = log.head_path.read_bytes()
    log.append([("b", {})], now=T0 + timedelta(minutes=1))
    committed = _segment(log).read_bytes()
    log.head_path.write_bytes(early_head)
    with pytest.raises(ChainError):
        log.append([("c", {})], now=T0 + timedelta(minutes=2))
    with pytest.raises(ChainError, match="不在这条链上"):
        log.recover()
    assert _segment(log).read_bytes() == committed and log.orphans() == []


def test_full_rewrite_is_caught_by_the_mirror(tmp_path):
    """整条链和链头一起重算,只要另存的链头没被同时改,就对不上。"""
    log = _log(tmp_path)
    log.append([("a", {"v": 1}), ("b", {"v": 2})], now=T0)
    ts = "2026-11-18T07:05:00.000000Z"
    line1, row1 = _raw_line(1, GENESIS, ts, "a", {"v": 100})
    line2, row2 = _raw_line(2, row1["hash"], ts, "b", {"v": 2})
    path = _segment(log)
    path.write_bytes(line1 + line2)
    forged = dict(log.read_head(), hash=row2["hash"], offset=len(line1 + line2))
    log.head_path.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(ChainError, match="另存的链头"):
        log.verify()
    with pytest.raises(ChainError, match="另存的链头"):
        log.append([("c", {})], now=T0 + timedelta(minutes=1))
    with pytest.raises(ChainError, match="不在这条链上"):
        log.recover()


def test_clock_regression_is_refused(tmp_path):
    log = _log(tmp_path)
    log.append([("a", {})], now=T0)
    with pytest.raises(ChainError, match="时间倒退"):
        log.append([("b", {})], now=T0 - timedelta(seconds=1))
    assert log.verify()["records"] == 1


def test_month_rollover_continues_the_same_chain(tmp_path):
    log = _log(tmp_path)
    log.append([("a", {})], now=datetime(2026, 11, 30, 7, 5, tzinfo=timezone.utc))
    # 北京时间 12-01 00:10 = UTC 11-30 16:10,分段按北京时间的月份。
    log.append([("b", {})], now=datetime(2026, 11, 30, 16, 10, tzinfo=timezone.utc))
    assert [path.name for path in log.segments()] == ["ledger-202611.jsonl", "ledger-202612.jsonl"]
    assert log.verify() == {"records": 2, "seq": 2, "hash": log.read_head()["hash"], "segments": 2}
    assert [row["seq"] for row in log.iter_records()] == [1, 2]


def test_uncommitted_new_segment_is_set_aside(tmp_path):
    log = _log(tmp_path)
    rows = log.append([("a", {})], now=datetime(2026, 11, 30, 7, 5, tzinfo=timezone.utc))
    line, _row = _raw_line(2, rows[0]["hash"], "2026-11-30T16:10:00.000000Z", "b", {})
    (log.directory / "ledger-202612.jsonl").write_bytes(line)
    with pytest.raises(ChainError, match="没提交"):
        log.append([("c", {})], now=datetime(2026, 12, 1, 7, 5, tzinfo=timezone.utc))
    report = log.recover()
    assert report["action"] == "discarded_uncommitted" and len(report["orphans"]) == 1
    assert [path.name for path in log.segments()] == ["ledger-202611.jsonl"]
    assert log.orphans()[0].read_bytes() == line and log.verify()["records"] == 1


def test_tail_check_handles_records_larger_than_the_read_chunk(tmp_path, monkeypatch):
    from core.candidate_lab import chainlog

    monkeypatch.setattr(chainlog, "_TAIL_CHUNK", 64)
    log = _log(tmp_path)
    log.append([("small", {})], now=T0)
    log.append([("big", {"blob": "x" * 5000})], now=T0 + timedelta(minutes=1))
    log.append([("after", {})], now=T0 + timedelta(minutes=2))
    assert log.verify()["records"] == 3


def test_naive_time_and_bad_entries_are_rejected(tmp_path):
    log = _log(tmp_path)
    with pytest.raises(ValueError):
        log.append([("a", {})], now=datetime(2026, 11, 18, 7, 5))
    with pytest.raises(ValueError):
        log.append([("", {})], now=T0)
    with pytest.raises(ValueError):
        log.append([("a", [])], now=T0)
    assert log.verify()["records"] == 0


def test_parse_ts_is_the_inverse_of_format_ts_and_rejects_other_shapes():
    from core.candidate_lab.chainlog import format_ts, parse_ts

    moment = datetime(2026, 11, 17, 15, 50, 1, 250000, tzinfo=timezone.utc)
    assert parse_ts(format_ts(moment)) == moment
    assert parse_ts(format_ts(moment.astimezone(timezone(timedelta(hours=8))))) == moment
    for bad in ("2026-11-17 15:50:01", "2026-11-17T15:50:01Z", "", None, 20261117):
        with pytest.raises(ValueError):
            parse_ts(bad)


def test_segments_without_head_are_refused(tmp_path):
    log = _log(tmp_path)
    log.append([("a", {})], now=T0)
    log.head_path.unlink()
    with pytest.raises(ChainError, match="没有链头"):
        log.append([("b", {})], now=T0 + timedelta(minutes=1))
    with pytest.raises(ChainError):
        log.verify()
    with pytest.raises(ChainError):
        list(log.iter_records())
    with pytest.raises(ChainError, match="无法自动恢复"):
        log.recover()


def test_tail_records_reads_newest_first_and_checks_only_what_it_reads(tmp_path):
    """主服务取最近一批冻结预测用的只读入口(v1.15.2):从链头往前读,读到窗口开头为止。"""
    log = _log(tmp_path)
    assert list(log.tail_records()) == []
    log.append([("batch", {"n": 1}), ("fund_prediction", {"code": "000001"})], now=T0)
    log.append([("fund_pair", {"code": "000001"})], now=T0 + timedelta(hours=9))
    rows = list(log.tail_records())
    assert [(row["seq"], row["kind"]) for row in rows] == [(3, "fund_pair"), (2, "fund_prediction"), (1, "batch")]
    assert rows == list(reversed(list(log.iter_records())))
    # 窗口只够最后一条:只给最后一条,更早的不读也不核
    assert [row["seq"] for row in log.tail_records(max_bytes=len(_segment(log).read_bytes().splitlines()[-1]) + 1)] == [3]


def test_tail_records_crosses_into_the_previous_month(tmp_path):
    log = _log(tmp_path)
    log.append([("batch", {"n": 1})], now=datetime(2026, 11, 30, 7, 5, tzinfo=timezone.utc))
    log.append([("nav_obs", {"rows": []})], now=datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc))
    assert len(log.segments()) == 2
    assert [row["kind"] for row in log.tail_records()] == ["nav_obs", "batch"]


def test_tail_records_refuses_to_end_quietly_when_older_segments_are_not_listed(tmp_path, monkeypatch):
    """窗口没用完、段文件却读完了,而最早读到的还不是第一条记录:更早的段文件没列出来。悄悄读完会让只读方把
    「没读全」当成「就这么多」(主服务会据此认定没有批次)。"""
    log = _log(tmp_path)
    log.append([("batch", {"n": 1})], now=datetime(2026, 11, 30, 7, 5, tzinfo=timezone.utc))
    log.append([("nav_obs", {"rows": []})], now=datetime(2026, 12, 1, 16, 0, tzinfo=timezone.utc))
    older, newer = log.segments()
    monkeypatch.setattr(ChainLog, "segments", lambda self: [newer])        # 目录没列全:少了更早的那个月
    rows = log.tail_records()
    assert next(rows)["kind"] == "nav_obs", "读得到的那一段照常给"
    with pytest.raises(ChainError, match="没读到"):
        next(rows)
    monkeypatch.setattr(ChainLog, "segments", lambda self: [])              # 目录一时列不出来
    with pytest.raises(ChainError, match="没读到"):
        list(log.tail_records())
    monkeypatch.setattr(ChainLog, "segments", lambda self: [older, newer])
    assert [row["seq"] for row in log.tail_records(max_bytes=newer.stat().st_size)] == [2], \
        "窗口用完了才停的:不算没读全"
    assert [row["seq"] for row in log.tail_records()] == [2, 1]


def test_missing_head_with_records_or_mirror_on_disk_is_an_error_for_tail_readers(tmp_path, monkeypatch):
    """没有链头时,只读方要分得清「还没有记录」与「链头不见了」:段文件或另存的链头还在就报错,列不出目录也报错。"""
    log = _log(tmp_path)
    log.assert_empty()
    assert list(log.tail_records()) == []
    log.append([("batch", {"n": 1})], now=T0)
    log.head_path.unlink()
    with pytest.raises(ChainError, match="没有链头"):
        list(log.tail_records())
    mirror = log.mirror.read_bytes()
    log.mirror.unlink()
    with pytest.raises(ChainError, match="没有链头"):
        log.assert_empty()                                        # 只剩段文件
    log.mirror.write_bytes(mirror)
    for path in log.segments():
        path.unlink()
    with pytest.raises(ChainError, match="没有链头"):
        log.assert_empty()                                        # 只剩另存的链头
    log.mirror.unlink()
    (log.directory / "notes.txt").write_text("x", encoding="utf-8")   # 不是段文件的东西不算记录
    (log.directory / "ledger-backup.jsonl").write_text("{}\n", encoding="utf-8")
    assert log.verify()["records"] == 0
    log.assert_empty()
    assert list(log.tail_records()) == []
    real = os.listdir

    def denied(path):
        if str(path) == str(log.directory):
            raise PermissionError("listdir")
        return real(path)

    monkeypatch.setattr(os, "listdir", denied)
    with pytest.raises(ChainError, match="列不出来"):
        log.assert_empty()


def test_tail_records_stops_at_uncommitted_bytes_and_rejects_damage(tmp_path):
    log = _log(tmp_path)
    log.append([("batch", {"n": 1}), ("fund_prediction", {"code": "000001"})], now=T0)
    segment = _segment(log)
    committed = segment.read_bytes()
    segment.write_bytes(committed + b'{"half written')            # 链头之后的内容不读
    assert [row["seq"] for row in log.tail_records()] == [2, 1]
    segment.write_bytes(committed.replace(b'"000001"', b'"000002"'))
    with pytest.raises(ChainError):
        list(log.tail_records())
    segment.write_bytes(committed[:-10])                           # 已提交的尾部被截断
    with pytest.raises(ChainError):
        list(log.tail_records())

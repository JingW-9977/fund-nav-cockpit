"""v1.15.3(11-10 审查 P2):funds.json 按北京日期每天留一份,保留 30 天。"""
from datetime import date

from core import config


def _patch_today(monkeypatch, day):
    import core.timeutil as tu
    monkeypatch.setattr(tu, "today_bjt", lambda: day)


def test_first_write_of_day_snapshots_previous_state(tmp_path, monkeypatch):
    f = tmp_path / "funds.json"
    _patch_today(monkeypatch, date(2026, 11, 13))
    config.save_funds_at(f, [])                      # 第一次写:盘上还没有文件,不留历史
    hist = tmp_path / config.FUNDS_DAILY_HISTORY_DIR
    assert not hist.exists()
    first = f.read_bytes()
    config.save_funds_at(f, [{"code": "000001", "name": "x", "shares": "1", "cost": "1", "total_cost": "1"}])
    snap = hist / "funds-2026-11-13.json"
    assert snap.read_bytes() == first, "留的是当天第一次写之前的样子"
    assert (snap.stat().st_mode & 0o777) == 0o600 and (hist.stat().st_mode & 0o777) == 0o700
    config.save_funds_at(f, [])                      # 同一天再写:不覆盖当天那份
    assert snap.read_bytes() == first


def test_keeps_only_30_days(tmp_path, monkeypatch):
    f = tmp_path / "funds.json"
    config.save_funds_at(f, [])
    hist = tmp_path / config.FUNDS_DAILY_HISTORY_DIR
    hist.mkdir(mode=0o700)
    for d in ("2026-10-01", "2026-10-13", "2026-10-14", "2026-11-12"):
        (hist / f"funds-{d}.json").write_text("{}", encoding="utf-8")
    (hist / "funds-坏名字.json").write_text("{}", encoding="utf-8")
    _patch_today(monkeypatch, date(2026, 11, 13))
    config.save_funds_at(f, [])
    left = sorted(p.name for p in hist.iterdir())
    assert left == ["funds-2026-10-14.json", "funds-2026-11-12.json", "funds-2026-11-13.json", "funds-坏名字.json"]


def test_snapshot_failure_does_not_block_write(tmp_path, monkeypatch):
    f = tmp_path / "funds.json"
    config.save_funds_at(f, [])
    (tmp_path / config.FUNDS_DAILY_HISTORY_DIR).write_text("占位文件,建不了目录", encoding="utf-8")
    config.save_funds_at(f, [{"code": "000001", "name": "x", "shares": "1", "cost": "1", "total_cost": "1"}])
    assert "000001" in f.read_text(encoding="utf-8")



def test_write_all_loops_until_done_and_short_write_does_not_publish(tmp_path, monkeypatch):
    """Review R1:os.write 只写一部分时循环写完;写不进 / 刷盘失败不把残缺文件换上。"""
    import os
    real_write = os.write
    calls = []

    def short(fd, data):
        calls.append(len(data))
        return real_write(fd, bytes(data[:5]))
    monkeypatch.setattr(os, "write", short)
    f = tmp_path / "funds.json"
    config.save_funds_at(f, [])
    config.save_funds_at(f, [{"code": "000001", "name": "x", "shares": "1", "cost": "1", "total_cost": "1"}])
    snap = next((tmp_path / config.FUNDS_DAILY_HISTORY_DIR).glob("funds-*.json"))
    monkeypatch.setattr(os, "write", real_write)
    assert snap.read_text(encoding="utf-8").startswith("{") and len(calls) > 1

    def failing_fsync(fd):
        raise OSError("模拟刷盘失败")
    snap.unlink()
    monkeypatch.setattr(os, "fsync", failing_fsync)
    config.save_funds_at(f, [])              # 每日备份失败只记 WARNING,不挡写入
    assert not list((tmp_path / config.FUNDS_DAILY_HISTORY_DIR).glob("funds-*.json*"))

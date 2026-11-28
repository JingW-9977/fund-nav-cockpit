"""scripts/prune_root_backups.py:/root 下 deploy.sh 回滚备份的定时清理。

锁死:按套(类 + 时间戳)整体保留或删除;最新 N 套 / 近 N 天 / .keep 钉住 / 含异常条目任一即保留;
只删严格命名的普通文件,符号链接、目录、未知后缀、非法时间戳与手动备份一律不动;dry-run 不动文件;
磁盘使用率超阈值退出码 3、删除失败退出码 1。另核 cron / logrotate 模板与 deploy.sh 安装一致。
全部用例只在 tmp_path 里造文件,不碰真实 /root。
"""
import importlib.util
import os
import re
import subprocess
import sys
from collections import namedtuple
from datetime import datetime
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = ROOT / "scripts" / "prune_root_backups.py"
_spec = importlib.util.spec_from_file_location("prune_root_backups", _SCRIPT)
prune = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = prune   # dataclass 解析字符串注解时要按模块名找回本模块
_spec.loader.exec_module(prune)

NOW = datetime(2026, 10, 26, 19, 0, 0)
BACKEND_SUFFIXES = (".tgz", ".freeze.txt", ".fc_version", ".snapshot.sh", ".sys.1", ".sys.5")
_Usage = namedtuple("_Usage", "total used free")


def _backend(root, stamp):
    for suffix in BACKEND_SUFFIXES:
        (root / f"fc-backend-backup-{stamp}{suffix}").write_bytes(b"x" * 10)


def _dist(root, stamp):
    (root / f"fc-dist-backup-{stamp}.tgz").write_bytes(b"x" * 10)


def _stamps(sets):
    return [s.stamp for s in sets]


@pytest.fixture
def low_usage(monkeypatch):
    monkeypatch.setattr(prune.shutil, "disk_usage", lambda _p: _Usage(100, 25, 75))


def test_plan_keeps_newest_recent_pinned_and_anomalous_sets(tmp_path):
    for stamp in ("20261026-180032", "20261024-155444", "20261010-120000", "20261001-115224",
                  "20260929-014705", "20260928-140707"):
        _backend(tmp_path, stamp)
    (tmp_path / "fc-backend-backup-20260929-014705.keep").touch()                 # 钉住
    (tmp_path / "fc-backend-backup-20260928-140707.mystery").write_text("?")      # 未知后缀
    for stamp in ("20261026-121113", "20261024-155444", "20261020-112531", "20261019-115411"):
        _dist(tmp_path, stamp)

    sets, skipped = prune.scan(tmp_path)
    decisions = prune.plan(sets, NOW, keep_last=2, keep_days=7)

    keep, drop = decisions["fc-backend-backup"]
    # 最新 2 套(18:00 / 10-24)兼近 7 天;10-10 与 10-01 过期删除;钉住与含异常条目的套保留
    assert _stamps(keep) == ["20261026-180032", "20261024-155444", "20260929-014705", "20260928-140707"]
    assert _stamps(drop) == ["20261010-120000", "20261001-115224"]
    assert keep[2].keep_reasons == ["已钉住"]
    assert keep[3].keep_reasons == ["含异常条目"]
    assert all(len(s.files) == len(BACKEND_SUFFIXES) for s in drop)

    keep, drop = decisions["fc-dist-backup"]
    # 10-20 不在最新 2 套里,但仍在近 7 天内;10-19 11:54 早于截止点 10-19 19:00
    assert _stamps(keep) == ["20261026-121113", "20261024-155444", "20261020-112531"]
    assert keep[0].keep_reasons == ["最新2套", "近7天"]
    assert keep[2].keep_reasons == ["近7天"]
    assert _stamps(drop) == ["20261019-115411"]
    assert skipped == []


def test_keep_last_protects_old_sets_when_no_recent_deploys(tmp_path):
    for stamp in ("20260901-000000", "20260801-000000", "20260701-000000"):
        _dist(tmp_path, stamp)
    sets, _ = prune.scan(tmp_path)
    keep, drop = prune.plan(sets, NOW, keep_last=2, keep_days=14)["fc-dist-backup"]
    assert _stamps(keep) == ["20260901-000000", "20260801-000000"]
    assert _stamps(drop) == ["20260701-000000"]


def test_anomalous_newer_entry_does_not_take_a_keep_last_slot(tmp_path):
    _dist(tmp_path, "20260801-000000")
    _dist(tmp_path, "20260701-000000")
    (tmp_path / "fc-dist-backup-20260901-000000.tgz").mkdir()                     # 更新但不是普通文件
    (tmp_path / "fc-dist-backup-20260902-000000.keep").touch()                    # 孤立钉住标记
    sets, _ = prune.scan(tmp_path)
    keep, drop = prune.plan(sets, NOW, keep_last=1, keep_days=0)["fc-dist-backup"]
    assert _stamps(keep) == ["20260902-000000", "20260901-000000", "20260801-000000"]
    assert keep[2].keep_reasons == ["最新1套"]
    assert _stamps(drop) == ["20260701-000000"]


def test_scan_ignores_manual_backups_and_reports_bad_entries(tmp_path):
    keepers = [
        "fc-code-pre-v1.10.24-20260921-235714.tgz",
        "nginx-fund-cockpit.bak-20260928-145056",
        "fund-cockpit.env.bak-20261022-113124",
        "cache-before-clean-orphan-pending-20260917-215131.json",
        "fc-dist-backup-20261001.tgz",               # 缺秒级时间戳,不是 deploy.sh 命名
    ]
    for name in keepers:
        (tmp_path / name).write_text("manual")
    (tmp_path / "pre-upgrade-20261022").mkdir()
    (tmp_path / "fc-dist-backup-20261399-000000.tgz").write_text("bad")           # 非法日期
    (tmp_path / "fc-dist-backup-20260901-000000.tgz").mkdir()                     # 同名目录

    sets, skipped = prune.scan(tmp_path)
    assert skipped == [("fc-dist-backup-20261399-000000.tgz", "时间戳不合法")]
    bset = sets[("fc-dist-backup", "20260901-000000")]
    assert bset.files == [] and bset.anomalies == ["fc-dist-backup-20260901-000000.tgz(不是普通文件)"]
    assert set(sets) == {("fc-dist-backup", "20260901-000000")}


def test_dry_run_deletes_nothing(tmp_path, low_usage, capsys):
    for stamp in ("20260901-000000", "20260801-000000"):
        _backend(tmp_path, stamp)
    before = sorted(os.listdir(tmp_path))
    rc = prune.main(["--root", str(tmp_path), "--keep-last", "1", "--keep-days", "0"])
    assert rc == 0
    assert sorted(os.listdir(tmp_path)) == before
    out = capsys.readouterr().out
    assert "将删除 20260801-000000(6 个文件 60 B)" in out
    assert "dry-run" in out


def test_execute_deletes_only_expired_sets_and_never_follows_symlinks(tmp_path, low_usage, capsys):
    backups = tmp_path / "root"
    backups.mkdir()
    for stamp in ("20261026-180032", "20260901-000000", "20260801-000000"):
        _backend(backups, stamp)
    _dist(backups, "20260801-000000")
    target = tmp_path / "precious.tgz"
    target.write_text("keep me")
    (backups / "fc-dist-backup-20260701-000000.tgz").symlink_to(target)
    (backups / "fc-code-pre-v1.10.27-3c758a34.tgz").write_text("manual")

    rc = prune.main(["--root", str(backups), "--keep-last", "1", "--keep-days", "14", "--execute"])

    assert rc == 0
    left = sorted(os.listdir(backups))
    assert [n for n in left if n.startswith("fc-backend-backup-")] == sorted(
        f"fc-backend-backup-20261026-180032{s}" for s in BACKEND_SUFFIXES)
    # dist 只剩最新一套与不动的符号链接;链接目标原样
    assert "fc-dist-backup-20260801-000000.tgz" in left
    assert "fc-dist-backup-20260701-000000.tgz" in left
    assert target.read_text() == "keep me"
    assert "fc-code-pre-v1.10.27-3c758a34.tgz" in left
    out = capsys.readouterr().out
    assert "删除 20260901-000000(6 个文件 60 B)" in out
    assert "未动 fc-dist-backup-20260701-000000.tgz(不是普通文件)" in out


def test_execute_reports_unlink_failure(tmp_path, low_usage, monkeypatch, capsys):
    for stamp in ("20261026-180032", "20260801-000000"):
        _dist(tmp_path, stamp)

    def _deny(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(prune.os, "unlink", _deny)
    rc = prune.main(["--root", str(tmp_path), "--keep-last", "1", "--keep-days", "0", "--execute"])
    assert rc == 1
    assert "删除失败 fc-dist-backup-20260801-000000.tgz" in capsys.readouterr().err


def test_high_disk_usage_warns_with_exit_3(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(prune.shutil, "disk_usage", lambda _p: _Usage(100, 90, 10))
    rc = prune.main(["--root", str(tmp_path), "--execute"])
    assert rc == 3
    assert "WARNING 磁盘使用率 90.0%" in capsys.readouterr().err


@pytest.mark.parametrize("args", [
    ["--keep-last", "0"],
    ["--keep-days", "-1"],
    ["--warn-usage-pct", "0"],
    ["--root", "relative/dir"],
])
def test_rejects_bad_arguments(tmp_path, args):
    argv = args if "--root" in args else ["--root", str(tmp_path), *args]
    assert prune.main(argv) == 2


def test_rejects_symlinked_root(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    assert prune.main(["--root", str(link)]) == 2


def test_names_match_what_deploy_sh_creates():
    deploy = (ROOT / "scripts/deploy.sh").read_text(encoding="utf-8")
    assert 'TS="$(date +%Y%m%d-%H%M%S)"' in deploy
    assert 'BACKUP_TGZ="/root/fc-dist-backup-${TS}.tgz"' in deploy
    assert 'BACKEND_BACKUP_BASE="/root/fc-backend-backup-${TS}"' in deploy
    assert prune.DEFAULT_ROOT == "/root"


def test_cron_and_logrotate_templates_are_installed_by_deploy():
    cron = (ROOT / "scripts/root-backup-prune.cron").read_text(encoding="utf-8")
    rotate = (ROOT / "scripts/root-backup-prune.logrotate").read_text(encoding="utf-8")
    deploy = (ROOT / "scripts/deploy.sh").read_text(encoding="utf-8")
    jobs = [line for line in cron.splitlines() if line and not line.startswith(("#", "SHELL="))]
    assert len(jobs) == 1
    m = re.fullmatch(
        r"(\S+ \S+ \S+ \S+ \S+) root /opt/fund-cockpit/scripts/cron_run.sh root_backup_prune (\S+) -- "
        r"/opt/fund-cockpit/\.venv/bin/python /opt/fund-cockpit/scripts/prune_root_backups\.py --execute",
        jobs[0],
    )
    assert m, jobs[0]
    assert m.group(2) + " {" in rotate
    assert "scripts/root-backup-prune.cron > /etc/cron.d/fund-cockpit-backup-prune" in deploy
    assert "scripts/root-backup-prune.logrotate /etc/logrotate.d/fund-cockpit-backup-prune" in deploy


def test_cli_runs_as_script(tmp_path):
    proc = subprocess.run([sys.executable, str(_SCRIPT), "--root", str(tmp_path), "--warn-usage-pct", "100"],
                          capture_output=True, text=True, check=False)
    assert proc.returncode in (0, 3), proc.stderr
    assert "fc-backend-backup: 共 0 套" in proc.stdout

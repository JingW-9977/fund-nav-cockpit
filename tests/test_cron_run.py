"""scripts/cron_run.sh:cron 统一包装记录起止、退出码与耗时,并透传被包装命令的退出码。"""
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.platform_requirements import NEEDS_FLOCK, install_uncalled_flock

ROOT = Path(__file__).resolve().parents[1]
CRON_RUN = ROOT / "scripts" / "cron_run.sh"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="需要 POSIX sh")


def _run(tmp_path, *args):
    env = dict(os.environ, FC_CRON_STATUS_DIR=str(tmp_path / "status"), FC_DEPLOY_LOCK=str(tmp_path / "deploy.lock"))
    return subprocess.run(["sh", str(CRON_RUN), *args], capture_output=True, text=True, env=env)


@NEEDS_FLOCK
def test_success_logs_start_end_and_status_file(tmp_path):
    log = tmp_path / "job.log"
    proc = _run(tmp_path, "demo_job", str(log), "--", "sh", "-c", "echo hello")
    assert proc.returncode == 0
    text = log.read_text(encoding="utf-8")
    assert "[cron_run] start demo_job" in text
    assert "hello" in text
    assert re.search(r"\[cron_run\] end demo_job status=ok rc=0 duration=\d+s", text)
    last = (tmp_path / "status" / "demo_job.last").read_text(encoding="utf-8")
    assert "status=ok rc=0" in last


@NEEDS_FLOCK
def test_wrapped_command_and_wrapper_files_are_private(tmp_path):
    """v1.12.26:umask 077 —— 被包装命令新写的文件、包装新建的日志与状态文件都是 0600(与服务 UMask=0077 一致)。"""
    log = tmp_path / "logs" / "job.log"
    data = tmp_path / "funds.json"
    proc = subprocess.run(
        ["sh", "-c", f"umask 022; exec sh {CRON_RUN} demo_job {log} -- sh -c 'echo x > {data}; umask'"],
        capture_output=True, text=True,
        env=dict(os.environ, FC_CRON_STATUS_DIR=str(tmp_path / "status"), FC_DEPLOY_LOCK=str(tmp_path / "deploy.lock")),
    )
    assert proc.returncode == 0
    assert (data.stat().st_mode & 0o777) == 0o600
    assert (log.stat().st_mode & 0o777) == 0o600
    assert ((tmp_path / "status" / "demo_job.last").stat().st_mode & 0o777) == 0o600
    assert "0077" in log.read_text(encoding="utf-8")
    # v1.16.6:锁文件由包装新建时同样是空的、0600;读写方式打开不截断、不写入,已有内容原样留着。
    lock = tmp_path / "deploy.lock"
    assert lock.is_file() and lock.read_bytes() == b"" and (lock.stat().st_mode & 0o777) == 0o600
    lock.write_text("原有内容", encoding="utf-8")
    assert _run(tmp_path, "demo_job", str(log), "--", "true").returncode == 0
    assert lock.read_text(encoding="utf-8") == "原有内容"


@NEEDS_FLOCK
def test_failure_exit_code_is_propagated_and_logged(tmp_path):
    log = tmp_path / "job.log"
    proc = _run(tmp_path, "demo_job", str(log), "--", "sh", "-c", "echo boom >&2; exit 3")
    assert proc.returncode == 3
    text = log.read_text(encoding="utf-8")
    assert "boom" in text
    assert "status=FAIL rc=3" in text
    assert "status=FAIL rc=3" in (tmp_path / "status" / "demo_job.last").read_text(encoding="utf-8")


@pytest.mark.parametrize("args", [
    ("only_name",),
    ("demo_job", "/tmp/x.log", "sh", "-c", "true"),        # 缺少 -- 分隔
    ("bad name", "/tmp/x.log", "--", "true"),             # 任务名含空格
    ("../evil", "/tmp/x.log", "--", "true"),              # 任务名含路径分隔
])
def test_usage_errors_exit_2_without_running(tmp_path, args):
    proc = _run(tmp_path, *args)
    assert proc.returncode == 2
    assert not (tmp_path / "status").exists()


def test_all_repo_cron_entries_use_the_wrapper():
    """仓库内每条 cron 命令都经 cron_run.sh,不再 `|| true` 吞掉退出码。"""
    cron_files = sorted((ROOT / "scripts").glob("*.cron")) + [ROOT / "scripts" / "a1-shadow.cron.v1"]
    entries = []
    for path in cron_files:
        for line in path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" in stripped.split()[0]:
                continue
            entries.append((path.name, stripped))
    assert entries
    for name, entry in entries:
        assert "/opt/fund-cockpit/scripts/cron_run.sh " in entry, (name, entry)
        assert "|| true" not in entry, (name, entry)


def test_scheduled_refresh_captures_fx_before_us_summer_close():
    """03:05 刷新留住腾讯 02:59 左右末笔 FX，供夏令时收盘轮命中 L2。"""
    cron = (ROOT / "scripts" / "scheduled-refresh.cron").read_text(encoding="utf-8")
    lines = [line for line in cron.splitlines() if line and not line.startswith("#")]
    assert any(
        line.startswith("5 3 * * 2-6 root ")
        and "cron_run.sh scheduled_refresh_fx_0305 " in line
        and line.endswith("/scripts/prod_scheduled_refresh.sh")
        for line in lines
    )
    trigger = (ROOT / "scripts" / "prod_scheduled_refresh.sh").read_text(encoding="utf-8")
    assert "http://127.0.0.1:8766/internal/refresh" in trigger
    assert 'code=$(curl ' in trigger
    assert '[ "$code" = "200" ]' in trigger


def test_scheduled_refresh_after_us_capture():
    """两个季节都保留尾盘刷新，另在收盘采样后刷新同一回环入口。"""
    cron = (ROOT / "scripts" / "scheduled-refresh.cron").read_text(encoding="utf-8")
    daily = [line.split(maxsplit=6) for line in cron.splitlines() if "cron_run.sh scheduled_refresh " in line]
    early = [row for row in daily if row[4] == "2-6"]
    assert sorted(row[:6] for row in early) == [
        [minute, hour, "*", "*", "2-6", "root"]
        for minute, hour in (("2", "4"), ("2", "5"), ("37", "4,5"))
    ]
    assert len({row[6] for row in early}) == 1
    assert early[0][6].endswith("/scripts/prod_scheduled_refresh.sh")


def test_cron_task_name_is_shared_only_by_identical_commands():
    """同名任务共用一个 .last:只允许同一命令的不同时段共用(如 scheduled_refresh),
    命令或环境不同的时段(如 a1 固定收益的 15:20 与 23:50)必须用不同任务名,否则最近结果互相覆盖。"""
    cron_files = sorted((ROOT / "scripts").glob("*.cron")) + [ROOT / "scripts" / "a1-shadow.cron.v1"]
    commands: dict[str, set[str]] = {}
    for path in cron_files:
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.search(r"/cron_run\.sh (\S+) ", line)
            if match and not line.lstrip().startswith("#"):
                command = line.split(None, 5)[5]   # 去掉 5 个时间字段
                commands.setdefault(match.group(1), set()).add(command)
    assert "a1_shadow_v1_gsz_1450" not in commands, "v1.16.0:14:50 的 GSZ 采样已停"
    assert {"a1_shadow_v1_fixed_1520", "a1_shadow_v1_fixed_2340"} <= set(commands)
    for name, variants in commands.items():
        assert len(variants) == 1, (name, variants)


def test_lock_file_is_opened_once_and_checked_on_the_open_descriptor():
    """v1.16.6(Review):锁文件只打开一次,验类型、核对「还是不是它」、加锁用的都是这个文件描述符;
    不再是先按路径检查、再按路径打开(两步之间文件被换掉就白查了)。"""
    code = "\n".join(line for line in CRON_RUN.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#"))
    assert code.count('9<>"$lock_file"') == 1 and '>>"$lock_file"' not in code, "锁文件只打开一次,而且不用会卡在命名管道上的追加方式"
    assert "[ -f /dev/fd/9 ]" in code and '[ "$lock_file" -ef /dev/fd/9 ]' in code
    assert code.index('9<>"$lock_file"') < code.index("[ -f /dev/fd/9 ]") < code.index("flock -s -w"), "先打开,再在描述符上核对,最后加锁"


@NEEDS_FLOCK
def test_waits_for_deploy_lock_and_gives_up_with_rc75(tmp_path):
    """v1.15.3(Review R1):部署持排他锁时任务不在半切换的代码上跑;等不到锁记 FAIL rc=75。"""
    import fcntl
    lock = tmp_path / "deploy.lock"
    marker = tmp_path / "ran"
    log = tmp_path / "job.log"
    with open(lock, "a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        env = dict(os.environ, FC_CRON_STATUS_DIR=str(tmp_path / "status"), FC_DEPLOY_LOCK=str(lock),
                   FC_DEPLOY_LOCK_WAIT="1")
        proc = subprocess.run(["sh", str(CRON_RUN), "job_x", str(log), "--", "touch", str(marker)],
                              capture_output=True, text=True, env=env)
    assert proc.returncode == 75
    assert not marker.exists()
    text = log.read_text(encoding="utf-8")
    assert "等部署锁超时" in text and "status=FAIL rc=75" in text
    # 锁空闲时照常跑
    env = dict(os.environ, FC_CRON_STATUS_DIR=str(tmp_path / "status"), FC_DEPLOY_LOCK=str(lock))
    proc = subprocess.run(["sh", str(CRON_RUN), "job_x", str(log), "--", "touch", str(marker)],
                          capture_output=True, text=True, env=env)
    assert proc.returncode == 0 and marker.exists()


def test_unopenable_lock_refuses_to_run_unless_optional(tmp_path):
    """Review R2:锁设施失效(锁文件打不开)时不再直接跑;显式 FC_DEPLOY_LOCK_OPTIONAL=1 才绕过。

    放一个找得到但不该被调用的 flock 替身:没装 flock 的机器也走「锁文件打不开」这一支,而不是因找不到 flock 才停。
    """
    marker = tmp_path / "ran"
    log = tmp_path / "job.log"
    bad = str(tmp_path / "no-such-dir" / "deploy.lock")
    fake_bin = tmp_path / "bin"
    flock_calls = install_uncalled_flock(fake_bin)
    # 显式关掉绕过:开发环境可能按脚本说明设了 FC_DEPLOY_LOCK_OPTIONAL=1,不能让拒绝路径继承它
    env = dict(os.environ, FC_CRON_STATUS_DIR=str(tmp_path / "status"), FC_DEPLOY_LOCK=bad,
               FC_DEPLOY_LOCK_OPTIONAL="0", PATH=f"{fake_bin}:{os.environ['PATH']}")
    proc = subprocess.run(["sh", str(CRON_RUN), "job_y", str(log), "--", "touch", str(marker)],
                          capture_output=True, text=True, env=env)
    assert proc.returncode == 75 and not marker.exists()
    assert f"拿不到部署锁(没有 flock 或锁文件打不开:{bad})" in log.read_text(encoding="utf-8")
    env["FC_DEPLOY_LOCK_OPTIONAL"] = "1"
    proc = subprocess.run(["sh", str(CRON_RUN), "job_y", str(log), "--", "touch", str(marker)],
                          capture_output=True, text=True, env=env)
    assert proc.returncode == 0 and marker.exists()
    assert not flock_calls.exists(), "锁文件打不开时不该调用 flock"


@pytest.mark.parametrize("kind", ["fifo", "symlink", "dangling_symlink", "directory"])
def test_lock_path_that_is_not_a_plain_file_never_blocks(tmp_path, kind):
    """v1.16.6(Review):部署锁路径上是命名管道时,包装脚本不能卡在「打开锁文件」这一步(任务还没开始、flock 的超时也管不到);
    符号链接、目录同样不去打开。都按「锁文件打不开」记 rc=75 不跑;显式 FC_DEPLOY_LOCK_OPTIONAL=1 才绕过。"""
    lock = tmp_path / "deploy.lock"
    if kind == "fifo":
        os.mkfifo(lock)
    elif kind == "symlink":
        (tmp_path / "real.lock").write_text("", encoding="utf-8")
        lock.symlink_to(tmp_path / "real.lock")
    elif kind == "dangling_symlink":
        lock.symlink_to(tmp_path / "nowhere")
    else:
        lock.mkdir()
    log = tmp_path / "job.log"
    marker = tmp_path / "ran"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    flock_calls = install_uncalled_flock(fake_bin)
    env = dict(os.environ, FC_CRON_STATUS_DIR=str(tmp_path / "status"), FC_DEPLOY_LOCK=str(lock),
               FC_DEPLOY_LOCK_OPTIONAL="0", PATH=f"{fake_bin}:{os.environ['PATH']}")
    args = ["sh", str(CRON_RUN), "demo_job", str(log), "--", "sh", "-c", f"echo ran > {marker}"]
    proc = subprocess.run(args, capture_output=True, text=True, env=env, timeout=20)   # 卡住的话这里超时
    assert proc.returncode == 75 and not marker.exists()
    assert f"拿不到部署锁(没有 flock 或锁文件打不开:{lock})" in log.read_text(encoding="utf-8")
    assert not flock_calls.exists(), "锁文件不能用时不该调用 flock"
    assert not (tmp_path / "nowhere").exists(), "不顺着悬空的符号链接去新建文件"
    env["FC_DEPLOY_LOCK_OPTIONAL"] = "1"
    proc = subprocess.run(args, capture_output=True, text=True, env=env, timeout=20)
    assert proc.returncode == 0 and marker.exists()
    if kind == "fifo":
        assert lock.is_fifo()

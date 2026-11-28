"""scripts/mem_watchdog.py:可用内存低到阈值时自动重启服务的定时检查。

锁死:
  - 不记状态:每一轮只看当下读数与 systemd 记的运行时长;除了空的锁文件,脚本不新建、不改名、不移动、不删除任何东西;
    路径误填成目录(哪怕里面有文件)时原样不动、以故障退出;
  - 判断:不低于阈值不动;偏低但服务不在运行 / 服务名下已有没做完的 systemd 作业 / 运行不满下限 / 自身占用不够都不重启(退出码 3);
  - 确认:「连续两次偏低」是同一轮里隔 --confirm-after-minutes 读两次,到点那次不占锁、不会被等锁挤掉;拿到锁后动手前还要再读一次。
    读数仍要重启、且还是同一个进程才动手
    (内存恢复、被停掉、被别处重启都不动手);上一轮发生过什么、阈值有没有改过,影响不到这一轮;
    等的时候不占锁,任何一轮都不会因为别的轮次在跑而被跳过(兜底检查等着的时候,当天的例行检查照常做);
  - 动作:dry-run 不等、不重启、不建文件;--execute 先拿部署锁的共享锁(部署 / 还原进行中不重启),用 try-restart
    (不把被停掉的服务拉起来),回读后按证据分成 restarted / unconfirmed / failed
    (回读是 inactive 或 failed 的一律未确认,既不说「这次没动过」也不说「新进程没起来」;命令在限定时间内没返回也是未确认);
    收尾再读一次:就绪之后又不在运行、又换了进程、核对不了都报 1,内存仍然偏低报 3,不能报成成功;
    只有 curl 正常结束且返回 200 才算就绪,等待总时长(连同子进程)不超过预算;
  - 互斥:只罩住「复核 → 动手」;锁被占着就等、等到了照样复核,等满仍被占着是故障;两把锁的路径每轮开头先核,
    路径不对、两把锁是同一个文件、打不开、系统不给加锁都是故障;命名管道不卡住;部署锁用 deploy.sh 写死的那个路径;
  - 读数:/proc/meminfo、systemctl show、cgroup 的解析与缺失时的失败方式;服务的工作目录必须是本项目目录;
  - 探测:只打本机回环上的 /readyz,不走代理、不读 curl 默认配置、不继承环境变量;dry-run 自检只有服务回了 200 / 503 才算过;
  - 参数与退出码:服务名、就绪地址、锁文件路径的校验;等就绪的预算有上限(占着互斥锁的一轮因此短于别的轮次等锁的上限);多种情况并存时按 1、2、3、0 取最靠前的;日志写不出去照做并报 2
    (真进程里也是 2:读数行、参数报错、--help 都不会被解释器收尾改成 120;标准输出一开始就是关着的也不会崩);
  - cron / logrotate 模板与脚本、日志路径一致,分钟不撞其它定时任务。
全部用例只在 tmp_path 里造 /proc、cgroup 与锁文件,systemctl / curl 都是假的,不碰本机服务。
"""
import errno
import fcntl
import importlib.util
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = ROOT / "scripts" / "mem_watchdog.py"
_spec = importlib.util.spec_from_file_location("mem_watchdog", _SCRIPT)
wd = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = wd   # dataclass 解析字符串注解时要按模块名找回本模块
_spec.loader.exec_module(wd)

SERVICE = "fund-cockpit"
CGROUP = "/system.slice/fund-cockpit.service"
NOW = 1_795_600_000.0          # 墙钟
BOOT_CLOCK = 3_000_000.0       # 与 systemd 同一时钟的「现在」(秒)
MAIN_PID, BUILDER_PID = 432080, 432108
READY_URL = "http://127.0.0.1:8766/readyz"
TEN_MIN = 600.0


def _entered(uptime_s):
    return int((BOOT_CLOCK - uptime_s) * 1_000_000)


class FakeRunner:
    """假的 systemctl / curl:按预设回应,并记下每次调用。它自己记着「服务」的状态、主进程号与最近一次进入运行状态的时刻
    (和 systemd 一样,服务停掉以后这个时刻还留着)。"""

    def __init__(self, *, load="loaded", active="active", uptime_s=10 * 3600.0, pid=MAIN_PID, control_group=CGROUP,
                 show_rc=0, restart_rc=0, ready=("200",), raise_on=None, workdir=None,
                 restart_effect="new_process", curl_hangs=False, probe_uses_full_timeout=False):
        self.load, self.active, self.pid, self.control_group = load, active, pid, control_group
        self.entered_us = _entered(uptime_s)
        self.show_rc, self.restart_rc = show_rc, restart_rc
        self.ready = list(ready)          # 每项是状态码字符串,或 (状态码, curl 退出码)
        self.raise_on = raise_on
        self.workdir = workdir
        self.restart_effect = restart_effect
        self.curl_hangs = curl_hangs
        self.probe_uses_full_timeout = probe_uses_full_timeout
        self.after_show = {}              # 第 N 次 show 回应之后要发生的事:{N: 无参函数}
        self.pending = []                 # 重启之后先回这些 (状态, 进入运行状态的时刻),回完才看到新进程
        self.hide_entered = False         # 回读时不给进入运行状态的时刻(缺这一项)
        self.hide_pid = False             # 不给主进程号
        self.job = ""                     # 服务名下还没做完的 systemd 作业(编号);没有时为空
        self.job_on_timeout = ""          # 重启命令超时的那一刻,systemd 已经收下的作业
        self.omit = set()                 # 回应里整行不给的项(异常输出:要了却没打出来)
        self.on_ready = None              # 就绪接口第一次回 200 之后要发生的事(无参函数)
        self.on_restarted = None          # 看门狗这次重启换出了在运行的新进程之后要发生的事(Env 用它放出内存)
        self.shows = 0
        self.curl_limits = []             # (curl 的 --max-time, 子进程超时)
        self.curl_envs = []
        self.clock = None                 # Env 接上假时钟,慢请求时往前拨
        self.calls = []

    def _done(self, argv, rc=0, out="", err=""):
        return subprocess.CompletedProcess(argv, rc, stdout=out, stderr=err)

    def _new_process(self, uptime_s=2.0):
        self.pid += 1
        self.entered_us = _entered(uptime_s)
        self.active = "active"

    def _restarted(self):
        """这次重启命令换出了一个在运行的新进程:旧进程占的内存放掉了。"""
        self._new_process()
        if self.on_restarted is not None:
            self.on_restarted()

    def restart_elsewhere(self):
        """别处(人工、系统升级)把服务重启了:换了进程,新进程才跑了 3 秒。"""
        self.pid += 999
        self._new_process(3.0)

    def stop(self):
        self.active = "inactive"          # 进入运行状态的时刻不变

    def _show(self, argv):
        self.shows += 1
        state, entered = self.active, self.entered_us
        if self.pending:
            state, entered = self.pending.pop(0)
        if self.hide_entered:
            entered = 0
        pid = self.pid if state in ("active", "reloading", "activating") and not self.hide_pid else 0
        text = (f"LoadState={self.load}\nActiveState={state}\nMainPID={pid}\n"
                f"ControlGroup={self.control_group}\nActiveEnterTimestampMonotonic={entered}\n"
                f"WorkingDirectory={self.workdir or ''}\nJob={self.job}\n")
        if self.omit:
            text = "".join(line for line in text.splitlines(keepends=True) if line.split("=", 1)[0] not in self.omit)
        result = self._done(argv, self.show_rc, text, "boom" if self.show_rc else "")
        hook = self.after_show.pop(self.shows, None)
        if hook is not None:
            hook()                            # 这一次回应已经定了,之后的变化下一次才看得到
        return result

    def _try_restart(self, argv):
        effect, old_entered = self.restart_effect, self.entered_us
        if effect == "stopped_before":
            self.active = "inactive"          # 动手前一刻被人停掉:try-restart 什么都不做
        elif effect == "failed_before":
            self.active = "failed"            # 动手前一刻服务自己挂了:try-restart 什么都不做
        elif self.restart_rc == 0 and self.active == "active":
            if effect == "new_process":
                self._restarted()
            elif effect == "activating_then_active":
                self._restarted()
                self.pending = [("activating", old_entered), ("activating", old_entered)]
            elif effect == "failed_start":
                self.active = "failed"        # 旧进程停了,新进程没进入运行状态:时刻没变
            elif effect == "stopped_start_skipped":
                self.active = "inactive"      # 这次重启把它停了,启动被跳过(启动条件不满足,systemctl 仍返回 0):时刻没变
            elif effect == "reloading_same":
                self.active = "reloading"     # 时刻没变
            elif effect == "restarted_then_stopped":
                self._new_process()
                self.active = "inactive"      # 重新进入过运行状态,随后又停了
            elif effect == "restarted_then_failed":
                self._new_process()
                self.active = "failed"
            elif effect in ("stopped_no_timestamp", "failed_no_timestamp", "active_no_timestamp"):
                self._new_process()
                self.active = {"stopped_no_timestamp": "inactive", "failed_no_timestamp": "failed"}.get(effect, "active")
                self.hide_entered = True      # 回读拿不到时刻:没有比较依据
            elif effect == "noop":
                pass
        return self._done(argv, self.restart_rc, "", "Job failed" if self.restart_rc else "")

    def _curl(self, argv, kwargs):
        assert argv[1] == "-q", "-q 必须是第一个参数,否则 curl 仍会读默认配置文件"
        assert argv[argv.index("--noproxy") + 1] == "*", "不走代理"
        assert "-L" not in argv and "--location" not in argv, "不跟随跳转"
        assert set(kwargs["env"]) == {"PATH", "LC_ALL"}, "不把本进程的环境变量(代理、CURL_HOME、SSLKEYLOGFILE…)带给 curl"
        assert argv[-1].endswith("/readyz"), "只打就绪接口"
        self.curl_envs.append(dict(kwargs["env"]))
        limit = float(argv[argv.index("--max-time") + 1])
        self.curl_limits.append((limit, kwargs["timeout"]))
        if self.curl_hangs:                   # curl 卡死,一直到子进程超时
            if self.clock is not None:
                self.clock[0] += kwargs["timeout"]
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        item = self.ready.pop(0) if len(self.ready) > 1 else self.ready[0]
        code, rc = item if isinstance(item, tuple) else (item, 0 if item != "000" else 7)
        if code == "200" and rc == 0 and self.on_ready is not None:
            hook, self.on_ready = self.on_ready, None
            hook()                            # 这一次的回答已经定了:服务回了 200 之后才发生的事
        if self.probe_uses_full_timeout and self.clock is not None:
            self.clock[0] += limit
        return self._done(argv, rc, code)

    def __call__(self, argv, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        assert kwargs.get("capture_output") and kwargs.get("text") and kwargs.get("timeout"), "子进程必须捕获输出并带超时"
        assert not kwargs.get("shell"), "不经 shell"
        tool = Path(argv[0]).name
        action = argv[1] if tool == "systemctl" else tool
        if self.raise_on == action:
            raise FileNotFoundError(argv[0])
        if self.raise_on == f"{action}:runtime":
            raise RuntimeError("没料到的错误")
        if self.raise_on == f"{action}:timeout":
            self.job = self.job_on_timeout    # systemd 可能已经收下了作业,只是命令没等到结果
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if tool == "systemctl":
            assert argv[-2] == "--", "服务名放在 -- 之后,不会被当成选项"
            if action == "show":
                return self._show(argv)
            if action == "try-restart":
                return self._try_restart(argv)
        if tool == "curl":
            return self._curl(argv, kwargs)
        raise AssertionError(f"没预料到的命令: {argv}")

    def count(self, tool, action=None):
        return sum(1 for argv in self.calls
                   if Path(argv[0]).name == tool and (action is None or argv[1] == action))

    def curls(self):
        return [argv for argv in self.calls if Path(argv[0]).name == "curl"]

    def restarts(self):
        return self.count("systemctl", "try-restart")

    def systemctl_actions(self):
        return [argv[1] for argv in self.calls if Path(argv[0]).name == "systemctl"]


class Env:
    def __init__(self, tmp_path, *, avail_mb=497.0, service_mb=756.0, anon_mb=695.0, runner=None, tick=0.5,
                 procs=((MAIN_PID, 462.0, 443.0), (BUILDER_PID, 258.0, 241.0))):
        self.tmp = tmp_path
        self.proc = tmp_path / "proc"
        self.cgroup_root = tmp_path / "cgroup"
        self.cg = self.cgroup_root / "system.slice" / "fund-cockpit.service"
        self.cg.mkdir(parents=True, exist_ok=True)
        self.proc.mkdir(exist_ok=True)
        self.app = tmp_path / "app"
        self.app.mkdir(exist_ok=True)
        self.run_dir = tmp_path / "run"
        self.run_dir.mkdir(exist_ok=True)
        self.lock = self.run_dir / "mem_watchdog.lock"
        self.deploy_lock = self.run_dir / "deploy.lock"
        self.runner = runner or FakeRunner()
        if self.runner.workdir is None:
            self.runner.workdir = str(self.app)
        self.lines = []
        self.out = self.lines.append
        self.clock = [100.0]
        self.tick = tick                  # 每问一次时钟走多少秒,模拟命令耗时
        self.runner.clock = self.clock
        self.recover_to = 900.0           # 看门狗这次重启换出新进程之后,可用内存回到多少;None = 不变(重启没腾出内存)
        self.runner.on_restarted = self._recover
        self.sleeps = []
        self.on_sleep = None              # 等待期间要发生的事:函数(秒数)
        self.app_dir = self.app
        self.set_memory(avail_mb=avail_mb, service_mb=service_mb, anon_mb=anon_mb, procs=procs)

    def _recover(self):
        if self.recover_to is not None:
            self.set_memory(avail_mb=self.recover_to)

    def set_memory(self, *, avail_mb=None, service_mb=None, anon_mb=None, procs=None):
        if avail_mb is not None:
            (self.proc / "meminfo").write_text(
                f"MemTotal:        1646360 kB\nMemFree:           76420 kB\nMemAvailable:   {int(avail_mb * 1024)} kB\n",
                encoding="ascii")
        if service_mb is not None:
            (self.cg / "memory.current").write_text(f"{int(service_mb * 1024 * 1024)}\n", encoding="ascii")
        if anon_mb is not None:
            (self.cg / "memory.stat").write_text(f"anon {int(anon_mb * 1024 * 1024)}\nfile 50601984\n", encoding="ascii")
        if procs is not None:
            (self.cg / "cgroup.procs").write_text("".join(f"{pid}\n" for pid, _, _ in procs), encoding="ascii")
            for pid, rss, anon in procs:
                (self.proc / str(pid)).mkdir(exist_ok=True)
                (self.proc / str(pid) / "status").write_text(
                    f"Name:\tpython\nVmHWM:\t  482444 kB\nVmRSS:\t  {int(rss * 1024)} kB\nRssAnon:\t  {int(anon * 1024)} kB\n",
                    encoding="ascii")

    def system(self):
        def sleep(seconds):
            self.sleeps.append(seconds)
            self.clock[0] += seconds
            if self.on_sleep is not None:
                self.on_sleep(seconds)

        def monotonic():
            self.clock[0] += self.tick
            return self.clock[0]

        return wd.System(proc_root=self.proc, cgroup_root=self.cgroup_root, app_dir=self.app_dir,
                         deploy_lock=self.deploy_lock,
                         runner=self.runner, which=lambda name: f"/usr/bin/{name}", wall=lambda: NOW,
                         monotonic=monotonic, uptime_clock=lambda: BOOT_CLOCK, sleep=sleep, out=lambda line: self.out(line))

    def run(self, *extra, check="routine", below="500", execute=True):
        argv = ["--check", check, "--below-mb", below, "--lock-file", str(self.lock), "--ready-url", READY_URL, *extra]
        if execute:
            argv.append("--execute")
        return wd.main(argv, self.system())

    def guard(self, *extra, below="200", execute=True):
        return self.run("--confirm-after-minutes", "10", *extra, check="guard", below=below, execute=execute)

    def text(self):
        return "\n".join(self.lines)

    def files(self):
        """除了造出来的 /proc、cgroup、项目目录,临时目录里现在有哪些东西。"""
        skip = {self.proc, self.cgroup_root, self.app}
        return sorted(str(p.relative_to(self.tmp)) for p in self.tmp.rglob("*")
                      if not any(p == s or s in p.parents for s in skip))


def _reading(**over):
    base = dict(avail_mb=450.0, active_state="active", main_pid=MAIN_PID, uptime_s=10 * 3600.0,
                service_mb=780.0, service_anon_mb=700.0, procs=())
    base.update(over)
    return wd.Reading(**base)


def _decide(reading, **over):
    params = dict(below_mb=500.0, min_uptime_s=6 * 3600.0, min_service_mb=650.0)
    params.update(over)
    return wd.decide(reading, **params)


# ── 判断(只看这一次读数)────────────────────────────────────────────────
def test_decide_threshold_boundary():
    assert _decide(_reading(avail_mb=500.0)).action == "ok", "恰好等于阈值不算偏低"
    assert _decide(_reading(avail_mb=499.9)).action == "restart"


@pytest.mark.parametrize("over, word", [
    (dict(active_state="activating", uptime_s=None), "不在运行状态"),
    (dict(active_state=""), "不在运行状态"),
    (dict(main_pid=0), "读不到服务的主进程号"),
    (dict(uptime_s=6 * 3600.0 - 1), "不重复重启"),
    (dict(uptime_s=None), "读不到服务已经运行了多久"),
    (dict(service_mb=649.0), "重启没有用"),
    (dict(service_mb=None), "读不到服务自身占了多少内存"),
])
def test_decide_blocks_restart_when_a_guard_fails(over, word):
    decision = _decide(_reading(**over))
    assert decision.action == "blocked" and word in decision.reason


def test_decide_guard_boundaries_allow_restart():
    assert _decide(_reading(uptime_s=6 * 3600.0, service_mb=650.0)).action == "restart"


# ── 读数 ────────────────────────────────────────────────────────────────
def test_take_reading_parses_proc_cgroup_and_systemctl(tmp_path):
    env = Env(tmp_path)
    reading = wd.take_reading(SERVICE, env.system())
    assert round(reading.avail_mb) == 497 and round(reading.service_mb) == 756 and round(reading.service_anon_mb) == 695
    assert reading.active_state == "active" and reading.main_pid == MAIN_PID
    assert reading.uptime_s == pytest.approx(10 * 3600.0)
    assert reading.entered_us == _entered(10 * 3600.0) and reading.notes == ()
    assert [(pid, round(rss), round(anon)) for pid, rss, anon in reading.procs] == [
        (MAIN_PID, 462, 443), (BUILDER_PID, 258, 241)], "按常驻内存从大到小"
    show = env.runner.calls[0]
    assert show[:2] == ["/usr/bin/systemctl", "show"] and show[-2:] == ["--", SERVICE]
    assert [show[i + 1] for i, tok in enumerate(show) if tok == "-p"] == list(wd._SHOW_PROPS)
    assert reading.same_process_as(wd.take_reading(SERVICE, env.system()))
    env.runner.restart_elsewhere()
    assert not reading.same_process_as(wd.take_reading(SERVICE, env.system()))


def test_identity_needs_both_fields_on_both_sides():
    known = _reading(entered_us=5, main_pid=7)
    assert known.same_process_as(_reading(entered_us=5, main_pid=7))
    for other in (_reading(entered_us=0, main_pid=7), _reading(entered_us=5, main_pid=0), _reading(entered_us=6, main_pid=7)):
        assert not known.same_process_as(other) and not other.same_process_as(known)
    blank = _reading(entered_us=0, main_pid=0)
    assert not blank.same_process_as(blank), "两边都读不到不能当成「没变」"


def test_pending_job_is_read_and_blocks_a_restart(tmp_path):
    """Review P2:服务名下已经有一个没做完的 systemd 作业(别处,或上一轮没等到结果的那次提交的),不重复提交。"""
    env = Env(tmp_path)
    assert wd.take_reading(SERVICE, env.system()).job == ""
    for raw, want in (("0", ""), ("4242", "4242"), ("4242 /org/freedesktop/systemd1/job/4242", "4242 /org/freedesktop/systemd1/job/4242")):
        env.runner.job = raw
        assert wd.take_reading(SERVICE, env.system()).job == want, "看不懂的非空内容也按「有作业」算"
    busy = _decide(_reading(job="4242"))
    assert busy.action == "blocked" and "还没做完的 systemd 作业(编号 4242)" in busy.reason and "不重复提交" in busy.reason
    assert _decide(_reading(job="")).action == "restart"
    assert _decide(_reading(job="4242", avail_mb=600.0)).action == "ok", "内存不低时不看这个"


@pytest.mark.parametrize("name", list(wd._SHOW_PROPS))
def test_a_field_missing_from_systemctl_output_is_a_reading_failure(tmp_path, name):
    """Review P2:向 systemctl 要的项整行缺失,不等于「空」。缺了 Job 就不知道有没有没做完的作业,不能当成没有;
    别的项同理。一律按读数失败(退出码 2),不重启。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.omit = {name}
    with pytest.raises(wd.ReadError, match=f"缺了 {name}"):
        wd.service_props(SERVICE, env.system())
    assert env.run() == wd.EXIT_USAGE and env.run(execute=False) == wd.EXIT_USAGE
    assert "读数失败" in env.text() and f"缺了 {name}" in env.text() and env.runner.restarts() == 0
    env.runner.omit = set(wd._SHOW_PROPS) - {"LoadState"}
    env.runner.load = "not-found"
    assert env.run() == wd.EXIT_USAGE and "不存在或没加载" in env.lines[-1], "服务不存在时先说这个"


def test_take_reading_tolerates_vanished_process_and_missing_cgroup_files(tmp_path):
    env = Env(tmp_path)
    (env.cg / "cgroup.procs").write_text(f"{MAIN_PID}\n999999\n", encoding="ascii")   # 999999 已退出
    (env.cg / "memory.stat").unlink()
    reading = wd.take_reading(SERVICE, env.system())
    assert [pid for pid, _, _ in reading.procs] == [MAIN_PID]
    assert reading.service_anon_mb is None and round(reading.service_mb) == 756

    env.runner.control_group = ""   # 服务没在跑时 systemd 不给 cgroup
    reading = wd.take_reading(SERVICE, env.system())
    assert reading.service_mb is None and reading.procs == ()

    env.runner.control_group = "/system.slice/../../etc"   # 不跟着带 .. 的路径走
    assert wd.take_reading(SERVICE, env.system()).service_mb is None


def test_inactive_service_has_no_uptime_but_keeps_its_last_start_time(tmp_path):
    env = Env(tmp_path, runner=FakeRunner(active="failed"))
    reading = wd.take_reading(SERVICE, env.system())
    assert reading.active_state == "failed" and reading.uptime_s is None and reading.main_pid == 0
    assert reading.entered_us == _entered(10 * 3600.0)


@pytest.mark.parametrize("setup, word", [
    ("no_meminfo", "读不到"),
    ("no_memavailable", "没有 MemAvailable"),
    ("not_found", "不存在或没加载"),
    ("show_rc", "退出码 1"),
    ("no_systemctl", "执行失败"),
    ("other_workdir", "服务名可能写错了"),
    ("no_workdir", "服务名可能写错了"),
])
def test_reading_failures_exit_2_without_touching_anything(tmp_path, setup, word):
    runner = FakeRunner(load="not-found" if setup == "not_found" else "loaded",
                        show_rc=1 if setup == "show_rc" else 0,
                        raise_on="show" if setup == "no_systemctl" else None)
    env = Env(tmp_path, avail_mb=100.0, runner=runner)
    if setup == "no_meminfo":
        (env.proc / "meminfo").unlink()
    elif setup == "no_memavailable":
        (env.proc / "meminfo").write_text("MemTotal: 1646360 kB\n", encoding="ascii")
    elif setup == "other_workdir":
        runner.workdir = "/etc/nginx"        # 服务名写成了别的服务
    elif setup == "no_workdir":
        runner.workdir = ""
    assert env.run() == wd.EXIT_USAGE
    assert env.run(execute=False) == wd.EXIT_USAGE
    assert word in env.text() and env.runner.restarts() == 0 and env.sleeps == []


def test_service_working_directory_is_compared_by_real_path(tmp_path):
    env = Env(tmp_path, avail_mb=615.0)
    link = tmp_path / "app-link"
    link.symlink_to(env.app, target_is_directory=True)
    env.runner.workdir = str(link)
    assert env.run() == wd.EXIT_OK, "经符号链接指到同一个目录算同一个"


def test_without_script_path_dry_run_says_so_and_execute_refuses(tmp_path):
    env = Env(tmp_path, avail_mb=150.0, service_mb=1100.0)
    env.app_dir = None                    # 经标准输入运行
    env.runner.workdir = "/somewhere/else"
    assert env.run(execute=False) == wd.EXIT_OK
    assert "没核服务的工作目录" in env.text()
    before = len(env.runner.calls)
    assert env.run() == wd.EXIT_USAGE
    assert "--execute 不执行" in env.text() and len(env.runner.calls) == before


def test_default_app_dir_is_the_parent_of_scripts(monkeypatch):
    assert wd.System().app_dir == ROOT
    for placeholder in ("<stdin>", "<string>", ""):
        monkeypatch.setattr(wd, "__file__", placeholder)
        assert wd.System().app_dir is None, "经标准输入运行时 __file__ 只是占位名,不能拿它推项目目录"
    monkeypatch.delattr(wd, "__file__")
    assert wd.System().app_dir is None


def test_deploy_lock_is_the_fixed_path_the_deploy_scripts_use(monkeypatch, tmp_path):
    """Review P2:看门狗锁的必须和部署锁的是同一个文件。deploy.sh 把路径写死了,看门狗也用这个固定路径,不看环境变量。"""
    monkeypatch.setenv("FC_DEPLOY_LOCK", str(tmp_path / "elsewhere.lock"))
    monkeypatch.setenv("FC_DEPLOY_LOCK_OPTIONAL", "1")
    assert wd.System().deploy_lock == Path("/run/lock/fund-cockpit-deploy.lock") == Path(wd.DEPLOY_LOCK)
    assert f"exec 9>>{wd.DEPLOY_LOCK}\n" in (ROOT / "scripts" / "deploy.sh").read_text(encoding="utf-8"), \
        "deploy.sh 远端脚本拿排他锁的那个文件"
    assert f"${{FC_DEPLOY_LOCK:-{wd.DEPLOY_LOCK}}}" in (ROOT / "scripts" / "cron_run.sh").read_text(encoding="utf-8")
    monkeypatch.delenv("FC_SNAPSHOT_ROOT", raising=False)
    lock = subprocess.run(
        ["sh", str(ROOT / "scripts/backend_snapshot.sh"), "lock-path", str(tmp_path / "backup"), str(tmp_path), SERVICE],
        check=True, capture_output=True, text=True,
    )
    assert Path(lock.stdout.strip()) == wd.System().deploy_lock, "生产还原与看门狗使用同一把部署锁"
    assert "FC_DEPLOY_LOCK" not in _SCRIPT.read_text(encoding="utf-8"), "脚本里没有改部署锁路径的开关"


# ── 不需要动 / 被拦下 ────────────────────────────────────────────────────
def test_not_low_does_nothing_and_logs_one_reading_line(tmp_path):
    env = Env(tmp_path, avail_mb=615.0)
    assert env.guard() == wd.EXIT_OK
    assert len(env.lines) == 1
    line = env.lines[0]
    assert re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \[mem_watchdog\] check=guard stage=first avail_mb=615 below_mb=200 ", line)
    for part in ("service_mb=756", "service_anon_mb=695", "service_state=active", f"main_pid={MAIN_PID}", "uptime_min=600",
                 f"procs={MAIN_PID}:462/443,{BUILDER_PID}:258/241", "decision=ok"):
        assert part in line
    assert env.runner.restarts() == 0 and env.runner.count("curl") == 0 and env.sleeps == [], "平时不等、不问就绪地址"
    assert env.files() == ["run"], "不需要动的一轮什么文件都不建(锁只在复核与动手时才拿)"


def test_blocked_exits_3_without_waiting(tmp_path):
    env = Env(tmp_path, avail_mb=150.0, service_mb=1100.0, runner=FakeRunner(uptime_s=3600.0))
    assert env.guard() == wd.EXIT_BLOCKED
    assert "不重复重启" in env.text() and "decision=blocked" in env.lines[0]
    assert env.runner.restarts() == 0 and env.sleeps == [] and not env.deploy_lock.exists()


def test_restart_right_after_restart_is_blocked_by_uptime(tmp_path):
    """重启后可用内存仍低(阈值设高了 / 别的东西在占):这一轮如实报 3;新进程运行不满下限,下一轮也不会接着再重启。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.recover_to = None
    assert env.run() == wd.EXIT_BLOCKED and env.runner.restarts() == 1
    assert env.run() == wd.EXIT_BLOCKED and "不重复重启" in env.text()
    assert env.runner.restarts() == 1


# ── dry-run ─────────────────────────────────────────────────────────────
def test_dry_run_reports_but_does_not_wait_restart_or_create_anything(tmp_path):
    env = Env(tmp_path, avail_mb=150.0, service_mb=1100.0)
    assert env.guard(execute=False) == wd.EXIT_OK
    assert "decision=restart" in env.lines[0]
    assert any("先等 10 分钟再读一次" in line and "dry-run" in line and "--execute" in line for line in env.lines)
    assert env.lines[-1].endswith(f"就绪地址 {READY_URL} 现在返回 200")
    assert env.runner.restarts() == 0 and env.runner.count("curl") == 1 and env.runner.shows == 1 and env.sleeps == []
    assert env.files() == ["run"], "dry-run 不建任何文件(连锁文件也不建)"
    assert env.run(execute=False) == wd.EXIT_OK and any("动手前再读一次" in line for line in env.lines)


def test_dry_run_blocked_still_exits_3(tmp_path):
    env = Env(tmp_path, avail_mb=470.0, service_mb=600.0)
    assert env.run(execute=False) == wd.EXIT_BLOCKED
    assert env.files() == ["run"]


@pytest.mark.parametrize("ready, code, word", [
    (("200", 0), wd.EXIT_OK, "现在返回 200"),
    (("503", 0), wd.EXIT_OK, "明确回答现在没就绪"),
    (("000", 7), wd.EXIT_USAGE, "连不上"),
    (("000", 6), wd.EXIT_USAGE, "主机名解析不了"),
    (("000", 35), wd.EXIT_USAGE, "TLS 握手失败"),
    (("000", 52), wd.EXIT_USAGE, "没有回内容"),
    (("404", 0), wd.EXIT_USAGE, "返回 404"),
    (("303", 0), wd.EXIT_USAGE, "返回 303"),
    (("500", 0), wd.EXIT_USAGE, "返回 500"),
    (("502", 0), wd.EXIT_USAGE, "返回 502"),
    (("", 0), wd.EXIT_USAGE, "返回 (空)"),
    (("000", 28), wd.EXIT_USAGE, "没有回答"),
    (("200", 28), wd.EXIT_USAGE, "没有回答"),
    (("000", 2), wd.EXIT_USAGE, "curl 退出码 2"),
])
def test_dry_run_self_check_passes_only_on_a_readyz_answer(tmp_path, ready, code, word):
    env = Env(tmp_path, avail_mb=615.0, runner=FakeRunner(ready=(ready,)))
    assert env.run(execute=False) == code
    assert word in env.lines[-1] and env.runner.count("curl") == 1
    assert ("核对不过" in env.lines[-1]) == (code == wd.EXIT_USAGE)
    assert env.runner.restarts() == 0 and env.files() == ["run"]


@pytest.mark.parametrize("fault", ["curl", "hang"])
def test_dry_run_self_check_fails_when_the_probe_cannot_run(tmp_path, fault):
    """本机没有 curl(或它卡死)时,安装自检不能说「服务在答」并返回 0。"""
    runner = FakeRunner(raise_on="curl") if fault == "curl" else FakeRunner(curl_hangs=True)
    env = Env(tmp_path, avail_mb=615.0, runner=runner)
    assert env.run(execute=False) == wd.EXIT_USAGE
    assert "探测程序没跑成" in env.lines[-1] and "这次确认不了" in env.lines[-1]
    assert "服务在答" not in env.text() and "现在返回" not in env.text()


@pytest.mark.parametrize("runner", [FakeRunner(uptime_s=120.0), FakeRunner(active="inactive")])
def test_dry_run_self_check_fails_when_service_is_not_settled(tmp_path, runner):
    env = Env(tmp_path, avail_mb=615.0, runner=runner)
    assert env.run(execute=False) == wd.EXIT_USAGE
    assert "这次核不了" in env.lines[-1] and env.runner.count("curl") == 0


def test_dry_run_blocked_and_self_check_failure_exit_2(tmp_path):
    env = Env(tmp_path, avail_mb=470.0, service_mb=600.0, runner=FakeRunner(ready=(("000", 7),)))
    assert env.run(execute=False) == wd.EXIT_USAGE, "2 排在 3 前面"


def test_probe_never_uses_proxy_or_default_config(tmp_path, monkeypatch):
    """探测只发给本机就绪接口 —— 不读 curl 默认配置、不走代理、不跟随跳转、不继承环境变量。"""
    for name in ("http_proxy", "HTTPS_PROXY", "ALL_PROXY", "CURL_HOME", "SSLKEYLOGFILE"):
        monkeypatch.setenv(name, "http://proxy.invalid:3128" if "PROXY" in name.upper() else str(tmp_path / "leak"))
    env = Env(tmp_path, avail_mb=470.0)
    assert env.run(execute=False) == wd.EXIT_OK
    assert env.run() == wd.EXIT_OK and len(env.runner.curls()) == 2, "安装自检与重启后等就绪用的是同一个探测"
    for argv in env.runner.curls():
        assert argv == ["/usr/bin/curl", "-q", "-s", "-o", "/dev/null", "-w", "%{http_code}",
                        "--noproxy", "*", "--max-time", "5.000", READY_URL]
    assert env.runner.curl_envs == [{"PATH": os.environ["PATH"], "LC_ALL": "C"}] * 2
    assert not (tmp_path / "leak").exists()


# ── 路径误填:只看不动 ───────────────────────────────────────────────────
@pytest.mark.parametrize("which", ["lock", "deploy_lock"])
@pytest.mark.parametrize("kind", ["nonempty_directory", "empty_directory", "symlink", "fifo"])
def test_a_lock_path_that_is_not_a_plain_file_is_left_alone(tmp_path, which, kind):
    """Review P1:路径误填成目录,dry-run 不能通过、执行时更不能把整个目录改名。两种方式都以 2 退出,那个东西原样不动。"""
    env = Env(tmp_path, avail_mb=150.0, service_mb=1100.0)
    path = env.lock if which == "lock" else env.deploy_lock
    victim = tmp_path / "victim.txt"
    victim.write_text("别动我", encoding="utf-8")
    if kind.endswith("directory"):
        path.mkdir()
        if kind == "nonempty_directory":
            (path / "data.json").write_text("业务数据", encoding="utf-8")
            (path / "sub").mkdir()
    elif kind == "symlink":
        path.symlink_to(victim)
    else:
        os.mkfifo(path)
    before = env.files()
    assert env.run(execute=False) == wd.EXIT_USAGE, "dry-run 的安装自检就要拦下"
    assert "不是普通文件" in env.text() and "不会去动它" in env.text()
    assert env.run() == wd.EXIT_USAGE and env.guard() == wd.EXIT_USAGE
    assert "锁的配置不对,本轮没跑" in env.text() and env.runner.restarts() == 0 and env.sleeps == [], "每一轮开头就拦下,不等"
    env.set_memory(avail_mb=900.0)
    assert env.run() == wd.EXIT_USAGE, "内存正常的一轮也要报出来,不等到真要重启那一刻才发现"
    assert env.files() == before, "没有新建、改名、移动、删除任何东西"
    assert not list(tmp_path.rglob("*.corrupt")) and victim.read_text(encoding="utf-8") == "别动我"
    if kind == "nonempty_directory":
        assert (path / "data.json").read_text(encoding="utf-8") == "业务数据" and (path / "sub").is_dir()


def test_lock_directory_must_already_exist(tmp_path):
    env = Env(tmp_path, avail_mb=150.0, service_mb=1100.0)
    env.lock = tmp_path / "missing" / "dir" / "mem_watchdog.lock"
    assert env.run(execute=False) == wd.EXIT_USAGE and env.run() == wd.EXIT_USAGE
    assert "不存在" in env.text() and not (tmp_path / "missing").exists(), "不替人建目录"
    assert env.runner.restarts() == 0


def test_lock_file_swapped_for_a_fifo_after_the_type_check_does_not_hang(tmp_path, monkeypatch):
    env = Env(tmp_path, avail_mb=150.0, service_mb=1100.0)
    regular = tmp_path / "regular"
    regular.write_text("", encoding="utf-8")
    os.mkfifo(env.lock)
    real_lstat = os.lstat

    def lstat(path, *args, **kwargs):
        return real_lstat(regular if Path(path) == env.lock else path, *args, **kwargs)

    monkeypatch.setattr(wd.os, "lstat", lstat)
    assert env.run() == wd.EXIT_USAGE
    monkeypatch.setattr(wd.os, "lstat", real_lstat)
    assert "打不开" in env.text() and stat.S_ISFIFO(os.lstat(env.lock).st_mode) and env.runner.restarts() == 0


@pytest.mark.parametrize("how", ["same_path", "symlinked_directory", "hard_link"])
def test_the_two_locks_must_not_be_the_same_file(tmp_path, how):
    """Review P2:两把锁指到同一个文件时,cron_run.sh 自己拿着的部署共享锁会被当成「别的一轮」,巡检永远做不成。
    自检与执行都要拒绝,包括不同写法指到同一个文件的情况。"""
    env = Env(tmp_path, avail_mb=150.0, service_mb=1100.0)
    if how == "same_path":
        env.lock = env.deploy_lock
    elif how == "symlinked_directory":
        alias = tmp_path / "alias"
        alias.symlink_to(env.run_dir, target_is_directory=True)
        env.deploy_lock.write_text("", encoding="utf-8")
        env.lock = alias / "deploy.lock"
    else:
        env.deploy_lock.write_text("", encoding="utf-8")
        os.link(env.deploy_lock, env.lock)
    before = env.files()
    assert env.run(execute=False) == wd.EXIT_USAGE and "指到了同一个文件" in env.text()
    with open(env.deploy_lock, "a", encoding="utf-8") as wrapper:
        fcntl.flock(wrapper.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)      # cron_run.sh 进来时就拿着部署共享锁
        assert env.run() == wd.EXIT_USAGE and env.guard() == wd.EXIT_USAGE
    assert "锁的配置不对,本轮没跑" in env.text() and "另一轮" not in env.text()
    assert env.runner.restarts() == 0 and env.sleeps == []
    assert sorted(set(env.files()) - set(before)) in ([], ["run/deploy.lock"])


def test_existing_regular_lock_file_content_is_never_changed(tmp_path):
    """就算 --lock-file 误填成一个有内容的普通文件,也只是在它上面加锁,不截断、不写入。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.lock.write_text("这其实是别的文件", encoding="utf-8")
    assert env.run() == wd.EXIT_OK and env.runner.restarts() == 1
    assert env.lock.read_text(encoding="utf-8") == "这其实是别的文件"


# ── 确认:同一轮里读两次 ──────────────────────────────────────────────────
def _stages(env):
    return [re.search(r"stage=(\w+)", line).group(1) for line in env.lines if "stage=" in line]


def test_guard_waits_then_rechecks_and_restarts_when_still_low(tmp_path):
    env = Env(tmp_path, avail_mb=180.0, service_mb=1100.0)
    assert env.guard() == wd.EXIT_OK
    assert env.sleeps[0] == TEN_MIN, "发现偏低后原地等 10 分钟"
    assert env.runner.systemctl_actions() == ["show", "show", "show", "try-restart", "show", "show"], \
        "读数 → (等)→ 到点复核 → 动手前复核 → 重启 → 回读 → 收尾读数"
    assert _stages(env) == ["first", "confirm", "recheck", "after"]
    text = env.text()
    assert "10 分钟后再读一次,仍然偏低才重启" in text and "→ 动手重启 fund-cockpit" in text
    assert f"outcome={wd.RESTARTED}" in text and "已确认换了进程" in text and "服务就绪" in text


def test_guard_does_not_restart_when_memory_recovers_during_the_wait(tmp_path):
    """180 → (等 10 分钟)→ 260:中间内存已经恢复,不重启。"""
    env = Env(tmp_path, avail_mb=180.0, service_mb=1100.0)
    env.on_sleep = lambda seconds: env.set_memory(avail_mb=260.0)
    assert env.guard() == wd.EXIT_OK
    assert env.sleeps == [TEN_MIN] and env.runner.restarts() == 0
    assert "复核后不重启" in env.text() and "不低于 200 MB" in env.text() and "动手重启" not in env.text()
    assert _stages(env) == ["first", "confirm"] and "stage=confirm avail_mb=260" in env.text()
    assert env.files() == ["run"], "到点那次读数就结束了,没去拿锁"


def test_confirmation_is_read_on_time_even_when_the_mutex_is_busy(tmp_path):
    """Review P1:首次 180;第 10 分钟已恢复到 260,但互斥锁正被别的一轮占着;第 12 分钟放锁时内存又掉回 180。
    到点那次读数不能被等锁挤掉:第 10 分钟读到 260 就该结束,不能等到拿到锁才读、然后重启。"""
    env = Env(tmp_path, avail_mb=180.0, service_mb=1100.0)
    state = {"held": os.open(env.lock, os.O_WRONLY | os.O_CREAT, 0o600), "waited": 0.0}
    fcntl.flock(state["held"], fcntl.LOCK_EX | fcntl.LOCK_NB)

    def timeline(seconds):
        if seconds == TEN_MIN:
            env.set_memory(avail_mb=260.0)             # 第 10 分钟:已经恢复
            return
        state["waited"] += seconds                     # 之后的等待都是在等互斥锁
        if state["waited"] >= 120.0 and state["held"] is not None:
            env.set_memory(avail_mb=180.0)             # 第 12 分钟:又掉回去,占锁的那一轮同时放了锁
            os.close(state["held"])
            state["held"] = None

    env.on_sleep = timeline
    try:
        assert env.guard() == wd.EXIT_OK
    finally:
        if state["held"] is not None:
            os.close(state["held"])
    assert env.runner.restarts() == 0 and env.sleeps == [TEN_MIN], "到点读到已恢复就结束,根本不去等锁"
    assert _stages(env) == ["first", "confirm"] and "stage=confirm avail_mb=260" in env.text()
    assert "到点复核后不重启" in env.text()


def test_still_low_at_confirmation_then_recovered_while_waiting_for_the_mutex(tmp_path):
    """到点仍然偏低才去等互斥锁;等锁期间内存恢复了,拿到锁后的那次读数照样拦下。"""
    env = Env(tmp_path, avail_mb=180.0, service_mb=1100.0)
    state = {"held": os.open(env.lock, os.O_WRONLY | os.O_CREAT, 0o600)}
    fcntl.flock(state["held"], fcntl.LOCK_EX | fcntl.LOCK_NB)

    def timeline(seconds):
        if seconds == TEN_MIN or state["held"] is None:
            return
        env.set_memory(avail_mb=260.0)                 # 等锁的第一拍:内存恢复了,占锁的那一轮也放了锁
        os.close(state["held"])
        state["held"] = None

    env.on_sleep = timeline
    try:
        assert env.guard() == wd.EXIT_OK
    finally:
        if state["held"] is not None:
            os.close(state["held"])
    assert env.runner.restarts() == 0 and _stages(env) == ["first", "confirm", "recheck"]
    assert "stage=confirm avail_mb=180" in env.text() and "stage=recheck avail_mb=260" in env.text()
    assert "动手前复核后不重启" in env.text()


def test_confirmation_read_failure_means_no_restart(tmp_path):
    env = Env(tmp_path, avail_mb=180.0, service_mb=1100.0)

    def break_show(seconds):
        env.runner.show_rc = 1

    env.on_sleep = break_show
    assert env.guard() == wd.EXIT_USAGE
    assert env.runner.restarts() == 0 and "到点复核读数失败" in env.text() and env.files() == ["run"]


def test_routine_rechecks_immediately_without_waiting(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    assert env.run() == wd.EXIT_OK
    assert TEN_MIN not in env.sleeps and env.runner.restarts() == 1
    assert env.runner.systemctl_actions()[:3] == ["show", "show", "try-restart"], "不等也照样在动手前再读一次"


def test_each_run_stands_alone(tmp_path):
    """前几轮 Review 的场景:上一轮偏低、上一轮没跑成、阈值改过、短时间连跑 —— 都影响不到这一轮,因为没有跨轮的记录。"""
    env = Env(tmp_path, avail_mb=190.0, service_mb=1100.0)
    env.on_sleep = lambda seconds: env.set_memory(avail_mb=260.0)        # 每一轮等的时候内存都恢复了
    for below in ("200", "200", "150", "200"):                           # 连跑四轮,中间还调过阈值
        env.set_memory(avail_mb=140.0)
        assert env.guard(below=below) == wd.EXIT_OK
    assert env.runner.restarts() == 0, "每一轮自己的第二次读数都不低,谁也凑不出一次重启"
    assert env.files() == ["run"], "没有任何状态文件;到点那次读数就结束的轮次连锁文件都不建"
    env.on_sleep = None
    env.set_memory(avail_mb=140.0)
    assert env.guard(below="150") == wd.EXIT_OK and env.runner.restarts() == 1, "同一轮里两次都低才重启"
    assert env.files() == ["run", "run/deploy.lock", "run/mem_watchdog.lock"], "动过手的一轮也只多出两个空锁文件"


def test_service_restarted_elsewhere_during_the_wait_is_not_restarted_again(tmp_path):
    """读数之后服务被别处重启(新进程才跑了 3 秒),不能再重启一次。"""
    env = Env(tmp_path, avail_mb=180.0, service_mb=1100.0)
    env.on_sleep = lambda seconds: env.runner.restart_elsewhere()
    assert env.guard() == wd.EXIT_BLOCKED
    assert env.runner.restarts() == 0 and env.runner.count("curl") == 0
    assert "复核后不重启" in env.text() and f"主进程 {MAIN_PID} → {MAIN_PID + 1000}" in env.text()
    assert "不重复重启" in env.text()


def test_a_different_process_is_never_restarted_even_without_an_uptime_floor(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.after_show[1] = env.runner.restart_elsewhere
    assert env.run("--min-uptime-minutes", "0") == wd.EXIT_BLOCKED
    assert env.runner.restarts() == 0 and "判断依据的是换进程之前的读数" in env.text()


def test_service_stopped_before_the_recheck_is_not_touched(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.after_show[1] = env.runner.stop
    assert env.run() == wd.EXIT_BLOCKED
    assert env.runner.restarts() == 0 and "不在运行状态" in env.text() and env.runner.active == "inactive"
    assert "核对不了还是不是第一次读数时的那个进程" in env.text() and "已经不是第一次读数时的那个进程" not in env.text(), \
        "服务停了以后读不到主进程号:如实说核对不了,不说成「换了进程」"


def test_recheck_read_failure_means_no_restart(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)

    def break_show():
        env.runner.show_rc = 1

    env.runner.after_show[1] = break_show
    assert env.run() == wd.EXIT_USAGE
    assert env.runner.restarts() == 0 and "动手前复核读数失败" in env.text()


# ── 与部署 / 还原共用部署锁 ──────────────────────────────────────────────
def test_restart_is_skipped_while_a_deploy_holds_the_deploy_lock(tmp_path):
    """Review P2:可控的重启入口共用一把锁 —— 部署 / 还原拿着排他锁时,看门狗不重启。"""
    env = Env(tmp_path, avail_mb=470.0)
    with open(env.deploy_lock, "a", encoding="utf-8") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert env.run() == wd.EXIT_BLOCKED
        assert env.runner.restarts() == 0 and env.runner.shows == 1, "连动手前那次读数都不做"
        assert "部署锁被别的进程独占着" in env.text()
    assert env.run() == wd.EXIT_OK and env.runner.restarts() == 1


def test_deploy_cannot_start_between_the_recheck_and_the_restart(tmp_path):
    """从动手前那次读数到本轮结束,看门狗一直拿着共享锁:这期间排他锁拿不到。"""
    env = Env(tmp_path, avail_mb=470.0)
    seen = []

    def try_exclusive():
        with open(env.deploy_lock, "a", encoding="utf-8") as probe:
            try:
                fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                seen.append("got")
            except OSError:
                seen.append("blocked")

    env.runner.after_show[2] = try_exclusive       # 第 2 次 show 就是动手前复核
    env.runner.after_show[3] = try_exclusive       # 第 3 次是重启后的回读
    assert env.run() == wd.EXIT_OK and seen == ["blocked", "blocked"]
    try_exclusive()
    assert seen[-1] == "got", "本轮结束后锁放掉了"


def test_shared_deploy_lock_held_by_the_cron_wrapper_does_not_block(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    with open(env.deploy_lock, "a", encoding="utf-8") as wrapper:
        fcntl.flock(wrapper.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)   # cron_run.sh 跑任务时拿的就是共享锁
        assert env.run() == wd.EXIT_OK and env.runner.restarts() == 1


def test_unusable_deploy_lock_is_a_fault(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    env.deploy_lock = tmp_path / "no-such-dir" / "deploy.lock"
    assert env.run() == wd.EXIT_USAGE
    assert env.runner.restarts() == 0 and "部署锁核对不过" in env.text() and "这是故障" in env.text()
    assert env.run(execute=False) == wd.EXIT_USAGE, "dry-run 的安装自检同样拦下"
    assert not (tmp_path / "no-such-dir").exists()


def test_deploy_lock_that_cannot_be_locked_at_action_time_is_a_fault(tmp_path, monkeypatch):
    env = Env(tmp_path, avail_mb=470.0)
    real_flock = fcntl.flock

    def flock(fd, operation):
        if operation & fcntl.LOCK_SH:
            raise OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        return real_flock(fd, operation)

    monkeypatch.setattr(wd.fcntl, "flock", flock)
    assert env.run() == wd.EXIT_USAGE
    assert "部署锁拿不了" in env.text() and env.runner.restarts() == 0


# ── 重启与回读 ──────────────────────────────────────────────────────────
def test_execute_restarts_waits_ready_and_logs_each_step(tmp_path):
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(ready=("000", "502", "200")))
    assert env.run() == wd.EXIT_OK
    assert env.runner.restarts() == 1
    restart = next(argv for argv in env.runner.calls if argv[1:2] == ["try-restart"])
    assert restart == ["/usr/bin/systemctl", "try-restart", "--", SERVICE]
    curls = env.runner.curls()
    assert len(curls) == 3 and env.sleeps == [3.0, 3.0]
    assert curls[0][-3:] == ["--max-time", "5.000", READY_URL], "http 地址不带 -k"
    text = env.text()
    assert "→ 动手重启 fund-cockpit" in text and "已确认换了进程" in text and "服务就绪" in text
    assert "stage=after avail_mb=900" in text
    assert sum("动手重启" in line for line in env.lines) == 1 and sum("已确认换了进程" in line for line in env.lines) == 1


def test_https_ready_url_uses_insecure_flag(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    assert env.run("--ready-url", "https://127.0.0.1:8765/readyz") == wd.EXIT_OK
    assert env.runner.curls()[0][-2:] == ["-k", "https://127.0.0.1:8765/readyz"]


@pytest.mark.parametrize("effect, state", [
    ("stopped_before", "inactive"), ("stopped_start_skipped", "inactive"),
    ("failed_before", "failed"), ("failed_start", "failed"),
])
def test_not_running_after_the_command_is_never_attributed(tmp_path, effect, state):
    """回读是 inactive 或 failed、进入运行状态的时刻没变,各对应两种经过:复核之后、命令之前它自己停了 / 挂了 / 被人停了
    (try-restart 不动没在运行的服务);或者这次重启把它停了、之后没起来(启动失败,或启动条件不满足被跳过)。
    回读结果分不出来,所以既不能说「这次没有重启」,也不能说「新进程没起来」—— 一律结果未确认(退出码 1),留给人看。"""
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(restart_effect=effect))
    assert env.run() == wd.EXIT_RESTART_FAILED
    assert env.runner.restarts() == 1 and env.runner.count("curl") == 0
    assert not any(argv[1:2] in (["restart"], ["start"]) for argv in env.runner.calls), "只用 try-restart,不把停掉的服务拉起来"
    text = env.text()
    assert f"outcome={wd.UNCONFIRMED}" in text and f"现在的状态是 {state}" in text and "没有再进入过运行状态" in text
    assert "try-restart 不动没在运行的服务" in text and "也可能是这次重启停了它之后没有起来" in text
    assert "这次没有重启" not in text and "新进程没进入运行状态" not in text and "已确认换了进程" not in text
    assert env.runner.active == state
    assert not hasattr(wd, "STOPPED") and not hasattr(wd, "START_FAILED"), "肯定的结论只剩「确认换了进程」"


@pytest.mark.parametrize("effect, outcome, word, settle_sleeps", [
    ("reloading_same", wd.UNCONFIRMED, "结果未确认", wd.SETTLE_TRIES - 1),
    ("noop", wd.UNCONFIRMED, "结果未确认", 0),
    ("restarted_then_stopped", wd.UNCONFIRMED, "之后又进入过运行状态", 0),
    ("restarted_then_failed", wd.UNCONFIRMED, "之后又进入过运行状态", 0),
])
def test_results_without_enough_evidence_are_unconfirmed_and_exit_1(tmp_path, effect, outcome, word, settle_sleeps):
    """Review P2:回读是 reloading 且启动时刻没变不能算「已确认换了进程」;服务重新进入过运行状态、随后变成 inactive,
    不能断言「这次没有重启」—— 证据不足一律记为结果未确认。"""
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(restart_effect=effect))
    assert env.run() == wd.EXIT_RESTART_FAILED
    assert f"outcome={outcome}" in env.text() and word in env.text()
    assert "已确认换了进程" not in env.text() and "这次没有重启" not in env.text()
    assert env.runner.count("curl") == 0 and env.sleeps == [wd.SETTLE_PAUSE_SECONDS] * settle_sleeps


@pytest.mark.parametrize("effect, state", [
    ("stopped_no_timestamp", "inactive"), ("failed_no_timestamp", "failed"), ("active_no_timestamp", "active"),
])
def test_without_both_timestamps_no_conclusion_is_drawn(tmp_path, effect, state):
    """Review P2:回读拿不到「进入运行状态的时刻」时没有比较依据,inactive 不能记成「命令没动它」,
    failed 不能记成「新进程没起来」,active 也不能算确认换了进程 —— 一律结果未确认。"""
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(restart_effect=effect))
    assert env.run() == wd.EXIT_RESTART_FAILED
    text = env.text()
    assert f"outcome={wd.UNCONFIRMED}" in text and f"现在的状态是 {state}" in text and "读不到进入运行状态的时刻" in text
    assert "这次没有重启" not in text and "新进程没进入运行状态" not in text and "已确认换了进程" not in text


def test_restart_service_needs_a_valid_time_before_as_well(tmp_path):
    env = Env(tmp_path, runner=FakeRunner(restart_effect="stopped_before"))
    result = wd.restart_service(SERVICE, _reading(entered_us=0), env.system())
    assert result.outcome == wd.UNCONFIRMED and "读不到进入运行状态的时刻" in result.detail
    env = Env(tmp_path, runner=FakeRunner(restart_effect="new_process"))
    env.runner.hide_pid = True
    result = wd.restart_service(SERVICE, _reading(entered_us=_entered(10 * 3600.0)), env.system())
    assert result.outcome == wd.UNCONFIRMED and (result.entered_us, result.main_pid) == (0, 0), "读不到新进程的主进程号也不算确认"
    env = Env(tmp_path)
    result = wd.restart_service(SERVICE, _reading(entered_us=_entered(10 * 3600.0)), env.system())
    assert result.outcome == wd.RESTARTED, "确认换了进程时带回新进程的身份,收尾核对用"
    assert (result.entered_us, result.main_pid) == (env.runner.entered_us, MAIN_PID + 1)


def test_restart_is_confirmed_after_the_service_settles(tmp_path):
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(restart_effect="activating_then_active"))
    assert env.run() == wd.EXIT_OK
    assert env.sleeps[:2] == [wd.SETTLE_PAUSE_SECONDS] * 2 and f"outcome={wd.RESTARTED}" in env.text()


def test_restart_command_failure_exits_1_and_skips_ready_wait(tmp_path):
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(restart_rc=1))
    assert env.run() == wd.EXIT_RESTART_FAILED
    assert env.runner.count("curl") == 0 and "退出码 1" in env.text() and f"outcome={wd.FAILED}" in env.text()


def test_restart_command_missing_exits_1(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.raise_on = "try-restart"
    assert env.run() == wd.EXIT_RESTART_FAILED and "执行失败" in env.text() and f"outcome={wd.FAILED}" in env.text()


def test_restart_command_that_does_not_return_is_unconfirmed(tmp_path):
    """命令在限定时间内没返回,只是脚本不再等了:systemd 里的重启作业不会因此取消,不能记成「命令失败」。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.raise_on = "try-restart:timeout"
    assert env.run() == wd.EXIT_RESTART_FAILED
    text = env.text()
    assert f"outcome={wd.UNCONFIRMED}" in text and "没有返回" in text and "结果未确认" in text
    assert f"outcome={wd.FAILED}" not in text and env.runner.count("curl") == 0


def test_pending_job_after_a_timed_out_command_is_not_submitted_twice(tmp_path):
    """Review P2:systemd 已经收下作业、命令超时、旧进程暂时还是 active。下一轮看到作业没做完,不能对同一个进程再提交一次。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.raise_on, env.runner.job_on_timeout = "try-restart:timeout", "4242"
    assert env.run() == wd.EXIT_RESTART_FAILED and env.runner.restarts() == 1
    env.runner.raise_on = None
    assert env.run() == wd.EXIT_BLOCKED and env.runner.restarts() == 1, "作业还没做完,不重复提交"
    assert "还没做完的 systemd 作业(编号 4242)" in env.text() and "job=4242" in env.text()
    env.runner.job = ""                                 # 那个作业结束了,而进程没换成:这时才轮得到再提交
    assert env.run() == wd.EXIT_OK and env.runner.restarts() == 2


def test_missing_job_field_after_a_timed_out_command_does_not_resubmit(tmp_path):
    """Review P2 的场景:上一轮超时、作业 27 还在,下一轮的读数里偏偏漏了 Job 这一行。不能当成没有作业再提交一次。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.raise_on, env.runner.job_on_timeout = "try-restart:timeout", "27"
    assert env.run() == wd.EXIT_RESTART_FAILED and env.runner.restarts() == 1
    env.runner.raise_on, env.runner.omit = None, {"Job"}
    assert env.run() == wd.EXIT_USAGE and env.runner.restarts() == 1, "缺了 Job 这一项:读数失败,不提交"
    assert "缺了 Job" in env.text()
    env.runner.omit = set()
    assert env.run() == wd.EXIT_BLOCKED and env.runner.restarts() == 1 and "作业(编号 27)" in env.text()


def test_field_missing_at_the_recheck_or_the_readback_never_counts_as_fine(tmp_path):
    """拿到锁之后的那次读数缺项:读数失败、不重启;重启命令之后的回读缺项:结果未确认,不算换了进程。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.after_show[1] = lambda: env.runner.omit.add("Job")
    assert env.run() == wd.EXIT_USAGE
    assert env.runner.restarts() == 0 and "动手前复核读数失败" in env.text() and "缺了 Job" in env.text()
    other = tmp_path / "readback"
    other.mkdir()
    env = Env(other, avail_mb=470.0)
    env.runner.after_show[2] = lambda: env.runner.omit.add("ActiveEnterTimestampMonotonic")
    assert env.run() == wd.EXIT_RESTART_FAILED
    assert f"outcome={wd.UNCONFIRMED}" in env.text() and "回读服务状态失败" in env.text() and env.runner.count("curl") == 0


def test_job_submitted_between_the_readings_is_seen_under_the_lock(tmp_path):
    """第一次读数之后别处提交了作业:拿到锁后的那次读数看得到,不再提交。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.after_show[1] = lambda: setattr(env.runner, "job", "9")
    assert env.run() == wd.EXIT_BLOCKED
    assert env.runner.restarts() == 0 and "动手前复核后不重启" in env.text() and "作业(编号 9)" in env.text()


def test_state_readback_failure_after_restart_is_unconfirmed(tmp_path):
    class Flaky(FakeRunner):
        def __call__(self, argv, **kwargs):
            if argv[1] == "show" and self.restarts():
                self.show_rc = 1          # 重启命令之后回读状态失败
            return super().__call__(argv, **kwargs)

    env = Env(tmp_path, avail_mb=470.0, runner=Flaky())
    assert env.run() == wd.EXIT_RESTART_FAILED
    assert "回读服务状态失败" in env.text() and f"outcome={wd.UNCONFIRMED}" in env.text() and env.runner.count("curl") == 0


def test_reading_failure_after_a_successful_restart_exits_2(tmp_path):
    """重启成了、服务也就绪了,但收尾的读数失败:和别处的读数失败一样报 2,不当成一切正常。"""
    class Flaky(FakeRunner):
        def __call__(self, argv, **kwargs):
            if argv[1] == "show" and self.count("curl"):
                self.show_rc = 1          # 等到就绪之后的那次读数失败
            return super().__call__(argv, **kwargs)

    env = Env(tmp_path, avail_mb=470.0, runner=Flaky())
    assert env.run() == wd.EXIT_USAGE
    text = env.text()
    assert f"outcome={wd.RESTARTED}" in text and "服务就绪" in text and "收尾的读数失败" in text
    assert "stage=after" not in text and env.runner.restarts() == 1


# ── 收尾:就绪之后还得是它、还在跑 ────────────────────────────────────────
def test_service_that_dies_right_after_ready_is_not_reported_as_success(tmp_path):
    """Review P1:/readyz 回了 200 之后服务退出。收尾读数已经写着 service_state=failed、主进程 0,这一轮不能报 0。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.on_ready = lambda: setattr(env.runner, "active", "failed")
    assert env.run() == wd.EXIT_RESTART_FAILED
    text = env.text()
    assert f"outcome={wd.RESTARTED}" in text and "服务就绪" in text and env.runner.restarts() == 1
    after = next(line for line in env.lines if "stage=after" in line)
    assert "service_state=failed" in after and "main_pid=0" in after
    assert "就绪之后服务又不在运行状态了(现在 failed)" in text


@pytest.mark.parametrize("what, word", [
    ("restarted_again", "就绪之后服务又换了一次进程"),
    ("no_timestamp", "读不到服务的主进程号或进入运行状态的时刻"),
    ("no_pid", "读不到服务的主进程号或进入运行状态的时刻"),
])
def test_after_ready_the_running_process_must_be_the_one_just_started(tmp_path, what, word):
    """收尾时服务在运行还不够:得还是这次重启起来的那个进程;核对不了也不能报成成功。"""
    env = Env(tmp_path, avail_mb=470.0)

    def change():
        if what == "restarted_again":
            env.runner.restart_elsewhere()
        elif what == "no_timestamp":
            env.runner.hide_entered = True
        else:
            env.runner.hide_pid = True

    env.runner.on_ready = change
    assert env.run() == wd.EXIT_RESTART_FAILED
    assert word in env.text() and "结果未确认" in env.text() and env.runner.restarts() == 1


def test_restart_that_does_not_bring_memory_back_exits_3(tmp_path):
    """重启成了、服务也还在跑,但可用内存仍然低于阈值:读数上看得见,这一轮不能报 0(也不会再重启一次)。"""
    env = Env(tmp_path, avail_mb=470.0)
    env.recover_to = None
    assert env.run() == wd.EXIT_BLOCKED
    assert env.runner.restarts() == 1 and "重启成了,但可用内存仍然偏低(470 MB,低于 500 MB)" in env.text()
    after = next(line for line in env.lines if "stage=after" in line)
    assert "decision=blocked" in after and "service_state=active" in after


# ── 等就绪 ──────────────────────────────────────────────────────────────
def test_ready_needs_curl_success_and_200(tmp_path):
    """curl 自己超时(退出码 28)时即使已经打印了 200,也不算就绪。"""
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(ready=(("200", 28),)))
    assert env.run("--ready-budget-seconds", "20") == wd.EXIT_RESTART_FAILED
    assert "没等到就绪" in env.text() and "200(curl 退出码 28)" in env.text() and f"outcome={wd.RESTARTED}" in env.text()

    assert wd.Probe("200", 0).ready and not wd.Probe("200", 28).ready and not wd.Probe("200", None, "curl 没跑成").ready
    assert not wd.Probe("204", 0).ready and not wd.Probe("", 0).ready and not wd.Probe("503", 0).ready
    assert wd.Probe("200", 0).answered and wd.Probe("503", 0).answered and not wd.Probe("503", 28).answered
    assert wd.Probe("", 0).describe() == "(空)" and wd.Probe("", None, "curl 没跑成(TimeoutExpired)").describe().startswith("curl 没跑成")
    assert wd.Probe("200", 0).problem() == "" and wd.Probe("503", 0).problem() == ""


def test_curl_that_cannot_run_is_not_ready(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.raise_on = "curl"
    assert env.run("--ready-budget-seconds", "10") == wd.EXIT_RESTART_FAILED
    assert "curl 没跑成(FileNotFoundError)" in env.text()


def test_not_ready_within_budget_exits_1(tmp_path):
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(ready=("000",)))
    assert env.run("--ready-budget-seconds", "20", "--ready-interval-seconds", "3") == wd.EXIT_RESTART_FAILED
    assert env.runner.restarts() == 1, "没等到就绪也不再重启第二次"
    assert 3 <= env.runner.count("curl") <= 7 and sum(env.sleeps) <= 20
    assert "没等到就绪" in env.text() and "000(curl 退出码 7)" in env.text() and "stage=after" not in env.text()


def test_ready_budget_caps_each_request_and_the_total(tmp_path):
    """单次请求的上限配得比总预算还大时,按剩余预算收紧;每次请求都卡满自己的上限,总时长也不超预算。"""
    env = Env(tmp_path, avail_mb=470.0, tick=0.01, runner=FakeRunner(ready=(("000", 28),), probe_uses_full_timeout=True))
    start = env.clock[0]
    code = env.run("--ready-budget-seconds", "20", "--ready-curl-timeout-seconds", "600", "--ready-interval-seconds", "3")
    assert code == wd.EXIT_RESTART_FAILED
    limits = env.runner.curl_limits
    assert limits and all(limit <= 20.0 and hard <= 20.0 for limit, hard in limits)
    assert env.clock[0] - start <= 20.0 + 0.5, "假时钟每问一次走 0.01 秒,留一点余量"
    assert all(pause <= 3.0 for pause in env.sleeps)


def test_ready_budget_is_a_hard_limit_even_when_curl_hangs(tmp_path):
    """剩余预算 2 秒、curl 卡到子进程超时,实际等待不能变成 4 秒 —— 子进程超时也受剩余预算约束。"""
    env = Env(tmp_path, avail_mb=470.0, tick=0.01, runner=FakeRunner(curl_hangs=True))
    start = env.clock[0]
    assert env.run("--ready-budget-seconds", "2", "--ready-curl-timeout-seconds", "600") == wd.EXIT_RESTART_FAILED
    assert env.runner.curl_limits and all(limit <= 2.0 and hard <= 2.0 for limit, hard in env.runner.curl_limits)
    assert env.clock[0] - start <= 2.0 + 0.3 and "curl 没跑成(TimeoutExpired)" in env.text()


def test_tiny_ready_budget_is_not_raised_to_fit_a_request(tmp_path):
    env = Env(tmp_path, avail_mb=470.0, tick=0.01)
    assert env.run("--ready-budget-seconds", "0.05") == wd.EXIT_RESTART_FAILED
    assert env.runner.count("curl") == 0 and "一次都没问成" in env.text()


def test_tiny_curl_timeout_never_becomes_unlimited(tmp_path):
    """curl 的 --max-time 写成 0 是「不限时」:单次上限配得再小,交给 curl 的也不能显示成 0.000;子进程的硬上限照旧按原值算。"""
    env = Env(tmp_path)
    wd.probe_ready(READY_URL, 0.0001, env.system())
    argv = env.runner.curls()[0]
    assert argv[argv.index("--max-time") + 1] == "0.001"
    limit, hard = env.runner.curl_limits[0]
    assert limit == wd.READY_PROBE_MIN_TIMEOUT_SECONDS and hard == pytest.approx(0.0001 + wd.READY_PROBE_GRACE_SECONDS)


def test_ready_budget_caps_the_pause_between_requests(tmp_path):
    env = Env(tmp_path, avail_mb=470.0, runner=FakeRunner(ready=("000",)))
    assert env.run("--ready-budget-seconds", "8", "--ready-interval-seconds", "60") == wd.EXIT_RESTART_FAILED
    assert env.sleeps and max(env.sleeps) <= 8.0 and sum(env.sleeps) <= 8.0


# ── 互斥锁:只罩住「复核 → 动手」──────────────────────────────────────────
def test_guard_waiting_does_not_swallow_the_daily_routine_check(tmp_path):
    """Review P1 的时间表:07:08 兜底读到 180、开始等 10 分钟;07:10 例行读到 300;07:18 兜底复核读到 260。
    例行检查必须照常读数并执行当天的 500 MB 规则,不能因为兜底检查在等就被跳过。"""
    runner = FakeRunner()
    guard = Env(tmp_path, avail_mb=180.0, service_mb=1100.0, runner=runner)
    seen = {}

    def at_0710(seconds):
        if seconds != TEN_MIN:
            return
        routine = Env(tmp_path, avail_mb=300.0, service_mb=1100.0, runner=runner)   # 同一台机器:同样的锁,同一个服务
        seen["code"] = routine.run()
        seen["text"] = routine.text()
        seen["restarts"] = runner.restarts()
        runner.clock = guard.clock
        guard.set_memory(avail_mb=260.0)                                            # 07:18 的读数

    guard.on_sleep = at_0710
    assert guard.guard() == wd.EXIT_OK
    assert seen["code"] == wd.EXIT_OK and "stage=first avail_mb=300 below_mb=500" in seen["text"], "例行检查照常读数"
    assert seen["restarts"] == 1 and "动手重启" in seen["text"], "300 低于 500:当天的例行规则照常执行"
    assert "另一轮" not in seen["text"]
    assert runner.restarts() == 1 and "复核后不重启" in guard.text(), "兜底检查醒来发现已经换了进程,不再重启"


def test_guard_waiting_does_not_block_a_routine_check_that_needs_no_restart(tmp_path):
    runner = FakeRunner()
    guard = Env(tmp_path, avail_mb=180.0, service_mb=1100.0, runner=runner)
    seen = {}

    def at_0710(seconds):
        if seconds != TEN_MIN:
            return
        routine = Env(tmp_path, avail_mb=620.0, service_mb=1100.0, runner=runner)
        seen["code"], seen["text"] = routine.run(), routine.text()
        runner.clock = guard.clock
        guard.set_memory(avail_mb=180.0)

    guard.on_sleep = at_0710
    assert guard.guard() == wd.EXIT_OK and runner.restarts() == 1, "兜底自己两次都低,照常重启"
    assert seen["code"] == wd.EXIT_OK and "stage=first avail_mb=620" in seen["text"]


def test_nothing_is_locked_while_waiting_to_confirm(tmp_path):
    env = Env(tmp_path, avail_mb=180.0, service_mb=1100.0)
    seen = []

    def during_wait(seconds):
        if seconds != TEN_MIN:
            return
        for path in (env.lock, env.deploy_lock):
            fd, result = wd.acquire_lock(path, fcntl.LOCK_EX)
            seen.append(result)
            if fd is not None:
                os.close(fd)

    env.on_sleep = during_wait
    assert env.guard() == wd.EXIT_OK and env.runner.restarts() == 1
    assert seen == ["", ""], "等的那 10 分钟里两把锁都没被占"


def test_run_waits_for_the_mutex_instead_of_skipping(tmp_path):
    """别的一轮正在复核或重启时,这一轮不跳过:等它做完,自己照样复核。"""
    env = Env(tmp_path, avail_mb=470.0)
    held = os.open(env.lock, os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    polls = []

    def release_after_three(seconds):
        polls.append(seconds)
        if len(polls) == 3:
            env.runner.restart_elsewhere()      # 那一轮把服务重启了
            os.close(held)                      # 然后放了锁

    env.on_sleep = release_after_three
    assert env.run() == wd.EXIT_BLOCKED
    assert polls == [wd.ACTION_LOCK_POLL_SECONDS] * 3 and env.runner.restarts() == 0
    text = env.text()
    assert "别的一轮正在复核或重启" in text and text.count("别的一轮正在复核或重启") == 1
    assert "stage=recheck" in text and "复核后不重启" in text, "等到锁之后照样复核,发现已经换了进程"


def test_mutex_held_too_long_is_a_fault_not_a_skip(tmp_path):
    env = Env(tmp_path, avail_mb=470.0)
    with open(env.lock, "a", encoding="utf-8") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert env.run() == wd.EXIT_USAGE
    assert "互斥锁还被别的一轮占着" in env.text() and "不是正常跳过" in env.text()
    assert env.runner.shows == 1 and env.runner.restarts() == 0, "读数照常做了,只是没能复核与动手"
    assert 0 < sum(env.sleeps) <= wd.ACTION_LOCK_WAIT_SECONDS
    assert env.run(execute=False) == wd.EXIT_OK and "dry-run" in env.text(), "dry-run 不拿锁"


@pytest.mark.parametrize("code", [errno.ENOLCK, errno.EBADF, errno.EINTR, errno.ENOSYS, errno.EIO, errno.EOPNOTSUPP])
def test_lock_failure_is_a_fault_not_a_normal_skip(tmp_path, monkeypatch, code):
    """系统不给加锁(不是别的一轮正拿着)不能报成「正常跳过」,否则内存再低也每轮都悄悄不干活。"""
    env = Env(tmp_path, avail_mb=150.0, service_mb=1100.0)

    def no_lock(fd, operation):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(wd.fcntl, "flock", no_lock)
    for _ in range(3):
        assert env.guard() == wd.EXIT_USAGE
    assert "系统加锁失败" in env.text() and "不是正常跳过" in env.text()
    assert env.runner.restarts() == 0 and env.sleeps == [TEN_MIN] * 3, "没有傻等互斥锁"
    assert env.guard(execute=False) == wd.EXIT_OK, "dry-run 不拿锁,不受影响"


def test_acquire_lock_results(tmp_path):
    path = tmp_path / "mem_watchdog.lock"
    first, result = wd.acquire_lock(path, fcntl.LOCK_EX)
    assert isinstance(first, int) and result == ""
    second, result = wd.acquire_lock(path, fcntl.LOCK_EX)
    assert second is None and result == wd.LOCK_BUSY, "同一把锁被别的描述符拿着"
    shared, result = wd.acquire_lock(path, fcntl.LOCK_SH)
    assert shared is None and result == wd.LOCK_BUSY
    os.close(first)
    one, result = wd.acquire_lock(path, fcntl.LOCK_SH)
    two, result2 = wd.acquire_lock(path, fcntl.LOCK_SH)
    assert isinstance(one, int) and isinstance(two, int) and result == result2 == "", "共享锁可以同时拿"
    os.close(one)
    os.close(two)
    assert stat.S_IMODE(os.lstat(path).st_mode) & 0o077 == 0, "锁文件只给属主读写"
    assert path.read_bytes() == b""


# ── 输出与内部错误 ──────────────────────────────────────────────────────
def test_unexpected_error_is_reported_and_exits_2(tmp_path, capsys):
    env = Env(tmp_path, avail_mb=470.0)
    env.runner.raise_on = "show:runtime"
    assert env.run() == wd.EXIT_USAGE
    assert "内部错误" in env.text() and "RuntimeError" in env.text()
    assert "Traceback" in capsys.readouterr().err
    assert env.run(execute=False) == wd.EXIT_USAGE


def test_when_the_log_cannot_be_written_the_work_is_still_done_and_exits_2(tmp_path):
    """磁盘满、管道断:日志写不出去不能让看门狗崩掉,该重启照样重启,结尾以 2 报出来。"""
    env = Env(tmp_path, avail_mb=470.0)

    def broken(line):
        raise OSError(errno.ENOSPC, "No space left on device")

    env.out = broken
    assert env.run() == wd.EXIT_USAGE
    assert env.runner.restarts() == 1 and env.runner.count("curl") == 1
    other = tmp_path / "ok"
    other.mkdir()
    quiet = Env(other, avail_mb=615.0)
    quiet.out = broken
    assert quiet.run() == wd.EXIT_USAGE and quiet.runner.restarts() == 0, "不需要动的一轮也要报出日志写不了"


# 真进程用的参数:服务名不存在,脚本只会读一次、报读数失败(退出码 2),不碰本机服务。
_PROBE_ARGV = ["--check", "probe", "--below-mb", "1", "--service", "fc-mem-watchdog-test-no-such-unit",
               "--lock-file", "/tmp/fc-mem-watchdog-test.lock"]


def _real(argv, **kwargs):
    """起一个真进程跑脚本(不带 -u)。"""
    return subprocess.run([sys.executable, "-I", "-B", str(_SCRIPT), *argv], text=True, timeout=60, **kwargs)


def test_real_process_exit_codes_when_output_works():
    quiet = _real(_PROBE_ARGV, capture_output=True)
    assert quiet.returncode == wd.EXIT_USAGE and "读数失败" in quiet.stdout, quiet.stdout + quiet.stderr
    assert _real(["--help"], capture_output=True).returncode == wd.EXIT_OK
    assert _real(["--check", "routine"], capture_output=True).returncode == wd.EXIT_USAGE
    assert not os.path.exists("/tmp/fc-mem-watchdog-test.lock"), "dry-run 不建锁文件"


@pytest.mark.skipif(not os.path.exists("/dev/full"), reason="需要 /dev/full(Linux)")
@pytest.mark.parametrize("argv, full", [
    (_PROBE_ARGV, ("stdout",)),                        # 读数行写不出去(Review P3 的原始场景)
    (["--check", "routine"], ("stdout", "stderr")),     # 参数报错走标准错误(带缓冲)
    (["--help"], ("stdout",)),                          # 帮助走标准输出(带缓冲)
])
def test_real_process_exits_2_not_120_when_output_is_full(argv, full):
    """Review P3:日志设备写满时,看门狗自己的日志行写不出去,退出码必须是约定的 2;带缓冲的输出会在解释器收尾时再失败一次、
    把退出码改成 120。这里起真进程(不带 -u),把标准输出 / 标准错误接到 /dev/full。后两组(参数报错、--help)的文字由 argparse
    输出,不在保证之内 —— 这里钉住的只是「不带 -u 时结束前冲缓冲失败报 2,不会出现 120」;带 -u 时 --help 写不出去仍返回 0。"""
    with open("/dev/full", "w", encoding="utf-8") as sink:
        streams = {name: (sink if name in full else subprocess.PIPE) for name in ("stdout", "stderr")}
        proc = _real(argv, **streams)
    assert proc.returncode == wd.EXIT_USAGE, f"rc={proc.returncode} stderr={proc.stderr}"
    assert not os.path.exists("/tmp/fc-mem-watchdog-test.lock"), "dry-run 不建锁文件"


def test_real_process_with_stdout_closed_exits_2_not_a_crash():
    """标准输出一开始就是关着的(`>&-`):日志写不出去,该读的照读,以约定的 2 结束,不能带着回溯以 1 崩掉。"""
    argv = ["sh", "-c", 'exec "$@" >&-', "sh", sys.executable, "-I", "-B", str(_SCRIPT), *_PROBE_ARGV]
    proc = subprocess.run(argv, stderr=subprocess.PIPE, text=True, timeout=60)
    assert proc.returncode == wd.EXIT_USAGE and "Traceback" not in proc.stderr, f"rc={proc.returncode} stderr={proc.stderr}"


def test_closed_stdout_counts_as_unwritable_and_the_work_is_still_done(tmp_path, monkeypatch):
    """标准输出是关着的(sys.stdout 为 None):写日志报 OSError,say() 记下来不抛;该重启照样重启,结尾以 2 报出来。"""
    monkeypatch.setattr(sys, "stdout", None)
    with pytest.raises(OSError):
        wd._write_stdout("一行日志")
    env = Env(tmp_path, avail_mb=470.0)
    env.out = wd._write_stdout
    assert env.run() == wd.EXIT_USAGE
    assert env.runner.restarts() == 1 and env.runner.count("curl") == 1


def test_write_stdout_falls_back_when_stdout_has_no_descriptor(capsys):
    wd._write_stdout("一行日志")
    assert capsys.readouterr().out == "一行日志\n"


def test_worst_exit_code_order():
    assert wd.worst(wd.EXIT_OK) == 0 and wd.worst(wd.EXIT_OK, wd.EXIT_BLOCKED) == 3
    assert wd.worst(wd.EXIT_BLOCKED, wd.EXIT_USAGE) == 2 and wd.worst(wd.EXIT_USAGE, wd.EXIT_RESTART_FAILED) == 1
    assert wd.worst(wd.EXIT_OK, wd.EXIT_BLOCKED, wd.EXIT_USAGE, wd.EXIT_RESTART_FAILED) == 1


# ── 命令行 ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("argv", [
    [],
    ["--check", "routine"],
    ["--check", "bad name", "--below-mb", "500"],
    ["--check", "routine", "--below-mb", "0"],
    ["--check", "routine", "--below-mb", "nan"],
    ["--check", "routine", "--below-mb", "inf"],
    ["--check", "routine", "--below-mb", "500", "--confirm-after-minutes", "-1"],
    ["--check", "routine", "--below-mb", "500", "--confirm-after-minutes", "61"],
    ["--check", "routine", "--below-mb", "500", "--confirm-after-minutes", "nan"],
    ["--check", "routine", "--below-mb", "500", "--min-uptime-minutes", "-1"],
    ["--check", "routine", "--below-mb", "500", "--ready-budget-seconds", "0"],
    ["--check", "routine", "--below-mb", "500", "--ready-budget-seconds", "inf"],
    ["--check", "routine", "--below-mb", "500", "--ready-budget-seconds", "241"],
    ["--check", "routine", "--below-mb", "500", "--service", "a;b"],
    ["--check", "routine", "--below-mb", "500", "--service=-Hremote"],
    ["--check", "routine", "--below-mb", "500", "--service=--now"],
    ["--check", "routine", "--below-mb", "500", "--service", ".service"],
    ["--check", "routine", "--below-mb", "500", "--service", "fund-cockpit.socket"],
    ["--check", "routine", "--below-mb", "500", "--service", "fund-cockpit.timer"],
    ["--check", "routine", "--below-mb", "500", "--service", "fund..cockpit"],
    ["--check", "routine", "--below-mb", "500", "--service", "a/b"],
    ["--check", "routine", "--below-mb", "500", "--service", "x" * 64],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://example.com/readyz"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766/readyz?x=1"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "ftp://127.0.0.1/readyz"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:0/readyz"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:65536/readyz"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:99999/readyz"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://user@127.0.0.1:8766/readyz"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1.evil.example/readyz"],
    # 路径只能是 /readyz:别的本机路径可能触发业务写入,/healthz 只说明进程活着
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766/healthz"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766/internal/refresh"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766/"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766/readyz/"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766/readyz/../internal/refresh"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766/api/readyz"],
    ["--check", "routine", "--below-mb", "500", "--ready-url", "http://127.0.0.1:8766//readyz"],
    # 锁文件路径要有文件名
    ["--check", "routine", "--below-mb", "500", "--lock-file", "/"],
    ["--check", "routine", "--below-mb", "500", "--lock-file", "."],
    ["--check", "routine", "--below-mb", "500", "--lock-file", ".."],
    ["--check", "routine", "--below-mb", "500", "--lock-file", "/var/log/.."],
    ["--check", "routine", "--below-mb", "500", "--lock-file", ""],
    # 旧版的参数已经没有了
    ["--check", "routine", "--below-mb", "500", "--state-file", "/tmp/x.json"],
    ["--check", "routine", "--below-mb", "500", "--confirm-runs", "2"],
    ["--check", "routine", "--below-mb", "500", "--interval-minutes", "10"],
])
def test_bad_arguments_exit_2_before_any_command(tmp_path, capsys, argv):
    env = Env(tmp_path)
    assert wd.main(argv, env.system()) == wd.EXIT_USAGE
    assert wd.main([*argv, "--execute"], env.system()) == wd.EXIT_USAGE
    assert env.runner.calls == [] and env.lines == [] and env.files() == ["run"]
    assert "Traceback" not in capsys.readouterr().err


def test_ready_budget_has_an_upper_limit():
    """等就绪的预算有上限:占着互斥锁的一轮因此有界,别的轮次「等锁最多 10 分钟、等满算故障」才站得住。"""
    args = wd.build_parser().parse_args(["--check", "routine", "--below-mb", "500",
                                         "--ready-budget-seconds", f"{wd.MAX_READY_BUDGET_SECONDS:g}"])
    assert args.ready_budget_seconds == wd.MAX_READY_BUDGET_SECONDS >= wd.DEFAULT_READY_BUDGET_SECONDS
    longest_hold = (wd.SYSTEMCTL_SHOW_TIMEOUT_SECONDS                                    # 复核读数
                    + wd.SYSTEMCTL_RESTART_TIMEOUT_SECONDS                               # 重启命令
                    + wd.SETTLE_TRIES * wd.SYSTEMCTL_SHOW_TIMEOUT_SECONDS                # 回读
                    + (wd.SETTLE_TRIES - 1) * wd.SETTLE_PAUSE_SECONDS
                    + wd.MAX_READY_BUDGET_SECONDS                                        # 等就绪
                    + wd.SYSTEMCTL_SHOW_TIMEOUT_SECONDS)                                 # 收尾读数
    assert longest_hold < wd.ACTION_LOCK_WAIT_SECONDS


@pytest.mark.parametrize("name", ["fund-cockpit", "fund-cockpit.service", "fund_cockpit@prod", "a", "x" * 63])
def test_service_names_that_are_accepted(name):
    assert wd._service_name(name) == name


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8766/readyz", "https://127.0.0.1:8765/readyz", "http://localhost/readyz", "http://[::1]:65535/readyz",
    "http://127.0.0.1:1/readyz",
])
def test_ready_urls_that_are_accepted(url):
    assert wd._ready_url(url) == url


def test_ready_url_comes_from_env_and_is_validated(tmp_path, monkeypatch):
    env = Env(tmp_path, avail_mb=470.0)
    base = ["--check", "routine", "--below-mb", "500", "--lock-file", str(env.lock), "--execute"]
    monkeypatch.setenv(wd.READY_URL_ENV, "https://localhost:8765/readyz")
    assert wd.main(base, env.system()) == wd.EXIT_OK
    assert env.runner.curls()[0][-1] == "https://localhost:8765/readyz"
    for bad in ("http://10.0.0.8/readyz", "http://127.0.0.1:8766/internal/refresh", "http://127.0.0.1:8766/healthz"):
        monkeypatch.setenv(wd.READY_URL_ENV, bad)
        before = len(env.runner.calls)
        assert wd.main(base, env.system()) == wd.EXIT_USAGE and len(env.runner.calls) == before
    monkeypatch.delenv(wd.READY_URL_ENV)
    assert wd.build_parser().parse_args(["--check", "a", "--below-mb", "1"]).ready_url is None
    assert wd._ready_url(wd.DEFAULT_READY_URL) == wd.DEFAULT_READY_URL and wd.DEFAULT_READY_URL.endswith(wd.READY_PATH)


def test_help_exits_0(capsys):
    assert wd.main(["--help"]) == wd.EXIT_OK
    assert "--below-mb" in capsys.readouterr().out


# ── cron / logrotate 模板 ───────────────────────────────────────────────
def _cron_jobs():
    cron = (ROOT / "scripts" / "mem-watchdog.cron").read_text(encoding="utf-8")
    return cron, [line for line in cron.splitlines() if line and not line.startswith("#") and "cron_run.sh" in line]


def _expand(field, low, high):
    """cron 的一个时间字段展开成整数集合(支持 *、a、a-b、列表与 /步长)。"""
    values = set()
    for token in field.split(","):
        body, _, step = token.partition("/")
        if body == "*":
            start, end = low, high
        elif "-" in body:
            start, end = (int(part) for part in body.split("-"))
        else:
            start = end = int(body)
        values.update(range(start, end + 1, int(step) if step else 1))
    return values


def test_cron_template_runs_this_script_with_execute_and_valid_arguments():
    cron, jobs = _cron_jobs()
    assert len(jobs) == 3
    names = []
    checks = []
    for line in jobs:
        fields = line.split()
        assert fields[5] == "root" and fields[6] == "/opt/fund-cockpit/scripts/cron_run.sh"
        names.append(fields[7])
        assert fields[8] == "/var/log/fund-cockpit/mem_watchdog.log" and fields[9] == "--"
        assert fields[10:14] == [
            "/opt/fund-cockpit/.venv/bin/python", "-u", "-I", "/opt/fund-cockpit/scripts/mem_watchdog.py",
        ], "三条任务都使用无缓冲输出与隔离的模块搜索路径"
        args = wd.build_parser().parse_args(fields[14:])
        checks.append(args)
        assert args.execute and args.service == wd.DEFAULT_SERVICE and args.lock_file == wd.DEFAULT_LOCK_FILE
    assert names == ["mem_watchdog_routine", "mem_watchdog_guard", "mem_watchdog_precheck"], "三条各用独立任务名,.last 不互相覆盖"
    routine, guard, precheck = checks
    assert (routine.check, routine.confirm_after_minutes) == ("routine", 0.0)
    assert guard.check == "guard" and guard.below_mb < routine.below_mb, "兜底线低于例行线"
    assert (precheck.check, precheck.confirm_after_minutes) == ("precheck", 0.0), "夜间预检不等,赶在夜间任务之前"
    assert guard.below_mb < precheck.below_mb < routine.below_mb, "夜间预检线介于兜底线与例行线之间"
    step = int(jobs[1].split()[0].partition("/")[2])
    assert guard.confirm_after_minutes == step == 10, "兜底的两次读数隔一个 cron 周期"
    assert Path(wd.DEFAULT_LOCK_FILE).parent == Path("/var/log/fund-cockpit"), "锁文件与日志同目录,cron_run.sh 会先建好这个目录"
    url = re.search(r"^FC_MEM_WATCHDOG_READY_URL=(\S+)$", cron, re.M).group(1)
    assert url == wd.DEFAULT_READY_URL and wd._ready_url(url) == url
    assert "SHELL=/bin/sh" in cron and "/etc/cron.d/fund-cockpit-mem-watchdog" in cron
    assert "fund-cockpit-mem-watchdog.deploy-paused" in cron, "停用说明要提到部署失败留下的暂停副本"
    assert "pgrep -af 'mem_watchdog'" in cron, "停用说明要提到核对还在跑或排队的进程"
    assert wd.DEPLOY_LOCK in cron


def test_cron_minutes_do_not_collide_with_other_templates():
    _, jobs = _cron_jobs()
    assert jobs[0].split()[:5] == ["10", "7", "*", "*", "*"]
    assert jobs[1].split()[:5] == ["8-58/10", "*", "*", "*", "*"]
    assert jobs[2].split()[:5] == ["30", "23", "*", "*", "*"]
    mine = _expand(jobs[1].split()[0], 0, 59)
    assert mine == {8, 18, 28, 38, 48, 58}
    used = set()
    night = []   # 其它模板 23 点的任务(分钟),夜间预检要排在它们前面
    schedule = re.compile(r"^([0-9*,/-]+)\s+([0-9*,/-]+)\s+\S+\s+\S+\s+\S+\s+root\s")
    seen = 0
    for path in sorted((ROOT / "scripts").glob("*.cron*")):
        if path.name.startswith("mem-watchdog"):
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            found = schedule.match(line)
            if not found:
                continue
            seen += 1
            used |= _expand(found.group(1), 0, 59)
            assert 7 not in _expand(found.group(2), 0, 23), f"{path.name} 在 7 点有任务,例行检查的时间要重选: {line}"
            if 23 in _expand(found.group(2), 0, 23):
                night += [m for m in _expand(found.group(1), 0, 59) if m >= 30]
    assert seen >= 10, "应当读到仓库里其它定时任务的时间行"
    assert not (used & mine), f"兜底检查的分钟与其它定时任务相撞: {sorted(used & mine)}"
    assert night and min(night) > 30, f"夜间预检(23:30)要早于 23 点后半段的其它任务: {sorted(night)}"


def test_logrotate_template_matches_the_cron_log():
    text = (ROOT / "scripts" / "mem-watchdog.logrotate").read_text(encoding="utf-8")
    assert "/var/log/fund-cockpit/mem_watchdog.log {" in text
    for word in ("daily", "rotate 30", "compress", "missingok", "notifempty", "copytruncate"):
        assert re.search(rf"^\s+{word}$", text, re.M), word
    assert "/etc/logrotate.d/fund-cockpit-mem-watchdog" in text

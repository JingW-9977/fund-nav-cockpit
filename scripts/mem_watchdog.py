#!/usr/bin/env python3
'可用内存低到阈值时自动重启服务的定时检查(默认 dry-run)。'
from __future__ import annotations

import argparse
import errno
import fcntl
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import traceback
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

# 防御性统一 UTF-8 输出(--help 与参数报错仍经 sys.stdout / sys.stderr):UTF-8 环境下为 no-op。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

DEFAULT_SERVICE = "fund-cockpit"
DEFAULT_LOCK_FILE = "/var/log/fund-cockpit/mem_watchdog.lock"
# 部署锁:与 scripts/deploy.sh 远端脚本里写死的路径一字不差(它拿排他锁);不提供改路径的开关,
# 免得看门狗锁的和部署锁的不是同一个文件。scripts/cron_run.sh 与 backend_snapshot.sh 的默认值也是它。
DEPLOY_LOCK = "/run/lock/fund-cockpit-deploy.lock"
READY_PATH = "/readyz"
DEFAULT_READY_URL = "http://127.0.0.1:8766/readyz"
READY_URL_ENV = "FC_MEM_WATCHDOG_READY_URL"
DEFAULT_CONFIRM_AFTER_MINUTES = 0.0
MAX_CONFIRM_AFTER_MINUTES = 60.0
DEFAULT_MIN_UPTIME_MINUTES = 360.0
DEFAULT_MIN_SERVICE_MB = 650.0
DEFAULT_READY_BUDGET_SECONDS = 180.0
# 等就绪的预算最多配这么多:占着互斥锁的一轮因此有界(见 ACTION_LOCK_WAIT_SECONDS)。
MAX_READY_BUDGET_SECONDS = 240.0
DEFAULT_READY_INTERVAL_SECONDS = 3.0
DEFAULT_READY_CURL_TIMEOUT_SECONDS = 5.0
# 互斥锁被别的一轮占着(它正在复核或重启)时最多等这么久。占着锁的一轮最长也短于这个数:复核读数 20 秒 + 重启命令
# 150 秒 + 回读 5 次约 105 秒 + 等就绪(最多 MAX_READY_BUDGET_SECONDS)+ 收尾读数 20 秒,合计不到 9 分钟;正常两三分钟以内。
ACTION_LOCK_WAIT_SECONDS = 600.0
ACTION_LOCK_POLL_SECONDS = 2.0
# 剩余预算不足这么多时不再发请求(curl 的 --max-time 不能是 0;不为凑一次请求把预算抬高)。
READY_PROBE_MIN_SECONDS = 0.1
# curl 的 --max-time 写成 0 是「不限时」:单次上限配得再小,交给 curl 的数也不小于这个。
READY_PROBE_MIN_TIMEOUT_SECONDS = 0.001
# 子进程超时比 curl 自己的 --max-time 多留的余量(curl 卡死时兜底);等就绪时这点余量也不超过剩余预算。
READY_PROBE_GRACE_SECONDS = 2.0
# 就绪接口只会回这两种:200 就绪(含降级),503 明确没就绪。
READY_STATUS = "200"
READY_ANSWER_STATUSES = ("200", "503")
# 刚启动的服务端口还没开:dry-run 这时核不了地址。
DRY_RUN_PROBE_MIN_UPTIME_SECONDS = 300.0
SYSTEMCTL_SHOW_TIMEOUT_SECONDS = 20.0
# 停服上限是 unit 的 TimeoutStopSec(默认 90 秒),再留出启动进程的时间。
SYSTEMCTL_RESTART_TIMEOUT_SECONDS = 150.0
# 重启命令返回后服务若还在过渡状态,最多再看这么多次、每次隔这么久。
SETTLE_TRIES = 5
SETTLE_PAUSE_SECONDS = 1.0

EXIT_OK = 0
EXIT_RESTART_FAILED = 1
EXIT_USAGE = 2
EXIT_BLOCKED = 3
# 同时出现多种情况时取最靠前的一个。
_EXIT_PRECEDENCE = (EXIT_RESTART_FAILED, EXIT_USAGE, EXIT_BLOCKED, EXIT_OK)

LOCK_BUSY = "busy"

RESTARTED = "restarted"            # 确认换了进程:唯一一种肯定的结论
UNCONFIRMED = "unconfirmed"        # 证据不足以下结论(回读是 inactive / failed 的都归这里;命令没在限定时间内返回也是)
FAILED = "failed"                  # 重启命令本身失败(退出码非 0,或根本没跑起来)

_KB_PER_MB = 1024.0
_BYTES_PER_MB = 1024.0 * 1024.0
_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
# 只认 service 单元:字母数字开头(挡住会被 systemctl 当成选项的 -x),可带 .service,不认 .socket / .timer 等其它单元。
_SERVICE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_@-]{0,62}(?:\.service)?$")
# 就绪探测只允许打本机回环上的 /readyz:它只做存在性检查;别的本机路径可能触发业务写入(如 /internal/refresh)。
_READY_URL_RE = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d{1,5})?/readyz$")
_READY_HOSTS = ("127.0.0.1", "localhost", "::1")
_SHOW_PROPS = ("LoadState", "ActiveState", "MainPID", "ControlGroup", "ActiveEnterTimestampMonotonic", "WorkingDirectory",
               "Job")
_TRANSITIONAL_STATES = ("activating", "deactivating", "reloading")
# curl 退出码里能断定「地址本身不对」的几种。
_CURL_ADDRESS_ERRORS = {
    6: "主机名解析不了",
    7: "连不上(多半是那个端口上没有服务在听)",
    35: "TLS 握手失败(http / https 可能写反)",
    52: "对方没有回内容(http / https 可能写反)",
}
_CURL_TIMEOUT_RC = 28
_OPEN_SAFE = os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC


class ReadError(Exception):
    """读数拿不到(退出码 2):/proc、systemctl 或服务名有问题。"""


def worst(*codes: int) -> int:
    """多个退出码里按 1、2、3、0 的顺序取最靠前的一个。"""
    for code in _EXIT_PRECEDENCE:
        if code in codes:
            return code
    return EXIT_USAGE


def _uptime_clock() -> float:
    """与 systemd `*TimestampMonotonic` 同一个时钟(CLOCK_MONOTONIC,秒)。"""
    if hasattr(time, "clock_gettime") and hasattr(time, "CLOCK_MONOTONIC"):
        return time.clock_gettime(time.CLOCK_MONOTONIC)
    return time.monotonic()


def _default_app_dir() -> Path | None:
    """本脚本所在的项目目录(scripts/ 的上一级);经标准输入运行时没有脚本路径(`__file__` 是 `<stdin>` 这类占位名),返回 None。"""
    here = globals().get("__file__")
    if not here or str(here).startswith("<"):
        return None
    try:
        return Path(here).resolve().parents[1]
    except (OSError, IndexError):
        return None


def _write_stdout(line: str) -> None:
    """直接写标准输出的文件描述符,不经 Python 的缓冲。写不出去(磁盘满)时当场报错,不会留下半截缓冲等到解释器退出时
    再失败一次 —— 那样退出码会被改成 120,cron_run.sh 记下的就不是约定的 2 了。"""
    out = sys.stdout
    if out is None:                    # 启动时文件描述符 1 就是关着的(`>&-`):按写不出去算
        raise OSError(errno.EBADF, "标准输出是关着的")
    try:
        fd = out.fileno()
    except (AttributeError, OSError, ValueError):
        out.write(line + "\n")             # 标准输出被换成了没有文件描述符的对象(测试里的捕获器)
        out.flush()
        return
    view = memoryview((line + "\n").encode("utf-8", errors="replace"))
    while view:
        view = view[os.write(fd, view):]


@dataclass
class System:
    """脚本碰到的外部环境,测试里整体替换。"""

    proc_root: Path = Path("/proc")
    cgroup_root: Path = Path("/sys/fs/cgroup")
    app_dir: Path | None = field(default_factory=_default_app_dir)
    deploy_lock: Path = Path(DEPLOY_LOCK)
    runner: Callable = subprocess.run
    which: Callable = shutil.which
    wall: Callable[[], float] = time.time
    monotonic: Callable[[], float] = time.monotonic
    uptime_clock: Callable[[], float] = _uptime_clock
    sleep: Callable[[float], None] = time.sleep
    out: Callable[[str], None] = _write_stdout
    output_failed: bool = False

    def say(self, message: str) -> None:
        """写一行日志。写不出去(磁盘满、管道断了)不能挡住该做的事:记下来,结尾按故障报。"""
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.wall()))
        try:
            self.out(f"{stamp} [mem_watchdog] {message}")
        except (OSError, ValueError):
            self.output_failed = True

    def tool(self, name: str) -> str:
        return self.which(name) or f"/usr/bin/{name}"


@dataclass(frozen=True)
class Reading:
    avail_mb: float
    active_state: str
    main_pid: int
    uptime_s: float | None
    service_mb: float | None
    service_anon_mb: float | None
    procs: tuple = ()   # ((pid, 常驻 MB, 匿名 MB), ...),按常驻从大到小
    entered_us: int = 0   # 服务最近一次进入运行状态的时刻(systemd 单调时钟,微秒);与主进程号一起当作「是哪一个进程」的身份
    job: str = ""         # 服务名下还没做完的 systemd 作业(编号);没有时为空
    notes: tuple = ()

    def same_process_as(self, other: "Reading") -> bool:
        """两次读数是不是同一个进程。两边的主进程号与时刻都读得到、且都相等才算;读不到一律不算同一个。"""
        if min(self.entered_us, other.entered_us, self.main_pid, other.main_pid) <= 0:
            return False
        return self.entered_us == other.entered_us and self.main_pid == other.main_pid


@dataclass(frozen=True)
class Decision:
    action: str   # ok | restart | blocked
    reason: str


@dataclass(frozen=True)
class Restart:
    """一次重启命令的结果。确认换了进程时带着新进程的身份,收尾时用来核对「还在跑的是不是它」。"""

    outcome: str          # RESTARTED / UNCONFIRMED / FAILED
    detail: str
    entered_us: int = 0
    main_pid: int = 0


@dataclass(frozen=True)
class Probe:
    """问一次就绪地址的结果。"""

    code: str           # curl 打出的 HTTP 状态码;没拿到响应时是 000 或空
    rc: int | None      # curl 的退出码;子进程没跑成时是 None
    error: str = ""     # 子进程层面的失败(超时、找不到 curl)

    @property
    def ready(self) -> bool:
        # 两个条件都要:curl 自己正常结束,且状态码是 200。响应头回了 200、读正文时超时(退出码 28)不算就绪。
        return self.rc == 0 and self.code == READY_STATUS

    @property
    def answered(self) -> bool:
        """服务给了就绪接口该有的回答(就绪,或明确说没就绪)。"""
        return self.rc == 0 and self.code in READY_ANSWER_STATUSES

    def describe(self) -> str:
        if self.error:
            return self.error
        if self.rc == 0:
            return self.code or "(空)"
        return f"{self.code or '000'}(curl 退出码 {self.rc})"

    def problem(self) -> str:
        """安装自检用:没有得到就绪接口该有的回答时,说出原因;得到了返回空串。"""
        if self.error:
            return f"探测程序没跑成({self.error}):本机没装 curl,或者它卡住了,这次确认不了"
        if self.rc in _CURL_ADDRESS_ERRORS:
            return _CURL_ADDRESS_ERRORS[self.rc]
        if self.rc == _CURL_TIMEOUT_RC:
            return "在规定时间内没有回答,这次确认不了"
        if self.rc != 0:
            return f"curl 退出码 {self.rc},这次确认不了"
        if self.code not in READY_ANSWER_STATUSES:
            return f"返回 {self.code or '(空)'},不是就绪接口该有的回答(只会是 200 或 503)"
        return ""


# ── 读数 ────────────────────────────────────────────────────────────────
def read_meminfo_kb(proc_root: Path) -> dict:
    try:
        text = (proc_root / "meminfo").read_text(encoding="ascii", errors="replace")
    except OSError as exc:
        raise ReadError(f"读不到 {proc_root / 'meminfo'}: {exc}") from exc
    out = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        parts = rest.split()
        if sep and parts and parts[0].isdigit():
            out[key.strip()] = int(parts[0])
    return out


def service_props(service: str, system: System) -> dict:
    argv = [system.tool("systemctl"), "show"]
    for prop in _SHOW_PROPS:
        argv += ["-p", prop]
    argv += ["--", service]
    try:
        proc = system.runner(argv, capture_output=True, text=True, timeout=SYSTEMCTL_SHOW_TIMEOUT_SECONDS)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ReadError(f"systemctl show {service} 执行失败: {type(exc).__name__}: {exc}") from exc
    if proc.returncode != 0:
        raise ReadError(f"systemctl show {service} 退出码 {proc.returncode}: {(proc.stderr or '').strip()[:200]}")
    props = {}
    for line in (proc.stdout or "").splitlines():
        key, sep, value = line.partition("=")
        if sep:
            props[key.strip()] = value.strip()
    if "LoadState" in props and props["LoadState"] != "loaded":
        raise ReadError(f"服务 {service} 不存在或没加载(LoadState={props['LoadState']!r})")
    missing = [name for name in _SHOW_PROPS if name not in props]
    if missing:
        # 要了的每一项 systemctl 都会打出来,没有值时是空的(systemd 259 实测,已停的、不存在的服务也一样)。
        # 整行都没有不等于「空」:比如缺了 Job 就不知道有没有没做完的作业,不能当成没有 —— 一律按读数失败处理。
        raise ReadError(f"systemctl show {service} 的输出里缺了 {'、'.join(missing)}:读不到的项不能当成空的")
    return props


def check_app_dir(service: str, props: dict, system: System) -> str:
    """服务的工作目录必须是本脚本所在的项目目录,否则抛 ReadError;核不了时返回一句说明。"""
    if system.app_dir is None:
        return "经标准输入运行,没有脚本路径,没核服务的工作目录"
    want = os.path.realpath(str(system.app_dir))
    have = props.get("WorkingDirectory", "")
    have_real = os.path.realpath(have) if have.startswith("/") else ""
    if have_real != want:
        raise ReadError(f"服务 {service} 的工作目录是 {have or '(未设置)'},不是本脚本所在的项目目录 {want}:服务名可能写错了")
    return ""


def _int_or_none(text) -> int | None:
    try:
        return int(str(text).strip())
    except (TypeError, ValueError):
        return None


def _cgroup_dir(cgroup_root: Path, control_group: str) -> Path | None:
    parts = [p for p in (control_group or "").split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    return cgroup_root.joinpath(*parts)


def _read_int(path: Path) -> int | None:
    try:
        return _int_or_none(path.read_text(encoding="ascii", errors="replace"))
    except OSError:
        return None


def _read_stat_value(path: Path, key: str) -> int | None:
    try:
        text = path.read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == key:
            return _int_or_none(parts[1])
    return None


def _proc_memory(proc_root: Path, pid: int) -> tuple | None:
    """(pid, 常驻 MB, 匿名 MB);进程已退出或读不到返回 None。"""
    try:
        text = (proc_root / str(pid) / "status").read_text(encoding="ascii", errors="replace")
    except OSError:
        return None
    found = {}
    for line in text.splitlines():
        key, sep, rest = line.partition(":")
        parts = rest.split()
        if sep and key in ("VmRSS", "RssAnon") and parts and parts[0].isdigit():
            found[key] = int(parts[0]) / _KB_PER_MB
    if "VmRSS" not in found:
        return None
    return (pid, found["VmRSS"], found.get("RssAnon", 0.0))


def take_reading(service: str, system: System) -> Reading:
    meminfo = read_meminfo_kb(system.proc_root)
    if "MemAvailable" not in meminfo:
        raise ReadError("/proc/meminfo 里没有 MemAvailable")
    props = service_props(service, system)
    note = check_app_dir(service, props, system)
    active_state = props.get("ActiveState", "")
    main_pid = _int_or_none(props.get("MainPID")) or 0
    entered_us = _int_or_none(props.get("ActiveEnterTimestampMonotonic")) or 0
    # 有作业时 systemctl 打出它的编号,没有时是空的(systemd 259 实测 `Job=`)。看不懂的非空内容也按「有」算;
    # 整行缺失在 service_props 里已经按读数失败处理,到不了这里。
    job = (props.get("Job") or "").strip()
    if job == "0":
        job = ""
    uptime_s = None
    if active_state == "active" and entered_us > 0:
        uptime_s = max(0.0, system.uptime_clock() - entered_us / 1_000_000.0)
    service_mb = service_anon_mb = None
    procs = []
    cg = _cgroup_dir(system.cgroup_root, props.get("ControlGroup", ""))
    if cg is not None:
        current = _read_int(cg / "memory.current")
        if current is not None:
            service_mb = current / _BYTES_PER_MB
        anon = _read_stat_value(cg / "memory.stat", "anon")
        if anon is not None:
            service_anon_mb = anon / _BYTES_PER_MB
        try:
            pids = [int(tok) for tok in (cg / "cgroup.procs").read_text(encoding="ascii", errors="replace").split()
                    if tok.isdigit()]
        except OSError:
            pids = []
        for pid in pids:
            row = _proc_memory(system.proc_root, pid)
            if row is not None:
                procs.append(row)
    procs.sort(key=lambda row: (-row[1], row[0]))
    return Reading(
        avail_mb=meminfo["MemAvailable"] / _KB_PER_MB,
        active_state=active_state,
        main_pid=main_pid,
        uptime_s=uptime_s,
        service_mb=service_mb,
        service_anon_mb=service_anon_mb,
        procs=tuple(procs),
        entered_us=entered_us,
        job=job,
        notes=(note,) if note else (),
    )


# ── 判断(纯函数,只看这一次读数)──────────────────────────────────────────
def decide(reading: Reading, *, below_mb: float, min_uptime_s: float, min_service_mb: float) -> Decision:
    if reading.avail_mb >= below_mb:
        return Decision("ok", f"可用内存 {reading.avail_mb:.0f} MB,不低于 {below_mb:.0f} MB")
    low = f"可用内存 {reading.avail_mb:.0f} MB 低于 {below_mb:.0f} MB"
    if reading.active_state != "active":
        return Decision("blocked", f"{low},但服务不在运行状态({reading.active_state or '未知'}),不重启")
    if reading.main_pid <= 0:
        return Decision("blocked", f"{low},但读不到服务的主进程号,核对不了要重启的是哪个进程,不重启")
    if reading.job:
        return Decision("blocked", f"{low},但服务名下有一个还没做完的 systemd 作业(编号 {reading.job}),"
                                   "可能是别处或上一轮提交的启停 / 重启,不重复提交")
    if reading.uptime_s is None:
        return Decision("blocked", f"{low},但读不到服务已经运行了多久,核对不了是不是刚重启过,不重启")
    if reading.uptime_s < min_uptime_s:
        return Decision("blocked", f"{low},但服务才运行 {reading.uptime_s / 60:.0f} 分钟(不到 {min_uptime_s / 60:.0f} 分钟),不重复重启")
    if reading.service_mb is None:
        return Decision("blocked", f"{low},但读不到服务自身占了多少内存,不知道是不是它占的,不重启")
    if reading.service_mb < min_service_mb:
        return Decision("blocked", f"{low},但服务自身只占 {reading.service_mb:.0f} MB(不到 {min_service_mb:.0f} MB),"
                                   "内存不是它占的,重启没有用")
    return Decision("restart", f"{low},服务占 {reading.service_mb:.0f} MB、已运行 {reading.uptime_s / 60:.0f} 分钟")


# ── 锁 ──────────────────────────────────────────────────────────────────
def _open_regular(path, flags: int, mode: int = 0o600) -> int:
    """非阻塞、不跟符号链接地打开,并确认打开的是普通文件;命名管道、设备、目录、符号链接都报 OSError,不会卡住。"""
    fd = os.open(path, flags | _OPEN_SAFE, mode)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "不是普通文件", str(path))
    except BaseException:
        os.close(fd)
        raise
    return fd


def lock_path_problem(path: Path) -> str:
    """只看不动:锁文件的路径能不能用。能用返回空串,否则说出原因。"""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        if not os.path.isdir(path.parent):
            return f"锁文件所在目录 {path.parent} 不存在(脚本不替你建目录)"
        return ""
    except OSError as exc:
        return f"锁文件 {path} 查不了({type(exc).__name__}: {exc})"
    if not stat.S_ISREG(info.st_mode):
        return f"锁文件路径 {path} 上不是普通文件(目录、符号链接或别的东西),脚本不会去动它"
    return ""


def same_file(first: Path, second: Path) -> bool:
    """两个路径是不是同一个文件(写法不同、经符号链接或硬链接指到同一个也算)。"""
    try:
        return os.path.samefile(first, second)
    except OSError:
        return os.path.realpath(str(first)) == os.path.realpath(str(second))


def lock_config_problems(args, system: System) -> list:
    """只看不动:两把锁的路径各自能不能用,以及是不是指到了同一个文件。全都没问题返回空列表。"""
    mutex = Path(args.lock_file)
    problems = []
    for label, path in (("互斥锁", mutex), ("部署锁", system.deploy_lock)):
        problem = lock_path_problem(path)
        if problem:
            problems.append(f"{label}核对不过:{problem}")
    if same_file(mutex, system.deploy_lock):
        problems.append(f"互斥锁与部署锁指到了同一个文件({mutex} 与 {system.deploy_lock}):"
                        "cron_run.sh 跑任务时就拿着部署锁,看门狗会一直以为别的一轮在占着;请把 --lock-file 改成别的文件")
    return problems


def acquire_lock(path: Path, operation: int):
    """非阻塞拿锁,返回 (文件描述符, 结果)。拿到时结果为空串;没拿到时描述符为 None,结果是 LOCK_BUSY
    (别人正拿着)或一句故障原因。两者不能混为一谈。除了在已有目录里新建这个空锁文件,不改动任何东西。"""
    problem = lock_path_problem(path)
    if problem:
        return None, problem
    try:
        fd = _open_regular(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    except OSError as exc:
        return None, f"锁文件 {path} 打不开({type(exc).__name__}: {exc})"
    try:
        fcntl.flock(fd, operation | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        if exc.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
            return None, LOCK_BUSY
        return None, f"系统加锁失败({type(exc).__name__}: {exc})"
    return fd, ""


def acquire_lock_waiting(path: Path, operation: int, system: System, *, budget_s: float, poll_s: float, on_wait=None):
    """拿锁;被别人拿着就隔 poll_s 秒再试,最多等 budget_s 秒。返回值同 `acquire_lock`(等满仍被占着时结果是 LOCK_BUSY)。"""
    deadline = system.monotonic() + budget_s
    waiting = False
    while True:
        fd, result = acquire_lock(path, operation)
        if fd is not None or result != LOCK_BUSY:
            return fd, result
        if not waiting and on_wait is not None:
            on_wait()
        waiting = True
        if system.monotonic() + poll_s > deadline:
            return None, LOCK_BUSY
        system.sleep(poll_s)


# ── 动作 ────────────────────────────────────────────────────────────────
def restart_service(service: str, before: Reading, system: System) -> Restart:
    """`systemctl try-restart`:只重启正在运行的服务。命令返回后回读状态,按证据给出结果:
    RESTARTED / UNCONFIRMED / FAILED 之一。证据不足一律 UNCONFIRMED,不替它下结论。"""
    argv = [system.tool("systemctl"), "try-restart", "--", service]
    started = system.monotonic()
    try:
        proc = system.runner(argv, capture_output=True, text=True, timeout=SYSTEMCTL_RESTART_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        # 只是脚本不再等了:systemd 里的重启作业不会因此取消,服务可能正在重启,也可能已经换了进程。
        return Restart(UNCONFIRMED, f"systemctl try-restart {service} 在 {SYSTEMCTL_RESTART_TIMEOUT_SECONDS:g} 秒内没有返回,不再等了;"
                                    "systemd 里的重启作业可能还在进行,结果未确认")
    except (OSError, subprocess.SubprocessError) as exc:
        return Restart(FAILED, f"systemctl try-restart {service} 执行失败: {type(exc).__name__}: {exc}")
    took = system.monotonic() - started
    if proc.returncode != 0:
        return Restart(FAILED, f"systemctl try-restart {service} 退出码 {proc.returncode}({took:.1f}s): "
                               f"{(proc.stderr or '').strip()[:200]}")
    # 命令返回 0 不等于真的换了进程:回读确认。服务还在过渡状态(启动中 / 停止中 / 重载中)时多看几次再下结论。
    state, entered_after, pid_after = "", 0, 0
    for attempt in range(SETTLE_TRIES):
        try:
            props = service_props(service, system)
        except ReadError as exc:
            return Restart(UNCONFIRMED, f"systemctl try-restart {service} 退出码 0,但回读服务状态失败,结果未确认: {exc}")
        state = props.get("ActiveState", "")
        entered_after = _int_or_none(props.get("ActiveEnterTimestampMonotonic")) or 0
        pid_after = _int_or_none(props.get("MainPID")) or 0
        if state not in _TRANSITIONAL_STATES or attempt == SETTLE_TRIES - 1:
            break
        system.sleep(SETTLE_PAUSE_SECONDS)
    # 证据是「最近一次进入运行状态的时刻」在命令前后的对比(服务停掉以后 systemd 仍留着它)。
    # 前后两个时刻都读得到才能比:少一个就什么结论都不下。
    comparable = before.entered_us > 0 and entered_after > 0
    entered_again = comparable and entered_after != before.entered_us
    not_entered_again = comparable and entered_after == before.entered_us
    if state == "active" and entered_again and pid_after > 0:
        return Restart(RESTARTED, f"systemctl try-restart {service} 退出码 0({took:.1f}s),已确认换了进程(主进程 {pid_after})",
                       entered_us=entered_after, main_pid=pid_after)
    if not comparable:
        evidence = "读不到进入运行状态的时刻,没法和动手前比"
    else:
        evidence = "动手前那次读数之后" + ("又进入过运行状态" if entered_again else "没有再进入过运行状态")
    hint = ""
    if state in ("inactive", "failed") and not_entered_again:
        # 这组回读结果对应两种经过,分不出来:动手前一刻它自己停了 / 挂了 / 被人停了(try-restart 不动没在运行的服务);
        # 或者这次重启停了它之后没起来(启动失败,或启动条件不满足被跳过 —— 后者 systemctl 同样返回 0)。
        # 没有「这次确实尝试过启动」的证据,所以既不说「这次没动过」,也不说「新进程没起来」,留给人看。
        hint = "(可能是动手前一刻它自己停了或被人停了,try-restart 不动没在运行的服务;也可能是这次重启停了它之后没有起来)"
    return Restart(UNCONFIRMED, f"systemctl try-restart {service} 退出码 0,但结果未确认:现在的状态是 {state or '未知'},{evidence}{hint};"
                                "不能断定这次重启成了,也不能断定没动过")


def _probe_env() -> dict:
    """给 curl 的最小环境:只留 PATH 和固定的区域设置。代理变量、CURL_HOME、SSLKEYLOGFILE 这类会改变 curl 行为
    (甚至让它写文件)的环境变量一概不带。"""
    return {"PATH": os.environ.get("PATH") or "/usr/bin:/bin", "LC_ALL": "C"}


def probe_ready(url: str, timeout_s: float, system: System, *, hard_limit_s: float | None = None) -> Probe:
    """问一次就绪地址。timeout_s 交给 curl 的 --max-time;hard_limit_s 是连同子进程在内的硬上限
    (不给时比 curl 多留一点余量)。不走代理、不读 curl 的默认配置文件(-q 必须是第一个参数)、不继承环境变量。"""
    hard = timeout_s + READY_PROBE_GRACE_SECONDS if hard_limit_s is None else hard_limit_s
    # --max-time 是 0 时 curl 不限时:配得再小也不让它显示成 0.000(子进程的硬上限照旧按原值算)。
    argv = [system.tool("curl"), "-q", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--noproxy", "*",
            "--max-time", f"{max(timeout_s, READY_PROBE_MIN_TIMEOUT_SECONDS):.3f}"]
    if url.startswith("https://"):
        argv.append("-k")   # 本机回环上的证书对不上 127.0.0.1,与 deploy.sh 的 curl -sk 同口径
    argv.append(url)
    try:
        proc = system.runner(argv, capture_output=True, text=True, timeout=hard, env=_probe_env())
    except (OSError, subprocess.SubprocessError) as exc:
        return Probe("", None, f"curl 没跑成({type(exc).__name__})")
    return Probe((proc.stdout or "").strip(), proc.returncode)


def wait_ready(url: str, *, budget_s: float, interval_s: float, curl_timeout_s: float, system: System) -> tuple[bool, float, str]:
    """到绝对期限为止反复问。每一次请求(连同子进程)与每一次等待都不超过剩余预算;剩余预算不够发一次请求就收手。
    返回 (是否就绪, 用时秒, 最后一次结果)。"""
    started = system.monotonic()
    deadline = started + budget_s
    last = "一次都没问成"
    while True:
        remaining = deadline - system.monotonic()
        if remaining < READY_PROBE_MIN_SECONDS:
            break
        limit = min(curl_timeout_s, remaining)
        probe = probe_ready(url, limit, system, hard_limit_s=min(limit + READY_PROBE_GRACE_SECONDS, remaining))
        last = probe.describe()
        now = system.monotonic()
        if probe.ready:
            return True, now - started, last
        remaining = deadline - now
        if remaining < READY_PROBE_MIN_SECONDS:
            break
        system.sleep(min(interval_s, remaining))
    return False, system.monotonic() - started, last


def dry_run_ready_check(args, reading: Reading, system: System) -> bool:
    """安装自检:向就绪地址发一次请求(/readyz 只做存在性检查)。只有服务给了就绪接口该有的回答才算通过。"""
    if (reading.active_state != "active" or reading.uptime_s is None
            or reading.uptime_s < DRY_RUN_PROBE_MIN_UPTIME_SECONDS):
        system.say(f"check={args.check} 服务不在运行或刚启动,就绪地址 {args.ready_url} 这次核不了;"
                   f"等服务运行满 {DRY_RUN_PROBE_MIN_UPTIME_SECONDS / 60:.0f} 分钟后再 dry-run")
        return False
    probe = probe_ready(args.ready_url, args.ready_curl_timeout_seconds, system)
    problem = probe.problem()
    if problem:
        system.say(f"check={args.check} 就绪地址 {args.ready_url} 核对不过:{problem};"
                   f"先核对 --ready-url / {READY_URL_ENV},重启后要靠它确认服务起来")
        return False
    tail = "" if probe.ready else "(地址是对的;服务明确回答现在没就绪)"
    system.say(f"check={args.check} 就绪地址 {args.ready_url} 现在返回 {probe.describe()}{tail}")
    return True


# ── 一次运行 ────────────────────────────────────────────────────────────
def _fmt_mb(value) -> str:
    return "-" if value is None else f"{value:.0f}"


def reading_line(args, stage: str, reading: Reading, decision: Decision) -> str:
    uptime = "-" if reading.uptime_s is None else f"{reading.uptime_s / 60:.0f}"
    procs = ",".join(f"{pid}:{rss:.0f}/{anon:.0f}" for pid, rss, anon in reading.procs) or "-"
    return (f"check={args.check} stage={stage} avail_mb={reading.avail_mb:.0f} below_mb={args.below_mb:g} "
            f"service_mb={_fmt_mb(reading.service_mb)} service_anon_mb={_fmt_mb(reading.service_anon_mb)} "
            f"service_state={reading.active_state or '-'} main_pid={reading.main_pid} uptime_min={uptime} "
            f"job={reading.job or '-'} procs={procs} decision={decision.action}")


def run(args, system: System) -> int:
    try:
        code = _run(args, system)
    except Exception as exc:
        # 看门狗不能因为没料到的错误悄悄不干活:说清楚,并以非零退出让 cron_run 记 FAIL。
        system.say(f"check={args.check} 内部错误,本轮没完成: {type(exc).__name__}: {exc}")
        try:
            traceback.print_exc(file=sys.stderr)
        except (OSError, ValueError):
            pass
        code = EXIT_USAGE
    if system.output_failed:
        code = worst(code, EXIT_USAGE)   # 日志没写出去:该做的照做了,但要让 cron_run 记 FAIL
    return code


def _run(args, system: System) -> int:
    if args.execute and system.app_dir is None:
        # 核不了「这个服务是不是本项目的」就不执行:不能把核对不了当成核对通过。
        system.say(f"check={args.check} 拿不到脚本路径,核不了服务的工作目录,--execute 不执行"
                   "(请用 scripts/mem_watchdog.py 的实际路径运行)")
        return EXIT_USAGE
    problems = lock_config_problems(args, system)
    if args.execute and problems:
        # 锁用不了就没法安全动手。每一轮开头就报,不等到真要重启的那一刻才发现。
        for problem in problems:
            system.say(f"check={args.check} {problem}")
        system.say(f"check={args.check} 锁的配置不对,本轮没跑(这是故障,不是正常跳过)")
        return EXIT_USAGE
    try:
        first = take_reading(args.service, system)
    except ReadError as exc:
        system.say(f"check={args.check} 读数失败: {exc}")
        return EXIT_USAGE
    guards = dict(below_mb=args.below_mb, min_uptime_s=args.min_uptime_minutes * 60.0, min_service_mb=args.min_service_mb)
    decision = decide(first, **guards)
    system.say(reading_line(args, "first", first, decision))
    for note in first.notes:
        system.say(f"check={args.check} {note}")
    if decision.action == "blocked":
        system.say(f"check={args.check} {decision.reason}")
    wait_minutes = args.confirm_after_minutes

    if not args.execute:
        return _dry_run(args, system, first, decision, problems)
    if decision.action == "ok":
        return EXIT_OK
    if decision.action == "blocked":
        return EXIT_BLOCKED

    # decision.action == "restart":先确认。等的时候不占锁:别的检查(比如每天那一次例行检查)照常做。
    if wait_minutes > 0:
        system.say(f"check={args.check} {decision.reason};{wait_minutes:g} 分钟后再读一次,仍然偏低才重启")
        system.sleep(wait_minutes * 60.0)
        # 到点就读(不占锁):这是「连续两次」里的第二次。后面等互斥锁可能再花几分钟,不能让那段等待把这次读数挪走 ——
        # 到点时内存已经恢复,这一轮就此结束,不去等锁。
        _, _, code = _reread(args, system, first, guards, "confirm")
        if code is not None:
            return code

    def waiting():
        system.say(f"check={args.check} 别的一轮正在复核或重启,等它结束后本轮照样复核"
                   f"(最多等 {ACTION_LOCK_WAIT_SECONDS / 60:g} 分钟)")

    lock_fd, result = acquire_lock_waiting(Path(args.lock_file), fcntl.LOCK_EX, system, budget_s=ACTION_LOCK_WAIT_SECONDS,
                                           poll_s=ACTION_LOCK_POLL_SECONDS, on_wait=waiting)
    if lock_fd is None:
        if result == LOCK_BUSY:
            system.say(f"check={args.check} 等了 {ACTION_LOCK_WAIT_SECONDS / 60:g} 分钟,互斥锁还被别的一轮占着(它可能卡住了);"
                       "本轮没能复核与动手(这是故障,不是正常跳过)")
        else:
            system.say(f"check={args.check} {result};本轮没能复核与动手(这是故障,不是正常跳过)")
        return EXIT_USAGE
    try:
        deploy_fd, result = acquire_lock(system.deploy_lock, fcntl.LOCK_SH)
        if deploy_fd is None:
            if result == LOCK_BUSY:
                system.say(f"check={args.check} 部署锁被别的进程独占着(部署或还原进行中会这样),这次不重启;下一轮照常检查")
                return EXIT_BLOCKED
            system.say(f"check={args.check} 部署锁拿不了:{result};这次不重启(这是故障)")
            return EXIT_USAGE
        try:
            return _act_under_locks(args, system, first, guards)
        finally:
            os.close(deploy_fd)
    finally:
        os.close(lock_fd)


def _dry_run(args, system: System, first: Reading, decision: Decision, problems: list) -> int:
    """dry-run:不等、不动服务、不建任何文件;说清楚执行时会怎么做,并做安装自检。"""
    wait_minutes = args.confirm_after_minutes
    if decision.action == "restart":
        how = (f"先等 {wait_minutes:g} 分钟再读一次,仍然偏低才" if wait_minutes > 0 else "动手前再读一次,仍然偏低就")
        system.say(f"check={args.check} {decision.reason} → 执行时会{how}重启 {args.service}"
                   "(dry-run:不等、不执行;加 --execute 才会重启)")
    code = EXIT_BLOCKED if decision.action == "blocked" else EXIT_OK
    for problem in problems:
        system.say(f"check={args.check} {problem}")
        code = worst(code, EXIT_USAGE)
    if not dry_run_ready_check(args, first, system):
        code = worst(code, EXIT_USAGE)
    return code


_STAGE_LABELS = {"confirm": "到点复核", "recheck": "动手前复核"}


def _reread(args, system: System, first: Reading, guards: dict, stage: str):
    """再读一次并重新判断。仍然要重启、而且服务还是第一次读数时的那个进程 → (读数, 判断, None);
    否则 → (None, None, 本轮的退出码)。"""
    label = _STAGE_LABELS[stage]
    try:
        current = take_reading(args.service, system)
    except ReadError as exc:
        system.say(f"check={args.check} {label}读数失败,这次不重启: {exc}")
        return None, None, EXIT_USAGE
    verdict = decide(current, **guards)
    system.say(reading_line(args, stage, current, verdict))
    changed = not current.same_process_as(first)
    if changed or verdict.action != "restart":
        who = ""
        if changed and current.main_pid > 0 and current.entered_us > 0:
            who = f"服务已经不是第一次读数时的那个进程(主进程 {first.main_pid} → {current.main_pid});"
        elif changed:      # 读不到身份 ≠ 换了进程:如实说核对不了
            who = "这次读不到服务的主进程号或进入运行状态的时刻,核对不了还是不是第一次读数时的那个进程;"
        why = verdict.reason if verdict.action != "restart" else "判断依据的是换进程之前的读数"
        system.say(f"check={args.check} {label}后不重启:{who}{why}")
        return None, None, (EXIT_OK if verdict.action == "ok" else EXIT_BLOCKED)
    return current, verdict, None


def _act_under_locks(args, system: System, first: Reading, guards: dict) -> int:
    """两把锁都拿到之后:再读一次 → 重启 → 等就绪 → 收尾核对。"""
    current, verdict, code = _reread(args, system, first, guards, "recheck")
    if code is not None:
        return code
    system.say(f"check={args.check} {verdict.reason} → 动手重启 {args.service}")
    result = restart_service(args.service, current, system)
    system.say(f"check={args.check} outcome={result.outcome} {result.detail}")
    if result.outcome != RESTARTED:
        return EXIT_RESTART_FAILED
    ready, took, last = wait_ready(
        args.ready_url, budget_s=args.ready_budget_seconds, interval_s=args.ready_interval_seconds,
        curl_timeout_s=args.ready_curl_timeout_seconds, system=system)
    if not ready:
        system.say(f"check={args.check} 重启后 {took:.0f}s 内没等到就绪({args.ready_url} 最后一次:{last});"
                   f"服务可能还在启动,用 systemctl status {args.service} 与该地址复查")
        return EXIT_RESTART_FAILED
    system.say(f"check={args.check} 服务就绪({args.ready_url} 返回 200,用时 {took:.0f}s)")
    return _after_restart(args, system, result, guards)


def _after_restart(args, system: System, result: Restart, guards: dict) -> int:
    """收尾:就绪之后再读一次。服务得还在运行,而且还是这次重启起来的那个进程,这一轮才算成功;
    读数上已经看得出不对(又停了、又换了进程、核对不了、内存仍然偏低)就不能报 0。"""
    try:
        after = take_reading(args.service, system)
    except ReadError as exc:
        # 重启成了、服务也就绪了,但看门狗自己的读数出了故障:和别处的读数失败一样报 2,不当成一切正常。
        system.say(f"check={args.check} 重启已完成、服务已就绪,但收尾的读数失败: {exc}")
        return EXIT_USAGE
    verdict = decide(after, **guards)
    system.say(reading_line(args, "after", after, verdict))
    if after.active_state != "active":
        system.say(f"check={args.check} 就绪之后服务又不在运行状态了(现在 {after.active_state or '未知'}):"
                   "这次重启没有留下一个在运行的服务")
        return EXIT_RESTART_FAILED
    if after.main_pid <= 0 or after.entered_us <= 0:
        system.say(f"check={args.check} 就绪之后读不到服务的主进程号或进入运行状态的时刻,"
                   "核对不了现在跑着的是不是这次重启起来的那个:结果未确认")
        return EXIT_RESTART_FAILED
    if (after.entered_us, after.main_pid) != (result.entered_us, result.main_pid):
        system.say(f"check={args.check} 就绪之后服务又换了一次进程(主进程 {result.main_pid} → {after.main_pid}),"
                   "现在跑着的不是这次重启起来的那个:结果未确认")
        return EXIT_RESTART_FAILED
    if verdict.action != "ok":
        system.say(f"check={args.check} 重启成了,但可用内存仍然偏低({after.avail_mb:.0f} MB,低于 {args.below_mb:g} MB),"
                   "这一轮不再重启;内存可能不是服务占的")
        return EXIT_BLOCKED
    return EXIT_OK


# ── 命令行 ──────────────────────────────────────────────────────────────
def _positive(name: str, minimum_exclusive: float = 0.0, maximum: float = math.inf):
    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} 要是数字: {text!r}") from exc
        if not math.isfinite(value) or value <= minimum_exclusive or value > maximum:
            limit = "" if maximum == math.inf else f"、不超过 {maximum:g}"
            raise argparse.ArgumentTypeError(f"{name} 要大于 {minimum_exclusive:g}{limit}: {text!r}")
        return value
    return parse


def _non_negative(name: str, maximum: float = math.inf):
    def parse(text: str) -> float:
        try:
            value = float(text)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(f"{name} 要是数字: {text!r}") from exc
        if not math.isfinite(value) or value < 0.0 or value > maximum:
            limit = "" if maximum == math.inf else f"、不超过 {maximum:g}"
            raise argparse.ArgumentTypeError(f"{name} 不能是负数{limit}: {text!r}")
        return value
    return parse


def _check_name(text: str) -> str:
    if not _NAME_RE.match(text):
        raise argparse.ArgumentTypeError(f"--check 只允许 [A-Za-z0-9_-]、最长 40: {text!r}")
    return text


def _service_name(text: str) -> str:
    if not _SERVICE_RE.match(text):
        raise argparse.ArgumentTypeError(
            f"--service 要是 service 单元名(字母数字开头,只含 [A-Za-z0-9_@-],可带 .service): {text!r}")
    return text


def _ready_url(text: str) -> str:
    error = argparse.ArgumentTypeError(
        f"--ready-url 只能是本机回环地址上的就绪接口(http(s)://127.0.0.1|localhost|[::1][:1～65535 的端口]{READY_PATH}): {text!r}")
    if not _READY_URL_RE.match(text):
        raise error
    try:
        parts = urllib.parse.urlsplit(text)
        port = parts.port   # 超出 0～65535 时这里抛 ValueError
    except ValueError:
        raise error from None
    if parts.scheme not in ("http", "https") or parts.hostname not in _READY_HOSTS or parts.path != READY_PATH:
        raise error
    if parts.username or parts.password or parts.query or parts.fragment:
        raise error
    if port is not None and not 1 <= port <= 65535:
        raise error
    return text


def _lock_file(text: str) -> str:
    try:
        name = Path(text).name
    except (TypeError, ValueError):
        name = ""
    if not text or "\x00" in text or name in ("", ".", ".."):
        raise argparse.ArgumentTypeError(f"--lock-file 要是一个文件路径(不能是 / 或以 . / .. 结尾): {text!r}")
    return text


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="可用内存低到阈值时自动重启服务的定时检查(默认 dry-run)。")
    parser.add_argument("--check", required=True, type=_check_name, help="这条检查的名字(只用来在日志里区分),如 routine / guard")
    parser.add_argument("--below-mb", required=True, type=_positive("--below-mb"), help="可用内存低于多少 MB 算偏低")
    parser.add_argument("--confirm-after-minutes", type=_non_negative("--confirm-after-minutes", MAX_CONFIRM_AFTER_MINUTES),
                        default=DEFAULT_CONFIRM_AFTER_MINUTES,
                        help=f"发现偏低后原地等多少分钟再读一次,仍然偏低才重启(默认 {DEFAULT_CONFIRM_AFTER_MINUTES:g} = 不等,"
                             f"动手前照样再读一次;最多 {MAX_CONFIRM_AFTER_MINUTES:g})")
    parser.add_argument("--min-uptime-minutes", type=_non_negative("--min-uptime-minutes"), default=DEFAULT_MIN_UPTIME_MINUTES,
                        help=f"服务至少已运行多少分钟才重启(默认 {DEFAULT_MIN_UPTIME_MINUTES:g})")
    parser.add_argument("--min-service-mb", type=_non_negative("--min-service-mb"), default=DEFAULT_MIN_SERVICE_MB,
                        help=f"服务自身至少占多少 MB 才重启(默认 {DEFAULT_MIN_SERVICE_MB:g})")
    parser.add_argument("--service", type=_service_name, default=DEFAULT_SERVICE, help=f"systemd 服务名(默认 {DEFAULT_SERVICE})")
    parser.add_argument("--ready-url", type=_ready_url, default=None,
                        help=f"重启后等就绪的本机地址,路径只能是 {READY_PATH}(默认取环境变量 {READY_URL_ENV},再默认 {DEFAULT_READY_URL})")
    parser.add_argument("--ready-budget-seconds", type=_positive("--ready-budget-seconds", maximum=MAX_READY_BUDGET_SECONDS),
                        default=DEFAULT_READY_BUDGET_SECONDS,
                        help=f"等就绪的总时长上限,含每次请求自己的耗时(默认 {DEFAULT_READY_BUDGET_SECONDS:g},"
                             f"最多 {MAX_READY_BUDGET_SECONDS:g}:占着互斥锁的一轮要短于别的轮次等锁的上限)")
    parser.add_argument("--ready-interval-seconds", type=_positive("--ready-interval-seconds"), default=DEFAULT_READY_INTERVAL_SECONDS,
                        help=f"两次请求之间等多久(默认 {DEFAULT_READY_INTERVAL_SECONDS:g})")
    parser.add_argument("--ready-curl-timeout-seconds", type=_positive("--ready-curl-timeout-seconds"),
                        default=DEFAULT_READY_CURL_TIMEOUT_SECONDS,
                        help=f"单次请求的上限(默认 {DEFAULT_READY_CURL_TIMEOUT_SECONDS:g});剩余预算更少时按剩余预算")
    parser.add_argument("--lock-file", type=_lock_file, default=DEFAULT_LOCK_FILE,
                        help=f"互斥用的锁文件(默认 {DEFAULT_LOCK_FILE});所在目录要已存在,路径上只能是普通文件或什么都没有,"
                             f"不能与部署锁 {DEPLOY_LOCK} 是同一个文件")
    parser.add_argument("--execute", action="store_true", help="真的等待、重启;不加只读数、核配置、只说会怎么做")
    return parser


def main(argv=None, system: System | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.ready_url is None:
            args.ready_url = _ready_url(os.environ.get(READY_URL_ENV) or DEFAULT_READY_URL)
    except argparse.ArgumentTypeError as exc:
        print(f"mem_watchdog.py: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except SystemExit as exc:
        return EXIT_OK if exc.code in (0, None) else EXIT_USAGE
    return run(args, system or System())


def _exit(code: int) -> None:
    """按约定的退出码结束。标准输出 / 标准错误里若还留着写不出去的内容(参数报错、--help、异常回溯走的是带缓冲的流),
    解释器收尾时会再冲一次、失败后把退出码改成 120;这里先自己冲一遍,冲不出去就按故障码直接结束,不走解释器的收尾。
    带 -u 运行时这些流没有缓冲,argparse 又会吞掉写失败,所以那时 --help 写不出去仍然返回 0:不在保证之内。"""
    unwritable = False
    for stream in (sys.stdout, sys.stderr):
        if stream is None:
            continue                   # 启动时就是关着的:没有缓冲可冲(标准输出写不了的故障 say() 已经记了)
        try:
            stream.flush()
        except (OSError, ValueError):
            unwritable = True
    if unwritable:
        os._exit(worst(code, EXIT_USAGE))
    sys.exit(code)


if __name__ == "__main__":
    _exit(main())

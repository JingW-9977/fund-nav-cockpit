#!/usr/bin/env python3
"""Unified, layered verification entry point for Fund Cockpit.

Successful checks emit one status line each. Use --verbose to stream child output.

Compatibility modes:
  ``verify_all.py``          keeps the historical full backend/frontend checks.
  ``verify_all.py --lint``   keeps those checks and adds Ruff/Bandit.

Layered modes:
  ``--changed`` runs affected suites, including Bandit for backend and desktop E2E/build for frontend.
  ``--quick``   runs the fast stage gate (no E2E, build, or dist-smoke).
  ``--release`` runs the complete release gate exactly once per unchanged tree.
"""
import argparse
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import nullcontext, redirect_stdout
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import NoReturn


REPO_ROOT = Path(__file__).resolve().parents[1]
FRONTEND_DIR = REPO_ROOT / "frontend"

# Allow both ``python scripts/verify_all.py`` and ``import scripts.verify_all``.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.change_scope import ChangeScope, detect_scope  # noqa: E402
from scripts.release_tag_guard import TagGuardError, resolve_diff_base  # noqa: E402


# 中国交易日历覆盖探测(上游 chinese_calendar + core/cn_calendar_overlay 覆盖层):子进程显式 cwd=仓库根,
# 并把 argv[1](仓库根)插进 sys.path,从任何 cwd / 绝对路径启动都能导入项目 core。
_CAL_PROBE = (
    "import json, sys; sys.path.insert(0, sys.argv[1]); "
    "from core.trading_calendar import calendar_coverage; "
    "print(json.dumps(calendar_coverage()))"
)
_CAL_LABEL = "cn calendar coverage"


@dataclass(frozen=True)
class VerificationStep:
    name: str
    command: list[str]
    cwd: Path


# 只匹配进程入口，不把编辑器、grep、pytest 或 shell 中提到的服务名称当成写者。
_SERVER_PATTERN = (
    r"^([^[:space:]]*/)?(python([0-9.]+)?[[:space:]]+"
    r"((-[XW]|--check-hash-based-pycs)[[:space:]]+[^[:space:]]+[[:space:]]+|-[^[:space:]]+[[:space:]]+)*)?"
    r"([^[:space:]]*/)?(run_server[.]py[[:space:]]+(start|restart)([[:space:]]|$)|"
    r"(uvicorn|gunicorn)(:|[[:space:]]).*web[.]main:app([[:space:]]|]|$))"
)
_STOP_HINT = "请先核实并手动停止项目服务（.venv/bin/python run_server.py stop），前台或热更新进程须单独停止后重试。"


def writer_preflight() -> bool:
    """后端全测前只读检查端口和其它端口上的程序。只报告 PID，避免泄露进程参数。"""
    mac = sys.platform == "darwin"
    probe = (["lsof", "-nP", "-t", "-iTCP:8765", "-sTCP:LISTEN"] if mac else
             ["ss", "-H", "-ltn", "sport = :8765"])
    try:
        result = subprocess.run(probe, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"无法检查 8765 端口，请确认 {probe[0]} 可用后重试（{type(exc).__name__}）。\n")
        return False
    # lsof 无匹配时返回 1，无诊断输出；其它非零退出不能当作端口空闲。
    if result.returncode and not (mac and result.returncode == 1 and not result.stdout.strip() and not result.stderr.strip()):
        sys.stderr.write(f"无法检查 8765 端口，请核对 {probe[0]} 的运行结果后重试。\n")
        return False
    if result.stdout.strip():
        sys.stderr.write("本机 8765 端口有服务监听。" + _STOP_HINT + "\n")
        return False
    try:
        matches = subprocess.run(["pgrep", "-f", _SERVER_PATTERN], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        sys.stderr.write(f"无法检查后台写进程，请确认 pgrep 可用后重试（{type(exc).__name__}）。\n")
        return False
    if matches.returncode == 1 and not matches.stderr.strip() and not matches.stdout.strip():
        return True
    if matches.returncode == 0 and matches.stdout.split() and all(x.isdecimal() for x in matches.stdout.split()):
        sys.stderr.write(f"发现项目后台写进程 PID {', '.join(matches.stdout.split())}。" + _STOP_HINT + "\n")
    else:
        sys.stderr.write("无法检查后台写进程，请核对 pgrep 的运行结果后重试。\n")
    return False


def release_preflight() -> bool:
    """正式验证还需排除 WSL 误用 Windows Node。"""
    if not writer_preflight():
        return False
    ok = True
    if sys.platform.startswith("linux") and ("microsoft" in platform.release().lower() or os.getenv("WSL_DISTRO_NAME")):
        windows_tools = []
        for name, fallback in (("node", "node.exe"), ("npm", "npm.cmd")):
            executable = shutil.which(name) or shutil.which(fallback)
            if not executable:
                continue
            # WSL 默认把各 Windows 盘挂在 /mnt/<盘符>；命令本身和符号链接目标都要查。
            if any(re.match(r"^/mnt/[a-zA-Z](?:/|$)", str(path))
                   for path in (executable, Path(executable).resolve())):
                windows_tools.append(name)
        if windows_tools:
            sys.stderr.write(f"WSL 的 {'、'.join(windows_tools)} 落在 Windows 盘。请在当前 shell 启用 Linux 版 Node 和 npm，"
                             "核对 command -v node 和 command -v npm 后重试。\n")
            ok = False
    return ok


def venv_python() -> Path:
    """Return the venv Python or stop with a clear error."""
    candidate = REPO_ROOT / ".venv" / "bin" / "python"
    if not candidate.exists():
        sys.stderr.write(
            f"✗ 找不到 venv python:{candidate}\n"
            "  先建虚拟环境(如 `uv venv` 或 `python -m venv .venv`)再跑本脚本。\n",
        )
        raise SystemExit(2)
    return candidate


def has_xdist(py: Path) -> bool:
    """venv 里能导入 pytest-xdist 才让后端全量并行；探测失败按未安装处理(退回串行，不阻断门禁)。"""
    try:
        probe = subprocess.run([str(py), "-c", "import xdist"], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return False
    return probe.returncode == 0


def backend_pytest_command(py: Path, *, parallel: bool) -> list[str]:
    """后端全量命令。parallel 时按文件分给多进程(-n auto --dist loadfile):同一文件的用例留在同一
    进程，模块级夹具与共享状态语义不变。-x 在 xdist 下首个失败后停止派发，其他进程已开跑的用例会
    跑完；用例失败与收集错误的退出码都是 2(xdist 的 Interrupted: stopping after 1 failures;串行时
    用例失败为 1),门禁只看是否非零。"""
    command = [str(py), "-m", "pytest", "tests/", "-x", "-q"]
    if parallel:
        command += ["-n", "auto", "--dist", "loadfile"]
    return command


def npm_invocation() -> list[str]:
    """返回可直接执行的 npm 命令；不经 shell，避免命令字符串注入面。"""
    executable = "npm"
    return [shutil.which(executable) or executable]


def _started_at() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _enable_line_buffered_stdio() -> None:
    """v1.12.8(P4-②):stdout/stderr 改为行缓冲,阶段标记逐行落盘。

    stdout 接管道或重定向到文件时 Python 默认块缓冲,而 ``subprocess.run`` 的子进程继承 fd
    直写同一目标,日志里阶段标记会晚于子进程输出、等待器据此误判。只改缓冲方式,不改任何
    输出文本与退出码;流被替换成没有 ``reconfigure`` 的对象(如 StringIO)时跳过,由启动子进程
    前的 ``_flush_stdio`` 兜底。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(line_buffering=True)
        except (OSError, ValueError):
            continue


def _flush_stdio() -> None:
    """v1.12.8(P4-②):每次启动子进程前显式刷出父进程缓冲,行缓冲未生效时的双保险。"""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            stream.flush()


def _fail_calendar_probe(reason: str, elapsed: float) -> NoReturn:
    print(f"  ✗ FAIL {reason}")
    print(
        "    chinese_calendar 缺失 / 未装进 venv、上游改了内部结构或项目 core 导入失败都会导致此失败;"
        "修复后重跑,不以 WARN 放行。",
    )
    print(f"===== verify_all ✗ FAIL {_CAL_LABEL}(退出码 1,耗时 {elapsed:.1f}s) =====")
    raise SystemExit(1)


def _int_list(value) -> bool:
    return isinstance(value, list) and all(type(item) is int for item in value)


def parse_calendar_coverage(stdout: str) -> dict | None:
    """解析探测子进程输出的 calendar_coverage() JSON;字段缺失或类型不符返回 None。"""
    try:
        coverage = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(coverage, dict):
        return None
    if type(coverage.get("upstream_max")) is not int or type(coverage.get("effective_max")) is not int:
        return None
    if not _int_list(coverage.get("overlay_years")) or not _int_list(coverage.get("overlay_superseded")):
        return None
    invalid = coverage.get("overlay_invalid")
    if not isinstance(invalid, list) or not all(isinstance(item, str) for item in invalid):
        return None
    return coverage


def check_calendar_coverage(py: Path) -> float:
    """校验中国交易日历覆盖(上游 + 覆盖层):全年要求当年,12 月起要求次年,提前阻止跨年降级。"""
    print(f"\n===== verify_all ▶ {_CAL_LABEL} =====")
    print(f"  started={_started_at()}")
    print(f"  cwd={REPO_ROOT}")
    print(f"  cmd={py} -c {_CAL_PROBE} {REPO_ROOT}")
    started = time.monotonic()
    _flush_stdio()


    try:
        proc = subprocess.run(
            [str(py), "-c", _CAL_PROBE, str(REPO_ROOT)],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        elapsed = time.monotonic() - started
        _fail_calendar_probe(f"无法启动探测子进程({exc})", elapsed)
    elapsed = time.monotonic() - started
    if proc.returncode != 0:
        detail = proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "(无 stderr)"
        _fail_calendar_probe(f"探测中国交易日历覆盖年限失败(退出码 {proc.returncode}):{detail}", elapsed)
    coverage = parse_calendar_coverage(proc.stdout)
    if coverage is None:
        _fail_calendar_probe(f"探测输出无法解析为覆盖 JSON:{proc.stdout.strip()!r}", elapsed)

    invalid = coverage["overlay_invalid"]
    if invalid:
        print("  ✗ FAIL core/cn_calendar_overlay 覆盖层不合法(运行时对这些年份按未覆盖 fail-closed):")
        for reason in invalid:
            print(f"    - {reason}")
        print("    修正 OVERLAY_YEARS 条目(见 core/cn_calendar_overlay.py 的录入说明)后重跑。")
        print(f"===== verify_all ✗ FAIL {_CAL_LABEL}(退出码 1,耗时 {elapsed:.1f}s) =====")
        raise SystemExit(1)

    upstream_max = coverage["upstream_max"]
    effective_max = coverage["effective_max"]
    overlay_years = coverage["overlay_years"]
    superseded = coverage["overlay_superseded"]
    source = f"上游 chinese_calendar 到 {upstream_max}"
    if overlay_years:
        source += f" + 覆盖层 {overlay_years}"
    print(f"  覆盖来源:{source}")

    today = date.today()
    current_year = today.year
    required_year = current_year + (1 if today.month == 12 else 0)
    if effective_max < required_year:
        print(
            f"  ✗ FAIL 中国交易日历仅覆盖到 {effective_max} < 要求年 {required_year} —— "
            "12 月起要求覆盖次年;缺失时海外累计映射、金额和隔夜学习可能不可用。\n"
            "    维护(core/cn_calendar_overlay.py):上游发布次年数据 → 升级 requirements.prod-pins.txt 并重编 lock;"
            "上游未发版而 gov.cn 已发布国务院通知 → 录入 core/cn_calendar_overlay 覆盖层;"
            "均走 Review + Release Gate 发布,并核验本机及 prod 覆盖年限。",
        )
        print(f"===== verify_all ✗ FAIL {_CAL_LABEL}(退出码 1,耗时 {elapsed:.1f}s) =====")
        raise SystemExit(1)
    warned = False
    if effective_max == current_year:
        soon = "(年末临近)" if today.month >= 11 else ""
        print(
            f"  ⚠ WARN 中国交易日历覆盖到 {effective_max}=当前年,"
            f"次年 {current_year + 1} 未覆盖{soon}；12 月起将阻断验证,需核实年度维护与部署结果。",
        )
        warned = True
    if overlay_years:
        print(
            f"  ⚠ WARN 靠覆盖层 {overlay_years} 达到覆盖(上游只到 {upstream_max});"
            "上游发版后升级 pin,核对一致后删除覆盖层条目。",
        )
        warned = True
    if superseded:
        print(
            f"  ⚠ WARN 覆盖层 {superseded} 已被上游覆盖、不再生效;"
            "tests/test_cn_calendar_overlay.py 逐日一致后删除这些条目。",
        )
        warned = True
    if warned:
        print(f"===== verify_all ⚠ WARN {_CAL_LABEL}(退出码 0,耗时 {elapsed:.1f}s) =====")
        return elapsed
    print(f"  ✓ OK 中国交易日历覆盖到 {effective_max}(> 当前年 {current_year})")
    print(f"===== verify_all ✓ {_CAL_LABEL}(退出码 0,耗时 {elapsed:.1f}s) =====")
    return elapsed


def _run_check(label, check, *args, verbose=False, **kwargs):
    """小型进程内检查保留失败详情，重要警告不吞掉。"""
    if verbose:
        return check(*args, **kwargs)
    output = io.StringIO()
    try:
        with redirect_stdout(output):
            elapsed = check(*args, **kwargs)
    except (SystemExit, Exception):
        sys.stderr.write(output.getvalue())
        sys.stderr.write(f"请修正 {label} 报错后重试，可加 --verbose 查看详细输出。\n")
        raise
    warnings = [line.strip() for line in output.getvalue().splitlines() if line.strip().startswith("⚠ WARN")]
    suffix = " " + " ".join(warnings) if warnings else ""
    print(f"{'WARN' if warnings else 'OK'} {label} {elapsed:.1f}s{suffix}")
    return elapsed


def run_step(step: VerificationStep, *, index: int, total: int, verbose: bool = False) -> float:
    """默认只报一行结果。子进程合并输出写入临时文件，失败回放，详细模式实时透传。"""
    printable = " ".join(step.command)
    if verbose:
        print(f"\n===== verify_all ▶ {index}/{total} {step.name} =====")
        print(f"  started={_started_at()}\n  cwd={step.cwd}\n  cmd={printable}")
    started = time.monotonic()
    _flush_stdio()
    try:
        with (nullcontext() if verbose else tempfile.TemporaryFile()) as log:
            result = subprocess.run(step.command, cwd=str(step.cwd), check=False,
                                    stdout=log, stderr=None if verbose else subprocess.STDOUT)
            elapsed = time.monotonic() - started
            if result.returncode:
                if log is not None:
                    log.seek(0)
                    for line in log:
                        sys.stderr.write(line.decode("utf-8", "replace"))
                print(f"\nFAIL {step.name} (退出码 {result.returncode}, {elapsed:.1f}s)\n"
                      f"请在 {step.cwd} 修复上述错误后重跑 {printable}，或加 --verbose 查看完整过程。", file=sys.stderr)
                raise SystemExit(result.returncode)
    except OSError as exc:
        print(f"FAIL {step.name} {time.monotonic() - started:.1f}s，检查运行环境和命令 {printable}：{exc}",
              file=sys.stderr)
        raise SystemExit(2) from exc
    if verbose:
        print(f"===== verify_all ✓ {step.name}(退出码 0,耗时 {elapsed:.1f}s) =====")
    else:
        print(f"OK {step.name} {elapsed:.1f}s")
    return elapsed


def _npm_command(
    npm_prefix: list[str],
    script: str,
    *extra: str,
) -> list[str]:
    return [*npm_prefix, "run", script, *extra]


def _effective_buckets(scope: ChangeScope | None) -> tuple[bool, bool]:
    if scope is None:
        return True, True
    all_buckets = scope.tooling or scope.full
    return (
        scope.backend or all_buckets,
        scope.frontend or all_buckets,
    )


def build_steps(
    *,
    mode: str,
    scope: ChangeScope | None,
    py: Path,
    npm_prefix: list[str],
    do_lint: bool,
    base: str | None,
    parallel_backend: bool = False,
) -> list[VerificationStep]:
    """Build an inspectable command plan for the selected verification mode."""
    steps: list[VerificationStep] = []

    def add(name: str, command: list[str], cwd: Path = REPO_ROOT) -> None:
        steps.append(VerificationStep(name, command, cwd))

    def npm(name: str, script: str, *extra: str) -> None:
        add(name, _npm_command(npm_prefix, script, *extra), FRONTEND_DIR)

    if mode == "legacy":
        add("backend pytest", backend_pytest_command(py, parallel=parallel_backend))
        npm("frontend verify:full", "verify:full")
        npm("frontend build bundle", "build:bundle")
        npm("frontend check-dist", "check-dist")
        npm("frontend dist-smoke", "dist-smoke")
        if do_lint:
            add("ruff", [str(py), "-m", "ruff", "check", "."])
            add(
                "bandit",
                [str(py), "-m", "bandit", "-r", "web", "core", "scripts", "-q", "--severity-level", "medium"],
            )
        return steps

    if mode == "release":
        run_backend = run_frontend = True
    else:
        run_backend, run_frontend = _effective_buckets(scope)

    if base is None:
        add("committed diff check", ["git", "show", "--check", "--format=", "HEAD"])
    else:
        add("committed diff check", ["git", "diff", "--check", f"{base}...HEAD", "--"])
    add("staged diff check", ["git", "diff", "--cached", "--check", "--"])
    add("working diff check", ["git", "diff", "--check", "--"])
    if run_backend or do_lint:
        add("ruff", [str(py), "-m", "ruff", "check", "."])
    if run_frontend:
        npm("frontend check-styles", "check-styles")
    if do_lint or mode == "release" or (mode == "changed" and run_backend):
        add(
            "bandit",
            [str(py), "-m", "bandit", "-r", "web", "core", "scripts", "-q", "--severity-level", "medium"],
        )

    if run_backend:
        add("backend pytest", backend_pytest_command(py, parallel=parallel_backend))
    if run_frontend:
        npm("frontend typecheck", "typecheck")
        npm("frontend vitest", "test")
        if mode == "release":
            npm("frontend e2e", "e2e", "--", "--project=desktop-chrome", "--project=mobile-chrome")
        elif mode == "changed":
            npm("frontend e2e desktop", "e2e", "--", "--project=desktop-chrome")
        if mode in {"changed", "release"}:
            npm("frontend build bundle", "build:bundle")
            npm("frontend check-dist", "check-dist")
        if mode == "release":
            npm("frontend dist-smoke", "dist-smoke")

    return steps


def require_clean_tree(*, phase: str) -> float:
    """Require tracked and non-ignored untracked files to be absent."""
    command = [
        "git", "-c", f"safe.directory={REPO_ROOT}", "-C", str(REPO_ROOT),
        "status", "--porcelain",
    ]
    print(f"\n===== verify_all ▶ clean tree ({phase}) =====")
    print(f"  started={_started_at()}")
    print(f"  cwd={REPO_ROOT}")
    print(f"  cmd={' '.join(command)}")
    started = time.monotonic()
    _flush_stdio()
    result = subprocess.run(command, text=True, capture_output=True, check=False)
    elapsed = time.monotonic() - started
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "unknown git error"
        print(f"===== verify_all ✗ FAIL clean tree ({phase})(退出码 {result.returncode},耗时 {elapsed:.1f}s) =====")
        print(detail, file=sys.stderr)
        raise SystemExit(result.returncode)
    if result.stdout.strip():
        print(f"===== verify_all ✗ FAIL clean tree ({phase})(退出码 1,耗时 {elapsed:.1f}s) =====")
        print(result.stdout.rstrip(), file=sys.stderr)
        raise SystemExit(1)
    print(f"===== verify_all ✓ clean tree ({phase})(退出码 0,耗时 {elapsed:.1f}s) =====")
    return elapsed


def check_changed_markdown(paths: tuple[str, ...]) -> float:
    """Lightweight docs-only check for unresolved conflict markers and UTF-8."""
    print("\n===== verify_all ▶ lightweight Markdown check =====")
    print(f"  started={_started_at()}")
    print("  cmd=read changed Markdown as UTF-8 and reject conflict markers")
    started = time.monotonic()
    markers = ("<<<<<<< ", ">>>>>>> ")
    failures: list[str] = []
    for relative in paths:
        path = REPO_ROOT / relative
        if path.suffix.lower() != ".md" or not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
        except UnicodeError as exc:
            failures.append(f"{relative}: invalid UTF-8 ({exc})")
            continue
        for line_no, line in enumerate(lines, start=1):
            if line.startswith(markers):
                failures.append(f"{relative}:{line_no}: unresolved conflict marker")
    elapsed = time.monotonic() - started
    if failures:
        print(f"===== verify_all ✗ FAIL lightweight Markdown check(退出码 1,耗时 {elapsed:.1f}s) =====")
        print("\n".join(failures), file=sys.stderr)
        raise SystemExit(1)
    print(f"===== verify_all ✓ lightweight Markdown check(退出码 0,耗时 {elapsed:.1f}s) =====")
    return elapsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run Fund Cockpit verification gates")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--changed", action="store_true", help="run affected suites, including frontend desktop/build")
    modes.add_argument("--quick", action="store_true", help="run fast affected suites without E2E/build")
    modes.add_argument("--release", action="store_true", help="run the complete clean-tree release gate")
    modes.add_argument("--release-preflight", action="store_true", help="仅检查本地发版环境")
    parser.add_argument("--lint", action="store_true", help="legacy compatibility; add Ruff and Bandit")
    parser.add_argument("--verbose", action="store_true", help="实时显示命令、工作目录和完整验证输出")
    parser.add_argument("--base", default="main", help="base ref for change detection and diff checks")
    return parser


def main(argv: list[str] | None = None) -> int:
    _enable_line_buffered_stdio()
    args = build_parser().parse_args(argv)
    if args.release_preflight and os.environ.get("GITHUB_ACTIONS") == "true":
        return 0  # CI 独立预检不涉及本机。实际启动全测时仍检查写者。
    if args.release or args.release_preflight:
        if not release_preflight():
            return 1
        if args.release_preflight:
            return 0
    mode = "release" if args.release else "quick" if args.quick else "changed" if args.changed else "legacy"

    py = venv_python()
    npm_prefix = npm_invocation()

    scope: ChangeScope | None = None
    if mode in {"changed", "quick"}:
        scope = detect_scope(REPO_ROOT, base=args.base)
        if args.verbose:
            print("\n===== verify_all change scope =====")
            print(json.dumps(asdict(scope), ensure_ascii=False, indent=2))
        if scope.error:
            print(f"  ⚠ 范围判断失败，按当前模式运行全部验证桶:{scope.error}")

    timings: list[tuple[str, float]] = []

    def check(label, func, *args_, **kwargs):
        elapsed = _run_check(label, func, *args_, verbose=args.verbose, **kwargs)
        timings.append((label, elapsed))

    if mode == "release":
        check("clean tree (start)", require_clean_tree, phase="start")

    run_backend, _ = _effective_buckets(scope)
    backend_planned = mode in {"legacy", "release"} or run_backend
    if backend_planned and not args.release and not writer_preflight():
        return 1

    # 只调整已提交差异的空白检查，不扩大 --changed / --quick 的测试范围。
    try:
        diff_base = resolve_diff_base(REPO_ROOT, args.base) if mode != "legacy" else args.base
    except (TagGuardError, OSError) as exc:
        sys.stderr.write(f"无法确定提交差异检查基线：{exc}\n")
        return 1

    if backend_planned:
        check("cn_calendar", check_calendar_coverage, py)
    # 只在计划含后端全量时探测 xdist,纯文档 / 纯前端计划不多起一次解释器。
    parallel_backend = backend_planned and has_xdist(py)

    if scope and scope.docs_only:
        check("Markdown", check_changed_markdown, scope.paths)

    steps = build_steps(
        mode=mode,
        scope=scope,
        py=py,
        npm_prefix=npm_prefix,
        do_lint=args.lint,
        base=diff_base,
        parallel_backend=parallel_backend,
    )
    if args.verbose and any(step.name == "backend pytest" for step in steps):
        print("  后端全量:" + ("pytest-xdist 按文件多进程并行" if parallel_backend else "未装 pytest-xdist,串行"))
    for index, step in enumerate(steps, start=1):
        timings.append((step.name, run_step(step, index=index, total=len(steps), verbose=args.verbose)))

    if mode == "release":
        check("clean tree (final)", require_clean_tree, phase="final")

    total = sum(seconds for _, seconds in timings)
    print(f"★ verify_all 全部通过(mode={mode}) 合计:{total:.1f}s")
    if mode == "release":
        # P2 残余(提案 2026-09-18):本入口只验证、不写 data/.release-verified.json,
        # 发布复用戳必须走 release_verify.sh(含远端 release tag 同步守门)。
        print("  ℹ 本入口不写发布验证戳。请按本仓部署文档从正式发布入口执行完整验证，通过后自动写入。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

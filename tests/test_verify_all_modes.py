"""Layered verify_all command-plan contracts."""
import io
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import scripts.verify_all as verify_all
from scripts.change_scope import classify_paths
from scripts.verify_all import build_steps


PYTHON = Path("/venv/python")
NPM = ["npm"]


def _steps(mode, paths=None, *, lint=False):
    scope = None if paths is None else classify_paths(paths)
    return build_steps(
        mode=mode,
        scope=scope,
        py=PYTHON,
        npm_prefix=NPM,
        do_lint=lint,
        base="main",
    )


def _names(mode, paths=None, *, lint=False):
    return [step.name for step in _steps(mode, paths, lint=lint)]


def test_release_runs_every_gate_with_one_typecheck_and_one_build():
    steps = _steps("release")
    names = [step.name for step in steps]

    assert "backend pytest" in names
    assert "ruff" in names
    assert "bandit" in names
    assert "frontend check-styles" in names
    assert "frontend vitest" in names
    assert [step.command for step in steps if "e2e" in step.command] == [
        ["npm", "run", "e2e", "--", "--project=desktop-chrome", "--project=mobile-chrome"],
    ]
    assert "frontend dist-smoke" in names
    assert names.count("frontend typecheck") == 1
    assert names.count("frontend build bundle") == 1
    # 2026-10 再平衡 policy 与 validate_policy 删除后,不再有 policy 步骤
    assert not any("policy" in name for name in names)


def test_backend_pytest_runs_in_parallel_only_when_xdist_is_available():
    """Gate 提速:venv 装了 pytest-xdist 时后端全量按文件多进程并行，否则保持原串行命令。"""
    serial = next(step for step in _steps("release") if step.name == "backend pytest")
    assert serial.command == [str(PYTHON), "-m", "pytest", "tests/", "-x", "-q"]
    for mode in ("release", "legacy"):
        steps = build_steps(mode=mode, scope=None, py=PYTHON, npm_prefix=NPM, do_lint=False,
                            base="main", parallel_backend=True)
        parallel = next(step for step in steps if step.name == "backend pytest")
        assert parallel.command == [str(PYTHON), "-m", "pytest", "tests/", "-x", "-q",
                                    "-n", "auto", "--dist", "loadfile"]


def test_has_xdist_probes_the_venv_python_and_falls_back_to_serial(monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(verify_all.subprocess, "run", fake_run)
    assert verify_all.has_xdist(PYTHON) is True
    assert calls == [[str(PYTHON), "-c", "import xdist"]]

    monkeypatch.setattr(verify_all.subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 1))
    assert verify_all.has_xdist(PYTHON) is False

    def boom(command, **kwargs):
        raise OSError("venv python missing")

    monkeypatch.setattr(verify_all.subprocess, "run", boom)
    assert verify_all.has_xdist(PYTHON) is False


def test_quick_frontend_skips_e2e_build_and_dist_checks():
    names = _names("quick", ["frontend/src/App.tsx"])

    assert names[3:] == ["frontend check-styles", "frontend typecheck", "frontend vitest"]
    assert not any("e2e" in name or "build" in name or "dist" in name for name in names)


@pytest.mark.parametrize("mode", ["changed", "quick", "release"])
def test_fast_checks_run_before_suites(mode):
    names = _names(mode, ["scripts/verify_all.py"])
    assert names[:5] == [
        "committed diff check", "staged diff check", "working diff check", "ruff", "frontend check-styles",
    ]
    for suite in ("backend pytest", "frontend vitest"):
        assert names.index(suite) >= 5
    if mode != "quick":
        assert names.index("bandit") < names.index("backend pytest")


@pytest.mark.parametrize("path", ["core/money.py", "scripts/verify_all.py", "unmapped/file.cfg"])
def test_changed_runs_bandit_once_for_every_backend_plan(path):
    for lint in (False, True):
        steps = _steps("changed", [path], lint=lint)
        assert [step.command for step in steps if step.name == "bandit"] == [
            [str(PYTHON), "-m", "bandit", "-r", "web", "core", "scripts", "-q", "--severity-level", "medium"],
        ]
    assert "bandit" not in _names("quick", [path])


def test_changed_allowlisted_readme_only_runs_diff_and_markdown(monkeypatch):
    ran = _stub_main_effects(monkeypatch, ["frontend/README.md"])
    checked = []
    monkeypatch.setattr(verify_all, "check_changed_markdown", lambda paths: checked.append(paths) or 0.0)
    assert verify_all.main(["--changed"]) == 0
    assert checked == [("frontend/README.md",)]
    assert [step.name for step in ran] == ["committed diff check", "staged diff check", "working diff check"]


def test_changed_backend_does_not_run_frontend():
    names = _names("changed", ["core/money.py"])

    assert "backend pytest" in names and "ruff" in names
    assert not any(name.startswith("frontend") for name in names)


def test_changed_frontend_adds_desktop_and_single_build_but_not_mobile_or_smoke():
    steps = _steps("changed", ["frontend/src/App.tsx"])
    names = [step.name for step in steps]

    assert [step.command for step in steps if "e2e" in step.command] == [
        ["npm", "run", "e2e", "--", "--project=desktop-chrome"],
    ]
    assert "bandit" not in names
    assert "frontend dist-smoke" not in names
    assert names.count("frontend typecheck") == 1
    assert names.count("frontend build bundle") == 1


def test_tooling_or_unknown_change_runs_every_bucket_for_selected_mode():
    tooling = _names("quick", ["scripts/verify_all.py"])
    unknown = _names("quick", ["unknown/file.cfg"])

    for names in (tooling, unknown):
        assert "backend pytest" in names
        assert "frontend typecheck" in names


def test_legacy_modes_remain_available_without_duplicate_typecheck():
    plain = _names("legacy")
    linted = _names("legacy", lint=True)

    assert plain == [
        "backend pytest",
        "frontend verify:full",
        "frontend build bundle",
        "frontend check-dist",
        "frontend dist-smoke",
    ]
    assert linted[-2:] == ["ruff", "bandit"]


@pytest.mark.parametrize("argv", [["--quick"], ["--changed"], ["--release"], []])
def test_main_runs_every_mode_end_to_end_with_stubbed_effects(monkeypatch, argv):
    # 2026-10 回归:删 policy 桶后 main() 仍按三元组解包 _effective_buckets,任何模式一启动就崩;
    # 上面的用例只覆盖 build_steps,没有走 main()。
    ran = _stub_main_effects(monkeypatch, ["core/money.py"])
    assert verify_all.main(argv) == 0
    assert "backend pytest" in [step.name for step in ran]


def test_release_mode_prints_no_stamp_hint_only_in_release(monkeypatch, capsys):
    """仅 --release 说明验证戳须走本仓正式发布入口。"""
    _stub_main_effects(monkeypatch, ["core/money.py"])
    assert verify_all.main(["--release"]) == 0
    hint = capsys.readouterr().out
    assert "不写发布验证戳" in hint and "正式发布入口" in hint
    assert "release_verify.sh" not in hint
    assert verify_all.main(["--quick"]) == 0
    assert "不写发布验证戳" not in capsys.readouterr().out


def _stub_main_effects(monkeypatch, changed_paths):
    """main() 的外部副作用全部替身；返回实际交给 run_step 的步骤列表。"""
    ran = []
    monkeypatch.setattr(verify_all, "release_preflight", lambda: True)
    monkeypatch.setattr(verify_all, "venv_python", lambda: PYTHON)
    monkeypatch.setattr(verify_all, "npm_invocation", lambda: NPM)
    monkeypatch.setattr(verify_all, "writer_preflight", lambda: True)
    monkeypatch.setattr(verify_all, "detect_scope", lambda root, base: classify_paths(changed_paths))
    monkeypatch.setattr(verify_all, "resolve_diff_base", lambda root, base: base)
    monkeypatch.setattr(verify_all, "has_xdist", lambda py: False)
    monkeypatch.setattr(verify_all, "check_calendar_coverage", lambda py: 0.0)
    monkeypatch.setattr(verify_all, "require_clean_tree", lambda *, phase: 0.0)
    monkeypatch.setattr(verify_all, "check_changed_markdown", lambda paths: 0.0)
    monkeypatch.setattr(verify_all, "run_step", lambda step, *, index, total, verbose: ran.append(step) or 0.0)
    return ran


@pytest.mark.parametrize("mode", ["--changed", "--quick", "--release"])
@pytest.mark.parametrize("resolved,command", [
    ("refs/tags/v1.10.0", ["git", "diff", "--check", "refs/tags/v1.10.0...HEAD", "--"]),
    ("HEAD~1", ["git", "diff", "--check", "HEAD~1...HEAD", "--"]),
    (None, ["git", "show", "--check", "--format=", "HEAD"]),
])
def test_only_committed_diff_uses_resolved_base(monkeypatch, mode, resolved, command):
    ran = _stub_main_effects(monkeypatch, [])
    bases = []
    monkeypatch.setattr(verify_all, "detect_scope", lambda root, base: bases.append(base) or classify_paths([]))
    monkeypatch.setattr(verify_all, "resolve_diff_base", lambda root, base: resolved if base == "start" else pytest.fail(base))
    assert verify_all.main([mode, "--base", "start"]) == 0
    assert bases == ([] if mode == "--release" else ["start"])
    assert [step.command for step in ran[:3]] == [
        command, ["git", "diff", "--cached", "--check", "--"], ["git", "diff", "--check", "--"],
    ]


def test_broken_diff_base_stops_before_tests(monkeypatch, capsys):
    ran = _stub_main_effects(monkeypatch, ["core/money.py"])

    def broken_base(root, base):
        raise verify_all.TagGuardError("tag query failed")

    monkeypatch.setattr(verify_all, "resolve_diff_base", broken_base)
    assert verify_all.main(["--release"]) == 1
    assert not ran and "tag query failed" in capsys.readouterr().err


@pytest.mark.parametrize(("available", "tail", "label"), [
    (True, ["-x", "-q", "-n", "auto", "--dist", "loadfile"], "pytest-xdist 按文件多进程并行"),
    (False, ["tests/", "-x", "-q"], "未装 pytest-xdist,串行"),
])
@pytest.mark.parametrize("argv", [["--release"], ["--changed"], ["--quick"], []])
def test_main_passes_xdist_probe_into_backend_command(monkeypatch, capsys, argv, available, tail, label):
    """Gate 提速接线:main 用 venv 解释器探测一次 xdist,结果决定真正执行的后端全量命令并打印所用方式。

    四种模式都要锁住:--changed / --quick 走「按改动范围含后端」那条判断，与 --release / 默认不同路。"""
    ran = _stub_main_effects(monkeypatch, ["core/money.py"])
    probes = []
    monkeypatch.setattr(verify_all, "has_xdist", lambda py: probes.append(py) or available)

    assert verify_all.main([*argv, "--verbose"]) == 0
    backend = next(step for step in ran if step.name == "backend pytest")
    assert backend.command[-len(tail):] == tail
    assert probes == [PYTHON]
    assert f"后端全量:{label}" in capsys.readouterr().out


@pytest.mark.parametrize("paths", [["frontend/src/App.tsx"], ["docs/LOGIC.md"]])
def test_main_skips_xdist_probe_when_no_backend_step_is_planned(monkeypatch, capsys, paths):
    ran = _stub_main_effects(monkeypatch, paths)
    monkeypatch.setattr(verify_all, "writer_preflight", lambda: pytest.fail("未计划后端时不应探测写进程"))
    monkeypatch.setattr(verify_all, "has_xdist", lambda py: pytest.fail("不跑后端全量时不应探测 xdist"))

    assert verify_all.main(["--quick"]) == 0
    assert not any(step.name == "backend pytest" for step in ran)
    assert "后端全量" not in capsys.readouterr().out


@pytest.mark.parametrize(("system", "kernel", "rc", "listeners", "node", "ok", "message"), [
    ("darwin", "Darwin", 1, "", None, True, ""),
    ("darwin", "Darwin", 0, "42", None, False, "手动停止"),
    ("linux", "Linux", 0, "[::]:8765", None, False, "手动停止"),
    ("linux", "microsoft-standard-WSL2", 0, "", "/mnt/c/example/node", False, "Linux 版 Node"),
    ("linux", "microsoft-standard-WSL2", 0, "", "/opt/example-linux-runtime/node", True, ""),
])
def test_release_preflight(system, kernel, rc, listeners, node, ok, message, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("WSL_DISTRO_NAME", raising=False)
    monkeypatch.setattr(verify_all.sys, "platform", system)
    monkeypatch.setattr(verify_all.platform, "release", lambda: kernel)
    monkeypatch.setattr(verify_all.shutil, "which", lambda _: node)
    calls = []

    def probe(command, **kwargs):
        calls.append(command)
        if command[0] == "pgrep":
            return subprocess.CompletedProcess(command, 1, "", "")
        return subprocess.CompletedProcess(command, rc, listeners, "")

    monkeypatch.setattr(verify_all.subprocess, "run", probe)
    assert verify_all.main(["--release-preflight"]) == (0 if ok else 1)
    assert calls[:1] == ([["lsof", "-nP", "-t", "-iTCP:8765", "-sTCP:LISTEN"]] if system == "darwin" else
                     [["ss", "-H", "-ltn", "sport = :8765"]])
    out = capsys.readouterr()
    assert out.out == ""
    if ok:
        assert out.err == ""
    else:
        assert message in out.err


@pytest.mark.parametrize(("node", "npm", "blocked"), [
    ("/opt/example/node", "/mnt/d/example/npm", "npm"),
    ("/mnt/E/example/node", "/opt/example/npm", "node"),
    ("/mnt/d/example/node", "/mnt/f/example/npm", "node、npm"),
    ("/mnt/data/example/node", "/opt/example/npm", ""),
])
def test_wsl_checks_node_and_npm_independently(monkeypatch, capsys, node, npm, blocked):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("WSL_DISTRO_NAME", "example")
    monkeypatch.setattr(verify_all.sys, "platform", "linux")
    monkeypatch.setattr(verify_all.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, int(cmd[0] == "pgrep"), "", ""))
    monkeypatch.setattr(verify_all.shutil, "which", {"node": node, "npm": npm}.get)
    assert verify_all.release_preflight() is (not blocked)
    message = capsys.readouterr().err
    if blocked:
        assert f"的 {blocked} 落在 Windows 盘" in message
    else:
        assert message == ""


def test_wsl_checks_windows_fallbacks_and_symlink_targets(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setenv("WSL_DISTRO_NAME", "example")
    monkeypatch.setattr(verify_all.sys, "platform", "linux")
    monkeypatch.setattr(verify_all.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, int(cmd[0] == "pgrep"), "", ""))
    alias = tmp_path / "npm.cmd"
    alias.symlink_to("/mnt/z/example/npm.cmd")
    monkeypatch.setattr(verify_all.shutil, "which", {"node.exe": "/mnt/d/example/node.exe", "npm.cmd": str(alias)}.get)
    assert not verify_all.release_preflight()
    assert "的 node、npm 落在 Windows 盘" in capsys.readouterr().err


@pytest.mark.parametrize("problem", ["missing", "timeout", "error"])
def test_release_probe_failure_stops_before_verification(problem, monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.setattr(verify_all.sys, "platform", "darwin")

    def fail_probe(cmd, **kwargs):
        if problem == "missing":
            raise FileNotFoundError()
        if problem == "timeout":
            raise subprocess.TimeoutExpired(cmd, 10)
        return subprocess.CompletedProcess(cmd, 1, "", "failed")

    monkeypatch.setattr(verify_all.subprocess, "run", fail_probe)
    monkeypatch.setattr(verify_all, "venv_python", lambda: pytest.fail("预检失败后仍启动验证"))
    assert verify_all.main(["--release"]) == 1
    assert capsys.readouterr().err.count("无法检查 8765") == 1


@pytest.mark.parametrize("rc,stdout,stderr", [(2, "", ""), (1, "", "error"), (0, "bad", "")])
def test_process_probe_errors_do_not_mean_idle(monkeypatch, capsys, rc, stdout, stderr):
    def probe(cmd, **kw):
        if cmd[0] == "pgrep":
            return subprocess.CompletedProcess(cmd, rc, stdout, stderr)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(verify_all.subprocess, "run", probe)
    assert not verify_all.writer_preflight()
    assert "pgrep" in capsys.readouterr().err


def test_github_actions_skips_local_preflight(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(verify_all.subprocess, "run", lambda *_a, **_k: pytest.fail("不应探测端口"))
    monkeypatch.setattr(verify_all.shutil, "which", lambda _: pytest.fail("不应探测 Node"))
    assert verify_all.main(["--release-preflight"]) == 0


def test_release_wrapper_stops_on_preflight_before_git(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    wrapper = scripts / "release_verify.sh"
    wrapper.write_bytes((verify_all.REPO_ROOT / "scripts" / wrapper.name).read_bytes())
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\n[ "$2" = "--release-preflight" ] || exit 2\necho "预检拦截" >&2\nexit 1\n')
    python.chmod(0o755)
    result = subprocess.run(["bash", str(wrapper)], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 1 and result.stdout == "" and result.stderr.strip() == "预检拦截"


def test_stage_markers_reach_piped_stdout_before_child_output():
    """v1.12.8(P4-②):stdout 是管道时,阶段标记必须先于子进程输出落进同一管道。

    子进程继承 fd 直写管道;父进程若仍块缓冲,标记会滞留到退出才刷出、排在子进程输出之后。
    这里用独立解释器跑真实 main() 与真实 run_step,只把验证计划换成一条打印哨兵的子进程,
    不触发任何真实验证;剥掉 PYTHONUNBUFFERED,避免环境变量替代码掩盖缓冲问题。
    """
    driver = textwrap.dedent(
        """
        import sys
        from pathlib import Path

        sys.path.insert(0, sys.argv[1])
        import scripts.verify_all as v

        v.venv_python = lambda: Path(sys.executable)
        v.writer_preflight = lambda: True
        v.check_calendar_coverage = lambda py: 0.0
        v.build_steps = lambda **_kwargs: [v.VerificationStep(
            "child probe",
            [sys.executable, "-c", "print('CHILD-STDOUT-SENTINEL')"],
            v.REPO_ROOT,
        )]
        raise SystemExit(v.main(["--verbose"]))
        """
    )
    env = {key: value for key, value in os.environ.items() if key != "PYTHONUNBUFFERED"}
    env["PYTHONIOENCODING"] = "utf-8"
    proc = subprocess.run(
        [sys.executable, "-c", driver, str(verify_all.REPO_ROOT)],
        cwd=verify_all.REPO_ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=60,
        check=False,
    )

    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    marker = out.index("===== verify_all ▶ 1/1 child probe =====")
    child = out.index("CHILD-STDOUT-SENTINEL")
    assert marker < out.index("  cmd=", marker) < child
    assert child < out.index("===== verify_all ✓ child probe")


@pytest.mark.parametrize("argv", [[], ["--lint"], ["--quick"], ["--changed"], ["--release"]])
def test_all_backend_modes_reject_writers_before_suites(argv, monkeypatch, capsys):
    # CI 由 setup-python 提供解释器，预检用例不依赖仓库内的虚拟环境。
    monkeypatch.setattr(verify_all, "venv_python", lambda: PYTHON)
    monkeypatch.setattr(verify_all, "npm_invocation", lambda: NPM)
    monkeypatch.setattr(verify_all, "detect_scope", lambda *a, **kw: classify_paths(["core/test.py"]))
    monkeypatch.setattr(verify_all, "check_calendar_coverage", lambda *_: pytest.fail("不应启动日历检查"))
    monkeypatch.setattr(verify_all, "run_step", lambda *a, **kw: pytest.fail("不应启动验证"))
    monkeypatch.setattr(verify_all.sys, "platform", "linux")

    def probe(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, "12345\n" if cmd[0] == "pgrep" else "", "")

    monkeypatch.setattr(verify_all.subprocess, "run", probe)
    assert verify_all.main(argv) == 1
    err = capsys.readouterr().err
    assert "12345" in err and "run_server.py stop" in err


@pytest.mark.parametrize("args,expected", [
    ([".venv/bin/python", "run_server.py", "start", "--reload"], True),
    (["python3.14", "-m", "uvicorn", "web.main:app", "--port", "9999"], True),
    (["/tmp/bin/gunicorn", "-w", "2", "web.main:app"], True),
    (["gunicorn: master [web.main:app]"], True),
    (["python", "-X", "dev", "-m", "uvicorn", "web.main:app", "--port", "9999"], True),
    (["python", "-m", "uvicorn", "other:app"], False),
    (["python", "run_server.py", "stop"], False),
    (["bash", "-c", "python run_server.py start"], False),
])
def test_writer_pattern_with_real_pgrep(args, expected):
    # 用休眠进程模拟命令行，不导入项目也不启动服务。只核对自己的 PID。
    import shutil
    if not shutil.which("pgrep") or not shutil.which("sleep"):
        pytest.skip("本机没有 pgrep 或 sleep")
    proc = subprocess.Popen([" ".join(args), "15"], executable=shutil.which("sleep"))
    try:
        result = subprocess.run(["pgrep", "-f", verify_all._SERVER_PATTERN],
                                capture_output=True, text=True, timeout=3)
        assert result.returncode in (0, 1), result.stderr
        assert (str(proc.pid) in result.stdout.split()) == expected
    finally:
        proc.terminate()
        proc.wait(timeout=3)


@pytest.mark.parametrize("status", [0, 7])
def test_quiet_step_replays_both_streams_only_on_failure(tmp_path, capsys, status):
    step = verify_all.VerificationStep(
        "sample", [sys.executable, "-c", f"import sys;print('child-out');print('child-err',file=sys.stderr);sys.exit({status})"],
        tmp_path,
    )
    if status:
        with pytest.raises(SystemExit) as exc:
            verify_all.run_step(step, index=1, total=1)
        assert exc.value.code == status
        err = capsys.readouterr().err
        assert all(x in err for x in ("child-out", "child-err", "FAIL", "--verbose"))
    else:
        verify_all.run_step(step, index=1, total=1)
        output = capsys.readouterr()
        assert not output.err and output.out.startswith("OK sample ")
        assert len(output.out.splitlines()) == 1 and "child-" not in output.out


def test_line_buffering_setup_tolerates_streams_without_reconfigure(monkeypatch):
    # 被替换成 StringIO 等无 reconfigure 的流时只跳过,不得让 main() 启动即崩。
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    verify_all._enable_line_buffered_stdio()
    verify_all._flush_stdio()

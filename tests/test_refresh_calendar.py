"""scripts/refresh_calendar.py 单测 —— chinese-calendar 年度自动刷新 + 覆盖探测。

覆盖年限 = 上游 chinese_calendar + core/cn_calendar_overlay 覆盖层(子进程调 calendar_coverage())。
不触网:main() 控制流里 probe/do_upgrade/run_restart 全 mock;另有不 mock 的子进程用例从非仓库 cwd
以绝对路径启动探测,钉住 cwd / sys.path 修正。退出码契约:
- dry-run 不调 do_upgrade(纯只读)
- --execute 升级后版本变化 → 退出 10(给 cron restart 信号)+ 触发 restart-cmd
- 版本未变 → 退出 0、不 restart;普通升级/重启失败 → 退出 1
- 当前年覆盖无法保证(升级失败或后探测异常/仍落后)→ 退出 2,部署须中止
- 首次安装也视为变化;重启失败留下 pending,下次无版本变化仍重试
"""
import importlib.metadata
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

from core import cn_calendar_overlay
from core.trading_calendar import calendar_coverage
from tests.cn_overlay_samples import committed_overlay_years

# scripts/ 不是包,按路径加载模块
_SPEC = importlib.util.spec_from_file_location(
    "refresh_calendar",
    Path(__file__).resolve().parents[1] / "scripts" / "refresh_calendar.py",
)
rc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rc)

CURRENT_YEAR = rc.date.today().year
NEXT_YEAR = CURRENT_YEAR + 1
PREVIOUS_YEAR = CURRENT_YEAR - 1
REPO_ROOT = Path(__file__).resolve().parents[1]


def _cov(version, upstream, *, overlay=(), invalid=(), superseded=()):
    """probe() 的返回形状:上游覆盖到 upstream,覆盖层 overlay 年份连续生效。"""
    overlay = list(overlay)
    return {
        "version": version,
        "upstream_max": upstream,
        "effective_max": max([upstream, *overlay]),
        "overlay_years": overlay,
        "overlay_invalid": list(invalid),
        "overlay_superseded": list(superseded),
    }


def _probe_stdout(**overrides):
    info = _cov("1.11.0", 2026)
    info.update(overrides)
    return json.dumps(info) + "\n"


class TestRequirementSpec:
    def test_reads_constraint_from_requirements(self):
        # 真 requirements.txt 里钉了 chinese-calendar>=1.11,<2.0
        spec = rc.requirement_spec()
        assert spec.startswith("chinese-calendar")
        assert "<2.0" in spec  # 上限单一真源,升级不跨大版本

    def test_fallback_when_file_missing(self, tmp_path):
        with mock.patch.object(rc, "REQUIREMENTS", tmp_path / "nope.txt"):
            assert rc.requirement_spec() == "chinese-calendar>=1.11,<2.0"


class TestProbe:
    def _proc(self, rc_code=0, out="", err=""):
        m = mock.Mock()
        m.returncode = rc_code
        m.stdout = out
        m.stderr = err
        return m

    def test_parses_coverage_json_and_runs_in_repo_root(self):
        with mock.patch.object(rc.subprocess, "run", return_value=self._proc(out=_probe_stdout())) as run:
            assert rc.probe("py") == _cov("1.11.0", 2026)
        args, kwargs = run.call_args
        assert args[0][:2] == ["py", "-c"]
        assert args[0][-1] == str(rc.REPO_ROOT)          # 仓库根经 argv 插进 sys.path
        assert kwargs["cwd"] == str(rc.REPO_ROOT)

    def test_nonzero_returns_none(self):
        with mock.patch.object(rc.subprocess, "run", return_value=self._proc(rc_code=1, err="boom")):
            assert rc.probe("py") is None

    @pytest.mark.parametrize("out", [
        "garbage",
        "1.11.0 2026\n",                                   # 旧格式
        json.dumps({"version": "1.11.0", "upstream_max": 2026}),
        _probe_stdout(effective_max="2027"),
        _probe_stdout(overlay_years=["2027"]),
        _probe_stdout(overlay_invalid="bad"),
        _probe_stdout(version=None),
    ])
    def test_malformed_output_returns_none(self, out):
        with mock.patch.object(rc.subprocess, "run", return_value=self._proc(out=out)):
            assert rc.probe("py") is None

    def test_oserror_returns_none(self):
        with mock.patch.object(rc.subprocess, "run", side_effect=OSError("no python")):
            assert rc.probe("py") is None

    def test_real_subprocess_from_foreign_cwd(self, tmp_path, monkeypatch):
        """不 mock:从非仓库 cwd 调用,子进程仍能导入项目 core 并与进程内覆盖一致。"""
        monkeypatch.chdir(tmp_path)
        info = rc.probe(sys.executable)
        monkeypatch.setattr(cn_calendar_overlay, "OVERLAY_YEARS", committed_overlay_years())
        expected = calendar_coverage()
        assert info is not None
        assert info["version"] == importlib.metadata.version("chinese-calendar")
        for key, value in expected.items():
            assert info[key] == value

    def test_project_import_failure_returns_none(self, tmp_path, monkeypatch):
        """仓库根找不到 core(部署不全 / 路径错)→ 探测失败,--check 据此退出 2。"""
        monkeypatch.setattr(rc, "REPO_ROOT", tmp_path)
        monkeypatch.chdir(tmp_path)
        assert rc.probe(sys.executable) is None


class TestCheckMode:


    @pytest.mark.parametrize("probed,expected", [
        (_cov("1.11.0", CURRENT_YEAR), 0),
        (_cov("1.12.0", NEXT_YEAR), 0),
        (_cov("1.10.0", CURRENT_YEAR - 1), 2),   # 当前年未覆盖 → 部署必须中止
        (_cov("1.10.0", CURRENT_YEAR - 1, overlay=[CURRENT_YEAR]), 0),   # 覆盖层补上当前年
        (_cov("1.11.0", CURRENT_YEAR, invalid=["2027: complete 须为 True"]), 2),   # 覆盖层不合法
        (None, 2),                           # 探测失败 = 无法证明覆盖
    ])
    def test_check_is_readonly_and_gates_current_year(self, probed, expected):
        with mock.patch.object(rc, "probe", return_value=probed), \
             mock.patch.object(rc, "do_upgrade") as up, \
             mock.patch.object(rc, "run_restart") as restart:
            assert rc.main(["--check"]) == expected
            up.assert_not_called()
            restart.assert_not_called()

    def test_check_warns_from_november_when_next_year_missing(self, caplog):
        from datetime import date as real_date

        with mock.patch.object(rc, "probe", return_value=_cov("1.11.0", 2026)), \
             mock.patch.object(rc, "date") as clock, \
             caplog.at_level("WARNING", logger="calendar_refresh"):
            clock.today.return_value = real_date(2026, 11, 2)
            assert rc.main(["--check"]) == 0
        assert any("次年 2027 未覆盖" in r.getMessage() for r in caplog.records)

    @pytest.mark.parametrize("probed,expected,warned", [
        (_cov("1.11.0", 2026, overlay=[2027]), 0, "覆盖层 [2027] 生效中"),
        (_cov("1.11.0", 2026), 2, None),
        (_cov("1.11.0", 2026, overlay=[2027], invalid=["2028: 与上游覆盖年份不连续"]), 2, None),
        (_cov("1.12.0", 2027, superseded=[2027]), 0, "已被上游覆盖"),
    ])
    def test_check_january_with_overlay(self, probed, expected, warned, caplog):
        """跨年后当前年 2027:上游只到 2026 时由覆盖层兜住;覆盖层不合法 / 缺失 → 2。"""
        from datetime import date as real_date

        with mock.patch.object(rc, "probe", return_value=probed), \
             mock.patch.object(rc, "date") as clock, \
             caplog.at_level("INFO", logger="calendar_refresh"):
            clock.today.return_value = real_date(2027, 1, 4)
            assert rc.main(["--check"]) == expected
        messages = [r.getMessage() for r in caplog.records]
        if warned:
            assert any(warned in m for m in messages)
        if probed["overlay_invalid"]:
            assert any(probed["overlay_invalid"][0] in m for m in messages)

    def test_check_and_execute_mutually_exclusive(self):
        with pytest.raises(SystemExit):
            rc.main(["--check", "--execute"])

    def test_check_script_runs_from_foreign_cwd_by_absolute_path(self, tmp_path, monkeypatch):

        monkeypatch.setattr(cn_calendar_overlay, "OVERLAY_YEARS", committed_overlay_years())
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "refresh_calendar.py"), "--check"],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            timeout=120,
        )
        coverage = calendar_coverage()
        covered = not coverage["overlay_invalid"] and coverage["effective_max"] >= rc.date.today().year
        assert proc.returncode == (0 if covered else 2), proc.stderr
        assert f"chinese-calendar={importlib.metadata.version('chinese-calendar')}" in proc.stderr
        assert f"合计覆盖到 {coverage['effective_max']}" in proc.stderr


class TestMain:
    def test_dry_run_is_readonly(self):
        # 干跑(默认)不调 do_upgrade,退出 0
        with mock.patch.object(rc, "probe", return_value=_cov("1.11.0", CURRENT_YEAR)), \
             mock.patch.object(rc, "do_upgrade") as up:
            assert rc.main([]) == 0
            up.assert_not_called()

    def test_execute_changed_returns_10_and_restarts(self, tmp_path):
        # 版本变化且当前年有覆盖 → 退出 10 + 触发 restart
        pending = tmp_path / "pending"
        with mock.patch.object(rc, "RESTART_PENDING", pending), \
             mock.patch.object(
                 rc,
                 "probe",
                 side_effect=[_cov("1.11.0", CURRENT_YEAR), _cov("1.12.0", NEXT_YEAR)],
             ), \
             mock.patch.object(rc, "do_upgrade", return_value=True), \
             mock.patch.object(rc, "run_restart", return_value=True) as restart:
            assert rc.main(["--execute", "--restart-cmd", "systemctl restart x"]) == 10
            restart.assert_called_once_with("systemctl restart x")
            assert not pending.exists()

    def test_execute_no_change_returns_0_no_restart(self, tmp_path):
        # 已最新:before==after → 退出 0,不 restart
        with mock.patch.object(rc, "RESTART_PENDING", tmp_path / "pending"), \
             mock.patch.object(
                 rc,
                 "probe",
                 side_effect=[_cov("1.11.0", NEXT_YEAR), _cov("1.11.0", NEXT_YEAR)],
             ), \
             mock.patch.object(rc, "do_upgrade", return_value=True), \
             mock.patch.object(rc, "run_restart") as restart:
            assert rc.main(["--execute", "--restart-cmd", "systemctl restart x"]) == 0
            restart.assert_not_called()

    def test_execute_change_is_judged_by_upstream_version_only(self, tmp_path):
        # 覆盖层随代码发布:同一上游版本下覆盖层年份变化不算「变化」,不触发重启
        with mock.patch.object(rc, "RESTART_PENDING", tmp_path / "pending"), \
             mock.patch.object(
                 rc,
                 "probe",
                 side_effect=[
                     _cov("1.11.0", CURRENT_YEAR),
                     _cov("1.11.0", CURRENT_YEAR, overlay=[NEXT_YEAR]),
                 ],
             ), \
             mock.patch.object(rc, "do_upgrade", return_value=True), \
             mock.patch.object(rc, "run_restart") as restart:
            assert rc.main(["--execute", "--restart-cmd", "systemctl restart x"]) == 0
            restart.assert_not_called()

    def test_execute_upgrade_failure_returns_1(self):
        with mock.patch.object(rc, "probe", return_value=_cov("1.11.0", CURRENT_YEAR)), \
             mock.patch.object(rc, "do_upgrade", return_value=False):
            assert rc.main(["--execute"]) == 1

    def test_execute_changed_without_restart_cmd_still_returns_10(self):
        # 无 --restart-cmd:仍退出 10(由 cron 决定是否 restart),不报错
        with mock.patch.object(
                 rc,
                 "probe",
                 side_effect=[_cov("1.11.0", CURRENT_YEAR), _cov("1.12.0", NEXT_YEAR)],
             ), \
             mock.patch.object(rc, "do_upgrade", return_value=True), \
             mock.patch.object(rc, "run_restart") as restart:
            assert rc.main(["--execute"]) == 10
            restart.assert_not_called()

    def test_execute_post_probe_failure_returns_2(self):
        with mock.patch.object(rc, "probe", side_effect=[_cov("1.11.0", CURRENT_YEAR), None]), \
             mock.patch.object(rc, "do_upgrade", return_value=True):
            assert rc.main(["--execute"]) == 2

    def test_execute_uncovered_and_upgrade_failure_returns_2(self):
        with mock.patch.object(rc, "probe", return_value=_cov("1.10.0", PREVIOUS_YEAR)), \
             mock.patch.object(rc, "do_upgrade", return_value=False):
            assert rc.main(["--execute"]) == 2

    def test_execute_upgrade_still_uncovered_returns_2(self):
        with mock.patch.object(
                 rc,
                 "probe",
                 side_effect=[
                     _cov("1.10.0", PREVIOUS_YEAR),
                     _cov("1.10.1", PREVIOUS_YEAR),
                 ],
             ), \
             mock.patch.object(rc, "do_upgrade", return_value=True):
            assert rc.main(["--execute"]) == 2

    def test_execute_first_install_counts_as_change(self, tmp_path):
        pending = tmp_path / "pending"
        with mock.patch.object(rc, "RESTART_PENDING", pending), \
             mock.patch.object(rc, "probe", side_effect=[None, _cov("1.12.0", NEXT_YEAR)]), \
             mock.patch.object(rc, "do_upgrade", return_value=True), \
             mock.patch.object(rc, "run_restart", return_value=True) as restart:
            assert rc.main(["--execute", "--restart-cmd", "systemctl restart x"]) == 10
            restart.assert_called_once_with("systemctl restart x")
            assert not pending.exists()

    def test_restart_failure_leaves_pending_for_next_run(self, tmp_path):
        pending = tmp_path / "pending"
        with mock.patch.object(rc, "RESTART_PENDING", pending), \
             mock.patch.object(
                 rc,
                 "probe",
                 side_effect=[_cov("1.11.0", CURRENT_YEAR), _cov("1.12.0", NEXT_YEAR)],
             ), \
             mock.patch.object(rc, "do_upgrade", return_value=True), \
             mock.patch.object(rc, "run_restart", return_value=False):
            assert rc.main(["--execute", "--restart-cmd", "systemctl restart x"]) == 1
            assert pending.read_text(encoding="utf-8").strip() == "1.12.0"

        with mock.patch.object(rc, "RESTART_PENDING", pending), \
             mock.patch.object(
                 rc,
                 "probe",
                 side_effect=[_cov("1.12.0", NEXT_YEAR), _cov("1.12.0", NEXT_YEAR)],
             ), \
             mock.patch.object(rc, "do_upgrade", return_value=True), \
             mock.patch.object(rc, "run_restart", return_value=True) as restart:
            assert rc.main(["--execute", "--restart-cmd", "systemctl restart x"]) == 0
            restart.assert_called_once_with("systemctl restart x")
            assert not pending.exists()

    def test_pending_marker_write_failure_still_restarts(self, tmp_path):
        pending = tmp_path / "missing" / "pending"
        with mock.patch.object(rc, "RESTART_PENDING", pending), \
             mock.patch.object(
                 rc,
                 "probe",
                 side_effect=[_cov("1.11.0", CURRENT_YEAR), _cov("1.12.0", NEXT_YEAR)],
             ), \
             mock.patch.object(rc, "do_upgrade", return_value=True), \
             mock.patch.object(rc, "mark_restart_pending", return_value=False), \
             mock.patch.object(rc, "run_restart", return_value=True) as restart:
            assert rc.main(["--execute", "--restart-cmd", "systemctl restart x"]) == 10
            restart.assert_called_once_with("systemctl restart x")

    def test_execute_and_dry_run_mutually_exclusive(self):
        with pytest.raises(SystemExit):
            rc.main(["--execute", "--dry-run"])


class TestDeploymentWiring:
    def test_both_deploy_paths_run_refresh_and_install_cron(self):
        root = Path(__file__).resolve().parents[1]
        deploy = (root / "scripts/deploy.sh").read_text(encoding="utf-8")
        for marker in (
            "refresh_calendar.py --check",
            "/etc/cron.d/fund-cockpit-calendar",
            "/etc/logrotate.d/fund-cockpit-calendar",
            "rm -f data/.calendar_refresh_restart_pending",
        ):
            assert marker in deploy

        assert "refresh_calendar.py --execute" not in deploy
        cron = (root / "scripts/calendar-refresh.cron").read_text(encoding="utf-8")
        assert "refresh_calendar.py --check" in cron
        assert "--execute" not in cron and "--restart-cmd" not in cron


def _gate_stdout(upstream, *, overlay=(), invalid=(), superseded=()):
    info = _cov("1.11.0", upstream, overlay=overlay, invalid=invalid, superseded=superseded)
    info.pop("version")
    return json.dumps(info) + "\n"


class TestCoverageGate:
    @pytest.mark.parametrize("day,coverage,blocked", [
        ("2026-11-30", 2026, False),
        ("2026-12-01", 2026, True),
        ("2026-12-31", 2027, False),
        ("2027-01-01", 2026, True),
        ("2027-01-01", 2027, False),
    ])
    def test_december_requires_next_year(self, day, coverage, blocked):
        """11 月告警、12 月拦截,次年数据补齐后恢复;跨年仍要求当年覆盖。"""
        from datetime import date
        from scripts import verify_all

        proc = mock.Mock(returncode=0, stdout=_gate_stdout(coverage), stderr="")
        with mock.patch.object(verify_all, "date") as clock, \
             mock.patch.object(verify_all.subprocess, "run", return_value=proc):
            clock.today.return_value = date.fromisoformat(day)
            if blocked:
                with pytest.raises(SystemExit) as exc:
                    verify_all.check_calendar_coverage(Path("python"))
                assert exc.value.code == 1
            else:
                verify_all.check_calendar_coverage(Path("python"))

    @pytest.mark.parametrize("day", ["2026-12-01", "2027-01-04"])
    def test_overlay_satisfies_gate_with_warning(self, day, capsys):
        """12 月 / 跨年:上游只到 2026、覆盖层补 2027 → 放行,但 WARN 提示上游发版后升级 pin。"""
        from datetime import date
        from scripts import verify_all

        proc = mock.Mock(returncode=0, stdout=_gate_stdout(2026, overlay=[2027]), stderr="")
        with mock.patch.object(verify_all, "date") as clock, \
             mock.patch.object(verify_all.subprocess, "run", return_value=proc):
            clock.today.return_value = date.fromisoformat(day)
            verify_all.check_calendar_coverage(Path("python"))
        out = capsys.readouterr().out
        assert "上游 chinese_calendar 到 2026 + 覆盖层 [2027]" in out
        assert "⚠ WARN 靠覆盖层 [2027]" in out
        assert "✗ FAIL" not in out

    def test_superseded_overlay_warns(self, capsys):
        from datetime import date
        from scripts import verify_all

        proc = mock.Mock(returncode=0, stdout=_gate_stdout(2027, superseded=[2027]), stderr="")
        with mock.patch.object(verify_all, "date") as clock, \
             mock.patch.object(verify_all.subprocess, "run", return_value=proc):
            clock.today.return_value = date(2026, 12, 1)
            verify_all.check_calendar_coverage(Path("python"))
        assert "覆盖层 [2027] 已被上游覆盖" in capsys.readouterr().out

    def test_invalid_overlay_fails_with_reasons(self, capsys):
        """覆盖层不合法 → FAIL 并逐条打印原因,即使覆盖年限本身够用。"""
        from datetime import date
        from scripts import verify_all

        reasons = ["2028: 与上游覆盖年份不连续(上游覆盖到 2026,覆盖层须从 2027 起逐年连续)"]
        proc = mock.Mock(returncode=0, stdout=_gate_stdout(2026, invalid=reasons), stderr="")
        with mock.patch.object(verify_all, "date") as clock, \
             mock.patch.object(verify_all.subprocess, "run", return_value=proc), \
             pytest.raises(SystemExit) as exc:
            clock.today.return_value = date(2026, 10, 18)
            verify_all.check_calendar_coverage(Path("python"))
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "覆盖层不合法" in out and reasons[0] in out

    def test_probe_runs_in_repo_root_with_root_on_sys_path(self):
        from datetime import date
        from scripts import verify_all

        proc = mock.Mock(returncode=0, stdout=_gate_stdout(2027), stderr="")
        with mock.patch.object(verify_all, "date") as clock, \
             mock.patch.object(verify_all.subprocess, "run", return_value=proc) as run:
            clock.today.return_value = date(2026, 10, 18)
            verify_all.check_calendar_coverage(Path("python"))
        args, kwargs = run.call_args
        assert args[0][-1] == str(verify_all.REPO_ROOT)
        assert kwargs["cwd"] == str(verify_all.REPO_ROOT)

    def test_verify_all_hard_fails_when_current_year_uncovered(self):
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location(
            "verify_all_for_calendar_test",
            root / "scripts" / "verify_all.py",
        )
        verify_all = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verify_all)
        proc = mock.Mock(
            returncode=0,
            stdout=_gate_stdout(verify_all.date.today().year - 1),
            stderr="",
        )
        with mock.patch.object(verify_all.subprocess, "run", return_value=proc), \
             pytest.raises(SystemExit) as exc:
            verify_all.check_calendar_coverage(Path("python"))
        assert exc.value.code == 1

    @pytest.mark.parametrize("probe", [
        OSError("python 不存在"),
        mock.Mock(returncode=1, stdout="", stderr="ModuleNotFoundError: No module named 'chinese_calendar'"),
        mock.Mock(returncode=0, stdout="not-a-year\n", stderr=""),
        mock.Mock(returncode=0, stdout="2027\n", stderr=""),          # 旧探测格式
        mock.Mock(returncode=0, stdout=json.dumps({"upstream_max": 2026}), stderr=""),
    ])
    def test_probe_failure_is_fail_closed(self, probe):
        """探测不了覆盖年限 = 无法证明覆盖:启动失败 / 非零退出 / 输出不可解析一律 FAIL。"""
        from scripts import verify_all

        kwargs = {"side_effect": probe} if isinstance(probe, Exception) else {"return_value": probe}
        with mock.patch.object(verify_all.subprocess, "run", **kwargs), \
             pytest.raises(SystemExit) as exc:
            verify_all.check_calendar_coverage(Path("python"))
        assert exc.value.code == 1

    def test_real_probe_from_foreign_cwd(self, tmp_path, monkeypatch, capsys):
        """不 mock:从非仓库 cwd 调真实探测子进程,结论与进程内 calendar_coverage() 一致。"""
        from scripts import verify_all

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(cn_calendar_overlay, "OVERLAY_YEARS", committed_overlay_years())
        coverage = calendar_coverage()
        today = verify_all.date.today()
        required = today.year + (1 if today.month == 12 else 0)
        if coverage["overlay_invalid"] or coverage["effective_max"] < required:
            with pytest.raises(SystemExit) as exc:
                verify_all.check_calendar_coverage(Path(sys.executable))
            assert exc.value.code == 1
        else:
            verify_all.check_calendar_coverage(Path(sys.executable))
        out = capsys.readouterr().out
        assert f"上游 chinese_calendar 到 {coverage['upstream_max']}" in out

    def test_real_probe_project_import_failure_is_fail_not_warn(self, tmp_path, monkeypatch, capsys):
        """仓库根下没有 core:探测子进程导入失败 → FAIL(不能 WARN 放行)。"""
        from scripts import verify_all

        monkeypatch.setattr(verify_all, "REPO_ROOT", tmp_path)
        monkeypatch.chdir(tmp_path)
        with pytest.raises(SystemExit) as exc:
            verify_all.check_calendar_coverage(Path(sys.executable))
        assert exc.value.code == 1
        out = capsys.readouterr().out
        assert "No module named 'core'" in out
        assert "✗ FAIL" in out and "⚠ WARN" not in out

"""A1 shadow runner(PR-7 子任务一)契约测试 —— 纯编排,无真实子进程/网络/账本。"""

import fcntl
import importlib.util
import json
import re
import subprocess
import sys

import pytest
from pathlib import Path
from types import SimpleNamespace

RUNNER_PATH = Path(__file__).resolve().parents[1] / "scripts" / "a1_shadow_runner.py"
SPEC = importlib.util.spec_from_file_location("a1_shadow_runner", RUNNER_PATH)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)

ALL_ON = {name: runner.SWITCH_ENABLED for name in runner.PRODUCER_NAMES}
FUND_CODES = ("017730", "018229", "270023", "018732", "163816", "470058", "018277")
MIGRATION_IDENTITY = "valuation-ledger-v1-identity-v1:" + "a" * 64


def _preflight_stdout(*, migration_required=True):
    payload = {
        "schema": "a1_shadow_preflight_v1",
        "ready": True,
        "migration_required": migration_required,
    }
    if migration_required:
        payload["migration_identity_fingerprint"] = MIGRATION_IDENTITY
    return json.dumps(payload)


class FakeRunner:
    """记录每次子进程调用;可按脚本名注入 returncode / 异常。"""

    def __init__(self, behaviors=None):
        self.behaviors = behaviors or {}
        self.calls = []

    def __call__(self, command, **kwargs):
        self.calls.append((list(command), kwargs))
        script = Path(command[1]).name
        extra = command[2:]
        key = script if "--producer" not in extra else extra[extra.index("--producer") + 1]
        action = self.behaviors.get(key, 0)
        if isinstance(action, BaseException):
            raise action
        if isinstance(action, tuple):
            returncode, stdout = action
        else:
            returncode = action
            stdout = (
                _preflight_stdout()
                if script == "a1_shadow_preflight.py" and action == 0
                else "RAW-CHILD-STDOUT-017730"
            )
        return SimpleNamespace(returncode=returncode, stdout=stdout)


class TestSwitches:
    def test_only_literal_one_enables(self):
        assert runner.resolve_switch("1") == runner.SWITCH_ENABLED

    def test_zero_empty_and_unset_disable(self):
        assert runner.resolve_switch("0") == runner.SWITCH_DISABLED
        assert runner.resolve_switch("") == runner.SWITCH_DISABLED
        assert runner.resolve_switch(None) == runner.SWITCH_DISABLED

    def test_everything_else_fails_closed(self):
        for raw in ("true", "yes", "on", "2", " 1", "1 ", "01", "enabled"):
            assert runner.resolve_switch(raw) == runner.SWITCH_INVALID, raw

    def test_default_environment_is_all_off(self):
        assert set(runner.resolve_switches({}).values()) == {runner.SWITCH_DISABLED}

    def test_each_producer_has_independent_env_switch(self):
        env_names = [env for _n, env, _s, _e in runner.PRODUCERS]
        assert len(env_names) == len(set(env_names)) == 3
        assert runner.PRODUCER_NAMES == ("factor", "convertible", "bond_mean"), "gsz 生产者已随 v1.16.0 移除"
        switches = runner.resolve_switches({"FC_A1_SHADOW_CONVERTIBLE": "1", "FC_A1_SHADOW_GSZ": "1"})
        assert switches["convertible"] == runner.SWITCH_ENABLED
        assert "gsz" not in switches, "旧环境文件里残留的 GSZ 开关被忽略"
        assert all(
            switches[name] == runner.SWITCH_DISABLED
            for name in runner.PRODUCER_NAMES if name != "convertible"
        )


class TestCommands:
    def test_double_gate_dry_run_never_passes_execute(self, tmp_path):
        fake = FakeRunner()
        runner.run_producers(ALL_ON, execute=False, lock_dir=tmp_path, runner=fake)
        assert len(fake.calls) == 3
        for command, _kwargs in fake.calls:
            assert "--execute" not in command

    def test_execute_gate_passes_execute_to_every_child(self, tmp_path):
        fake = FakeRunner()
        runner.run_producers(ALL_ON, execute=True, lock_dir=tmp_path, runner=fake)
        assert len(fake.calls) == 3
        for command, _kwargs in fake.calls:
            assert command.count("--execute") == 1

    def test_execute_cli_gate_runs_preflight_before_any_producer(self, tmp_path):
        order = []

        class RecordingRunner(FakeRunner):
            def __call__(self, command, **kwargs):
                order.append(Path(command[1]).name)
                return super().__call__(command, **kwargs)

        fake = RecordingRunner()
        env = {
            runner.CONFIG_VERSION_ENV: runner.CONFIG_VERSION,
            runner.PREFLIGHT_BACKUP_ENV: str(tmp_path / "backup.json"),
        }
        results, preflight = runner.run_with_preflight(
            ALL_ON,
            execute=True,
            lock_dir=tmp_path / "locks",
            producer_runner=fake,
            preflight_runner=fake,
            environ=env,
        )

        assert preflight["status"] == runner.PREFLIGHT_OK
        assert order[0] == "a1_shadow_preflight.py"
        preflight_command = fake.calls[0][0]
        assert "--write-attestation" in preflight_command
        assert "--print-identity-fingerprint" in preflight_command
        assert order[1:] == [
            "factor_pool_shadow.py",
            "fixed_income_shadow.py",
            "fixed_income_shadow.py",
        ]
        assert all(row["status"] == runner.STATUS_OK for row in results.values())
        for command, kwargs in fake.calls[1:]:
            script = Path(command[1]).name
            if script == "fixed_income_shadow.py":
                assert kwargs["env"][runner.MIGRATION_IDENTITY_ENV] == MIGRATION_IDENTITY
            else:
                assert "env" not in kwargs

    def test_live_v2_preflight_needs_no_identity_and_scrubs_stale_parent_value(self, tmp_path):
        fake = FakeRunner({
            "a1_shadow_preflight.py": (0, _preflight_stdout(migration_required=False)),
        })
        env = {
            runner.CONFIG_VERSION_ENV: runner.CONFIG_VERSION,
            runner.PREFLIGHT_BACKUP_ENV: str(tmp_path / "backup.json"),
            runner.MIGRATION_IDENTITY_ENV: "stale-parent-value",
        }

        results, preflight = runner.run_with_preflight(
            ALL_ON,
            execute=True,
            lock_dir=tmp_path / "locks",
            producer_runner=fake,
            preflight_runner=fake,
            environ=env,
        )

        assert preflight["status"] == runner.PREFLIGHT_OK
        assert preflight["migration_required"] is False
        assert preflight["identity_fingerprint"] is None
        assert all(row["status"] == runner.STATUS_OK for row in results.values())
        for command, kwargs in fake.calls[1:]:
            if Path(command[1]).name == "fixed_income_shadow.py":
                assert runner.MIGRATION_IDENTITY_ENV not in kwargs["env"]

    # ★ 每条都必须带 schema 键,否则一律停在 schema 闸、根本走不到本条想验的判据。
    @pytest.mark.parametrize("stdout", [
        "RAW-CHILD-STDOUT-017730",
        json.dumps({"ready": True, "migration_required": True,
                    "migration_identity_fingerprint": MIGRATION_IDENTITY}),
        json.dumps({"schema": "a1_shadow_preflight_v2", "ready": True,
                    "migration_required": True,
                    "migration_identity_fingerprint": MIGRATION_IDENTITY}),
        json.dumps({"schema": "a1_shadow_preflight_v1", "ready": False,
                    "migration_required": True,
                    "migration_identity_fingerprint": MIGRATION_IDENTITY}),
        json.dumps({"schema": "a1_shadow_preflight_v1", "migration_required": True,
                    "migration_identity_fingerprint": MIGRATION_IDENTITY}),
        json.dumps({"schema": "a1_shadow_preflight_v1", "ready": True,
                    "migration_required": True}),
        json.dumps({
            "schema": "a1_shadow_preflight_v1",
            "ready": True,
            "migration_required": True,
            "migration_identity_fingerprint": MIGRATION_IDENTITY + "/suffix",
        }),
        json.dumps({
            "schema": "a1_shadow_preflight_v1",
            "ready": True,
            "migration_required": True,
            "migration_identity_fingerprint": MIGRATION_IDENTITY.upper(),
        }),
        json.dumps({
            "schema": "a1_shadow_preflight_v1",
            "ready": True,
            "migration_required": False,
            "migration_identity_fingerprint": MIGRATION_IDENTITY,
        }),
        # JSON 数字 0/1 与 bool 相等:`in (True, False)` 会放行,必须按固定 schema 判 bool。
        json.dumps({
            "schema": "a1_shadow_preflight_v1",
            "ready": True,
            "migration_required": 0,
        }),
        json.dumps({
            "schema": "a1_shadow_preflight_v1",
            "ready": True,
            "migration_required": 1,
            "migration_identity_fingerprint": MIGRATION_IDENTITY,
        }),
    ])
    def test_invalid_preflight_summary_fails_closed(self, tmp_path, stdout):
        fake = FakeRunner({"a1_shadow_preflight.py": (0, stdout)})
        env = {
            runner.CONFIG_VERSION_ENV: runner.CONFIG_VERSION,
            runner.PREFLIGHT_BACKUP_ENV: str(tmp_path / "backup.json"),
        }

        results, preflight = runner.run_with_preflight(
            ALL_ON,
            execute=True,
            lock_dir=tmp_path / "locks",
            producer_runner=fake,
            preflight_runner=fake,
            environ=env,
        )

        assert preflight["status"] == runner.PREFLIGHT_FAILED
        assert all(row["status"] == runner.STATUS_PREFLIGHT_FAILED for row in results.values())

    def test_preflight_failure_blocks_all_execute_children_without_locks(self, tmp_path):
        fake = FakeRunner({"a1_shadow_preflight.py": 2})
        env = {
            runner.CONFIG_VERSION_ENV: runner.CONFIG_VERSION,
            runner.PREFLIGHT_BACKUP_ENV: str(tmp_path / "backup.json"),
        }
        results, preflight = runner.run_with_preflight(
            ALL_ON,
            execute=True,
            lock_dir=tmp_path / "locks",
            producer_runner=fake,
            preflight_runner=fake,
            environ=env,
        )

        assert preflight["status"] == runner.PREFLIGHT_FAILED
        assert [Path(call[0][1]).name for call in fake.calls] == [
            "a1_shadow_preflight.py",
        ]
        assert not (tmp_path / "locks").exists()
        assert all(
            row["status"] == runner.STATUS_PREFLIGHT_FAILED
            for row in results.values()
        )

    def test_execute_with_missing_or_stale_config_fails_closed(self, tmp_path):
        fake = FakeRunner()
        for env in ({}, {
            runner.CONFIG_VERSION_ENV: "stale-v0",
            runner.PREFLIGHT_BACKUP_ENV: str(tmp_path / "backup.json"),
        }, {
            runner.CONFIG_VERSION_ENV: runner.CONFIG_VERSION,
            runner.PREFLIGHT_BACKUP_ENV: "relative-backup.json",
        }):
            results, preflight = runner.run_with_preflight(
                ALL_ON,
                execute=True,
                lock_dir=tmp_path / "locks",
                producer_runner=fake,
                preflight_runner=fake,
                environ=env,
            )
            assert preflight["status"] == runner.PREFLIGHT_INVALID_CONFIG
            assert all(
                row["status"] == runner.STATUS_PREFLIGHT_FAILED
                for row in results.values()
            )
        assert fake.calls == []

    def test_dry_run_never_requires_or_runs_preflight(self, tmp_path):
        fake = FakeRunner()
        results, preflight = runner.run_with_preflight(
            ALL_ON,
            execute=False,
            lock_dir=tmp_path / "locks",
            producer_runner=fake,
            preflight_runner=fake,
            environ={},
        )

        assert preflight["status"] == runner.PREFLIGHT_NOT_REQUIRED
        assert len(fake.calls) == 3
        assert all("--execute" not in command for command, _ in fake.calls)
        assert all(row["status"] == runner.STATUS_OK for row in results.values())

    def test_fixed_income_is_two_isolated_commands_never_all(self, tmp_path):
        fake = FakeRunner()
        runner.run_producers(ALL_ON, execute=False, lock_dir=tmp_path, runner=fake)
        fixed = [c for c, _k in fake.calls if Path(c[1]).name == "fixed_income_shadow.py"]
        assert len(fixed) == 2
        producers = {c[c.index("--producer") + 1] for c in fixed}
        assert producers == {"convertible", "bond_mean"}
        for command, _kwargs in fake.calls:
            assert "all" not in command

    def test_commands_use_interpreter_and_existing_scripts(self):
        for name in runner.PRODUCER_NAMES:
            command = runner.build_command(name, execute=False)
            assert command[0] == sys.executable
            assert Path(command[1]).is_file()

    def test_child_output_always_discarded(self, tmp_path):
        fake = FakeRunner()
        runner.run_producers(ALL_ON, execute=False, lock_dir=tmp_path, runner=fake)
        for _command, kwargs in fake.calls:
            assert kwargs["stdout"] is subprocess.DEVNULL
            assert kwargs["stderr"] is subprocess.DEVNULL

    def test_timeouts_are_bounded_and_passed_to_children(self, tmp_path, monkeypatch):
        for name in runner.PRODUCER_NAMES:
            timeout = runner.PRODUCER_TIMEOUT_SECONDS[name]
            assert 0 < timeout <= runner.TIMEOUT_CEILING_SECONDS
        fake = FakeRunner()
        runner.run_producers(ALL_ON, execute=False, lock_dir=tmp_path, runner=fake)
        for command, kwargs in fake.calls:
            assert kwargs["timeout"] in runner.PRODUCER_TIMEOUT_SECONDS.values()

        monkeypatch.setitem(
            runner.PRODUCER_TIMEOUT_SECONDS,
            "factor",
            runner.TIMEOUT_CEILING_SECONDS + 1,
        )
        capped = FakeRunner()
        runner.run_one("factor", execute=False, lock_dir=tmp_path, runner=capped)
        assert capped.calls[0][1]["timeout"] == runner.TIMEOUT_CEILING_SECONDS


class TestIsolation:
    def test_one_failure_does_not_stop_other_producers(self, tmp_path):
        fake = FakeRunner({"factor_pool_shadow.py": 2})
        results = runner.run_producers(
            ALL_ON, execute=False, lock_dir=tmp_path, runner=fake,
        )
        assert len(fake.calls) == 3
        assert results["factor"] == {
            "status": "failed",
            "exit_code": 2,
            "duration_ms": results["factor"]["duration_ms"],
        }
        for name in ("convertible", "bond_mean"):
            assert results[name]["status"] == "ok"
            assert results[name]["exit_code"] == 0
        assert runner.overall_health(results) == "degraded"

    def test_timeout_is_contained_and_others_still_run(self, tmp_path):
        fake = FakeRunner({"convertible": subprocess.TimeoutExpired("convertible", 600)})
        results = runner.run_producers(
            ALL_ON, execute=False, lock_dir=tmp_path, runner=fake,
        )
        assert len(fake.calls) == 3
        assert results["convertible"]["status"] == "timeout"
        assert results["convertible"]["exit_code"] is None
        for name in ("factor", "bond_mean"):
            assert results[name]["status"] == "ok"

    def test_spawn_error_is_contained(self, tmp_path):
        fake = FakeRunner({"bond_mean": OSError("no such interpreter")})
        results = runner.run_producers(
            ALL_ON, execute=False, lock_dir=tmp_path, runner=fake,
        )
        assert results["bond_mean"]["status"] == "spawn_error"
        assert results["convertible"]["status"] == "ok"

    def test_invalid_switch_is_not_scheduled_but_counts_in_health(self, tmp_path):
        fake = FakeRunner()
        switches = runner.resolve_switches({
            "FC_A1_SHADOW_FACTOR": "true",
            "FC_A1_SHADOW_BOND_MEAN": "1",
        })
        results = runner.run_producers(
            switches, execute=False, lock_dir=tmp_path, runner=fake,
        )
        called_scripts = [Path(c[1]).name for c, _k in fake.calls]
        assert called_scripts == ["fixed_income_shadow.py"]
        assert results["factor"]["status"] == "invalid_switch"
        assert results["bond_mean"]["status"] == "ok"
        assert runner.overall_health(results) == "degraded"

    def test_disabled_producers_never_spawn(self, tmp_path):
        fake = FakeRunner()
        results = runner.run_producers(
            runner.resolve_switches({}), execute=True, lock_dir=tmp_path, runner=fake,
        )
        assert fake.calls == []
        assert all(row["status"] == "disabled" for row in results.values())
        assert runner.overall_health(results) == "idle"


class TestLocks:
    def test_dry_run_creates_no_lock_and_no_dir(self, tmp_path):
        lock_dir = tmp_path / "locks"
        fake = FakeRunner()
        runner.run_producers(ALL_ON, execute=False, lock_dir=lock_dir, runner=fake)
        assert len(fake.calls) == 3
        assert not lock_dir.exists()

    def test_execute_holds_one_independent_lock_per_producer(self, tmp_path):
        fake = FakeRunner()
        runner.run_producers(ALL_ON, execute=True, lock_dir=tmp_path, runner=fake)
        lock_files = sorted(path.name for path in tmp_path.glob("*.lock"))
        assert lock_files == [
            f"a1_shadow_{name}.lock" for name in sorted(runner.PRODUCER_NAMES)
        ]

    def test_busy_lock_skips_only_that_producer_without_blocking(self, tmp_path):
        held = open(tmp_path / "a1_shadow_factor.lock", "w", encoding="utf-8")
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fake = FakeRunner()
            results = runner.run_producers(
                ALL_ON, execute=True, lock_dir=tmp_path, runner=fake,
            )
        finally:
            held.close()
        assert results["factor"]["status"] == "lock_busy"
        called_scripts = [Path(c[1]).name for c, _k in fake.calls]
        assert "factor_pool_shadow.py" not in called_scripts
        assert len(fake.calls) == 2
        for name in ("convertible", "bond_mean"):
            assert results[name]["status"] == "ok"

    def test_lock_released_after_run(self, tmp_path):
        runner.run_producers(ALL_ON, execute=True, lock_dir=tmp_path, runner=FakeRunner())
        with open(tmp_path / "a1_shadow_convertible.lock", "w", encoding="utf-8") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(probe, fcntl.LOCK_UN)

    def test_release_oserror_is_lock_error_and_others_continue(self, tmp_path, monkeypatch):

        real_release = runner._release_lock
        seen = {"count": 0}

        def flaky_release(handle):
            seen["count"] += 1
            if seen["count"] == 1:
                handle.close()
                raise OSError("flock: no locks available")
            return real_release(handle)

        monkeypatch.setattr(runner, "_release_lock", flaky_release)
        fake = FakeRunner()
        results = runner.run_producers(
            ALL_ON, execute=True, lock_dir=tmp_path, runner=fake,
        )
        assert len(fake.calls) == 3
        assert results["factor"]["status"] == "lock_error"
        assert results["factor"]["exit_code"] == 0
        for name in ("convertible", "bond_mean"):
            assert results[name]["status"] == "ok"
        assert runner.overall_health(results) == "degraded"

    def test_every_release_failing_still_runs_all_and_health_failed(
        self, tmp_path, monkeypatch,
    ):
        def always_raise(handle):
            handle.close()
            raise OSError("flock: I/O error")

        monkeypatch.setattr(runner, "_release_lock", always_raise)
        fake = FakeRunner()
        results = runner.run_producers(
            ALL_ON, execute=True, lock_dir=tmp_path, runner=fake,
        )
        assert len(fake.calls) == 3
        assert all(row["status"] == "lock_error" for row in results.values())
        assert runner.overall_health(results) == "failed"
        summary = runner.build_summary(results, execute=True)
        assert set(summary) == {"schema", "mode", "preflight", "producers", "health"}
        assert set(summary["preflight"]) == {"status", "exit_code", "duration_ms"}
        for row in summary["producers"].values():
            assert set(row) == {"status", "exit_code", "duration_ms"}
        assert summary["health"] == "failed"

    def test_keyboard_interrupt_from_release_is_not_swallowed(self, tmp_path, monkeypatch):
        def interrupt(handle):
            handle.close()
            raise KeyboardInterrupt

        monkeypatch.setattr(runner, "_release_lock", interrupt)
        with pytest.raises(KeyboardInterrupt):
            runner.run_producers(
                ALL_ON, execute=True, lock_dir=tmp_path, runner=FakeRunner(),
            )

    def test_acquire_non_busy_oserror_closes_handle_and_is_contained(
        self, tmp_path, monkeypatch,
    ):
        seen = {}

        def broken_flock(handle, flags):
            seen["handle"] = handle
            raise OSError("flock: no locks available")

        monkeypatch.setattr(runner.fcntl, "flock", broken_flock)
        with pytest.raises(OSError):
            runner._acquire_lock(tmp_path, "factor")
        assert seen["handle"].closed
        fake = FakeRunner()
        results = runner.run_producers(
            ALL_ON, execute=True, lock_dir=tmp_path, runner=fake,
        )
        assert fake.calls == []
        assert all(row["status"] == "spawn_error" for row in results.values())
        assert runner.overall_health(results) == "failed"

    def test_acquire_keyboard_interrupt_closes_handle_and_propagates(
        self, tmp_path, monkeypatch,
    ):
        seen = {}

        def interrupt_flock(handle, flags):
            seen["handle"] = handle
            raise KeyboardInterrupt

        monkeypatch.setattr(runner.fcntl, "flock", interrupt_flock)
        with pytest.raises(KeyboardInterrupt):
            runner.run_producers(
                ALL_ON, execute=True, lock_dir=tmp_path, runner=FakeRunner(),
            )
        assert seen["handle"].closed


class TestSummary:
    def test_summary_is_exact_allowlist(self, tmp_path):
        fake = FakeRunner({"factor_pool_shadow.py": 2})
        results = runner.run_producers(
            ALL_ON, execute=False, lock_dir=tmp_path, runner=fake,
        )
        summary = runner.build_summary(results, execute=False)
        assert set(summary) == {"schema", "mode", "preflight", "producers", "health"}
        assert summary["schema"] == runner.SCHEMA_VERSION
        assert summary["mode"] == "dry_run"
        assert summary["preflight"]["status"] == runner.PREFLIGHT_NOT_REQUIRED
        assert set(summary["producers"]) == set(runner.PRODUCER_NAMES)
        for row in summary["producers"].values():
            assert set(row) == {"status", "exit_code", "duration_ms"}
        assert summary["health"] == "degraded"

    def test_summary_leaks_no_fund_codes_or_child_output(self, tmp_path):
        fake = FakeRunner()
        results = runner.run_producers(
            ALL_ON, execute=True, lock_dir=tmp_path, runner=fake,
        )
        dump = json.dumps(runner.build_summary(results, execute=True), ensure_ascii=False)
        for code in FUND_CODES:
            assert code not in dump
        assert "RAW-CHILD-STDOUT" not in dump
        assert "--producer" not in dump

    def test_health_grading(self):
        ok = {"status": "ok", "exit_code": 0, "duration_ms": 1.0}
        bad = {"status": "failed", "exit_code": 2, "duration_ms": 1.0}
        off = {"status": "disabled", "exit_code": None, "duration_ms": 0.0}
        assert runner.overall_health({"a": off, "b": off}) == "idle"
        assert runner.overall_health({"a": ok, "b": off}) == "ok"
        assert runner.overall_health({"a": ok, "b": bad}) == "degraded"
        assert runner.overall_health({"a": bad, "b": off}) == "failed"


class TestMain:
    def test_default_environment_is_a_safe_noop(self, tmp_path, monkeypatch, capsys):
        for _name, env_name, _script, _extra in runner.PRODUCERS:
            monkeypatch.delenv(env_name, raising=False)
        exit_code = runner.main(["--summary-json", "--lock-dir", str(tmp_path / "locks")])
        summary = json.loads(capsys.readouterr().out)
        assert exit_code == 0
        assert summary["health"] == "idle"
        assert summary["mode"] == "dry_run"
        assert not (tmp_path / "locks").exists()

    def test_invalid_switch_fails_closed_with_nonzero_exit(self, tmp_path, monkeypatch, capsys):
        for _name, env_name, _script, _extra in runner.PRODUCERS:
            monkeypatch.delenv(env_name, raising=False)
        monkeypatch.setenv("FC_A1_SHADOW_BOND_MEAN", "yes")
        exit_code = runner.main(["--summary-json", "--lock-dir", str(tmp_path / "locks")])
        summary = json.loads(capsys.readouterr().out)
        assert exit_code == 1
        assert summary["producers"]["bond_mean"]["status"] == "invalid_switch"
        assert summary["health"] == "failed"

    def test_main_with_enabled_producers_uses_dry_run_children(
        self, tmp_path, monkeypatch, capsys,
    ):
        for _name, env_name, _script, _extra in runner.PRODUCERS:
            monkeypatch.delenv(env_name, raising=False)
        monkeypatch.setenv("FC_A1_SHADOW_CONVERTIBLE", "1")
        monkeypatch.setenv("FC_A1_SHADOW_BOND_MEAN", "1")
        fake = FakeRunner()
        monkeypatch.setattr(runner.subprocess, "run", fake)
        exit_code = runner.main(["--summary-json", "--lock-dir", str(tmp_path / "locks")])
        summary = json.loads(capsys.readouterr().out)
        assert exit_code == 0
        assert summary["health"] == "ok"
        assert [Path(c[1]).name for c, _k in fake.calls] == [
            "fixed_income_shadow.py", "fixed_income_shadow.py",
        ]
        for command, _kwargs in fake.calls:
            assert "--execute" not in command


class TestSkippedProducer:


    SKIPPED = {"status": "skipped", "exit_code": 4, "duration_ms": 1.0}
    OK = {"status": "ok", "exit_code": 0, "duration_ms": 1.0}
    BAD = {"status": "failed", "exit_code": 3, "duration_ms": 1.0}
    OFF = {"status": "disabled", "exit_code": None, "duration_ms": 0.0}

    @staticmethod
    def _only(monkeypatch, *env_names):
        for _name, env_name, _script, _extra in runner.PRODUCERS:
            monkeypatch.delenv(env_name, raising=False)
        for env_name in env_names:
            monkeypatch.setenv(env_name, "1")

    @pytest.fixture
    def registered(self, monkeypatch):
        """临时给 convertible 登记「退出 4 = 正常跳过」。"""
        monkeypatch.setitem(runner.PRODUCER_SKIP_EXIT_CODES, "convertible", 4)

    def test_skip_registry_is_empty_since_the_gsz_producer_was_removed(self):
        assert runner.PRODUCER_SKIP_EXIT_CODES == {}
        assert runner.STATUS_SKIPPED == "skipped"
        assert not (RUNNER_PATH.parent / "gsz_source_shadow.py").exists()

    @pytest.mark.parametrize("execute", [False, True])
    def test_registered_skip_exit_code_is_skipped(self, tmp_path, execute, registered):
        fake = FakeRunner({"convertible": 4})
        results = runner.run_producers(
            ALL_ON, execute=execute, lock_dir=tmp_path / "locks", runner=fake,
        )
        assert len(fake.calls) == 3
        assert results["convertible"]["status"] == runner.STATUS_SKIPPED
        assert results["convertible"]["exit_code"] == 4
        for name in ("factor", "bond_mean"):
            assert results[name]["status"] == runner.STATUS_OK
        assert runner.overall_health(results) == "ok"

    @pytest.mark.parametrize(("key", "name"), [
        ("factor_pool_shadow.py", "factor"),
        ("convertible", "convertible"),
        ("bond_mean", "bond_mean"),
    ])
    def test_unregistered_producer_returning_4_stays_failed(self, tmp_path, key, name):
        fake = FakeRunner({key: 4})
        results = runner.run_producers(
            ALL_ON, execute=False, lock_dir=tmp_path, runner=fake,
        )
        assert results[name]["status"] == runner.STATUS_FAILED
        assert results[name]["exit_code"] == 4
        assert runner.overall_health(results) == "degraded"

    def test_health_grading_with_skipped(self):
        health = runner.overall_health
        assert health({"convertible": self.SKIPPED, "factor": self.OFF}) == "idle"
        assert health({"convertible": self.SKIPPED, "factor": self.SKIPPED}) == "idle"
        assert health({"convertible": self.SKIPPED, "factor": self.OK}) == "ok"
        # skipped 不算 bad 但计入分母:degraded/failed 判式不变
        assert health({"convertible": self.SKIPPED, "factor": self.BAD}) == "degraded"
        assert health({"convertible": self.BAD, "factor": self.OFF}) == "failed"

    def test_main_only_one_enabled_and_skipped_is_idle_exit_0(
        self, tmp_path, monkeypatch, capsys, registered,
    ):
        self._only(monkeypatch, "FC_A1_SHADOW_CONVERTIBLE")
        fake = FakeRunner({"convertible": 4})
        monkeypatch.setattr(runner.subprocess, "run", fake)
        exit_code = runner.main(["--summary-json", "--lock-dir", str(tmp_path / "locks")])
        summary = json.loads(capsys.readouterr().out)
        assert exit_code == 0
        assert summary["health"] == "idle"
        assert summary["producers"]["convertible"]["status"] == "skipped"
        assert summary["producers"]["convertible"]["exit_code"] == 4
        assert [Path(c[1]).name for c, _k in fake.calls] == ["fixed_income_shadow.py"]

    def test_main_factor_ok_and_one_skipped_is_ok_exit_0(self, tmp_path, monkeypatch, capsys, registered):
        self._only(monkeypatch, "FC_A1_SHADOW_FACTOR", "FC_A1_SHADOW_CONVERTIBLE")
        monkeypatch.setattr(runner.subprocess, "run", FakeRunner({"convertible": 4}))
        exit_code = runner.main(["--summary-json", "--lock-dir", str(tmp_path / "locks")])
        summary = json.loads(capsys.readouterr().out)
        assert exit_code == 0
        assert summary["health"] == "ok"
        assert summary["producers"]["factor"]["status"] == "ok"
        assert summary["producers"]["convertible"]["status"] == "skipped"

    def test_main_other_exit_code_still_fails(self, tmp_path, monkeypatch, capsys, registered):
        self._only(monkeypatch, "FC_A1_SHADOW_CONVERTIBLE")
        monkeypatch.setattr(runner.subprocess, "run", FakeRunner({"convertible": 3}))
        exit_code = runner.main(["--summary-json", "--lock-dir", str(tmp_path / "locks")])
        summary = json.loads(capsys.readouterr().out)
        assert exit_code == 1
        assert summary["health"] == "failed"
        assert summary["producers"]["convertible"]["status"] == "failed"


class TestRunnerBoundaries:
    def test_runner_imports_no_runtime_and_reads_no_ledger(self):
        source = RUNNER_PATH.read_text(encoding="utf-8")
        assert not re.search(r"^\s*(?:from|import)\s+(?:core|web)\b", source, re.M)
        assert not re.search(r"^\s*(?:from|import)\s+requests\b", source, re.M)
        for ledger in (
            "factor_pool_shadow.json",
            "valuation_replay_ledger",
            "quant_engine_cache",
        ):
            assert ledger not in source
        for _name, _env, _script, extra in runner.PRODUCERS:
            assert "all" not in extra

    def test_module_namespace_has_no_runtime_handles(self):
        assert not hasattr(runner, "evidence_ledger")
        assert not hasattr(runner, "requests")


class TestVersionedDeploymentTemplates:
    def test_env_and_cron_templates_are_version_locked_and_default_off(self):
        root = RUNNER_PATH.parents[1]
        env_template = (root / "scripts" / "a1-shadow.env.v1.example").read_text(
            encoding="utf-8",
        )
        cron_template = (root / "scripts" / "a1-shadow.cron.v1").read_text(
            encoding="utf-8",
        )

        assert f"{runner.CONFIG_VERSION_ENV}={runner.CONFIG_VERSION}" in env_template
        for _name, env_name, _script, _extra in runner.PRODUCERS:
            assert f"{env_name}=0" in env_template
        assert runner.PREFLIGHT_BACKUP_ENV in env_template
        assert "--write-attestation" in env_template
        assert "--migrate" in env_template
        assert "a1-shadow-v1.env" in cron_template
        assert "CRON_TZ=Asia/Shanghai" in cron_template
        assert "a1_shadow_runner.py --execute --summary-json" in cron_template
        assert "50 14 * * 1-5" not in cron_template, "v1.16.0:14:50 的 GSZ 采样已停"
        close_jobs = [line for line in cron_template.splitlines() if line.startswith("20 15 ")]
        assert len(close_jobs) == 1
        assert "FC_A1_SHADOW_FACTOR=0 " in close_jobs[0]
        assert "FC_A1_SHADOW_CONVERTIBLE=0" not in close_jobs[0]
        assert "--execute --summary-json" in close_jobs[0]
        assert "FC_A1_SHADOW_GSZ" not in cron_template and "FC_A1_SHADOW_GSZ" not in env_template
        assert "40 23 * * * root" in cron_template
        assert "50 23 * * *" not in cron_template, "11-28:23:50 挪到 23:40,错开记账台每晚任务"
        assert sum("FC_A1_SHADOW_FACTOR=0 " in line for line in cron_template.splitlines()) == 2
        assert "/etc/cron.d/fund-cockpit-factorpool" in cron_template
        assert "--producer all" not in cron_template

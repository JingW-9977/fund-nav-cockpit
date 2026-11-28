
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.platform_requirements import IS_LINUX, NEEDS_FLOCK, NEEDS_GNU_MV, install_uncalled_flock

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = (ROOT / "scripts/deploy.sh").read_text(encoding="utf-8")
UNIT = (ROOT / "scripts/fund-cockpit.service").read_text(encoding="utf-8")
DROPIN = (ROOT / "scripts/systemd/override.conf").read_text(encoding="utf-8")
NGINX = (ROOT / "scripts/nginx/fund-cockpit.conf").read_text(encoding="utf-8")
SNAPSHOT = (ROOT / "scripts/backend_snapshot.sh").read_text(encoding="utf-8")


def _directives(text):
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith("#")]


def test_every_rsync_to_prod_normalises_owner_and_write_bits():
    rsync_calls = [
        line for line in DEPLOY.splitlines()
        if re.search(r"(^|[\s!&|])rsync -a", line) and not line.lstrip().startswith(("#", "echo"))
    ]
    assert len(rsync_calls) == 5  # dist staging / 依赖预检 / 快照脚本 / 后端三目录 / 根级运行时文件
    for call in rsync_calls:
        assert '"${RSYNC_PERMS[@]}"' in call, call
    assert "RSYNC_PERMS=(--no-owner --no-group --chmod=Dgo-w,Fgo-w)" in DEPLOY


def test_backend_deploy_normalises_existing_permissions_and_backs_up_code_first():
    assert "chown -R root:root core web scripts frontend" in DEPLOY
    assert "chmod -R go-w core web scripts frontend" in DEPLOY
    assert "chown -R root:root dist.staging && chmod -R go-w dist.staging" in DEPLOY
    # .venv 同为 root 执行的代码;-h 只改符号链接本身,不跟随到系统解释器
    assert "chown -hR root:root .venv" in DEPLOY
    assert "chmod -R go-w .venv" in DEPLOY
    # 依赖预检(⑥p)→ 后端备份(⑥0)→ 后端 rsync(⑥a),顺序不可颠倒
    assert DEPLOY.index('say "step ⑥p') < DEPLOY.index('say "step ⑥0') < DEPLOY.index('say "step ⑥a')


def test_backend_snapshot_runs_before_code_push_and_rollback_uses_it():
    snapshot = DEPLOY.split('say "step ⑥0', 1)[1].split('say "step ⑥a', 1)[0]
    assert '"$REPO_ROOT/scripts/backend_snapshot.sh" "$FC_DEPLOY_HOST:$BACKEND_BACKUP_BASE.snapshot.sh"' in snapshot
    assert "sh '$BACKEND_BACKUP_BASE.snapshot.sh' save '$BACKEND_BACKUP_BASE'" in snapshot
    hint = DEPLOY.split("backend_rollback_hint() {", 1)[1].split("\n}", 1)[0]
    assert "sh '$base.snapshot.sh' restore '$base' '$FC_DEPLOY_DIR' '$FC_SERVICE'" in hint


def test_snapshot_covers_every_system_file_deploy_overwrites():
    """⑥c 覆盖的 /etc 文件都要进快照,否则回滚后旧代码配新 cron / unit(如 cron_run.sh 不存在)。"""
    install = DEPLOY.split('say "step ⑥c', 1)[1].split('say "step ⑥ 纯前端', 1)[0]
    targets = set(re.findall(r"(/etc/(?:cron\.d|logrotate\.d)/[\w.-]+)", install))
    targets |= {"/etc/systemd/system/fund-cockpit.service", "/etc/systemd/system/fund-cockpit.service.d/version.conf"}
    assert "cp scripts/fund-cockpit.service /etc/systemd/system/" in install
    assert "dropin_dir=/etc/systemd/system/$FC_SERVICE.service.d" in install
    assert len(targets) == 8
    for target in targets:
        assert f'"$root{target}"' in SNAPSHOT, target
    assert '"$root/etc/systemd/system/$service.service.d/override.conf"' in SNAPSHOT


def _console_pip_installs(script):
    """非注释行里任何经控制台脚本的 pip install(`bin/pip3.14`、裸 `pip`、选项在前、`$(...)` 等);
    先剔除放行的 `uv pip` 与 `-m pip`,再找前面不是标识符字符的 `pip[3[.N]] [-opt ...] install`。"""
    hits = []
    for line in script.splitlines():
        if line.lstrip().startswith("#"):
            continue
        command = re.sub(r"\buv\s+pip\b|-m\s+pip\b", "", line)
        if re.search(r"(?<![\w.-])pip(?:3(?:\.\d+)?)?(?:\s+-\S+)*\s+install", command):
            hits.append(line.strip())
    return hits


def test_backend_deploy_installs_locked_dependencies_only():
    assert "--require-hashes -r requirements.lock" in DEPLOY

    assert ("else\n  .venv/bin/python -m pip install --require-hashes -r requirements.lock -q\nfi\n") in DEPLOY
    assert _console_pip_installs(DEPLOY) == []
    assert '"$REPO_ROOT/requirements.lock"' in DEPLOY
    assert "pip install -r requirements.txt -q\nelse" not in DEPLOY
    assert "uv pip install --python .venv/bin/python -r requirements.txt" not in DEPLOY


def test_limit_max_requests_removed_everywhere():
    for text in (UNIT, DROPIN):
        assert "--limit-max-requests" not in "\n".join(_directives(text))


def test_unit_keeps_root_but_sandboxes_writes_to_data():
    directives = _directives(UNIT)
    assert "User=root" in directives
    assert "ProtectSystem=strict" in directives
    assert "ReadWritePaths=/opt/fund-cockpit/data" in directives
    assert "UMask=0077" in directives


def test_dropin_matches_nginx_topology_and_is_installed_by_deploy():
    directives = _directives(DROPIN)
    assert directives[0] == "[Service]"
    assert "ExecStart=" in directives  # 先清空基础 unit 的 ExecStart
    start = [d for d in directives if d.startswith("ExecStart=/")]
    assert len(start) == 1
    assert "--host 127.0.0.1 --port 8766 --proxy-headers --forwarded-allow-ips 127.0.0.1" in start[0]
    assert "--ssl" not in start[0]
    assert "scripts/systemd/override.conf" in DEPLOY
    # 旧 drop-in 备份在 ⑥0 落到 /root,.service.d 里不再堆 .bak 文件
    assert ".bak-$TS" not in DEPLOY


def test_nginx_template_rate_limits_login_and_hides_readyz():
    assert "limit_req_zone $binary_remote_addr zone=fc_login" in NGINX
    assert "location ~ ^/(api/login|login|api/auth/change-password)$" in NGINX
    readyz = NGINX.split("location = /readyz", 1)[1].split("}", 1)[0]
    assert "allow 127.0.0.1;" in readyz and "deny all;" in readyz
    assert "location /internal/" in NGINX and "return 404;" in NGINX
    assert "client_max_body_size 1m;" in NGINX
    assets = NGINX.split("location /assets/", 1)[1].split("}", 1)[0]
    assert "zone=fc_api" not in assets and "zone=fc_static" in assets   # 首屏分包不撞 API 限流


# ── deploy.sh --backend 动态演练:ssh / rsync / npm 全部替身,只验证本地控制流 ─────────────

POSIX_BASH = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None,
    reason="需要 bash 与 git",
)

FAKE_SSH = """#!/usr/bin/env bash
cmd="${@: -1}"
printf '%s\\n----\\n' "$cmd" >> "$FAKE_LOG"
case "$cmd" in
  *lock_diff.py*) echo "  ~ pandas 2.2.3 → 3.0.6"; exit "${FAKE_PRECHECK_RC:-0}" ;;
  *"--require-hashes -r requirements.lock"*) exit "${FAKE_INSTALL_RC:-0}" ;;
  *"mv dist.staging dist"*) exit "${FAKE_SWITCH_RC:-0}" ;;
  *"deadline="*) exit "${FAKE_HEALTH_RC:-0}" ;;
esac
exit 0
"""

FAKE_RSYNC = """#!/usr/bin/env bash
case "$*" in
  *lock_diff.py*) exit "${FAKE_RSYNC_PRECHECK_RC:-0}" ;;
esac
exit 0
"""


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


def _deploy_sandbox(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    for name in ("deploy.sh", "release_tag_guard.py", "lock_diff.py", "backend_snapshot.sh"):
        shutil.copy2(ROOT / "scripts" / name, repo / "scripts" / name)
    (repo / "requirements.lock").write_text("fastapi==0.136.3 \\\n    --hash=sha256:x\n", encoding="utf-8")
    (repo / ".gitignore").write_text("frontend/dist/\n.venv/\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "tag", "-a", "v9.9.9", "-m", "v9.9.9")
    (repo / "frontend").mkdir()
    (repo / ".venv/bin").mkdir(parents=True)
    os.symlink(sys.executable, repo / ".venv/bin/python")

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    stubs = {
        "ssh": FAKE_SSH,
        "rsync": FAKE_RSYNC,
        "npm": "#!/usr/bin/env bash\nmkdir -p dist && echo ok > dist/index.html\n",
    }
    for name, body in stubs.items():
        path = fake_bin / name
        path.write_text(body, encoding="utf-8")
        path.chmod(0o755)
    env = os.environ.copy()
    env.pop("FC_ALLOW_DEP_CHANGES", None)
    env.update({
        "PATH": f"{fake_bin}:{env['PATH']}",
        "FAKE_LOG": str(tmp_path / "ssh.log"),
        "FC_DEPLOY_HOST": "root@deploy.invalid",
    })
    return repo, env


def _run_deploy(repo, env, **overrides):
    return subprocess.run(
        ["bash", "scripts/deploy.sh", "--backend", "--skip-verify"],
        cwd=repo, env={**env, **overrides}, text=True, capture_output=True, check=False,
    )


def _ssh_log(tmp_path):
    return (tmp_path / "ssh.log").read_text(encoding="utf-8")


def _orphan_pyc_cleanup_source():
    block = DEPLOY.split("# ORPHAN_PYC_CLEANUP_BEGIN\n", 1)[1].split(
        "# ORPHAN_PYC_CLEANUP_END", 1,
    )[0]
    return block.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]


def _run_orphan_pyc_cleanup(root, *, cwd=None):
    return subprocess.run(
        [sys.executable, "-", str(root)],
        input=_orphan_pyc_cleanup_source(),
        cwd=cwd or root,
        text=True,
        capture_output=True,
        check=False,
    )


def _make_deploy_code_roots(root):
    for name in ("core", "web", "scripts"):
        (root / name).mkdir(parents=True)


def test_orphan_pyc_cleanup_keeps_live_and_special_paths(tmp_path):
    root = tmp_path / "app"
    _make_deploy_code_roots(root)
    cache = root / "core/__pycache__"
    cache.mkdir()
    (root / "core/live.py").write_text("VALUE = 1\n", encoding="utf-8")
    live = cache / "live.cpython-314.pyc"
    orphan = cache / "gone.cpython-314.pyc"
    optimized = cache / "gone.cpython-314.opt-2.pyc"
    unknown = cache / "gone.pypy-314.pyc"
    special = cache / "special.cpython-314.pyc"
    for path in (live, orphan, optimized, unknown, special):
        path.write_bytes(b"pyc")
    (root / "core/special.py").mkdir()
    directory_named_pyc = cache / "directory.cpython-314.pyc"
    directory_named_pyc.mkdir()

    outside = tmp_path / "outside"
    outside_cache = outside / "__pycache__"
    outside_cache.mkdir(parents=True)
    outside_pyc = outside_cache / "external.cpython-314.pyc"
    outside_pyc.write_bytes(b"outside")
    (root / "core/external-link").symlink_to(outside, target_is_directory=True)
    linked_pyc = cache / "linked.cpython-314.pyc"
    linked_pyc.symlink_to(outside_pyc)

    result = _run_orphan_pyc_cleanup(root)
    assert result.returncode == 0, result.stderr
    assert live.exists()
    assert not orphan.exists()
    assert not optimized.exists()
    assert unknown.exists()
    assert special.exists()
    assert directory_named_pyc.is_dir()
    assert linked_pyc.is_symlink()
    assert outside_pyc.read_bytes() == b"outside"
    assert "已清理孤儿 pyc:2 个" in result.stdout


def test_orphan_pyc_cleanup_rejects_unsafe_roots_before_deleting(tmp_path):
    root = tmp_path / "app"
    _make_deploy_code_roots(root)
    cache = root / "core/__pycache__"
    cache.mkdir()
    orphan = cache / "gone.cpython-314.pyc"
    orphan.write_bytes(b"pyc")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "scripts").rmdir()
    (root / "scripts").symlink_to(outside, target_is_directory=True)

    result = _run_orphan_pyc_cleanup(root)
    assert result.returncode == 2
    assert orphan.exists()  # 三个扫描根全部预检通过前不做部分清理
    assert "代码目录" in result.stderr

    relative = _run_orphan_pyc_cleanup(Path("app"), cwd=tmp_path)
    assert relative.returncode == 2
    assert "部署根须为非符号链接绝对目录" in relative.stderr


@POSIX_BASH
def test_dependency_drift_aborts_before_touching_backend(tmp_path):
    repo, env = _deploy_sandbox(tmp_path)
    result = _run_deploy(repo, env, FAKE_PRECHECK_RC="3")
    assert result.returncode == 1
    assert "pandas 2.2.3 → 3.0.6" in result.stdout
    assert "FC_ALLOW_DEP_CHANGES=1" in result.stderr
    log = _ssh_log(tmp_path)
    assert "fc-backend-backup-" not in log            # ⑥0 未执行
    assert "--require-hashes" not in log              # ⑥c 未执行
    assert "后端回滚" not in result.stderr


@POSIX_BASH
def test_precheck_error_aborts_even_with_override(tmp_path):
    repo, env = _deploy_sandbox(tmp_path)
    result = _run_deploy(repo, env, FAKE_PRECHECK_RC="2", FC_ALLOW_DEP_CHANGES="1")
    assert result.returncode == 1
    assert "远端依赖预检比对失败(rc=2)" in result.stderr
    assert "fc-backend-backup-" not in _ssh_log(tmp_path)


@POSIX_BASH
def test_precheck_transfer_failure_with_rc3_is_not_mistaken_for_drift(tmp_path):
    """rsync 的退出码 3 与 lock_diff 的「有差异」同值:传输失败时 FC_ALLOW_DEP_CHANGES 也不能放行。"""
    repo, env = _deploy_sandbox(tmp_path)
    result = _run_deploy(repo, env, FAKE_RSYNC_PRECHECK_RC="3", FC_ALLOW_DEP_CHANGES="1")
    assert result.returncode == 1
    assert "远端依赖预检传输失败(rc=3)" in result.stderr
    assert "已确认上述依赖差异" not in result.stdout
    log = _ssh_log(tmp_path)
    assert "lock_diff.py" not in log
    assert "fc-backend-backup-" not in log


@POSIX_BASH
def test_confirmed_drift_proceeds_and_install_failure_prints_backend_rollback(tmp_path):
    repo, env = _deploy_sandbox(tmp_path)
    result = _run_deploy(repo, env, FAKE_PRECHECK_RC="3", FC_ALLOW_DEP_CHANGES="1", FAKE_INSTALL_RC="1")
    assert result.returncode == 1
    assert "已确认上述依赖差异" in result.stdout
    log = _ssh_log(tmp_path)
    assert ".snapshot.sh' save '/root/fc-backend-backup-" in log   # ⑥0 已快照
    assert "mv dist.staging dist" not in log          # 后端失败,⑦ 未切 dist
    assert "线上后端可能处于新旧混合态" in result.stderr
    assert result.stderr.count("后端回滚") == 1
    assert ".snapshot.sh' restore '/root/fc-backend-backup-" in result.stderr


@POSIX_BASH
def test_successful_backend_deploy_prints_no_rollback(tmp_path):
    repo, env = _deploy_sandbox(tmp_path)
    result = _run_deploy(repo, env)
    assert result.returncode == 0, result.stderr
    assert "deploy done" in result.stdout
    assert "后端回滚" not in result.stderr
    # 实际发往远端的 ⑥c 脚本:无 uv 回退用解释器模块入口，不再调用控制台脚本 pip。
    log = _ssh_log(tmp_path)
    assert ".venv/bin/python -m pip install --require-hashes -r requirements.lock -q" in log
    assert _console_pip_installs(log) == []


def test_console_pip_guard_catches_variants():
    for line in (".venv/bin/pip install -r x", ".venv/bin/pip3 install -r x", "pip install -r x",
                 "cd app && pip install -q x", "  /usr/bin/pip3 install x", ".venv/bin/pip3.14 install x",
                 ".venv/bin/pip -q install x", "out=$(pip install x)", "`pip install x`",
                 'ssh h "pip install x"', "ssh h 'pip3 install x'"):
        assert _console_pip_installs(line) == [line.strip()], line
    for line in ("uv pip install --python .venv/bin/python -r x", ".venv/bin/python -m pip install -r x",
                 ".venv/bin/python -m pip -q install -r x", "# .venv/bin/pip install 只出现在注释里",
                 ".venv/bin/python -m pip freeze --all", "echo '或 .venv 缺 pip'", "mypip install x"):
        assert _console_pip_installs(line) == [], line


@POSIX_BASH
def test_rollback_trap_is_cleared_once_backend_is_up(tmp_path):
    """⑥c 成功后才失败(⑦ dist 切换)不是后端故障,不打印「后端推送 / 装依赖 / restart 失败」。"""
    repo, env = _deploy_sandbox(tmp_path)
    result = _run_deploy(repo, env, FAKE_SWITCH_RC="1")
    assert result.returncode == 1
    assert "dist 原子切换失败" in result.stderr
    assert "后端推送 / 装依赖 / restart 失败" not in result.stderr
    assert "后端回滚" not in result.stderr


@POSIX_BASH
def test_health_failure_prints_backend_rollback_once(tmp_path):
    repo, env = _deploy_sandbox(tmp_path)
    result = _run_deploy(repo, env, FAKE_HEALTH_RC="1")
    assert result.returncode == 1
    assert "健康校验失败" in result.stdout
    assert "后端推送 / 装依赖 / restart 失败" not in result.stderr
    assert result.stderr.count("后端回滚") == 1
    assert "# 2. 后端回滚" in result.stderr


# ── scripts/backend_snapshot.sh:save / restore 在沙箱根目录里演练 ─────────────────────

FAKE_VENV_PYTHON = """#!/bin/sh
if [ "$1 $2 $3" = "-m pip freeze" ]; then echo "fastapi==0.136.3"; echo "pip==24.0"; exit 0; fi
if [ "$1 $2 $3" = "-m pip install" ]; then echo "$*" >> "$FAKE_PIP_LOG"; exit "${FAKE_PIP_RC:-0}"; fi
exit 9
"""


def _snapshot_sandbox(tmp_path):
    root = tmp_path        # 测试区:部署目录、备份目录、假 systemctl、etc 都得在它里面,还原脚本才肯按测试模式跑
    app = tmp_path / "app"
    for rel, text in {
        "core/a.py": "OLD_CORE\n",
        "web/b.py": "OLD_WEB\n",
        "scripts/c.sh": "old script\n",
        "requirements.lock": "old lock\n",
    }.items():
        (app / rel).parent.mkdir(parents=True, exist_ok=True)
        (app / rel).write_text(text, encoding="utf-8")
    (app / ".venv/bin").mkdir(parents=True)
    python = app / ".venv/bin/python"
    python.write_text(FAKE_VENV_PYTHON, encoding="utf-8")
    python.chmod(0o755)
    system = {
        "etc/systemd/system/fund-cockpit.service": "old unit\n",
        "etc/cron.d/fund-cockpit-refresh": "old refresh cron\n",
        "etc/cron.d/fund-cockpit-calendar": "old calendar cron\n",
        "etc/logrotate.d/fund-cockpit-refresh": "old rotate\n",
        "etc/fund-cockpit/fund-cockpit.env": "HTTPS_PROXY=http://proxy\nFC_VERSION=v1.10.30\n",
    }
    for rel, text in system.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    (root / "etc/fund-cockpit/fund-cockpit.env").chmod(0o600)
    systemctl = tmp_path / "systemctl"
    systemctl.write_text('#!/bin/sh\necho "$*" >> "$FAKE_SYSTEMCTL_LOG"\n'
                         'case "$1" in is-active) exit 3 ;; stop) exit "${FAKE_STOP_RC:-0}" ;;'
                         ' restart) exit "${FAKE_SYSTEMCTL_FAIL_RESTART:-0}" ;; esac\n', encoding="utf-8")
    systemctl.chmod(0o755)
    backup = tmp_path / "backup"
    backup.mkdir()
    env = dict(
        os.environ,
        FC_SNAPSHOT_ROOT=str(root),
        FC_SNAPSHOT_SYSTEMCTL=str(systemctl),
        FAKE_PIP_LOG=str(tmp_path / "pip.log"),
        FAKE_SYSTEMCTL_LOG=str(tmp_path / "systemctl.log"),
        FC_DEPLOY_LOCK=str(tmp_path / "deploy.lock"),
    )
    return root, app, str(backup / "fc-backend-backup-T"), env


def _systemctl_calls(tmp_path):
    log = tmp_path / "systemctl.log"
    return log.read_text(encoding="utf-8") if log.exists() else ""


def _snapshot(mode, base, app, env, **overrides):
    return subprocess.run(
        ["sh", str(ROOT / "scripts/backend_snapshot.sh"), mode, base, str(app), "fund-cockpit"],
        env={**env, **overrides}, text=True, capture_output=True, check=False,
    )


def _simulate_deploy(root, app):
    (app / "core/a.py").write_text("NEW_CORE\n", encoding="utf-8")
    (app / "core/new_module.py").write_text("NEW\n", encoding="utf-8")
    (app / "requirements.lock").write_text("new lock\n", encoding="utf-8")
    (root / "etc/cron.d/fund-cockpit-refresh").write_text("new cron_run.sh cron\n", encoding="utf-8")
    dropin = root / "etc/systemd/system/fund-cockpit.service.d/override.conf"
    dropin.parent.mkdir(parents=True)
    dropin.write_text("new drop-in\n", encoding="utf-8")
    (root / "etc/logrotate.d/fund-cockpit-calendar").write_text("new rotate\n", encoding="utf-8")
    (root / "etc/cron.d/fund-cockpit-backup-prune").write_text("new prune cron\n", encoding="utf-8")
    env_file = root / "etc/fund-cockpit/fund-cockpit.env"
    env_file.write_text("HTTPS_PROXY=http://proxy\nFC_VERSION=v1.11.0\n", encoding="utf-8")


@POSIX_BASH
@NEEDS_GNU_MV
@NEEDS_FLOCK
def test_snapshot_restore_returns_code_deps_system_files_and_version(tmp_path):
    root, app, base, env = _snapshot_sandbox(tmp_path)
    saved = _snapshot("save", base, app, env)
    assert saved.returncode == 0, saved.stderr
    assert Path(base + ".freeze.txt").read_text(encoding="utf-8") == "fastapi==0.136.3\npip==24.0\n"
    assert Path(base + ".fc_version").read_text(encoding="utf-8") == "FC_VERSION=v1.10.30\n"

    _simulate_deploy(root, app)
    restored = _snapshot("restore", base, app, env)
    assert restored.returncode == 0, restored.stderr

    assert (app / "core/a.py").read_text(encoding="utf-8") == "OLD_CORE\n"
    assert not (app / "core/new_module.py").exists()          # 新版多出的文件被清掉
    assert (app / "requirements.lock").read_text(encoding="utf-8") == "old lock\n"
    assert (root / "etc/cron.d/fund-cockpit-refresh").read_text(encoding="utf-8") == "old refresh cron\n"
    # 部署前不存在的 drop-in / logrotate 被删除,而不是留着新版
    assert not (root / "etc/systemd/system/fund-cockpit.service.d/override.conf").exists()
    assert not (root / "etc/logrotate.d/fund-cockpit-calendar").exists()
    assert not (root / "etc/cron.d/fund-cockpit-backup-prune").exists()
    env_file = root / "etc/fund-cockpit/fund-cockpit.env"
    assert env_file.read_text(encoding="utf-8") == "HTTPS_PROXY=http://proxy\nFC_VERSION=v1.10.30\n"
    assert oct(env_file.stat().st_mode & 0o777) == "0o600"
    assert f"-r {base}.freeze.install.txt" in (tmp_path / "pip.log").read_text(encoding="utf-8")
    calls = (tmp_path / "systemctl.log").read_text(encoding="utf-8").splitlines()
    # Review R2:先停服并确认停下,再还原代码,最后重启
    assert calls == ["stop fund-cockpit", "is-active --quiet fund-cockpit",
                     "daemon-reload", "reset-failed fund-cockpit", "restart fund-cockpit"]


@POSIX_BASH
@NEEDS_GNU_MV
@NEEDS_FLOCK
def test_prune_root_backups_recognises_every_snapshot_output(tmp_path):
    """save / restore 在 /root 留下的每个文件都要被定时清理认作同一套,否则整套永远留着(含异常条目)。"""
    from tests.test_prune_root_backups import prune

    root, app, base, env = _snapshot_sandbox(tmp_path)
    base = str(Path(base).with_name("fc-backend-backup-20261026-120000"))
    assert _snapshot("save", base, app, env).returncode == 0
    shutil.copy(ROOT / "scripts/backend_snapshot.sh", base + ".snapshot.sh")   # deploy.sh ⑥0 拷入的副本
    _simulate_deploy(root, app)
    assert _snapshot("restore", base, app, env).returncode == 0                # restore 再留下 freeze.install.txt

    sets, skipped = prune.scan(Path(base).parent)
    assert skipped == []
    assert list(sets) == [("fc-backend-backup", "20261026-120000")]
    bset = sets[("fc-backend-backup", "20261026-120000")]
    assert bset.anomalies == []
    names = {name.removeprefix("fc-backend-backup-20261026-120000") for name in bset.files}
    assert {".tgz", ".freeze.txt", ".fc_version", ".snapshot.sh", ".freeze.install.txt"} <= names
    assert any(name.startswith(".sys.") for name in names)


@POSIX_BASH
@pytest.mark.parametrize(
    "damage",
    ["corrupt_archive", "missing_freeze", "freeze_directory", "empty_freeze", "unwritable_install_list"],
)
def test_snapshot_restore_refuses_bad_backup_before_touching_code(tmp_path, damage):
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    if damage == "corrupt_archive":
        Path(base + ".tgz").write_bytes(b"not a tarball")
    elif damage == "missing_freeze":
        Path(base + ".freeze.txt").unlink()
    elif damage == "freeze_directory":
        Path(base + ".freeze.txt").unlink()
        Path(base + ".freeze.txt").mkdir()
    elif damage == "empty_freeze":
        Path(base + ".freeze.txt").write_text("", encoding="utf-8")
    else:
        Path(base + ".freeze.install.txt").mkdir()   # 过滤结果写不出(如 /root 满)
    restored = _snapshot("restore", base, app, env)
    assert restored.returncode != 0
    # 停在预检本身:具体拒绝原因(坏归档由 tar 报错,各平台措辞不同,不比文字),且还没开始过滤依赖清单
    expected = {
        "missing_freeze": f"依赖清单不是非空普通文件:{base}.freeze.txt",
        "freeze_directory": f"目标须是普通文件或尚未创建:'{base}.freeze.txt'",
        "empty_freeze": f"依赖清单不是非空普通文件:{base}.freeze.txt",
        "unwritable_install_list": f"目标须是普通文件或尚未创建:'{base}.freeze.install.txt'",
    }.get(damage)
    if expected:
        assert expected in restored.stderr
    backup_dir = Path(base).parent
    assert not list(backup_dir.glob(Path(base).name + ".freeze.install.txt.tmp.*")), "还没开始过滤依赖清单"
    if damage != "unwritable_install_list":
        assert not Path(base + ".freeze.install.txt").exists()
    assert (app / "core/a.py").read_text(encoding="utf-8") == "NEW_CORE\n"   # 未删未解包
    assert _systemctl_calls(tmp_path) == "", "预检失败时不停服、不重启"


@POSIX_BASH
def test_snapshot_restore_rejects_empty_filtered_list_from_grep_rc1(tmp_path):
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    Path(base + ".freeze.txt").write_text(
        "-e git+https://example.invalid/x.git#egg=x\n"
        "localpkg @ file:///root/localpkg\n"
        "pkg_resources==0.0.0\n",
        encoding="utf-8",
    )

    restored = _snapshot("restore", base, app, env)
    assert restored.returncode != 0
    assert "grep 无匹配,rc=1" in restored.stderr
    assert (app / "core/a.py").read_text(encoding="utf-8") == "NEW_CORE\n"
    assert "restart" not in _systemctl_calls(tmp_path)


@POSIX_BASH
def test_snapshot_restore_rejects_grep_error_before_touching_code(tmp_path):
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    fake_bin = tmp_path / "grep-bin"
    fake_bin.mkdir()
    fake_grep = fake_bin / "grep"
    fake_grep.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
    fake_grep.chmod(0o755)

    restored = _snapshot("restore", base, app, env, PATH=f"{fake_bin}:{env['PATH']}")
    assert restored.returncode != 0
    assert "grep rc=2" in restored.stderr
    assert (app / "core/a.py").read_text(encoding="utf-8") == "NEW_CORE\n"
    assert "restart" not in _systemctl_calls(tmp_path)


@POSIX_BASH
@NEEDS_GNU_MV
@NEEDS_FLOCK
def test_snapshot_restore_stops_before_restart_when_pip_fails(tmp_path):
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    restored = _snapshot("restore", base, app, env, FAKE_PIP_RC="1")
    assert restored.returncode != 0
    # 确实走到了装依赖这一步(停服后、解包后)才失败,不是更早的步骤提前退出
    pip_log = tmp_path / "pip.log"
    assert pip_log.exists() and f"-r {base}.freeze.install.txt" in pip_log.read_text(encoding="utf-8")
    assert "stop fund-cockpit" in _systemctl_calls(tmp_path)
    assert (app / "core/a.py").read_text(encoding="utf-8") == "OLD_CORE\n"
    assert "restart" not in _systemctl_calls(tmp_path)


@POSIX_BASH
@NEEDS_GNU_MV
@NEEDS_FLOCK
def test_snapshot_restore_skips_unreinstallable_freeze_lines(tmp_path):
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    Path(base + ".freeze.txt").write_text(
        "fastapi==0.136.3\n-e git+https://example.invalid/x.git#egg=x\n"
        "localpkg @ file:///root/localpkg\npkg_resources==0.0.0\npip==24.0\n",
        encoding="utf-8",
    )
    assert _snapshot("restore", base, app, env).returncode == 0
    installed = Path(base + ".freeze.install.txt").read_text(encoding="utf-8")
    assert installed == "fastapi==0.136.3\npip==24.0\n"
    assert f"-r {base}.freeze.install.txt" in (tmp_path / "pip.log").read_text(encoding="utf-8")


@POSIX_BASH
# 只在 Linux root 下验证:macOS 的 gid 0 是 wheel,还原脚本的 chown root:root 报 illegal group name(见 platform_requirements)
@pytest.mark.skipif(not IS_LINUX or not hasattr(os, "geteuid") or os.geteuid() != 0,
                    reason="属主归一只在 Linux root 下执行")
def test_snapshot_restore_normalises_permissions_like_deploy(tmp_path):
    root, app, base, env = _snapshot_sandbox(tmp_path)
    for rel in ("core/a.py", "requirements.lock"):
        (app / rel).chmod(0o666)
        os.chown(app / rel, 1000, 1000)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    assert _snapshot("restore", base, app, env).returncode == 0
    for rel in ("core/a.py", "requirements.lock"):
        st = (app / rel).stat()
        assert (st.st_uid, st.st_gid) == (0, 0), rel
        assert st.st_mode & 0o022 == 0, rel


@pytest.mark.parametrize("args, message", [
    (("wipe", "/root/b", "/opt/app", "svc"), "未知模式:wipe(支持 save|restore|lock-path|policy)"),
    (("policy", "/root/b", "/opt/app", "team/app"), "服务名"),
    (("policy", "/root/b", "/opt/app", "-demo"), "服务名"),
    (("restore", "fc-backend-backup-T", "/opt/app", "svc"), "绝对路径"),
    (("restore", "/root/b", "opt/app", "svc"), "绝对路径"),
    (("restore", "/root/b", "/opt/app"), "用法: snapshot.sh save|restore|lock-path|policy"),
])
def test_snapshot_rejects_bad_usage(args, message):
    proc = subprocess.run(["sh", str(ROOT / "scripts/backend_snapshot.sh"), *args],
                          text=True, capture_output=True, check=False)
    assert proc.returncode == 2
    assert message in proc.stderr


# ── v1.15.3(11-10 审查 P2):候选目录整目录切换 + --skip-verify 干净工作区硬检查 ──────────────

def test_backend_code_goes_to_candidate_then_swapped_after_stop():
    push = DEPLOY.split('say "step ⑥a', 1)[1].split('say "step ⑥c', 1)[0]
    assert "$FC_DEPLOY_DIR/.release-candidate/$d/" in push
    assert '--link-dest="$FC_DEPLOY_DIR/$d/"' in push
    assert '"$FC_DEPLOY_HOST:$FC_DEPLOY_DIR/.release-candidate/"' in push
    assert '"$FC_DEPLOY_HOST:$FC_DEPLOY_DIR/$d/"' not in push, "不再直接 rsync 进线上代码目录"
    swap = DEPLOY.split("RELEASE_SWAP_BEGIN", 1)[1].split("RELEASE_SWAP_END", 1)[0]
    assert swap.index("✗ 候选目录不完整") < swap.index("systemctl stop") < swap.index('mv \\"\\$d\\" \\".release-prev/\\$d\\"')
    remote = DEPLOY.split('say "step ⑥c', 1)[1]
    assert remote.index("RELEASE_SWAP_END") < remote.index("--require-hashes -r requirements.lock")
    # 旧版目录在重启成功之后才删(最后一处 rm);重启失败时留着供人工核对
    assert remote.index("systemctl restart '$FC_SERVICE'") < remote.rindex("rm -rf .release-prev")


@POSIX_BASH
def test_skip_verify_refuses_dirty_deploy_paths(tmp_path):
    repo, env = _deploy_sandbox(tmp_path)
    (repo / "scripts" / "stray.py").write_text("print('x')\n", encoding="utf-8")
    result = _run_deploy(repo, env)
    assert result.returncode == 2
    assert "要部署的路径有未提交改动或未跟踪文件" in result.stderr and "scripts/stray.py" in result.stderr
    assert not (tmp_path / "ssh.log").exists(), "干净检查失败时不碰远端"


@POSIX_BASH
def test_successful_backend_deploy_sends_swap_and_candidate_reset(tmp_path):
    repo, env = _deploy_sandbox(tmp_path)
    result = _run_deploy(repo, env)
    assert result.returncode == 0, result.stderr
    log = _ssh_log(tmp_path)
    assert "rm -rf '/opt/fund-cockpit/.release-candidate' && mkdir -p '/opt/fund-cockpit/.release-candidate'" in log
    assert "RELEASE_SWAP_BEGIN" in log and "systemctl stop 'fund-cockpit'" in log


def _swap_block_script(service="fund-cockpit"):
    block = DEPLOY.split("(RELEASE_SWAP_BEGIN)", 1)[1].split("\n", 1)[1].split("# RELEASE_SWAP_END", 1)[0]
    return block.replace('\\"', '"').replace("\\$", "$").replace("'$FC_SERVICE'", f"'{service}'")


def _swap_env(tmp_path, root, fake_bin, *, finish=True):
    '把切换块里的系统路径换成沙箱:部署锁、cron.d。'
    cron = tmp_path / "cron.d"
    cron.mkdir(exist_ok=True)
    (root / "scripts").mkdir(exist_ok=True)
    (root / "scripts" / "cron_run.sh").write_text("# fund-cockpit-deploy.lock\n", encoding="utf-8")
    script = ("set -e\n" + _swap_block_script()
              .replace("/run/lock/fund-cockpit-deploy.lock", str(tmp_path / "d.lock"))
              .replace("cron_dir=/etc/cron.d", f"cron_dir={cron}")
              + ("deploy_phase=done\n" if finish else ""))
    return script, cron, {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}


@POSIX_BASH
@pytest.mark.parametrize("stop_rc, still_active", [(1, "0"), (0, "1")])
@NEEDS_FLOCK
def test_swap_aborts_when_service_does_not_stop(tmp_path, stop_rc, still_active):
    """Review R1 P1:停服失败或服务仍在运行时不切换代码目录。"""
    root = tmp_path / "app"
    for d in ("core", "web", "scripts", ".release-candidate/core", ".release-candidate/web", ".release-candidate/scripts"):
        (root / d).mkdir(parents=True)
    (root / "core" / "old.py").write_text("old", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "systemctl.log"
    (fake_bin / "systemctl").write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{calls}"\n'
        f'case "$1" in stop) exit {stop_rc} ;; is-active) [ "{still_active}" = 1 ] && exit 0; exit 3 ;; esac\nexit 0\n',
        encoding="utf-8")
    (fake_bin / "systemctl").chmod(0o755)
    script, cron, env = _swap_env(tmp_path, root, fake_bin)
    (cron / "fund-cockpit-dca").write_text("30 6 * * * root true\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-c", script], cwd=root, text=True, capture_output=True, env=env)
    assert sorted(p.name for p in cron.iterdir()) == ["fund-cockpit-dca"], "退出时(成功或失败)定时任务都恢复"
    assert proc.returncode == 2, proc.stderr     # 走到了「没停下来」的守门,不是脚本本身出错
    # 停在停服这一步对应的守门(拿锁、等任务等更早的步骤都已通过),不是更早的步骤提前退出
    expected = "✗ 停服失败,线上代码未动" if stop_rc else "✗ 服务没有停下来,线上代码未动"
    assert expected in proc.stderr
    assert "stop fund-cockpit" in calls.read_text(encoding="utf-8")
    assert (root / "core" / "old.py").exists(), "线上代码不能被换掉"
    assert (root / ".release-candidate" / "core").is_dir()


@POSIX_BASH
@NEEDS_FLOCK
def test_swap_succeeds_when_service_stops(tmp_path):
    root = tmp_path / "app"
    for d in ("core", "web", "scripts", ".release-candidate/core", ".release-candidate/web", ".release-candidate/scripts"):
        (root / d).mkdir(parents=True)
    (root / ".release-candidate" / "core" / "new.py").write_text("new", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "systemctl").write_text('#!/bin/sh\ncase "$1" in is-active) exit 3 ;; esac\nexit 0\n', encoding="utf-8")
    (fake_bin / "systemctl").chmod(0o755)
    script, cron, env = _swap_env(tmp_path, root, fake_bin)
    (cron / "fund-cockpit-dca").write_text("30 6 * * * root true\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-c", script], cwd=root, text=True, capture_output=True, env=env)
    assert sorted(p.name for p in cron.iterdir()) == ["fund-cockpit-dca"], "退出时(成功或失败)定时任务都恢复"
    assert proc.returncode == 0, proc.stderr
    assert (root / "core" / "new.py").exists() and not (root / ".release-candidate").exists()


@POSIX_BASH
@NEEDS_GNU_MV
@NEEDS_FLOCK
def test_snapshot_restore_aborts_when_stop_fails(tmp_path):
    """Review R2:还原前先停服,停服失败则不动代码。"""
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    marker = sorted(p.name for p in (app / "core").iterdir())
    stopped = _snapshot("restore", base, app, env, FAKE_STOP_RC="1")
    assert stopped.returncode != 0 and "停服失败,未还原" in stopped.stderr
    assert "stop fund-cockpit" in _systemctl_calls(tmp_path)
    assert sorted(p.name for p in (app / "core").iterdir()) == marker, "停服失败时代码不动"


@POSIX_BASH
@NEEDS_GNU_MV
def test_snapshot_restore_aborts_when_lock_file_cannot_be_opened(tmp_path):
    """Review R2:锁文件打不开就不还原、不停服。

    放一个找得到但不该被调用的 flock 替身:没装 flock 的机器也走「锁文件打不开」这一支,而不是因找不到 flock 才停。
    """
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    marker = sorted(p.name for p in (app / "core").iterdir())
    fake_bin = tmp_path / "flock-bin"
    flock_calls = install_uncalled_flock(fake_bin)
    lock_parent = tmp_path / "locks"
    lock_parent.mkdir()
    bad = str(lock_parent / "x.lock")
    # 模拟预检通过后挂载消失:只移除本用例刚建的空目录,随后照常过滤依赖清单。
    mktemp = fake_bin / "mktemp"
    mktemp.write_text('#!/bin/sh\nrmdir "$TEST_LOCK_PARENT" || exit 1\nexec "$TEST_MKTEMP" "$@"\n')
    mktemp.chmod(0o755)
    # 显式关掉绕过:开发环境可能按脚本说明设了 FC_DEPLOY_LOCK_OPTIONAL=1,不能让拒绝路径继承它
    locked = _snapshot("restore", base, app, env, FC_DEPLOY_LOCK=bad, FC_DEPLOY_LOCK_OPTIONAL="0",
                       TEST_LOCK_PARENT=str(lock_parent), TEST_MKTEMP=shutil.which("mktemp"),
                       PATH=f"{fake_bin}:{env['PATH']}")
    assert locked.returncode == 1 and f"锁文件打不开:{bad}" in locked.stderr
    assert Path(base + ".freeze.install.txt").is_file(), "预检和依赖过滤通过,停在拿锁这一步"
    assert not flock_calls.exists(), "锁文件打不开时不该调用 flock"
    assert _systemctl_calls(tmp_path) == "", "拿不到锁时不停服"
    assert sorted(p.name for p in (app / "core").iterdir()) == marker


_SNAPSHOT_TEST_SWITCHES = ("FC_SNAPSHOT_ROOT", "FC_SNAPSHOT_SYSTEMCTL", "FC_DEPLOY_LOCK", "FC_DEPLOY_LOCK_OPTIONAL")
_FIXED_DEPLOY_LOCK = "/run/lock/fund-cockpit-deploy.lock"


def _fake_systemctl(path, calls):
    path.write_text(f'#!/bin/sh\necho "$*" >> "{calls}"\n', encoding="utf-8")
    path.chmod(0o755)
    return path


def _snapshot_area(tmp_path):
    """最小的测试区:部署目录、备份目录、假的服务控制器都在它里面。返回 (测试区, 假控制器的调用记录, 齐全的一套参数)。"""
    area = tmp_path / "area"
    (area / "app").mkdir(parents=True)
    (area / "backup").mkdir()
    calls = tmp_path / "systemctl.calls"
    fake = _fake_systemctl(area / "fake-systemctl", calls)
    return area, calls, dict(base=str(area / "backup" / "x"), app=area / "app",
                             env=dict(FC_SNAPSHOT_ROOT=str(area), FC_SNAPSHOT_SYSTEMCTL=str(fake)))


def _snapshot_readonly(mode, base, app, env):
    """跑还原脚本的某个模式;环境里先去掉全部测试开关,再只加回 env 里给的。"""
    clean = {k: v for k, v in os.environ.items() if k not in _SNAPSHOT_TEST_SWITCHES}
    return _snapshot(mode, str(base), app, clean, **env)


def _snapshot_policy(base, app, env):
    proc = _snapshot_readonly("policy", base, app, env)
    assert proc.returncode == 0, proc.stderr
    return dict(line.split("=", 1) for line in proc.stdout.splitlines())


def test_snapshot_test_switches_only_work_in_test_mode(tmp_path):
    """v1.16.6(Review):只给测试用的三个开关(假 systemctl、换部署锁路径、拿不到锁也继续)只在测试模式下才认。
    真实还原固定用 deploy.sh 写死的那把部署锁与真实的 systemctl,拿不到锁就不还原 —— 否则操作环境里残留一个开关,
    还原就和定时任务、内存看门狗失去互斥。"""
    area, calls, setup = _snapshot_area(tmp_path)
    fake = setup["env"]["FC_SNAPSHOT_SYSTEMCTL"]
    custom = str(area / "custom.lock")
    switches = dict(FC_DEPLOY_LOCK=custom, FC_DEPLOY_LOCK_OPTIONAL="1", FC_SNAPSHOT_SYSTEMCTL=fake)
    real = dict(sandbox="0", deploy_lock=_FIXED_DEPLOY_LOCK, lock_optional="0", systemctl="systemctl")
    # 真实系统(不设 FC_SNAPSHOT_ROOT):目录在哪里都一样,三个开关都不认
    assert _snapshot_policy(setup["base"], setup["app"], {}) == real
    assert _snapshot_policy(setup["base"], setup["app"], switches) == real
    assert _snapshot_policy("/root/fc-backend-backup-T", Path("/opt/fund-cockpit"), switches) == real
    assert _snapshot_readonly("lock-path", "/root/x", Path("/opt/fund-cockpit"), switches).stdout.strip() == _FIXED_DEPLOY_LOCK
    # 测试模式:所有东西都在测试区里,而且给了假的服务控制器
    default_lock = str(area.resolve() / "fund-cockpit-deploy.lock")
    assert _snapshot_policy(**setup) == dict(real, sandbox="1", systemctl=fake, deploy_lock=default_lock)
    assert not Path(default_lock).exists()
    env = dict(setup["env"], FC_DEPLOY_LOCK=custom, FC_DEPLOY_LOCK_OPTIONAL="1")
    assert _snapshot_policy(setup["base"], setup["app"], env) == dict(
        sandbox="1", deploy_lock=custom, lock_optional="1", systemctl=fake), "测试模式下才认"
    assert _snapshot_policy(setup["base"], setup["app"], dict(setup["env"], FC_DEPLOY_LOCK_OPTIONAL="yes"))["lock_optional"] == "0"
    assert _snapshot_readonly("lock-path", setup["base"], setup["app"], env).stdout.strip() == custom
    assert not Path(custom).exists() and not calls.exists(), "只打印:不建锁文件,不调服务控制器"
    assert sorted(p.name for p in area.iterdir()) == ["app", "backup", "fake-systemctl"]
    text = (ROOT / "scripts/backend_snapshot.sh").read_text(encoding="utf-8")
    assert 'elif [ "$lock_optional" != "1" ]; then' in text and "${FC_DEPLOY_LOCK:-/run" not in text
    assert "${FC_SNAPSHOT_SYSTEMCTL:-systemctl}" not in text, "假 systemctl 不再无条件生效"
    assert f"exec 9>>{_FIXED_DEPLOY_LOCK}\n" in DEPLOY, "与 deploy.sh 远端脚本拿排他锁的是同一个文件"


@POSIX_BASH
def test_snapshot_uses_physical_paths_for_all_test_targets(tmp_path):
    """合法的目录别名带 .. 时,检查、只读输出与写出的备份使用同一套物理路径。"""
    root, app, base, env = _snapshot_sandbox(tmp_path / "area")
    (root / "subdir").mkdir()
    (tmp_path / "alias").symlink_to(root / "subdir", target_is_directory=True)
    alias = tmp_path / "alias" / ".."
    env.update(FC_SNAPSHOT_ROOT=str(alias), FC_SNAPSHOT_SYSTEMCTL=str(alias / "systemctl"),
               FC_DEPLOY_LOCK=str(alias / "deploy.lock"))
    alias_base = str(alias / Path(base).relative_to(root))
    policy = _snapshot_policy(alias_base, alias / app.name, env)
    assert policy["systemctl"] == str(root.resolve() / "systemctl")
    assert policy["deploy_lock"] == str(root.resolve() / "deploy.lock")
    proc = _snapshot("save", alias_base, alias / app.name, env)
    assert proc.returncode == 0, proc.stderr
    assert Path(base + ".freeze.txt").read_text().splitlines() == ["fastapi==0.136.3", "pip==24.0"]


@pytest.mark.parametrize("suffix", [".tgz", ".freeze.txt", ".fc_version", ".freeze.install.txt", ".sys.1", ".sys.9"])
def test_snapshot_checks_each_backup_destination_before_writing(tmp_path, suffix):
    area, calls, setup = _snapshot_area(tmp_path)
    marker = area / "keep.txt"
    marker.write_text("keep")
    target = Path(setup["base"] + suffix)
    target.symlink_to(marker)
    proc = _snapshot_readonly("policy", **setup)
    assert proc.returncode == 2 and str(target) in proc.stderr
    assert not calls.exists() and marker.read_text() == "keep"


def test_snapshot_refuses_incomplete_etc_scan(tmp_path):
    area, calls, setup = _snapshot_area(tmp_path)
    (area / "etc").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    find = bin_dir / "find"
    find.write_text("#!/bin/sh\nexit 1\n")
    find.chmod(0o755)
    env = dict(setup["env"], PATH=f"{bin_dir}:{os.environ['PATH']}")
    proc = _snapshot_readonly("save", setup["base"], setup["app"], env)
    assert proc.returncode == 2 and "无法完整检查" in proc.stderr
    assert not calls.exists() and not list((area / "backup").iterdir())


@pytest.mark.parametrize("kind", ["outside", "relative", "missing_parent", "symlink", "dangling", "directory"])
def test_snapshot_confines_even_optional_test_lock(tmp_path, kind):
    area, calls, setup = _snapshot_area(tmp_path)
    lock = area / "test.lock"
    if kind == "outside":
        lock = tmp_path / "outside.lock"
    elif kind == "relative":
        lock = Path("relative.lock")
    elif kind == "missing_parent":
        lock = area / "missing" / "test.lock"
    elif kind == "directory":
        lock.mkdir()
    else:
        target = area / "other.lock"
        if kind == "symlink":
            target.touch()
        lock.symlink_to(target)
    env = dict(setup["env"], FC_DEPLOY_LOCK=str(lock), FC_DEPLOY_LOCK_OPTIONAL="1")
    proc = _snapshot_readonly("policy", setup["base"], setup["app"], env)
    assert proc.returncode == 2 and "拒绝执行" in proc.stderr
    assert not calls.exists() and not (tmp_path / "outside.lock").exists()


def test_snapshot_refuses_same_lock_before_the_first_creation(tmp_path):

    area, calls, setup = _snapshot_area(tmp_path)
    script = tmp_path / "snapshot.sh"
    script.write_text(SNAPSHOT.replace(f"deploy_lock={_FIXED_DEPLOY_LOCK}\n", 'deploy_lock="$TEST_LIVE_LOCK"\n'))
    lock = area / "fund-cockpit-deploy.lock"
    proc = subprocess.run(
        ["sh", str(script), "policy", setup["base"], str(setup["app"]), "fund-cockpit"],
        env={**os.environ, **setup["env"], "FC_DEPLOY_LOCK": str(lock), "TEST_LIVE_LOCK": str(lock)},
        capture_output=True, text=True,
    )
    assert proc.returncode == 2 and "与生产部署锁是同一个文件" in proc.stderr
    assert not lock.exists() and not calls.exists()


def _assert_test_mode_refused(tmp_path, base, app, env, calls):
    custom = tmp_path / "area" / "deploy.lock"
    env = dict(env, FC_DEPLOY_LOCK=str(custom), FC_DEPLOY_LOCK_OPTIONAL="1")
    for mode in ("policy", "lock-path", "save", "restore"):
        proc = _snapshot_readonly(mode, base, app, env)
        assert proc.returncode == 2 and proc.stdout == "", (mode, proc.stdout, proc.stderr)
        assert "表示测试模式" in proc.stderr and "拒绝执行" in proc.stderr, (mode, proc.stderr)
    assert not custom.exists() and not calls.exists(), "在做任何事之前就退出:没建锁文件,没调服务控制器"
    assert list(tmp_path.rglob("x.*")) == [], "也没有写出任何备份文件"


@pytest.mark.parametrize("kind", ["slash", "double_slash", "slash_dot", "symlink_to_root", "missing", "plain_file", "relative"])
def test_snapshot_refuses_a_test_root_that_is_really_the_live_system(tmp_path, kind):
    """Review P2(上一轮):FC_SNAPSHOT_ROOT=/ 时 /etc 仍指向真实系统,却会被当成测试沙箱、认下自定义的部署锁。
    测试区其实是真实系统(/、//、/.、指向 / 的符号链接)或根本不能用(不存在、不是目录、相对路径)时直接拒绝执行。"""
    area, calls, setup = _snapshot_area(tmp_path)
    if kind == "symlink_to_root":
        (tmp_path / "rootlink").symlink_to("/")
        root = str(tmp_path / "rootlink")
    elif kind == "plain_file":
        (tmp_path / "plain").write_text("", encoding="utf-8")
        root = str(tmp_path / "plain")
    else:
        root = {"slash": "/", "double_slash": "//", "slash_dot": "/.", "missing": str(tmp_path / "nope"),
                "relative": "some/dir"}[kind]
    _assert_test_mode_refused(tmp_path, setup["base"], setup["app"], dict(setup["env"], FC_SNAPSHOT_ROOT=root), calls)


@pytest.mark.parametrize("kind", [
    "unrelated_dirs",
    "deploy_dir_outside", "deploy_dir_symlink_out", "deploy_dir_missing",
    "backup_outside", "backup_dir_missing",
    "no_fake_systemctl", "bare_systemctl", "systemctl_outside", "systemctl_symlink_out", "systemctl_not_executable",
    "etc_points_outside", "etc_is_the_real_etc", "etc_has_a_symlink_inside",
])
def test_snapshot_test_mode_must_cover_everything_the_run_touches(tmp_path, kind):
    'Review P2:测试模式只看了测试根目录和它下面的 etc,而实际替换代码用的是另外传入的部署目录,停服 / 重启用的还可能是。'
    area, calls, setup = _snapshot_area(tmp_path)
    base, app, env = setup["base"], setup["app"], dict(setup["env"])
    outside = tmp_path / "outside"
    for name in ("app", "backup", "etc"):
        (outside / name).mkdir(parents=True)
    outside_fake = _fake_systemctl(outside / "systemctl", calls)
    if kind == "unrelated_dirs":            # Review 的场景:两个互不相属的临时目录,又没给假的服务控制器
        app, base = outside / "app", str(outside / "backup" / "x")
        del env["FC_SNAPSHOT_SYSTEMCTL"]
    elif kind == "deploy_dir_outside":
        app = outside / "app"
    elif kind == "deploy_dir_symlink_out":  # 名字在测试区里,实际指到外面
        (area / "applink").symlink_to(outside / "app")
        app = area / "applink"
    elif kind == "deploy_dir_missing":
        app = area / "nope"
    elif kind == "backup_outside":
        base = str(outside / "backup" / "x")
    elif kind == "backup_dir_missing":
        base = str(area / "nodir" / "x")
    elif kind == "no_fake_systemctl":       # 不给假的:不会退回去用宿主机的 systemctl,而是拒绝
        del env["FC_SNAPSHOT_SYSTEMCTL"]
    elif kind == "bare_systemctl":          # 写成命令名,解析到的就是宿主机的那个
        env["FC_SNAPSHOT_SYSTEMCTL"] = "systemctl"
    elif kind == "systemctl_outside":
        env["FC_SNAPSHOT_SYSTEMCTL"] = str(outside_fake)
    elif kind == "systemctl_symlink_out":
        (area / "linkctl").symlink_to(outside_fake)
        env["FC_SNAPSHOT_SYSTEMCTL"] = str(area / "linkctl")
    elif kind == "systemctl_not_executable":
        (area / "noexec").write_text("#!/bin/sh\n", encoding="utf-8")
        (area / "noexec").chmod(0o644)
        env["FC_SNAPSHOT_SYSTEMCTL"] = str(area / "noexec")
    elif kind == "etc_points_outside":
        (area / "etc").symlink_to(outside / "etc")
    elif kind == "etc_has_a_symlink_inside":  # etc 本身在测试区里,但里面的 cron.d 指到了外面
        (area / "etc").mkdir()
        (area / "etc" / "cron.d").symlink_to(outside / "etc")
    else:
        (area / "etc").symlink_to("/etc")
    _assert_test_mode_refused(tmp_path, base, app, env, calls)


def test_first_upgrade_waits_for_unlocked_cron_wrappers():

    swap = DEPLOY.split("(RELEASE_SWAP_BEGIN)", 1)[1].split("# RELEASE_SWAP_END", 1)[0]
    assert swap.index("flock -x -w 1800 9") < swap.index("pgrep -f '/scripts/cron_run[.]sh '") < swap.index("systemctl stop")
    import re
    assert not re.search(r"/scripts/cron_run[.]sh ", swap), "切换块自身文本不能被等待条件匹配到"


@POSIX_BASH
@NEEDS_FLOCK
def test_swap_aborts_when_pgrep_errors_on_first_upgrade(tmp_path):

    root = tmp_path / "app"
    for d in ("core", "web", "scripts", ".release-candidate/core", ".release-candidate/web", ".release-candidate/scripts"):
        (root / d).mkdir(parents=True)
    (root / "core" / "old.py").write_text("old", encoding="utf-8")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "systemctl").write_text('#!/bin/sh\ncase "$1" in is-active) exit 3 ;; esac\nexit 0\n', encoding="utf-8")
    (fake_bin / "pgrep").write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
    for name in ("systemctl", "pgrep"):
        (fake_bin / name).chmod(0o755)
    script, cron, env = _swap_env(tmp_path, root, fake_bin)
    (root / "scripts" / "cron_run.sh").write_text("# 旧版:不拿锁\n", encoding="utf-8")
    (cron / "fund-cockpit-dca").write_text("x\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-c", script], cwd=root, text=True, capture_output=True, env=env)
    assert proc.returncode == 2 and "查定时任务进程失败" in proc.stderr
    assert (root / "core" / "old.py").exists()
    assert sorted(p.name for p in cron.iterdir()) == ["fund-cockpit-dca"]


@POSIX_BASH
@NEEDS_FLOCK
def test_swap_pauses_cron_while_switching(tmp_path):
    """Review R3:切换期间本项目的定时任务配置处于暂停(改名带点),退出后恢复;遗留的暂停文件先恢复。"""
    root = tmp_path / "app"
    for d in ("core", "web", "scripts", ".release-candidate/core", ".release-candidate/web", ".release-candidate/scripts"):
        (root / d).mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    seen = tmp_path / "seen"
    (fake_bin / "systemctl").write_text(
        f'#!/bin/sh\ncase "$1" in stop) ls "{tmp_path}/cron.d" > "{seen}" ;; is-active) exit 3 ;; esac\nexit 0\n',
        encoding="utf-8")
    (fake_bin / "systemctl").chmod(0o755)
    script, cron, env = _swap_env(tmp_path, root, fake_bin)
    (cron / "fund-cockpit-dca").write_text("x\n", encoding="utf-8")
    (cron / "fund-cockpit-refresh.deploy-paused").write_text("y\n", encoding="utf-8")   # 上次中断遗留
    (cron / "other-app").write_text("z\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-c", script], cwd=root, text=True, capture_output=True, env=env)
    assert proc.returncode == 0, proc.stderr
    assert seen.read_text().split() == ["fund-cockpit-dca.deploy-paused", "fund-cockpit-refresh.deploy-paused", "other-app"]
    assert sorted(p.name for p in cron.iterdir()) == ["fund-cockpit-dca", "fund-cockpit-refresh", "other-app"]


@POSIX_BASH
@NEEDS_GNU_MV
@NEEDS_FLOCK
@pytest.mark.parametrize("dirname", ["plain", "with space [1]"])
def test_snapshot_restore_pauses_and_resumes_project_cron(tmp_path, dirname):
    """还原后逐份核对活动与暂停文件,覆盖含空格及通配符的测试区。"""
    tmp_path = tmp_path / dirname
    root, app, base, env = _snapshot_sandbox(tmp_path)
    del env["FC_DEPLOY_LOCK"]
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    cron = root / "etc/cron.d"
    (cron / "fund-cockpit-dca").write_text("30 6 * * * root true\n", encoding="utf-8")
    (cron / "fund-cockpit-inherited.deploy-paused").write_text("old task\n")
    seen = tmp_path / "seen"
    systemctl = tmp_path / "systemctl"
    systemctl.write_text(f'#!/bin/sh\necho "$*" >> "$FAKE_SYSTEMCTL_LOG"\n'
                         f'case "$1" in stop) ls "{cron}" > "{seen}" ;; is-active) exit 3 ;; esac\n', encoding="utf-8")
    assert _snapshot("restore", base, app, env).returncode == 0
    assert "fund-cockpit-dca.deploy-paused" in seen.read_text().split()
    names = sorted(p.name for p in cron.iterdir())
    assert {"fund-cockpit-dca", "fund-cockpit-refresh", "fund-cockpit-calendar", "fund-cockpit-inherited"} <= set(names)
    assert not any(n.endswith(".deploy-paused") for n in names)
    assert (root / "fund-cockpit-deploy.lock").is_file()
    assert "fund-cockpit-backup-prune" not in names, "快照里没有的那份按快照删掉,不被恢复暂停改回"


# ── Review R4:暂停按阶段恢复、先拿锁再动 cron.d、信号 ─────────────────────────────

def _swap_app(tmp_path):
    root = tmp_path / "app"
    for d in ("core", "web", "scripts", ".release-candidate/core", ".release-candidate/web", ".release-candidate/scripts"):
        (root / d).mkdir(parents=True)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    (fake_bin / "systemctl").write_text('#!/bin/sh\ncase "$1" in is-active) exit 3 ;; esac\nexit 0\n', encoding="utf-8")
    (fake_bin / "systemctl").chmod(0o755)
    return root, fake_bin


@POSIX_BASH
@NEEDS_FLOCK
def test_failure_during_switch_keeps_cron_paused(tmp_path):
    """切换中途失败(目录移动出错)→ 定时任务保持暂停,并提示先回滚再恢复。"""
    root, fake_bin = _swap_app(tmp_path)
    (root / ".release-candidate" / "web").rmdir()          # 候选检查之后才会用到;改成在切换时出错:
    (root / ".release-candidate" / "web").mkdir()
    script, cron, env = _swap_env(tmp_path, root, fake_bin, finish=False)
    script = script.replace('mv "$d" ".release-prev/$d"', 'mv "$d" ".release-prev/$d"; [ "$d" != web ] || false', 1)
    (cron / "fund-cockpit-dca").write_text("x\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-c", script], cwd=root, text=True, capture_output=True, env=env)
    assert proc.returncode != 0
    assert "定时任务保持暂停" in proc.stderr
    assert sorted(p.name for p in cron.iterdir()) == ["fund-cockpit-dca.deploy-paused"]


@POSIX_BASH
@NEEDS_FLOCK
def test_lock_held_by_other_operation_leaves_its_pause_alone(tmp_path):
    """另一个操作持锁(其暂停文件在 cron.d 里)时,本次拿不到锁就退出,不碰那些暂停文件。"""
    import fcntl
    root, fake_bin = _swap_app(tmp_path)
    script, cron, env = _swap_env(tmp_path, root, fake_bin)
    script = script.replace("flock -x -w 1800 9", "flock -x -w 1 9")
    (cron / "fund-cockpit-dca.deploy-paused").write_text("x\n", encoding="utf-8")   # 别人暂停的
    with open(tmp_path / "d.lock", "a") as held:
        fcntl.flock(held.fileno(), fcntl.LOCK_EX)
        proc = subprocess.run(["sh", "-c", script], cwd=root, text=True, capture_output=True, env=env)
    assert proc.returncode == 2 and "等定时任务结束超时" in proc.stderr
    assert sorted(p.name for p in cron.iterdir()) == ["fund-cockpit-dca.deploy-paused"]
    assert (root / ".release-candidate" / "core").is_dir(), "拿不到锁时没有切换"
    # 锁竞争是唯一原因:对方放锁后同一段脚本能拿到锁并切换完成(遗留暂停随本次成功一并恢复)
    rerun = subprocess.run(["sh", "-c", script], cwd=root, text=True, capture_output=True, env=env)
    assert rerun.returncode == 0, rerun.stderr
    assert not (root / ".release-candidate").exists()
    assert sorted(p.name for p in cron.iterdir()) == ["fund-cockpit-dca"]


@POSIX_BASH
@NEEDS_GNU_MV
@NEEDS_FLOCK
def test_snapshot_restore_resumes_cron_on_signal_before_touching_code(tmp_path):
    """Review R4:回滚还没动代码时收到 TERM,暂停的定时任务照样恢复。"""
    import signal
    import time as _time
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    cron = root / "etc/cron.d"
    (cron / "fund-cockpit-dca").write_text("x\n", encoding="utf-8")
    systemctl = tmp_path / "systemctl"
    gate = tmp_path / "gate"
    systemctl.write_text(f'#!/bin/sh\ncase "$1" in stop) touch "{gate}"; sleep 3 ;; is-active) exit 3 ;; esac\n',
                         encoding="utf-8")
    proc = subprocess.Popen(["sh", str(ROOT / "scripts/backend_snapshot.sh"), "restore", base, str(app), "fund-cockpit"],
                            env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    for _ in range(100):
        if gate.exists():
            break
        _time.sleep(0.1)
    assert gate.exists()
    assert "fund-cockpit-dca.deploy-paused" in [p.name for p in cron.iterdir()]
    proc.send_signal(signal.SIGTERM)   # sh 等前台子命令(模拟停服 3 秒)结束后才执行信号处理
    proc.wait(timeout=20)
    assert proc.returncode != 0
    assert "fund-cockpit-dca" in [p.name for p in cron.iterdir()]
    assert not any(p.name.endswith(".deploy-paused") for p in cron.iterdir())


# ── Review R5:接手遗留暂停时只有完整成功才恢复;重装 / 还原的 cron 配置先写成暂停名 ──────────────

@POSIX_BASH
@NEEDS_FLOCK
def test_inherited_pause_stays_paused_when_this_deploy_fails_early(tmp_path):
    root, fake_bin = _swap_app(tmp_path)
    (fake_bin / "systemctl").write_text('#!/bin/sh\ncase "$1" in stop) exit 1 ;; is-active) exit 3 ;; esac\nexit 0\n',
                                        encoding="utf-8")
    script, cron, env = _swap_env(tmp_path, root, fake_bin, finish=False)
    (cron / "fund-cockpit-dca.deploy-paused").write_text("x\n", encoding="utf-8")   # 上次部署中途失败遗留
    (cron / "fund-cockpit-refresh").write_text("y\n", encoding="utf-8")
    proc = subprocess.run(["sh", "-c", script], cwd=root, text=True, capture_output=True, env=env)
    assert proc.returncode == 2 and "停服失败" in proc.stderr and "保持暂停" in proc.stderr
    assert sorted(p.name for p in cron.iterdir()) == ["fund-cockpit-dca.deploy-paused", "fund-cockpit-refresh.deploy-paused"]


def test_deploy_writes_cron_templates_under_paused_names():
    install = DEPLOY.split('say "step ⑥c', 1)[1].split('say "step ⑥ 纯前端', 1)[0]
    for name in ("calendar", "refresh", "backup-prune"):
        assert f"> /etc/cron.d/fund-cockpit-{name}\\$pause_suffix" in install
        assert f"> /etc/cron.d/fund-cockpit-{name}\n" not in install


@POSIX_BASH
@NEEDS_GNU_MV
@NEEDS_FLOCK
def test_snapshot_restore_failure_keeps_restored_cron_paused(tmp_path):
    root, app, base, env = _snapshot_sandbox(tmp_path)
    assert _snapshot("save", base, app, env).returncode == 0
    _simulate_deploy(root, app)
    restored = _snapshot("restore", base, app, env, FAKE_SYSTEMCTL_FAIL_RESTART="1")
    cron = root / "etc/cron.d"
    assert restored.returncode != 0 and "保持暂停" in restored.stderr
    names = sorted(p.name for p in cron.iterdir())
    assert names and all(n.endswith(".deploy-paused") for n in names), "重启失败时一份都不提前生效"
    assert (cron / "fund-cockpit-refresh.deploy-paused").read_text(encoding="utf-8") == "old refresh cron\n"


def test_inherited_flag_is_set_before_registering_leftovers():
    """Review R6:收归遗留暂停时先置 inherited 再登记,信号落在两步之间也不会把遗留暂停当成本次的恢复。"""
    for text, registration in ((DEPLOY, "paused_files="), (SNAPSHOT, "remember_pause")):
        line = next(line for line in text.splitlines() if "inherited=1" in line)
        assert line.index("inherited=1") < line.index(registration), line

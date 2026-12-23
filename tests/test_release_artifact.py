"""Release stamp, dist digest, and no-ff reuse contracts."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts.release_artifact import (
    ReleaseArtifactError,
    build_stamp,
    dist_sha256,
    validate_stamp,
    write_stamp,
)


ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def _init_repo(repo: Path) -> Path:
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / ".gitignore").write_text("frontend/dist/\ndata/\n", encoding="utf-8")
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".gitignore", "app.py")
    _git(repo, "commit", "-q", "-m", "base")
    dist = repo / "frontend/dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("<html>ok</html>\n", encoding="utf-8")
    (dist / "assets/app.js").write_text("console.log('ok')\n", encoding="utf-8")
    return dist


def test_dist_digest_is_deterministic_and_includes_relative_paths(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    for root, order in ((first, ("index.html", "a.js")), (second, ("a.js", "index.html"))):
        root.mkdir()
        for name in order:
            (root / name).write_text(name, encoding="utf-8")

    assert dist_sha256(first) == dist_sha256(second)
    (second / "a.js").rename(second / "b.js")
    assert dist_sha256(first) != dist_sha256(second)


def test_dist_digest_rejects_symlink_root(tmp_path):
    actual = tmp_path / "actual"
    actual.mkdir()
    (actual / "index.html").write_text("ok\n", encoding="utf-8")
    linked = tmp_path / "linked"
    linked.symlink_to(actual, target_is_directory=True)

    with pytest.raises(ReleaseArtifactError, match="符号链接"):
        dist_sha256(linked)


def test_build_and_validate_exact_head_stamp(tmp_path):
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    fixed_time = datetime(2026, 8, 13, 12, 0, tzinfo=timezone.utc)

    payload = build_stamp(repo, dist, verify_args=["--release"], verified_at=fixed_time)
    written = write_stamp(repo, dist, stamp, verify_args=["--release"])
    result = validate_stamp(repo, dist, stamp)

    assert payload["tree"] == written["tree"]
    assert payload["dist_sha256"] == written["dist_sha256"]
    assert payload["verified_at"] == "2026-08-13T12:00:00+00:00"
    assert result["reuse"] == "exact-head"
    assert result["tree"] == written["tree"]


def test_dist_change_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    write_stamp(repo, dist, stamp, verify_args=["--release"])
    (dist / "assets/app.js").write_text("tampered\n", encoding="utf-8")

    with pytest.raises(ReleaseArtifactError, match="摘要不一致"):
        validate_stamp(repo, dist, stamp)


def test_head_tree_change_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    write_stamp(repo, dist, stamp, verify_args=["--release"])
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "change")

    with pytest.raises(ReleaseArtifactError, match="Git tree"):
        validate_stamp(repo, dist, stamp)


def test_no_ff_merge_reuses_ancestor_when_tree_is_identical(tmp_path):
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    _git(repo, "switch", "-q", "-c", "feature")
    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(repo, "commit", "-q", "-m", "feature")
    verified_commit = _git(repo, "rev-parse", "HEAD")
    write_stamp(repo, dist, stamp, verify_args=["--release"])

    _git(repo, "switch", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "feature", "-m", "merge")
    result = validate_stamp(repo, dist, stamp)

    assert result["reuse"] == "ancestor-same-tree"
    assert result["verified_commit"] == verified_commit
    assert result["current_commit"] != verified_commit


def test_corrupt_or_old_stamp_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    stamp.parent.mkdir(parents=True)
    stamp.write_text("not json\n", encoding="utf-8")
    with pytest.raises(ReleaseArtifactError, match="损坏"):
        validate_stamp(repo, dist, stamp)

    stamp.write_text(json.dumps({"commit": _git(repo, "rev-parse", "HEAD")}), encoding="utf-8")
    with pytest.raises(ReleaseArtifactError, match="旧格式"):
        validate_stamp(repo, dist, stamp)


def test_dirty_worktree_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    write_stamp(repo, dist, stamp, verify_args=["--release"])
    (repo / "app.py").write_text("dirty\n", encoding="utf-8")

    with pytest.raises(ReleaseArtifactError, match="工作区不干净"):
        validate_stamp(repo, dist, stamp)


def test_assume_verified_failure_stops_before_npm_build(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "scripts").mkdir()
    shutil.copy2(ROOT / "scripts/deploy.sh", repo / "scripts/deploy.sh")
    shutil.copy2(ROOT / "scripts/release_artifact.py", repo / "scripts/release_artifact.py")
    venv_bin = repo / ".venv/bin"
    venv_bin.mkdir(parents=True)
    os.symlink(sys.executable, venv_bin / "python")

    marker = repo / "npm-called"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_npm = fake_bin / "npm"
    fake_npm.write_text(f"#!/usr/bin/env bash\ntouch '{marker}'\n", encoding="utf-8")
    fake_npm.chmod(0o755)
    env = os.environ.copy()
    env["FC_DEPLOY_HOST"] = "deploy@host.invalid"
    env["PATH"] = f"{fake_bin}:{env['PATH']}"

    result = subprocess.run(
        ["bash", "scripts/deploy.sh", "--assume-verified"],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "发布验证戳" in result.stderr
    assert "正式发布入口" in result.stderr and "--verbose" in result.stderr
    assert "release_verify" not in result.stderr
    assert not marker.exists()


def test_release_and_deploy_scripts_use_strict_artifact_flow():
    release = (ROOT / "scripts/release_verify.sh").read_text(encoding="utf-8")
    deploy = (ROOT / "scripts/deploy.sh").read_text(encoding="utf-8")

    assert '"$REPO_ROOT/scripts/verify_all.py" --release' in release
    assert '"$RELEASE_ARTIFACT" write' in release
    assert '"$RELEASE_ARTIFACT" verify' in release
    assert '"$RELEASE_ARTIFACT" verify' in deploy
    assert '"$REPO_ROOT/scripts/verify_all.py" --release' in deploy
    assert "已复用摘要校验通过的 dist,不重新 build" in deploy


def test_stamp_is_signed_and_tampering_is_rejected(tmp_path):
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    written = write_stamp(repo, dist, stamp, verify_args=["--release"])
    key = stamp.with_name(".release-stamp.key")
    assert key.is_file() and (key.stat().st_mode & 0o077) == 0
    assert len(written["mac"]) == 64

    tampered = dict(written, verify_args="--quick")
    stamp.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(ReleaseArtifactError, match="签名不符.*正式发布入口"):
        validate_stamp(repo, dist, stamp)


def test_handwritten_stamp_without_signature_is_rejected(tmp_path):
    """commit/tree 可由 git 取得、dist 摘要可由 digest 子命令取得 —— 缺签名照样拒。"""
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    forged = build_stamp(repo, dist, verify_args=["--release"])
    stamp.parent.mkdir(parents=True)
    stamp.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(ReleaseArtifactError, match="旧格式|签名"):
        validate_stamp(repo, dist, stamp)

    forged["mac"] = "0" * 64
    stamp.write_text(json.dumps(forged), encoding="utf-8")
    with pytest.raises(ReleaseArtifactError, match="签名密钥"):
        validate_stamp(repo, dist, stamp)


def test_expired_or_future_stamp_is_rejected(tmp_path):
    from datetime import timedelta

    from scripts.release_artifact import STAMP_MAX_AGE

    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    written = write_stamp(repo, dist, stamp, verify_args=["--release"])
    verified_at = datetime.fromisoformat(written["verified_at"])

    assert validate_stamp(repo, dist, stamp, now=verified_at + STAMP_MAX_AGE - timedelta(minutes=1))
    with pytest.raises(ReleaseArtifactError, match="过期.*正式发布入口"):
        validate_stamp(repo, dist, stamp, now=verified_at + STAMP_MAX_AGE + timedelta(minutes=1))
    with pytest.raises(ReleaseArtifactError, match="未来"):
        validate_stamp(repo, dist, stamp, now=verified_at - timedelta(hours=1))


def test_stamp_key_errors_are_actionable(tmp_path):
    repo = tmp_path / "repo"
    dist = _init_repo(repo)
    stamp = repo / "data/.release-verified.json"
    write_stamp(repo, dist, stamp, verify_args=["--release"])
    key = stamp.with_name(".release-stamp.key")

    key.write_text("not-a-hex-key\n", encoding="utf-8")
    with pytest.raises(ReleaseArtifactError, match="经授权移除损坏密钥后，从正式发布入口重新验证"):
        validate_stamp(repo, dist, stamp)

    key.unlink()
    key.mkdir()   # 读失败但并非「不存在」(权限 / 类型问题)时,不误报「找不到」
    with pytest.raises(ReleaseArtifactError, match="读取发布验证戳签名密钥失败"):
        validate_stamp(repo, dist, stamp)

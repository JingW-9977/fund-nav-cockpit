"""Read-only release tag guard contracts."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import release_tag_guard


ROOT = Path(__file__).resolve().parents[1]


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=True,
    ).stdout


def test_parse_remote_tags_deduplicates_annotated_dereference_and_filters_non_semver():
    output = "\n".join((
        "aaa refs/tags/v1.9.29",
        "bbb refs/tags/v1.9.29^{}",
        "ccc refs/tags/pre-v1.9.30",
        "ddd refs/tags/v1.10.0",
    ))

    refs = release_tag_guard._parse_release_tag_refs(output)
    assert sorted(refs, key=release_tag_guard._sort_key) == ["v1.9.29", "v1.10.0"]


def test_diff_base_uses_highest_reachable_version_before_head(tmp_path):
    repo = tmp_path
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "root")
    assert release_tag_guard.resolve_diff_base(repo, "main") is None
    _git(repo, "commit", "-q", "--allow-empty", "-m", "second")
    assert release_tag_guard.resolve_diff_base(repo, "main") == "HEAD~1"
    _git(repo, "tag", "-a", "v1.10.0", "-m", "release")
    assert release_tag_guard.resolve_diff_base(repo, "HEAD") == "HEAD~1"

    _git(repo, "switch", "-q", "-c", "other")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "unmerged")
    _git(repo, "tag", "v9.0.0")
    _git(repo, "switch", "-q", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "older patch")
    _git(repo, "tag", "v1.9.9")
    _git(repo, "tag", "v8.0.0-rc")
    _git(repo, "tag", "v7.01.0")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "candidate")
    expected = "refs/tags/v1.10.0"
    assert release_tag_guard.resolve_diff_base(repo, "main") == expected
    _git(repo, "tag", "-a", "v1.11.0", "-m", "current")
    _git(repo, "tag", "v1.11.1")
    head = _git(repo, "rev-parse", "HEAD").strip()
    for base in ("v1.11.0", "main", head):
        assert release_tag_guard.resolve_diff_base(repo, base) == expected
    assert release_tag_guard.resolve_diff_base(repo, "HEAD~1") == "HEAD~1"
    with pytest.raises(release_tag_guard.TagGuardError):
        release_tag_guard.resolve_diff_base(repo, "missing")


def test_exact_head_requires_one_annotated_semver_tag(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "tracked.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(
        repo,
        "-c", "user.name=Test",
        "-c", "user.email=test@example.invalid",
        "commit", "-q", "-m", "init",
    )

    with pytest.raises(release_tag_guard.TagGuardError, match="恰有一个"):
        release_tag_guard.exact_annotated_head_tag(repo)

    _git(repo, "tag", "v1.9.30")
    with pytest.raises(release_tag_guard.TagGuardError, match="lightweight"):
        release_tag_guard.exact_annotated_head_tag(repo)

    _git(repo, "tag", "-d", "v1.9.30")
    _git(
        repo,
        "-c", "user.name=Test",
        "-c", "user.email=test@example.invalid",
        "tag", "-a", "v1.9.30", "-m", "release",
    )
    assert release_tag_guard.exact_annotated_head_tag(repo) == "v1.9.30"


def test_remote_sync_guard_reports_missing_tag_then_passes_after_fetch(tmp_path):
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "--bare", "-q", str(remote))
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "tracked.txt").write_text("x\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(
        repo,
        "-c", "user.name=Test",
        "-c", "user.email=test@example.invalid",
        "commit", "-q", "-m", "init",
    )
    _git(repo, "remote", "add", "origin", str(remote))
    for tag in ("v1.9.28", "v1.9.29"):
        _git(
            repo,
            "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid",
            "tag", "-a", tag, "-m", tag,
        )
    _git(repo, "push", "-q", "origin", "v1.9.28", "v1.9.29")
    _git(repo, "tag", "-d", "v1.9.29")

    with pytest.raises(release_tag_guard.TagGuardError, match="v1.9.29"):
        release_tag_guard.check_remote_tags_complete(repo)

    _git(repo, "fetch", "-q", "origin", "--tags")
    assert release_tag_guard.check_remote_tags_complete(repo)[-1] == "v1.9.29"


def test_release_and_deploy_scripts_wire_both_read_only_guards():
    release_verify = (ROOT / "scripts/release_verify.sh").read_text(encoding="utf-8")
    deploy = (ROOT / "scripts/deploy.sh").read_text(encoding="utf-8")

    assert "release_tag_guard.py\" remote-sync" in release_verify
    assert "release_tag_guard.py\" exact-head" in deploy

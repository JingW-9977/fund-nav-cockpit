#!/usr/bin/env python3
"""Read-only release-tag preflight used by release_verify.sh and deploy.sh."""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path


_SEMVER_TAG = re.compile(r"^v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


class TagGuardError(RuntimeError):
    """Release refs are incomplete or the deployment target is not an exact tag."""


def _sort_key(tag: str) -> tuple[int, int, int]:
    match = _SEMVER_TAG.fullmatch(tag)
    return tuple(int(value) for value in match.groups()) if match else (-1, -1, -1)


def _parse_release_tag_refs(output: str) -> dict[str, str]:
    """Parse direct SemVer tag refs as ``tag -> object id`` (skip ``^{}`` lines)."""
    refs = {}
    for line in str(output or "").splitlines():
        fields = line.split()
        if len(fields) < 2 or not fields[1].startswith("refs/tags/"):
            continue
        if fields[1].endswith("^{}"):
            continue
        tag = fields[1][len("refs/tags/"):]
        if _SEMVER_TAG.fullmatch(tag):
            refs[tag] = fields[0]
    return refs


def _git(repo: Path, *args: str) -> str:
    cmd = [
        "git", "-c", f"safe.directory={repo}", "-C", str(repo), *args,
    ]
    completed = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown git error"
        raise TagGuardError(f"git {' '.join(args)} 失败:{detail}")
    return completed.stdout


def resolve_diff_base(repo: Path, base: str) -> str | None:
    """仅为空白检查选基线。比较起点已经是 HEAD 时回溯正式版本，根提交返回 None。"""
    base_commit = _git(repo, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()
    head, *parents = _git(repo, "rev-list", "--parents", "-1", "HEAD").split()
    if base_commit != head:
        return base
    if not parents:
        return None

    # 不用最近的任意标签或字典序。明确 refs/tags/ 并剥离附注标签，跳过 HEAD 上的所有别名。
    merged = _git(repo, "tag", "--merged", "HEAD", "--list", "v*").splitlines()
    versions = (tag for tag in merged if _SEMVER_TAG.fullmatch(tag))
    for tag in sorted(versions, key=_sort_key, reverse=True):
        ref = f"refs/tags/{tag}"
        if _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip() != head:
            return ref
    return "HEAD~1"


def check_remote_tags_complete(repo: Path, *, remote: str = "origin") -> list[str]:
    """Return remote SemVer tags, or fail when any is missing from local refs."""
    remote_refs = _parse_release_tag_refs(
        _git(repo, "ls-remote", "--tags", remote, "refs/tags/v*"),
    )
    remote_tags = sorted(remote_refs, key=_sort_key)
    if not remote_tags:
        raise TagGuardError(f"远端 {remote} 未返回任何 SemVer tag，拒绝发布")
    local_refs = _parse_release_tag_refs(
        _git(repo, "for-each-ref", "--format=%(objectname) %(refname)", "refs/tags/"),
    )
    missing = [tag for tag in remote_tags if tag not in local_refs]
    if missing:
        raise TagGuardError(
            "本地缺少远端 release tag:" + ", ".join(missing)
            + f"；先执行 git fetch {remote} --tags 后重跑",
        )
    mismatched = [tag for tag in remote_tags if local_refs[tag] != remote_refs[tag]]
    if mismatched:
        raise TagGuardError(
            "本地/远端 release tag 指向不一致:" + ", ".join(mismatched)
            + "；拒绝自动覆盖，请人工核验 refs",
        )
    return remote_tags


def exact_annotated_head_tag(repo: Path) -> str:
    """Return the unique SemVer tag on HEAD, requiring an annotated tag object."""
    tags = sorted(
        {
            tag.strip()
            for tag in _git(repo, "tag", "--points-at", "HEAD").splitlines()
            if _SEMVER_TAG.fullmatch(tag.strip())
        },
        key=_sort_key,
    )
    if len(tags) != 1:
        raise TagGuardError(
            "backend 部署要求 HEAD 恰有一个 vMAJOR.MINOR.PATCH release tag；"
            "先 git fetch origin --tags，再创建/检出本次 annotated tag",
        )
    tag = tags[0]
    if _git(repo, "cat-file", "-t", f"refs/tags/{tag}").strip() != "tag":
        raise TagGuardError(f"{tag} 是 lightweight tag；须按约定改用 annotated tag")
    return tag


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Fund Cockpit release tag read-only guard")
    parser.add_argument("command", choices=("remote-sync", "exact-head"))
    parser.add_argument("--repo", type=Path, default=Path.cwd())
    parser.add_argument("--remote", default="origin")
    args = parser.parse_args(argv)
    repo = args.repo.resolve()
    try:
        if args.command == "remote-sync":
            tags = check_remote_tags_complete(repo, remote=args.remote)
            print(f"release tags synced: {tags[-1]} ({len(tags)} total)")
        else:
            print(exact_annotated_head_tag(repo))
    except TagGuardError as exc:
        print(f"✗ release tag guard:{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

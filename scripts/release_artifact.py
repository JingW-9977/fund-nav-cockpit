#!/usr/bin/env python3
"""Create and validate release-verification metadata without contacting prod.

schema 2(2026-09 总分支 ①):验证戳带 HMAC-SHA256 签名与有效期。签名密钥是戳同目录下的
`.release-stamp.key`(首次 write 时随机生成、0600,位于 gitignored 的 data/);`verify` 只接受
由 `write` 签出、且在 STAMP_MAX_AGE 内的戳 —— 手写 JSON 或拿 `digest` 拼出来的戳会因缺签名 /
签名不符被拒,过期戳须重跑 release_verify。它防的是误用与手工拼戳,不防本机 root。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import secrets
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable


REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_VERSION = 2
STAMP_KEY_NAME = ".release-stamp.key"
STAMP_MAX_AGE = timedelta(hours=72)
_CLOCK_SKEW = timedelta(minutes=5)
_OBJECT_ID_RE = re.compile(r"^[0-9a-f]{40,64}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_REQUIRED_FIELDS = {
    "schema_version",
    "commit",
    "tree",
    "short_commit",
    "branch",
    "describe",
    "verify_mode",
    "verify_args",
    "dist_sha256",
    "verified_at",
    "mac",
}


class ReleaseArtifactError(RuntimeError):
    """The verification stamp or checked artifact is unsafe to reuse."""


def _git(repo: Path, *args: str, allowed_codes: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    command = ["git", "-c", f"safe.directory={repo}", "-C", str(repo), *args]
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    if completed.returncode not in allowed_codes:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown git error"
        raise ReleaseArtifactError(f"git {' '.join(args)} failed: {detail}")
    return completed


def _git_text(repo: Path, *args: str) -> str:
    return _git(repo, *args).stdout.strip()


def require_clean_worktree(repo: Path) -> None:
    dirty = _git_text(repo, "status", "--porcelain")
    if dirty:
        raise ReleaseArtifactError(f"工作区不干净，不能复用发布验证结果:\n{dirty}")


def git_commit(repo: Path) -> str:
    return _git_text(repo, "rev-parse", "HEAD")


def git_tree(repo: Path, revision: str = "HEAD") -> str:
    return _git_text(repo, "rev-parse", f"{revision}^{{tree}}")


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    result = _git(
        repo,
        "merge-base",
        "--is-ancestor",
        ancestor,
        descendant,
        allowed_codes=(0, 1),
    )
    return result.returncode == 0


def dist_sha256(dist_dir: Path) -> str:
    """Hash sorted relative paths and contents; ignore mtimes and traversal order."""
    if dist_dir.is_symlink():
        raise ReleaseArtifactError(f"frontend/dist 不允许符号链接:{dist_dir}")
    dist_dir = dist_dir.resolve()
    if not dist_dir.is_dir():
        raise ReleaseArtifactError(f"frontend/dist 不存在或不是目录:{dist_dir}")
    if not (dist_dir / "index.html").is_file():
        raise ReleaseArtifactError(f"frontend/dist 缺 index.html:{dist_dir}")

    files: list[tuple[str, Path]] = []
    for path in dist_dir.rglob("*"):
        if path.is_symlink():
            raise ReleaseArtifactError(f"frontend/dist 不允许符号链接:{path}")
        if path.is_file():
            files.append((path.relative_to(dist_dir).as_posix(), path))
        elif not path.is_dir():
            raise ReleaseArtifactError(f"frontend/dist 含不支持的文件类型:{path}")
    if not files:
        raise ReleaseArtifactError(f"frontend/dist 为空:{dist_dir}")

    digest = hashlib.sha256(b"fund-cockpit-dist-v1\0")
    for relative, path in sorted(files):
        relative_bytes = relative.encode("utf-8")
        content = path.read_bytes()
        digest.update(len(relative_bytes).to_bytes(8, "big"))
        digest.update(relative_bytes)
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _describe(repo: Path) -> str:
    result = _git(repo, "describe", "--tags", "--always", allowed_codes=(0, 128))
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    return git_commit(repo)[:7]


def build_stamp(
    repo: Path,
    dist_dir: Path,
    *,
    verify_args: Iterable[str],
    expected_commit: str | None = None,
    expected_tree: str | None = None,
    verified_at: datetime | None = None,
) -> dict[str, Any]:
    repo = repo.resolve()
    require_clean_worktree(repo)
    commit = git_commit(repo)
    tree = git_tree(repo)
    if expected_commit is not None and commit != expected_commit:
        raise ReleaseArtifactError(f"验证期间 HEAD 已变化: expected={expected_commit} current={commit}")
    if expected_tree is not None and tree != expected_tree:
        raise ReleaseArtifactError(f"验证期间 Git tree 已变化: expected={expected_tree} current={tree}")

    timestamp = verified_at or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    args_list = list(verify_args)
    return {
        "schema_version": SCHEMA_VERSION,
        "commit": commit,
        "tree": tree,
        "short_commit": _git_text(repo, "rev-parse", "--short", "HEAD"),
        "branch": _git_text(repo, "branch", "--show-current"),
        "describe": _describe(repo),
        "verify_mode": "release",
        "verify_args": shlex.join(args_list),
        "dist_sha256": dist_sha256(dist_dir),
        "verified_at": timestamp.astimezone(timezone.utc).isoformat(timespec="seconds"),
    }


def _stamp_key_path(stamp_path: Path) -> Path:
    return stamp_path.with_name(STAMP_KEY_NAME)


def _load_or_create_stamp_key(stamp_path: Path) -> bytes:
    key_path = _stamp_key_path(stamp_path)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return _read_stamp_key(stamp_path)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(secrets.token_hex(32) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return _read_stamp_key(stamp_path)


def _read_stamp_key(stamp_path: Path) -> bytes:
    key_path = _stamp_key_path(stamp_path)
    try:
        raw = key_path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise ReleaseArtifactError(f"找不到发布验证戳签名密钥:{key_path}(请重新运行 release_verify)") from exc
    except (OSError, UnicodeError) as exc:
        raise ReleaseArtifactError(f"读取发布验证戳签名密钥失败:{key_path}:{exc}(检查文件属主与权限)") from exc
    if not re.fullmatch(r"[0-9a-f]{64}", raw):
        raise ReleaseArtifactError(
            f"发布验证戳签名密钥格式非法:{key_path}(删除该文件后重新运行 release_verify,会自动重建)"
        )
    return bytes.fromhex(raw)


def _stamp_mac(key: bytes, payload: dict[str, Any]) -> str:
    body = {k: v for k, v in payload.items() if k != "mac"}
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()


def write_stamp(
    repo: Path,
    dist_dir: Path,
    stamp_path: Path,
    *,
    verify_args: Iterable[str],
    expected_commit: str | None = None,
    expected_tree: str | None = None,
) -> dict[str, Any]:
    """Atomically write a complete stamp after rechecking HEAD/tree/dist."""
    payload = build_stamp(
        repo,
        dist_dir,
        verify_args=verify_args,
        expected_commit=expected_commit,
        expected_tree=expected_tree,
    )
    stamp_path.parent.mkdir(parents=True, exist_ok=True)
    payload["mac"] = _stamp_mac(_load_or_create_stamp_key(stamp_path), payload)
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=stamp_path.parent,
            prefix=f".{stamp_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temp_name = handle.name
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, stamp_path)
        temp_name = None
    finally:
        if temp_name is not None:
            Path(temp_name).unlink(missing_ok=True)
    return payload


def load_stamp(stamp_path: Path) -> dict[str, Any]:
    if not stamp_path.is_file():
        raise ReleaseArtifactError(f"找不到发布验证戳:{stamp_path}")
    try:
        data = json.loads(stamp_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ReleaseArtifactError(f"发布验证戳损坏:{stamp_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ReleaseArtifactError("发布验证戳根节点必须是 JSON object")
    missing = sorted(_REQUIRED_FIELDS - data.keys())
    if missing:
        raise ReleaseArtifactError("发布验证戳为旧格式或字段不完整，缺:" + ", ".join(missing))
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ReleaseArtifactError(f"不支持的发布验证戳版本:{data.get('schema_version')!r}")
    if data.get("verify_mode") != "release":
        raise ReleaseArtifactError(f"验证模式不是 release:{data.get('verify_mode')!r}")
    if not isinstance(data.get("verify_args"), str) or not data["verify_args"]:
        raise ReleaseArtifactError("verify_args 必须是非空字符串")
    for key in ("commit", "tree"):
        if not isinstance(data.get(key), str) or not _OBJECT_ID_RE.fullmatch(data[key]):
            raise ReleaseArtifactError(f"发布验证戳 {key} 非法:{data.get(key)!r}")
    if not isinstance(data.get("dist_sha256"), str) or not _SHA256_RE.fullmatch(data["dist_sha256"]):
        raise ReleaseArtifactError("发布验证戳 dist_sha256 非法")
    for key in ("short_commit", "branch", "describe", "verified_at"):
        if not isinstance(data.get(key), str):
            raise ReleaseArtifactError(f"发布验证戳 {key} 必须是字符串")
    try:
        parsed_time = datetime.fromisoformat(data["verified_at"])
    except ValueError as exc:
        raise ReleaseArtifactError("发布验证戳 verified_at 不是 ISO 时间") from exc
    if parsed_time.tzinfo is None:
        raise ReleaseArtifactError("发布验证戳 verified_at 必须带时区")
    if not isinstance(data.get("mac"), str) or not _SHA256_RE.fullmatch(data["mac"]):
        raise ReleaseArtifactError("发布验证戳缺签名或签名格式非法(须由 release_artifact.py write 生成)")
    return data


def validate_stamp(
    repo: Path,
    dist_dir: Path,
    stamp_path: Path,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate signature, age, clean tree, ancestry, identical Git tree, and exact dist digest."""
    repo = repo.resolve()
    data = load_stamp(stamp_path)
    expected_mac = _stamp_mac(_read_stamp_key(stamp_path), data)
    if not hmac.compare_digest(expected_mac, data["mac"]):
        raise ReleaseArtifactError("发布验证戳签名不符(被改动或非 release_verify 生成),请重新运行 release_verify")
    current_time = now or datetime.now(timezone.utc)
    verified_at = datetime.fromisoformat(data["verified_at"])
    if verified_at - current_time > _CLOCK_SKEW:
        raise ReleaseArtifactError(f"发布验证戳时间在未来:{data['verified_at']}")
    if current_time - verified_at > STAMP_MAX_AGE:
        raise ReleaseArtifactError(
            f"发布验证戳已过期(验证于 {data['verified_at']},有效期 {STAMP_MAX_AGE}),请重新运行 release_verify",
        )
    require_clean_worktree(repo)

    current_commit = git_commit(repo)
    current_tree = git_tree(repo)
    stamped_commit = data["commit"]
    stamped_tree = data["tree"]
    if git_tree(repo, stamped_commit) != stamped_tree:
        raise ReleaseArtifactError("发布验证戳中的 commit/tree 关系不成立")
    if current_tree != stamped_tree:
        raise ReleaseArtifactError(
            f"当前 Git tree 与已验证 tree 不一致: stamp={stamped_tree} current={current_tree}",
        )

    if current_commit == stamped_commit:
        reuse = "exact-head"
    elif is_ancestor(repo, stamped_commit, current_commit):
        reuse = "ancestor-same-tree"
    else:
        raise ReleaseArtifactError(
            f"验证 commit 不是当前 HEAD 或其祖先: stamp={stamped_commit} HEAD={current_commit}",
        )

    current_dist = dist_sha256(dist_dir)
    if current_dist != data["dist_sha256"]:
        raise ReleaseArtifactError(
            f"frontend/dist 摘要不一致: stamp={data['dist_sha256']} current={current_dist}",
        )
    return {
        "reuse": reuse,
        "verified_commit": stamped_commit,
        "current_commit": current_commit,
        "tree": current_tree,
        "dist_sha256": current_dist,
        "verified_at": data["verified_at"],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Write or validate a release artifact stamp")
    subparsers = parser.add_subparsers(dest="command", required=True)

    digest = subparsers.add_parser("digest")
    digest.add_argument("--dist", type=Path, default=REPO_ROOT / "frontend/dist")

    write = subparsers.add_parser("write")
    write.add_argument("--repo", type=Path, default=REPO_ROOT)
    write.add_argument("--dist", type=Path, default=REPO_ROOT / "frontend/dist")
    write.add_argument("--stamp", type=Path, default=REPO_ROOT / "data/.release-verified.json")
    write.add_argument("--expected-commit")
    write.add_argument("--expected-tree")
    write.add_argument("--verify-arg", action="append", default=[])

    verify = subparsers.add_parser("verify")
    verify.add_argument("--repo", type=Path, default=REPO_ROOT)
    verify.add_argument("--dist", type=Path, default=REPO_ROOT / "frontend/dist")
    verify.add_argument("--stamp", type=Path, default=REPO_ROOT / "data/.release-verified.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "digest":
            print(dist_sha256(args.dist))
        elif args.command == "write":
            payload = write_stamp(
                args.repo,
                args.dist,
                args.stamp,
                verify_args=args.verify_arg,
                expected_commit=args.expected_commit,
                expected_tree=args.expected_tree,
            )
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            result = validate_stamp(args.repo, args.dist, args.stamp)
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except ReleaseArtifactError as exc:
        print(f"✗ release artifact:{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

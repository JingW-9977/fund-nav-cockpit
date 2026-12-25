#!/usr/bin/env python3
"""Classify repository changes for local verification and GitHub Actions.

Known paths are mapped to backend/frontend/tooling buckets. Anything that
cannot be classified safely sets ``full=True`` so callers run the complete gate.
Local collection includes committed ``base...HEAD`` changes plus staged,
unstaged, and non-ignored untracked files.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import Iterable


REPO_ROOT = Path(__file__).resolve().parents[1]

_API_FRONTEND_CONTRACTS = {
    "web/schemas.py",
    "web/auth.py",
    "web/fund_ops.py",
    "web/services/fund_service.py",
    "web/services/daily_pnl_service.py",
    "web/services/portfolio_returns_service.py",
    "web/services/earnings_service.py",
    "web/services/api_service.py",
}
_TOOLING_FILES = {
    "scripts/change_scope.py",
    "scripts/verify_all.py",
    "scripts/release_verify.sh",
    "scripts/release_tag_guard.py",
    "scripts/release_artifact.py",
    "scripts/deploy.sh",
}
_FRONTEND_TOOLING_FILES = {
    "frontend/package.json",
    "frontend/package-lock.json",
    "frontend/playwright.config.ts",
    "frontend/tsconfig.json",
    "frontend/vite.config.ts",
    "frontend/vitest.config.ts",
}
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:/")


class ChangeScopeError(RuntimeError):
    """Git could not provide a trustworthy change set."""


@dataclass(frozen=True)
class ChangeScope:
    backend: bool
    frontend: bool
    tooling: bool
    docs_only: bool
    has_changes: bool
    full: bool
    paths: tuple[str, ...]
    unknown_paths: tuple[str, ...]
    error: str | None = None

    @classmethod
    def force_full(cls, *, error: str | None = None) -> "ChangeScope":
        """Return the conservative all-buckets result used on uncertainty."""
        return cls(
            backend=True,
            frontend=True,
            tooling=True,
            docs_only=False,
            has_changes=True,
            full=True,
            paths=(),
            unknown_paths=(),
            error=error,
        )

    def github_outputs(self) -> dict[str, str]:
        """Return stable lower-case values for ``GITHUB_OUTPUT``."""
        values = {
            "backend": self.backend,
            "frontend": self.frontend,
            "tooling": self.tooling,
            "docs_only": self.docs_only,
            "has_changes": self.has_changes,
            "full": self.full,
        }
        return {key: str(value).lower() for key, value in values.items()}


def _normalise_path(raw_path: str) -> str | None:
    value = str(raw_path or "").strip().replace("\\", "/")
    while value.startswith("./"):
        value = value[2:]
    if not value:
        return None
    if value.startswith("/") or _WINDOWS_DRIVE_RE.match(value):
        return value
    path = PurePosixPath(value)
    if any(part in {"", ".", ".."} for part in path.parts):
        return value
    return path.as_posix()


# 只放行明确不参与运行、构建或测试的说明文件，不按 README 文件名泛化。
_DOC_READMES = {"frontend/README.md", "scripts/nginx/README.md"}


def _is_docs_path(path: str) -> bool:
    return path in _DOC_READMES or (
        (path.startswith("docs/") or "/" not in path) and path.lower().endswith(".md")
    )


def _classify_one(path: str) -> tuple[bool, bool, bool, bool]:
    """Return backend, frontend, tooling, recognised for one path."""
    if _is_docs_path(path):
        return False, False, False, True

    backend = False
    frontend = False
    tooling = False

    if path.startswith("docs/"):
        # 计划数据、配置与脚本都可能改变行为，保守覆盖两端。
        tooling = True

    if path.startswith(("core/", "web/", "tests/")):
        backend = True
    if path in {"run_server.py", "requirements.txt", "requirements.lock",
                "requirements.prod-pins.txt", ".python-version", "pyproject.toml"}:
        backend = True

    if path.startswith("frontend/"):
        frontend = True
    # 前端源码目录里的配置也由后端顾问文案契约扫描，避免在这里重复维护顾问路径匹配规则。
    if path.startswith("frontend/src/") and path.endswith((".json", ".py")):
        backend = True
    if path.startswith("web/routes/") or path in _API_FRONTEND_CONTRACTS:
        frontend = True

    if path.startswith(".github/workflows/") or path in _TOOLING_FILES:
        tooling = True
    if path.startswith("frontend/scripts/") or path in _FRONTEND_TOOLING_FILES:
        tooling = True

    if path.startswith("scripts/") and path.endswith(".py"):
        if path not in _TOOLING_FILES:
            backend = True

    recognised = backend or frontend or tooling
    return backend, frontend, tooling, recognised


def classify_paths(paths: Iterable[str]) -> ChangeScope:
    """Classify normalized repository-relative paths conservatively."""
    normalized = sorted({path for raw in paths if (path := _normalise_path(raw))})
    if not normalized:
        return ChangeScope(
            backend=False,
            frontend=False,
            tooling=False,
            docs_only=False,
            has_changes=False,
            full=False,
            paths=(),
            unknown_paths=(),
        )

    backend = frontend = tooling = False
    all_docs = True
    unknown: list[str] = []
    for path in normalized:
        one_backend, one_frontend, one_tooling, recognised = _classify_one(path)
        backend = backend or one_backend
        frontend = frontend or one_frontend
        tooling = tooling or one_tooling
        all_docs = all_docs and _is_docs_path(path)
        if not recognised:
            unknown.append(path)

    return ChangeScope(
        backend=backend,
        frontend=frontend,
        tooling=tooling,
        docs_only=all_docs,
        has_changes=True,
        full=bool(unknown),
        paths=tuple(normalized),
        unknown_paths=tuple(unknown),
    )


def _git(repo: Path, *args: str) -> str:
    command = ["git", "-c", f"safe.directory={repo}", "-C", str(repo), *args]
    completed = subprocess.run(command, text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "unknown git error"
        raise ChangeScopeError(f"git {' '.join(args)} failed: {detail}")
    return completed.stdout


def _name_lines(output: str) -> set[str]:
    return {line for line in output.splitlines() if line.strip()}


def collect_changed_paths(
    repo: Path,
    *,
    base: str = "main",
    head: str = "HEAD",
    committed_only: bool = False,
) -> tuple[str, ...]:
    """Collect the complete candidate change set relative to ``base``."""
    repo = repo.resolve()
    # Disable rename folding so both the deleted source and added destination
    # participate in classification (for example core/x.py -> docs/x.md must
    # still run backend checks instead of becoming docs-only).
    paths = _name_lines(
        _git(repo, "diff", "--no-renames", "--name-only", f"{base}...{head}", "--"),
    )
    if not committed_only:
        paths.update(
            _name_lines(_git(repo, "diff", "--no-renames", "--cached", "--name-only", "--")),
        )
        paths.update(_name_lines(_git(repo, "diff", "--no-renames", "--name-only", "--")))
        paths.update(_name_lines(_git(repo, "ls-files", "--others", "--exclude-standard")))
    return tuple(sorted(paths))


def detect_scope(
    repo: Path,
    *,
    base: str = "main",
    head: str = "HEAD",
    committed_only: bool = False,
) -> ChangeScope:
    """Collect and classify changes, falling back to full verification on error."""
    try:
        return classify_paths(
            collect_changed_paths(repo, base=base, head=head, committed_only=committed_only),
        )
    except (ChangeScopeError, OSError) as exc:
        return ChangeScope.force_full(error=str(exc))


def _write_github_output(path: Path, scope: ChangeScope) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for key, value in scope.github_outputs().items():
            handle.write(f"{key}={value}\n")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Classify Fund Cockpit changed paths")
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--base", default="main")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--committed-only", action="store_true")
    parser.add_argument("--path", action="append", dest="paths", help="classify an explicit path")
    parser.add_argument("--full", action="store_true", help="force every validation bucket")
    parser.add_argument("--github-output", type=Path, help="append booleans to this GITHUB_OUTPUT file")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.full and args.paths:
        raise SystemExit("--full and --path cannot be combined")
    if args.full:
        scope = ChangeScope.force_full()
    elif args.paths is not None:
        scope = classify_paths(args.paths)
    else:
        scope = detect_scope(
            args.repo,
            base=args.base,
            head=args.head,
            committed_only=args.committed_only,
        )

    if args.github_output:
        _write_github_output(args.github_output, scope)
    print(json.dumps(asdict(scope), ensure_ascii=False, indent=2))
    if scope.error:
        print(f"warning: {scope.error}; falling back to full validation", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

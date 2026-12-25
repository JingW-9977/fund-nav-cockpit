"""Change-scope classification and Git collection contracts."""
from __future__ import annotations

import subprocess
from pathlib import Path

from scripts.change_scope import classify_paths, collect_changed_paths, detect_scope


ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        text=True,
        capture_output=True,
        check=True,
    ).stdout


def _init_repo(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-q", "-m", "base")


def test_docs_only_covers_todo_changelog_and_root_markdown():
    scope = classify_paths(["docs/LOGIC.md", "docs/DATA.md", "README.md"])

    assert scope.docs_only is True
    assert scope.has_changes is True
    assert not any((scope.backend, scope.frontend, scope.tooling, scope.full))


def test_only_allowlisted_subdirectory_readmes_skip_code_checks():
    for path in ("frontend/README.md", "scripts/nginx/README.md"):
        scope = classify_paths([path, "CONTRIBUTING.md"])
        assert scope.docs_only and scope.has_changes, path
        assert not any((scope.backend, scope.frontend, scope.tooling, scope.full)), path
        assert scope.github_outputs()["docs_only"] == "true"

    for folder in ("core", "web", "tests", "frontend/src", "frontend/e2e", "frontend/scripts"):
        for name in ("README.md", "notes.md", "nested/README.md"):
            path = f"{folder}/{name}"
            scope = classify_paths([path])
            assert not scope.docs_only, path
            assert (scope.backend if folder in {"core", "web", "tests"} else scope.frontend), path
            if folder == "frontend/scripts":
                assert scope.tooling, path

    for path in ("frontend/guide.md", "frontend/other/README.md", "scripts/nginx/notes.md",
                 "scripts/nginx/sub/README.md", "other/README.md", ".github/workflows/README.md"):
        scope = classify_paths([path])
        assert not scope.docs_only and (scope.frontend or scope.tooling or scope.full), path


def test_readme_does_not_suppress_mixed_checks_or_add_spurious_frontend_checks():
    scope = classify_paths(["frontend/README.md", "core/money.py"])
    assert scope.backend and not scope.frontend and not scope.docs_only
    advisor = classify_paths(["frontend/README.md", "frontend/src/advisor/copy.json"])
    assert advisor.backend and advisor.frontend and not advisor.docs_only
    plan = classify_paths(["scripts/nginx/README.md", "docs/plan.json"])
    assert plan.tooling and not plan.docs_only


def test_backend_and_frontend_paths_are_independent():
    backend = classify_paths(["core/money.py"])
    frontend = classify_paths(["frontend/src/App.tsx"])

    assert backend.backend is True and backend.frontend is False
    assert frontend.frontend is True and frontend.backend is False
    assert backend.docs_only is False and frontend.docs_only is False


def test_frontend_advisor_config_alone_runs_the_backend_copy_contract():
    for path in ("frontend/src/Advisor.json", "frontend/src/rebalance/copy.json", "frontend/src/顾问/settings.json"):
        scope = classify_paths([path])
        assert scope.backend and scope.frontend, path
        assert scope.github_outputs()["backend"] == "true"


def test_api_contract_paths_trigger_backend_and_frontend():
    for path in (
        "web/routes/api_routes.py", "web/schemas.py", "web/services/api_service.py",
        "web/auth.py", "web/fund_ops.py", "web/services/fund_service.py",
        "web/services/earnings_service.py", "web/services/portfolio_returns_service.py",
        "web/services/daily_pnl_service.py",
    ):
        scope = classify_paths([path])
        assert scope.backend is True, path
        assert scope.frontend is True, path


def test_tooling_and_frontend_build_scripts_are_not_docs_only():
    workflow = classify_paths([".github/workflows/ci.yml"])
    frontend_tool = classify_paths(["frontend/scripts/verify.mjs"])
    deploy_script = classify_paths(["scripts/deploy.sh"])

    assert workflow.tooling is True and workflow.docs_only is False
    assert frontend_tool.tooling is True and frontend_tool.frontend is True
    assert deploy_script.tooling is True and deploy_script.unknown_paths == ()


def test_mixed_changes_union_buckets_and_clear_docs_only():
    scope = classify_paths(["docs/README.md", "core/data.py", "frontend/src/main.tsx"])

    assert scope.backend is True
    assert scope.frontend is True
    assert scope.docs_only is False
    assert scope.full is False


def test_empty_change_set_is_a_safe_noop():
    scope = classify_paths([])

    assert scope.has_changes is False
    assert scope.docs_only is False
    assert scope.full is False


def test_windows_paths_are_normalized_before_classification():
    scope = classify_paths([r"frontend\src\App.tsx", r"web\schemas.py"])

    assert scope.paths == ("frontend/src/App.tsx", "web/schemas.py")
    assert scope.backend is True and scope.frontend is True


def test_unknown_or_absolute_paths_force_full_validation():
    scope = classify_paths(["unmapped/config.toml", "/tmp/outside.py"])

    assert scope.full is True
    assert scope.unknown_paths == ("/tmp/outside.py", "unmapped/config.toml")


def test_collect_changed_paths_unions_committed_staged_unstaged_and_untracked(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    _git(repo, "switch", "-q", "-c", "feature")

    (repo / "core").mkdir()
    (repo / "core" / "new.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "core/new.py")
    _git(repo, "commit", "-q", "-m", "backend")

    (repo / "frontend" / "src").mkdir(parents=True)
    (repo / "frontend" / "src" / "new.ts").write_text("export {}\n", encoding="utf-8")
    _git(repo, "add", "frontend/src/new.ts")
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    (repo / "notes").mkdir(parents=True)
    (repo / "notes" / "new.json").write_text("{}\n", encoding="utf-8")

    paths = collect_changed_paths(repo, base="main")

    assert paths == (
        "README.md",
        "core/new.py",
        "frontend/src/new.ts",
        "notes/new.json",
    )


def test_git_failure_falls_back_to_every_bucket(tmp_path):
    scope = detect_scope(tmp_path / "missing", base="main")

    assert scope.full is True
    assert all((scope.backend, scope.frontend, scope.tooling, scope.has_changes))
    assert scope.error


def test_rename_keeps_old_and_new_paths_for_safe_classification(tmp_path):
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "core").mkdir()
    (repo / "core/value.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "core/value.py")
    _git(repo, "commit", "-q", "-m", "backend")
    _git(repo, "switch", "-q", "-c", "rename")
    (repo / "docs").mkdir()
    _git(repo, "mv", "core/value.py", "docs/value.md")
    _git(repo, "commit", "-q", "-m", "rename")

    paths = collect_changed_paths(repo, base="main")
    scope = classify_paths(paths)

    assert paths == ("core/value.py", "docs/value.md")
    assert scope.backend is True
    assert scope.docs_only is False


def test_ci_checks_main_pull_requests_and_pushes_and_avoids_duplicate_typecheck():
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")

    assert "pull_request:\n    branches: [main]" in ci
    assert "push:\n    branches: [main]" in ci
    assert "pull_request_target:" not in ci
    assert "PR_BASE_SHA: ${{ github.event.pull_request.base.sha }}" in ci
    assert 'BASE="$PR_BASE_SHA"' in ci
    assert "BEFORE_SHA: ${{ github.event.pull_request.base.sha || github.event.before }}" in ci
    assert "workflow_dispatch:" in ci
    assert "permissions:\n  contents: read" in ci
    # 取消 + before...sha 会让前一次推送永不被验证;范围基线取 main 最近一次成功运行。
    assert "cancel-in-progress: true" not in ci
    assert "--event push --status success" in ci
    assert '--base "$BEFORE_SHA"' not in ci

    assert ci.count("pip install --require-hashes -r requirements.lock") == 1
    assert [line.strip() for line in ci.splitlines() if line.strip().startswith("run: pytest ")] == [
        "run: pytest tests/ -n auto --dist loadfile -q",
    ]
    assert "pytest tests/ -x" not in ci
    assert ci.count("timeout-minutes:") == ci.count("runs-on: ubuntu-latest")
    assert "run: npm run typecheck" in ci
    assert "run: npm run build:bundle" in ci
    assert "run: npm run build\n" not in ci
    assert "python -m bandit -r web core scripts" in ci


def test_dependency_lock_files_trigger_backend():
    for path in ("requirements.lock", "requirements.prod-pins.txt", ".python-version"):
        scope = classify_paths([path])
        assert scope.backend is True and scope.full is False, path


def test_docs_scripts_and_plans_require_code_checks():
    for path in ("docs/tasks/apply.py", "docs/tasks/run.sh", "docs/plan.json", "docs/config.yaml"):
        scope = classify_paths(["docs/notes.md", path])
        assert scope.tooling and not scope.docs_only

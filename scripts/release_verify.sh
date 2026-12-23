#!/usr/bin/env bash
# Release gate: verify current clean HEAD before tagging.
#
# Usage:
#   bash scripts/release_verify.sh          # complete release gate + verified dist stamp
#   bash scripts/release_verify.sh --verbose  # stream each check in full
#   bash scripts/release_verify.sh --lint   # compatibility alias; release mode always includes lint

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_PY="$REPO_ROOT/.venv/bin/python"
STAMP="$REPO_ROOT/data/.release-verified.json"
RELEASE_ARTIFACT="$REPO_ROOT/scripts/release_artifact.py"

verbose=0
stage() {
  local name="$1" start=$SECONDS output rc
  shift
  if (( verbose )); then
    printf '\n=== %s ===\n' "$name"
    "$@"
  elif output=$("$@" 2>&1); then
    printf 'OK %s %ss\n' "$name" "$((SECONDS-start))"
  else
    rc=$?
    printf '%s\nFAIL %s %ss (退出码 %s)，修复上方错误后重试，可加 --verbose 查看详情。\n' \
      "$output" "$name" "$((SECONDS-start))" "$rc" >&2
    return "$rc"
  fi
}

require_clean_tree() {
  local dirty
  dirty="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" status --porcelain)" || return $?
  if [ -n "$dirty" ]; then
    echo "✗ 工作区不干净,不能写发布验证戳。先提交或清理这些改动:" >&2
    printf '%s\n' "$dirty" >&2
    exit 1
  fi
}

if [ ! -x "$VENV_PY" ]; then
  echo "✗ 找不到 venv python:$VENV_PY" >&2
  exit 2
fi

for arg in "$@"; do
  case "$arg" in
    --verbose) verbose=1 ;;
    --lint) : ;;  # --release already includes Ruff + Bandit; retained for command compatibility
    -h|--help)
      grep -E '^#( |!)' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "✗ 未知参数:$arg(支持 --verbose / --lint / --help)" >&2
      exit 2
      ;;
  esac
done

# 远端标签检查前先排除本机环境问题。通过时静默；正式验证前仍可发现刚启动的服务。
"$VENV_PY" "$REPO_ROOT/scripts/verify_all.py" --release-preflight
stage "clean tree (start)" require_clean_tree
stage "remote release tags" "$VENV_PY" "$REPO_ROOT/scripts/release_tag_guard.py" remote-sync --repo "$REPO_ROOT"
HEAD="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" rev-parse HEAD)"
TREE="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" rev-parse 'HEAD^{tree}')"
if (( verbose )); then
  git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" status --short --branch
  echo "commit: $HEAD tree: $TREE"
  set -- --verbose
else
  set --
fi
"$VENV_PY" "$REPO_ROOT/scripts/verify_all.py" --release "$@"

stage "clean tree (final)" require_clean_tree
stage "write verified release artifact" "$VENV_PY" "$RELEASE_ARTIFACT" write \
  --repo "$REPO_ROOT" \
  --dist "$REPO_ROOT/frontend/dist" \
  --stamp "$STAMP" \
  --expected-commit "$HEAD" \
  --expected-tree "$TREE" \
  --verify-arg=--release

stage "verify release artifact" "$VENV_PY" "$RELEASE_ARTIFACT" verify \
  --repo "$REPO_ROOT" \
  --dist "$REPO_ROOT/frontend/dist" \
  --stamp "$STAMP"

if (( verbose )); then
  echo "  stamp: $STAMP"
fi

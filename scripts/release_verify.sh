#!/usr/bin/env bash
# Release gate: verify current clean HEAD before tagging.
#
# Usage:
#   bash scripts/release_verify.sh          # complete release gate + verified dist stamp
#   bash scripts/release_verify.sh --lint   # compatibility alias; release mode always includes lint

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
VENV_PY="$REPO_ROOT/.venv/bin/python"
STAMP="$REPO_ROOT/data/.release-verified.json"
NODE_COPYFILE_POLYFILL="$REPO_ROOT/scripts/node-copyfile-polyfill.cjs"
RELEASE_ARTIFACT="$REPO_ROOT/scripts/release_artifact.py"

say() { printf '\n=== %s ===\n' "$1"; }

enable_node_copyfile_polyfill() {
  [ -f "$NODE_COPYFILE_POLYFILL" ] || return 0
  case " ${NODE_OPTIONS:-} " in
    *"--require=$NODE_COPYFILE_POLYFILL"*|*"--require $NODE_COPYFILE_POLYFILL"*) return 0 ;;
  esac
  export NODE_OPTIONS="${NODE_OPTIONS:+$NODE_OPTIONS }--require=$NODE_COPYFILE_POLYFILL"
}

require_clean_tree() {
  local dirty
  dirty="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" status --porcelain)"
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
    --lint) : ;;  # --release already includes Ruff + Bandit; retained for command compatibility
    -h|--help)
      grep -E '^#( |!)' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "✗ 未知参数:$arg(支持 --lint / --help)" >&2
      exit 2
      ;;
  esac
done

# 远端标签检查前先排除本机环境问题。通过时静默；正式验证前仍可发现刚启动的服务。
"$VENV_PY" "$REPO_ROOT/scripts/verify_all.py" --release-preflight
enable_node_copyfile_polyfill

say "release verify target"
git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" status --short --branch
require_clean_tree
say "remote release tags"
"$VENV_PY" "$REPO_ROOT/scripts/release_tag_guard.py" remote-sync --repo "$REPO_ROOT"
HEAD="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" rev-parse HEAD)"
TREE="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" rev-parse 'HEAD^{tree}')"
SHORT="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" rev-parse --short HEAD)"
BRANCH="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" branch --show-current)"
DESCRIBE="$(git -c safe.directory="$REPO_ROOT" -C "$REPO_ROOT" describe --tags --always 2>/dev/null || printf '%s' "$SHORT")"
echo "  commit:   $SHORT"
echo "  tree:     $TREE"
echo "  describe: $DESCRIBE"
echo "  branch:   ${BRANCH:-<detached>}"

say "verify_all"
"$VENV_PY" "$REPO_ROOT/scripts/verify_all.py" --release

say "final clean tree check"
require_clean_tree

say "write verified release artifact"
"$VENV_PY" "$RELEASE_ARTIFACT" write \
  --repo "$REPO_ROOT" \
  --dist "$REPO_ROOT/frontend/dist" \
  --stamp "$STAMP" \
  --expected-commit "$HEAD" \
  --expected-tree "$TREE" \
  --verify-arg=--release

say "read back verified release artifact"
"$VENV_PY" "$RELEASE_ARTIFACT" verify \
  --repo "$REPO_ROOT" \
  --dist "$REPO_ROOT/frontend/dist" \
  --stamp "$STAMP"

say "release verify done"
echo "  stamp: $STAMP"
echo "  next:  git tag -a <version> -m '<message>' && git push origin HEAD <version>"
echo "         bash scripts/deploy.sh --backend --assume-verified"

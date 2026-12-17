#!/usr/bin/env bash
# Collect session git changes for retrospective documentation improvement.
# Writes a structured summary to $(git rev-parse --git-dir)/self-improve/pending.md.
set -euo pipefail

REPO_PATH="${PWD}"

# Ensure we are inside a git repository.
git -C "$REPO_PATH" rev-parse --git-dir >/dev/null 2>&1 || exit 0

# Resolve the remote tracking base branch via fallback chain.
BASE=""
# 1. Try origin first.
BASE=$(git -C "$REPO_PATH" symbolic-ref refs/remotes/origin/HEAD 2>/dev/null \
  | sed 's|^refs/remotes/||') || true
# 2. If origin has no HEAD, try other remotes.
if [ -z "$BASE" ]; then
  BASE=$(git -C "$REPO_PATH" remote 2>/dev/null | while read -r r; do
    git -C "$REPO_PATH" symbolic-ref "refs/remotes/$r/HEAD" 2>/dev/null && break
  done | head -1 | sed 's|^refs/remotes/||') || true
fi

# Validate that BASE exists; skip committed-diff checks if not.
BASE_VALID=false
if [ -n "$BASE" ]; then
  git -C "$REPO_PATH" rev-parse --verify --quiet "$BASE" >/dev/null 2>&1 && BASE_VALID=true
fi

# Check ALL change sources before deciding to exit.
HAS_CHANGES=false
if [ "$BASE_VALID" = true ]; then
  git -C "$REPO_PATH" diff --quiet "${BASE}...HEAD" 2>/dev/null || HAS_CHANGES=true
fi
git -C "$REPO_PATH" diff --quiet HEAD 2>/dev/null || HAS_CHANGES=true
git -C "$REPO_PATH" diff --cached --quiet 2>/dev/null || HAS_CHANGES=true
if [ -n "$(git -C "$REPO_PATH" ls-files --others --exclude-standard 2>/dev/null)" ]; then
  HAS_CHANGES=true
fi

if [ "$HAS_CHANGES" = false ]; then
  exit 0
fi

# Write feedback into the git directory (invisible to the worktree).
GIT_DIR=$(git -C "$REPO_PATH" rev-parse --git-dir)
OUTPUT_DIR="${GIT_DIR}/self-improve"
mkdir -p "$OUTPUT_DIR"
OUTPUT="${OUTPUT_DIR}/pending.md"

{
  echo "# Self-Improve Feedback"
  echo ""
  echo "**Timestamp:** $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
  echo "**Base branch:** ${BASE:-"(none)"}"
  echo ""
  echo "## Changed files"
  echo '```'
  if [ "$BASE_VALID" = true ]; then
    git -C "$REPO_PATH" diff --name-only "${BASE}...HEAD" 2>/dev/null || true
  else
    echo "(base branch not available)"
  fi
  echo '```'
  echo ""
  echo "## Diff summary"
  echo '```'
  if [ "$BASE_VALID" = true ]; then
    git -C "$REPO_PATH" diff --stat "${BASE}...HEAD" 2>/dev/null || true
  else
    echo "(base branch not available)"
  fi
  echo '```'
  echo ""
  echo "## Working-tree changes"
  echo '```'
  git -C "$REPO_PATH" diff --stat HEAD 2>/dev/null || echo "(none)"
  echo '```'
  echo ""
  echo "## Staged changes"
  echo '```'
  git -C "$REPO_PATH" diff --cached --stat 2>/dev/null || echo "(none)"
  echo '```'
  echo ""
  echo "## Untracked files"
  echo '```'
  git -C "$REPO_PATH" ls-files --others --exclude-standard 2>/dev/null || echo "(none)"
  echo '```'
} > "$OUTPUT"

exit 0

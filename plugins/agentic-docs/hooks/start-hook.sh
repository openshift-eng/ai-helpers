#!/usr/bin/env bash
# Surface self-improvement feedback collected by the SessionEnd hook.
set -euo pipefail

GIT_DIR=$(git rev-parse --git-dir 2>/dev/null) || exit 0
PENDING="${GIT_DIR}/self-improve/pending.md"

[ -f "$PENDING" ] || exit 0

# Claim the pending file atomically to avoid races with concurrent sessions.
CLAIMED="${GIT_DIR}/self-improve/pending.$$.md"
mv "$PENDING" "$CLAIMED" 2>/dev/null || exit 0

echo "--- Self-Improvement Feedback Available ---"
echo ""
cat "$CLAIMED"
echo ""
echo "Review the above session changes and suggest improvements to AGENTS.md"
echo "and ai-docs/ if applicable. Delete the feedback file after processing:"
echo "  rm \"${CLAIMED}\""

exit 0

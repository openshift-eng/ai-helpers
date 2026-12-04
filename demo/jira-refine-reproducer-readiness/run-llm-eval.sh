#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
harness=${AGENT_EVAL_HARNESS:-}

if [[ -z "$harness" || ! -f "$harness/.claude-plugin/plugin.json" ]]; then
    echo "WARNING: AGENT_EVAL_HARNESS must point to a checked-out Agent Eval Harness." >&2
    echo "Example: export AGENT_EVAL_HARNESS=/path/to/agent-eval-harness" >&2
    exit 2
fi

cd "$repo_root"
exec claude \
    --plugin-dir "$harness" \
    --plugin-dir "$repo_root/plugins/openshift-developer" \
    --plugin-dir "$repo_root/plugins/jira" \
    --model gpt-6.1-sol \
    --permission-mode manual \
    -p "/eval-run --config plugins/openshift-developer/evals/eval-jira-refine.yaml --model gpt-6.1-sol --effort high"

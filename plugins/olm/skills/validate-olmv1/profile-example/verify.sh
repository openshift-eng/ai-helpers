#!/bin/bash
# Operator-specific functional check. Exit 0 = healthy.
# Runs after install/reinstall/upgrade/migration with PROFILE_PHASE set.
set -euo pipefail

# Sample workload survival bookkeeping (see README.md):
#   if [[ ${PROFILE_PHASE:-} == pre-upgrade ]]; then
#       ...create a workload, write its name to "${PROFILE_STATE_DIR}/workload"...
#   elif [[ ${PROFILE_PHASE:-} == post-upgrade ]]; then
#       ...read the name and assert it is still running...
#   fi

# Replace with the real operand readiness condition.
oc wait sample/cluster -n sample-system --for=condition=Ready --timeout=300s

#!/usr/bin/env bash
set -euo pipefail

repo_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
demo_dir="$repo_root/demo/jira-refine-reproducer-readiness"
case_dir="$repo_root/plugins/openshift-developer/evals/cases/jira-refine/case-003"

python3 - "$demo_dir" "$case_dir" <<'PY'
import json
import sys
from pathlib import Path

try:
    import yaml
except ImportError as exc:
    raise SystemExit(f"Missing dependency: {exc}. Install PyYAML to run the demo.")

demo_dir = Path(sys.argv[1])
case_dir = Path(sys.argv[2])

fixture = json.loads((case_dir / "jira-fixture.json").read_text())
annotations = yaml.safe_load((case_dir / "annotations.yaml").read_text())
before = json.loads((demo_dir / "pre-merge-output.json").read_text())
after = json.loads((demo_dir / "post-merge-output.json").read_text())

issue = fixture["issues"][annotations["issue_key"]]
assert issue["key"] == annotations["issue_key"]
assert issue["versions"] == ["4.22"]
assert annotations["expected_disposition"] == "NEEDS_INFO"
assert annotations["expected_reproducer_readiness"] == "PARTIAL"
assert before["disposition"] == "NEEDS_INFO"
assert after["disposition"] == "NEEDS_INFO"
assert after["reproducer_readiness"]["status"] == "PARTIAL"
assert after["reproducer_readiness"]["missing_evidence"]
assert after["reproducer_readiness"]["diagnostics"]

print("Jira Refine Reproducer Readiness Demo")
print("=====================================")
print(f"Issue: {annotations['issue_key']}")
print(f"Expected disposition: {annotations['expected_disposition']}")
print(f"Expected readiness: {annotations['expected_reproducer_readiness']}")
print("\nPre-merge output:")
print(json.dumps(before, indent=2))
print("\nPost-merge output:")
print(json.dumps(after, indent=2))
print("\nContract validation: PASSED")
PY

if command -v eval-run >/dev/null 2>&1; then
    echo
    echo "Full eval harness detected. Run the command from README.md when ready."
else
    echo
    echo "Full eval harness not installed; contract demo completed successfully."
fi

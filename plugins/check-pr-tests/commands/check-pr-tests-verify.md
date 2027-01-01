---
name: check-pr-tests:check-pr-tests-verify
description: Verify that each set of commits in a GitHub PR has sufficient, passing test coverage
argument-hint: <pr-url | jira-id> [--execute | --dry-run]
---

## Name

check-pr-tests:check-pr-tests-verify

## Synopsis

```
/check-pr-tests:check-pr-tests-verify <pr-url | jira-id> [--execute | --dry-run]
```

## Description

Verifies test coverage and CI results for **one** GitHub PR, judging **each set of commits separately** rather than the PR as a whole. A single logical change is often spread across several unsquashed commits, and a PR-level verdict hides an under-tested change sitting beside a well-tested one.

The command:

1. Resolves the input to a single PR — either a PR URL, or a Jira ID whose linked PR is discovered
2. Groups that PR's commits into logical commit sets
3. For each set: inspects test coverage, judges sufficiency, and reports the result
4. Pulls Jira test context (required test types, manual QA already performed)
5. Generates concrete test suggestions for sets whose coverage is thin
6. Looks up CI results for each set's tests, with failure detail
7. Flags the author of any set that lacks sufficient coverage
8. Posts feedback to the PR (**only with `--execute`**)

Exactly one PR is analysed per run. There is no expected-count argument, and PRs are not classified into upstream and downstream — the unit of analysis is the commit set within a single PR.

## Input

Supply **exactly one** of:

- **PR URL** — e.g. `https://github.com/openshift/ovn-kubernetes/pull/3361`
- **Jira ID** — e.g. `OCPBUGS-12345`. The linked PR is found via `/jira:extract-prs` and analysed.

The two are mutually exclusive. Supplying both, or neither, is an error. If a Jira ID resolves to no PR, the command reports **"Nothing to analyze"** and exits cleanly.

## Execution Modes

- **`--dry-run`** (default): runs the full analysis and outputs the JSON report, but posts no comment and adds no label. The comment that *would* be posted is included in the output for review.
- **`--execute`**: runs the full analysis **and** posts the comment to the PR.

If neither flag is given, `--dry-run` is assumed.

## Implementation

1. **Parse input arguments**:
   - `$1` (required): either a GitHub PR URL or a Jira issue key. Detected by shape — `https://github.com/<org>/<repo>/pull/<n>` is a PR URL; `ABC-123` is a Jira ID.
   - `--execute`: post the comment to the PR.
   - `--dry-run`: analysis only (default).

2. **Execute the `check-pr-tests-verify` skill**, following all phases in its SKILL.md:
   - Phase 1: Input resolution (`pr_url` XOR `jira_id`) to a single PR
   - Phase 2: Commit set identification
   - Phase 3: Per-set coverage inspection
   - Phase 4: Jira test context
   - Phase 5: Sufficiency verdict, author flagging, test guidance
   - Phase 6: CI test name discovery
   - Phase 7: Prow CI result lookup per set
   - Phase 8: PR feedback — posts only with `--execute`

3. **Present the structured JSON output**, including the commit set count, per-set verdicts, flagged authors, and the full `comment_body` for review.

## Return Value

- **Format**: structured JSON report (schema version 1.0)
- **Key fields**: `commit_set_count`, `commit_sets[]` (each with `sufficiency`, `ci_status`, `failures`, `test_guidance`, `primary_author`), `flagged_authors[]`, `metadata.resolution`, `ci_status`, `action_taken`, `verdict`
- **`comment_body`**: always included under `action_taken.comment_body`, in both modes
- **Side effect** (`--execute` only): one comment posted to the PR
- **Dry-run**: `action_taken.type` is prefixed with `dry_run:`

## Examples

### Example 1: Dry-run analysis of a PR (default)

```
/check-pr-tests:check-pr-tests-verify https://github.com/openshift/ovn-kubernetes/pull/3361
```

Groups the PR's commits into sets, reports coverage and CI per set. Posts nothing.

### Example 2: Start from a Jira ID

```
/check-pr-tests:check-pr-tests-verify OCPBUGS-12345
```

Finds the PR linked to the issue and analyses it. Reports "Nothing to analyze" if no PR is linked.

### Example 3: Execute and post the comment

```
/check-pr-tests:check-pr-tests-verify https://github.com/openshift/ovn-kubernetes/pull/3361 --execute
```

Runs the analysis and posts the per-set report to the PR.

### Example 4: Explicit dry-run from a Jira ID

```
/check-pr-tests:check-pr-tests-verify OCPBUGS-12345 --dry-run
```

## Arguments

- **$1** *(required)*: a GitHub PR URL **or** a Jira issue key — exactly one, never both
- **--execute** *(optional)*: post the verification comment to the PR
- **--dry-run** *(optional)*: analysis only; the default

## Skills Used

- `check-pr-tests-verify`: core skill implementing all 8 phases
- `jira:extract-prs`: discovers PRs linked to a Jira issue (Phase 1)
- `ci:fetch-test-report`: queries Sippy for e2e test names (Phase 6)
- `ci:fetch-test-runs`: fetches individual test run results (Phase 7)
- `ci:fetch-releases`: determines the latest OCP release for Sippy queries (Phase 6)

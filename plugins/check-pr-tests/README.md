# check-pr-tests Plugin

Per-commit-set test coverage verification and CI validation for GitHub PRs linked to Jira issues. Judges each logical change in a PR separately, flags under-tested commit sets and their authors, and determines whether the PR qualifies for the `/verified` label.

## Commands

### `/check-pr-tests:check-pr-tests-verify`

Verifies that each set of commits in a PR has sufficient, passing test coverage.

**Usage:**
```bash
/check-pr-tests:check-pr-tests-verify <pr-url | jira-id> [--execute | --dry-run]
```

**Arguments:**
- `<pr-url | jira-id>` *(required)*: **exactly one** of a GitHub PR URL (e.g. `https://github.com/openshift/ovn-kubernetes/pull/3361`) or a Jira issue key (e.g. `OCPBUGS-12345`). The two are mutually exclusive.
- `--execute`: post the verification comment to the PR.
- `--dry-run` *(default)*: run analysis only; post nothing.

When a Jira ID resolves to no linked PR, the command reports **"Nothing to analyze"** and exits cleanly.

## Skills

### `check-pr-tests-verify`

Core skill implementing an 8-phase analysis pipeline:

1. **Input Resolution** — accepts a PR URL or a Jira ID (mutually exclusive) and resolves it to the single PR to analyse
2. **Commit Set Identification** — groups that PR's commits into logical changes, since one change is often spread across several unsquashed commits
3. **Per-Set Coverage Inspection** — identifies the tests each set adds, and the existing tests that already cover it
4. **Jira Test Context** — analyses the Jira description, comments, labels and metadata for required test types and manual QA already performed
5. **Sufficiency Verdict** — rates each set `sufficient` / `partial` / `insufficient` / `not_required`, generates concrete test suggestions, and flags the author of any insufficient set
6. **CI Test Name Discovery** — maps each set's tests to CI-executable names via Sippy
7. **Prow CI Result Lookup** — resolves pass/fail per set from Prow artifacts, with failure detail, separating unrelated CI failures
8. **PR Feedback** — composes and optionally posts a single comment carrying the per-set report

**One PR per run.** The skill takes no expected-count argument and does not classify PRs as upstream or downstream — the unit of analysis is the commit set inside a single PR. When a Jira lists several PRs, one is selected and the others are recorded but not analysed; a PR that adds missing tests is reported under `related_test_prs[]` and never counts toward coverage.

### Why commit sets

A PR-level verdict averages away the detail that matters: a PR can add thorough tests for one change and none for another, and still look adequately covered. Grouping commits first means each change is judged on its own, and the report names which change is short on coverage and who wrote it.

Commits are grouped by Jira key where present, with fixup and review commits attached to the set they amend, falling back to normalized commit subjects. The grouping rule used is recorded per set so the report can explain the grouping rather than assert it.

**Note on CI granularity**: Prow runs against the PR head, not per commit. Per-set CI status is derived by locating that set's tests within the head's CI run, not from separate runs per set.

## Dependencies

- `gh` CLI installed and authenticated
- MCP Jira server configured and running
- `jq` installed
- `python3` available
- Network access to Sippy API at `https://sippy.dptools.openshift.org`

## Related Skills

- `jira:extract-prs` — discovers all PRs linked to a Jira issue
- `ci:fetch-test-report` — queries Sippy for test pass rates
- `ci:fetch-test-runs` — fetches individual test run results
- `ci:fetch-releases` — determines latest OCP release for Sippy queries
- `ci:understanding-openshift-prs` — explains the `/verified` label and OpenShift merge mechanics this skill automates against

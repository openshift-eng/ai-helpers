---
name: check-pr-tests-verify
description: Use when verifying that each set of commits in a GitHub PR has sufficient, passing test coverage - accepts a PR URL or a Jira ID, and optionally comments on the PR with --execute
allowed-tools: Bash(gh *) Bash(jq *) Bash(curl *) Bash(python3 *) Bash(sed *) Bash(grep *) Bash(cat *) mcp__plugin_jira_atlassian__getAccessibleAtlassianResources mcp__plugin_jira_atlassian__getJiraIssue mcp__plugin_jira_atlassian__searchJiraIssuesUsingJql mcp__plugin_jira_atlassian__getJiraIssueRemoteIssueLinks
---

# Check PR Tests Verify

This skill verifies test coverage and CI results for **one** GitHub PR. It accepts **either** a PR URL **or** a Jira ID, groups that PR's commits into logical **commit sets** (one change is often spread across several unsquashed commits), and judges each set independently: are its tests sufficient, and are they passing in CI. It reports per-set findings, failure detail, concrete test guidance where coverage is thin, and names the commit author responsible for each under-tested set.

**IMPORTANT FOR AI**: This is a **procedural skill** — when invoked, directly execute the implementation steps in the [Implementation](#implementation) references below. Do NOT look for or execute external scripts.

**No intermediate script files**: Do NOT write temporary `.py`, `.sh`, or other script files to disk and then execute them — this causes multiple user confirmation prompts (one for the Write tool, one for the Bash tool). Instead, run all commands as **inline bash one-liners** or **pipe chains** via a single Bash tool call. Existing scripts from dependent plugins (e.g., `fetch_releases.py`, `fetch_test_runs.py`) can be called directly as bash commands — they do not need to be rewritten or wrapped.

## When to Use This Skill

Use this skill when you need to:
- Verify that each logical change in a PR carries adequate test coverage, not just the PR as a whole
- Identify which commit sets are under-tested and who authored them
- Check that the tests covering a change actually pass in CI, with failure detail when they do not
- Start from a Jira ID rather than a PR URL and have the linked PR discovered automatically
- Post automated verification feedback to a PR (only with `--execute`)

## Prerequisites

- `gh` CLI installed and authenticated with access to the target repo
- MCP Jira server configured and running (required for `/jira:extract-prs`)
- Network access to Sippy API at `https://sippy.dptools.openshift.org`
- `jq` installed for JSON parsing
- `python3` available (for calling existing ci plugin scripts such as `fetch_releases.py`, `fetch_test_runs.py`)

## Input Parameters

| Parameter | Type | Required | Description |
|-----------|------|----------|-------------|
| `pr_url` | string | One of | A GitHub PR URL (e.g., `https://github.com/openshift/cluster-network-operator/pull/3031`). Mutually exclusive with `jira_id`. |
| `jira_id` | string | One of | A Jira issue key (e.g., `OCPBUGS-12345`). The linked PR is discovered and analysed. Mutually exclusive with `pr_url`. |
| `--execute` | flag | No | Post the verification comment to the PR after analysis. |
| `--dry-run` | flag | No | Run analysis only; post nothing. This is the **default**. |

**Exactly one of `pr_url` or `jira_id` must be supplied.** See [references/input-and-discovery.md](references/input-and-discovery.md) for the validation rules and the exact error text for zero or both.

## Execution Modes

The skill supports two mutually exclusive modes:

- **`--dry-run`** (default): Runs the full analysis and produces the structured JSON report. The PR feedback phase is evaluated to determine *which* action would be taken and *what* comment would be posted, but no `gh pr comment` command is executed. The output JSON `action_taken.type` is prefixed with `dry_run:` (e.g., `dry_run:verified_with_tests`).

- **`--execute`**: Runs the full analysis and then posts the appropriate comment to the PR via `gh pr comment`. The output JSON `action_taken.type` contains the actual action (e.g., `verified_with_tests`).

If neither flag is provided, `--dry-run` is assumed.

## Implementation

When invoked, execute every phase in order. Read and follow each bundled reference in sequence (do not skip files):

1. [references/input-and-discovery.md](references/input-and-discovery.md) — Phases 1–2: input resolution (`pr_url` XOR `jira_id`), PR resolution, and **commit set identification**
2. [references/test-sufficiency.md](references/test-sufficiency.md) — Phases 3–5: per-set coverage inspection, Jira test context, sufficiency verdict and test guidance
3. [references/ci-verification.md](references/ci-verification.md) — Phases 6–7: CI test name discovery and Prow result lookup per commit set
4. [references/pr-feedback.md](references/pr-feedback.md) — Phase 8: comment templates and `gh pr comment` when `--execute`
5. [references/output-and-verdict.md](references/output-and-verdict.md) — user summary, JSON report schema, verified-label eligibility
6. [references/sync-and-merge-prs.md](references/sync-and-merge-prs.md) — **read when the PR is a branch sync or downstream merge**: detection, per-bug ledger, how the `verified` label is actually granted, and why author flagging is suppressed

**Exactly one PR is analysed per run.** The skill takes no expected-count input, validates nothing against a count, and does not classify PRs as upstream or downstream. The unit of analysis is the **commit set within one PR**. If a Jira lists several PRs, one is selected in Phase 1c and the rest are recorded but not analysed; run the skill again against another URL to cover it.

## Error Handling

| Error | Handling |
|-------|----------|
| Neither `pr_url` nor `jira_id` given | Exit with error naming both parameters |
| Both `pr_url` and `jira_id` given | Exit with error; they are mutually exclusive |
| `jira_id` resolves to no PR | Report **"Nothing to analyze"** and exit cleanly (not an error) |
| No Jira key in PR title | Fall back to commit-level Jira keys; if none, analyse commit sets without Jira context |
| extract-prs returns no PRs | Warn; proceed with only the input PR |
| PR has no commits | Exit with error; there is nothing to group into sets |
| Diff too large (>20k lines) | Fall back to paginated file list; skip full diff analysis |
| GitHub API rate limit | Display reset time and exit with error |
| `gh search code` returns no results | Note "unable to determine existing coverage"; default to "test required" |
| Prow artifacts not accessible (GCS auth) | **Error out**. Report: "GCS authentication failed — cannot download JUnit XML from test-platform-results bucket." Guide: "Run `gcloud auth login` and ensure access to gs://test-platform-results." |
| Prow artifacts expired | **Error out**. Report: "Prow artifacts for job {job_name} have been garbage collected (typically retained 2-8 weeks)." Guide: "Re-trigger the Prow job with `/retest` on the PR to generate fresh artifacts." |
| Prow job still running | **Not an error.** Count it as pending, attribute no result to it, and mark any set whose tests are only in pending jobs `ci_status: not_run`. The verdict becomes not-eligible on timing, not on coverage — say which in the report. |
| PR is in a fork / no Prow CI configured | **Error out**. Report: "No Prow CI checks found on the PR. Prow CI is required to verify the bug." Guide: "Ensure the PR is opened against a repo in the openshift/ org with Prow configured." |
| Cannot add label (permissions) | Log warning; include label suggestion in comment instead |
| Label adding disabled | Labels are commented out in the feedback phase; uncomment when ready |

## Dependencies

| Dependency | Used In | Purpose |
|------------|---------|---------|
| `/jira:extract-prs` skill | Phase 1 | Find all PRs linked to a Jira issue (required for the `jira_id` input path) |
| `fetch-test-report` skill (ci plugin) | Phase 6 | Query Sippy for e2e test names by component |
| `fetch-test-runs` skill (ci plugin) | Phase 7 | Look up individual test run results via Sippy |
| `fetch-releases` skill (ci plugin) | Phase 6 | Determine latest OCP release for Sippy queries |
| `gh` CLI | Phases 1–8 | PR metadata, commits, diffs, checks, comments, labels |
| `gh search code` | Phase 3 | Find existing test files referencing changed functions |
| Sippy API | Phases 6–7 | Test result lookups |
| MCP `getJiraIssue` | Phases 1 and 4 | Jira issue data for PR discovery and test context. Phase 4 keys off the **commit set's** Jira key, not the PR title's, and follows backport clones to the original issue — see Phase 4-pre. The Phase 1 fetch is reused only when the keys match. |

## See Also

- Related Skill: `jira:extract-prs` (discovers all PRs linked to a Jira issue)
- Related Skill: `ci:fetch-test-report` (queries Sippy for test pass rates)
- Related Skill: `ci:fetch-test-runs` (fetches individual test run results)
- Related Command: `/check-pr-tests:check-pr-tests-verify` (command that invokes this skill)

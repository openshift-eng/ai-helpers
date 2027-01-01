# Output and verified label

### Output

After completing all phases, produce a **user-friendly summary** followed by the structured JSON report.

#### User-Friendly Summary

The console summary is the primary output a person reads; the JSON is for programmatic consumption.

```
═══ Check PR Tests Verify: {pr_url} ═══

Commit sets found: 3
Verified label eligibility: {YES|NO}
  {If NO: Reason: {verified_reason}}

Input: {pr_url | jira_id → resolved PR}
Mode: {dry_run|execute}

┌───────┬──────────────────────────┬──────────────┬──────────────┬────────────┬──────────────┐
│ Set   │ Change                   │ Author       │ Coverage     │ CI         │ Commits      │
├───────┼──────────────────────────┼──────────────┼──────────────┼────────────┼──────────────┤
│ set-1 │ OCPBUGS-98616 ANP status │ @alice       │ ✓ sufficient │ ✓ passing  │ 2            │
│ set-2 │ OCPBUGS-98491 cleanup    │ @bob         │ ✗ none       │ — no tests │ 3            │
│ set-3 │ vendor bump              │ @alice       │ n/a          │ n/a        │ 1            │
└───────┴──────────────────────────┴──────────────┴──────────────┴────────────┴──────────────┘

CI: 26/28 passed │ 1 failed (ci/prow/security — not attributed to any set) │ 1 pending (tide)

⚠ Insufficient coverage:
  • set-2 (@bob): pkg/ovn/policy.go — addPolicy, removePolicy have no test in any package
    → Suggested: TestAddPolicy in pkg/ovn/policy_test.go, asserting the ACL is created once

[dry_run] Comment would be posted to PR (shown below)
```

Symbols: `✓` automated coverage exists · `⚠` manual-only coverage or a gap · `✗` required but absent · `—` not applicable.

**Commit sets found** is always shown, including when it is 1. The per-set table has one row per set, in commit order.

**"Nothing to analyze"**: when a `jira_id` resolved to no PR, print only that message (Phase 1c) and the JSON with `commit_set_count: 0`. Print no table.

#### Structured JSON Report

**Important**: `comment_body` is **always included** — in both `--dry-run` and `--execute` — so the user can review exactly what was, or would be, posted.

```json
{
  "schema_version": "1.0",
  "metadata": {
    "generated_at": "<ISO-8601 timestamp>",
    "input_type": "<pr_url|jira_id>",
    "input_value": "<the pr_url or jira_id as supplied>",
    "resolution": {
      "status": "<resolved|no_pr_found>",
      "pr_url": "<analysed PR URL, or null>",
      "reason": "<how the target PR was chosen>",
      "other_prs": ["<other linked PRs not analysed>"]
    },
    "jira_key": "<jira key, or null>",
    "head_sha": "<PR head SHA the CI results belong to>",
    "mode": "<execute|dry_run>"
  },
  "commit_set_count": 3,
  "commit_sets": [
    {
      "set_id": "set-1",
      "subject": "<representative subject for the set>",
      "grouping_basis": "<jira_key|normalized_subject|fallback_single_set>",
      "jira_key": "<jira key or null>",
      "code_impacting": true,
      "commit_count": 2,
      "commits": [
        { "sha": "<full sha>", "subject": "<subject>", "author_login": "<login>", "date": "<ISO-8601>" }
      ],
      "primary_author": "<login>",
      "authors": ["<login>"],
      "code_files": ["<source files touched by this set>"],
      "test_files": ["<test files touched by this set>"],
      "packages": ["<directories of code_files>"],
      "change_classification": {
        "type": "<dependency_bump|bug_fix|new_feature|api_change|config_infra|refactor>",
        "test_required": true,
        "reasoning": "<why a test is or is not required for this set>"
      },
      "test_coverage": {
        "new_tests": {
          "files_modified": ["<test files this set changed>"],
          "functions_added": ["<test functions this set added>"],
          "functions_strengthened": ["<existing functions that gained assertions>"],
          "assertions_added": 0,
          "asserted_behaviour": [
            {
              "function": "<test function>",
              "file": "<test file>",
              "summary": "<one sentence on what the added lines pin down, or null when the set did not touch the test>"
            }
          ]
        },
        "existing_tests": {
          "same_package_tests": ["<pre-existing test files in the same package>"],
          "functions_covered": ["<changed functions referenced by existing tests>"],
          "e2e_tests": ["<e2e tests covering the component>"]
        },
        "same_package_coverage": ["<packages with a matching test file>"],
        "uncovered_packages": ["<packages with none>"]
      },
      "sufficiency": "<sufficient|partial|insufficient|not_required>",
      "sufficiency_reason": "<specific packages/functions driving the verdict>",
      "ci_status": "<passing|failing|not_run|no_tests>",
      "test_results": [
        {
          "test_name": "<test name>",
          "test_file": "<file containing the test>",
          "category": "<new|existing>",
          "job": "<job name>",
          "status": "<PASSED|FAILED|not_run>",
          "error_snippet": "<truncated error, or null>",
          "url": "<prow job URL>"
        }
      ],
      "failures": [
        {
          "test_name": "<test name>",
          "test_file": "<file>",
          "job": "<job name>",
          "error_snippet": "<truncated error>",
          "url": "<prow job URL>"
        }
      ],
      "test_guidance": [
        {
          "test_idea": "string",
          "source": "<jira_manual_testing|jira_description|code_diff>",
          "test_type": "<unit|e2e|e2e_performance|functional|conformance>",
          "suggested_location": "<file path or test suite name>",
          "what_to_assert": "string"
        }
      ]
    }
  ],
  "flagged_authors": [
    {
      "set_id": "set-2",
      "primary_author": "<login>",
      "all_authors": ["<login>"],
      "commit_count": 3,
      "reason": "<what was changed and what coverage is missing>",
      "uncovered_packages": ["<packages>"]
    }
  ],
  "pr": {
    "url": "<the one PR analysed>",
    "state": "<OPEN|MERGED|CLOSED>"
  },
  "related_test_prs": [
    {
      "url": "<PR that adds tests for this change>",
      "state": "<OPEN|MERGED|CLOSED>",
      "covers_sets": ["set-1"],
      "counts_toward_coverage": false
    }
  ],
  "jira_test_context": {
    "<jira_key>": {
      "required_test_types": ["unit", "e2e_performance"],
      "testing_performed": [
        {
          "type": "<manual_e2e_performance|manual_e2e|automated_unit|...>",
          "performed_by": "<person or bot>",
          "details": "<what was tested and the result>",
          "automated": false
        }
      ],
      "testing_gaps": ["<missing coverage>"],
      "has_manual_verification": true,
      "reasoning": "<why these test types are required>"
    }
  },
  "ci_status": {
    "head_sha": "<sha the results belong to>",
    "checks_summary": { "total": 28, "passed": 26, "failed": 1, "pending": 1 },
    "failed_checks": [
      {
        "name": "<check name>",
        "status": "<FAILURE|ERROR>",
        "url": "<details URL>",
        "attributed_to_set": "<set_id or null>"
      }
    ]
  },
  "action_taken": {
    "type": "<[dry_run:]verified_with_tests|[dry_run:]ci_failure|[dry_run:]comment_requesting_tests|[dry_run:]verified_existing_coverage|[dry_run:]verified_test_not_required>",
    "label_added": null,
    "comment_url": "<URL of the posted comment, or null in dry-run>",
    "comment_body": "<full composed comment text — always included>"
  },
  "verdict": {
    "commit_set_count": 3,
    "sets_sufficient": 1,
    "sets_partial": 0,
    "sets_insufficient": 1,
    "sets_not_required": 1,
    "ci_passing": false,
    "verified_eligible": false,
    "verified_reason": "<reason>",
    "summary": "<human-readable verdict>",
    "test_type_coverage": {
      "unit": { "required": true, "covered": true, "source": "pr_diff" },
      "e2e": { "required": true, "covered": false, "source": null, "manual_only": true }
    }
  }
}
```

**Structure notes**:
- The unit of analysis is the **commit set**, not the PR. Per-set coverage, change classification, sufficiency, CI status, failures and guidance all live inside `commit_sets[]`.
- `pr` is a single object, not a pair. Exactly one PR is analysed per run; PRs are not classified into upstream and downstream and no relationship between PRs is inferred. Everything file-level belongs to the set that touched it.
- `related_test_prs[]` names PRs that add the missing tests. They are reported for the reader and always have `counts_toward_coverage: false` — tests outside this PR do not run in this PR's CI.
- `metadata.head_sha` and `ci_status.head_sha` record the head the CI results belong to, since a new push invalidates them.
- `ci_status.failed_checks[].attributed_to_set` is `null` for failures no set's tests map to, keeping unrelated breakage out of per-set verdicts.

### Verified Label Eligibility

`verdict.verified_eligible` indicates whether the PR qualifies for the `/verified` label. It is evaluated across **all** commit sets — the PR is only as verified as its weakest set.

**The bar is automated tests, running in this repo's CI, passing.** Nothing else confers eligibility. Manual testing, QA sign-off, a Jira status of Verified, a `verified` label already on the PR, and tests sitting in a separate unmerged PR are all recorded in the report and all ignored by this verdict.

#### Eligible (`verified_eligible: true`)

| Scenario | Conditions |
| --- | --- |
| **Covered and green** | Every code-impacting set is `sufficient` — automated tests cover its changes, every required test type is automated — and every set's `ci_status` is `passing` |
| **Nothing to test** | Every set is `not_required` or `code_impacting: false`, and CI is passing |

#### Not eligible (`verified_eligible: false`)

| Scenario | `verified_reason` |
| --- | --- |
| Any set insufficient | `"{n} commit set(s) lack automated test coverage: {set_ids}"` |
| Manual verification only | `"{set_id} was verified manually by {performed_by} but has no automated test — manual verification does not confer eligibility"` |
| Tests exist only in another PR | `"Automated tests for {set_id} are in {pr_url} ({state}), not in this PR"` |
| Any set only partially covered | `"{set_id} covers {covered_types} but not {missing_types}"` |
| CI has failing checks attributed to a set | `"CI failing for {set_id}: {test_names}"` |
| CI checks still pending (non-tide) | `"CI checks still pending: {pending_check_names}"` |
| A set's tests never ran | `"Tests for {set_id} did not run at head {short_sha}"` |
| No CI checks found | `"No Prow CI checks found on PR"` |

A `verified` label already present on the PR is **not** an input to this verdict. When the skill finds the label present but computes `verified_eligible: false`, say so explicitly in the summary — that divergence is the most useful thing the run can tell a reviewer.

#### Edge cases

- **`tide` pending**: `tide` is merge automation, not a test. Exclude it from the pending evaluation — a PR with only `tide` pending and everything else green is still eligible.
- **Assertions added to an existing test function**: counts as coverage added by the set. Assign `sufficient` on the same terms as a new test function — see `new_tests.assertions_added` in Phase 3a. Only a set that touches helpers or fixtures while adding **no** assertions is downgraded to `partial`.
- **Pure code deletion**: a set that only removes code has its test requirement relaxed — `not_required` if CI passes and no regression appears.
- **Unrelated CI failure**: a failing check with `attributed_to_set: null` does not by itself make the PR ineligible, but it must be named in the summary so the reader can judge.
- **Manual-only verification**: set `verified_eligible: false` and `manual_only: true` in `test_type_coverage`. Record who verified it and what they checked under `suggested_manual_testing` with `already_performed: true`, and carry the automated equivalent in `suggested_automated_tests`. The work gets credited in the report; the verdict stays negative.
- **Tests in a separate PR**: record it in `related_test_prs[]` with state and URL, and name it in the summary. It does not change the verdict — the tests are not in this PR's CI. Once that PR merges, re-run against this one.
- **Jira requires a test type with no coverage at all**: record it in `testing_gaps` and the report, and treat the owning set as `insufficient`.
- **A `verified` label already on the PR**: ignore it as an input. Report the divergence if the computed verdict disagrees.

Output this JSON to the console. Save to `.work/check-pr-tests-verify/{jira_key_or_pr_number}/output.json` only if the user explicitly asks for results to be saved.

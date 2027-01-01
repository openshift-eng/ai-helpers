# Phase 8: PR feedback

**Mode check** — before doing anything in this phase:
- `--dry-run` (or no flag): **do not** run `gh pr comment` or `gh pr edit`. Determine which action *would* be taken, compose the comment body, put it in `action_taken.comment_body`, and prefix `action_taken.type` with `dry_run:`.
- `--execute`: post the composed comment to the PR.

**In both modes**: always display the comment body in the console so the user can see what was, or would be, posted.

### 8a-pre. Do not comment on a merged or closed PR

Before posting anything under `--execute`, re-read the PR state. The state captured in Phase 1 may be stale by the time the analysis finishes, so check again rather than reusing it:

```bash
pr_state=$(gh pr view "$pr_url" --json state --jq '.state')
```

| State | Under `--execute` |
|-------|-------------------|
| `OPEN` | Post the comment |
| `MERGED` | **Do not post.** Report why and finish |
| `CLOSED` | **Do not post.** Report why and finish |

When the PR is `MERGED` or `CLOSED`:

```
Not posting: PR {pr_url} is {state}.
Analysis completed and is shown below, but a verification comment is only
useful on an open PR - commenting now notifies reviewers about a decision
that can no longer act on it. Re-run with --dry-run to suppress this notice.
```

Set `action_taken.type` to `skipped_pr_{merged|closed}`, leave `comment_url: null`, and still populate `comment_body` so the analysis is not lost. The full report is still printed — only the posting is suppressed.

This guard applies to `gh pr edit --add-label` as well: never label a merged or closed PR.

Dry-run is unaffected: it never posts, so it reports on merged and closed PRs normally.

### 8a. Choose the action

Exactly one action applies to the PR as a whole, derived from the per-set verdicts:

| Action `type` | Condition |
|---------------|-----------|
| `verified_with_tests` | Every code-impacting set is `sufficient`, and every set's `ci_status` is `passing` |
| `ci_failure` | Any set has `ci_status: failing` |
| `comment_requesting_tests` | Any set is `insufficient` |
| `verified_existing_coverage` | No set is `insufficient`, at least one is `partial` or relies on existing tests, CI passing |
| `verified_test_not_required` | Every set is `not_required` or `code_impacting: false`, CI passing |

When both `ci_failure` and `comment_requesting_tests` apply, choose `ci_failure` — a broken build is the more urgent signal — but still include the insufficient-coverage sections in the body.

### 8b. Comment structure

**If the PR is a branch sync or downstream merge** (`pr_kind: "sync"`), stop here and use the templates in [sync-and-merge-prs.md](sync-and-merge-prs.md) §4a or §4b instead. The skeleton below is for ordinary change PRs; applied to a 250-commit sync it produces an unreadable comment and flags engineers for work reviewed elsewhere.

One comment, built from a fixed skeleton. Sections that have no content are omitted entirely rather than rendered empty.

```markdown
## Test Coverage Report

**PR**: {pr_url}
**Commit sets found**: {commit_set_count}
{If resolved from a Jira ID:}**Resolved from**: {jira_id}

{One "### Set N" block per commit set — see 8c}

### CI Summary

| Total | Passed | Failed | Pending |
| --- | --- | --- | --- |
| {total} | {passed} | {failed} | {pending} |

**Jobs that ran a test for this PR's commit sets:**

| Job | State | Build | Link | Sets covered |
| --- | --- | --- | --- | --- |
| `{job_name}` | {state} | `{build_id}` | [log]({prow_url}) | {set_ids, or **none**} |

A green check that covers no commit set must still appear here with `none` in the last column. The difference between "CI is green" and "CI tested this change" is the single most misread thing in a coverage report, and this table is where it is made plain.

{If any unattributed failures:}
**Failures not attributed to any commit set** (likely unrelated):
- [`{check_name}`]({url}) — {state} — `{build_id}`

{If any author was flagged — see 8d}

---
_Automated verification by check-pr-tests-verify skill_
```

`Commit sets found` is always present, including when it is 1.

### 8c. Per-set block

```markdown
### Set {n}: {set_subject}

**Commits** ({commit_count}): {short_sha_1}, {short_sha_2}, …
**Author**: {author_display}   ← render as `@{author_display}` only when `author_mentionable` is true; otherwise the bare name plus *(no GitHub login resolved for these commits)*
**Jira**: {jira_key or "none"}
**Change type**: {change_type}
**Grouped by**: {grouping_basis}
**Packages**: `{pkg_1}`, `{pkg_2}`

**Coverage**: {sufficient | partial | insufficient | not required} — {sufficiency_reason}

#### Test coverage at a glance

Always render this table, for every code-impacting set, with **one row per entry in `required_test_types`**. It is the first thing a reader looks at, so both halves must be visible here: what exists and what does not.

| Required test type | Status | Covered by | CI job | Result |
| --- | --- | --- | --- | --- |
| `{type}` | ✅ present | `{func}` in `{test_file}` | [`{job}`]({prow_url}) | PASSED |
| `{type}` | ❌ **MISSING** | — | — | — |

Status values: `✅ present` (an automated test covers it and runs in CI) · `⚠️ partial` (covered for some inputs or some components only — say which in Covered by) · `❌ **MISSING**` (no automated test) · `🕗 not run` (the test exists but no completed job at this head).

Never leave a required type out of this table. A missing test is a row, not an absence — an absent row reads as "not applicable" and is how a gap gets overlooked.

#### Tests added by this set

| Test Function | Test File | Change | What it asserts | CI Job · Build | Result |
| --- | --- | --- | --- | --- | --- |
| `{func}` | `{file}` | new function / assertions added | {asserted_behaviour summary, or *Not determined — test not touched by this set*} | [`{job}`]({prow_url}) · `{build_id}` | PASSED |

`What it asserts` comes from `new_tests.asserted_behaviour[]` (Phase 3a-i) and is
the counterpart to `What to Assert` in the Suggested tests table — the same
question, answered for tests that exist rather than tests being requested.
Without it a row states only that something green ran, which is exactly the
inference this report exists to stop a reader making. A test whose assertion is
`NotTo(BeNil())` passes before and after the fix it supposedly covers.

Summarise only from lines the set added, drop setup and boilerplate, and abstain
rather than guess — the rules are in 3a-i. Fold the build id into the job cell
as `job · build` rather than adding a seventh column; six is already wide for
GitHub, and the id stays visible and clickable.

`Change` distinguishes a brand-new `func Test*` from assertions added to an existing function — both are coverage this set contributed.

When the set added no tests, render the heading with the single line:

```
None. This set changed {packages} without adding or modifying any test.
```

#### Tests missing for this set

Render whenever `sufficiency` is `insufficient` or `partial`. Name what is absent, concretely — the unit or behaviour that has no assertion, not "more tests needed".

| # | What is not covered | Required test type | Why it matters |
| --- | --- | --- | --- |
| 1 | `{unit, function, rendered object or code path}` | `{type}` | {the failure that would go undetected} |

#### Existing tests covering this set

- `{test_file}` in `{package}` — covers `{function}` — [`{job}`]({prow_url}) · `{build_id}` · {PASSED/FAILED/not run}
- E2E: `{e2e_test_name}` — [`{job}`]({prow_url}) · `{build_id}` · {result}

These carry no `What it asserts` value. The set did not touch them, so there are
no added lines to summarise, and 3a-i's abstain rule applies: their strength is
undetermined. That is worth keeping in mind before leaning on them — a set whose
only coverage is pre-existing tests of unexamined strength is weaker evidence
than the same row count of tests this set wrote.

#### CI jobs consulted for this set

Always render this table when the set has any attributed test, **and** when it has none — in the latter case it is the evidence that the PR's green checks do not cover the set.

| Job | State | Build | Link | Covers this set? |
| --- | --- | --- | --- | --- |
| `{job_name}` | {SUCCESS/FAILURE/PENDING} | `{build_id}` | [log]({prow_url}) | {one of the four answers below} |

Take `{build_id}` from the trailing numeric segment of the Prow `detailsUrl`, and `{prow_url}` from `detailsUrl` itself, so a reader can open the exact run rather than search for it.

**The `Covers this set?` vocabulary.** A green job that does not cover the set fails to cover it for one of two quite different reasons, and collapsing them into one phrase makes a false claim about the job. Pick from exactly these four answers:

| Answer | Use when | What it asserts |
| --- | --- | --- |
| **Yes** — `{test names}` | The job ran a test attributed to this set | Name the tests; this is the evidence the set is covered |
| **No — does not build or run this set's code.** {reason} | The job never executes the set's packages: lint, gofmt, dependency, image and build gates, or a test lane whose package list excludes the set's package | The job is structurally incapable of catching a regression here |
| **No — runs `{package}`, but it holds no assertion for this change.** | The job *does* execute the set's package, and passes only because nothing in that package asserts the changed behaviour | The green check is real but empty — the strongest evidence for an `insufficient` verdict |
| **Pending** — not yet reported | The job has not completed | Attribute nothing either way |

Before writing the second answer, confirm it. Resolve the lane's target list — for a Go repo, read the `Makefile` target the job invokes and the `go test` package globs it expands to — and check whether the set's package falls inside. If the package **is** in the list, the third answer is the correct one, not the second. Claiming a job "runs no test for this set" when it compiles and runs that very package is a factual error about the job, and a reviewer who opens the log will see it.

Where the two answers differ in consequence: the second means coverage would require a *new lane*; the third means coverage requires only a *new assertion* in a lane that already runs. The suggested-tests table should follow whichever one applies.

**For shipped assets, running the package is not enough — a fixture must select the variant.** A renderer test typically walks the whole asset tree but renders it once per entry in a fixture table (a platform, a profile, a topology). An asset under a variant with no fixture entry is never parsed, even though the test reads the directory that contains it. So resolve one more level:

1. Find the renderer test's fixture table — in Go, the `map` or slice of config files the test iterates (e.g. `configs = map[string]string{...}` in `render_test.go`).
2. Check whether the set's variant — the path segment under the asset root, such as `azure` in `templates/master/00-master/azure/units/` — has an entry.
3. No entry means the asset is unrendered by that job. Say so precisely: **No — runs `{package}`, but no fixture selects the `{variant}` variant.**
4. An entry that exists still only proves the asset was *rendered*. Whether anything was *asserted* about it is the separate question in answer three.

This distinction matters because the fix differs: a missing fixture entry means the suggested test must add the fixture, not just an assertion. When the author's own follow-up test PR adds a fixture file (`test_data/controller_config_{variant}.yaml`), that confirms the gap was the fixture.

#### Failures

| Test | Test File | Job | Build | Error |
| --- | --- | --- | --- | --- |
| `{test}` | `{file}` | [`{job}`]({prow_url}) | `{build_id}` | `{error_snippet}` |

#### Jira test context

| Test Type | Required | Coverage | Source |
| --- | --- | --- | --- |
| {type} | {Yes/No} | {description} | {PR diff / Jira comment / N/A} |

{If has_manual_verification:}
**Manual testing performed** (not automated): {performed_by} — {details}

#### Suggested tests

| # | Test Idea | Source | Type | Suggested Location | What to Assert |
| --- | --- | --- | --- | --- | --- |
| 1 | {test_idea} | {Jira manual / Jira description / Code diff} | {unit/e2e/perf} | `{file_path}` | {assertion} |
```

**Always render** `Test coverage at a glance`, `Tests added by this set` and `CI jobs consulted for this set` for every code-impacting set, even when the answer is "none" — their whole value is stating the negative explicitly. `Tests missing for this set` is rendered whenever the set is `insufficient` or `partial`.

Omit only `Existing tests`, `Failures`, `Jira test context` and `Suggested tests` when the set has nothing for them. A set with `code_impacting: false` collapses to a single line noting it touched no source or test files.

### 8d. Author flagging section

Include only when `flagged_authors` is non-empty:

```markdown
### Commit sets without sufficient test coverage

| Set | Author | Commits | Missing coverage |
| --- | --- | --- | --- |
| Set {n}: {subject} | {author_display} | {commit_count} | {reason} |

{author_display} — please add coverage for the set(s) above, or explain why tests are
not applicable. Suggested tests are listed under each set.
```

Rules for this section:
- One row per insufficient set, not per author. An author with two insufficient sets gets two rows.
- `@`-mention each flagged author exactly once in the prose line below the table, deduplicated — and **only** when `author_mentionable` is true (Phase 2a). Never emit `@unknown` or an `@` in front of a name taken from `commit.author.name`; an unresolved login becomes plain text, not a mention.
- State the missing coverage factually — which packages and functions lack tests. Do not characterise the person or the quality of their work.
- Never list a `partial` set here; its gap belongs in that set's own Suggested tests.

### 8e. GitHub rendering

- Blank line before and after every table
- Consistent separator rows (`| --- | --- |`)
- Truncate error snippets to ~80 characters in tables, appending `...`
- No fenced code blocks inside table cells — inline backticks only
- Escape literal pipes in cell content as `\|`
- Use short SHAs (7 characters) in commit lists to keep rows narrow

### 8f. Posting

**If `--execute`** — only after the state check in 8a-pre returned `OPEN`:
```bash
gh pr comment "$pr_url" --body "$comment_body"
```

**Label**: label adding is disabled for initial testing. When ready, uncomment — and only for an `OPEN` PR:
```bash
# gh pr edit "$pr_url" --add-label "verified"
```

Post at most one comment per run, regardless of how many sets were analysed.

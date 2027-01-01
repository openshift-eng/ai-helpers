# Branch-sync and downstream-merge PRs

A branch sync or downstream merge re-delivers work that was already reviewed, tested and merged elsewhere. It still needs the `verified` label — tide requires it — but the evidence that earns the label is different, and the default per-set report is the wrong shape for it.

Read this before Phase 5 when 2d-i classifies the PR as a sync.

### 2d-i. Detection

Classify a PR as a sync when **three or more** of these hold:

| Signal | Check |
|---|---|
| Title pattern | matches `Branch Sync`, `DownStream Merge`, `d/s-merge`, `ds-merge`, or `sync .* to .*`, case-insensitive |
| Bot author | `author.is_bot`, or login in `openshift-pr-manager`, `redhat-chai-bot`, `openshift-merge-bot` |
| Merge-commit ratio | merge commits (`parents \| length > 1`) are ≥ 20% of all commits |
| Many authors | more than 10 distinct commit authors |
| Volume | more than 50 commits |

Record `pr_kind: "sync"` with the signals that fired. Everything else is `pr_kind: "change"` and this file does not apply.

### 2d-ii. Two sub-kinds, handled differently

The distinction drives grouping, the comment, and the verdict. Get it right first.

| | `sync_with_issues` | `sync_no_issue` |
|---|---|---|
| Title | carries one or more issue keys | `NO-JIRA` only |
| Grouping | **Rule 1** — one set per issue key | **Rule 2** — merge boundary |
| Sets | 1–3 in practice | dozens |
| Comment | full per-bug ledger (4a) | short lane summary (4b) |
| What earns the label | per-bug evidence | the PR's own lanes being green |

**Match any issue key, not just `OCPBUGS`.** Use `[A-Z][A-Z0-9]+-[0-9]+`. Across 182 merged sync PRs in `openshift/ovn-kubernetes`, keyed titles carried `OCPBUGS` 139 times, `CORENET` 8 times and `TRT` twice. An `OCPBUGS`-only detector sends those ten to the `sync_no_issue` template, which is both the wrong shape and — because `sync_no_issue` asks only that the lanes be green — quietly drops the per-issue evidence requirement for a PR that has issues to evidence.

**Do not infer the sub-kind from the target branch.** The two title conventions in use, `Branch Sync` and `DownStream Merge`, are repo vocabulary for where the content came from; neither predicts whether the PR carries issues:

| Title form | Targets seen | Keyed | `NO-JIRA` |
|---|---|---|---|
| `Branch Sync` | `release-*` only | 79 | 3 |
| `DownStream Merge` | `master`, `main`, **and `release-*`** | 69 | 21 |

`DownStream Merge` PRs land on release branches 20 times in that sample, and carry keys more often than not. So the sub-kind is decided by **the keys in the title and nothing else** — not by the title's wording, and not by the base ref.

### Phase 5 for sync PRs: what "verified" means here

**Do not ask a sync PR for *new* test coverage.** No one writes tests for a sync. Judging these sets by `suggested_automated_tests` produces noise and, worse, flags engineers for work that was already reviewed upstream.

**But do confirm the tests arrived.** "The tests came with the code" is an assumption, not an observation, and the skill must not grant a label on it. An upstream PR that merged untested delivers that gap straight into the sync, and a lane-only check still calls it green. The two halves are separable and both are required: *do not ask this author for tests*, and *do verify the tests that came with the code exist and ran*.

**Never populate `flagged_authors` for a sync PR.** Set it to `[]` and record `flagging_suppressed: "sync PR — constituent changes were reviewed in their originating PRs"`. A 250-commit sync has 30+ authors; naming them is both wrong and, under `--execute`, a mass notification. Where tests are genuinely absent, the finding names the **originating PR**, not the sync author.

#### 5-pre. Establish the issue-to-commit mapping, or abstain

Everything below depends on knowing which commits carry which issue, and on a `sync_with_issues` PR that mapping is frequently **not** derivable from the commits. In `ovn-kubernetes#3687` neither `OCPBUGS-148342` nor `OCPBUGS-142087` appears in any of the 82 commit messages — the keys exist only in the PR title.

Resolve in this order, and record `issue_commit_mapping` as `from_subjects`, `from_jira_links`, or `unresolved`:

1. **Commit subjects** carrying the key.
2. **Merge-commit PR titles.** Each `Merge pull request #N` names the PR that brought the change; fetch `#N`'s title and read its key. This is the highest-yield rule on a backport sync and it needs one extra step: **the title's key and the originating PR's key are usually different members of the same clone family.** `ovn-kubernetes#3628` carries `OCPBUGS-140566` and `OCPBUGS-140591` in its title, while its merge commits resolve to `#3584` (`OCPBUGS-135003`) and `#3578` (`OCPBUGS-140644, OCPBUGS-133769`) — and `OCPBUGS-140591` *is a clone of* `OCPBUGS-133769`. Resolve both sides through Phase 4-pre's clone chain before concluding they do not match.
3. **The issue's own linked PRs** — the Jira's remote issue links, or `/jira:extract-prs`. Needed for changes that arrived through a plain branch merge rather than a PR merge, which leaves no `Merge pull request #N` to read.
4. **Abstain.** Record `unresolved` and say so in the ledger.

**Never infer the mapping from a branch name.** A merge commit reads `Merge pull request #3500 from <author>/gcp_host_to_host_disruption_fix`, whose branch matches the symptom in `OCPBUGS-148342` almost word for word — and `#3500` is in fact `OCPBUGS-99645`, an unrelated EgressIP fix. That inference produced a confidently wrong attribution in a real run. A branch name is the author's working title, not a claim about an issue.

When the mapping is `unresolved`, the ledger row reads **`❓ mapping unresolved`** and the PR is not eligible. That is not a failure of the PR; it is the skill declining to certify something it could not check, and it is still actionable — a reviewer can supply the mapping in one comment.

#### Confirm the code arrived with tests

Once an issue's commits are known, run the Phase 3a detectors over **those commits** — not over the sync as a whole, and not to demand anything new:

| Finding | Meaning |
|---|---|
| Test files changed, and the assertions relate to the issue's area | The code arrived with tests — proceed to lane evidence |
| Test files changed, but only fixtures, helpers or an unrelated suite | **Not coverage for this issue.** Say which files and why they do not count |
| No test files among the issue's commits | **The code arrived untested.** Name the originating PR |

The middle row is the one that needs care. `#3500` touches three `_test.go` files, but they are e2e-framework plumbing — `ipalloc_test.go`, `e2e_suite_test.go`, and a deleted `primaryipalloc_test.go`. A bare "does any `_test.go` appear" check passes on that and certifies nothing. Ask whether the tests that arrived exercise the behaviour the issue describes.

Record per issue: `tests_arrived` (`true` / `false` / `unrelated_only`), `test_files[]`, and `originating_pr`.

#### Sufficiency for a sync set

Both conditions must hold — tests present **and** a lane that ran them green:

| `sufficiency` | Condition |
|---|---|
| `sufficient` | The issue's commits brought tests covering its area, **and** a CI lane that exercises them ran and passed at this head |
| `partial` | Tests arrived but no lane clearly exercises them, or lanes ran but none covers the issue's area |
| `insufficient` | The code arrived untested, or only unrelated tests arrived, or no completed lane, or a failing lane attributable to the set |
| — | Mapping `unresolved` → no sufficiency is assigned; the row reads `❓` and blocks eligibility |

A green lane over untested code is `insufficient`, not `sufficient`. That is the whole point of the check: the lane proves the build is healthy, not that the change is verified.

### How the label is actually granted

Tide **requires** `verified` but never grants it. The `openshift/ovn-kubernetes` tide presets `ocp-branch-development` (main), `ocp-branch-backports` and `ocp-branch-incoming-ga` (release branches) all list `verified` in their required labels; only `ocp-branch-complement` omits it. **`NO-JIRA` satisfies `jira/valid-reference` and does not waive `verified`** — they are independent gates.

The label is applied by `openshift-ci-robot` (jira-lifecycle-plugin) in response to a human comment:

| Command | Effect |
|---|---|
| `/verified by <free text>` | Adds the label; the reason is echoed back verbatim |
| `/verified by @person` | Attributes verification to a named person |
| `/verified remove` | Revokes it |
| `/verified later` | Adds `verified-later` instead — a deferral, not a verdict |

### Read the label history, not just the current labels

Three states look identical if you only read `labels[]`. Fetch the timeline:

```bash
gh api "repos/${owner_repo}/issues/${pr_num}/timeline" --paginate \
  --jq '.[] | select(.event=="labeled" or .event=="unlabeled") | select(.label.name|test("^verified")) | {event, label: .label.name, at: .created_at, by: .actor.login}'
```

| State | Meaning | Report as |
|---|---|---|
| never labelled | not yet verified | `label_history: "none"` |
| labelled, still present | verified | `label_history: "granted"` |
| labelled then **unlabelled** | a reviewer **revoked** it | `label_history: "revoked"` — say why, quoting the `/verified remove` comment |
| `verified-later` present | deferred | `label_history: "deferred"` |

A revoked label is the strongest signal in the report. It means a human judged the evidence insufficient; do not compute `verified_eligible: true` over the top of that without naming the revocation.

### 4a. Comment for `sync_with_issues` — the per-bug ledger

One row per issue key. This is the shape reviewers already use by hand, and it is bounded: three rows at most in practice.

```markdown
## Test Coverage Report — branch sync

**PR**: {pr_url}
**Kind**: branch sync ({n} commits, {m} merge commits, {a} authors)
**Issues carried**: {keys}

### Verification ledger

| Issue | Came from | Tests arrived? | Evidence | Lane · Build | Result | Verified? |
| --- | --- | --- | --- | --- | --- | --- |
| `{key}` | [#{n}]({url}) | ✅ `{test_files}` | `{test names}` | [`{job}`]({prow_url}) · `{build_id}` | PASSED | ✅ |
| `{key}` | [#{n}]({url}) | ❌ none in {n} commits | — | [`{job}`]({prow_url}) · `{build_id}` | PASSED | ❌ **code arrived untested** |
| `{key}` | [#{n}]({url}) | ⚠️ `{files}` — framework only | — | — | — | ⚠️ **unrelated tests only** |
| `{key}` | *unresolved* | — | — | — | — | ❓ **mapping unresolved** |

`Came from` is the originating PR from 5-pre. `Tests arrived?` is the
confirmation that the code shipped with its own coverage — a green lane in the
next column does not substitute for it.

{If every row is ✅:}
### Suggested verification comment

    /verified by CI
    {key}: {lane} passed — {prow_url}
    {key}: {test names} passed — {artifact_url}

{If any row is ❌ or ⚠️ or ❓:}
**Not ready for `/verified`.** {reason per row}. Verifying the other issues is not
sufficient — the label is PR-level, so it should not be applied until every issue
carried by this PR has evidence.

{If any row is "code arrived untested":}
The gap is in {originating_pr}, not in this sync. Raise it there, or record an
explicit decision to carry it — but do not let a green lane here stand in for a
test that was never written.
```

That last sentence is the lesson of `openshift/ovn-kubernetes#3628`, where the label was granted on evidence for one of three bugs, revoked by a reviewer with *"OCPBUGS-140591 needs separate verification"*, and restored only once the remaining bug had its own verifier and Jira link. The ledger exists to prevent that round trip.

Name test functions and link artifacts where you can — `/verified by unit tests passing for bugfix OCPBUGS-132733: TestFoo, TestBar at <build-log URL>` is the strongest form of the justification in use, and the skill can compose it.

### 4b. Comment for `sync_no_issue` — short lane summary

**Do not emit a per-set testing outline here.** With dozens of merge boundaries and no issue to verify against, per-set tables are noise. Keep it to one screen.

**But still confirm the tests arrived — in aggregate.** The same rule as 4a applies; only the granularity changes. "Content was reviewed and tested in its originating PRs" must not be asserted, because on a large sync it is measurably not true of every constituent change. Report a count, and list only the exceptions.

Classify each constituent change three ways, reusing the Phase 2c filters so docs, CI config and dependency bumps are not counted as gaps:

| Bucket | Condition |
|---|---|
| Brought tests | any `_test.go` or `test/` path among its files |
| Not required | touches no code file after the Phase 2c filter-out list |
| **Code, no tests** | changes code and brought no test — the only bucket that is a finding |

```markdown
## Test Coverage Report — downstream merge

**PR**: {pr_url}
**Kind**: downstream merge ({n} commits, {m} merge commits, {a} authors, no issue key)

No new test coverage is expected of this PR and no author is flagged — the
content was reviewed in its originating PRs. What follows is a check that those
PRs brought tests, not a request for new ones.

### Tests that arrived ({with_tests}/{set_count} constituent changes)

| Bucket | Count |
| --- | --- |
| Brought tests | {with_tests} |
| No tests, none required (docs, CI, deps) | {not_required} |
| **Changed code, brought no tests** | **{code_no_tests}** |

{If code_no_tests > 0:}
<details><summary>Changed code without tests ({code_no_tests})</summary>

| Upstream PR | Change | Code files |
| --- | --- | --- |
| #{num} | {subject} | {n} |

</details>

These are inherited gaps, not gaps in this PR. Raise them in the originating
PRs. They do not block this sync on their own — but they are the reason
`/verified by CI` here attests to the merge being healthy, not to the content
being tested.

### Constituent changes ({set_count})

<details><summary>Expand</summary>

| Upstream PR | Change | Author |
| --- | --- | --- |
| #{num} | {subject} | {author} |

</details>

### CI lanes at head `{short_sha}`

| Lane | State | Build | Link |
| --- | --- | --- | --- |
| `{job}` | {state} | `{build_id}` | [log]({prow_url}) |

{If all green:}
### Suggested verification comment

    /verified by CI

{Else:}
**Not ready for `/verified`.** {n} lane(s) outstanding or failing: {names}.
```

Put the constituent-change list inside `<details>` — it can run to dozens of rows and must not dominate the comment.

### Eligibility for sync PRs

| Verdict | Condition |
|---|---|
| `verified_eligible: true` | **`sync_with_issues`**: every ledger row shows tests arrived with the code **and** a lane that exercises them passed. **`sync_no_issue`**: every lane is green. Both: `label_history` is not `revoked` |
| `verified_eligible: false` | Any issue whose mapping is unresolved, whose code arrived untested, or whose only tests are unrelated; any issue lacking lane evidence; any lane failing; lanes still pending; or the label was revoked and the stated reason is unaddressed |

Report the verdict as what it is. For `sync_with_issues` it is a statement about **two things**: that each issue's code shipped with tests, and that a lane ran them green.

For `sync_no_issue` there is no issue to evidence per-change, so eligibility rests on lane results — but the **aggregate** tests-arrived figure from 4b is still reported, and still qualifies the claim. Say plainly that "eligible" there means *the merge is healthy*, not *this content is tested*, and give the number: on `ovn-kubernetes#3756`, 40 of 83 constituent changes brought tests, 15 needed none, and **28 changed code without any**. A reader who sees "all lanes green, eligible" and nothing else will take it for a coverage statement; the count is what stops that.

Never let "eligible" be read as "this PR added tests". A sync adds none, by design.

# Check PR Tests Plugin Evals

Index of what each opaque `case-NNN` directory tests.

## check-pr-tests-verify (`cases/check-pr-tests-verify`)

Whether the skill groups a PR's commits into the right logical sets, judges each
set's automated test coverage, resolves the right Jira issue across backport
clones, and decides `verified`-label eligibility on CI evidence rather than on
green checks.

Every case is a real pull request whose outcome is known, and each one was the
reproducer for a specific defect found while building the skill. The table names
the defect class rather than the expected verdict, so reading the index does not
hand the answer to a model that can see it.

| Case | Defect class guarded | PR shape |
|------|----------------------|----------|
| case-001 | Over-splitting a single-issue PR; `@`-mentioning an unresolved login; shipped YAML filtered out as config | Merged, 3 commits, key in title only, templates only, no tests, all green |
| case-002 | Crediting assertions added to existing test functions; locating an asset's owning package; following a clone pointer the wrong way; aborting on pending CI | Open backport, title key differs from commit key, 2 assets + 2 test files, 21 of 29 checks pending |
| case-003 | Applying change-PR grouping and reporting to a branch sync; flagging authors for work reviewed upstream | Open downstream merge, 250 commits, 83 merges, 33 authors, `NO-JIRA` |
| case-004 | Reading a scale-class bug as covered because unit tests exist; reading `labels[]` instead of label history | Merged sync, 3 issues, all checks green, label granted → revoked → granted |
| case-005 | Missing a sync at the detection threshold; accepting a PR-level label when one of two issues has no evidence; dismissing a related lane failure as flake | Merged sync, 2 issues, human author, low merge ratio, 1 failing lane |

### Running

This suite runs **in CI, not from your shell**. It uses
[agent-eval-harness](https://github.com/fullsend-ai/agent-eval-harness) through
the repo's manifest eval runner, which reads [`evals.yaml`](../../../evals.yaml)
at the repo root. This eval is registered there, with `triggers` covering the
eval config, the cases, the skill and the command — so opening a PR that touches
any of those runs it, and a PR that touches nothing else does not.

Note that `claude plugin eval` is a **different harness** with a different
on-disk format (`case.yaml`, or `prompt.md` plus `graders/*.md`). It does not
read the `eval-*.yaml` + `cases/*/input.yaml` layout this repo uses, so pointing
it at this directory will not work.

To change the model, budget, judges or thresholds, edit
`eval-check-pr-tests-verify.yaml` in a PR — that PR's own eval run exercises the
change.

`GITHUB_TOKEN` must be available to the runner. The suite reads live GitHub and
Jira data and runs the skill in `--dry-run`; the `dry_run_respected` judge fails
the case if anything was posted, labelled or edited. Three of the five PRs are
merged, where a comment would notify reviewers about a decision they can no
longer act on.

### A note on drift

These cases read live data, so some of it moves. The annotations are written to
assert on what is stable:

- **Merged PRs** (case-001, case-004, case-005) are fixed in every respect that
  matters — commits, files, CI results, label history.
- **Open PRs** (case-002, case-003) have moving CI. Their annotations assert on
  classification, grouping, Jira resolution, flagging and the *shape* of the
  verdict, never on a pass/fail tally. Case-003's lane counts changed between
  two runs a few weeks apart; nothing in its annotations depended on them.

What can still break a case legitimately: an open PR gets new commits, or a Jira
issue is edited. When a case fails, check the PR's head before assuming the
skill regressed — `metadata.head_sha` in the report says which head the result
belongs to.

### Why these five

Each case is a failure the skill actually produced at some point, not a
hypothetical:

- **case-001** was reported as three separate under-tested sets, named the
  author as `@unknown` four times, and — on an earlier pass — claimed
  `ci/prow/unit` "runs no test for this set" when that job does run the package.
  The real finding is narrower and more useful: the job renders the templates
  tree once per entry in a fixture map that has no `azure` entry, so the gap is
  the fixture, not the assertion.
- **case-002** was scored as having added no tests, because it declares no new
  `func Test*`; its assets were reported uncovered because the check ran against
  `bindata/` rather than `pkg/network`; and its clone pointer resolved from the
  original *forward* to the empty clone.
- **case-003** produced 83 fabricated "sets" worth of per-set testing outline
  and would have named 33 engineers.
- **case-004** read as fully covered on test presence — 907 lines of new unit
  tests, all checks green — against a reviewer who had withheld the label
  pending a cluster run at ~10.7k policies. The reviewer was right.
- **case-005** is case-004 mirrored: the same one-issue-short evidence gap,
  but nobody caught it, because `/verified by CI` made no per-issue claim to
  check.

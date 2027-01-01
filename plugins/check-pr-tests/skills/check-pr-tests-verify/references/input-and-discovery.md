# Phases 1–2: input resolution and commit sets

### Phase 1: Input Resolution

The skill takes **exactly one** of `pr_url` or `jira_id`. Validate before doing any work.

#### 1a. Mutual exclusivity

| Supplied | Action |
|----------|--------|
| Neither | Exit with error (below) |
| Both | Exit with error (below) |
| `pr_url` only | Go to 1b |
| `jira_id` only | Go to 1c |

**Neither supplied**:
```
ERROR: No input given. Supply exactly one of:
  pr_url   - a GitHub PR URL, e.g. https://github.com/openshift/ovn-kubernetes/pull/3361
  jira_id  - a Jira issue key, e.g. OCPBUGS-12345
```

**Both supplied**:
```
ERROR: pr_url and jira_id are mutually exclusive - supply one, not both.
  pr_url:  {pr_url}
  jira_id: {jira_id}
Re-run with only the PR URL, or only the Jira ID.
```

Distinguish the two by shape: a value matching `^https?://github\.com/[^/]+/[^/]+/pull/[0-9]+` is a `pr_url`; a value matching `^[A-Z][A-Z0-9]+-[0-9]+$` is a `jira_id`. A value matching neither is an error naming both expected forms.

#### 1b. PR URL path

```bash
pr_data=$(gh pr view "$pr_url" --json title,author,number,url,state,headRefOid)
pr_title=$(echo "$pr_data" | jq -r '.title')
pr_author=$(echo "$pr_data" | jq -r '.author.login')
pr_number=$(echo "$pr_data" | jq -r '.number')
pr_state=$(echo "$pr_data" | jq -r '.state')
head_sha=$(echo "$pr_data" | jq -r '.headRefOid')
```

Extract the Jira key from the title using `([A-Z][A-Z0-9]+-\d+)`:
```bash
jira_key=$(echo "$pr_title" | grep -oE '[A-Z][A-Z0-9]+-[0-9]+' | head -1)
```

If the title has no Jira key, **do not exit**. Commit subjects are searched for keys in Phase 2, and a PR with no Jira key anywhere is still analysed — it simply has no Jira test context in Phase 4. Record `jira_key: null` and note it in the report.

When a key is found, optionally invoke `/jira:extract-prs` with it to see whether the Jira lists other PRs. **The analysed PR is always the one supplied** — any siblings are recorded in `metadata.resolution.other_prs` for the reader and are not fetched, classified or analysed. Then continue to Phase 2.

#### 1c. Jira ID path

Invoke `/jira:extract-prs` with the supplied `jira_id`. The skill returns JSON with a `pull_requests` array of objects carrying `url`, `state`, `title`, `isDraft`, `sources`, and `found_in_issues`.

**If no PR is found**, stop here and report plainly — this is a clean exit, not an error:

```
Nothing to analyze.

Jira {jira_id} has no linked pull request, so there are no commits to check.
If a PR exists, link it on the Jira issue, or re-run with its URL directly:
  pr_url=https://github.com/<org>/<repo>/pull/<number>
```

Emit the JSON report with `metadata.resolution.status: "no_pr_found"`, `commit_sets: []`, `commit_set_count: 0`, and `verdict.summary: "Nothing to analyze"`. Do not post a comment in either mode.

**If exactly one PR is found**, that is the analysis target.

**If several are found**, pick one and analyse only that one:
1. The PR whose title contains `jira_id`.
2. Failing that, the most recently updated.

List every PR not chosen in `metadata.resolution.other_prs` and record how the target was chosen in `metadata.resolution.reason`. Then fetch its metadata exactly as in 1b and continue.

**Exactly one PR is analysed per run.** PRs are not classified into upstream and downstream, no relationship between them is inferred, and no test is traced from one PR to another. If a sibling PR matters, run the skill against it separately. A PR in a repo with no Prow CI is handled by the error path in SKILL.md, not by a repo-origin rule here.

### Phase 2: Commit Set Identification

A single logical change is frequently spread across several commits that were never squashed. Judging the PR as a whole hides an under-tested change sitting beside a well-tested one, so group the commits first and judge each group on its own.

#### 2a. Fetch commits with their files

```bash
owner_repo=$(echo "$target_pr_url" | sed -E 's|https://github.com/([^/]+/[^/]+)/pull/.*|\1|')
pr_num=$(echo "$target_pr_url" | sed -E 's|.*/pull/([0-9]+).*|\1|')

commits=$(gh api "repos/${owner_repo}/pulls/${pr_num}/commits" --paginate \
  --jq '.[] | {sha: .sha, subject: (.commit.message | split("\n")[0]), author_login: .author.login, author_name: .commit.author.name, author_email: .commit.author.email, date: .commit.author.date}')
```

**Never coalesce a null `author.login` to a placeholder string.** GitHub returns `author: null` per-commit whenever the commit email does not resolve to an account at read time — common even when the PR-level author resolves fine. Coalescing to `"unknown"` renders a literal `@unknown` in the comment, which is a registerable GitHub handle: under `--execute` that notifies an uninvolved third party and names nobody useful.

Resolve the attribution in three steps, and record how it was resolved:

| Step | Source | `author_mentionable` |
|---|---|---|
| 1 | `commit.author.login` when non-null | `true` |
| 2 | PR-level `author.login`, **only if** every commit's `author_email` matches the PR author's and the PR author is not a bot | `true` |
| 3 | `commit.author.name` — plain text | **`false`** |

```bash
author_display=$(jq -r 'if .author_login then .author_login else .author_name end')
author_mentionable=$(jq -r 'if .author_login then "true" else "false" end')
```

Render `@{author_display}` **only** when `author_mentionable` is true. When it is false, render the bare name followed by `(no GitHub login resolved for these commits)` on first use. Never emit an `@` for a name that did not come from a `login` field, and never emit the string `unknown` as a person.

For each commit, fetch the files it touched:
```bash
for sha in $commit_shas; do
  gh api "repos/${owner_repo}/commits/${sha}" --jq '{sha: .sha, files: [.files[].filename]}'
done
```

**If the PR has no commits**, exit with an error — there is nothing to group.

#### 2b. Grouping algorithm

**The set is the issue being fixed, not the commit subject.** A contributor who stages one fix across four commits has made one change, and splitting on subject text punishes them for not squashing. Group by what the PR is *for*, and fall back to text only when no issue signal exists.

Apply these rules in order. The first rule that yields a grouping wins.

**Sync PRs are decided first and separately.** If 2d-i in [sync-and-merge-prs.md](sync-and-merge-prs.md) classifies the PR as `pr_kind: "sync"`, its sub-kind chooses the rule and the ordering below does not apply: `sync_with_issues` uses Rule 1 keyed on the **title's** issue keys, `sync_no_issue` uses Rule 2. A sync PR's commit subjects carry the keys of the constituent upstream changes — `ovn-kubernetes#3756` has `CORENET-7467`, `OKEP-6224`, `OKEP-6800`, `VMAAS-1746` and `VMAAS-1852` in its subjects while its title is `NO-JIRA`. Those keys belong to work already verified upstream; letting Rule 1 fire on them invents five bug-shaped sets for a PR that is verifying none of them.

**Rule 0 — Single-issue PR.** Collect every issue key (`[A-Z][A-Z0-9]+-[0-9]+`) from the PR title and from all commit subjects. If that set contains **exactly one** key, emit **one set containing every commit**, regardless of how much the subjects differ. `grouping_basis: "single_issue"`.

This is the common case and it must come first. In `machine-config-operator` the key lives in the PR title only and never in commit subjects; in `cluster-network-operator` it is in every commit subject. Both are one change, and Rule 0 groups them identically instead of letting house style decide.

**Count issues, not key strings.** A backport PR carries two keys that name one issue — the clone in the title and the original in the commit subjects (`cluster-network-operator#3277`: title `OCPBUGS-160450`, commits `OCPBUGS-140721`). Before concluding the set has more than one key, collapse clone pairs using the direction table in Phase 4-pre: if every key resolves to the same issue, Rule 0 fires with `grouping_basis: "single_issue"`. Without this the PR falls through to Rule 5 and is reported as `fallback_single_set` — the same one set, but described as a guess rather than the certainty it is.

**Rule 1 — Distinct issue keys in commit subjects.** When commit subjects carry two or more different keys, each key forms one set. Commits with no key attach to the nearest preceding keyed set. `grouping_basis: "jira_key"`.

**Rule 2 — Merge-commit boundary.** In a PR containing merge commits (`parents | length > 1`), each merged upstream PR is one logical change: group each merge commit with the commits it brought in. Use this for branch-sync and downstream-merge PRs, which carry no usable subject convention. `grouping_basis: "merge_boundary"`. See [sync-and-merge-prs.md](sync-and-merge-prs.md) — those PRs need different reporting as well as different grouping.

**Rule 3 — Fixup and review commits attach to the preceding set.** A commit whose subject matches any of these, case-insensitive, is a follow-up to the set immediately before it in commit order, not a change of its own:
```
^fixup!   ^squash!   ^amend!
address (review|comments|feedback)
review (comments|feedback)
apply suggestions
^(fix|fixing) (typo|lint|gofmt|nit)
^nit:
^rebase
```
If such a commit is the very first in the PR, it starts a set of its own. This rule applies on top of whichever of Rules 0–2 produced the sets.

**Rule 4 — Normalized subject.** Only when no issue key appears anywhere and there are no merge commits. Strip any leading key, conventional-commit prefix (`feat:`, `fix:`, `chore(scope):`) and trailing issue references, then lowercase and collapse whitespace. Commits sharing a normalized subject form one set. `grouping_basis: "normalized_subject"`.

**Rule 5 — Fallback.** Nothing above produced more than one group: emit a **single set** containing every commit, keyed `set-1`. `grouping_basis: "fallback_single_set"`.

#### 2b-i. Sanity valve

Subject-based grouping degrades badly on large PRs — a 250-commit sync PR yields well over a hundred single-commit "sets", which is not a finding but a failure to group.

After applying the rules, check:

```bash
too_many=$(( set_count > 10 ))
too_granular=$(( set_count * 2 > commit_count ))
```

If either holds **and** `grouping_basis` is `normalized_subject` or `fallback_single_set`, discard the grouping and emit a single set with `grouping_basis: "inconclusive"`. Say so plainly in the report: *"Commit subjects gave no reliable grouping signal; analysed as one set."* A single honest set beats a hundred fabricated ones.

The valve does **not** fire for `jira_key` or `merge_boundary` groupings — those are real signals, and a sync PR legitimately has many merge boundaries.

Record which rule produced each set in `grouping_basis` (`single_issue`, `jira_key`, `merge_boundary`, `normalized_subject`, `fallback_single_set` or `inconclusive`) so the report can explain the grouping rather than assert it.

#### 2c. Per-set aggregation

For each set, build:

| Field | Value |
|-------|-------|
| `set_id` | `set-1`, `set-2`, … in first-commit order |
| `grouping_basis` | which rule from 2b produced this set |
| `jira_key` | the Jira key for the set, or `null` |
| `commits` | array of `{sha, subject, author_login, date}` |
| `commit_count` | number of commits in the set |
| `authors` | unique `author_login` values across the set |
| `primary_author` | author of the first non-fixup commit — the person accountable for the change |
| `code_files` | union of non-test source files touched (filters below) |
| `test_files` | union of test files touched (patterns below) |
| `packages` | unique directories of `code_files` |

**Filter OUT** of `code_files`: anything under `vendor/`, `docs/`, `documentation/`; `go.sum`, `go.mod`, `.gitignore`; CI config (`.ci-operator/`, `ci-operator/`, `.github/`, `.prow/`); generated files (`zz_generated*`, `*_generated.go`); `Makefile`, `Dockerfile`, `Containerfile`.

**Filter IN** to `code_files`:

| Pattern | Why |
|---------|-----|
| `*.go` (not `vendor/`, not `*_test.go`) | Go source |
| `*.py` (not `site-packages/`, `.tox/`) | Python source |
| `*.sh` | Shell source |
| `*.service.yaml`, `*.timer.yaml`, `*.path.yaml`, `*.mount.yaml` | systemd units wherever they live |
| Any YAML that survives the shipped-asset test below | Rendered manifests, templates and embedded scripts |

#### The shipped-asset test

**A YAML file is code unless you can show it is not.** Do not maintain an allowlist of asset directory names — `templates/`, `manifests/`, `bindata/`, `assets/`, `static/`, `data/` and `config/` are all used for shipped content by different OpenShift repos, and a name missing from the list fails **silently and in the dangerous direction**: the file disappears from `code_files`, and a set whose `code_files` and `test_files` are both empty is marked `code_impacting: false` by 2d and reported as "nothing to test".

Apply this test to every changed YAML file, in order:

1. **Excluded outright** — already removed by the Filter OUT list (`vendor/`, `docs/`, CI config under `ci-operator/` or `.github/`, generated files). Not code.
2. **Repo metadata** — `OWNERS`, `.golangci.yaml`, `.goreleaser.yaml`, `renovate.json`, linter and tooling config at the repo root. Not code.
3. **Chart values and test fixtures** — `values.yaml`, anything under a `testdata/` or `test_data/` directory. Not code (the fixture is exercised by the test that loads it).
4. **Everything else is code.** If the diff touches a key under `spec:`, `template:`, `containers:`, `affinity:`, `contents:`, `script:`, `command:`, `data:` or `stringData:`, it is definitely code. If you cannot place it in categories 1–3, classify it as code and say so in `sufficiency_reason` — a false positive costs a reviewer one sentence of explanation, a false negative grants the `verified` label to untested behaviour.

**Do not treat shipped YAML as inert config.** In operator repos the shipped behaviour *is* the asset. In `machine-config-operator` a bash script inside `templates/.../opt-libexec-...-sh.yaml` and the systemd units that drive it reach every node. In `cluster-network-operator` the Deployment specs under `bindata/network/**` carry scheduling constraints — a `topologyKey` change there decides whether replicas can be scheduled at all. Both are product code; neither lives in a directory called `templates/` in both repos.

Two supporting detectors, neither of which is sufficient alone:

```bash
# Embedded shell: the YAML carries logic in a string value.
embeds_script=$(echo "$patch" | grep -cE '^[+-][[:space:]]*(if |then|fi$|for |done$|while |function |local |echo |exec |systemctl |nft |crictl |ip )')

# Shipped Kubernetes object: the YAML is a manifest or a template for one.
is_k8s_asset=$(echo "$patch" | grep -cE '^[+-][[:space:]]*(apiVersion|kind|spec|template|containers|affinity|topologyKey|replicas|nodeSelector|tolerations|volumeMounts|env):')
```

A non-zero count from **either** means the YAML is code. A zero count from both does **not** mean it is config — fall back to step 4 above.

**Test file patterns**: Go `*_test.go` (not under `vendor/`); Python `test_*.py`, `*_test.py` (not under `site-packages/`, `.tox/`).

```bash
test_files=$(echo "$set_files" | grep -E '(_test\.go$|(^|/)test_[^/]*\.py$|_test\.py$)' \
  | grep -v '^vendor/' | grep -v 'site-packages/' | grep -v '\.tox/')
```

#### 2d. A set that touches only filtered-out files

If a set's `code_files` and `test_files` are both empty — it only moved vendor, docs or CI config — mark it `code_impacting: false`. Such sets are reported but never counted as under-tested, and their author is never flagged.

#### 2e. Record the set count

`commit_set_count` is the number of sets produced by the grouping above. It is derived, never supplied — the skill takes no expected-count input and validates nothing against one. It appears in the user summary, the JSON report, and the PR comment, and is reported even when it is 1.

#### 2f. Important: CI granularity

Prow runs jobs against the **PR head**, not against individual commits. There is no per-commit CI result to look up. Per-set CI status in later phases is therefore derived by **test identity** — the tests belonging to a set are located in the head's CI run — not by separate job runs per set. State this in the report so a reader does not over-read per-set CI results as independent runs.

One consequence worth handling explicitly: if a set's tests do not appear in any completed job at the current head, report them as `not_run` rather than as passing.

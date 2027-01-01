# Phases 3–5: per-set coverage, Jira context, sufficiency

Every step here runs **once per commit set** from Phase 2. Skip any set marked `code_impacting: false`.

### Phase 3: Per-Set Coverage Inspection

#### 3a. Test functions added by the set

For each test file in the set, fetch the patch from the set's own commits — not the whole-PR diff, so a test added by a different set is not credited here:

```bash
for sha in $set_commit_shas; do
  patch=$(gh api "repos/${owner_repo}/commits/${sha}" \
    --jq ".files[] | select(.filename == \"${test_file}\") | .patch")

  go_test_funcs=$(echo "$patch" | grep -oE '^\+func (Test[A-Za-z0-9_]+|Benchmark[A-Za-z0-9_]+)' | sed 's/^+func //')
  py_test_funcs=$(echo "$patch" | grep -oE '^\+(def test_[A-Za-z0-9_]+|class Test[A-Za-z0-9_]+)' | sed 's/^+//;s/def //;s/class //')
done
```

**A new `func Test*` is not the only way to add coverage — and often not the best one.** Strengthening an existing test is frequently the correct change: it keeps one scenario in one place instead of bolting on a near-duplicate function. A detector that counts only new function declarations scores that work as zero, downgrades a well-tested set to `partial`, and tells the author they wrote no tests. They will stop reading the report.

So also count **assertions added inside existing test functions**:

```bash
# Assertion lines added by this set, in test files.
assertion_lines=$(echo "$patch" | grep -cE \
  '^\+.*\b(Expect|Eventually|Consistently|Assert|Require|require\.|assert\.|t\.Error|t\.Fatal|ginkgo\.By)\b')

# Recover the enclosing function from the hunk header: @@ -a,b +c,d @@ func Name(...)
enclosing=$(echo "$patch" | grep -oE '^@@.*@@[[:space:]]*func [A-Za-z0-9_]+' \
  | sed 's/.*func //' | sort -u)
```

Where the hunk header does not carry the function name, walk backwards through the patch body to the nearest preceding `func ` line.

Record on the set:

| Field | Meaning |
|---|---|
| `new_tests.functions_added` | brand-new `func Test*` / `Benchmark*` |
| `new_tests.assertions_added` | count of added assertion lines |
| `new_tests.functions_strengthened` | existing functions that gained assertions |
| `new_tests.files_modified` | test files the set touched |
| `new_tests.asserted_behaviour[]` | per test function: `{function, file, summary}` — see 3a-i |

#### 3a-i. Summarise what each test asserts

A row saying a test ran and passed does not tell a reviewer what it would have
caught. The `Suggested tests` table already demands a `What to Assert` value for
every test the skill asks someone to write; answer the same question for the
tests it is crediting.

For each function in `functions_added` or `functions_strengthened`, write one
sentence naming the behaviour the added lines pin down, and record it as
`asserted_behaviour[].summary`.

**Summarise only from lines this set added.** Three rules, because the raw
matches are noisier than they look:

1. **Drop setup and boilerplate.** `Expect(config.PrepareTestConfig()).To(Succeed())`,
   `Expect(err).ToNot(HaveOccurred())`, `require.NoError(t, err)` and fixture
   construction are scaffolding, not the claim under test. In a real example
   from `ovn-kubernetes#3628`, two of six matched lines were scaffolding.
2. **Name the specific claim, with its values.** "Required anti-affinity
   `ConsistOf` exactly one term on `LabelHostname`; Preferred exactly one
   `Weight: 100` term on `LabelTopologyZone`" — not "checks anti-affinity". The
   matcher matters: `ConsistOf` fails on an extra or missing term where
   `NotTo(BeNil())` passes either way, and that difference is frequently the
   whole point of the change.
3. **Never infer from the function's name.** A name describes intent; the
   assertions describe what is enforced. Where they disagree the assertions win,
   and saying so is a useful finding.

**Abstain when the set did not touch the test.** An existing test the set did
not modify has no added lines to read, so there is nothing to summarise without
reading the whole function. Record `summary: null` and render *"Not determined —
test not touched by this set"*. Do not guess: a plausible but wrong statement
about what a test enforces is worse than a blank, because it reads as verified
fact in a report whose value is that its claims are checkable.

**A set with a non-zero `assertions_added` against its own changed code has added coverage.** Treat it exactly as you would a new test function when assigning `sufficiency` in 5b — `sufficient` if the required test types are met, not `partial`. Reserve the "test infrastructure updated without new tests" downgrade for sets that touch helpers and fixtures while adding no assertions at all.

In the report, say which kind it was: `Change: new function` or `Change: assertions added`. The distinction is informative; it is not a ranking.

#### 3b. Same-package check

A test file in a different package from the code it supposedly covers is weak evidence. For each package in the set's `code_files`, check whether any of the set's `test_files` sits in that same directory:

```bash
for pkg in $set_packages; do
  matching=$(echo "$set_test_files" | grep "^${pkg}/")
done
```

Record `same_package_coverage` as the list of packages that have a matching test file, and `uncovered_packages` as those that do not.

#### 3b-i. Assets: check the owning package, not the asset's directory

For a **shipped asset** — the YAML admitted to `code_files` by the shipped-asset test in Phase 2c — "same directory" is the wrong question. `bindata/network/node-identity/managed/node-identity.yaml` is rendered by Go in `pkg/network`, so `pkg/network` is exactly where its test belongs. Running 3b against the asset's own directory reports it uncovered while perfectly targeted assertions exist one package away.

Resolve the **owning package** first, then run 3b against that. Use the GitHub contents API — no checkout and no `git` are required, so this behaves identically whether a person, a bot, or a CI step invokes the skill.

**Step 1 — strip the asset root.** Drop the first path element (`bindata/`, `templates/`, `manifests/`, `assets/`, …) to get the path as the rendering code refers to it:

```
bindata/network/node-identity/managed/node-identity.yaml
  → rel_dir = network/node-identity/managed
```

**Step 2 — find the candidate source file by name.** Rendering code is conventionally named after the asset it renders, with hyphens as underscores:

```bash
slug=$(basename "$rel_dir" | tr '-' '_')          # node_identity
parent=$(basename "$(dirname "$rel_dir")" | tr '-' '_')
```

List plausible source directories and look for `${slug}.go` or `${parent}.go`:

```bash
gh api "repos/${owner_repo}/contents/${srcdir}" --jq '.[].name' 2>/dev/null \
  | grep -E "^(${slug}|${parent})\.go$"
```

Try the repo's main source roots in order — `pkg`, `go-controller/pkg`, `internal`, `cmd` — walking one level where needed.

**Step 3 — confirm the reference.** Fetch the candidate and check it names the asset directory as a string literal:

```bash
gh api "repos/${owner_repo}/contents/${candidate}" --jq '.content' \
  | base64 -d | grep -qF "\"${rel_dir}\"" && owning_package=$(dirname "$candidate")
```

Where the exact directory does not appear, retry with progressively shorter prefixes — rendering code often references a parent directory and appends the leaf at runtime (`filepath.Join(manifestDir, "network/multus-admission-controller")` renders files nested below it).

**Step 4 — abstain rather than guess.** If no candidate confirms, set `owning_package: null`, leave the asset **out of `uncovered_packages`**, and report:

> *Could not locate the code that renders `{asset}`; coverage for it is undetermined.*

This is the important half of the rule. An unresolved renderer is a gap in the skill's knowledge, not evidence that a test is missing, and reporting it as uncovered manufactures a finding. A set whose only unresolved packages are assets must not be rated `insufficient` on that basis alone.

Record `owning_package` and `owning_package_resolution` (`"name_match_confirmed"`, `"prefix_match_confirmed"` or `"unresolved"`) per asset, and say in the report which package was checked: *"`bindata/network/node-identity/managed` is rendered by `pkg/network`; its test is `pkg/network/node_identity_test.go` — correctly placed."*

#### 3c. Existing coverage already in the repo

Tests the set did not touch may still exercise its code.

1. **Same-package test files not in the set**:
   ```bash
   for pkg_dir in $set_packages; do
     gh api "repos/${owner_repo}/contents/${pkg_dir}" --jq '.[].name' 2>/dev/null | grep '_test\.go$'
   done
   ```

2. **Function-level coverage** — extract functions the set added or modified, then look for them in existing tests:
   ```bash
   changed_funcs=$(echo "$set_diff" | grep -oE '^\+func ([A-Za-z][A-Za-z0-9_]*)' | sed 's/^+func //' | sort -u)
   for func_name in $changed_funcs; do
     gh search code "repo:${owner_repo} path:*_test.go ${func_name}" --json path --jq '.[].path' 2>/dev/null
   done
   ```

3. **E2E coverage** for the component:
   ```bash
   component_name=$(basename "$owner_repo" | sed 's/^cluster-//' | sed 's/-operator$//')
   gh search code "repo:openshift/origin ${component_name}" --filename '_test.go' --json path --jq '.[].path' 2>/dev/null
   ```

Record as `existing_tests.{same_package_tests,functions_covered,e2e_tests}` on the set.

### Phase 4: Jira Test Context

Runs once per distinct Jira key **taken from the commit sets**, then attaches to each set carrying that key. Sets with `jira_key: null` skip this phase and rely on diff analysis alone.

#### 4-pre. Key off the set, and follow backport clones

Two rules, in order. Both exist because a backport PR carries *two* issues and the wrong one is usually empty.

**Rule A — the set's key wins over the PR title's key.** Reuse the issue fetched in Phase 1 **only when its key equals the set's key**; otherwise fetch the set's key. Never attach an issue whose key differs from the set's own.

On `openshift/cluster-network-operator#3277` the PR title carries `OCPBUGS-160450` and every commit carries `OCPBUGS-140721`. Reusing the Phase 1 fetch attaches the wrong issue.

**Rule B — resolve the clone to its original.** OpenShift backports are mechanical clones: the clone holds the branch-specific state and *no verification evidence*, while the original holds the description, the QA record and the scale figures. Detect and follow:

**Establish direction before following anything.** Every clone pointer is directional, and two of the three available signals name the *clone*, not the original. Following one blindly walks original → clone, which lands on the empty issue — the exact failure this rule exists to prevent, inverted.

| Signal | Lives on | Names | Use for origin? |
|---|---|---|---|
| Description `This is a clone of issue KEY` | the **clone** | the original | **Yes** — strongest |
| `Cloners` link, `outwardIssue` ("clones") | the **clone** | the original | **Yes** |
| `Cloners` link, `inwardIssue` ("is cloned by") | the **original** | the clone | **No** — stop, you are already on the original |
| Label `jlp-<branch>:KEY` | the **original** | the clone | **No** — stop, you are already on the original |
| Label `chai-backport` | the **clone** | — | Hint only |

```bash
# 0. Am I already the original? Two signals say yes - if either fires, do not follow.
is_origin=$(jq -r '[(.fields.labels[]? // empty | select(test("^jlp-[^:]+:[A-Z][A-Z0-9]+-[0-9]+$"))),
                    (.fields.issuelinks[]? | select(.type.name=="Cloners") | .inwardIssue.key // empty)]
                   | length' <<<"$issue")
[ "$is_origin" -gt 0 ] && origin=""   # already the original; skip 1 and 2

# 1. explicit pointer in the clone's description (strongest)
origin=$(jq -r '.fields.description // ""' <<<"$issue" \
  | grep -oE 'clone of issue ([A-Z][A-Z0-9]+-[0-9]+)' \
  | grep -oE '[A-Z][A-Z0-9]+-[0-9]+' | head -1)

# 2. Cloners link - outwardIssue ("this issue CLONES X"), never inwardIssue
[ -z "$origin" ] && origin=$(jq -r '[.fields.issuelinks[]?
  | select(.type.name == "Cloners") | .outwardIssue.key // empty][0] // ""' <<<"$issue")
```

A `chai-backport` label or a summary beginning `[release-X.Y]` is a supporting hint only — never follow on those alone.

**Sanity check the result.** The original must not itself look like a clone of the issue you started from. If `origin` resolves to an issue that carries `jlp-*:{starting_key}`, you have followed a forward pointer: discard it and keep the starting key. Verified live against `OCPBUGS-140721` (original, `Verified`, carries the QA evidence, labelled `jlp-release-5.1:OCPBUGS-160450`) and its clone `OCPBUGS-160450` (`New`, no comments, labelled `chai-backport`, description begins `This is a clone of issue OCPBUGS-140721`).

When an origin resolves, fetch it and **merge** the two. Each issue is authoritative for different fields:

| Field | Take from | Why |
|---|---|---|
| `status`, target version, assignee | **clone** | branch-specific state; the clone is what ships on this branch |
| description, acceptance criteria | **origin** | the clone's description is a quoted copy |
| `testing_performed[]` | **origin** | where QA recorded the evidence |
| `required_test_types` | **origin** | derived from the real problem statement |
| `has_manual_verification` | **origin** | |
| `is_scale` detector input | **origin** | scale figures appear in the original report |

Record all three facts so the report can explain itself: `jira_key` (the set's key), `jira_key_origin` (or `null`), and `jira_resolution` — one of `"direct"`, `"followed clone pointer"`, `"followed backport label"`, `"followed Cloners link"`.

**Guard.** If the set's key and the PR title's key differ and neither resolves as a clone of the other, keep the set's key and report the discrepancy rather than silently choosing. Do not follow a clone pointer more than **two** hops — a backport of a backport resolves to the nearest original that carries evidence, and a cycle means stop and report.

Use the MCP `getJiraIssue` tool. Inspect three sources:

**4a. Description** — acceptance criteria, explicit test-type mentions ("unit test", "e2e", "conformance", "functional", "performance", "scale", "integration"), and the nature of the change, which implies the test types:

| Nature of change | Required test types |
|---|---|
| Performance regression (latency, throughput, CPU, memory) | `unit` + `e2e_performance` |
| API behavior change | `unit` + `functional` |
| Network policy / cluster-level | `unit` + `e2e` |
| Data race / concurrency | `unit` |
| UI / console change | `functional` + `e2e` |
| systemd unit / ignition template / embedded script | `unit_template_render` + `e2e` |
| **Scale, load or resource exhaustion** | `unit` + **`e2e_scale`** |

`unit_template_render` means the template is rendered by the unit suite and asserted on — the units produced, their enablement and timer intervals — and, where the template embeds a script, that script executed against stub binaries. It is a real, cheap test type; "it's only a template" is not a reason to expect no automated coverage.

#### Scale and performance bugs: unit tests are not verification

A bug that only manifests **at volume or under timing pressure** is not verified by a unit test, however good that test is. The unit test proves the code path is correct; it does not prove the path stays correct at the load that triggered the bug. Both classes behave identically for this purpose and are handled by one rule:

| Class | Symptom | Required |
|---|---|---|
| **Scale** | breaks past some object count — OOM, sync timeout, panic at volume | `unit` + `e2e_scale` |
| **Performance** | still correct, but too slow — latency, throughput, CPU or memory growth | `unit` + `e2e_performance` |

Detect from the Jira text, not from the diff. Two pattern groups, one rule:

```bash
is_scale=$(echo "$jira_summary $jira_description" | grep -ciE \
  'at scale|under load|[0-9],?[0-9]{3,}[[:space:]]+(objects|policies|pods|nodes|networks|routes)|OOM|out of memory|resource exhaustion|timeout.*sync|sync.*timeout|panic.*(load|scale)|CrashLoopBackOff')

is_perf=$(echo "$jira_summary $jira_description" | grep -ciE \
  'p[0-9]{2} latency|latency (spike|regress|increase)|throughput (drop|regress|decrease)|slow(er|ness|down)?|degrad(ed|ation)|takes [0-9]+ ?(s|sec|m|min)|CPU (spike|exhaustion|consum|usage)|memory (leak|growth|usage)|regress.*(performance|latency|throughput)')
```

Supporting signals: a `*:Scale` or `*:Perf` label, severity Critical or Blocker on a bug whose symptom is degradation rather than wrong output, and an explicit object count or timing figure anywhere in the report.

When **either** fires and no lane of the matching kind covers the set:

- record `testing_gaps: ["{scale|performance} behaviour not covered by an automated lane"]`
- set `sufficiency: "partial"`, never `sufficient`
- in the report, name the figure from the issue — the object count, or the latency or throughput number — and say which lane would be needed
- if Jira records a **cluster reproduction** of the condition, report it under `suggested_manual_testing` with `already_performed: true` — it is the verification of record even though it does not confer `verified_eligible`

Keep the two labelled separately in `required_test_types`: a scale lane at 10k objects does not establish a latency budget, and a performance lane at normal volume does not establish behaviour at 10k objects.

**When both fire, the requirement is one combined lane — not two.** This is the common shape for the worst bugs, and getting it wrong is expensive in the safe-looking direction. `OCPBUGS-140591` is the case: the cluster has ~10,738 MultiNetworkPolicies (scale) *and* `ovnkube-node` must reach ready inside a ~5-minute initial-sync window (performance). A scale lane that creates 10k policies but asserts no deadline passes. A performance lane that measures sync time at normal volume passes. **Both pass, and the bug ships.** Only a lane that runs at the triggering volume *and* asserts the timing bound verifies it.

So record `required_test_types: ["unit", "e2e_scale", "e2e_performance"]` but state the requirement as a single sentence naming both figures — *"sync completes within 5 minutes at ~10k MultiNetworkPolicies"* — so nobody satisfies it by building two lanes that each miss the interaction.

**Do not fire on text describing a different issue.** Bug descriptions routinely summarise related issues, and those summaries carry the same vocabulary. `OCPBUGS-140591`'s description contains the word *slow* only inside its account of `OCPBUGS-120706` — *"ARO 4.20, standard NetworkPolicy slow NBDB apply on new nodes; node stayed Ready, no runtime panic"* — which is explicitly a **different** scenario. Match against the issue's own problem statement, actual results and expected results; skip passages that introduce another key. A detector that reads quoted context attributes a symptom the bug does not have.

This rule exists because of `openshift/ovn-kubernetes#3628`, OCPBUGS-140591: a panic and sync timeout at roughly 10,700 MultiNetworkPolicies, shipped with a new 628-line unit test file. On test presence alone the issue reads as fully covered, and the skill would have disagreed with the reviewer who withheld the `verified` label pending a cluster run. The reviewer was right. Where a human overrides the automated standard, the mapping above is usually what the skill was missing.

**4b. Comments** — QA verification evidence ("Verified", "Tested on", cluster version strings, performance numbers), what kind of testing was done, who did it (QA Contact vs developer vs bot), and any stated gaps ("needs e2e", "no automation for this", "TODO: add test").

**4c. Metadata** — labels (`*:Scale` implies performance testing, `*:E2E` implies E2E, `TestBlocker` means existing tests are affected), whether a QA Contact is assigned, severity (Critical/Blocker widens expected coverage), issue type (bugs need regression tests, enhancements need feature tests), and components.

**4d. Output** — a `jira_test_context` object per key with `required_test_types`, `testing_performed[]` (each with `type`, `performed_by`, `details`, `automated`), `testing_gaps[]`, `has_manual_verification`, and `reasoning`.

### Phase 5: Sufficiency Verdict and Guidance

#### 5a. Classify the set's change

| Category | Test required? | Reasoning |
|----------|----------------|-----------|
| **Dependency bump only** | Likely no | Existing tests exercise the dependency |
| **Bug fix** (logic change in existing function) | Yes | Regression test should prove the fix works |
| **New feature** (new functions, new files) | Yes | New behavior needs coverage |
| **API change** (interface or type changes) | Yes | Contract changes must be tested |
| **Template logic** (systemd unit, ignition template, embedded script) | Yes | Ships to every node; renderable and assertable in the unit suite |
| **Scale / load fix** (panic, timeout or exhaustion at volume) | Yes — `e2e_scale`, not `unit` alone | A unit test proves the path; only a scale lane proves it holds at the triggering volume |
| **Performance fix** (latency, throughput, CPU or memory regression) | Yes — `e2e_performance`, not `unit` alone | A unit test proves the path is correct; only a performance lane proves it is fast enough |
| **Config/infra change** (Dockerfile, CI config, Makefile) | Likely no | Not unit-testable; CI pipeline validates |
| **Refactor** (no behavior change) | Likely no | Existing tests should still pass |

Classify from the set's own diff: were functions added, modified, or only moved; is the change purely mechanical. A set whose files are templates but whose diff only changes a comment or a label is `config_infra`; one that changes a unit's behaviour, a timer interval, or script logic is `template_logic`.

Cross-reference `jira_test_context`: if Jira requires a test type the set does not provide, that is a **test type gap** even when some tests exist.

**Manual verification never counts as coverage.** `has_manual_verification` records that a human confirmed the fix works. It is evidence for a reviewer, and it belongs in the report, but it contributes nothing to `sufficiency` and nothing to `verified_eligible`. A change verified only by hand is `insufficient` exactly as if it had no verification at all — the difference is what the report recommends, not the verdict.

#### 5b. Sufficiency verdict

Assign each set exactly one `sufficiency`:

Only **automated tests that run in CI and pass** count toward coverage. Manual testing, QA sign-off, a Jira status of Verified, and a `verified` label already on the PR are all disregarded here.

| Verdict | Conditions |
|---------|------------|
| `sufficient` | Automated tests cover the set's changed code — added by the set or already in the repo — **and** every `required_test_types` entry has automated coverage, **and** those tests run and pass in CI |
| `partial` | Automated coverage exists but is incomplete: some but not all required test types, or tests that exist but do not run in this repo's CI |
| `insufficient` | `test_required == true` and no automated test covers the set's changed code, **or** the only verification is manual |
| `not_required` | Dependency bump, docs, or config/infra with no behaviour change |

Record `sufficiency_reason` naming the specific packages, functions or units that drove the verdict — not a generic sentence. When the set was verified manually, say so in the reason *and* keep the verdict `insufficient`.

**Tests in a separate PR** do not make this set `sufficient`. If a linked PR adds the missing tests, record it as `related_test_prs[]` with its state and note it in the report, but the verdict for this set stays `insufficient` until those tests are merged and passing in this repo's CI.

#### 5c. Flag the author

For every set whose `sufficiency` is `insufficient`, record a flag:

```json
{
  "set_id": "set-2",
  "primary_author": "<github login>",
  "all_authors": ["<github login>", "..."],
  "commit_count": 3,
  "reason": "Modified pkg/ovn/policy.go (addPolicy, removePolicy) with no test changes and no existing test referencing either function",
  "uncovered_packages": ["pkg/ovn"]
}
```

Collect these into `flagged_authors` at the report root. Rules:
- Flag the `primary_author` — the author of the first non-fixup commit in the set. List co-authors in `all_authors` without flagging them individually.
- Never flag on a `partial` verdict; name the gap instead and leave attribution out.
- Never flag a set with `code_impacting: false`.
- If one author is flagged for several sets, list each set separately rather than merging — the sets are different changes.
- Keep the wording factual: state what was changed and what coverage is missing. No judgement of the person.

#### 5d. Generate test guidance

For every set with `sufficiency` of `insufficient` or `partial`, produce **two separate lists**. They answer different questions and must not be merged: one says what to add to the code, the other says what a human should check by hand.

#### `suggested_automated_tests[]` — what to add to the repo

Each entry needs `test_idea`, `source`, `test_type`, `suggested_location`, and `what_to_assert`. A suggestion without a file path and an assertion is not actionable.

**Source 1 — the set's diff** (`source: "code_diff"`): a unit test per added function; a regression test per modified function asserting the new behavior; for deleted code, a test confirming the removed behavior no longer occurs. For `template_logic` sets, suggest rendering the template in the unit suite and asserting on the output, plus executing any embedded script against stub binaries. Use the real package path and the repo's existing test-file naming.

**Source 2 — Jira description** (`source: "jira_description"`): turn reproduction steps into a programmatic test and expected results into assertions. Use labels and components for naming, e.g. `SDN:Scale` implies a `[sig-network]` e2e test.

**Source 3 — automating what was done by hand** (`source: "jira_manual_testing"`): for each `testing_performed` entry with `automated == false`, propose the automated equivalent of that exact check. Manual CPU measurement becomes a benchmark or an e2e metrics assertion; a manual "flush the rules and watch them come back" becomes a script test against stubs.

**Deduplication**: where a `code_diff` suggestion overlaps a `jira_manual_testing` one, merge them and keep the `jira_manual_testing` source — it carries richer context.

#### `suggested_manual_testing[]` — what a human should verify

Manual testing does not make a set eligible, but it is still the right thing to ask for while automation is missing, and recording it tells QA what to cover. Each entry needs `scenario`, `steps`, `expected_result`, and `already_performed` (true when Jira shows this was done, with `performed_by`).

Derive these from the Jira `testing_performed` entries, the reproduction steps in the description, and the behaviours the diff changes that no automated test can reach. Where Jira already records the manual run, mark `already_performed: true` and credit the person — the report should show the work was done, while the verdict still reflects that it was not automated.

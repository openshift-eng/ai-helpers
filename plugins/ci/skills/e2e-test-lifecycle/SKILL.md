---
name: e2e-test-lifecycle
description: Manage OpenShift Ginkgo e2e test suite membership and lifecycle promotion using explicit ote.Suites declarations, Sippy stability data, and agent-driven shard rebalancing
---

# E2E Test Lifecycle Management

Manage OpenShift Ginkgo e2e tests under the four-suite model — `candidate`,
`active`, `stable`, `minimal` — where **suite membership is the only lifecycle
concept**. Each test declares the suites it belongs to directly with
`ote.Suites(...)`; a scheduled lifecycle agent promotes tests forward on
measured evidence by opening pull requests, and rebalances shards by rewriting
suite names. Tests are never demoted.

This skill implements the conventions defined in the **"Test Suites"**
enhancement (openshift/enhancements). When guidance here conflicts with older
material, the enhancement is authoritative.

## When to Use This Skill

Use this skill when you need to:

- Assign a candidate shard to a new conformance test
- Promote a test from `candidate` to `active`, or `active` to `stable`
- Designate a stable test as core (`minimal`)
- Rebalance shards (`active-01`, `stable-02`, etc.) based on job runtime data
- Register a new shard (origin static suite + `openshift/release` CI job)
- Seed suite membership for an existing repo's tests during migration
- Declare or review a dedicated suite (own-job tests such as etcd scaling)
- Audit suite membership for a component or SIG
- Notify owning teams about broken or stalled `candidate` tests
- Evaluate whether a test first appeared outside `candidate` without an
  approved override

## Prerequisites

1. **Repository context**: typically `openshift/origin`, an OTE component
   repo, or `openshift/kubernetes` (special-cased below). The lifecycle agent
   works from **source** — it never runs `openshift-tests` and needs no
   cluster. Building a repo's test binary is only needed to list/verify
   tests (see [Listing a Repo's Tests](#listing-a-repos-tests)).

2. **Sippy and BigQuery access**: for test pass rates, first appearance,
   per-variant results, Component Readiness regressions, and test durations
   (used for promotion and shard-balancing decisions). See
   [Querying Sippy for Promotion Decisions](#querying-sippy-for-promotion-decisions)
   for which skill provides each.

3. **Repository list**: the authoritative list of test-producing repositories
   is the set of static OTE extensions registered in origin. Start from that
   list and walk each repository's test source.

## The Suite Model

```text
candidate --(3 weeks, >=95%)--> active --(2 releases, >=98%)--> stable --(designated core)--> minimal
```

| Suite | Contains | Runs on | Component Readiness | Promotion out |
|-------|----------|---------|---------------------|---------------|
| `candidate` | New and recently-added tests, plus today's informing tests | Dedicated periodic jobs only | No | Agent: at least 3 weeks in `candidate`, `>= 95%` pass rate |
| `active` | Tests graduated from `candidate`; existing flaky tests | Periodic jobs only | Yes | Agent: `>= 98%` pass rate, at least 2 OCP releases since first appearance, no per-variant regressions |
| `stable` | Tests with proven stability | Payloads and periodics | Yes | Human or agent designates the test as critical product functionality |
| `minimal` | Core cluster functionality; logically part of `stable` | Presubmits, payloads, periodics, and every `stable-01` run | Yes | — |

Key properties:

- **Membership is explicit and per test.** A test declares its suites with
  `ote.Suites(names...)`, which emits one reserved-prefix Ginkgo label per
  suite. Ginkgo labels are not part of the test name, so changing a test's
  suites never changes its name or breaks its history — unlike the legacy
  conformance name strings (`[Suite:openshift/conformance/...]`), which are
  deprecated. The label encoding
  (Ginkgo labels cannot contain `/`) is encapsulated in OTE: `ote.Suites`
  encodes, `ote.GetSuites` decodes, and `ote.SuiteQualifier(name)` builds
  a suite's selection expression from the plain suite name.
- **Gating is per job, not per test.** Whether a failure matters is a
  property of where the suite runs (see the table), not a per-test flag.
  `candidate`/`active` never run on payloads or presubmits; `stable` and
  `minimal` gate payloads.
- **`minimal` is part of `stable`.** It exists in both modes and is never
  sharded. Each mode's `minimal` declares that mode's `stable-01` as its
  parent, so a `stable-01` run includes all of `minimal`. A test promoted to
  `minimal` *moves* out of its stable shard instead of being listed in both.
  Presubmits run `minimal` directly.
- **No demotion, ever.** A test that starts failing is a regression (caught
  by Component Readiness; a release blocker for `stable`/`minimal`), not
  grounds to move it back. Neither the agent nor humans demote tests.
- **Suite names carry mode and shard**: `openshift/conformance/parallel/active-02`,
  `openshift/conformance/serial/stable-01`. Every sharded suite starts with a
  single `01` shard; the agent adds shards only when a suite's runtime
  demands it. `minimal` is never sharded.

### Native Informing()/Blocking() Handling

OTE's native per-test lifecycle (`Informing()` / `Blocking()`) is **not**
replaced: other systems still consume it, and a test keeps whatever it
already declares. The executor reads that field to decide whether a failure
is fatal, and it **defaults to blocking** when absent. Suite membership and
this field are tied together by a single agent action:

> When promoting a test out of `candidate` (into `active`), the agent removes
> any `Informing()` the test carries. It never adds `Informing()` or
> `Blocking()` anywhere.

Consequences: `candidate` tests keep whatever native lifecycle they have
(their failures are harmless regardless, because `candidate` runs only in
dedicated periodics); `active`/`stable`/`minimal` tests never carry
`Informing()`, so they are natively blocking — `active` reddens its periodic
(seen by Component Readiness) without gating payloads, and `stable`/`minimal`
gate payloads. CodeRabbit flags inconsistencies (for example an `active` test
still carrying `Informing()`) in review; there is no build-time check.

## Declaring Suites

A test declares its suites inline at its own definition:

```go
g.It("should do the thing", ote.Suites("openshift/conformance/parallel/candidate-03"), func() { ... })
```

Before writing `ote.Suites(...)` into a repository:

- **The repo must vendor an OTE version that has it.** `Suites`,
  `SuiteQualifier`, and `GetSuites` were added in
  openshift-eng/openshift-tests-extension#89 (merge commit `0ad6a1d`). If
  the repo pins an older OTE, the first suite-assignment PR into it must also
  bump the dependency (`go get github.com/openshift-eng/openshift-tests-extension@<sha>`,
  `go mod tidy`, `go mod vendor`) and commit any newly vendored files.
- **Import alias.** Use the alias origin uses throughout:
  `ote "github.com/openshift-eng/openshift-tests-extension/pkg/ginkgo"`. Add
  the import if the file does not already have it.
- **Suite names are restricted.** A name may contain only letters, digits,
  `-`, `_`, and `/`; in particular it must not contain `.`. `ote.Suites`
  panics on any other name, and because decorators run while the Ginkgo tree
  is built, a bad name makes the **whole test binary** fail to list or run,
  not just that one test. Check every name you write, especially names of
  new shards and dedicated suites.
- **Keep the decorator on the `g.It` line**, as in the example above:
  `g.It("name", ote.Suites("openshift/conformance/parallel/candidate-03"), func() {`.
  Putting `ote.Suites(...)` on
  its own line makes gofmt re-indent the whole test body, which turns a
  one-line change into hundreds of changed lines and buries the real edit in
  review and `git blame`. If the `g.It` already has decorators on their own
  lines (for example `ote.Informing()`), add `ote.Suites(...)` alongside them
  instead.

Origin defines the lifecycle suites in its static suite table. Because
membership is declared on the test, each suite's qualifier is a trivial
lookup that can be generated rather than hand-written. When registering a
shard, copy the run settings from the existing conformance suite of the same
mode, and do not set `Parents` (`minimal` is the one exception, below):

```go
// parallel shards: settings from openshift/conformance/parallel
ginkgo.TestSuite{
    Name:                 "openshift/conformance/parallel/stable-01",
    Description:          templates.LongDesc(`...`),
    Qualifiers:           []string{withStandardEarlyOrLateTests(ote.SuiteQualifier("openshift/conformance/parallel/stable-01"))},
    Parallelism:          30,
    MaximumAllowedFlakes: 15,
}

// serial shards: settings from openshift/conformance/serial
ginkgo.TestSuite{
    Name:        "openshift/conformance/serial/stable-01",
    Description: templates.LongDesc(`...`),
    Qualifiers:  []string{withStandardEarlyOrLateTests(ote.SuiteQualifier("openshift/conformance/serial/stable-01"))},
    Parallelism: 1,
    TestTimeout: 40 * time.Minute,
}
```

Re-read those two suites in `pkg/testsuites/standard_suites.go` before
copying, in case their settings have changed. Register the `01` shard of
`candidate`, `active`, and `stable` for each mode; add further shards only
when runtime demands it (see [Shard Management](#shard-management)).

Register `minimal` for each mode with the same settings, plus that mode's
`stable-01` as its parent so `stable-01` includes it:

```go
ginkgo.TestSuite{
    Name:                 "openshift/conformance/parallel/minimal",
    Description:          templates.LongDesc(`...`),
    Parents:              []string{"openshift/conformance/parallel/stable-01"},
    Qualifiers:           []string{withStandardEarlyOrLateTests(ote.SuiteQualifier("openshift/conformance/parallel/minimal"))},
    Parallelism:          30,
    MaximumAllowedFlakes: 15,
}
```

Static suite qualifiers apply across all extension binaries, so tests from
any repository can join any registered suite.

**Result attribution.** Because a test's suite never appears in its name, the
suite a run executed is reported as a JUnit property on the testsuite
element — `openshift-tests:selected-suite`, carrying the full suite name
(e.g. `openshift/conformance/parallel/active-02`, which already encodes the
stage and shard). Sippy and Component Readiness attribute results from this
property, so a test's result history is unaffected by promotion or shard
rebalancing.

**Validation** is CodeRabbit's job in PR review (membership consistency:
exactly one lifecycle suite/shard per test, no lifecycle+dedicated overlap,
`[Serial]` matches the suite's mode). Standard `[Early]`/`[Late]` tests are
the exception (see below). There is no run-time validation. When editing
suites by hand, self-check the same rules before opening the PR.

### `[Early]` and `[Late]` Tests

A **standard** `[Early]`/`[Late]` test is one whose full name contains
`[Early]` or `[Late]` and that is tagged `[Suite:openshift/conformance/parallel`
— that is, it is not `[Serial]` and was not already tagged for another suite.
The marker can come from the `It` text or from an enclosing
`Describe`/`Context`, so check the full test name from `list` output, not
just the `It` string.

- **Never write `ote.Suites(...)` on a standard `[Early]`/`[Late]` test.**
  Every lifecycle suite includes them through its qualifier
  (`withStandardEarlyOrLateTests(...)`, as in the registration example
  above), so they run in every lifecycle job. They are exempt from the
  one-lifecycle-suite rule, and the agent skips them in candidate
  assignment, seeding, and promotion.
- **A `[Serial]` `[Early]`/`[Late]` test is an ordinary test.** It runs only
  in serial conformance today; place it in a serial lifecycle suite like any
  other.
- **One already tagged for another suite** (for example `[Suite:upgrade]`) is
  not conformance. Leave it alone.

## The Lifecycle Agent's Recurring Tasks

The agent is scheduled automation — expected to run as a chai scheduled
task — that works from source. Every static OTE extension registers itself
in origin, so origin holds the authoritative list of test-producing
repositories. The agent starts from that list and walks each repository's
test source to determine, per test, its current suites (`ote.Suites(...)`)
and whether it is conformance-selected. On each run it:

1. Reads the list of registered OTE repositories from origin and walks each
   repo's source to build the current test-to-suite picture.
2. Opens PRs assigning a candidate shard to conformance-selected tests that
   have none yet (daily or weekly; the other tasks can run less often).
3. Opens promotion PRs for eligible tests, using pass-rate and age data from
   Sippy and Component Readiness.
4. Opens shard rebalancing PRs, registering new shards first if needed.
5. Notifies owning teams about broken or stalled `candidate` tests, and
   reports tests that first appear in a lifecycle suite other than
   `candidate` without an approved override (dedicated suites are exempt).

The agent never merges. Promotion and rebalancing PRs follow a
**response-window policy**: the owning team has a defined number of days to
respond, after which an architect or staff engineer may approve. Walking the
registered repositories gives both the repository list and each test's source
location, which the agent needs to edit the test in place.

### Candidate Assignment

A test becomes a `candidate` only if it (a) is selected by **today's
conformance qualifier** — the same positive membership rule the existing
`openshift/conformance/parallel` / `.../serial` suites use — and (b) is not
already placed in another registered suite. This deliberately uses the
*current conformance selection*, not "any unclaimed test": a test that does
not run as conformance today (for example a disabled, niche-job-only, or
dedicated-suite test) is **not** swept into `candidate`. The agent writes
`ote.Suites("openshift/conformance/<mode>/candidate-NN")` into the test's
source; there is no run-time default. A new conformance test starts running
in `candidate` once the agent adds its suite. Standard `[Early]`/`[Late]` tests
are never assigned (see [`[Early]` and `[Late]` Tests](#early-and-late-tests)).

### Promotion Criteria

- **Measurement**: completed runs only. Aborted and infrastructure-failed
  runs are excluded; flake attribution follows existing Sippy and Component
  Readiness definitions. A minimum sample count applies before any promotion
  (exact minimums are an open question, to be confirmed with TRT).
- **`candidate` → `active`**: at least 3 weeks in `candidate` and a
  `>= 95%` pass rate.
- **`active` → `stable`**: a `>= 98%` pass rate, at least 2 OCP releases
  since first appearance (from CI result history, **not** stored metadata),
  and no per-variant regressions. "2 OCP releases" means two main-line
  releases have gone GA after the test first appeared; releases without a
  GA date, such as a parallel stream, do not count. A test added at any
  point during 5.0 development becomes eligible during 5.2. Use Component Readiness's
  per-variant analysis so a test that passes on one platform but fails on
  another is not promoted. "No per-variant regressions" means no *open*
  regression for the test in the current release's main Component
  Readiness view (for example `5.1-main`), where the current release is the
  oldest main-line release that has not yet gone GA. Closed ones do not
  block. The main view already
  limits itself to the `blocking`, `informing`, and `standard` job tiers plus
  spot-check jobs, and leaves out other tiers such as `hidden` and the
  `candidate` job tier (unrelated to the `candidate` suite). So every
  open regression the view reports counts, and no per-regression tier check is
  needed. Seeding uses the same definition.
- **Renamed tests**: a renamed test keeps its history when ci-test-mapping
  links its old and new names under the same test ID. Otherwise treat it as
  a new test. This applies to promotion and to seeding.
- **`stable` → `minimal`**: a human or the agent designates the test as
  critical product functionality. A repeatable rule for this is an open
  question.

Every transition is a single edit to a single test. Sibling tests for the
same feature are unaffected.

### Shard Management

- **Assignment**: the agent writes the shard explicitly as part of the suite
  name (`ote.Suites("openshift/conformance/parallel/active-02")`) and rebalances by rewriting it.
  Target: every shard within 10% of mean runtime, using per-test runtimes
  from `bigquery-ci-data:jobs-and-tests`. Every sharded suite (`candidate`, `active`, `stable`) starts
  with a single `01` shard; the agent adds shards only when a suite's runtime
  demands it, so suites that stay short (likely `active`) may never be
  sharded further. `minimal` runs as part of `stable-01`, so count its
  runtime toward `stable-01` when balancing.
- **Registry ordering**: a shard exists only when **both** its static suite
  in origin **and** its CI job in `openshift/release` have merged. The agent
  never assigns a test to an unregistered shard; it registers new shards
  first. The one exception is migration seeding during the transition (see
  [Migration Seeding](#migration-seeding)). A configurable per-suite maximum bounds the number of shards; when
  the maximum is reached and shards still exceed the runtime target, the
  agent flags the suite for human attention.

## Operational Recipes

### Listing a Repo's Tests

The agent works from source, but to verify names, audit membership, or
confirm an edit, build the repo's test binary and run its own `list`. This is
a **local, offline operation — no cluster and no release payload are
required.**

**origin** — build and use `openshift-tests`:

```bash
make build
./openshift-tests list                        # origin's own compiled tests
./openshift-tests list --suite <suite>        # tests in a specific suite
./openshift-tests list suites                 # suites known to origin
```

**OTE component repos and `openshift/kubernetes`** — build the repo's
extension binary (component repos name it `*-tests-ext`; o/k builds
`k8s-tests-ext` from `openshift-hack/cmd/k8s-tests-ext`) and query it
directly:

```bash
# build the extension binary for your repo, then:
./<extension-binary> list                      # all tests as JSON (default -o json)
./<extension-binary> list -o names             # just test names
./<extension-binary> list tests --suite <suite>  # tests in one suite
./<extension-binary> list suites               # advertised suites
```

> **origin lists a complete set only with a parseable `KUBECONFIG`
> (verified).** origin's `openshift-tests list` builds the Ginkgo tree, and a
> few test packages read cluster config inside their container bodies at
> tree-build time. `list` runs fine with **no** kubeconfig, but those tests
> fail to register and are **silently omitted**. A **fake kubeconfig** makes
> them register; the cluster is never contacted:
> ```bash
> cat > /tmp/fake-kubeconfig <<'EOF'
> apiVersion: v1
> kind: Config
> clusters: [{name: fake, cluster: {server: https://127.0.0.1:6443}}]
> contexts: [{name: fake, context: {cluster: fake, user: fake}}]
> current-context: fake
> users: [{name: fake, user: {token: fake}}]
> EOF
> KUBECONFIG=/tmp/fake-kubeconfig ./openshift-tests list tests -o names
> ```
> Component OTE binaries built with the framework directly do not have this
> tree-build dependency and list completely with no kubeconfig at all.

> **A build from a fork's checkout path lists zero origin tests.**
> `openshift-tests` drops vendored Kubernetes tests by keeping only specs
> whose code location contains `github.com/openshift/origin/`
> (`pkg/test/extensions/binary.go`). Code locations are file paths, so a
> binary built from, say, `~/go/src/github.com/<you>/origin` matches nothing:
> `list` reports `0 test specs remain, after filtering out k8s` and prints an
> empty list, with no error. Build with `GOFLAGS=-trimpath make build`, which
> records paths as `github.com/openshift/origin/...`, or build from a
> checkout under `github.com/openshift/origin`.

**Lightweight check without building `openshift-tests`.** Building the full
binary is slow and CPU-heavy. To confirm membership after editing one area,
build only that package's Ginkgo tree and apply the real suite qualifiers.
Save this as `/tmp/suiteverify/main.go`, set the blank import to the package
you changed, and run it from the repository root:

```go
package main

import (
	"fmt"

	ote "github.com/openshift-eng/openshift-tests-extension/pkg/ginkgo"

	_ "github.com/openshift/origin/test/extended/etcd" // the package you changed
)

func main() {
	specs, err := ote.BuildExtensionTestSpecsFromOpenShiftGinkgoSuite()
	if err != nil {
		panic(err)
	}
	for _, s := range specs {
		fmt.Printf("%s\n    suites=%v\n", s.Name, ote.GetSuites(s.Labels.UnsortedList()))
	}
	for _, name := range []string{
		"openshift/conformance/parallel/stable-01", // the suites you assigned
		"openshift/conformance/serial/stable-01",
	} {
		selected, err := specs.Filter([]string{ote.SuiteQualifier(name)})
		if err != nil {
			panic(err)
		}
		fmt.Printf("%s: %d tests\n", name, len(selected))
	}
}
```

```bash
KUBECONFIG=/tmp/fake-kubeconfig go run /tmp/suiteverify/main.go
```

It prints each test's decoded suites and how many tests each suite's
qualifier selects. It does not go through the code-location filter, so the
checkout path does not matter.

Two limits. The names it prints lack the `[Suite:...]` tag that origin
appends after filtering, and for the same reason the counts leave out the
standard `[Early]`/`[Late]` tests: the `withStandardEarlyOrLateTests` wrapper
finds them by that tag. Real suite sizes are larger by those tests.

**Suite labels appear encoded in `list` output.** Ginkgo labels cannot
contain `/`, so `ote.Suites` stores `openshift/conformance/parallel/stable-05`
as the label `suite:openshift.conformance.parallel.stable-05`. When auditing
membership from JSON `labels`, search for the encoded form, or decode by
replacing `.` with `/` in the value after `suite:` (which is exactly what
`ote.GetSuites` does). Searching for the slash form finds nothing. In source
files the plain slash form appears, since that is what authors pass to
`ote.Suites(...)`.

**Always take test names from `list` output or the source file, never from
memory** — a fabricated or slightly-off name silently matches zero specs,
so the edit is never applied and no error is raised.

### Determining Conformance Selection

Candidate assignment is scoped to today's conformance qualifier. During the
transition, current conformance membership is still encoded in the legacy
`[Suite:openshift/conformance/...]` name tags, so on origin:

```bash
KUBECONFIG=/tmp/fake-kubeconfig ./openshift-tests list tests -o names \
  | grep 'Suite:openshift/conformance/parallel' \
  | grep -vE '\[(Early|Late)\]' \
  | sed 's/ \[Suite:[^]]*\]//' > /tmp/parallel-tests.txt
KUBECONFIG=/tmp/fake-kubeconfig ./openshift-tests list tests -o names \
  | grep 'Suite:openshift/conformance/serial' \
  | sed 's/ \[Suite:[^]]*\]//' > /tmp/serial-tests.txt
```

A test in this set (and not already carrying `ote.Suites(...)`) is a
candidate-assignment target. The parallel list drops `[Early]`/`[Late]` tests,
because standard ones carry no lifecycle suite. `[Serial]` `[Early]`/`[Late]`
tests stay in the serial list as ordinary tests.

**Without a full build**, apply the rule origin uses to add those tags
(`appendSuiteNames` in `pkg/test/extensions/suites.go`) to each test's full
name. A test is conformance unless:

- its name already has a `[Suite:...]` tag (it belongs to that suite), or
- its name contains any marker in `ExcludedTests`
  (`pkg/test/extensions/excluded.go`; currently `[Disabled:`, `[Disruptive]`,
  `[Skipped]`, `[Slow]`, `[Flaky]`, and `[Local]`), or
- its name starts with `External Storage`.

`[Serial]` in the name (or as a label) makes it serial, otherwise parallel.
Re-read both files before applying the rule, in case they have changed.

### Querying Sippy for Promotion Decisions

Use these skills; each one documents its own script and output fields.

- **Pass rate and run counts:** `ci:fetch-test-report`. The test name is a
  positional argument:

  ```bash
  python3 plugins/ci/skills/fetch-test-report/fetch_test_report.py \
    "<test name>" --release 5.1 --format json
  ```

- **Per-variant results** (`active` → `stable` requires no per-variant
  regressions): the same script with `--no-collapse`, which returns one row
  per variant combination.
- **Component Readiness regressions for a test:** `teams:list-regressions`
  with `--view <release>-main --test-name "<test name>"` (for example
  `--view 5.1-main`). Its default filter for suspected infrastructure
  regressions only drops regressions that are already closed, so it never
  hides an open one; leave it on.
- **First appearance** (the `active` → `stable` age requirement and the
  recently-added rule): no API returns it directly. Use
  `bigquery-ci-data:jobs-and-tests` to find the earliest date the test
  appears in junit results, querying across all releases, and compare it
  with main-line GA dates from `teams:get-release-dates`. Don't derive it
  from `ci:fetch-test-report` per release: that report only covers recent
  days, so older releases look empty.
- **Per-test durations** (shard rebalancing): `bigquery-ci-data:jobs-and-tests`,
  which queries junit `duration_ms` in BigQuery.
- **Failure details for a specific test:** `ci:fetch-test-runs`.

Confirm the test has enough completed runs (minimum sample count) before
evaluating any pass-rate threshold — one passing run weeks ago does not
qualify.

If the Python scripts fail with `CERTIFICATE_VERIFY_FAILED` (common with the
python.org build on macOS), set `SSL_CERT_FILE=/etc/ssl/cert.pem` and rerun.

### Opening PRs

- One PR per logical change (a promotion, a shard rebalance, a batch of
  candidate assignments for one repo).
- Never merge. The owning team has a defined response window; after it
  expires an architect or staff engineer may approve.
- Promotion out of `candidate` must remove `Informing()` in the same PR.
- A rebalance that needs a new shard must register it first (origin static
  suite + `openshift/release` job) before any test references it.

## Dedicated Suites

Some tests must run only in their own job, because their setup reconfigures
the shared cluster or they need an uncommon configuration (etcd scaling,
realtime nodes, external OIDC). They simply declare that suite:

```go
g.It("should scale etcd from three to five members [Serial]", ote.Suites("openshift/etcd/scaling"), func() { ... })
```

A test in a dedicated suite is not in the lifecycle suites, and the agent
does not manage it. The owning team chooses the job's cadence and tier;
Component Readiness monitors it like any other job. Jobs that run too rarely
for normal regression analysis (roughly less than daily) are marked as
**spot-check** in the Sippy variant registry by developers — spot-check is a
frequency trait of a *job*, not a suite category.

Dedicated jobs that intentionally disrupt the cluster typically pass
`--cluster-stability=Disruptive` or `SpotCheck` via `TEST_ARGS` so sensitive
monitortests flake instead of failing the job (origin suites can also carry a
`ClusterStabilityDuringTest` default in `pkg/testsuites/standard_suites.go`).
`--cluster-stability` accepts `Stable` (default), `Disruptive`, or
`SpotCheck`; data collection always runs, only the fail-vs-flake decision
changes. `--disable-monitor=<names>` removes a monitortest entirely (losing
its data); `--monitor=<names>` is an allowlist.

**Existing dedicated suites are left alone.** Suites that select tests by
their own `[Suite:...]` name strings (for example `openshift/etcd/scaling`)
keep doing so: their name strings are not deprecated, and the agent does not
convert them to `ote.Suites`. Their owning teams may move them at any time.
New dedicated suites use `ote.Suites`.

## Upstream Kubernetes Tests

In-tree Kubernetes e2e tests, run through the `k8s-tests-ext` extension in
`openshift/kubernetes`, are the only large test set whose source we do not
edit (o/k rebases from upstream; inline edits would conflict on every
rebase). Every other extension binary is OpenShift-authored and declares
suites inline. For upstream tests, `k8s-tests-ext` assigns suites centrally
from a **rules table** instead of inline:

- Tests carrying the upstream `[Conformance]` label are already in
  `minimal`, with no rules-table entry: `k8s-tests-ext` registers
  `kubernetes/conformance/{parallel,serial}/minimal`, which select them and
  declare `openshift/conformance/{parallel,serial}/minimal` as their parents.
  This graft into `minimal` is reserved for upstream tests; downstream tests
  join `minimal` only through `ote.Suites`.
- Others are placed by history (see [Migration Seeding](#migration-seeding))
  and then follow the normal lifecycle — promotions for o/k tests are edits
  to the rules table, not to test source.

The rules table lives in OpenShift carry code (`openshift-hack/` — upstream
kubernetes has no such directory, so upstream commits never conflict),
matching tests by name and assigning their suite, the successor to the old
name-matched labeling approach in `openshift-hack/cmd/k8s-tests-ext/`.

## Migration Seeding

When a repo adopts the model, existing tests are **seeded from history**
instead of restarting everyone in `candidate`:

- Tests marked `Informing()` today go to `candidate`.
- Recently-added tests go to `candidate` as well: they have not yet proven
  themselves. A test is recently added if it first appeared during the
  current release's development, that is, after the most recent GA.
- Tests that meet the `stable` bar historically — a `>= 98%` pass rate, at
  least 2 OCP releases since first appearance, and no per-variant
  regressions — go to `stable`. Today's gating conformance tests are
  expected to be most of them, but gating today does not qualify a test on
  its own.
- Upstream `[Conformance]` tests are already in `minimal` through
  `k8s-tests-ext` and need no seeding. Downstream tests are designated core
  afterward, case by case.
- Standard `[Early]`/`[Late]` tests are not seeded; every lifecycle suite
  includes them (see [`[Early]` and `[Late]` Tests](#early-and-late-tests)).
- Everything else goes to `active`.

Procedure (one-time, per repo):

1. Enumerate the repo's conformance tests (see
   [Determining Conformance Selection](#determining-conformance-selection)).
2. Pull historical stability for each test from Sippy (pass rate, run count,
   first appearance, per-variant results) over a sustained window.
3. Classify against the rules above. When in doubt (low data, borderline
   pass rate), classify as `candidate`/`active` rather than `stable` — the
   review gate comes before permanent graduation.
4. Write `ote.Suites(...)` inline at each test's definition (o/k: rules
   table). Seed everything into the `01` shard of its suite; do not invent
   `02`+ during seeding — splitting is a later, runtime-driven rebalance.
5. Confirm counts and membership before opening the PR, using the
   lightweight check in [Listing a Repo's Tests](#listing-a-repos-tests) or a
   full `openshift-tests` build.

**Seeding must complete before the agent begins assigning candidate shards**
in that repo — otherwise a mature test not yet seeded would be assigned
`candidate` and start over.

**Seeding may run before the release jobs exist.** While the old suites still
run, they select every conformance test by its `[Suite:...]` name tag, so
seeding cannot remove a test from any run. Seeding may therefore reference
shards whose static suite is registered in origin before their
`openshift/release` jobs exist. The registry rule applies without exception
to rebalancing, to new shards, and to everything after the old suites are
removed.

## Test Requirements Checklist

Applies to **new** tests, before the agent first assigns them a suite.
Existing tests are seeded by history alone (see
[Migration Seeding](#migration-seeding)); long-running existing tests are
handled by shard balancing, not kept out of `stable`. Verify:

- [ ] Test has a `[Jira:Component]` tag or `ci-test-mapping` entry for ownership
- [ ] Test produces deterministic pass/fail results (no pass-only-on-failure)
- [ ] Test name is stable (no dynamic content like pod UIDs or timestamps)
- [ ] Test has `[sig-XYZ]` tag for area grouping
- [ ] Test has appropriate `[FeatureGate:XYZ]` or `[Feature:XYZ]` annotations
- [ ] Test duration is under 5 minutes (longer tests need architect approval)
- [ ] Parallel tests are non-disruptive and can run alongside any other test
- [ ] Serial tests restore cluster to original state after completion
- [ ] Test meets the pass-rate bar for its target suite (>= 95% to leave
      `candidate`, >= 98% to leave `active`)

## Validating After Membership Changes

Run payload jobs to validate suite changes (existing jobs keep their names;
the suites they run change via `TEST_SUITE`):

For parallel suite changes:
```
/payload-job periodic-ci-openshift-hypershift-release-4.22-periodics-e2e-aws-ovn-conformance
/payload-job periodic-ci-openshift-release-master-nightly-4.22-e2e-metal-ipi-ovn-ipv6
```

For serial suite changes:
```
/payload-job periodic-ci-openshift-hypershift-release-4.22-periodics-e2e-aws-ovn-conformance-serial
```

## Examples

### Example 1: Assign a Candidate Shard to a New Test

The author wrote the test with no suite metadata; the agent makes membership
explicit:

```go
// before (author's PR, no suite metadata)
g.It("should do the thing", func() { ... })

// after (agent PR): candidate shard, parallel mode
g.It("should do the thing", ote.Suites("openshift/conformance/parallel/candidate-01"), func() { ... })
```

### Example 2: Promote candidate → active (with Informing() removal)

After >= 3 weeks in `candidate` and >= 95% pass rate, the agent rewrites the
suite and removes any `Informing()` in the same PR:

```go
// before: candidate, still Informing (author's choice)
g.It("should do the thing", ote.Suites("openshift/conformance/parallel/candidate-01"), ote.Informing(), func() { ... })

// after: active, Informing() removed — the test is natively blocking now,
// but active runs periodics only, so it cannot gate a payload
g.It("should do the thing", ote.Suites("openshift/conformance/parallel/active-01"), func() { ... })
```

### Example 3: Promote active → stable

After >= 98% pass rate, 2 main-line GAs since first appearance (from CI
result history, not stored metadata), and no per-variant regressions:

```go
g.It("should do the thing", ote.Suites("openshift/conformance/parallel/stable-05"), func() { ... })
```

The test now gates payloads. Pick the shard with the lowest total runtime.

### Example 4: Designate a stable test as core (minimal)

A human or the agent designates the test as critical product functionality —
the test **moves** out of its stable shard:

```go
// before: stable-05
g.It("core smoke check", ote.Suites("openshift/conformance/parallel/stable-05"), func() { ... })

// after: minimal (not also stable — every stable-01 run includes minimal)
g.It("core smoke check", ote.Suites("openshift/conformance/parallel/minimal"), func() { ... })
```

### Example 5: Rebalance Shards

```
User: The stable-01 job is running 45 minutes but stable-02 only runs 25
minutes. Rebalance them.

Steps:
1. Query per-test runtimes in stable-01 (bigquery-ci-data:jobs-and-tests)
2. Identify ~10 minutes of tests to move from stable-01 to stable-02
3. Rewrite the suite name on the selected tests (stable-01 -> stable-02)
4. Verify both shards are ~35 minutes after the change
```

If all shards are full, register a new shard first (static suite in origin +
CI job in openshift/release), then move tests into it.

### Example 6: Declare a Dedicated Suite

```go
g.It("should scale etcd from three to five members [Serial]", ote.Suites("openshift/etcd/scaling"), func() { ... })
```

The owning team wires the job (cadence, tier, `--cluster-stability` if the
tests disrupt the cluster) and, if it runs less than daily, marks it
spot-check in the Sippy variant registry. The agent does not manage this
test.

### Example 7: Seed an Existing Repo During Migration

```
User: We're adopting the new suite model in this repo. Seed the existing
conformance tests.

Steps:
1. Enumerate the repo's conformance tests (list with the fake kubeconfig on
   origin; filter on the legacy [Suite:...] name tags)
2. For each test, query Sippy for pass rate, run count, first appearance,
   and per-variant results
3. Classify: standard [Early]/[Late] -> skip (no suite); Informing() or
   recently-added -> candidate; >= 98% + 2 releases + no variant regressions
   -> stable; upstream [Conformance] -> already in minimal (no edit);
   everything else -> active
4. Write ote.Suites(...) inline at each test's definition, all into the 01
   shard of the target suite (o/k: rules table instead)
5. Run the lightweight check; confirm counts (do NOT open a PR — the
   maintainer handles GitHub interaction)
```

## Notes

- Suite membership is declared with `ote.Suites(...)` inline at the test's
  definition — never conformance `[Suite:...]` name tags (deprecated), never
  a centralized name-matched map in repos that own their source.
- The conformance name strings (`[Suite:openshift/conformance/...]`) and the
  old conformance suites are removed one full release after GA. Dedicated
  suites keep their own `[Suite:...]` name strings; the per-test `Informing()`/`Blocking()` lifecycle is
  kept (other systems consume it).
- The agent is the only writer of lifecycle suites; the straight-to-`stable`
  override (authoring a test directly into `stable`/`minimal`) requires
  approval and is reported by the agent if unapproved. Dedicated suites are
  exempt from that reporting.
- Explicit sharding (in the suite name) is used instead of auto-sharding
  because auto-sharding does not work in constrained environments like
  vSphere.
- Tests ported from `openshift-tests-private` should include the `[OTP]`
  annotation. Tests ported from Level 0 should include `[Level0]`.
- Open questions tracked in the enhancement: notification mechanism for
  stalled candidates, a repeatable rule for designating `minimal` tests,
  pass-rate sample minimums (TRT), override approval/tracking, candidate
  job variants and cadence, payload aggregation reduction, and naming for
  the new periodic jobs.

## See Also

- Enhancement: openshift/enhancements — "Test Suites"
  (`enhancements/testing/test-suites.md`) — authoritative source for this skill
- Related Skill: `ci:fetch-test-report` (pass rates; per-variant rows with `--no-collapse`)
- Related Skill: `teams:get-release-dates` (GA dates, for the release-age rules)
- Related Skill: `teams:list-regressions` (Component Readiness regressions for a test)
- Related Skill: `bigquery-ci-data:jobs-and-tests` (per-test durations for shard balancing)
- Related Skill: `ci:fetch-test-runs` (failure details for a specific test)

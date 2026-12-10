# Work Item Rubric — test-plan-to-jira

How to turn a test plan into deliverables, and deliverables into Jira drafts that are
specific enough to size, assign, and close.

## 1. What becomes a deliverable

| Plan content | Becomes | Notes |
|---|---|---|
| Scenario marked `[NOT COVERED]`, `[PARTIAL]`, or `[PRELIMINARY]`, "To be automated" or "Manual only" | Deliverable (grouped, see §2) | Manual-only scenarios become a deliverable to write the manual test case and register it as pending (`ginkgo.PIt` with `manual:true`) when the repo uses Ginkgo |
| Scenario marked `[COVERED]` with "Implemented in …" | Nothing | Unless the plan says the existing test must change |
| Existing test the plan says must change (e.g. an assertion that contradicts the new requirement) | Deliverable | Name the test and the change |
| Testing task or environmental need that produces an artifact: test images, OS composes, version sources, fixtures, scenario scripts, CI job wiring, `ci-test-mapping` entries | Deliverable | Often a prerequisite of other deliverables, so record that |
| `ACTION REQUIRED` marker, open question, risk needing a decision | **Question for the feature owner** | Never a work item; a work item can't answer a scoping question |
| External suspension criterion (another team's build, OS release, upstream delivery) | **Dependency** | Name the owning team when the plan does |
| Process task: link the plan, commit the plan, approvals, "run regression sweep" with no new artifact | Omitted | Ticketing these is noise |
| Deferred scenario / Phase 2 appendix | **Deferred** (listed) | Not drafted |
| Regression scenario covered by existing jobs | Omitted | Unless the plan requires new wiring, e.g. bumping a version variable |

## 2. Granularity

**One deliverable = one reviewable change** that one engineer could land in a single PR,
or a small tightly coupled set.

- **Group** scenarios that share a target file, or that add sibling files in the same
  family landed together. Examples: three unit cases in one `_test.go`; two scenario
  scripts that differ only by OS minor and land in one PR.
- **Split** when any of these differ:
  - repository
  - CI job set (pre-merge presubmit vs periodic vs release job)
  - prerequisite (one variant needs a RHEL image that doesn't exist yet, another doesn't)
  - an open question blocks one part but not the other
- **Never** group by scenario category alone: "all upgrade tests", "all functional tests".
- **Never** emit one deliverable per scenario when several scenarios are a single edit.

Sanity check: a deliverable list of 1–2 items for a multi-repo plan, or one item per
`TC-*` row for a 30-row plan, means the granularity is wrong.

## 3. Draft template

**Summary**: 4–12 words, under 100 characters, imperative, and never beginning "As a".
Don't put plan scenario IDs (`TC-*`) in the summary. They change when the plan is
regenerated, so they belong in the description.
It must contain at least one **anchor** specific to this feature and deliverable: a
version path (`4.22 → 5.2`), a behavior (`greenboot rollback`), an artifact (`RHEL 10.4
bootc image`), or a code symbol (`MAX_VERSION_SKEW`).

**Description** (markdown):

```markdown
<1–2 sentences: what this delivers and why, linking the feature.>

## Scope
- Plan scenarios: <ID — title> (IDs as of plan revision <rev>)
- Target: `<repo>`: `<path>` (new | modify)
- CI placement: <presubmit | periodic | release job | unit (make test)>

## Acceptance criteria
- <observable condition from the plan's pass/fail criteria>
- <…>

## Prerequisites
- <other deliverable slug or external dependency, or "none">

## Source
Test plan: <link or path> @ <revision>
```

Acceptance criteria must be **observable**: a command result, a state, or a CI job
passing *with a named scenario*. Not "tests are written", "tests pass", "coverage is
added", or "works as expected".

## 4. Specificity self-check (apply to every draft)

1. **Transplant test:** Could this summary be pasted onto a different feature unchanged?
   If yes, rewrite it.
2. **Pick-up test:** Could an engineer who hasn't read the plan start work from the
   description alone, knowing which file to open and what "done" looks like?
3. **Close test:** Does each acceptance criterion name something a reviewer can check?
4. **Single-PR test:** Would this plausibly be one PR? If it spans repos or job sets, split
   it.

## 5. Worked example

Plan: MicroShift direct EUS → ELC upgrade (4.22 → 5.2), preliminary. The relevant plan
facts are: `MAX_VERSION_SKEW = 2` blocks distance-3 upgrades, and existing unit tests
assert that block. No RHEL 9.10 or 10.4 images exist. Rollback is tested only for
same-version upgrades.

### Generic: rejected

| Summary | Why rejected |
|---|---|
| Functional validation test coverage — openshift/microshift | Mirrors a category heading. Passes the transplant test for any feature. No done condition. |
| Upgrade/rollback test coverage — openshift/microshift | Same problem. It also mixes four scenario files, two OS targets, and a missing prerequisite. |
| Add e2e tests for EUS to ELC upgrade | No artifact, path, or job. "Add tests" isn't a done condition. |
| Implement test plan for OCPSTRAT-3967 | The whole plan in one ticket. |

### Specific: accepted

| Slug | Summary | Why |
|---|---|---|
| `skew-unit-tests` | Allow 4.22 → 5.2 in version compatibility unit tests | One file (`pkg/admin/prerun/version_test.go`). Covers distance-3 allowed, distance-4 refused, and the downgrade refused. Changes an existing contradicting case. |
| `yminus3-version-source` | Add 4.22 y-3 upgrade source to CI version plumbing | `test/bin/common_versions.sh` plus the 4.22/RHEL 9.8 blueprints. A prerequisite of every scenario below. |
| `rhel910-rhel104-images` | Build RHEL 9.10 and 10.4 MicroShift 5.2 test images | A distinct artifact with an external dependency on RHEL composes. |
| `bootc-4.22-to-5.2-upgrade-scenarios` | Add bootc 4.22 → 5.2 upgrade scenarios for RHEL 9.10 and 10.4 | Two sibling presubmit scripts landed together. Acceptance criterion: exactly one reboot, MicroShift 5.2 healthy. |
| `rpm-4.22-to-5.2-rhel910-release-scenario` | Add RPM 4.22 → 5.2 upgrade release scenario on RHEL 9.10 | A release job, not a presubmit, so it's split from bootc. |
| `bootc-cross-version-rollback` | Test greenboot rollback from 5.2 to 4.22 on bootc | A new behavior: rollback is tested only within one version today. Periodic job. |

**Not drafted:** The RPM path from RHEL 9.8 to 10.4 is a **Question for the feature
owner**: whether it's in scope, and how it fits in a single reboot. Ostree scope is
another question. RHEL 9.10/10.4 availability is a **Dependency**. ELC → ELC 5.2 → 5.5
is **Deferred**. "Link test plan on the feature" is omitted as a process task.

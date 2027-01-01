# Phases 6–7: CI test names and Prow results

These phases establish, for each commit set, whether the tests covering that set actually ran and passed.

**Read first**: Prow runs against the PR head, not per commit (Phase 2f). Per-set results below are obtained by locating *that set's tests* inside the head's CI run. They are not separate job runs per set, and the report must not imply otherwise.

### Phase 6: Find Exact Test Names for CI Lookup

For each set, map the tests identified in Phase 3 — both new and existing — to names CI can be queried by.

#### 6a. Unit test names

Go tests run as `{package_path}.TestFunctionName`. Find the unit jobs on the PR:

```bash
unit_jobs=$(gh pr checks "$pr_url" --json name,state \
  | jq -r '.[] | select(.name | test("unit|lint|verify")) | .name')
```

#### 6b. E2E / Ginkgo test names

OpenShift e2e tests look like `[sig-network][Feature:EgressRouter] should create egress router resources`.

1. **Search Sippy by component**:
   ```bash
   component_keyword=$(basename "$owner_repo" | sed 's/^cluster-//' | sed 's/-operator$//')
   release=$(python3 plugins/ci/skills/fetch-releases/fetch_releases.py --latest 2>/dev/null || echo "4.19")

   sippy_filter=$(jq -n --arg kw "$component_keyword" '{items:[{columnField:"name",operatorValue:"contains",value:$kw}]}')
   encoded_filter=$(jq -rn --arg s "$sippy_filter" '$s | @uri')
   curl -s "https://sippy.dptools.openshift.org/api/tests/v2?release=${release}&filter=${encoded_filter}" | jq '.[]'
   ```

2. **Search openshift-tests source**:
   ```bash
   gh search code "repo:openshift/origin ${component_keyword}" --filename '*.go' --json path --jq '.[].path' 2>/dev/null | head -10
   ```

#### 6c. Record per set

For each discovered test, store against the owning set: test function name, full CI test name if known, Sippy test ID if available, and `category` (`new` if the set added it, `existing` otherwise).

Only tests present in the analysed PR's own repo are looked up. A test that exists in some other PR — a sibling linked from the same Jira, a separate test-only PR — is not queried here and cannot contribute a CI result, because it is not in this PR's CI run. Record such a PR under `related_test_prs[]` (Phase 5b) and move on.

### Phase 7: Prow CI Result Lookup

#### 7a. Get all CI checks

```bash
ci_checks=$(gh pr checks "$pr_url" --json name,state,detailsUrl)
```

**Error conditions**:
- **No checks at all**: error out — "No Prow CI checks found on the PR. Prow CI is required to verify the bug." Guide: "Ensure the PR is opened against a repo in the openshift/ org with Prow configured."

**Checks still running is NOT an error.** Do not abort, and do not ask the user to wait and re-run. An open PR mid-CI is the main case this skill exists for, and on repos with twenty or more e2e lanes that state lasts for hours. Aborting also throws away the coverage analysis from Phases 1–5, which does not depend on CI at all.

Instead:

| Check state | Handling |
|-------------|----------|
| Completed (`SUCCESS`/`FAILURE`/`ERROR`) | Look up results normally in 7c |
| `PENDING`/`QUEUED` | Count it in the summary, list it by name, attribute no result to it |
| A set whose tests appear only in pending jobs | `ci_status: not_run` — never `passing` |

The pending state then flows to the eligibility table in `output-and-verdict.md`, which already has a row for it ("CI checks still pending (non-tide)") and yields `verified_eligible: false` with a reason naming the pending checks. That verdict is about **timing**, not coverage, and the report must say which it is: a set can be fully covered while the PR is not yet eligible. Re-running after CI completes is then a useful action rather than the only possible one.

Reserve hard errors for states that cannot be recovered by waiting: expired artifacts, GCS authentication failure, and no Prow CI at all.

#### 7b. Overall CI summary

```bash
total=$(echo "$ci_checks" | jq 'length')
passed=$(echo "$ci_checks" | jq '[.[] | select(.state == "SUCCESS" or .state == "PASS")] | length')
failed=$(echo "$ci_checks" | jq '[.[] | select(.state == "FAILURE" or .state == "FAIL" or .state == "ERROR")] | length')
pending=$(echo "$ci_checks" | jq '[.[] | select(.state == "PENDING" or .state == "QUEUED")] | length')
```

This summary is PR-wide and reported once, not per set.

#### 7c. Per-test result lookup

For each test name recorded in Phase 6:

1. **From Prow job artifacts** — extract the job URL from `detailsUrl`, then find the test in the JUnit XML:
   ```
   gs://test-platform-results/{path_from_prow_url}/artifacts/{job_step}/**/junit*.xml
   ```

   **GCS not accessible**:
   ```
   ERROR: GCS authentication failed - cannot download JUnit XML from test-platform-results bucket.
   Run `gcloud auth login` and ensure access to gs://test-platform-results.
   ```

   **Artifacts expired** (404):
   ```
   ERROR: Prow artifacts for job {job_name} have been garbage collected (typically retained 2-8 weeks).
   Re-trigger the Prow job with `/retest` on the PR to generate fresh artifacts.
   ```

2. **Via Sippy** — when a test ID was found in Phase 6:
   ```bash
   python3 plugins/ci/skills/fetch-test-runs/fetch_test_runs.py "$test_id" --format json
   ```
   Filter the runs to those matching the PR's Prow job URLs.

3. **Record per test**: owning `set_id`, job name, status (`PASSED` / `FAILED` / `not_run`), and for failures the error snippet from JUnit XML or the build log, truncated to ~200 characters.

Use `not_run` — never `PASSED` — for a test that appears in no completed job at the current head.

#### 7d. Roll up to a per-set CI status

| `ci_status` | Condition |
|-------------|-----------|
| `passing` | Every test attributed to the set ran and passed |
| `failing` | At least one test attributed to the set failed |
| `not_run` | The set has tests, but none appear in any completed job at the head |
| `no_tests` | The set has no tests to look up |

For a `failing` set, record `failures[]` with test name, test file, job name, error snippet, and the Prow job URL so a reader can open the run in one click.

#### 7e. Separate unrelated CI failures

A failing check that no set's tests map to — a flaky install, a security scan, an unrelated e2e — is **not** a per-set failure. Keep those in the PR-wide `ci_status.failed_checks` and mark them `attributed_to_set: null`. Do not let an unrelated failure make a well-tested set look broken, and say plainly in the report which failures are unattributed.

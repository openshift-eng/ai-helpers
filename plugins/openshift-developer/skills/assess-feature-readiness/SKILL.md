---
name: assess-feature-readiness
description: Assess release readiness of Jira work — Features, Epics, Stories, Initiatives, in any project — by running checks R1–R13 against each issue. Produces a markdown report and JSON sidecar. Use when QE leads, release managers, or WG participants need a release-level quality snapshot.
---

## Name
openshift-developer:assess-feature-readiness

## Synopsis
```text
/openshift-developer:assess-feature-readiness <release-version|ISSUE-KEY> [--team <component>] [--check dor|dod] [--sippy]
    [--project <KEY[,KEY]|any>] [--type <Type[,Type]|any>]
    [--include-orphan-epics [PROJECT[,PROJECT]]] [--bugs] [--component-readiness] [--compare <RUN_ID|latest>]
    [--milestone <name>=<YYYY-MM-DD>]...
```

## Description
Evaluates Jira issues against 13 readiness checks (R1–R13) covering Definition of Ready, Definition of Done, and Release Pending eligibility. Produces a markdown readiness report in chat and a scoped JSON sidecar.

**Project- and type-agnostic.** The default scope is `OCPSTRAT` Features because that is the OpenShift product layer, but **no project key or issue type is hardcoded in the logic**. `--project` and `--type` retarget the scan at any project (`CORENET`, `SDN`, `STOR`, a team's own board, a non-OpenShift instance) and any issue type. Which checks run is decided by the issue's **kind** (see [Issue kinds and check applicability](#issue-kinds-and-check-applicability)), never by its project prefix.

In team-scoped mode the report also traces the **engineering Epic domain** beneath each assessed issue and, with `--include-orphan-epics`, sweeps up **orphan Epics** that target the release but have no parent in the scoped project — work that a product-layer-only query structurally cannot see. The Epic projects to sweep are **auto-discovered from the traversal**; naming a project is optional.

**Audience**: QE leads, release managers, team leads, WG meetings.

**Accuracy rule**: Never emit ❌ for a field or remote-link source that was not confirmed present in the fetch. Prefer ⚠️ Unknown over a false gap. Headline 0%/100% results must be calibration-flagged when they saturate.

**Provenance rule (determinism — non-negotiable)**: Every persisted feature payload **must** carry `remote_links_status` (`"ok"` or `"unavailable"`). A missing key means the fetch was never confirmed and **must** be read as `"unavailable"` → ⚠️ Unknown. Never default it to `"ok"`. Treating absent provenance as `"ok"` turns an unconfirmed fetch into a confirmed ❌ gap and makes two runs over identical Jira data disagree on every test-plan verdict. Run the provenance gate in **Step 4.6** before scoring; a run that fails the gate must be re-fetched, not reported.

**Determinism rule**: The same inputs must produce the same verdicts. Any check whose result depends on whether an optional key happened to be written is a bug, not a finding. Never narrate a saturated metric as a real-world gap unless the provenance gate passed and the underlying query was actually attempted (see `sippy_attempted` in Step 6.5).

### Scoping modes

The first positional argument determines scope:

| Mode | `$1` | Scope |
|---|---|---|
| **Release-wide** | `openshift-5.1` or `5.1` | All issues in the scoped project(s) and type(s) targeting this release — default `OCPSTRAT` / `Feature` |
| **Team-scoped** | `openshift-5.1 --team networking` | As above, filtered to issues whose Jira `components` include the given component (**case-insensitive**) |
| **Single-issue** | `OCPSTRAT-2962`, `CORENET-7289`, `ANYPROJ-12` | One specific issue of **any** project and **any** type — full detail, no aggregation |
| **Retargeted** | `openshift-5.1 --project CORENET --type Epic` | Any project / type combination; `--project any` and `--type any` drop the respective filter |

### Check filter

| Mode | Flag | Checks run |
|---|---|---|
| Full scan (default) | _(none)_ | R1–R13 |
| DoR only | `--check dor` | R1, R6, R8, R9 |
| DoD only | `--check dod` | R2, R3, R4, R5, R7, R10, R11, R12, R13 |

`--sippy` enables optional Sippy queries for R10 (off by default; always record `sippy_attempted`).

### Optional sections

| Flag | Adds | Cost |
|---|---|---|
| `--include-orphan-epics [PROJECT,…]` | Orphan Epics targeting the release with no parent in the scoped project, under the kind-appropriate check set. **Project list optional** — auto-discovered from the traversal when omitted | one extra JQL per project + child expansion |
| `--bugs` | **Bugs board** — Release Blocker / Critical-Major / Open / POST / ON_QA counts | one OCPBUGS JQL per component |
| `--component-readiness` | **Component Readiness** QE/DEV regression counts from Sippy | Sippy API calls |
| `--compare <RUN_ID\|latest>` | **Changes since** section diffing this run against a prior sidecar | no API calls (reads local JSON) |

All four are **off by default** so the core scan stays fast and hermetic. `--include-orphan-epics`, `--bugs` and `--component-readiness` are most useful with `--team`.

### Issue kinds and check applicability

**No check is tied to a project key.** Each assessed issue is classified into a *kind* from its Jira issue type, and the kind decides which of R1–R13 may be scored:

| Kind | Example issue types |
|---|---|
| `initiative` | Initiative, Outcome, Theme |
| `feature` | Feature, Market Problem, Requirement, Feature Request |
| `epic` | Epic (any project) |
| `story` | Story, Task, Spike, Enhancement, Improvement |
| `bug` | Bug, Defect |
| `subtask` | Sub-task, Subtask |
| `documentation` | Document, Documentation |
| `unknown` | anything unrecognized |

Each kind/check pair is **applies**, **conditional**, or **not applicable**:

| Value | Meaning |
|---|---|
| **applies** | Score normally; a confirmed miss may be ❌ |
| **conditional** | Score **only if** the project populates that field. A miss with no field present is ⚠️ Unknown — **never ❌** |
| **not applicable** | Render `N/A`, never ❌, and **exclude the issue from that check's denominator** |

Feature-shaped checks (Template filled, Quality Status table, Priority alignment, Definition of Ready, Release Pending eligible) are **not applicable** to Epics, Stories, Bugs and Sub-tasks. An `unknown` kind is treated as entirely conditional — never assert a gap against an issue whose shape could not be determined.

Resolve applicability with the helper rather than hardcoding a list:

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" applicability --type "Epic"
```

It returns `kind`, `applies[]`, `conditional[]`, and `not_applicable[]` for that issue type. `evaluate` applies the same table automatically to every issue it scores, so no caller has to special-case a project.

### Output grouping (release-wide and team-scoped modes)

When reporting on multiple issues, the output is **grouped by team** (the Jira `components` field). Each team section includes a per-team summary followed by its issues. Issues with multiple components appear under each applicable team. An issue with no components appears under an "Unassigned" group.

## Implementation

### Step 1: Parse input

1. Accept `$1` as the first positional argument.
2. **Determine scope**:
   - If `$1` matches the **generic Jira key pattern** `^[A-Z][A-Z0-9_]*-[0-9]+$` (e.g. `OCPSTRAT-2962`, `CORENET-7289`, `ANYPROJ-12`): **single-issue mode**. Do **not** restrict this to one project — any project key is valid. Still run Steps 2–3 (tool discovery + cloudId). Step 4's single-issue branch fetches the one issue, reads its issue type, and applies the matching kind's check set.
   - Otherwise treat `$1` as a release version string:
     - Strip the `openshift-` prefix if present (e.g. `openshift-5.1` → `5.1`).
     - Validate: must match pattern `X.Y` where X and Y are integers. Reject with an error if invalid.
     - Reconstruct the full release string as `openshift-X.Y` for Jira queries.
3. **Parse `--team`** (optional, release-wide mode only): store the component name. Matching is **case-insensitive** against Jira component names.
4. **Parse `--project` / `--type`** (optional, release-wide mode only) — these set the scan scope:
   - `--project <KEY[,KEY]>` — comma-separated project keys, uppercased. Defaults to the configured `scope_projects` (default `OCPSTRAT`). `--project any` drops the project clause entirely.
   - `--type <Type[,Type]>` — comma-separated Jira issue-type names. Defaults to the configured `scope_issue_types` (default `Feature`). `--type any` drops the type clause.
   - Record the resolved values as `scope_projects` / `scope_issue_types` in the sidecar. **Never hardcode a project key or issue type anywhere downstream** — read these resolved values.
   - **Validate before interpolating into JQL.** Each `--project` value must match `^[A-Z][A-Z0-9_]*$`; each `--type` value must match `^[A-Za-z][A-Za-z0-9 _-]*$`; `--team` must contain no `"` or `\`. **Reject the run** naming the offending value — do not escape it and continue. An unvalidated component name containing a quote terminates the JQL string clause and silently widens the scan, producing a report whose real scope differs from the `jql_executed` recorded beside it.
   - Dropping both filters (`--project any --type any`) can match a very large set; warn and require `--team` or a narrower release when the unfiltered count exceeds the MCP budget in Step 5.
5. **Parse `--check`** / **`--sippy`** (optional): If `--check dor`, report only DoR checks: R1, R6, R8, R9. If `--check dod`, report only DoD checks: R2, R3, R4, R5, R7, R10, R11, R12, R13. Otherwise report all R1–R13. **Important**: some checks depend on others as prerequisites (R8 needs R4's work items, R9 needs R1+R2+R6, R7 needs R1+R4+R6, R13 needs R1+R3+R5+R10+R12). Always compute prerequisite checks internally even in filtered mode — only limit which checks appear in the reported output. Sippy is attempted only when `--sippy` is set. The `--check` filter **intersects** with the per-kind applicability set — it never re-enables a check the kind marks not applicable.
6. **Parse `--milestone <name>=<YYYY-MM-DD>`** (optional, repeatable): known release milestones — `feature_freeze`, `branch_out`, `first_rc`. Store as `milestones` in the sidecar. When at least one is given and its date is in the future, print `N days to <milestone>` in the report header and express risk relative to it. When none is given, omit the header line entirely — **never guess a date**. Risk without time-to-gate is not risk: "3 issues Critical" is a number, "3 issues Critical with 9 days to feature freeze" is a decision.
7. **Parse optional section flags**: `--include-orphan-epics [PROJECT,…]` (optional comma-separated project keys, uppercase; **empty means auto-discover** — see Step 4b), `--bugs`, `--component-readiness`, `--compare <RUN_ID|latest>`. Record each as attempted/not-attempted in the sidecar (`orphan_epics_attempted`, `orphan_epic_projects`, `bugs_attempted`, `component_readiness_attempted`, `compare_run_id`). **A section that was not requested must be omitted from the report entirely — never rendered as a zero or an empty table.** Reporting `0` for a query you never ran is the same error class as the provenance bug.
   - `--include-team-epics` is accepted as a **deprecated alias** for `--include-orphan-epics`. Honor it silently; do not mention the rename in the report.

### Step 2: Choose a Jira data path

Prefer Jira MCP when it works. **Authenticated Jira Cloud REST is also valid** (same authoritative API) when MCP is unavailable or needs auth the session does not have — e.g. `JIRA_API_TOKEN` + Atlassian email/user in the shell, or equivalent curl/`gh`-style helpers already used by the operator. Never scrape HTML or guess field values. Do **not** narrate which path you chose in the markdown report (see Step 7 Report hygiene).

**MCP path (preferred when available):**

1. Inspect available tool metadata for candidate namespaces, preferring this order when present:
   - `mcp__atlassian__*`
   - `mcp__plugin_jira_atlassian__*`
   - `mcp__user_jira__*`
2. From the chosen namespace, note the issue tool name (`jira_get_issue` / `getJiraIssue`), the search tool (`jira_search` / `searchJiraIssuesUsingJql`), and `getAccessibleAtlassianResources` (or equivalent).
3. Proceed to Step 3 to acquire `cloudId` **before** the first issue fetch.

**REST fallback:** If no MCP namespace works (timeout, OAuth required, missing tools) and credentials such as `JIRA_API_TOKEN` are available, call `https://redhat.atlassian.net/rest/api/2/` (or `/rest/api/3/`) for issue get, JQL search, remotelink, and field catalog. Use the same field list and remote-link rules as Step 4. Record `data_path: "rest"` only in the JSON sidecar.

### Step 3: Acquire cloudId (MCP path)

Call `getAccessibleAtlassianResources` (from the discovered namespace) to obtain the `cloudId`. This cloudId is required for MCP-backed Jira calls — including single-feature mode. If the namespace provides the cloudId automatically, extract it from the response. Skip this step when using the REST fallback (host + token are enough).

Only after `cloudId` is available on the MCP path, make a smoke-test issue/search call if needed to confirm the selected tool names. Use the chosen path (MCP **or** REST) consistently for **all** subsequent Jira calls in the run.

### Step 4: Query the scoped issues

**Both modes** use the same per-issue field list and the same separate remote-links fetch below.

**Per-run workspace (required):** Before fetching, choose a unique `RUN_ID` (`YYYYMMDD-HHMMSS`) and a dedicated features directory:
```text
FEATURES_DIR=.work/assess-feature-readiness/runs/<RUN_ID>/features
```
Create that directory empty for this run. **Do not** reuse or append into a shared `features/` folder from a prior scan — leftover JSON would be scored again in Step 5. Pass this same `FEATURES_DIR` to `evaluate_checks.py`.

**Single-feature mode**: Fetch the one issue by key using the field list in **Step 4.3**, then fetch remote links for that issue using **Step 4.4**. Populate `features[]` with that single entry. Run **Step 4.3b** on it. **Persist** the payload under `$FEATURES_DIR/<KEY>.json` (same as Step 4.5) **before** skipping to Step 5 so `evaluate_checks.py` can read it. If description is Atlassian Document Format (ADF object), flatten to plain text **before** persistence (or rely on the evaluator's ADF flattener — never leave a raw dict for R2/R3 regexes without conversion).

**Release-wide mode**:

1. Build JQL from the **resolved scope values** (Step 1.4) and the configured `target_version_field` from [references/readiness-criteria.md](references/readiness-criteria.md) Configuration (default `Target Version`) — substitute these; do not hardcode a project, type, or field name:
   ```
   project IN (<scope_projects>) AND type IN (<scope_issue_types>) AND "<target_version_field>" = "openshift-X.Y"
   ```
   - Omit the `project IN (…)` clause when `--project any` was given; omit `type IN (…)` when `--type any` was given.
   - Example with the defaults: `project IN (OCPSTRAT) AND type IN (Feature) AND "Target Version" = "openshift-X.Y"`.
   - Example retargeted at a team's Epic board: `project IN (CORENET) AND type IN (Epic) AND "Target Version" = "openshift-5.1"`.
   - Record the **exact JQL executed** in the sidecar so a reader can reproduce the scope.
   If `--team <component>` was provided, prefer fetching the release set then filtering **case-insensitively** on `components` (Jira JQL `component =` can be case-sensitive). You may still append `AND component = "<component>"` when the instance matches case, but always verify matches case-insensitively after fetch.
2. Use `maxResults = 50` and paginate until exhausted. Follow the selected search tool's pagination contract: Rovo / `searchJiraIssuesUsingJql` uses `nextPageToken` / `isLast`; use `startAt` only for tools that support offset pagination. Apply the same rule to Epic-child and Feature-parent searches in R4. Track MCP calls against the global budget in Step 5.
3. For each issue, request fields: `summary`, `description`, `issuetype`, `priority`, `status`, `subtasks`, `issuelinks`, `comment`, `labels`, `components`, the configured QA Contact field ID from [references/readiness-criteria.md](references/readiness-criteria.md) Configuration (`qa_contact_field`, default `customfield_10470` on redhat.atlassian.net), and the configured Size field ID (`size_field`, default `customfield_10795`) for R9 sizing. Substitute those configured values — do not hardcode different IDs. **Do not** request `remotelinks` as an issue field — remote links are not part of the main issue response (`/rest/api/3/issue/{key}`); they live at `/rest/api/3/issue/{key}/remotelink`. Include `comment` so the remote-link fallback can find URLs that exist only in comments.
   3b. **Verify field acquisition before running any check.** Run the key check on **every** fetched feature (not only the first). Absent key ≠ null value.
   - Per feature, build `fields_missing[]` for that payload; union into a run-level `fields_missing[]`.
   - If `qa_contact_field` is missing on a feature → that feature's R6 is `unfetched` / ⚠️ Unknown. If it is missing on the first feature (or systematically across the run): resolve once via the Jira field catalog by **name** `QA Contact`, set **`effective_qa_contact_field`** to that ID for the rest of the run, **re-fetch** any payloads already requested under the stale configured ID so they include the resolved key, and record the resolved ID only in the JSON sidecar — do **not** narrate field-ID remapping in the markdown report. If catalog resolve fails, keep R6 as Unknown and leave `effective_qa_contact_field` as the configured ID.
   - If `comment` is missing on a feature → that feature's `comments_available: false`; R1/R11/R12 must not emit ❌ from a missing-URL conclusion — only ⚠️ Unknown — until comments are fetched separately and succeed.
   - If `description` is missing on a feature → do not merge description-sourced URLs; R1/R2/R3/R9/R12 description-dependent paths return ⚠️ Unknown when no substitute evidence exists (never ❌ Missing / Unfilled solely from a missing description key).
   - Record `fields_missing[]`, `qa_contact_field_fetched`, and `comments_available` at the top level of the **JSON sidecar** (and per-feature when they differ). The markdown report only surfaces these when they change how a reader should interpret a check — see Step 7 **Report hygiene**.
   - If ≥2 required fields are missing on the first feature, **STOP** and report rather than scanning 200+ features against a broken fetch.
   - Prefer the helper: `python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" verify-fields --feature <path> --qa-field <configured-qa_contact_field>`.
4. **Fetch remote links separately** for each feature (required for R1, R9, R10, R11, R12):
   - Confirm the parameter/tool name for the discovered MCP namespace (examples seen elsewhere: `properties=remoteLinks`, `include="remote_links"`, or a dedicated remote-links call). Name the tool in logs only after it is confirmed to return data.
   - Attempt the remote-links call. **Always** set `remote_links_status` on the feature — this key is **mandatory on every persisted payload**, never optional:
     - `"ok"` — call succeeded (list may be empty)
     - `"unavailable"` — tool missing, call failed, or response unusable (distinguish from a true empty list)
     - Do **not** treat `"unavailable"` as `"ok"` with zero links
     - Do **not** omit the key. An omitted key is read as `"unavailable"` by the evaluator and will fail the Step 4.6 provenance gate. Write it even on the failure path — especially on the failure path.
   - When the call succeeds, collect remote link entries (`title`/`url`).
   - **Always** also scan the description **and comments** (when `comments_available`) for artifact URLs and **merge** them into `remote_links[]` — even when the remote-link response is nonempty. If comments are truncated, fetch comments separately and paginate until exhausted before concluding no URL exists.
   - Deduplicate by URL, then store `remote_links[]` plus `remote_links_status`.
   - Dependent checks must propagate ⚠️ Unknown when `remote_links_status == "unavailable"` (or comments unavailable) and no substitute URL was found — never invent ❌ Missing from a failed fetch.
5. Store all features in a `features[]` array with their full issue data plus `remote_links[]` and `remote_links_status`. Persist raw payloads under `$FEATURES_DIR/` for this run only (see per-run workspace above).
6. **Provenance gate (required — run before any scoring)**: every persisted payload must carry `remote_links_status`. Verify with:
   ```sh
   python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" evaluate \
     --features-dir "$FEATURES_DIR" --qa-field "$QA_FIELD" --strict-provenance
   ```
   Exit code `2` means one or more payloads lack provenance and **R1 is not reproducible for this run**. Re-fetch the listed features (stamping the key) before continuing. Do **not** score or report a run that fails this gate — a report built on absent provenance will disagree with the next run over identical data. Record `provenance.deterministic` in the sidecar.
7. **Empty-result stop**: if `features[]` is empty after JQL + team filter, **STOP**. Report the exact JQL executed, the resolved `target_version_field`, the `--team` value (if any), and suggest verifying component names. When `--team` matched nothing, list distinct component values seen in the unfiltered release set (if available). **Never emit an all-zero readiness report for an empty set.**
8. Report the total feature count (and team filter if applicable) to the user before proceeding.

### Step 4b: Epic domain (optional — `--include-orphan-epics [PROJECT,…]`)

The scoped project is usually the *product* layer; teams execute in their own Epic project. Two kinds of Epic matter, and the base scan sees neither:

**(a) Linked Epics** — already discovered by R4's traversal. Surface their keys and per-Epic progress in the report instead of collapsing them into one percentage. No extra calls. This applies to **every** team automatically — whatever project their Epics live in — because the keys come from the traversal, not from a list.

**(b) Orphan Epics** — Epics targeting this release with **no parent in the scoped project**.

**Auto-discover the projects to sweep.** Do not require the caller to know their Epic project key. Derive the candidate projects from the Epics already seen in R4's traversal:

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" derive-projects \
  --items <path/to/work-items.json> --doc-projects "<configured doc_projects>"
```

It returns the distinct projects of the engineering Epics found, excluding documentation projects. Resolution order:

1. Explicit `--include-orphan-epics PROJ1,PROJ2` → use exactly those.
2. Otherwise → use the auto-discovered list.
3. If discovery yields nothing (no Epics traversed), **skip the section** and say so — do not guess a project key, and do not emit an empty table.

Then, for each resolved project, run:
```
project = <PROJECT> AND type = Epic AND "<target_version_field>" = "openshift-X.Y" AND parent IS EMPTY
```
Append `AND component = "<component>"` (verified case-insensitively after fetch) when `--team` is set. Expand each orphan's children via `parent = <epic-key>` using the same pagination contract as R4, then compute the same work-item breakdown.

**Check set comes from the kind, not from this step.** Score orphan Epics using the `epic` row of [Issue kinds and check applicability](#issue-kinds-and-check-applicability) — Feature-shaped checks render `N/A`, conditional checks render ⚠️ Unknown when the project does not populate the field, and **never ❌**. Orphan Epics are **excluded** from the Feature-level Release Summary percentages (they are a different kind); give them their own summary line. Cap orphan expansion at the configured `epic_cap`, applying the same fail-closed `traversal_complete` rule as R4.

### Step 4c: Bugs board (optional — `--bugs`)

Query the configured `bugs_project` (default `OCPBUGS`) for issues affecting this release:
```
project = OCPBUGS AND affectedVersion = "X.Y" AND component = "<component>"
```
Substitute `bugs_project` / `bugs_version_field` / `release_blocker_field` from [references/readiness-criteria.md](references/readiness-criteria.md) Configuration. Request fields `status`, `priority`, `components`, and the release-blocker field; normalize the blocker field to a `release_blocker` key on each issue, then bucket with:

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" bugs-board --issues <path/to/bugs.json>
```

Buckets mirror the weekly update: Release Blocker, Critical/Major, Open, POST, ON_QA. A bug may count in several buckets (a blocker is also open) — that is intended. If the query fails, report the section as ⚠️ Unknown; **never** print zeros for a failed or unrun query.

### Step 4d: Component Readiness (optional — `--component-readiness`)

Fetch QE and DEV Component Readiness regression counts for the component from Sippy. Reuse the existing `ci:fetch-regression-details` / `ci:analyze-regression` skills rather than reimplementing the API client. Record `component_readiness_attempted` and, per view, the regression count and the query used. If Sippy is unreachable, report ⚠️ Unknown with the reason in the sidecar — not `0`.

### Step 5: Per feature — run readiness checks

For each feature in `features[]`, run the checks specified by the invocation mode. Read [references/readiness-criteria.md](references/readiness-criteria.md) for the complete specification of each check (R1–R13).

**Deterministic matchers**: for R1/R6/R8 field-presence and quality-item classification, use the committed helper rather than reinventing regexes:

```sh
# Pass the *effective* QA Contact field ID for this run (resolved catalog ID if
# Step 4.3b remapped; otherwise the configured default customfield_10470).
QA_FIELD="<effective_qa_contact_field from this run>"
FEATURES_DIR=".work/assess-feature-readiness/runs/<RUN_ID>/features"
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" selftest
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" evaluate \
  --features-dir "$FEATURES_DIR" \
  --qa-field "$QA_FIELD" \
  --strict-provenance
```

**What `evaluate` does and does not score.** It is the deterministic scorer for **Test plan (R1)**, **Template filled (R2)** and **QA contact (R6)** only, plus kind applicability, field verification and the provenance gate. **Quality Status (R3), Work items (R4), Work item progress (R5), Priority alignment (R7), Quality work items (R8), Definition of Ready (R9), Tests visible in CI (R10), PR evidence (R11), Documentation (R12) and Release Pending (R13) are not mechanised** — compute them from [references/readiness-criteria.md](references/readiness-criteria.md), using the dedicated helpers where they exist (`work-progress` for R5, `is_quality_item` for R8 classification, `evaluate_r4_traversal` for R4 flags). Expect run-to-run variance on the unmechanised checks and do not claim byte-identical reproducibility for them.

The **per-issue verdict is mechanised** and must not be computed by hand — see Step 6.1.

`evaluate` is **kind-aware**. For every payload it returns `project`, `issue_type`, `kind`, and `not_applicable_checks[]`, and it constrains each check result before you see it:

- a check that is **not applicable** to that kind comes back as `status: "not_applicable"` — render `N/A` and exclude it from that check's denominator;
- a **conditional** check whose raw result was a gap is downgraded to `status: "unknown"` with `downgraded_from` recording the original — report ⚠️ Unknown, **never ❌**;
- an **applies** check is returned untouched.

Trust these over the raw status: they are what prevents an Epic, Story or Bug from being marked ❌ for a Feature-shaped field it never had.

The helper's top-level `scope` object reports `kinds`, `projects`, and `mixed_kinds`. Copy it into the sidecar as **`scope_composition`** (the sidecar's own `scope` key already holds `"release"` / `"team"` / `"feature"`). When `mixed_kinds` is true, state the composition in the report rather than presenting a mixed set as if every issue were a Feature.

Additional deterministic helpers — use these instead of hand-rolling the rollups:

```sh
# R5 breakdown + per-Epic rollup; input: {"work_items": [...], "traversal_complete": bool}
# each work item: {"key": ..., "status": ..., "epic": "<owning epic key>"}
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" work-progress --items <path>

# Bugs board buckets; input: {"issues": [...]} or a bare array
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" bugs-board --issues <path>

# Week-over-week delta between two JSON sidecars
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" diff --previous <path> --current <path>
```

Do **not** reimplement R8 with bare `kw in summary` substring checks — that falsely matches `"latest"` → `test`. Always pass the **effective** `qa_contact_field` actually used for fetches in this run (not a stale configured ID after catalog resolve). The evaluator flattens ADF `description` objects to text; prefer converting at fetch time before persistence.

**Check summary** (see reference file for full details):

| Check | Question | Phase | DoR | DoD |
|---|---|---|---|---|
| R1 | Test plan linked? | Planning | ✅ | — |
| R2 | Template filled? | Planning | — | ✅ |
| R3 | Quality Status populated? | Stabilization | — | ✅ |
| R4 | Work items exist? | Development | — | ✅ |
| R5 | Work items done? | Development | — | ✅ |
| R6 | QA contact assigned? | Planning | ✅ | — |
| R7 | Priority vs coverage adequate? | Stabilization | — | ✅ |
| R8 | Quality work items created? | Planning | ✅ | — |
| R9 | DoR criteria met? | Planning | ✅ | — |
| R10 | Tests visible in CI? | Development | — | ✅ |
| R11 | PR verification evidence? | Development | — | ✅ |
| R12 | Documentation exists? | Development | — | ✅ |
| R13 | Release Pending eligible? | Stabilization | — | ✅ |

**Data reuse**: R2 and R3 share the same description fetch. R4 feeds R5 and R8. R1 and R6 feed R9. Avoid redundant MCP calls by reusing fetched data across checks.

**Global MCP call budget**: default **1500** calls per invocation. Count every issue/search/remote-link/comment page. When the budget is exhausted: finish the feature currently in progress, mark remaining features `not_assessed`, record `mcp_calls_used` / `mcp_call_budget` in the **JSON sidecar**, and surface only the **Not assessed (budget)** count in the Release Summary. Do not put call-budget counters, MCP/REST transport notes, or credential details in the markdown report.

**Hierarchy traversal**: R4 uses **two-level traversal** — for each assessed issue, it collects direct subtasks and `issuelinks` (level 1), also searches `parent = <issue-key>` for children that omit those fields, then expands each linked engineering Epic via JQL `parent = <epic-key>` **plus Epic `subtasks` only** (level 2). Epics are followed **regardless of which project they belong to**. Do **not** count an Epic's arbitrary `issuelinks` as children. Cap at `epic_cap` (default 20) Epics per issue to bound API calls. **If the cap is hit, or any required parent/Epic-child search or page fails**, set `traversal_complete = false` and treat R5 `%` as an incomplete sample (never report ✅ All Done / R13-eligible 100% from a truncated or failed set). See [references/readiness-criteria.md](references/readiness-criteria.md) for the full R4/R5 specification.

**Traversal must fail closed.** `traversal_complete` defaults to **false** and may be set true **only** after every required search was *issued*, returned successfully, and the Epic cap was not hit.

**Count the searches you issue.** Every assessed issue requires at least the `parent = <issue-key>` search, so a real run always issues ≥ 1. Pass that count as `child_searches_attempted` to `evaluate_r4_traversal`. When it is absent the traversal is **unconfirmed** → `traversal_complete: false`, `status: unknown`. This is what distinguishes "the Epic expansion ran and found nothing" (`none`, definitive ❌) from "the Epic expansion silently never ran" (`unknown`, ⚠️) — two states that previously arrived identically and both scored as a confirmed ❌ None.

`epics_traversed: 0` with `traversal_complete: true` is legal **only** when the parent search was issued and genuinely returned zero engineering Epics (a childless issue). It is a contradiction — and must never be emitted — when no search was issued.

**Stamp a `level` on every collected work item**: `1` for direct children (Feature `subtasks`, filtered `issuelinks`, `parent = <issue-key>` results), `2` for items discovered inside an Epic. `grandchildren_count` counts only `level == 2`.

Use the helpers, which enforce all of this:

```sh
# R4 flags with fail-closed semantics (Python API)
evaluate_r4_traversal(items, epics_traversed=N, child_searches_attempted=M)

# R5 rollup + per-Epic breakdown; traversal_complete propagates to every Epic row
python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" work-progress --items <path>
```

**Record Epic identity.** Each collected work item must carry the key of its owning Epic so the report can name which Epic is lagging. Populate `work_items_keys`, `epics_traversed`, and `epic_progress` (Epic key → `{total, done, in_progress, not_started, blocked, completion_pct}`) on every feature. A report that never names an Epic key is not tracing the Epic domain, regardless of what the counts say.

```
Assessed issue (any project, kind = feature/initiative/epic)
  ├── subtasks[]              ← level 1: direct children
  ├── issuelinks[]            ← level 1: linked Epics, Stories, Tasks
  ├── parent = <issue-key>    ← level 1: children missing from the fields above
  │     ├── <ANYPROJ>-2137 (Epic)   ← any project key; nothing is hardcoded
  │     │     ├── Story-1     ← level 2: parent=<epic> + epic subtasks only
  │     │     └── Story-2     ← (Epic issuelinks are NOT children)
  │     └── <doc-project>-20703 (Epic)  ← excluded from R4/R5 (passed to R12)
  │           └── Task-1      ← not counted in engineering totals
  └── (R5 computes completion % across engineering items only from both levels)
```

**Documentation items are identified by configuration, not by a literal project key.** An item is documentation tracking when its project is in the configured `doc_projects` list **or** its issue type is `Document` / `Documentation`. Use the helper's `is_documentation_item` semantics; never test for a hardcoded prefix. Everything else with an engineering kind counts as work.

### Step 6: Aggregate results

1. **Compute per-issue verdicts with the helper — never by hand.** Counting ❌/⚠️ across 13 checks × N issues mentally is the determinism rule's worst failure mode. Write the per-issue `checks` into the sidecar first, then run:
   ```sh
   python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" verdict \
     --report <path/to/readiness-report.json> --in-place
   ```
   It rewrites each issue's `verdict` plus `scored_checks[]`, `failed_checks[]`, `unknown_checks[]`, `critical_trip_checks[]` and `checks_not_applicable[]`, and refreshes the `summary` buckets (`total`, `ready`, `partial`, `at_risk`, `critical`). Report those values verbatim; if a verdict looks wrong, fix the underlying check status, not the verdict.

   The logic it applies — stated here so the output is reviewable, **not** so you re-execute it:
   ```
   # Restrict to the kind's applicable set before counting
   scored  = [c for c in checks if check_applicability(kind, c) != "no"]
   #         ...and drop not_applicable / na / not_assessed statuses entirely

   # Count hard failures: ❌ and 🔴 (e.g. R13 Not Eligible) both count as failed
   # ⚠️ Unknown does not count as failed, but any Unknown blocks READY
   failed = count(❌ in scored) + count(🔴 in scored)
   unknowns = count(⚠️ in scored)

   IF priority ∈ {Critical, Blocker} AND any of (R1, R4, R6) that APPLY
      UNCONDITIONALLY is ❌:
     verdict = 🔴 CRITICAL
   ELIF failed >= 4:
     verdict = 🔴 AT RISK
   ELIF failed >= 1 OR unknowns >= 1:
     verdict = ⚠️ PARTIAL
   ELSE:
     verdict = ✅ READY
   ```
   Ready requires zero hard failures **and** zero unknowns among applicable checks (a lone R13 Unknown must be Partial, not Ready). A check that is `N/A` for the kind can never trigger the Critical branch — e.g. an Epic has no Definition of Ready to fail. A check that is merely **conditional** for the kind cannot trigger it either: a conditional miss is ⚠️ Unknown, and Unknown is not a confirmed gap.
   Also record `kind`, `issue_type`, and `checks_not_applicable[]` per issue in the sidecar so a reader can see why a column is blank.
2. **Group features by team**: Use each feature's Jira `components` field to assign it to team groups. In release-wide mode, a feature with multiple components appears under each. Features with no components go under `"Unassigned"`. In **team-scoped mode** (`--team`), only the filtered component's section appears in the output — other components from multi-component features are not shown as separate groups. Match `--team` **case-insensitively**.
3. Per-team stats: For each team group, count `total`, `ready`, `partial`, `at_risk`, `critical`.
4. Release-level stats: Count overall totals, `% with plans` (**only R1=linked**), `% template filled`, `no_qa_contact` (**only R6=`empty`**), `qa_contact_unknown` (**R6=`unfetched`/`unknown`**), `critical gaps`, `not_assessed`. **Each percentage's denominator is the number of issues for which that check applies** — never the total issue count. When a mixed-kind scan makes a denominator differ from the total, state it (e.g. `Template fully filled | 3/12 features (Epics N/A)`).
5. **Saturation / calibration check** (required when ≥10 features assessed): for each check, if a single verdict accounts for **100%** of results, add a calibration flag rather than reporting the number bare. Use the **English check name** in the markdown (JSON may keep `R<n>`):
   `⚠️ CALIBRATION: <English check name> returned <verdict> for 100% of N features. This is consistent with either a genuine org-wide gap or a data-acquisition failure. Verify before acting: <what that check depends on>.`
   Place these flags **above** the Release Summary table. Helper: `python3 "${CLAUDE_SKILL_DIR}/scripts/evaluate_checks.py" saturation --report <sidecar> [--sippy-attempted]`.

   The helper already excludes `not_applicable` / `na` / `not_assessed` statuses from saturation and suppresses the CI flag unless Sippy was queried, so a single-kind scan (e.g. `--type Epic`, where every Feature-shaped check is legitimately N/A) produces no flags rather than one per N/A column. Pass `--sippy-attempted` only when `--sippy` was actually used; the helper also reads `sippy_attempted` from the sidecar.

   **Do not cry wolf about a query you never ran.** Before emitting a calibration flag, check whether the underlying query was attempted:
   - **Tests visible in CI (R10)** — if `sippy_attempted == false`, Sippy was never queried. Suppress the calibration flag and instead state plainly: *"Tests visible in CI: not queried (run with `--sippy`)."* Describing an unrun query as "consistent with a data-acquisition failure" manufactures a false alarm on the metric QE cares most about.
   - **Bugs board / Component Readiness** — same rule: if the flag was not passed, omit the section rather than flagging saturation.
   - **Test plan (R1)** — if the Step 4.6 provenance gate failed, the saturation is a *tooling* artifact. Say so explicitly and do not present the percentage as a finding about the team.
6. **Epic rollups** (team-scoped): aggregate `epic_progress` across issues into a per-Epic table, naming the Epic keys exactly as they came back from Jira (any project). When `--include-orphan-epics` was passed, build a separate orphan-Epic group with its own counts, kept out of the Feature-level percentages.
7. **Bugs board / Component Readiness / Trend**: attach the Step 4c / 4d results, and when `--compare` was passed run the `diff` helper against the referenced sidecar (`latest` resolves to `.work/assess-feature-readiness/readiness-report-latest-<scope>-<release|team|key>.json` for **this run's scope** — never a different scope's pointer). Classify each delta as **scope change** (feature added/removed from the query) or **movement** (verdict or work-item count changed for a feature present in both) — never let a scope change read as progress.
8. Sort: within each team group, sort features by gap severity (critical first). Sort team groups by worst verdict (teams with critical gaps first).
9. **Single-feature mode**: Skip grouping. Present the one feature's full check-by-check detail directly, with **English check names** in the Check column (not bare `R1` / `R4`).

### Step 7: Produce output

Generate two outputs with **scoped, collision-safe filenames** (include seconds; never clobber a prior run in the same minute):

- Markdown: `.work/assess-feature-readiness/readiness-report-<scope>-<release|team|key>-<YYYYMMDD-HHMMSS>.md`
- JSON: `.work/assess-feature-readiness/readiness-report-<scope>-<release|team|key>-<YYYYMMDD-HHMMSS>.json`
- Prefer writing under `.work/assess-feature-readiness/runs/<RUN_ID>/` alongside `$FEATURES_DIR`. Also copy/symlink the JSON to a **scope-keyed** latest pointer, `readiness-report-latest-<scope>-<release|team|key>.json`, in `.work/assess-feature-readiness/`.
- **`--compare latest` resolves against the current run's scope only.** A single global `readiness-report-latest.json` would let a team run diff against a release-wide run, reporting every out-of-team issue as "removed". If no latest pointer exists for this scope, say so and skip the Changes section — never diff across scopes, even when the scope-change warning would fire.

`<scope>` is `release`, `team`, or `feature`. Examples: `readiness-report-team-networking-20261116-143045.json`, `readiness-report-release-openshift-5.1-20261116-150012.json`.

#### Markdown report (shown in chat)

**Report hygiene (required — all scopes, including single-feature / `--check dor|dod`)**: The chat markdown is for QE leads, release managers, and WG readers. It must contain **feature readiness results only**.

**Never include in the markdown report** (chat or `.md` file):
- MCP / Claude / agent setup, namespace discovery, OAuth, CONNECT_TIMEOUT, or "needs auth" status
- Transport choice (MCP vs REST vs `gh`), hostnames, cloudId, credentials, or "operator's credentials"
- Raw custom-field IDs, field-ID remapping stories, or "config is stale" narratives
- Call counts / budgets (`11 REST / 1500`), tool names, or pagination internals
- Multi-bullet "acquisition caveats" about the session
- Bare check codes as the primary label (`R1`, `R4`, …) in prose, tables, calibration notes, or "why Critical" explanations — readers should not have to decode internal IDs

Those details belong only in the **JSON sidecar** (and optionally a one-line operator note *after* the report if the user asks why a check is Unknown). Prefer human field names in any coverage note (e.g. "QA Contact") over `customfield_*`.

**Plain-language checks (required in markdown):** Always use the English check names below. JSON sidecar keys may stay `R1`…`R13`. Optional short codes in parentheses are OK only after the English name (e.g. `Test plan (R1)`), never alone in reader-facing sentences.

| Code | English name (use this in the report) |
|---|---|
| R1 | Test plan |
| R2 | Template filled |
| R3 | Quality Status table |
| R4 | Work items |
| R5 | Work item progress |
| R6 | QA contact |
| R7 | Priority alignment |
| R8 | Quality work items |
| R9 | Definition of Ready |
| R10 | Tests visible in CI |
| R11 | PR evidence |
| R12 | Documentation |
| R13 | Release Pending eligible |

**Bad:** `Priority is Critical and both R1 = ❌ and R4 = ❌, which triggers the CRITICAL branch…`  
**Good:** `Priority is Critical, and both the test plan and work items are missing (❌), so the verdict is Critical.`

**Data coverage** — omit the section entirely when every required field was fetched and remote links / comments were available. Include it **only** when missing data changes how a verdict should be read:

```markdown
## Data coverage
| Item | Value |
|---|---|
| Fields not returned | none — or human-readable names (e.g. QA Contact) |
| QA contact evaluable | yes / no (no → QA contact is Unknown, not confirmed missing) |
| Comments available | yes / no |
| Remote links | available (N) / unavailable |
| Remote-link provenance | confirmed on all N features / **missing on N features — test plan results not reproducible** |
| Epic traversal | complete / incomplete (N epics unread) |
```

The **Remote-link provenance** row is required whenever any payload lacked `remote_links_status`. When that happens the test-plan percentage is a tooling artifact — say so, and do not present it as a finding about the team.

Do **not** add free-form caveats under this table.

**Release-wide / team-scoped mode** — grouped by team:

```markdown
# Feature Readiness Report — openshift-X.Y
Generated: <date>
<N days to feature freeze (YYYY-MM-DD) — omit this line entirely when no --milestone was given>

## Calibration
⚠️ CALIBRATION: ... (omit section if none)

## Data coverage
... (omit section if nothing incomplete — see Report hygiene)

## Release Summary
| Metric | Value |
|---|---|
| Total issues assessed | N |
| Composition | 45 Feature · 2 Epic (omit row when all one kind) |
| Teams | N |
| ✅ Ready | N (%) |
| ⚠️ Partial | N (%) |
| 🔴 At Risk | N (%) |
| 🔴 Critical | N (%) |
| With test plans | N (%) |
| Template fully filled | N (%) |
| QA contact missing (confirmed empty) | N |
| QA contact unknown (unfetched) | N |
| Not assessed (budget) | N |
| Critical features without plans | N |

## Team: <Component> (5 issues — 2 ✅ 2 ⚠️ 1 🔴)

### Readiness overview

Add a **Kind** column whenever a scan covers more than one kind, so a reader can tell why some cells are `N/A`.

| Issue | Kind | Epics | Priority | Status | Plan | Template | QA | Work Items | Docs | DoR | Verdict |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `<SCOPE>-2962` | feature | `<EPICPROJ>-7289` | Critical | In Progress | ❌ | ❌ | ⚠️ | ❌ 0 | ❌ | 0% | 🔴 |
| `<EPICPROJ>-7482` | epic | — | Major | In Progress | ⚠️ | N/A | ⚠️ | ✅ 31 | N/A | N/A | ⚠️ |

### Quality & delivery detail

| Issue | Quality Status | Work Progress | Priority Align | Quality Items | CI Visible | PR Evidence | RP Eligible |
|---|---|---|---|---|---|---|---|
| `<SCOPE>-3358` | ✅ | 12/19 done (63%) · 5 in progress · 0 blocked · 2 not started | ✅ | ✅ | ⚠️ | 22 PRs: 14 merged | N/A |

Render **Work Progress** as the full breakdown above — never a bare `61%`. Append `(sample — traversal incomplete)` when `completion_definitive` is false. Render `N/A` (not ❌) for every check the issue's kind marks not applicable.

### Epic progress
(Only when Epics were traversed. Names the Epic the team actually tracks, in whatever project it lives.)

| Epic | Parent | Progress |
|---|---|---|
| `<EPICPROJ>-7289` | `<SCOPE>-3358` | 12/19 done (63%) · 5 in progress · 0 blocked · 2 not started |

### Orphan epics (no parent in the scoped project)
(Only with `--include-orphan-epics`. Scored with the `epic` kind's check set — Feature-shaped checks are N/A — and excluded from the Feature percentages above. Name the projects swept, and whether they were auto-discovered or given explicitly.)

| Epic | Status | Progress | Work Items | Quality Items | PR Evidence |
|---|---|---|---|---|---|
| `<EPICPROJ>-7482` | In Progress | 14/31 done (45%) · 10 in progress · 0 blocked · 7 not started | ✅ | ✅ | ⚠️ |

## Bugs
(Only with `--bugs`. Omit the section when not requested; show ⚠️ Unknown — not 0 — when the query failed.)

| Bucket | Count |
|---|---|
| Release Blocker | 3 |
| Critical/Major | 12 |
| Open | 37 |
| POST | 7 |
| ON_QA | 0 |

## Component Readiness
(Only with `--component-readiness`.)

| View | Regressions |
|---|---|
| QE | 2 |
| Dev | 7 |

## Changes since <date of compared run>
(Only with `--compare`. Separates scope churn from real movement.)

| Change | Detail |
|---|---|
| Features added | OCPSTRAT-3591, OCPSTRAT-59 |
| Features removed | OCPSTRAT-1209, OCPSTRAT-3223 |
| Verdict changes | OCPSTRAT-3358 partial → critical |
| Work-item count changes | OCPSTRAT-1158 4 → 27 (likely acquisition change, not progress) |

## Features Requiring Immediate Attention
1. ...
```

**Scope-change warning (required)**: when `features_added` or `features_removed` is non-empty, state plainly that the comparison set changed, so summary percentages between the two runs are **not** directly comparable. A large jump in a feature's work-item count usually means the traversal improved, not that the team delivered — label it as such rather than implying progress.

**Single-feature mode** — full check-by-check detail (state clearly when QA contact was unfetched / Unknown). Same hygiene: no Acquisition/MCP/setup dump; lead with the feature key, verdict, and checks. Example check table:

```markdown
## Checks
| Check | Result | Detail |
|---|---|---|
| Test plan | ❌ Missing | No linked test-plan URL |
| Template filled | ⚠️ … | … |
| Work items | ❌ None | No child Stories/Tasks/Epics |
| QA contact | ✅ … | … |
```

For "why this verdict" prose, name the checks in English (see Report hygiene) — never `R1 = ❌ and R4 = ❌`.

#### JSON sidecar

Write the scoped JSON with the structure in [references/readiness-criteria.md](references/readiness-criteria.md), including top-level `fields_missing`, `comments_available`, `qa_contact_field_fetched`, `calibration_flags`, `mcp_calls_used`, `mcp_call_budget`, and summary fields `no_qa_contact` + `qa_contact_unknown` + `not_assessed`. Sidecar may also record transport/field-resolution diagnostics for operators; **do not mirror that prose into the markdown report**.

### Step 8: Present to user

1. Show the markdown summary and per-feature table in chat — **lead with Calibration** (if any), then **Release / feature Summary**, then check tables. Include **Data coverage** only when incomplete fetches affect interpretation (per Report hygiene).
2. Offer to drill into any specific feature for detailed check results.
3. Offer to run `/openshift-developer:generate-test-plan` for features with R1=❌ (not for R1=⚠️).
4. Offer to export the report or take action on critical gaps.
5. If the user asks why a check is Unknown, briefly explain data coverage — still without dumping MCP/OAuth/setup logs. Recommend a known-good single-feature calibration run when instance field mapping may have changed.

## Arguments
- `$1` — Release version string (e.g. `openshift-5.1` or `5.1`) **or** a single Jira issue key of **any** project and type (e.g. `OCPSTRAT-2962`, `CORENET-7289`) (required)
- `--team <component>` — Filter to issues with this Jira component (case-insensitive)
- `--project <KEY[,KEY]|any>` — Projects to scan (default from `scope_projects`, `OCPSTRAT`). `any` drops the project filter
- `--type <Type[,Type]|any>` — Issue types to scan (default from `scope_issue_types`, `Feature`). `any` drops the type filter
- `--check dor` — Run only Definition of Ready checks (R1, R6, R8, R9), intersected with the kind's applicable set
- `--check dod` — Run only Definition of Done checks (R2, R3, R4, R5, R7, R10, R11, R12, R13), intersected with the kind's applicable set
- `--sippy` — Attempt Sippy queries for R10 (off by default)
- `--include-orphan-epics [PROJECT,…]` — Also sweep Epics that target the release but have no parent in the scoped project, scored with the `epic` kind's check set. **Projects are optional and auto-discovered** from the traversal when omitted (`--include-team-epics` is a deprecated alias)
- `--bugs` — Add the bugs board (Release Blocker / Critical-Major / Open / POST / ON_QA)
- `--component-readiness` — Add QE and Dev Component Readiness regression counts from Sippy
- `--compare <RUN_ID|latest>` — Add a "Changes since" section diffing against a prior run's JSON sidecar of the **same scope**
- `--milestone <name>=<YYYY-MM-DD>` — Repeatable. Known milestone dates (`feature_freeze`, `branch_out`, `first_rc`); prints days-to-gate in the header and frames risk against it. Omitted → no header line, never a guessed date

## Examples

1. **Full readiness scan for a release** (grouped by team):
   ```text
   /openshift-developer:assess-feature-readiness openshift-5.1
   ```

2. **Team-scoped scan** (only networking features):
   ```text
   /openshift-developer:assess-feature-readiness openshift-5.1 --team networking
   ```

3. **Single issue deep-dive** (use as calibration before large scans) — any project, any type:
   ```text
   /openshift-developer:assess-feature-readiness OCPSTRAT-2962
   /openshift-developer:assess-feature-readiness CORENET-7289
   ```

4. **DoR-only check for a team**:
   ```text
   /openshift-developer:assess-feature-readiness openshift-5.1 --team monitoring --check dor
   ```

5. **DoD-only check across the release**:
   ```text
   /openshift-developer:assess-feature-readiness 5.1 --check dod
   ```

6. **Full team weekly-update equivalent** — Features, their Epics, orphan Epics (projects auto-discovered), bugs board, Component Readiness, and week-over-week delta. Works for **any** team by changing only `--team`:
   ```text
   /openshift-developer:assess-feature-readiness openshift-5.1 --team networking \
     --include-orphan-epics --bugs --component-readiness --compare latest
   ```

7. **Epic-domain only** — trace the team's own Epics without the extra sections:
   ```text
   /openshift-developer:assess-feature-readiness openshift-5.1 --team storage --include-orphan-epics
   ```

8. **Assess a team's Epic board directly** — no product-layer parent required:
   ```text
   /openshift-developer:assess-feature-readiness openshift-5.1 --project CORENET --type Epic
   ```

9. **Any project, any type** — assess everything a team targets at a release, whatever its shape:
   ```text
   /openshift-developer:assess-feature-readiness openshift-5.1 --project any --type any --team networking
   ```

## Guidelines
- Fetch Jira data via MCP **or** authenticated Jira REST (`JIRA_API_TOKEN` / equivalent) — never scrape HTML or guess. Prefer MCP when available; REST is fine when MCP is not. Do not put the transport choice in the markdown report
- Reuse fetched data across checks to minimize API calls
- Resolve QA Contact via `qa_contact_field` in readiness-criteria.md Configuration (default `customfield_10470` on Cloud); substitute that value in Step 4 field requests and R6
- Resolve Size via `size_field` in readiness-criteria.md Configuration (default `customfield_10795`); include it in Step 4 fetches and treat a non-empty value as R9 sizing pass (t-shirt sizing is acceptable)
- Resolve release JQL via `target_version_field` in readiness-criteria.md Configuration (default `Target Version`); substitute that value in Step 4 JQL
- **Never hardcode a Jira project key or issue type in logic, JQL, or classification.** Read `scope_projects`, `scope_issue_types` and `doc_projects` from Configuration or the CLI flags. Project keys may appear in prose only as illustrative examples
- Decide which checks to score from the issue's **kind**, via the `applicability` helper — not from its project prefix. Render not-applicable checks as `N/A`, never ❌, and exclude them from denominators
- Auto-discover Epic projects with the `derive-projects` helper instead of asking the user for a project key; fall back to skipping the section, never to a guess
- Do not check ownership/process items (PM assignment, rank, capacity) — only quality artifacts
- Sort output by severity so the most critical gaps appear first
- When a check cannot be evaluated (unfetched field, `remote_links_status=unavailable`, missing comments), report as ⚠️ Unknown rather than ❌
- Prefer `--team` scans until a run fits the call budget; merge sidecars mentally rather than stalling a 234-feature unbounded scan
- Treat saturated 0%/100% headline metrics as alarms until Data coverage / sidecar confirms the underlying field was fetched
- Keep the markdown report audience-facing: no Claude setup, MCP health, OAuth, REST fallback, custom-field remapping, or call-budget prose — put that in the JSON sidecar only
- In markdown, always say **Test plan**, **Work items**, **QA contact**, etc. — not bare `R1` / `R4`. JSON may keep `R1`…`R13` keys
- **Always stamp `remote_links_status` on every persisted payload**, including on the failure path, and run the Step 4.6 provenance gate before scoring. A run that fails the gate must be re-fetched, not reported
- Never default absent provenance to `"ok"`; absent means unconfirmed, which means ⚠️ Unknown
- `traversal_complete` is false until proven true — pass `child_searches_attempted` (≥1 on any real run) to `evaluate_r4_traversal`; an unreported search count means the traversal is unconfirmed, not finished
- Stamp `level` (1 = direct child, 2 = found inside an Epic) on every collected work item so `grandchildren_count` is not inflated by level-1 children
- Compute per-issue verdicts with `evaluate_checks.py verdict`, never by hand; report its `summary` buckets verbatim
- Validate `--project` / `--type` / `--team` against the patterns in Step 1.4 before putting them in JQL; reject rather than escape
- `--compare latest` resolves only within the current scope — never diff a team run against a release-wide run
- Render work progress as `done · in progress · blocked · not started`, not a bare percentage; mark non-definitive samples explicitly
- Name the team's own Epic keys in team-scoped reports, whatever project they live in — readers recognize their Epics, not the product-layer parent
- Omit optional sections that were not requested; never print `0` for a query that was not run, and suppress the CI calibration flag when `sippy_attempted` is false
- When a `--compare` run shows features added or removed, label it a scope change and warn that the two runs' percentages are not comparable

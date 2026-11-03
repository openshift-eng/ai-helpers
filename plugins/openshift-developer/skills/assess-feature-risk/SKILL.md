---
name: assess-feature-risk
description: Score project risk for OCPSTRAT features targeting a release (or a team / single feature) using readiness check results and risk factors F1–F15. Produces a ranked markdown risk report and risk-report.json sidecar. Use when QE leads need triage order or release managers need go/no-go data.
allowed-tools: Read, Write, Bash(python3 *), Bash(gh *), Skill, mcp__atlassian__*, mcp__plugin_jira_atlassian__*, mcp__user_jira__*
---

## Name
openshift-developer:assess-feature-risk

## Synopsis
```text
/openshift-developer:assess-feature-risk <release-version|OCPSTRAT-KEY> [--team <component>]
```

## Description
Ranks OCPSTRAT Features by **project risk** (was planning done?) — not product risk (are there code bugs?). Consumes readiness check results (R1–R13), evaluates weighted risk factors (F1–F15) with group caps, and produces a ranked risk report plus a scoped JSON sidecar.

**Audience**: QE leads (triage order), release managers (go/no-go data), team leads.

**Advisory only** — this skill recommends actions; it never gates CI, never blocks Jira transitions, and never mutates Jira.

**Depends on** a sound `assess-feature-readiness` sidecar (or live readiness run). This skill has **no independent quality data** of its own.

**Accuracy rule**: Never treat unfetched / unavailable upstream readiness data as a confirmed risk hit. Prefer excluding the factor (`factors_uncertain[]`) over scoring a false gap. Headline “everything Critical” results must be saturation-/calibration-flagged when they saturate.

### Scoping modes

| Mode | `$1` / flags | Scope |
|---|---|---|
| **Release-wide** | `openshift-5.1` or `5.1` | All OCPSTRAT Features targeting this release, ranked by risk |
| **Team-scoped** | `openshift-5.1 --team node` | Features whose Jira `components` include the given component (**case-insensitive**). Report title must read `<release> / <team>` |
| **Single-feature** | `OCPSTRAT-3266` | Deep-dive risk score for one feature (preferred for decisions) |

## Implementation

### Step 1: Parse input

1. Accept `$1` as the first positional argument.
2. **Determine scope**:
   - If `$1` matches an OCPSTRAT issue key pattern (e.g. `OCPSTRAT-3266`): **single-feature mode**. Still run Steps 2–3 (data path + cloudId when needed).
   - Otherwise treat `$1` as a release version string:
     - Strip the `openshift-` prefix if present (e.g. `openshift-5.1` → `5.1`).
     - Validate: must match pattern `X.Y` where X and Y are integers. Reject with an error if invalid.
     - Reconstruct the full release string as `openshift-X.Y` for queries and report headers.
3. **Parse `--team`** (optional, release mode only): store the component name. Matching is **case-insensitive** against Jira / readiness component names. A team-scoped run must **not** claim to be a full-release ranking.

### Step 2: Choose a Jira data path (only when fetching live)

Prefer Jira MCP when it works. **Authenticated Jira Cloud REST is also valid** when MCP is unavailable — e.g. `JIRA_API_TOKEN` + Atlassian email/user. Never scrape HTML or guess field values. Do **not** narrate which path you chose in the markdown report (see Step 8 Report hygiene).

When consuming a readiness sidecar only (no live Jira), skip to Step 4.

**MCP path (preferred when available):**

1. Inspect available tool metadata for candidate namespaces, preferring this order when present:
   - `mcp__atlassian__*`
   - `mcp__plugin_jira_atlassian__*`
   - `mcp__user_jira__*`
2. From the chosen namespace, note the issue tool, the search tool, and `getAccessibleAtlassianResources`.
3. Proceed to Step 3 to acquire `cloudId` **before** the first issue fetch.

**REST fallback:** If no MCP namespace works and credentials are available, call `https://redhat.atlassian.net/rest/api/2/` (or `/rest/api/3/`). Record `data_path: "rest"` only in the JSON sidecar.

### Step 3: Acquire cloudId (MCP path)

Call `getAccessibleAtlassianResources` to obtain the `cloudId`. Required for MCP-backed Jira calls — including single-feature mode. Skip when using REST fallback or a complete readiness sidecar.

### Step 4: Get readiness data

Risk scoring requires R1–R13 results per feature. **Do not re-implement R1–R13 inline**. Consume readiness output only.

**Per-run workspace (required):** Choose a unique `RUN_ID` (`YYYYMMDD-HHMMSS`) and write under:
```text
.work/assess-feature-risk/runs/<RUN_ID>/
```
Do not clobber prior run artifacts in a shared folder without a dated name.

#### 4.0 Input sufficiency gate (run before any scoring)

1. **Scope match for cached sidecars**
   - Reject a cached readiness sidecar for a **release-wide** run unless `scope == "release"` AND `release` matches.
   - A `scope: "team"` readiness sidecar may be used **only** for an explicitly team-scoped risk run (`--team`); the report title must then read `<release> / <team>`, never the bare release.
2. **"Looks complete" is a checked predicate** — all must pass:
   - `scope` appropriate (above)
   - `release` matches
   - `generated` within `sidecar_max_age_days` (default **7** days)
   - R1–R13 present on ≥ **95%** of features
   - no silent `fields_missing[]` / `unfetched` provenance that would make R6/R1/etc. look empty when never fetched
   - Print the sidecar age and each sub-check verdict (operator note OK; not in markdown report body). On any failure: name which failed and offer to re-run readiness — **do not** proceed silently.
3. **Factor reachability** — for each of F1–F15, determine whether its input is present. Build `factors_unreachable[]` and `reachable_max` = sum of max weights of reachable factors. **F7 is always unreachable** until `analyze-plan-drift` exists.
4. **Rescale or refuse**
   - If `reachable_max < 40`: **STOP**. Message: `Insufficient input to rank risk — only N of 15 factors are evaluable (<list>). Run assess-feature-readiness with full R1–R13 coverage first.` Do **not** emit a ranked report.
   - Otherwise scale thresholds: `critical = 0.225 × reachable_max`, `high = 0.15 × reachable_max`, `medium = 0.075 × reachable_max`. State raw ratios and scaled cutoffs in the report header; cutoffs are displayed as the **minimum integer score** meeting each ratio (ceiling), so a displayed `high≥11` means a score of 10 is still medium.
5. **Coverage line (always, when scoring)** — above the summary table:  
   `Scored N of M features in <release>. Factors evaluable: X/15 (<unreachable list, English factor names>). Maximum achievable score: <reachable_max>/80.`
6. **Provenance** — carry `qa_contact_status`, `remote_links_status`, and any `fields_missing[]` from readiness. A factor whose upstream check was `unfetched`/`unavailable` goes in `factors_uncertain[]` and is **excluded from the score** (not counted as a hit).

#### 4.1 Release-wide / team-scoped mode — obtain data

1. Prefer `.work/assess-feature-readiness/readiness-report-*.json` (latest matching scope) **only if** Step 4.0 passes.
2. For `--team`, filter features **case-insensitively** on `components` after load (even when the readiness sidecar was release-wide).
3. Otherwise run `/openshift-developer:assess-feature-readiness openshift-X.Y` (add `--team` when team-scoped) and consume its check results.
4. **Hermetic / fixture mode**: if features already include a complete `checks` object (R1–R13), use those values as-is. **Do not** re-derive checks from description/links. If checks are incomplete → apply Step 4.0 refuse path.

#### 4.2 Single-feature mode

1. Fetch the one OCPSTRAT Feature via MCP/REST (or hermetic fixture) with fields: `summary`, `description`, `priority`, `status`, `subtasks`, `issuelinks`, `labels`, `components`, QA contact. **Do not** request `remotelinks` as an issue field.
2. **Fetch remote links separately** (same pattern as readiness) → store `remote_links[]` and `remote_links_status`.
3. Run `/openshift-developer:assess-feature-readiness OCPSTRAT-XXXX` (or consume fixture `checks`). Never inline-evaluate R1–R13.
4. Apply Step 4.0 on the single-feature check set (reachable_max still applies; F7 unreachable).

#### 4.3 Empty-result stop

If zero features are available after Steps 4.1/4.2: **STOP**. Report the resolved release/key, `--team` value (if any), sidecar path consulted (if any), and whether readiness was invoked. When `--team` matched nothing, list distinct component values seen in the unfiltered set (if available). **Never** emit an all-zero "no risk" report for an empty set.

Store results as `features[]` with: `key`, `name`/`summary`, `priority`, `status`, `components`, `checks` (R1–R13), `description` (for F2), `issuelinks_count`, provenance fields.

### Step 5: Collect risk signals per feature

| Signal | Source |
|---|---|
| `priority`, `status`, `components` | Jira / fixture / readiness |
| R1–R13 check results + provenance | Step 4 |
| Customer evidence | Mechanical F2 parse of **Customer Considerations** only ([reference](references/risk-scoring-model.md)) |
| `issuelinks_count` | Count of issue links |
| `drift_score` | **Ignored for scoring** until analyze-plan-drift exists (F7 planned) |
| `pr_count` | From R11 |
| `days_to_code_freeze` | Calendar in reference, or fixture override; warn if release missing from calendar |
| `blocked_count` | From R5 |
| `estimated_tests`, `automation_pct_valid` | From R3 — **consume the boolean**, do not re-parse pct text |

### Step 6: Apply risk scoring model (F1–F15)

Evaluate factors using [references/risk-scoring-model.md](references/risk-scoring-model.md) via the committed helper (do not reinvent F2 / group caps):

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/score_risk.py" selftest
python3 "${CLAUDE_SKILL_DIR}/scripts/score_risk.py" score \
  --readiness <readiness-report.json> \
  --out-dir ".work/assess-feature-risk/runs/<RUN_ID>" \
  --days-to-freeze <N> \
  [--team <component>]
```

For hermetic fixtures: pass `--fixture <input.yaml>` instead of `--readiness`.

Manual fallback (only if the helper cannot run): follow the reference algorithm exactly.

1. Skip unreachable / uncertain / F7 (planned).
2. Sum weights → `raw_score`; append `active_factors[]` with **English names**.
3. Apply **group caps** → `risk_score`.
4. Assert `raw_score == sum(active factor weights)`.
5. Classify `risk_score` against **scaled** thresholds from Step 4.0.
6. Emit specific actions (F7 never emits a nonexistent slash command).
7. Record `f2_evidence` when F2 fires; `post_freeze` when F4 fires with `days_to_code_freeze < 0`.
8. **Per-feature provenance** — a check present but marked `unfetched`/`unavailable` (via `status` or a `provenance` field) makes its factor **uncertain for that feature**, never a hit, even when sibling features keep the factor reachable run-wide. Applies to F1, F3, F5, F6, F9–F15, the F2 gap conditions, and F4's `R11.pr_count`. Fetched negative results stay eligible to score.
9. **Absent Jira inputs are uncertain too** — F2 with no (or blank) `description`, and F8 with neither `issuelinks_count` nor a link list, go in `factors_uncertain[]`: unknown evidence, not a confirmed negative. A fetched description with no customer match, and an explicit `issuelinks_count: 0` or empty list, are known negatives — simply false, not uncertain. When F8 fires, its action names up to 10 linked issue keys (then `(+N more)`); a count-only input reports the count.

**LLM explains factors but never decides scores or F2 matches.**

**Global MCP/REST call budget** (live fetches only): default **1500** calls per invocation. Prefer `--team` or single-feature until a run fits the budget. Record `mcp_calls_used` / `mcp_call_budget` only in the JSON sidecar.

### Step 7: Sort by risk score (descending)

1. Sort by: `risk_score` desc → priority (Critical/Blocker first) → `days_to_code_freeze` asc (nulls last) → **numeric** issue id ascending (parse digits from `OCPSTRAT-NNNN`; never lexicographic string sort on the full key).
2. Compute summary counts from classifications. Features with **zero usable readiness checks** are classified `insufficient_data` — excluded from the four band counts, reported in `summary.insufficient_data` and the Data coverage section; never counted as Low Risk.
3. **Saturation / calibration** (required when ≥10 features scored):
   - If every feature is Critical/High with no Medium/Low → saturation warning (triage queue, not org-wide emergency proof).
   - If a factor is uncertain for **100%** of features → calibration flag naming the **English factor name**.
   Place these under `## Calibration` above the Risk Summary.

### Step 8: Produce output

Generate outputs with **scoped, collision-safe filenames** (include seconds; never clobber a prior run in the same minute):

- Markdown: `.work/assess-feature-risk/risk-report-<scope>-<release|team|key>-<YYYYMMDD-HHMMSS>.md`
- JSON: `.work/assess-feature-risk/risk-report-<scope>-<release|team|key>-<YYYYMMDD-HHMMSS>.json`
- Prefer writing under `.work/assess-feature-risk/runs/<RUN_ID>/`. Also copy/symlink JSON+MD to `risk-report-<scope>-<id>-latest.{json,md}`.

`<scope>` is `release`, `team`, or `feature`.

#### Report hygiene (required — all scopes)

The chat markdown is for QE leads and release managers. It must contain **risk results only**.

**Never include in the markdown report**:
- MCP / Claude / agent setup, namespace discovery, OAuth, or "needs auth" status
- Transport choice (MCP vs REST), hostnames, cloudId, credentials
- Raw custom-field IDs or field-ID remapping stories
- Call counts / budgets, tool names, or pagination internals
- Multi-bullet "acquisition caveats" about the session
- Bare factor codes as the **only** label in the markdown report — Top-5 prose, the ranked table's Top Factors column, and the unreachable list use **English factor names** (e.g. `Critical + no plan`). Codes may appear only paired with a name (e.g. `No QA contact (F6)`) in Calibration / Data coverage lines. `F1`…`F15` ids belong in the JSON sidecar.

Those details belong only in the **JSON sidecar**.

**Plain-language factors (required in markdown prose):**

| Code | English name (use this in Top-5 / actions) |
|---|---|
| F1 | Critical + no plan |
| F2 | Customer-linked + gaps |
| F3 | Unfilled template |
| F4 | No PRs near/past code freeze |
| F5 | Zero tests / invalid automation |
| F6 | No QA contact |
| F7 | High plan drift *(planned — never scored)* |
| F8 | High interop surface |
| F9 | Blocked work items |
| F10 | No quality work items |
| F11 | DoR not met |
| F12 | Tests not in CI |
| F13 | No PR evidence |
| F14 | No documentation |
| F15 | At RP but not eligible |

**Data coverage** — omit the section entirely when every scored factor had complete upstream data. Include it **only** when missing/unfetched data changes how a score should be read (e.g. QA contact unfetched → F6 excluded).

#### Markdown report shape

```markdown
# Feature Risk Report — openshift-X.Y
Generated: <date>
Coverage: Scored N of M features. Factors evaluable: X/15 (unreachable: <English factor names>).
reachable_max: R/80. Thresholds (scaled): critical≥… high≥… medium≥…

## Calibration
⚠️ … (omit section if none)

## Data coverage
| Item | Value |
|---|---|
| … | … |   ← omit section if nothing incomplete

## Risk Summary
| Classification | Count |
|---|---|
| 🔴 Critical Risk | N |
| 🟠 High Risk | N |
| 🟡 Medium Risk | N |
| 🟢 Low Risk | N |

## Top 5 — Immediate Attention Required
1. **OCPSTRAT-…** — … · Priority · score **N** (critical)
   Factors: Critical + no plan, Unfilled template, …
   → Run /openshift-developer:generate-test-plan OCPSTRAT-…

## Full Ranked Table
| Rank | Feature | Team | Raw | Score | Class | Priority | Top Factors |
|---|---|---|---|---|---|---|---|
```

Team-scoped title: `# Feature Risk Report — openshift-X.Y / Node`  
Single-feature: `# Feature Risk — OCPSTRAT-XXXX` with full factor breakdown (English names).

#### JSON sidecar

Include `coverage`, per-feature `raw_score` / `risk_score` / `active_factors` (with `name`) / `actions` / optional `f2_evidence` / `factors_uncertain`. Structure documented in the reference. Sidecar may record transport/diagnostics; **do not mirror that prose into the markdown report**.

### Step 9: Present to user

1. Show the markdown report (or the refusal message from Step 4.0 / 4.3) — **lead with Calibration** (if any), then Risk Summary, then Top 5 / table. Include **Data coverage** only when incomplete upstream data affects interpretation.
2. Tell the user to read `factors_unreachable` / coverage **before** trusting any score.
3. Offer single-feature re-runs for decisions; release mode is for triage only. Prefer `--team` until a full release fits the call budget.
4. Offer `/openshift-developer:generate-test-plan` for critical/high features missing plans (F1) — only when Test plan is confirmed missing, not when upstream R1 was unknown.
5. Remind: advisory only; treat classification **bands**, not integer gaps.

## Arguments
- `$1` — Release version (`openshift-5.1` / `5.1`) **or** a single OCPSTRAT key (required)
- `--team <component>` — Filter to features with this Jira component (case-insensitive)

## Examples

1. Release-wide: `/openshift-developer:assess-feature-risk openshift-5.1`
2. Team-scoped: `/openshift-developer:assess-feature-risk openshift-5.1 --team node`
3. Single feature: `/openshift-developer:assess-feature-risk OCPSTRAT-3266`

## Guidelines
- Fetch live Jira via MCP **or** authenticated REST when needed — never scrape or guess. Do not put the transport choice in the markdown report
- Never score from a team-scoped or stale/incomplete readiness sidecar for a release report
- Never re-implement R1–R13; refuse if readiness results are insufficient
- Scoring is deterministic: same inputs → same `raw_score`, `risk_score`, `active_factors` — use `scripts/score_risk.py`
- Missing data is reported in `factors_unreachable[]` / `factors_uncertain[]`, not scored as safety
- Do not invent factors outside F1–F15; weights live in `references/risk-scoring-model.md` **and** in `scripts/score_risk.py` (`FACTORS`, `GROUP_CAPS`; `MAX_WEIGHT` is derived from `FACTORS`) — update both together so the reference and the deterministic helper stay consistent
- Keep the markdown report audience-facing: no Claude setup, MCP health, OAuth, or call-budget prose
- In Top-5 prose and the ranked table's Top Factors column, say **Critical + no plan**, **No QA contact**, etc. — never bare `F1` codes

---
name: assess-feature-risk
description: Score project risk for OCPSTRAT features targeting a release (or a team / single feature) using readiness check results and risk factors F1–F15. Produces a ranked markdown risk report and risk-report.json sidecar. Use when QE leads need triage order or release managers need go/no-go data.
allowed-tools: Read, Write, Bash(python3 *), Skill, mcp__atlassian__*, mcp__plugin_jira_atlassian__*, mcp__user_jira__*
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

**Depends on** `openshift-developer:assess-feature-readiness`. This skill has **no independent quality data** of its own, so every defect it can still produce lives at that boundary. The contract is validated on load, not assumed — see Step 4.0.

**Accuracy rule**: Never treat unfetched, inapplicable, or unparseable upstream readiness data as a confirmed risk hit. Prefer excluding the factor (`factors_uncertain[]` / `factors_not_applicable[]`) over scoring a false gap. Equally, never render a feature **Low Risk** when the evidence to clear it was unavailable — `low` means "we looked and found nothing".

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

The helper enforces this gate — run it rather than reasoning through the checks by hand, and relay its refusal verbatim if it refuses:

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/score_risk.py" validate --readiness <readiness-report.json>
```

The gate the helper applies, in order:

1. **Scope / release match** — a `scope: "team"` readiness sidecar may be used **only** for an explicitly team-scoped risk run (`--team`), and the report title must then read `<release> / <team>`. A release-labeled report is never written from a team-scoped sidecar.
2. **Freshness** — reject a sidecar older than `sidecar_max_age_days` (default **7**).
3. **Coverage** — require complete R1–R13 on ≥ **95%** of features.
4. **Contract** — every check status must be in the agreed vocabulary (see the reference). An unrecognised status degrades that check to uncertain and is reported under Calibration; `--strict-contract` refuses instead. A status drift upstream must never show up as a factor that quietly stops firing.
5. **Factor reachability** — build `factors_unreachable[]`, `reachable_max`, and `capped_reachable_max`. **F7 is always unreachable** until `analyze-plan-drift` exists.
6. **Rescale or refuse** — refuse when `reachable_max` falls below the scope's floor (**40** release/team, **25** single feature; a one-feature run has only its own checks to draw reachability from and would otherwise refuse far more often than a release run). Otherwise scale the bands to `capped_reachable_max`.
7. **Coverage line (always, when scoring)** — above the summary table, stating features scored, factors evaluable, and both maxima.
8. **Provenance** — feature-level `remote_links_status`, `fields_missing[]` and `qa_contact_field_fetched` degrade the checks derived from them. A degraded or unfetched check goes in `factors_uncertain[]` and is **excluded from the score**, never counted as a hit.

#### 4.1 Release-wide / team-scoped mode — obtain data

1. Prefer `.work/assess-feature-readiness/readiness-report-*.json` (latest matching scope) **only if** Step 4.0 passes.
2. For `--team`, filter features **case-insensitively** on `components` after load (even when the readiness sidecar was release-wide).
3. Otherwise run `/openshift-developer:assess-feature-readiness openshift-X.Y` (add `--team` when team-scoped) and consume its check results.
4. **Hermetic / fixture mode**: if features already include a complete `checks` object (R1–R13), use those values as-is. **Do not** re-derive checks from description/links. If checks are incomplete → apply the Step 4.0 refuse path.

#### 4.2 Single-feature mode

1. Fetch the one OCPSTRAT Feature via MCP/REST (or hermetic fixture) with fields: `summary`, `description`, `priority`, `status`, `subtasks`, `issuelinks`, `labels`, `components`, QA contact. **Do not** request `remotelinks` as an issue field.
2. **Fetch remote links separately** (same pattern as readiness) → store `remote_links[]` and `remote_links_status`.
3. Run `/openshift-developer:assess-feature-readiness OCPSTRAT-XXXX` (or consume fixture `checks`). Never inline-evaluate R1–R13.
4. Apply Step 4.0 on the single-feature check set (the 25-point floor applies; F7 unreachable).

#### 4.3 Empty-result stop

If zero features are available after Steps 4.1/4.2: **STOP**. Report the resolved release/key, `--team` value (if any), sidecar path consulted (if any), and whether readiness was invoked. When `--team` matched nothing, list distinct component values seen in the unfiltered set (if available). **Never** emit an all-zero "no risk" report for an empty set.

Store results as `features[]` with: `key`, `name`/`summary`, `priority`, `status`, `components`, `checks` (R1–R13), `description` (for F2), `issuelinks_count`, and the provenance fields from 4.0.8.

### Step 5: Collect risk signals per feature

| Signal | Source |
|---|---|
| `priority`, `status`, `components` | Jira / fixture / readiness |
| R1–R13 check results + provenance | Step 4 |
| Customer evidence | Mechanical F2 parse of **Customer Considerations** only ([reference](references/risk-scoring-model.md)) |
| `issuelinks_count` | Count of issue links |
| `drift_score` | **Ignored for scoring** until analyze-plan-drift exists (F7 planned) |
| `pr_count` | From R11 |
| `days_to_code_freeze` | Supplied per run (`--code-freeze` / `--days-to-freeze` / sidecar / `--calendar`) — never guessed; absent is fine |
| `blocked_count` | From R5 — only when the traversal was complete |
| `estimated_tests`, `automation_pct_valid` | From R3 — **consume the boolean**, do not re-parse pct text |

**Never compute the freeze date yourself, and never invent one.** `days_to_code_freeze` feeds exactly one factor (F4), but it is the single input that flips it and chooses the post-freeze escalation wording.

**No release calendar is shipped, by design** — there is no API for OpenShift code-freeze dates, and a hand-maintained table in-repo would go stale and then fire a 7-point factor off a wrong date. The sibling `assess-feature-readiness` skill takes its milestones from the caller for the same reason.

Resolve the date from the first source that has one, most explicit first:

```sh
--code-freeze 2027-02-01      # you know the date (preferred for real runs)
--days-to-freeze 22           # integer form, for fixtures and what-if runs
                              # or the readiness sidecar's days_to_code_freeze
--calendar <path>             # a team calendar kept outside this repo
```

**If no source has a date, that is fine and not an error.** F4 becomes unreachable, the achievable maximum shrinks, the bands rescale automatically, and the report states that F4 was excluded. Say so to the user and offer `--code-freeze`; do **not** estimate a date from a release cadence, and do not ask them to create a calendar file. If a supplied calendar entry is unverified, its `UNVERIFIED` warning must stay in the report's Calibration section.

### Step 6: Apply risk scoring model (F1–F15)

Evaluate factors using [references/risk-scoring-model.md](references/risk-scoring-model.md) via the committed helper (do not reinvent F2, group caps, or band scaling):

```sh
python3 "${CLAUDE_SKILL_DIR}/scripts/score_risk.py" selftest
python3 "${CLAUDE_SKILL_DIR}/scripts/score_risk.py" score \
  --readiness <readiness-report.json> \
  --out-dir ".work/assess-feature-risk/runs/<RUN_ID>" \
  [--days-to-freeze <N>] [--team <component>] [--known-accounts <list|path>]
```

For hermetic fixtures: pass `--fixture <input.yaml>` instead of `--readiness`.

Manual fallback (only if the helper cannot run): follow the reference algorithm exactly.

1. Skip unreachable, uncertain, not-applicable, and F7 (planned) factors.
2. Sum weights → `raw_score`; append `active_factors[]` with **English names**.
3. Apply **group caps** → `risk_score`.
4. Verify `raw_score` equals the sum of each active factor's **configured** weight (and its F3 variant). Comparing the total to the expression that produced it proves nothing.
5. Classify `risk_score` against bands scaled to **`capped_reachable_max`** — the capped score's own scale, not the uncapped weight sum.
6. Emit specific actions (F7 never emits a nonexistent slash command).
7. Record `f2_evidence` when F2 fires; `post_freeze` when F4 fires with `days_to_code_freeze < 0`.
8. **Per-feature provenance** — a check that is unfetched, degraded by feature-level provenance, or carrying an unrecognised status is **uncertain for that feature**, never a hit, even when sibling features keep the factor reachable run-wide. A check marked `not_applicable` is excluded too, and is **not** a pass. Fetched negative results stay eligible to score.
9. **Absent Jira inputs are uncertain too** — F2 with no (or unreturned) `description`, and F8 with neither `issuelinks_count` nor a link list, go in `factors_uncertain[]`. A fetched description with no customer match, and an explicit `issuelinks_count: 0`, are known negatives — simply false, not uncertain.

**LLM explains factors but never decides scores or F2 matches.**

**Global MCP/REST call budget** (live fetches only): default **1500** calls per invocation. Prefer `--team` or single-feature until a run fits the budget. Record `mcp_calls_used` / `mcp_call_budget` only in the JSON sidecar.

### Step 7: Sort by risk score (descending)

1. Sort by: `risk_score` desc → priority (Critical/Blocker first) → **numeric** issue id ascending (parse digits from `OCPSTRAT-NNNN`; never lexicographic string sort on the full key). `days_to_code_freeze` is **not** a tiebreaker — it is one run-global scalar, identical for every feature.
2. Compute summary counts from classifications. Features classified `insufficient_data` are excluded from the four band counts, reported in `summary.insufficient_data` and the Data coverage section, and **never counted as Low Risk**. Three conditions produce it: no usable checks, every check N/A for the issue kind, or unevaluable factors worth at least the medium cutoff on a feature that would otherwise band `low`.
3. **Saturation / calibration** (required when ≥10 features are **banded**):
   - If every banded feature is Critical/High with no Medium/Low → saturation warning (triage queue, not org-wide emergency proof).
   - If a factor is uncertain for **100%** of banded features → calibration flag naming the **English factor name**.
   - If readiness called a feature `ready` but risk bands it critical/high → disagreement flag; one of the two models is miscalibrated.
   Use the **banded** count as the denominator throughout, not the total — otherwise one unassessed feature switches these warnings off in exactly the messy-data run that needs them.
   Place these under `## Calibration` above the Risk Summary.

### Step 8: Produce output

Generate outputs with **scoped, collision-safe filenames** (include seconds; never clobber a prior run in the same minute):

- Markdown: `risk-report-<scope>-<release|team|key>-<YYYYMMDD-HHMMSS>.md`
- JSON: `risk-report-<scope>-<release|team|key>-<YYYYMMDD-HHMMSS>.json`
- Write these under `.work/assess-feature-risk/runs/<RUN_ID>/`. The `-latest.{json,md}` pointers go **one level above `runs/`** — beside the dated report they would just duplicate the only file in that directory.

`<scope>` is `release`, `team`, or `feature`.

#### Report hygiene (required — all scopes)

The chat markdown is for QE leads and release managers. It must contain **risk results only**.

**Never include in the markdown report**:
- MCP / Claude / agent setup, namespace discovery, OAuth, or "needs auth" status
- Transport choice (MCP vs REST), hostnames, cloudId, credentials
- Raw custom-field IDs or field-ID remapping stories
- Call counts / budgets, tool names, or pagination internals
- Multi-bullet "acquisition caveats" about the session
- Bare factor codes as the **only** label — Top-5 prose, the ranked table's Top Factors column, and the unreachable list use **English factor names** (e.g. `Critical + no plan`). Codes may appear only paired with a name (e.g. `No QA contact (F6)`) in Calibration / Data coverage lines. `F1`…`F15` ids belong in the JSON sidecar.
- A Data coverage row per feature per factor. Features already reported as insufficient data are accounted for by their own row; repeating them turns the table into noise and buries the partial gaps that actually change how a score reads.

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

**Data coverage** — omit the section entirely when every scored factor had complete upstream data. Include it **only** when missing, degraded or inapplicable data changes how a score should be read.

**Top 5** — the "Immediate Attention Required" header appears **only** when at least one feature is Critical or High. A clean release is rendered under `## Top Risks` with a note that nothing reached those bands; manufacturing urgency from a healthy release destroys the signal.

#### Markdown report shape

```markdown
# Feature Risk Report — openshift-X.Y
Generated: <date>
Coverage: Scored N of M features. Factors evaluable: X/15 (unreachable: <English factor names>).
Maximum achievable score: C/52 after group caps (R/80 before caps). Thresholds (scaled, minimum score per band): critical≥… high≥… medium≥…

## Calibration
… (omit section if none)

## Data coverage
| Item | Value |
|---|---|
| … | … |   ← omit section if nothing incomplete

## Risk Summary
| Classification | Count |
|---|---|
| Critical Risk | N |
| High Risk | N |
| Medium Risk | N |
| Low Risk | N |
| Insufficient Data | N |   ← omit row when zero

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

Include `coverage`, `contract_problems`, `warnings`, `verdict_conflicts`, and per-feature `raw_score` / `risk_score` / `active_factors` (with `name`) / `actions` / `factors_uncertain` / `factors_not_applicable` / `usable_checks` / `insufficient_reason` / `unexplained_weight` / `provenance_degraded`. Structure documented in the reference. Sidecar may record transport/diagnostics; **do not mirror that prose into the markdown report**.

### Step 9: Present to user

1. Show the markdown report (or the refusal message from Step 4.0 / 4.3) — **lead with Calibration** (if any), then Risk Summary, then Top 5 / table. Include **Data coverage** only when incomplete upstream data affects interpretation.
2. Tell the user to read `factors_unreachable` / coverage **before** trusting any score.
3. Offer single-feature re-runs for decisions; release mode is for triage only. Prefer `--team` until a full release fits the call budget.
4. Offer `/openshift-developer:generate-test-plan` for critical/high features missing plans (F1) — only when the test plan is confirmed missing, not when upstream R1 was unknown.
5. Remind: advisory only; treat classification **bands**, not integer gaps. Band stability holds across runs of the same sidecar; reproducibility across two readiness runs does not, because several R-checks are LLM-produced upstream.

## Arguments
- `$1` — Release version (`openshift-5.1` / `5.1`) **or** a single OCPSTRAT key (required)
- `--team <component>` — Filter to features with this Jira component (case-insensitive)

## Examples

1. Release-wide: `/openshift-developer:assess-feature-risk openshift-5.1`
2. Team-scoped: `/openshift-developer:assess-feature-risk openshift-5.1 --team node`
3. Single feature: `/openshift-developer:assess-feature-risk OCPSTRAT-3266`

## Guidelines
- Fetch live Jira via MCP **or** authenticated REST when needed — never scrape or guess. Do not put the transport choice in the markdown report
- Never score from a team-scoped, stale, or incomplete readiness sidecar for a release report
- Never re-implement R1–R13; refuse if readiness results are insufficient
- Validate the readiness contract; never let an unrecognised upstream status become a factor that quietly stops firing
- `not_applicable` is not a pass, and an unavailable check is not a clean one — neither may produce a Low Risk verdict
- Scoring is deterministic given a sidecar: same inputs → same `raw_score`, `risk_score`, `active_factors` — use `scripts/score_risk.py`
- Missing data is reported in `factors_unreachable[]` / `factors_uncertain[]` / `factors_not_applicable[]`, not scored as safety
- Do not invent factors outside F1–F15; weights live in `references/risk-scoring-model.md` **and** in `scripts/score_risk.py` (`FACTORS`, `GROUP_CAPS`) — update both together
- Keep the markdown report audience-facing: no Claude setup, MCP health, OAuth, or call-budget prose
- In Top-5 prose and the ranked table's Top Factors column, say **Critical + no plan**, **No QA contact**, etc. — never bare `F1` codes

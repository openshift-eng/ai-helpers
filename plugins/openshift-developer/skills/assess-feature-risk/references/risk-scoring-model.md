# Risk Scoring Model — F1 through F15

This reference defines the complete specification for each risk factor used by the `assess-feature-risk` skill. Weights are configurable — teams may adjust values in this file for their domain, updating the matching constants in `scripts/score_risk.py` (`FACTORS` and `GROUP_CAPS`) in the same change; the helper does not read this file. `FACTORS` is the only place a weight is written: scoring reads it through `factor_weight()`, and `MAX_WEIGHT` (the reachability budget) is derived from it, so a tuned weight can never drift from the points a factor actually contributes. Scoring must remain deterministic: given the same inputs, the same score is produced.

**Scope**: project risk (was planning done?), not product risk (are there code bugs?).

**Advisory only**: scores recommend triage order; they never gate CI or Jira transitions.

---

## Configuration

| Config key | Default | Description |
|---|---|---|
| `qa_contact_field` | `customfield_12319243` | Jira QA Contact field (shared with readiness) |
| `code_freeze_dates` | see Release calendar | Map of `openshift-X.Y` → ISO date of code freeze |
| `days_to_code_freeze_override` | unset | If set (e.g. hermetic fixture), use this integer instead of calendar math |
| `sidecar_max_age_days` | `7` | Reject cached readiness sidecars older than this |
| `min_reachable_max` | `40` | Refuse to rank if sum of reachable factor weights is below this |
| `r13_coverage_pct` | `95` | Require R1–R13 present on at least this % of features for a release sidecar |
| `known_accounts` | see below | Allowlist for F2 customer detection |
| `mcp_call_budget` | `1500` | Live fetch budget; prefer `--team` / single-feature until a run fits |

### Deterministic helper

Use `scripts/score_risk.py` for F2 matching, group caps, reachability, classification, and markdown rendering. Do not reimplement weak substring F2 or uncapped sums inline.

### Report hygiene (markdown)

Audience-facing markdown uses **English factor names** (table below). JSON may keep `F1`…`F15` ids. Omit MCP/REST/setup/call-budget prose from markdown — JSON sidecar only. Include a **Data coverage** section only when unfetched/unreachable factors change how scores should be read.

| Code | English name |
|---|---|
| F1 | Critical + no plan |
| F2 | Customer-linked + gaps |
| F3 | Unfilled template |
| F4 | No PRs near/past code freeze |
| F5 | Zero tests / invalid automation |
| F6 | No QA contact |
| F7 | High plan drift (planned) |
| F8 | High interop surface |
| F9 | Blocked work items |
| F10 | No quality work items |
| F11 | DoR not met |
| F12 | Tests not in CI |
| F13 | No PR evidence |
| F14 | No documentation |
| F15 | At RP but not eligible |

### known_accounts allowlist (F2)

Maintain this list for your org. Matching is case-insensitive whole-token / multi-word phrase match inside **Customer Considerations** only.

```text
Acme Corp
Globex
Globex Financial
Initech
```

### Release calendar

Update freeze dates as release schedules firm up. `days_to_code_freeze` = freeze date − today (UTC calendar days).

| Release | Code freeze (UTC) |
|---|---|
| `openshift-5.1` | `2026-12-15` |
| `openshift-4.21` | `2026-09-08` |

**Staleness**: if the target release is **absent** from this table and no `days_to_code_freeze_override` is set, emit a warning naming this file and do **not** silently disable F4 without reporting it in `factors_unreachable[]`.

**Post-freeze**: if `days_to_code_freeze < 0`, F4 may still fire (see F4), with `post_freeze: true` and a deferral/exception action.

---

## Input sufficiency (before any scoring)

See skill Step 4.0. Summary:

1. Scope match: release-wide runs require `scope == "release"` sidecars (team sidecars only for team-scoped risk runs with `--team`; match component names **case-insensitively**).
2. Empty feature set after JQL / `--team` filter → **STOP** (never emit an all-zero "no risk" report).
3. Factor reachability → `factors_unreachable[]`, `reachable_max`.
4. If `reachable_max < min_reachable_max` (40): **STOP** — do not emit a ranked risk report.
5. Otherwise scale thresholds to `reachable_max`.
6. Always report coverage. Never call thin-input scores "low risk".
7. Upstream `unfetched` / `unavailable` / missing provenance → factor goes to `factors_uncertain[]`, excluded from the score (neither hit nor "pass").
8. When ≥10 features are scored and a factor is uncertain for 100% of them, emit a calibration flag (English factor name). When every feature is Critical/High, emit a saturation warning.

---

## Customer-name detection (F2) — mechanical only

Parse the **Customer Considerations** section only. Record `f2_evidence` with the matched string when true.

`has_customer_names(description)` is **true** iff **any** of these match, **in order**:

1. Regex `\bCUST-\d+\b` (account code), OR
2. Regex `(?i)\b(requested by|customer request from|for customer|account:)\b` followed by ≥1 capitalized token within 60 characters, OR
3. A token/phrase matching `known_accounts[]` (case-insensitive).

If none match, F2 is **false**. Do **not** infer a customer from prose, product names ("Red Hat OpenShift…", "Single Node OpenShift"), or generic guidance ("Migration guide required for customers using…").

---

## Risk factors F1–F15

| # | Factor | Weight | Trigger condition | Data source | Recommended action |
|---|---|---|---|---|---|
| F1 | Critical + no plan | +10 | `priority ∈ {Critical, Blocker}` AND R1 = `missing` | Jira priority + R1 | `Run /openshift-developer:generate-test-plan OCPSTRAT-XXXX` |
| F2 | Customer-linked + gaps | +8 | `has_customer_names` (mechanical) AND (R1=`missing` OR R2 ≠ `filled` OR R3 = `empty` OR `automation_pct_valid == false`); absent/blank description ⇒ uncertain | Description + R1/R2/R3 | `Review customer impact; prioritize template completion` |
| F3 | Unfilled template | +5 full / +3 partial | R2 = `unfilled` (+5) or R2 = `partial` (+3) | R2 | `Fill Requirements, Deployment, Use Cases sections in Jira` |
| F4 | No PRs near/past code freeze | +7 | R11 `pr_count` == 0 AND `days_to_code_freeze` is not null AND `days_to_code_freeze < 30` | R11 + calendar | Pre-freeze: `Escalate: feature promised but no implementation delivered`. Post-freeze (`days < 0`): `Past code freeze with no implementation — escalate for exception or deferral` |
| F5 | Zero tests / invalid automation | +8 | `estimated_tests == 0` OR `R3.automation_pct_valid == false` | R3 (`automation_pct_valid` boolean — **do not re-implement**) | `Update Quality Status table with current test counts` |
| F6 | No QA contact | +4 | R6 = `empty` AND R6 was actually fetched (not `unfetched`) | R6 + provenance | `Assign a QA contact to this feature` |
| F7 | High plan drift | +5 / +3 | **PLANNED — not implemented.** Requires `analyze-plan-drift` (absent). Always unreachable until that skill exists. | n/a | Manual: compare current test plan to linked PRs/acceptance criteria; document drift. **Do not** emit `/openshift-developer:analyze-plan-drift`. |
| F8 | High interop surface | +3 | `issuelinks_count` > 10; neither `issuelinks_count` nor a link list present ⇒ uncertain | Issue links | `Review interop surfaces: KEY-1, …` (up to 10 keys, then `(+N more)`); count-only input: `Review interop surfaces: N linked issues` |
| F9 | Blocked work items | +4 | R5: `blocked` / `blocked_count` > 0 | R5 | `Review blocked items: [list keys]; unblock or rescope` |
| F10 | No quality work items | +4 | R8 = `none` | R8 | `Create QE stories/tasks for test writing and CI integration` |
| F11 | DoR not met | +5 | R9 = `not_met` | R9 | `Complete DoR: [list missing criteria]` |
| F12 | Tests not in CI | +6 | R10 = `not_visible` | R10 | `Add test suite to CI job configuration` |
| F13 | No PR evidence | +3 | R11 = `no_prs` | R11 | `Link PRs to feature; ensure CI passes` |
| F14 | No documentation | +3 | R12 = `missing` | R12 | `Create documentation; link OSDOCS issue` |
| F15 | At RP but not eligible | +5 | status == `Release Pending` AND R13 = `not_eligible` | Status + R13 | `Feature at RP but missing: [list R13 failures]. Move back or complete work` |

Uncapped theoretical maximum (all weights, F7 included): **80**.  
With F7 excluded (current): **75**.  
After group caps (below): theoretical capped ceiling **Σ caps = 52** (G5 contributes at most 8; without F7, G5 practical max is F8=+3).

---

## Factor groups (applied after individual factors, before classification)

Correlated factors must not triple-count one underlying gap.

| Group | Members | Cap |
|---|---|---|
| G1 Planning artifacts | F1, F2, F3, F11 | 14 |
| G2 Test evidence | F5, F10, F12 | 12 |
| G3 Delivery evidence | F4, F13 | 8 |
| G4 Process state | F6, F9, F14, F15 | 10 |
| G5 Surface | F7, F8 | 8 |

```
raw_score = Σ weight(active_factors)
FOR EACH group:
  group_sum = Σ weight of active factors in that group
  capped_group = min(group_sum, group_cap)
risk_score = Σ capped_group
ASSERT raw_score == Σ weight(active_factors)
```

Record both `raw_score` and `risk_score` (capped) on every feature. Classification uses **`risk_score`** against **scaled** thresholds.

---

## Scoring algorithm

```
# --- Reachability (once per run) ---
# F7 is always unreachable until analyze-plan-drift exists.
# A factor is unreachable if its required input is absent, null without override,
# or marked unfetched/unavailable in readiness provenance.
# reachable_max = sum of maximum weights of reachable factors
# IF reachable_max < 40: STOP (insufficient input)

critical_threshold = 0.225 * reachable_max
high_threshold     = 0.15  * reachable_max
medium_threshold   = 0.075 * reachable_max

FOR EACH feature:
  raw_score = 0
  active_factors = []
  factors_uncertain = []   # upstream unfetched — excluded from score

  # Skip any factor whose input is unfetched/unavailable → factors_uncertain
  # Skip F7 always (planned)

  # F1
  IF priority ∈ {Critical, Blocker} AND R1.status == "missing":
      raw_score += 10; active_factors.append(F1)

  # F2 (mechanical has_customer_names only)
  IF description is absent or blank:
      factors_uncertain.append(F2)        # unknown customer evidence, not "no customer"
  ELIF has_customer_names(description) AND (
         R1.status == "missing"
      OR R2.status != "filled"
      OR R3.status == "empty"
      OR R3.automation_pct_valid == false):
      raw_score += 8; active_factors.append(F2)
      # record f2_evidence

  # F3
  IF R2.status == "unfilled":
      raw_score += 5; active_factors.append(F3)
  ELIF R2.status == "partial":
      raw_score += 3; active_factors.append(F3)

  # F4
  IF pr_count == 0 AND days_to_code_freeze is not null AND days_to_code_freeze < 30:
      raw_score += 7; active_factors.append(F4)
      post_freeze = (days_to_code_freeze < 0)

  # F5 — consume readiness boolean; never re-parse automation_pct text here
  IF estimated_tests == 0 OR R3.automation_pct_valid == false:
      raw_score += 8; active_factors.append(F5)

  # F6 — only if R6 was fetched
  IF R6.status == "empty" AND R6 not unfetched:
      raw_score += 4; active_factors.append(F6)

  # F7 — never fires until skill exists

  # F8
  IF no issuelinks_count AND no link list:
      factors_uncertain.append(F8)        # unknown interop surface, not a zero one
  ELIF issuelinks_count > 10:
      raw_score += 3; active_factors.append(F8)   # action names up to 10 linked keys

  # F9
  IF blocked_count > 0:
      raw_score += 4; active_factors.append(F9)

  # F10
  IF R8.status == "none":
      raw_score += 4; active_factors.append(F10)

  # F11
  IF R9.status == "not_met":
      raw_score += 5; active_factors.append(F11)

  # F12
  IF R10.status == "not_visible":
      raw_score += 6; active_factors.append(F12)

  # F13
  IF R11.status == "no_prs":
      raw_score += 3; active_factors.append(F13)

  # F14
  IF R12.status == "missing":
      raw_score += 3; active_factors.append(F14)

  # F15
  IF status == "Release Pending" AND R13.status == "not_eligible":
      raw_score += 5; active_factors.append(F15)

  # Group cap
  risk_score = apply_group_caps(active_factors)

  # Classify against scaled thresholds
  IF risk_score >= critical_threshold: classification = "critical"
  ELIF risk_score >= high_threshold:   classification = "high"
  ELIF risk_score >= medium_threshold: classification = "medium"
  ELSE:                                classification = "low"
```

### Status / provenance mapping

| Check | Values that matter for risk |
|---|---|
| R1 | `missing` triggers F1/F2 |
| R2 | `unfilled` / `partial` / `filled` |
| R3 | `empty` / `automation_pct_valid` for F2/F5; read `estimated_tests` |
| R5 | `blocked` / `blocked_count` |
| R6 | `empty` triggers F6 **only if fetched** |
| R8 | `none` triggers F10 |
| R9 | `not_met` triggers F11 |
| R10 | `not_visible` triggers F12 (`unknown` does **not**; may make F12 unreachable) |
| R11 | `no_prs` triggers F13; `pr_count` for F4 |
| R12 | `missing` triggers F14 |
| R13 | `not_eligible` + Release Pending → F15 |

If a required check object is **absent** from the feature, that factor is **unreachable** (not a hit). If marked `unfetched`/`unavailable`, put it in `factors_uncertain[]` and exclude from the score.

**Per-feature provenance (not just run-level):** run-level reachability is not enough — sibling features can keep a factor reachable while one feature's input was never fetched. A check object that is present but marked `unfetched`/`unavailable` (via `status` or a `provenance` field) makes its factor **uncertain for that feature** and must not add points. The guard applies to every check-consuming trigger — F1, F3, F5, F6, F9–F15, the F2 gap conditions, and F4's `R11.pr_count`. Fetched negative results (e.g. a genuinely fetched R1 = `missing`) remain eligible to score.

**Reachability mirrors the trigger's shape.** A factor whose trigger is a disjunction is reachable when **any one** of its inputs is usable — F2 requires a usable R1 **or** R2 **or** R3, not all three, because a single fetched check (e.g. R1 = `missing`) already confirms the gap. Demanding every input would drop F2 run-wide and silently zero a customer-linked feature whose own gap is confirmed, just because a sibling's check was unavailable. A score must never depend on another feature's provenance. Where the gap is not confirmed and some input is unknown, the factor stays in `factors_uncertain[]`.

**Absent inputs are uncertain too, not confirmed negatives.** Two triggers read the Jira payload rather than an R-check, so they need the same guard spelled out:

| Factor | Input | Missing input | Why |
|--------|-------|---------------|-----|
| F2 | `description` | absent or blank ⇒ `factors_uncertain[]` | No description was fetched, so customer evidence is unknown — "no description" is not "no customer". Readiness reports the same case as unknown. A description that **was** fetched but carries no customer match is a known negative: F2 is simply false, not uncertain. |
| F8 | `issuelinks_count` / `issue_links` | neither key present ⇒ `factors_uncertain[]` | A feature carrying no issue-link data at all has an unknown interop surface, not a zero one. An explicit `issuelinks_count: 0` or an empty list is a known negative. |

---

## Classification thresholds (base ratios)

Ratios are fixed; absolute cutoffs scale with `reachable_max`. Cutoffs are reported as the **minimum integer score** meeting each ratio (ceiling), so a displayed `high≥11` means a score of 10 is still medium:

| Band | Ratio of `reachable_max` | Example at reachable_max=75 | Example at full capped ceiling thinking (52) |
|---|---|---|---|
| 🔴 Critical | ≥ 0.225 | ≥ 17 | ≥ 12 |
| 🟠 High | ≥ 0.15 | ≥ 12 | ≥ 8 |
| 🟡 Medium | ≥ 0.075 | ≥ 6 | ≥ 4 |
| 🟢 Low | below medium | — | — |

Always print raw and scaled thresholds in the report header. Treat bands as the decision unit — integer gaps within a band are not meaningful triage differences.

A feature with **zero usable readiness checks** (all absent or unfetched) is classified `insufficient_data` — reported in `summary.insufficient_data` and the Data coverage section, and excluded from the four band counts. `low` is reserved for features with usable data and no active factors; a thin-input score is never reported as low risk.

---

## Recommended actions

For each active factor, emit the corresponding action. Substitute concrete keys/lists:

- F1: include the feature key in the slash command.
- F4: use post-freeze wording when `post_freeze` is true.
- F7: never emit a nonexistent slash command.
- F8: list up to 10 linked issue keys.
- F9: list blocked work item keys.
- F11: list failed DoR sub-checks from R9.
- F15: list R13 `rp_missing` entries.

---

## JSON sidecar structure

Write dated + latest copies (see skill Step 8) with **seconds** in the stamp to avoid collisions:

`risk-report-<scope>-<release|team|key>-<YYYYMMDD-HHMMSS>.json` and `risk-report-<scope>-<release|team|key>-latest.json`.

`<scope>` is `release`, `team`, or `feature`.

### Release-wide mode

```json
{
  "release": "openshift-5.1",
  "generated": "2026-11-20T10:30:00Z",
  "scope": "release",
  "days_to_code_freeze": 25,
  "coverage": {
    "features_scored": 47,
    "features_in_release": 47,
    "factors_evaluable": 14,
    "factors_unreachable": ["F7"],
    "reachable_max": 75,
    "model_max": 80,
    "thresholds": { "critical": 17, "high": 12, "medium": 6 }
  },
  "summary": {
    "critical_risk": 3,
    "high_risk": 7,
    "medium_risk": 15,
    "low_risk": 22,
    "insufficient_data": 0,
    "total": 47
  },
  "features": [
    {
      "key": "OCPSTRAT-2962",
      "name": "OVN-K Gateway Enhancements",
      "priority": "Critical",
      "status": "In Progress",
      "raw_score": 26,
      "risk_score": 26,
      "classification": "critical",
      "active_factors": [
        { "id": "F1", "name": "Critical + no plan", "weight": 10 },
        { "id": "F3", "name": "Unfilled template", "weight": 5 },
        { "id": "F5", "name": "Zero tests", "weight": 8 },
        { "id": "F8", "name": "High interop surface", "weight": 3 }
      ],
      "actions": [
        "Run /openshift-developer:generate-test-plan OCPSTRAT-2962",
        "Fill Requirements, Deployment, Use Cases sections in Jira",
        "Update Quality Status table with current test counts",
        "Review interop surfaces: [OCPBUGS-1, OCPBUGS-2, …]"
      ]
    }
  ]
}
```

`features[]` sorted by `risk_score` desc, then priority (Critical/Blocker first), then `days_to_code_freeze` ascending (nulls last), then **numeric** issue id ascending.

### Single-feature mode

```json
{
  "release": null,
  "generated": "2026-11-20T10:30:00Z",
  "scope": "feature",
  "days_to_code_freeze": null,
  "coverage": {
    "features_scored": 1,
    "factors_evaluable": 14,
    "factors_unreachable": ["F7"],
    "reachable_max": 75,
    "thresholds": { "critical": 17, "high": 12, "medium": 6 }
  },
  "summary": {
    "critical_risk": 1,
    "high_risk": 0,
    "medium_risk": 0,
    "low_risk": 0,
    "total": 1
  },
  "features": [
    {
      "key": "OCPSTRAT-3266",
      "name": "NetworkQoS",
      "priority": "Critical",
      "status": "In Progress",
      "raw_score": 21,
      "risk_score": 21,
      "classification": "critical",
      "active_factors": [
        { "id": "F1", "name": "Critical + no plan", "weight": 10 },
        { "id": "F5", "name": "Zero tests", "weight": 8 },
        { "id": "F13", "name": "No PR evidence", "weight": 3 }
      ],
      "actions": [
        "Run /openshift-developer:generate-test-plan OCPSTRAT-3266",
        "Update Quality Status table with current test counts",
        "Link PRs to feature; ensure CI passes"
      ]
    }
  ]
}
```

Invariant: `raw_score == sum(weight for active_factors)`. Each feature also carries `usable_checks` — how many of the check-consuming inputs (R1–R3, R5, R6, R8–R13) were actually fetched. `0` ⇒ `classification: "insufficient_data"`, excluded from the four band counts and never counted as Low Risk.

---

## Design rules

1. **Deterministic scoring** — LLM may narrate why a factor fired; it must not change weights, invent factors, or decide F2 by prose judgment. F2 is regex/allowlist only — use `scripts/score_risk.py`.
2. **Configurable weights** — edit this file **and** the matching constants in `scripts/score_risk.py` (`FACTORS`, `GROUP_CAPS`) together; never hard-code alternate weights in the skill prompt or in a scoring branch. `MAX_WEIGHT` is derived from `FACTORS`, and every scored factor takes its points from `factor_weight(fid)` (`factor_weight("F3", variant)` for F3's unfilled/partial split), so changing a weight in one place changes both the score and the reachability budget.
3. **Advisory only** — no CI block, no Jira transition block.
4. **Missing data is reported, not scored** — an absent signal never adds points and never subtracts them, but it **must** appear in `factors_unreachable[]` / `factors_uncertain[]` and reduce `reachable_max`. Per feature, an unfetched check never adds points even when the factor is reachable run-wide, and a feature with zero usable checks is classified **insufficient data** (`summary.insufficient_data`), never **low risk**.
5. **No second R1–R13 implementation** — consume readiness results only; never re-derive checks inline.
6. **F7 is planned** — excluded from `reachable_max` until `analyze-plan-drift` exists.
7. **Audience-facing markdown** — English factor names, no MCP/setup dump; Data coverage only when incomplete upstream data affects interpretation.

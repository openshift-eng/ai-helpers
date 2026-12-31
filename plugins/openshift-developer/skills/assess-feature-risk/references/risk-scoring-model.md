# Risk Scoring Model — F1 through F15

This reference defines the complete specification for each risk factor used by the `assess-feature-risk` skill. Weights are configurable — teams may adjust values in this file for their domain, updating the matching constants in `scripts/score_risk.py` (`FACTORS` and `GROUP_CAPS`) in the same change; the helper does not read this file. `FACTORS` is the only place a weight is written: scoring reads it through `factor_weight()`, and every reported maximum (`reachable_max`, `capped_reachable_max`, `model_max`, `model_capped_max`) is derived from it, so a tuned weight can never drift from the points a factor actually contributes. Scoring must remain deterministic: given the same inputs, the same score is produced.

**Scope**: project risk (was planning done?), not product risk (are there code bugs?).

**Advisory only**: scores recommend triage order; they never gate CI or Jira transitions.

**Determinism boundary** — read this before quoting a score as reproducible. Scoring is deterministic *downstream of the readiness sidecar*. Upstream, several readiness checks are produced by an LLM rather than by its deterministic helper: `estimated_tests` and `automation_pct_valid` (R3), `dor_checks` (R9), `ci_visibility` (R10), `pr_count` (R11) and `rp_missing` (R13) are specified in the readiness criteria reference but are not computed in `evaluate_checks.py`. Band *stability* across two runs of the same sidecar is guaranteed; band *reproducibility* across two readiness runs over the same Jira state is not. Treat a changed band as a question about the input before treating it as a change in the world.

---

## Configuration

Every key below is reachable from the command line — a setting documented here but unreachable in practice is a setting nobody is actually using.

| Config key | CLI flag | Default | Description |
|---|---|---|---|
| `qa_contact_field` | `--qa-contact-field` | `customfield_12319243` | Jira QA Contact field (shared with readiness) |
| `code_freeze` | `--code-freeze` | unset | ISO code-freeze date for this release (preferred for real runs) |
| `days_to_code_freeze_override` | `--days-to-freeze` | unset | Integer form, for hermetic fixtures and what-if runs |
| `calendar` | `--calendar` | unset, none shipped | Optional team-maintained code-freeze calendar JSON |
| `today` | `--today` | system UTC date | Date override for calendar math (testing) |
| `sidecar_max_age_days` | `--sidecar-max-age-days` | `7` | Reject cached readiness sidecars older than this |
| `min_reachable_max` | `--min-reachable-max` | `40` release/team, `25` single feature | Refuse to rank below this much evaluable weight |
| `r13_coverage_pct` | `--check-coverage-pct` | `95` | Require complete R1–R13 on at least this % of features |
| `known_accounts` | `--known-accounts` | see below | Allowlist for F2 customer detection |
| `strict_contract` | `--strict-contract` | off | Refuse instead of degrading on a contract violation |
| `mcp_call_budget` | — | `1500` | Live fetch budget; prefer `--team` / single-feature until a run fits |

### Deterministic helper

Use `scripts/score_risk.py` for F2 matching, group caps, reachability, classification, calendar math and markdown rendering. Do not reimplement weak substring F2, uncapped sums, or date arithmetic inline.

```sh
python3 scripts/score_risk.py selftest
python3 scripts/score_risk.py freeze-days --release openshift-5.1
python3 scripts/score_risk.py validate --readiness <sidecar.json>
python3 scripts/score_risk.py score --readiness <sidecar.json> --out-dir <dir>
```

### Report hygiene (markdown)

Audience-facing markdown uses **English factor names** (table below). JSON may keep `F1`…`F15` ids. Omit MCP/REST/setup/call-budget prose from markdown — JSON sidecar only. Include a **Data coverage** section only when unfetched, N/A or unreachable factors change how scores should be read.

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

Maintain this list for your org and pass it with `--known-accounts` (comma-separated, or a path to a `.json` / `.txt` list). The built-in default is placeholder data and will not match a real account name.

```text
Acme Corp
Globex
Globex Financial
Initech
```

### The code-freeze date (F4 only)

`days_to_code_freeze` feeds exactly one factor — F4, worth 7 of 80 points — but it is the single input that flips that factor and selects the post-freeze escalation wording, so it is worth being strict about.

**No calendar is committed, and that is deliberate.** There is no API for OpenShift code-freeze dates: Sippy's `/api/releases` carries `development_start` and `ga`, but **not** `code_freeze`. A table maintained by hand in this repo would silently go stale and then fire a 7-point factor off a wrong date in a go/no-go artifact. Absent is strictly safer than stale — absent makes F4 unreachable and *visible*. The sibling `assess-feature-readiness` skill reached the same conclusion: it takes `--milestone <name>=<YYYY-MM-DD>` from the caller and never guesses.

The date is resolved per run, most explicit source first:

| # | Source | Use when |
|---|---|---|
| 1 | `--days-to-freeze N` | hermetic fixtures, what-if runs |
| 2 | `--code-freeze YYYY-MM-DD` | you know the date — **preferred for real runs** |
| 3 | the readiness sidecar's `days_to_code_freeze` | upstream already resolved it |
| 4 | `--calendar <path>` | your team keeps its own calendar outside this repo |
| 5 | *(nothing)* | F4 unreachable, reported, bands rescaled |

**Nothing is ever estimated from a release cadence.** With no date, F4 drops out of the achievable maximum (capped max 47 → 42), the bands rescale to the smaller scale automatically, and the report states that F4 was excluded and how to supply a date. A release-wide run stays well above the refusal floor on the remaining 68 points, so losing F4 costs one factor, not the report.

**If you do keep a team calendar**, give it `code_freeze` (release → ISO date) and a matching `provenance` record per entry. An entry without `verified: true` still scores but stamps an `UNVERIFIED` warning on every report that uses it. Audit it with:

```sh
python3 scripts/score_risk.py check-calendar --calendar <path>
```

Sippy cannot supply a freeze date, but it can prove one wrong: the check reports any freeze date falling after its own release's GA, and any in-flight release the calendar is missing. `--offline` runs the structural checks only.

**Post-freeze**: when `days_to_code_freeze < 0`, F4 may still fire (see F4), with `post_freeze: true` and a deferral/exception action.

---

## The readiness contract

The risk model has no quality data of its own, so every defect it can still produce lives at this boundary. The contract is validated on load rather than assumed.

### Status vocabulary

Each check carries a status, read from the generic `status` key and falling back to the per-check field readiness documents. Both shapes of a real sidecar must score identically.

| Check | Documented field | Accepted statuses |
|---|---|---|
| R1 | `plan_status` | `linked` / `missing` / `unknown` |
| R2 | `template_status` | `filled` / `partial` / `unfilled` / `unknown` |
| R3 | `quality_status_verdict` | `has_numbers` / `partial` / `empty` / `unknown` |
| R5 | — | `all_done` / `incomplete_sample` / `indeterminate` / `in_progress` / `not_started` / `blocked` / `na` / `unknown` |
| R6 | `qa_contact_status` | `assigned` / `empty` / `unknown` |
| R8 | `quality_status` | `found` / `none` / `unknown` |
| R9 | `dor_status` | `met` / `partial` / `not_met` / `unknown` |
| R10 | `ci_visibility` | `visible` / `not_visible` / `unknown` |
| R11 | — | `evidence` / `partial` / `no_prs` / `unknown` |
| R12 | `documentation_status` | `exists` / `tracked` / `missing` / `unknown` |
| R13 | `rp_eligible` | `eligible` / `not_eligible` / `unknown` / `na` |

`not_applicable`, `unfetched` and `unavailable` are accepted on any check.

**An unrecognised status is a contract break, not a miss.** The check degrades to uncertain and the run reports it under Calibration. Silently failing to fire a factor because the upstream vocabulary drifted is the single hardest defect to notice in a ranked report. `--strict-contract` turns the degradation into a refusal.

### Three states, not two

| State | Meaning | Effect on score | Effect on `usable_checks` |
|---|---|---|---|
| fetched | the question was asked and answered | scores normally, positive or negative | counts |
| `unfetched` / `unavailable` | the question could not be asked | `factors_uncertain[]`, excluded | does not count |
| `not_applicable` | the question does not apply to this issue kind | `factors_not_applicable[]`, excluded | does not count |

**N/A is not evidence of health.** Readiness marks checks N/A per issue kind (`applicability: "no"`, `not_applicable_checks[]`). Counting N/A as a usable, passing check is how an epic with no assessable checks at all comes out as Low Risk.

### Feature-level provenance

Readiness records acquisition facts on the feature, not only inside each check. These degrade the checks derived from them before any factor reads them:

| Signal | Degrades | Why |
|---|---|---|
| `remote_links_status` present and not `ok` | R1, R11, R12 | All three are derived from remote links. A `missing` verdict is then an artefact of the failed fetch, not a confirmed gap — and together they are worth 23 points of phantom risk. |
| `fields_missing: ["description"]` | R2, R3, and F2 | The description was never returned, so template and customer evidence are unknown. |
| `fields_missing: [<qa contact field>]` or `qa_contact_field_fetched: false` | R6 | An unreturned field is not an empty one. |
| `fields_missing: ["priority"]` / `["status"]` | F1 / F15 | Both triggers read the Jira payload directly. |

A sidecar that omits `remote_links_status` entirely raises a contract warning but does not degrade — absent provenance is reported, not guessed at.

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
| F2 | Customer-linked + gaps | +8 | `has_customer_names` (mechanical) AND a **confirmed** gap in R1/R2/R3; absent description ⇒ uncertain | Description + R1/R2/R3 | `Review customer impact; prioritize template completion` |
| F3 | Unfilled template | +5 full / +3 partial | R2 = `unfilled` (+5) or R2 = `partial` (+3) | R2 | `Fill Requirements, Deployment, Use Cases sections in Jira` |
| F4 | No PRs near/past code freeze | +7 | R11 `pr_count` == 0 AND `days_to_code_freeze` is not null AND < 30 | R11 + calendar | Pre-freeze: `Escalate: feature promised but no implementation delivered`. Post-freeze: `Past code freeze with no implementation — escalate for exception or deferral` |
| F5 | Zero tests / invalid automation | +8 | `estimated_tests == 0` OR R3 = `empty` OR `automation_pct_valid == false` | R3 (consume the boolean) | `Update Quality Status table with current test counts` |
| F6 | No QA contact | +4 | R6 = `empty` AND R6 was actually fetched | R6 + provenance | `Assign a QA contact to this feature` |
| F7 | High plan drift | +5 / +3 | **PLANNED — not implemented.** Requires `analyze-plan-drift` (absent). Always unreachable. | n/a | Manual: compare the test plan to linked PRs. **Do not** emit `/openshift-developer:analyze-plan-drift`. |
| F8 | High interop surface | +3 | `issuelinks_count` > 10; no link data at all ⇒ uncertain | Issue links | `Review interop surfaces: KEY-1, …` (up to 10 keys, then `(+N more)`) |
| F9 | Blocked work items | +4 | R5 `blocked` > 0. A zero count over an incomplete sample ⇒ uncertain | R5 | `Review blocked items; unblock or rescope` |
| F10 | No quality work items | +4 | R8 = `none` | R8 | `Create QE stories/tasks for test writing and CI integration` |
| F11 | DoR not met | +5 | R9 = `not_met` | R9 | `Complete DoR: [failed sub-checks]` |
| F12 | Tests not in CI | +6 | R10 = `not_visible` (`unknown` does not fire) | R10 | `Add test suite to CI job configuration` |
| F13 | No PR evidence | +3 | R11 = `no_prs` | R11 | `Link PRs to feature; ensure CI passes` |
| F14 | No documentation | +3 | R12 = `missing` | R12 | `Create documentation; link OSDOCS issue` |
| F15 | At RP but not eligible | +5 | status == `Release Pending` AND R13 = `not_eligible` | Status + R13 | `Feature at RP but missing: [R13 rp_missing]. Move back or complete work` |

Uncapped theoretical maximum (all weights, F7 included): **80**; with F7 excluded: **75**.
After group caps the ceiling is **52**, or **47** with F7 excluded — and 47 is the scale a real score lives on.

### F9 — a zero over a partial sample is not a zero

Readiness reports a truncated epic traversal as `incomplete_sample`, or `indeterminate` when statuses could not be classified, and sets `completion_definitive: false`. `blocked: 0` over such a sample is not evidence that nothing is blocked, so F9 is **uncertain**. A blocked item *found* in a partial sample is still genuinely blocked, so F9 still fires on `blocked > 0`.

### F11 — `dor_checks` arrives in two shapes

The readiness criteria reference documents `pass` / `fail` / `unknown` strings; its own worked example emits booleans. Both must be understood, or the action silently degrades to a generic sentence naming no sub-check. Failure values: `false`, `fail`, `failed`, `missing`, `no`, `not_met`.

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
  capped_group = min(Σ weight of active factors in that group, group_cap)
risk_score = Σ capped_group
VERIFY raw_score == Σ factor_weight(id, variant) for each active factor
VERIFY risk_score <= raw_score
```

Both verifications raise rather than assert, so they survive `python3 -O`. The first is a genuine check against the configuration — comparing `raw_score` to the same expression that produced it proves nothing.

Record both `raw_score` and `risk_score` (capped) on every feature. Classification uses **`risk_score`**.

---

## Classification thresholds

Cutoffs are a fraction of `capped_reachable_max` — the highest score the *reachable* factors can produce **after group caps**.

This denominator matters. The score being classified is capped, so scaling it against the uncapped weight sum compares a numerator and denominator on different scales: measured as a share of what a feature could actually score, the critical band drifted between 32.5% and 38.9% purely with which checks happened to be fetchable. Two runs of the same release were not comparable, which is fatal for both stated uses (triage order, go/no-go trend).

| Band | Ratio of `capped_reachable_max` | At full reachability (47) |
|---|---|---|
| Critical | ≥ 0.36 | ≥ 17 |
| High | ≥ 0.25 | ≥ 12 |
| Medium | ≥ 0.125 | ≥ 6 |
| Low | below medium | — |

The ratios are chosen so a fully reachable run reproduces the model's original cutoffs of 17 / 12 / 6; only partial-reachability runs change, which is the point. Cutoffs are reported as the **minimum integer score** meeting each ratio (ceiling), so a displayed `high≥12` means 11 is still medium. A score equal to a displayed cutoff always lands in that band — the selftest proves this for every achievable maximum.

Always print the thresholds and both maxima in the report header. Treat bands as the decision unit; integer gaps within a band are not meaningful triage differences.

### `insufficient_data` — three ways to not be Low Risk

`low` is reserved for features where **we looked and found nothing**. A feature is `insufficient_data` — reported separately and excluded from the four bands — when:

| `insufficient_reason` | Condition |
|---|---|
| `no_usable_checks` | zero checks were fetched and applicable |
| `all_checks_not_applicable` | every check present is N/A for the issue kind |
| `unexplained_weight` | the feature would band `low`, but the factors it could not evaluate are worth at least the medium cutoff on their own |

The third case is what stops a Critical feature whose remote links failed to fetch from being rendered green. A feature that already reaches medium or above keeps its band whatever else was unknown — confirmed findings stand. A single small unknown (say F9 alone, 4 points against a medium cutoff of 6) does not void an otherwise clean verdict, or every report collapses into "insufficient data" and says nothing.

---

## Recommended actions

For each active factor, emit the corresponding action. Substitute concrete keys/lists:

- F1: include the feature key in the slash command.
- F4: use post-freeze wording when `post_freeze` is true.
- F7: never emit a nonexistent slash command.
- F8: list up to 10 linked issue keys, then `(+N more)`.
- F9: list blocked work item keys.
- F11: list failed DoR sub-checks from R9.
- F15: list R13 `rp_missing` entries.

---

## JSON sidecar structure

Write dated + latest copies (see skill Step 8) with **seconds** in the stamp to avoid collisions:

`risk-report-<scope>-<release|team|key>-<YYYYMMDD-HHMMSS>.json`, plus a `-latest.json` pointer. When the dated report is written into a per-run directory (`.../runs/<RUN_ID>/`), the latest copy goes one level above `runs/`, where it actually points at something rather than duplicating the only file beside it.

`<scope>` is `release`, `team`, or `feature`.

```json
{
  "release": "openshift-5.1",
  "generated": "2026-11-20T10:30:00Z",
  "scope": "release",
  "contract_version": "readiness/1",
  "days_to_code_freeze": 25,
  "coverage": {
    "features_scored": 47,
    "features_in_release": 47,
    "factors_evaluable": 14,
    "factor_count": 15,
    "factors_unreachable": ["F7"],
    "factors_uncertain_saturated": [],
    "reachable_max": 75,
    "capped_reachable_max": 47,
    "model_max": 80,
    "model_capped_max": 52,
    "band_ratios": { "critical": 0.36, "high": 0.25, "medium": 0.125 },
    "thresholds": { "critical": 17, "high": 12, "medium": 6 }
  },
  "summary": {
    "critical_risk": 3,
    "high_risk": 7,
    "medium_risk": 15,
    "low_risk": 20,
    "insufficient_data": 2,
    "banded": 45,
    "total": 47
  },
  "contract_problems": [],
  "warnings": [],
  "verdict_conflicts": [],
  "features": [
    {
      "key": "OCPSTRAT-2962",
      "name": "OVN-K Gateway Enhancements",
      "priority": "Critical",
      "status": "In Progress",
      "raw_score": 26,
      "risk_score": 26,
      "classification": "critical",
      "usable_checks": 11,
      "not_applicable_checks": 0,
      "insufficient_reason": null,
      "unexplained_weight": 0,
      "provenance_degraded": [],
      "active_factors": [
        { "id": "F1", "name": "Critical + no plan", "weight": 10, "variant": null },
        { "id": "F3", "name": "Unfilled template", "weight": 5, "variant": "unfilled" },
        { "id": "F5", "name": "Zero tests / invalid automation", "weight": 8, "variant": null },
        { "id": "F8", "name": "High interop surface", "weight": 3, "variant": null }
      ],
      "factors_uncertain": [],
      "factors_not_applicable": [],
      "actions": [
        "Run /openshift-developer:generate-test-plan OCPSTRAT-2962",
        "Fill Requirements, Deployment, Use Cases sections in Jira",
        "Update Quality Status table with current test counts",
        "Review interop surfaces: OCPBUGS-1, OCPBUGS-2"
      ]
    }
  ]
}
```

`features[]` is sorted by `risk_score` descending, then priority (Critical/Blocker first), then **numeric** issue id ascending. `days_to_code_freeze` is deliberately **not** a tiebreaker: it is one run-global scalar, identical for every feature, so it can never separate two rows.

`summary.banded` is the count of features carrying one of the four bands. Saturation and calibration flags are statements about banded features, so they use this denominator — otherwise a single unassessed feature switches the saturation warning off precisely in the messy-data run that most needs it.

---

## Design rules

1. **Deterministic scoring** — the LLM may narrate why a factor fired; it must not change weights, invent factors, or decide F2 by prose judgment. F2 is regex/allowlist only. Date arithmetic belongs in the helper, not a prompt.
2. **Configurable weights** — edit this file **and** `FACTORS` / `GROUP_CAPS` together; never hard-code an alternate weight in the skill prompt or a scoring branch. Every reported maximum is derived from `FACTORS`, so a retuned weight moves the printed denominators too.
3. **Advisory only** — no CI block, no Jira transition block.
4. **Missing data is reported, not scored** — an absent signal never adds or subtracts points, but it **must** appear in `factors_unreachable[]` / `factors_uncertain[]` / `factors_not_applicable[]` and reduce the achievable maximum. A feature whose evidence is substantially unavailable is **insufficient data**, never **low risk**.
5. **Validate the contract, do not assume it** — an unrecognised status degrades and reports; it never silently fails to fire a factor.
6. **No second R1–R13 implementation** — consume readiness results only; never re-derive checks inline.
7. **F7 is planned** — excluded from the achievable maximum until `analyze-plan-drift` exists.
8. **Audience-facing markdown** — English factor names, no MCP/setup dump; Data coverage only when incomplete data affects interpretation, and never one row per feature per factor.

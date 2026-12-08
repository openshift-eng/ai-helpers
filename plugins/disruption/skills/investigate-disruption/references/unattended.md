# Unattended W3 contract

Invoke `investigate-disruption --unattended` with the episode file, output directory,
time limit in seconds, and maximum run count. A caller can also run the same entry directly.

```bash
python3 plugins/disruption/skills/investigate-disruption/unattended.py \
  --episode episode.json \
  --output-dir .work/disruption-analysis/example \
  --time-limit-seconds 180 \
  --max-runs 300
```

Run the entry with the complete disruption plugin on a POSIX host. When skills are
installed separately, pass `--skills-dir` pointing to the directory containing their
named subdirectories. Artifact collection uses anonymous `gcloud` reads.
`--cache-dir` stores payload changelogs (default `.work/disruption-analysis/cache`).
The runner keeps disruption measurements in memory for each invocation. Use a
fresh output directory each time.

## Input

Pass one Sippy disruption scan `Series` object per JSON file. The caller can add
`episode_id` and `onset_window` without rewriting the scan fields. A
`days_ago` rule uses the scan's configurable baseline. Each matched
`prev_ga` lookback needs a corresponding delta with `compare.release`.
The result carries each rule's name, threshold, hold count and placeholder
flag when present.

```json
{
  "episode_id": "example-episode",
  "release": "5.0",
  "backend_name": "openshift-api-http2-service-network-reused-connections",
  "platform": "azure",
  "architecture": "amd64",
  "topology": "ha",
  "network": "ovn",
  "ip_mode": "ipv4",
  "upgrade_type": "micro",
  "master_nodes_updated": "Y",
  "feature_set": "default",
  "relevance": 3,
  "job_runs": 32,
  "report_date": "2026-05-10",
  "matched_rules": [
    {"rule": "example-ga", "baseline": "prev_ga", "lookback_days": 5, "percentile": "P95",
     "delta_seconds": 6.2, "threshold_seconds": 3.0, "hold_reports": 2},
    {"rule": "example-recent", "baseline": "days_ago", "lookback_days": 3, "percentile": "P75",
     "delta_seconds": 2.1, "threshold_seconds": 2.0, "hold_reports": 1}
  ],
  "deltas": [
    {"baseline": "prev_ga", "lookback_days": 5, "compare": {"release": "4.22"}}
  ],
  "ranges": [
    {"lookback_days": 5, "percentile": "P95", "within": true},
    {"lookback_days": 3, "percentile": "P75", "within": null}
  ],
  "onset_window": {"start": "2026-05-09T00:00:00Z", "end": "2026-05-10T00:00:00Z"}
}
```

- The runner accepts positive integer lookbacks that produce representable observation dates.
  To establish historical coverage, every matched lookback and percentile needs a
  matching `ranges` entry with `within: true`. A missing entry or `null` supplies
  no affirmative range evidence.
- The onset is an observation interval `[start, end)` with explicit UTC offsets.
  An explicit onset spans up to 90 days and has the lag applied already. With no
  onset, the runner derives the interval from the longest non-placeholder
  matched lookback, using all matches when every rule is a placeholder. Midnight on
  `report_date` is the exclusive end. A one-day value reported May 10 covers May 9.
- Sippy receives `Upgrade` from `upgrade_type`, `NetworkStack` from `ip_mode`,
  and the other job variant keys as supplied. Commas in those job variants
  separate exact alternatives. Each combination uses a Sippy query
  that requires all its variant values. The runner supports up to 20
  combinations and applies the run limit to the merged, deduplicated census.
  Only exact backend rows and exact `MasterNodesUpdated` values can score a run.
  The runner applies no OS filter, including when the caller supplies extra fields.
  When Sippy serializes an unavailable dimension as an empty string, the runner
  preserves it in the result, skips the census, and reports unresolved with the
  affected fields. Blank dimensions would otherwise make an exact cohort uncertain.

Existing callers can still pass PascalCase V5 fields such as `Release`,
`BackendName`, `ReportDate`, `JobRuns` and `MasterNodesUpdated`,
with `lookback` in the matched rules and `14d` for the legacy baseline.
For that shape, supply `compare_release` for `prev_ga` and use
`within_historical_range: true` only when fresh, complete scan data supports it.
The result's `episode` uses the normalized V5 field names for either input shape.

## Stages and ceilings

The runner reserves census capacity before, within, and after onset. For each
variant combination, a census read can look one unseen run beyond a region's
allocation to confirm truncation. The runner keeps the newest distinct runs
across combinations within each allocation. Completed census rows remain
available if a later page fails. All stages reuse the retained run IDs. The
trend ranks practical increases within the onset.
If none qualifies, cohorts use observations strictly before the onset and at or
after its end. The cohort selector prefers jobs present on both sides, with up to
five runs per side. The runner collects and compares available timeline evidence
and shortlists payload changes in implicated components. It skips platform and
release controls. Unattended timeline comparisons use exact probes and overlapping
events. A component suggestion requires a repeatable overlapping signal, a
corresponding increase in run-wide evidence, and an increase in a matched
percentile for the same job. Payload and component comparisons use that job's
runs. A commit difference requires commit evidence on both sides. A listed
candidate or component change is evidence to investigate and does not establish
the triggering change.

Each blocking stage uses the same wall-clock deadline, including artifact
downloads, parsing, rate-limit waits, and an optional Jira adapter. Local result
serialization follows the deadline. A timeout cancels the artifact or Jira
process group. If trend analysis times out, the runner uses completed
measurements to summarize the cohorts around onset.
Unattended mode makes up to eight disruption endpoint attempts, including batch
splits and retries, and waits up to 15 seconds total for HTTP 429 backoff within
that deadline. Pending batches are skipped if a server-directed retry does not
fit the remaining wait allowance. Three investigations can therefore attempt at most 24 requests
against the documented 25-request rolling hour. The allowance is shared with
external clients, which can still cause throttling. The run ceiling is shared by
the census and all subsequent stages.

## Read-only Jira matching

The initial run produces usable reports without Jira access. Read
`jira-queries.json` for the search queries, observed mechanisms, cohorts,
shortlist, and candidate URLs grouped by job and component. Run the searches
with the caller's read-only Jira tools and save the matches in a separate
local file. Set `complete` to false if a search failed or any page remains
unread. Use `credentials_unavailable` or `service_unavailable` as the optional
`reason` when appropriate.

```bash
python3 plugins/disruption/skills/investigate-disruption/unattended.py \
  --finalize .work/disruption-analysis/example \
  --jira-matches matches.json
```

Finalization uses the saved investigation and makes no external calls. It
replaces the Jira-derived fields, verdict and summary in both reports while
retaining the original budget and evidence. Run finalization serially. The
same matches can be applied again to reproduce the same reports. Keep the
original `investigation.json` and `jira-queries.json` with the reports.
If the result update and automatic rollback both fail, move the previous
report from the recovery path printed by the runner back to `report.md` before retrying.

This example uses a synthetic issue key.

```json
{
  "complete": true,
  "matches": [
    {
      "key": "OCPBUGS-900000004",
      "classification": "demonstrated",
      "signal": "OVSVswitchdLog during disruption (max poll ms)",
      "job": "periodic-ci-test-5.0-e2e-azure-ovn",
      "suspect_url": "https://github.com/example/ovn-kubernetes/pull/1",
      "accounts_for_change": true
    }
  ]
}
```

Use `demonstrated` when the issue matches the exact recorded mechanism.
Supply `job` when the signal occurs on multiple jobs. A claim can affect the
verdict when it also sets `accounts_for_change` and names a recorded
`suspect_url` for that job and mechanism component. Use `related` for context.
The runner generates its evidence descriptions from these references.
Optional free-text `evidence` is accepted for compatibility. Both reports keep
generated wording because caller text can contain material restricted to its source.

The optional `--jira-adapter /path/to/executable` can still perform caller-owned
read-only searches during the initial run. It reads the query JSON on stdin and
returns the same match format on stdout. Adapter failures retain the original
evidence and produce a bounded diagnostic.

## Output

A successful invocation prints the path to `result.json` beside `report.md`.
Validate the result against [result.schema.json](result.schema.json) using
JSON Schema Draft 2020-12. For indexing use `summary`, `verdict`, and the
optional `jira_link`. The link identifies the sole demonstrated existing issue
when there is one. Keep other fields as supporting evidence, including the
matched scan deltas and separate sampled-cohort deltas in seconds. Null deltas
mean at least one cohort supplied no samples. `transition` is null when the
trend could not establish a practical increase inside the onset window.
`windows.census` describes the requested census interval. Cohort links and
counts show which runs were selected and which had usable timeline evidence.
`sample_counts.missing_measurement_or_variant` counts each run without an
exact backend measurement for the requested `MasterNodesUpdated` value once.
The report shows this count. Failed measurement requests count separately.

A partial or exhausted run still exits 0 with its best verdict, affected
counts, and errors. `budget_exhausted` is true when a ceiling restricts
the work, with reasons in `budget.exhausted`. Invalid input exits 2 and
a local output write failure exits 1. Per-run parser output and investigation
state are retained for inspection.

- `explained` requires a repeatable changed mechanism and a demonstrated issue
  that accounts for the change.
- `partially explained` records a repeatable changed mechanism without a
  confirmed triggering change.
- `unresolved` covers insufficient or inconclusive evidence.
- `within historical range` requires affirmative scan evidence, adequate
  measured cohorts, and no observed increase in the comparison. Missing data
  or the absence of a detected transition alone cannot establish it.

The Grafana link uses the established dashboard variable names and the same
rule preference as default onset, with the highest percentile on a tie. The display starts
14 days before onset and extends through the report date or 14 days past
onset, whichever is later. The added post-onset context stops at the current
time. These display bounds leave the onset, census and cohort windows intact.

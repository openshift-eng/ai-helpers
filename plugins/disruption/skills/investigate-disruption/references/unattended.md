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

Use one normalized scan series per JSON file. The V5 column names retain their case
and values. Supply one matched-rule object per baseline, lookback and percentile,
with the scan's signed delta in seconds. The Grafana view uses the longest
lookback and, among tied rules, the highest percentile. An explicit onset
window still sets the view's absolute time range.
`compare_release` is required for `prev_ga` and optional for `14d`.

```json
{
  "episode_id": "example-episode",
  "Release": "5.0",
  "BackendName": "openshift-api-http2-service-network-reused-connections",
  "Platform": "azure",
  "Architecture": "amd64",
  "Topology": "ha",
  "Network": "ovn",
  "IPMode": "ipv4",
  "UpgradeType": "micro",
  "MasterNodesUpdated": "Y",
  "FeatureSet": "default",
  "Relevance": 3,
  "JobRuns": 32,
  "ReportDate": "2026-05-10",
  "compare_release": "4.22",
  "matched_rules": [
    {"baseline": "prev_ga", "lookback": 7, "percentile": "P95", "delta_seconds": 6.2},
    {"baseline": "14d", "lookback": 3, "percentile": "P75", "delta_seconds": 2.1}
  ],
  "onset_window": {"start": "2026-05-09T00:00:00Z", "end": "2026-05-10T00:00:00Z"}
}
```

- `episode_id` is optional. Supply the optional `within_historical_range` boolean only
  when the scan assessed its 90-day range on fresh, complete data.
- The onset is an observation interval `[start, end)` with explicit UTC offsets.
  An explicit onset has the lag applied already. With no onset, the runner derives
  the UTC observation interval from the longest matched lookback. Midnight on
  `ReportDate` is the exclusive end. A one-day value reported May 10 covers May 9.
- Sippy receives `Upgrade` from `UpgradeType`, `NetworkStack` from `IPMode`,
  and the other job variant keys as supplied. Commas in those job variants
  separate exact alternatives. Each combination uses a Sippy query
  that requires all its variant values. The runner supports up to 20
  combinations and applies the run limit to the merged, deduplicated census.
  Only exact backend rows and exact `MasterNodesUpdated` values can score a run.
  The runner applies no OS filter, including when the caller supplies extra fields.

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

`jira-queries.json` contains the existing known-issue queries, the observed
mechanisms, the cohorts with available payload and Prow links, and the shortlist.
If the host supplies `--jira-adapter /path/to/executable`,
the runner passes that object as JSON on standard input and expects a JSON
object on standard output. Use the host's existing read-only Jira access. The adapter
should return partial coverage if it hits a search failure or leaves any query page unread.
The runner has no Jira write operation. With no adapter, it reports Jira as unavailable.
An adapter can report missing read credentials or an unavailable service by
returning `"complete": false` with `"reason": "credentials_unavailable"` or
`"reason": "service_unavailable"`. Return any matches already classified, or
an empty `matches` array when the search could not start.

This example uses a synthetic issue key.

```json
{
  "complete": true,
  "matches": [
    {
      "key": "OCPBUGS-900000004",
      "classification": "demonstrated",
      "signal": "OVSVswitchdLog during disruption (max poll ms)",
      "evidence": "The tracked fix explains the same timed stalls in the referenced after runs.",
      "accounts_for_change": true
    }
  ]
}
```

The adapter should use `demonstrated` only for a mechanism linked to the run
evidence, with the exact signal name in the request. Use `related` for context.
Set `accounts_for_change` only when the tracked change accounts for the observed
increase, for example with a verified payload edge and signature. A purported
demonstrated match without a matching signal is recorded as related.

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

The Grafana URL uses the exact `var-*` keys from the public `ALERT_LINK` fixture
in [test_series.py](../../../tests/test_series.py), including percentile and
lookback. It adds absolute time bounds. The baseline fixture has no IPMode,
FeatureSet, compare-release, or OS dashboard parameters. Live alert annotation
parity still needs verification.

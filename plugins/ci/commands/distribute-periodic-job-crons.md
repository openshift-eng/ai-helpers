---
description: Redistribute clustered periodic Prow job cron schedules in openshift/release config YAML deterministically
argument-hint: --dir <path> --pattern <regex> [--glob <pattern>] [--dry-run] | --job-name <name> [--filename <file>]
---

## Name

ci:distribute-periodic-job-crons

## Synopsis

```
/ci:distribute-periodic-job-crons --dir <path> --pattern <regex> [--glob <pattern>] [--dry-run]
/ci:distribute-periodic-job-crons --job-name <name> [--filename <file>]
```

## Description

The `ci:distribute-periodic-job-crons` command spreads clustered periodic Prow job `cron:` schedules (e.g. many jobs firing at the same hour) across off-peak hours and weekend-favouring days. Each job's new schedule is derived deterministically from an MD5 hash of its name (and filename), so re-running is idempotent and the same job always lands on the same schedule. `@yearly` schedules, certificate/rotation jobs, jobs already running more or less often than weekly (e.g. hourly, or monthly/yearly written as an explicit 5-field cron), and jobs restricted to specific month(s) (e.g. `0 0 * 3 1`) are never touched - this tool only ever produces a once-weekly, every-month cadence. It also does not support YAML anchors/merge keys (`<<: *anchor`) - if an edited job's cron is inherited by another job through one, the apply is refused with an error rather than silently changing every job that merges that anchor.

## Implementation

1. **Preview first**: Use the `distribute-periodic-job-crons` skill to run the bundled script with `--dry-run` and show the user the proposed old → new cron changes before writing anything:
   ```bash
   JOB_CRON_SCHEDULER="${CLAUDE_PLUGIN_ROOT}/skills/distribute-periodic-job-crons/job_cron_scheduler.py"
   if [ ! -f "$JOB_CRON_SCHEDULER" ]; then
     JOB_CRON_SCHEDULER=$(find ~/.claude/plugins -type f -path "*/ci/*skills/distribute-periodic-job-crons/job_cron_scheduler.py" 2>/dev/null | sort -V | tail -n 1)
   fi
   if [ -z "$JOB_CRON_SCHEDULER" ] || [ ! -f "$JOB_CRON_SCHEDULER" ]; then echo "ERROR: job_cron_scheduler.py not found" >&2; exit 2; fi
   python3 "$JOB_CRON_SCHEDULER" \
       --dir "<dir>" --pattern "<pattern>" --glob "<glob>" --dry-run
   ```
   Include `--glob "<glob>"` only when the user supplied one; omit it otherwise so the script's `*.yaml` default applies. The apply run in step 2 must use the same `--glob` (or lack of one) as this preview.

   If the pattern starts with `-` (e.g. `-aws-`), it must be passed as `--pattern=-aws-` (with `=`), otherwise argparse treats it as another flag.

   For a single job/filename pair (no files touched), run - resolving `$JOB_CRON_SCHEDULER` the same way as the preview above, so an active plugin update is always preferred over an older resolved path:
   ```bash
   JOB_CRON_SCHEDULER="${CLAUDE_PLUGIN_ROOT}/skills/distribute-periodic-job-crons/job_cron_scheduler.py"
   if [ ! -f "$JOB_CRON_SCHEDULER" ]; then
     JOB_CRON_SCHEDULER=$(find ~/.claude/plugins -type f -path "*/ci/*skills/distribute-periodic-job-crons/job_cron_scheduler.py" 2>/dev/null | sort -V | tail -n 1)
   fi
   if [ -z "$JOB_CRON_SCHEDULER" ] || [ ! -f "$JOB_CRON_SCHEDULER" ]; then echo "ERROR: job_cron_scheduler.py not found" >&2; exit 2; fi
   python3 "$JOB_CRON_SCHEDULER" --job-name "<name>"
   ```
   Include `--filename "<file>"` only when the user supplied one; omit it otherwise so the schedule is derived from the job name alone.

2. **Analyse the clustering impact**: Spreading start times alone does not guarantee less contention - a handful of jobs moving to new hour/day slots can still land on top of each other, on top of unchanged jobs, or on top of jobs the pattern never selected, especially if several are long-running (e.g. names containing `e2e`, `upgrade`, `conformance`, `scale`, `serial`). Before recommending apply, use the `--dry-run` output to reason about this rather than just relaying the raw diff: tally the **before** hour-of-day and day-of-week for every matched job (`Updated`, `Skipped`, and `Unchanged` lines all report the current cron) and the **after** value for `Updated` jobs; compare how many matched jobs still share an hour+day slot after the change versus before. This tally only covers jobs the pattern matched - also skim each changed file's other (unmatched) `cron:` entries for anything landing in the same new hour+day slot, and call out any collisions found either way, particularly where the jobs involved look long-running by name. State this scope explicitly when reporting, and report the analysis alongside the old → new diff so the user can judge whether the change helps, rather than just forwarding the script's output verbatim.

3. **Apply after confirmation**: If the user's request explicitly included `--dry-run`, stop after the preview - do not rerun without `--dry-run` on your own, even if the user says the preview looks right; a dry-run request is only asking to see the preview. Only proceed to apply when the user's request asked for an apply (no `--dry-run`) and they explicitly confirm they want the files written, then re-run the same command without `--dry-run`.

4. **Report results**: Summarise per-file update counts, skipped jobs (and why - `@yearly`, certificate/rotation, already more or less frequent than weekly, or month-restricted), the total, and the clustering analysis from step 2. Note that this does not run `make ci-operator-config` / `make jobs` - any cron change in `ci-operator/config` also requires `make ci-operator-config` to normalise the config and `make jobs` to regenerate `ci-operator/jobs`, even when the only change is the schedule.

## Return Value

- **Format**: Human-readable per-file log of updated/skipped/unchanged jobs, followed by a total update count
- **Key fields**: old cron, new cron, and skip reason (`@yearly`, certificate/rotation, already more or less frequent than weekly, or month-restricted) per job; total updates made; a clustering before/after analysis for the selected workload
- **Single-pair mode**: Prints just the derived cron string for the given job name/filename

## Examples

1. **Preview AWS job schedule changes for a release config directory**:
   ```
   /ci:distribute-periodic-job-crons --dir ci-operator/config/openshift/release --pattern aws --dry-run
   ```

2. **Apply after reviewing the preview**:
   ```
   /ci:distribute-periodic-job-crons --dir ci-operator/config/openshift/release --pattern aws
   ```

3. **Pattern starting with a dash**:
   ```
   /ci:distribute-periodic-job-crons --dir ci-operator/config/openshift/release --pattern="-aws-" --dry-run
   ```

4. **Look up the cron for a single job**:
   ```
   /ci:distribute-periodic-job-crons --job-name e2e-aws-ovn --filename openshift-release-main__ci-4.18.yaml
   ```

## Arguments

- `--dir <path>`: Directory of job YAML files to process (required unless `--job-name` is used).
- `--pattern <regex>`: Case-insensitive regex matched against each job's `as:` name. Default `aws`.
- `--glob <pattern>`: Glob for selecting files within `--dir`. Default `*.yaml`.
- `--dry-run`: Report would-be changes without writing files.
- `--job-name <name>` / `--filename <file>`: Single-pair mode - print the derived cron for one job name and exit. Pass the job file as a basename or path to match directory mode. If you omit `--filename`, the schedule is derived from the job name alone.

## Skills Used

- `distribute-periodic-job-crons`: Runs the bundled hashing script to derive and apply redistributed cron schedules

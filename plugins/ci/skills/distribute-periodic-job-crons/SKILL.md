---
name: distribute-periodic-job-crons
description: Use when periodic Prow job `cron:` schedules in openshift/release config YAML are clustered (e.g. many jobs firing at the same hour) and need to be redistributed deterministically. Hashes each job name (and filename) to derive an off-peak, weekend-favoring schedule, in place or as a single lookup.
argument-hint: "--dir <path> --pattern <regex> [--glob <pattern>] [--dry-run] | --job-name <name> [--filename <file>]"
---

Redistribute periodic Prow job cron schedules in openshift/release `ci-operator/config` YAML using the bundled deterministic hashing tool, so clustered schedules spread across off-peak hours and days without hand-picking times.

## Arguments

Parse from: $ARGUMENTS

- `--dir <path>`: Directory of job YAML files to process (e.g. an org/repo path under `ci-operator/config/`).
- `--pattern <regex>`: Case-insensitive regex matched against each job's `as:` name. Default `aws`. If the pattern starts with `-` (e.g. `-aws-`), it MUST be passed as `--pattern=-aws-` (with `=`), otherwise argparse treats it as another flag.
- `--glob <pattern>`: Glob for selecting files within `--dir`. Default `*.yaml`.
- `--dry-run`: Report would-be changes without writing files.
- `--job-name <name>` / `--filename <file>`: Single-pair mode - print the derived cron for one job name (optionally combined with a filename) and exit, without touching any files. Pass the job file as a basename or path to match directory mode. If you omit `--filename`, the schedule is derived from the job name alone.

If no arguments are given, ask which directory/pattern to target rather than guessing - this tool rewrites files in place.

## What it does

Reads [job_cron_scheduler.py](job_cron_scheduler.py) and derives, per matching job, a cron string `"minute hour * * day-of-week"` from an MD5 hash of `<filename>:<job-name>`:

- Minute and base hour come from hash slices.
- Hours in the midday band (10-14) are pushed to an off-peak hour via another hash slice.
- Tuesday is redistributed to the weekend 80% of the time, Monday 50%, Thursday 40%; Wednesday, Friday, and weekends are left alone.
- `@yearly` schedules, jobs whose name contains `cert`, `certificate`, or `rotation`, jobs whose current cron already runs more often than weekly (e.g. `0 */6 * * *`) or monthly/yearly or less often (e.g. `0 0 1 * *`, `0 0 1 1 *`), and jobs restricted to specific month(s) (e.g. `0 0 * 3 1`) are always left untouched - `job_to_cron` only ever produces a once-weekly, every-month cadence, so a schedule that's already more or less frequent than that, or month-restricted, is preserved rather than collapsed, expanded, or widened to run year-round.
- YAML anchors/merge keys (`<<: *anchor`) are not supported: if an edited job's cron is inherited by another job through one, the tool refuses to apply (see step 4) rather than silently changing every job that merges that anchor.

The same job name hashes to the same schedule every run, so re-running is idempotent and diffs stay minimal.

## Execution

### 1. Locate the bundled script

Set `SKILL_DIR` to the absolute directory containing this `SKILL.md`; the entry point is `$SKILL_DIR/job_cron_scheduler.py`. Python 3 and PyYAML are required:

```bash
python3 -c 'import yaml'
```

### 2. Preview before writing

Always run with `--dry-run` first and show the user the proposed old → new cron changes before applying them:

```bash
python3 "$SKILL_DIR/job_cron_scheduler.py" \
    --dir ci-operator/config/openshift/release \
    --pattern aws --dry-run
```

For a single job without touching any files:

```bash
python3 "$SKILL_DIR/job_cron_scheduler.py" --job-name e2e-aws-ovn --filename openshift-release-main__ci-4.18.yaml
```

### 3. Analyse the clustering impact

Spreading start times alone does not guarantee less contention: a handful of jobs moving to new hour/day slots can still land on top of each other, on top of unchanged jobs, or on top of jobs the pattern never selected, especially if several are long-running (e.g. names containing `e2e`, `upgrade`, `conformance`, `scale`, `serial`). Before recommending apply, use the `--dry-run` output to reason about this rather than just relaying the raw diff:

- From the preview, tally the **before** hour-of-day and day-of-week for every matched job (`Updated`, `Skipped`, and `Unchanged` lines all report the current cron) and the **after** value for `Updated` jobs (unchanged for `Skipped`/`Unchanged`).
- Compare the two distributions: how many matched jobs still share an hour+day slot after the change, versus before.
- This tally only covers jobs the pattern matched - also skim each changed file's other (unmatched) `cron:` entries for anything landing in the same new hour+day slot as an `Updated` job, since those still contend for the same infrastructure.
- Call out any collisions found either way, particularly where the jobs involved look long-running by name, since that's where quota contention actually bites.
- State this scope explicitly, and report the analysis alongside the old → new diff, so the user can judge whether the change helps before deciding whether to apply - don't just forward the script's output verbatim.

### 4. Apply

If the user's request explicitly included `--dry-run`, stop after the preview - do not rerun without `--dry-run` on your own, even if the user says the preview looks right; a dry-run request is only asking to see the preview. Only proceed to apply when the user's request asked for an apply (no `--dry-run`) and they explicitly confirm they want the files written, then re-run the same command without `--dry-run`. The script edits each matching YAML file in place, preserving existing quote style around the `cron:` value, and raises an error if it can't find the expected `as:`/`cron:` pair to replace in a given file - treat that as a sign the YAML doesn't match the tool's assumptions and needs manual review rather than retrying. It raises the same kind of error - before writing anything, even under `--dry-run` - if an edited job's cron turns out to be inherited by another job through a YAML anchor/merge key (`<<: *anchor`); this tool does not support anchors/merge keys, so that file needs manual review instead of a retry too.

This error halts the whole directory run, not just that one file: files processed earlier in the run already have their new schedules written, and files later in the sorted order are never reached. `--dry-run` runs the same rewrite match as apply and raises the same error if it would fail, so this surfaces during preview rather than only on a later apply run. To recover, fix the failing file's YAML (or its `as:`/`cron:` ordering) and rerun the same command - already-updated jobs are skipped on the next pass since their cron already matches, so earlier files don't need to be restored first.

### 5. Report results

Summarise per-file update counts, skipped jobs (and why - `@yearly`, certificate/rotation, already more or less frequent than weekly, or month-restricted), the total, and the clustering analysis from step 3. Remind the user this does not run `make ci-operator-config` / `make jobs`. Any cron change in `ci-operator/config` also requires `make ci-operator-config` to normalise the config and `make jobs` to regenerate `ci-operator/jobs`, even when the only change is the schedule.

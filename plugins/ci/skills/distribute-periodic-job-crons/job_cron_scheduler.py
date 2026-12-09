#!/usr/bin/env python3

"""Distribute periodic job cron schedules deterministically.

For every test in the YAML job files found under a given
directory whose job name matches a supplied pattern, a deterministic cron
schedule is derived by hashing ``<filename>:<job-name>`` and updated in place.

The hashing/redistribution behaviour:
    - minute, hour and day-of-week are derived from slices of an md5 hash
    - hours clustering around midday (10-14) are pushed to off-peak slots
    - heavily loaded weekdays are redistributed toward the weekend

A job is left untouched (reported as "Skipped") if its name contains
"cert", "certificate", or "rotation"; its cron is the literal string
"@yearly"; or its current cron already runs more often than weekly, less
often than weekly, or is restricted to specific month(s) - this tool only
ever produces a once-weekly, every-month cadence, so a schedule outside
that shape is preserved rather than collapsed, expanded, or widened.

This tool does not support YAML anchors/merge keys (``<<: *anchor``): if a
job's cron is inherited through one shared with a job this run edits, the
rewrite is refused with an error instead of silently changing every job
that merges that anchor.

Usage:
    job_cron_scheduler.py --dir <directory> --pattern <regex> [--dry-run]

--pattern is a regex matched case-insensitively against each job's "as:" name.

IMPORTANT: if the pattern starts with a dash (e.g. "-aws-"), you MUST use the
"--pattern=<value>" form. Without the "=", argparse treats the leading dash as
the start of another option flag and fails with:
    error: argument --pattern: expected one argument
This is a standard argparse limitation for any option value beginning with "-".

Examples:
    # Preview changes for all AWS jobs under the release config directory
    job_cron_scheduler.py \\
        --dir ci-operator/config/openshift/release \\
        --pattern aws --dry-run

    # Pattern starting with a dash: use the "--pattern=..." form (note the "=")
    job_cron_scheduler.py \\
        --dir ci-operator/config/openshift/release \\
        --pattern="-aws-" --dry-run

    # Print the cron for a single filename/job-name pair
    job_cron_scheduler.py --job-name e2e-aws-ovn --filename openshift-release-main__ci-4.18.yaml
"""

import argparse
import hashlib
import re
import sys
import yaml
from pathlib import Path


def job_to_cron(job_name, filename=None):
    """Convert a job name (and optional filename) to a distributed cron schedule.

    Returns a cron string in the form ``"minute hour * * day-of-week"``.

    The filename is included in the hash so that the same job name in different
    files (e.g. across releases/branches) gets a distinct start time.
    """
    if not job_name:
        raise ValueError("Job name required")

    hash_input = f"{filename}:{job_name}" if filename else job_name
    digest = hashlib.md5(hash_input.encode()).hexdigest()

    # Minute (0-59) - first 8 hex chars
    minute = int(digest[0:8], 16) % 60

    # Hour (0-23) - next 8 hex chars
    base_hour = int(digest[8:16], 16) % 24

    # Load balancing: redistribute hours that cluster around midday (10-14).
    hash_adjust = int(digest[16:20], 16)
    hour = base_hour
    if 10 <= base_hour <= 14:
        off_peak_hours = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9,
                          15, 16, 17, 18, 19, 20, 21, 22, 23]
        hour = off_peak_hours[hash_adjust % len(off_peak_hours)]

    # Day of week (0=Sunday .. 6=Saturday) - chars 20:28
    base_day = int(digest[20:28], 16) % 7

    # Weekend favouring: redistribute overloaded weekdays toward the weekend.
    hash_weekend = int(digest[24:28], 16)
    day = base_day

    if base_day == 2:
        # Tuesday is heavily overloaded - redistribute 80% to the weekend.
        if (hash_weekend % 10) < 8:
            # Prefer Saturday (6) over Sunday (0).
            day = 0 if (hash_weekend % 3) == 0 else 6
    elif base_day == 1:
        # Monday is moderately loaded - redistribute 50% to the weekend.
        if (hash_weekend % 10) < 5:
            day = 0 if (hash_weekend % 2) == 0 else 6
    elif base_day == 4:
        # Thursday is moderately loaded - redistribute 40% to the weekend.
        if (hash_weekend % 10) < 4:
            day = 0 if (hash_weekend % 2) == 0 else 6
    # Wednesday (3), Friday (5) and weekends (0, 6) are kept as-is.

    return f"{minute} {hour} * * {day}"


def job_name_matches(job_name, pattern):
    """Return True if the job name matches the (case-insensitive) regex pattern."""
    return re.search(pattern, job_name, re.IGNORECASE) is not None


# Matches a single top-level YAML list item under `tests:`: a line starting
# at column 0 with "- ", plus every following line that isn't itself a new
# top-level item.
TEST_BLOCK_RE = re.compile(r'^-[ \t].*(?:\n(?!-[ \t]).*)*', re.MULTILINE)


def _find_test_block(content, job_name):
    """Return the (start, end) span of the top-level test block whose `as:`
    key equals job_name, or None if not found.

    ci-operator configs are key-sorted, so a test's "as:" key is not always
    the dash line itself (e.g. "- always_run: true" can come first, with
    "  as: <name>" on its own line). Matching only the dash line or an
    immediately-indented (2-space) continuation line - never a
    deeper-indented one - ensures a nested `steps:` entry that happens to
    reuse the job name is never mistaken for the top-level test.
    """
    as_re = re.compile(
        rf'^(?:- |  )as: ["\']?{re.escape(job_name)}["\']?[ \t]*$',
        re.MULTILINE,
    )
    for match in TEST_BLOCK_RE.finditer(content):
        if as_re.search(match.group(0)):
            return match.span()
    return None


# Standard cron descriptors, expanded to their 5-field equivalents so the
# frequency classifiers below can reason about them instead of falling back
# to the conservative "can't classify it, treat as more frequent" default.
CRON_ALIASES = {
    '@hourly': '0 * * * *',
    '@daily': '0 0 * * *',
    '@midnight': '0 0 * * *',
    '@weekly': '0 0 * * 0',
    '@monthly': '0 0 1 * *',
    '@yearly': '0 0 1 1 *',
    '@annually': '0 0 1 1 *',
}


def _is_wildcard_field(field):
    """Return True if a cron field means "any value".

    Besides the POSIX "*", Prow's cron parser (robfig/cron v3) accepts "?" as
    an explicit "no specific value" marker in the day-of-month/day-of-week
    fields. Treat the two as equivalent for classification.
    """
    return field in ('*', '?')


def is_more_frequent_than_weekly(cron):
    """Return True if a standard 5-field cron fires more than once a week.

    job_to_cron always produces a single fixed minute/hour on a single day of
    week, so a job already on that kind of schedule is left unchanged. A cron
    with wildcards/steps/lists/ranges in its minute or hour field, or that
    runs every day of the week, fires more often and would lose most of its
    runs if collapsed into that form. Known cron descriptors (e.g. "@weekly") are
    expanded to their 5-field equivalent before classification. Any other
    non-standard (not 5-field) cron is treated as more-frequent-than-weekly
    to be safe, since it can't be classified here.
    """
    cron = CRON_ALIASES.get(cron, cron)
    parts = cron.split()
    if len(parts) != 5:
        return True

    minute, hour, day_of_month, _month, day_of_week = parts
    # Includes '?', which robfig/cron v3 (Prow's cron parser) treats as a
    # wildcard equivalent to '*' - also see _is_wildcard_field.
    multi_value_chars = set('*/,-?')
    step_list_range_chars = set('/,-')

    def has_multiple_values(field):
        return any(c in multi_value_chars for c in field)

    def has_step_list_or_range(field):
        # Unlike has_multiple_values, excludes a bare '*', which is the
        # normal value for day-of-month on an ordinary weekly-by-weekday
        # schedule and must not be treated as more-frequent-than-weekly.
        return any(c in step_list_range_chars for c in field)

    if has_multiple_values(minute) or has_multiple_values(hour):
        return True
    if has_step_list_or_range(day_of_month):
        return True
    if _is_wildcard_field(day_of_week) and _is_wildcard_field(day_of_month):
        return True
    if not _is_wildcard_field(day_of_week) and has_multiple_values(day_of_week):
        return True
    if not _is_wildcard_field(day_of_month) and not _is_wildcard_field(day_of_week):
        # Prow ORs a restricted day-of-month with a restricted day-of-week
        # (e.g. "1st of month OR every Monday"), which fires more often than
        # this tool's single weekly slot; preserve it.
        return True
    return False


def is_monthly_or_less_frequent(cron):
    """Return True if a standard 5-field cron fires once a month or less often.

    job_to_cron always produces a schedule tied to a specific day of the
    week. A cron with a fixed day-of-month and a wildcard day-of-week (e.g.
    "0 0 1 * *") already fires less often than weekly, so collapsing it into
    a weekly schedule would make it run more often, not just at a different
    time. Known cron descriptors (e.g. "@monthly") are expanded to their
    5-field equivalent before classification. Any other non-standard (not
    5-field) cron is not classified here.
    """
    cron = CRON_ALIASES.get(cron, cron)
    parts = cron.split()
    if len(parts) != 5:
        return False

    _minute, _hour, day_of_month, _month, day_of_week = parts
    return not _is_wildcard_field(day_of_month) and _is_wildcard_field(day_of_week)


def is_month_restricted(cron):
    """Return True if a standard 5-field cron is restricted to specific month(s).

    job_to_cron always produces a schedule with month "*". A cron with a
    non-wildcard month (e.g. "0 0 * 1 1", which only fires on Mondays in
    January) must be left alone, or collapsing it into a weekly schedule
    would turn a month-restricted job into a year-round one and add
    scheduled runs. Any other non-standard (not 5-field) cron is not
    classified here.
    """
    cron = CRON_ALIASES.get(cron, cron)
    parts = cron.split()
    if len(parts) != 5:
        return False

    _minute, _hour, _day_of_month, month, _day_of_week = parts
    return not _is_wildcard_field(month)


def process_yaml_file(file_path, pattern, dry_run=False):
    """Process a single YAML file and update matching job cron schedules."""
    print(f"\nProcessing: {file_path}")

    with open(file_path, 'r', encoding='utf-8') as f:
        original_content = f.read()

    data = yaml.safe_load(original_content)

    if not data or 'tests' not in data:
        print(f"  No tests found in {file_path}")
        return 0

    # PyYAML resolves `<<: *anchor` merge keys when loading, so a job that
    # textually has no `cron:` of its own can still show one here, inherited
    # from an anchored test block. The regex-based rewrite below only ever
    # edits the literal `cron:` line it finds for a given job name, which for
    # an anchor is the anchor's own block - so rewriting it would silently
    # change every job that merges that anchor, matched or not, skipped or
    # not. Capture the pre-edit effective cron for every job so that can be
    # verified against after the rewrite.
    original_crons = {
        test['as']: test['cron']
        for test in data['tests']
        if 'as' in test and 'cron' in test
    }

    updates_made = 0
    updates_map = {}  # (job_name, old_cron) -> new_cron

    # Use the bare filename for hashing to differentiate releases/branches.
    filename = Path(file_path).name

    for test in data['tests']:
        job_name = test.get('as', '')

        if not job_name_matches(job_name, pattern):
            continue

        if 'cron' not in test:
            continue

        old_cron = test['cron']

        # Preserve @yearly schedules.
        if old_cron == '@yearly':
            print(f"  Skipped {job_name}: {old_cron} (@yearly syntax preserved)")
            continue

        # Certificate/rotation jobs have specific cadence requirements.
        cert_keywords = ['cert', 'certificate', 'rotation']
        if any(keyword in job_name.lower() for keyword in cert_keywords):
            print(f"  Skipped {job_name}: {old_cron} (certificate job preserved)")
            continue

        # Preserve schedules that already run more often than weekly; this
        # tool only ever produces a once-weekly cadence.
        if is_more_frequent_than_weekly(old_cron):
            print(f"  Skipped {job_name}: {old_cron} (runs more often than weekly; cadence preserved)")
            continue

        # Preserve schedules that already run monthly or less often, so this
        # tool never increases a job's frequency either.
        if is_monthly_or_less_frequent(old_cron):
            print(f"  Skipped {job_name}: {old_cron} (runs monthly or less often; cadence preserved)")
            continue

        # Preserve schedules restricted to specific month(s); this tool
        # always produces a schedule with month "*".
        if is_month_restricted(old_cron):
            print(f"  Skipped {job_name}: {old_cron} (month-restricted schedule preserved)")
            continue

        new_cron = job_to_cron(job_name, filename)

        if new_cron != old_cron:
            updates_map[(job_name, old_cron)] = new_cron
            print(f"  Updated {job_name}:")
            print(f"    Old: {old_cron}")
            print(f"    New: {new_cron}")
            updates_made += 1
        else:
            print(f"  Unchanged {job_name}: {old_cron}")

    if updates_made > 0:
        # Resolve every planned edit's exact text match up front - in both
        # dry-run and apply - so a rewrite that would fail (e.g. an
        # unsupported trailing comment on the cron line) is caught at
        # preview time instead of only surfacing on a later apply run.
        modified_content = original_content

        for (job_name, old_cron), new_cron in updates_map.items():
            span = _find_test_block(modified_content, job_name)
            if span is None:
                raise RuntimeError(
                    f"Failed to update cron for {job_name!r} in {file_path}: "
                    f"no top-level test block found"
                )
            start, end = span
            block = modified_content[start:end]

            # Preserve the original quote style around the cron value.
            cron_re = re.compile(
                rf'^(  cron: )(["\']?){re.escape(old_cron)}\2[ \t]*$',
                re.MULTILINE,
            )

            def replace_cron(match, new_cron=new_cron):
                return f'{match.group(1)}{match.group(2)}{new_cron}{match.group(2)}'

            new_block, subs = cron_re.subn(replace_cron, block, count=1)
            if subs == 0:
                raise RuntimeError(
                    f"Failed to update cron for {job_name!r} in {file_path}: "
                    f"no match for old schedule {old_cron!r}"
                )

            modified_content = modified_content[:start] + new_block + modified_content[end:]

        # Reparse the rewritten YAML and confirm every job's effective cron
        # (merge keys included) is exactly what was intended: the new
        # schedule for jobs this run meant to change, and the untouched
        # original schedule for every other job. This is what catches a
        # job inheriting its cron from an anchor that got rewritten as a
        # side effect of updating a different job.
        intended_crons = {
            job_name: new_cron for (job_name, _old_cron), new_cron in updates_map.items()
        }
        new_data = yaml.safe_load(modified_content)
        new_crons = {
            test['as']: test['cron']
            for test in (new_data['tests'] if new_data else [])
            if 'as' in test and 'cron' in test
        }
        for job_name, old_cron in original_crons.items():
            expected = intended_crons.get(job_name, old_cron)
            actual = new_crons.get(job_name)
            if actual != expected:
                raise RuntimeError(
                    f"Refusing to apply changes to {file_path}: job {job_name!r} "
                    f"would end up with cron {actual!r} instead of the expected "
                    f"{expected!r}. This usually means {job_name!r} inherits its "
                    f"cron from a YAML anchor/merge key (`<<: *anchor`) shared "
                    f"with a job this run edited; this tool does not support "
                    f"that. Resolve the anchor/merge manually and rerun."
                )

        if dry_run:
            print(f"  [dry-run] {updates_made} updates not written to {file_path}")
        else:
            with open(file_path, 'w', encoding='utf-8') as f:
                f.write(modified_content)
            print(f"  Wrote {updates_made} updates to {file_path}")

    return updates_made


def process_directory(directory, pattern, glob='*.yaml', dry_run=False):
    """Process all matching YAML files in a directory."""
    config_dir = Path(directory)
    if not config_dir.is_dir():
        print(f"Error: {directory} is not a directory", file=sys.stderr)
        return 1

    all_files = sorted(config_dir.glob(glob))
    print(f"Found {len(all_files)} job files to process in {directory}")

    total_updates = 0
    for file_path in all_files:
        total_updates += process_yaml_file(file_path, pattern, dry_run=dry_run)

    print(f"\n{'=' * 60}")
    print(f"Total updates made: {total_updates}" + (" (dry-run)" if dry_run else ""))
    print(f"{'=' * 60}")
    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Deterministically distribute periodic job cron schedules.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        '--dir',
        help="Directory containing job YAML files to process.",
    )
    parser.add_argument(
        '--pattern',
        default='aws',
        help="Regex matched (case-insensitively) against job names. Default: 'aws'. "
             "If the pattern starts with a dash, use the '--pattern=<value>' form "
             "(e.g. --pattern=\"-aws-\"), otherwise argparse rejects it as a flag.",
    )
    parser.add_argument(
        '--glob',
        default='*.yaml',
        help="Glob used to select files within --dir. Default: '*.yaml'.",
    )
    parser.add_argument(
        '--dry-run',
        action='store_true',
        help="Report changes without writing files.",
    )
    # Single-pair mode
    parser.add_argument(
        '--job-name',
        help="Print the cron for this single job name and exit.",
    )
    parser.add_argument(
        '--filename',
        help="Job filename or path. Only the basename is used when hashing.",
    )

    args = parser.parse_args()

    if args.job_name:
        filename = Path(args.filename).name if args.filename else None
        print(job_to_cron(args.job_name, filename))
        return 0

    if not args.dir:
        parser.error("either --dir or --job-name is required")

    return process_directory(args.dir, args.pattern, glob=args.glob, dry_run=args.dry_run)


if __name__ == '__main__':
    sys.exit(main())

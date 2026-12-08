#!/usr/bin/env python3
"""Run W3 from a disruption scan episode with an unattended investigation budget."""

import argparse
import importlib
import json
import math
import os
import re
import signal
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
for library in (HERE / "scripts", HERE.parent.parent / "scripts"):
    if (library / "disruption_common").is_dir():
        sys.path.insert(0, str(library))
        break

from disruption_common import gcs, known_issues, payloads, sippy, state  # noqa: E402
from disruption_common.process import run_in_process_group  # noqa: E402
from disruption_common.stats import percentile  # noqa: E402
import episode as handoff  # noqa: E402
import jira_handoff  # noqa: E402
from jira_handoff import AFTER, BEFORE, INVESTIGATION_FILE, QUERY_FILE, REPORT_FILE, RESULT_FILE, SIDES  # noqa: E402

# Three investigations can spend at most 24 of the 25 disruption requests per
# rolling hour. Retries and recursive splits use the same attempt allowance.
MAX_DISRUPTION_ATTEMPTS = 8
RATE_LIMIT_WAIT = 15
MAX_SKIPPED_IDS = 5
MAX_PROW_ID_DIGITS = 20
MECHANISMS = {
    "OVSVswitchdLog during disruption": "networking",
    "kube-apiserver rollouts with disruption inside": "apiserver",
    "openshift-apiserver rollouts with disruption inside": "apiserver",
    "KubeletLog during disruption": "node",
    "NodeMonitor during disruption": "node",
    "PodLog during disruption": "workloads",
    "etcd rollouts with disruption inside": "etcd",
    "EtcdLog during disruption": "etcd",
    "EtcdDiskCommitDuration during disruption": "etcd",
    "EtcdDiskWalFsyncDuration during disruption": "etcd",
}
COMPONENT_IMAGES = {
    "networking": ("ovn-kubernetes", "cluster-network-operator", "openvswitch", "network-tools"),
    "apiserver": ("hyperkube", "kube-apiserver", "openshift-apiserver", "cluster-kube-apiserver-operator"),
    "node": ("machine-config-operator", "hyperkube", "kubelet"),
    "workloads": ("hyperkube", "kube-controller-manager", "kube-scheduler"),
    "etcd": ("etcd", "cluster-etcd-operator"),
}
SAFE_JOB = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
BUILD_ID = re.compile(r"[0-9]+")


def load_stages(skills_dir):
    """Resolve the same stage modules used by the interactive skills."""
    modules = {
        "trend": ("disruption-trend", "disruption_series"),
        "cohorts": ("disruption-find-runs", "cohorts"),
        "download": ("disruption-analyze-run", "download_timelines"),
        "parse": ("disruption-analyze-run", "parse_disruption"),
        "compare": ("disruption-compare-cohorts", "compare_cohorts"),
        "payload_prs": ("disruption-change-suspects", "payload_prs"),
    }
    stages = {}
    for name, (skill, module) in modules.items():
        directory = skills_dir / skill
        if not (directory / (module + ".py")).is_file():
            raise ValueError("missing %s in %s; provide the complete disruption skills directory" %
                             (module + ".py", directory))
        sys.path.insert(0, str(directory))
        stages[name] = importlib.import_module(module)
    return SimpleNamespace(**stages)


class DeadlineReached(RuntimeError):
    """The shared wall-clock deadline interrupted a stage."""


class Budget:
    """Bound work in the standalone main thread and count actual Sippy attempts."""

    def __init__(self, seconds, max_runs):
        if type(seconds) not in (float, int) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("time_limit_seconds must be positive and finite")
        if type(max_runs) is not int or max_runs <= 0:
            raise ValueError("max_runs must be a positive integer")
        self.deadline = time.monotonic() + seconds
        self.max_runs = max_runs
        self.attempts = 0
        self.reasons = set()
        self.retry_blocked = False
        self.sippy_errors = set()

    def remaining(self):
        """Return the unspent wall-clock budget in seconds."""
        return max(0, self.deadline - time.monotonic())

    @staticmethod
    def expire(_signum=None, _frame=None):
        """Raise the same deadline exception for the timer and explicit checks."""
        raise DeadlineReached("wall-clock time limit reached")

    def run(self, func, *args, **kwargs):
        """Interrupt blocking reads and computation, including inside subprocess.run."""
        remaining = self.remaining()
        if not remaining:
            self.expire()
        if signal.getitimer(signal.ITIMER_REAL)[0]:
            raise RuntimeError("unattended investigation requires exclusive use of the wall-clock timer")
        handler = signal.signal(signal.SIGALRM, self.expire)
        try:
            signal.setitimer(signal.ITIMER_REAL, remaining)
            return func(*args, **kwargs)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, handler)

    def disruption_batch(self, ids):
        """Fetch raw disruption rows for the Prow IDs using the shared attempt budget."""
        if self.retry_blocked:
            raise sippy.SippyError("insufficient time for Sippy rate-limit backoff")
        if self.attempts >= MAX_DISRUPTION_ATTEMPTS:
            self.reasons.add("sippy_request_limit")
            raise sippy.SippyError("unattended Sippy disruption request limit reached")
        try:
            return self.run(self._disruption_request, ids)
        except DeadlineReached as error:
            self.reasons.add("time_limit")
            raise sippy.SippyError(str(error)) from error
        except sippy.SippyError as error:
            self.sippy_errors.add("HTTP %d" % error.status if error.status else "transport or response error")
            raise

    def _disruption_request(self, ids):
        self.attempts += 1
        return sippy.fetch_disruption_batch(ids, follow_redirects=False)

    def retry_sleep(self, seconds):
        """Wait for a retry only if it fits before the wall-clock deadline."""
        if seconds >= self.remaining():
            self.retry_blocked = True
            self.reasons.add("time_limit")
            self.expire()
        self.run(time.sleep, seconds)


def stage(budget, errors, name, action, *args, default=None, **kwargs):
    """Return a stage value or record a deadline, read, or input-data failure."""
    try:
        return budget.run(action, *args, **kwargs)
    except DeadlineReached as error:
        budget.reasons.add("time_limit")
        errors.append("%s: %s" % (name, error))
    except (OSError, sippy.SippyError, ValueError) as error:
        errors.append("%s: %s" % (name, gcs.sanitize_process_output(str(error))))
    return default


def census_window(release, combinations, lower, upper, allowance, budget, errors):
    """Merge exact Sippy queries and keep the newest distinct runs within one allocation."""
    rows = []
    truncated = False
    for variants in combinations:
        if not budget.remaining():
            budget.reasons.add("time_limit")
            break
        partial_rows = []
        batch, clipped = stage(
            budget, errors, "Sippy run census", sippy.fetch_runs_in_window, release, variants,
            lower - timedelta(microseconds=1), max_runs=allowance, until=upper,
            partial_rows=partial_rows, confirm_truncation=True, default=(partial_rows, False))
        by_id = {str(row["prow_id"]): row for row in rows}
        for row in batch:
            by_id.setdefault(str(row["prow_id"]), row)
        rows = sorted(by_id.values(), key=lambda row: sippy.parse_timestamp(row.get("timestamp")), reverse=True)
        truncated = truncated or clipped or len(rows) > allowance
        del rows[allowance:]
    return rows, truncated


def collect_runs(episode, combinations, onset, budget, errors, now):
    """Reserve runs for both sides and the onset itself, using one run ledger."""
    start, end = onset
    radius = handoff.CENSUS_RADIUS
    ranges = ((start - radius, start), (start, end), (end, min(end + radius, now)))
    census = (ranges[0][0], max(end, ranges[-1][1]))
    empty_dimensions = [field for field in handoff.SERIES_DIMENSIONS if episode[field] == ""]
    if empty_dimensions:
        errors.append("Sippy run census: empty scan dimensions prevent exact matching (%s)" %
                      ", ".join(empty_dimensions))
        return [], census
    # Unused capacity can flow to the next region. With two slots, keep the
    # before and after observations; with one slot, prefer the after region.
    seats = ((budget.max_runs + 1) // 3, budget.max_runs // 3)
    rows = {}
    free = 0
    charged = 0
    for index, (lower, upper) in enumerate(ranges):
        if not budget.remaining():
            budget.reasons.add("time_limit")
            break
        if upper <= lower:
            continue
        allowance = seats[index] + free if index < 2 else budget.max_runs - charged
        if not allowance:
            budget.reasons.add("run_limit")
            continue
        batch, truncated = census_window(episode["Release"], combinations, lower, upper, allowance, budget, errors)
        skipped = 0
        skipped_ids = []
        for row in batch:
            pid, job = str(row.get("prow_id", "")), row.get("job")
            valid_id = BUILD_ID.fullmatch(pid)
            if (len(rows) < budget.max_runs and valid_id and
                    isinstance(job, str) and SAFE_JOB.fullmatch(job) and
                    lower <= sippy.parse_timestamp(row.get("timestamp")) < upper):
                rows[pid] = row
            else:
                skipped += 1
                if valid_id and len(pid) <= MAX_PROW_ID_DIGITS and len(skipped_ids) < MAX_SKIPPED_IDS:
                    skipped_ids.append(pid)
        free = allowance - len(batch)
        charged += len(batch)
        if truncated:
            budget.reasons.add("run_limit")
        if skipped:
            detail = " (Prow IDs, up to %d: %s)" % (MAX_SKIPPED_IDS, ", ".join(skipped_ids)) if skipped_ids else ""
            errors.append("Sippy run census: skipped %d malformed or out-of-window run record(s)%s" %
                          (skipped, detail))
    return list(rows.values()), census


def measure_runs(episode, rows, budget, errors, stages):
    """Measure the exact backend and classify MasterNodesUpdated on its rows only."""
    ids = [str(row["prow_id"]) for row in rows]

    def bounded_retry_sleep(seconds):
        try:
            budget.retry_sleep(seconds)
        except DeadlineReached:
            # Let the existing batch loop retain completed batches and count
            # unattempted IDs as lost when it tries them at the deadline.
            budget.reasons.add("time_limit")

    # Keep results in memory so untimed disruption cache I/O cannot stall the run.
    lookup, failed = sippy.fetch_disruption_data_with_failures(
        ids, max_wait=RATE_LIMIT_WAIT,
        sleep=bounded_retry_sleep, fetch_batch=budget.disruption_batch,
        on_rate_limit=lambda: budget.reasons.add("sippy_retry_wait_limit"))
    if failed:
        details = sorted(budget.sippy_errors | (budget.reasons - {"run_limit"}))
        errors.append("Sippy disruption lookup failed for %d run(s)%s" % (
            len(failed), " (%s)" % ", ".join(details) if details else ""))
    backend = episode["BackendName"]
    wanted = episode["MasterNodesUpdated"]
    failed_ids = set(failed)
    missing = 0
    mismatched = 0
    selected_rows = []
    selected = {}
    for row in rows:
        pid = str(row["prow_id"])
        entries = [e for e in lookup.get(pid, ()) if e.get("backend_name") == backend]
        values = {e.get("master_nodes_updated") for e in entries}
        if pid in failed_ids or wanted in values:
            selected_rows.append(row)
            selected[pid] = ([e for e in entries if e.get("master_nodes_updated") == wanted] +
                             [e for e in lookup.get(pid, ()) if e.get("backend_name") != backend])
        elif not values or values <= {None, ""}:
            missing += 1
        else:
            mismatched += 1
    # Known opposite-variant rows are expected exclusions, not missing data for verdicts.
    if missing:
        errors.append("%d run(s) had no exact backend measurement or no MasterNodesUpdated value" % missing)
    runs = stages.trend.build_runs(selected_rows, selected, [backend], failed=failed, exact=True)
    for run in runs:
        run["url"] = stages.cohorts.PROW_VIEW % (quote(run["job"], safe=""), quote(run["prow_id"], safe=""))
    return runs, missing + mismatched


def select_cohorts(stages, trend, runs, onset):
    """Return cohorts, their optional trend transition, and their UTC bounds."""
    start, end = onset
    transitions = [t for t in (trend or {}).get("transitions", ())
                   if start <= sippy.parse_timestamp(t["at"]) < end]
    try:
        _, transition = stages.cohorts.pick_transition(transitions)
    except stages.cohorts.CohortError:
        transition = None
    if transition:
        split = sippy.parse_timestamp(transition["at"])
        candidates = runs
        before_end = after_start = split
    else:
        # Avoid treating runs inside an uncertain onset window as baseline.
        split = start + (end - start) / 2
        candidates = [r for r in runs if not start <= sippy.parse_timestamp(r["timestamp"]) < end]
        before_end, after_start = start, end
    radius_days = stages.cohorts.DEFAULT_WINDOW_DAYS
    if not transition:
        # Keep seven days on either side of the entire uncertain interval.
        radius_days += (end - start).total_seconds() / (2 * 86400)
    cohorts = stages.cohorts.build_around(candidates, split, window_days=radius_days, allow_partial=True)
    radius = timedelta(days=radius_days)
    windows = {BEFORE: (split - radius, before_end), AFTER: (after_start, split + radius)}
    return cohorts, transition, windows


def analyze_run(stages, run, backend, runs_dir, errors):
    """Collect one Prow run and return its parsed evidence or None if excluded."""
    bid = run["prow_id"]
    artifacts = stages.download.process_run(run["job"], bid, str(runs_dir), gather=True)
    download_error = artifacts.get("error")
    if download_error:
        errors.append("run %s: excluded from comparison: %s" % (bid, download_error))
    for name in ("gather_error", "payload_warning"):
        if artifacts.get(name):
            errors.append("run %s: %s" % (bid, artifacts[name]))
    if not artifacts["timeline_files"]:
        return None
    items = stages.parse.load_items(artifacts["timeline_files"])
    if not items:
        errors.append("run %s: timeline has no events" % bid)
        return None
    evidence = stages.parse.analyze_timelines(items, [backend], window=0, exact=True)
    evidence["payloads"] = {"initial": artifacts["initial_payload"], "target": artifacts["target_payload"]}
    run["initial_payload"] = artifacts["initial_payload"]
    run["target_payload"] = artifacts["target_payload"]
    state.write_json_atomic(str(runs_dir / bid / "parsed.json"), evidence, indent=2)
    if download_error:
        return None
    if evidence["summary"]["network_liveness_status"] in ("degraded", "unreliable"):
        errors.append("run %s: excluded from comparison due to degraded liveness" % bid)
        return None
    if run["seconds"] > 0 and not evidence["disruptions"]:
        errors.append("run %s: Sippy reported disruption but no matching intervals were downloaded" % bid)
        return None
    return evidence


def analyze_cohorts(stages, cohorts, backend, runs_dir, budget, errors):
    parsed = {side: {} for side in SIDES}
    # Alternate sides so deadlines are less likely to leave only one side.
    for index in range(max(len(cohorts[side]) for side in SIDES)):
        for side in SIDES:
            if index >= len(cohorts[side]):
                continue
            if not budget.remaining():
                budget.reasons.add("time_limit")
                return parsed
            run = cohorts[side][index]
            evidence = stage(budget, errors, "run " + run["prow_id"], analyze_run,
                             stages, run, backend, runs_dir, errors)
            if evidence is not None:
                parsed[side][run["prow_id"]] = evidence
    return parsed


def component_for_signal(signal_name):
    """Return the triage component for a recognized comparison signal, or None."""
    """Suggest a routing category from a mechanism, never from the platform or backend."""
    return next((component for prefix, component in MECHANISMS.items()
                 if signal_name == prefix or signal_name.startswith(prefix + " (")), None)


def compare_evidence(stages, cohorts, parsed, rules):
    """Return the comparison matrix and corroborated mechanisms for specific jobs."""
    jobs = {side: {r["job"] for r in cohorts[side] if r["prow_id"] in parsed[side]} for side in SIDES}
    shared = jobs[BEFORE] & jobs[AFTER]
    matrix, _ = stages.compare.build_matrix(parsed)
    # Require repeatability on the same job. Pooling unequal job mixes can
    # otherwise turn a job-specific signal into a false before/after change.
    mechanisms = []
    for job in sorted(shared):
        same_job = {side: {r["prow_id"]: parsed[side][r["prow_id"]] for r in cohorts[side]
                           if r["job"] == job and r["prow_id"] in parsed[side]} for side in SIDES}
        if min(map(len, same_job.values())) < 2:
            continue
        stats = {side: stages.trend.summarize([r["seconds"] for r in cohorts[side]
                                              if r["prow_id"] in same_job[side]]) for side in SIDES}
        keys = {rule["percentile"].lower() for rule in rules}
        if not stages.trend.is_practical(stats[BEFORE], stats[AFTER]) or not any(
                stats[AFTER][key] > stats[BEFORE][key] for key in keys):
            continue
        comparison, _ = stages.compare.build_matrix(same_job)
        strengthened = {row["signal"] for row in comparison if row["suggested"] in ("new", "more in after")}
        for row in comparison:
            signal_name = row["signal"]
            component = component_for_signal(signal_name)
            if not component or signal_name not in strengthened or row[AFTER]["runs"] < 2:
                continue
            # The appearance of disruption can create overlap with an unchanged symptom.
            if row["kind"] == "rollout":
                context = signal_name.replace(" rollouts with disruption inside", " revision rollouts")
            else:
                context = signal_name.replace(" during disruption (", " (", 1)
            if context in strengthened:
                mechanisms.append({"signal": signal_name, "component": component,
                                   "job": job, BEFORE: row[BEFORE], AFTER: row[AFTER]})
    return matrix, mechanisms


def job_suspects(stages, aligned, images, arch, cache_dir, runs_dir, errors, job):
    """Shortlist component changes using one job's parsed runs."""
    releases = {side: [payloads.payload_tag(r["target_payload"]) for r in aligned[side]
                       if r.get("target_payload")] for side in SIDES}
    before = releases[BEFORE][-1] if releases[BEFORE] else None
    after = releases[AFTER][0] if releases[AFTER] else None
    suspects = []
    if before and after and before != after:
        seen = set()
        try:
            data, _ = stages.payload_prs.load_changelog(before, after, arch=arch, cache_dir=cache_dir)
            for component in stages.payload_prs.components(data, images):
                for pr in component["prs"]:
                    url = handoff.https_link(pr["url"], "github.com")
                    image = component["component"]
                    repo = component["repo"]
                    if url and (image, repo, url) not in seen:
                        seen.add((image, repo, url))
                        suspects.append(dict(component=image, repo=repo, summary=pr["title"] or url, url=url))
        except stages.payload_prs.ChangelogError as error:
            errors.append("change suspects for %s: %s" % (job, error))
    if suspects:
        return suspects
    comparable = {side: [r["prow_id"] for r in aligned[side]] for side in SIDES}
    dirs = {bid: str(runs_dir / bid) for side in SIDES for bid in comparable[side]}
    versions, notes = stages.compare.component_versions(comparable, dirs)
    if versions is None:
        errors.append("change suspects for %s: %s" % (job, " ".join(notes)))
        return suspects
    for component in versions:
        if component["label"] != "changed" or not images.intersection(component["tags"]):
            continue
        repo = component["repo"]
        if not component[BEFORE] or not component[AFTER]:
            missing = BEFORE if not component[BEFORE] else AFTER
            errors.append("change suspects for %s: no %s component commit evidence for %s" % (job, missing, repo))
            continue
        suspects.append(dict(component=repo, summary="Component commit differs between the parsed cohorts", url=None))
    return suspects


def find_suspects(stages, cohorts, parsed, mechanisms, arch, cache_dir, runs_dir, budget, errors):
    """Return the shortlist and its job/component-linked URLs for Jira matching."""
    components_by_job = {}
    for item in mechanisms:
        components_by_job.setdefault(item["job"], set()).add(item["component"])
    suspects = {}
    change_candidates = {}
    for job, components in components_by_job.items():
        images = {image for component in components for image in COMPONENT_IMAGES[component]}
        aligned = {side: [r for r in cohorts[side] if r["job"] == job and r["prow_id"] in parsed[side]]
                   for side in SIDES}
        matches = stage(budget, errors, "change suspects for %s" % job, job_suspects,
                        stages, aligned, images, arch, cache_dir, runs_dir, errors, job, default=[])
        for suspect in matches:
            repo = suspect.pop("repo", "")
            key = (suspect["url"], None if suspect["url"] else suspect["component"])
            suspects.setdefault(key, suspect)
            if suspect["url"]:
                for component in sorted(components):
                    if stages.payload_prs.component_matches(suspect["component"], repo, COMPONENT_IMAGES[component]):
                        url = suspect["url"]
                        change_candidates[(job, component, url)] = dict(job=job, component=component, url=url)
        if not budget.remaining():
            break
    return list(suspects.values()), list(change_candidates.values())


def read_jira_adapter(request, adapter):
    """Run the compatible read-only adapter, importing results through the local match validator."""
    try:
        process = run_in_process_group([str(adapter)], input=json.dumps(request), text=True,
                                       capture_output=True, discard_stderr=True)
    except OSError as error:
        raise jira_handoff.MatchError("read-only Jira adapter could not be started") from error
    except UnicodeError as error:
        raise jira_handoff.MatchError("read-only Jira adapter returned invalid text") from error
    if process.returncode != 0:
        raise jira_handoff.MatchError("read-only Jira adapter exited %d" % process.returncode)
    try:
        data = json.loads(process.stdout)
    except json.JSONDecodeError as error:
        raise jira_handoff.MatchError("read-only Jira adapter returned invalid JSON") from error
    return jira_handoff.parse_matches(data, request)


def percentile_deltas(episode, cohorts):
    """Return the matched scan rules and sampled-cohort differences in seconds."""
    before, after = ([run["seconds"] for run in cohorts[side]] for side in SIDES)
    deltas = {key: round(percentile(after, int(key[1:])) - percentile(before, int(key[1:])), 1)
              if before and after else None for key in handoff.PERCENTILES}
    return {"scan": episode["matched_rules"], "cohorts_seconds": deltas}


def verdict_for(episode, cohorts, transition, mechanisms, budget, errors):
    """Return the verdict supported by scan and cohort evidence alone."""
    if mechanisms:
        return "partially explained", ("The compared runs show a changed mechanism during the disruption. "
                                       "The triggering change is unconfirmed.")
    before, after = (cohorts["population"][side] for side in SIDES)
    shared = {run["job"] for run in cohorts[BEFORE]} & {run["job"] for run in cohorts[AFTER]}
    healthy = not errors and not budget.reasons and shared and min(before["n"], after["n"]) >= 5
    if (episode.get("within_historical_range") is True and episode["JobRuns"] >= 20
            and episode["Relevance"] >= 2 and healthy and not transition
            and all(after[p] <= before[p] for p in ("p50", "p95"))
            and all(delta <= 0 for delta in percentile_deltas(episode, cohorts)["cohorts_seconds"].values())):
        return "within historical range", ("The scan confirms the historical range, and the sampled "
                                           "runs show no percentile increase around the onset window.")
    return "unresolved", "The collected evidence does not establish what caused the reported increase."


def investigate(episode, onset, variants, combinations, stages, output, cache_dir, budget, jira_adapter=None):
    """Run W3 and retain the evidence and verdict reached before either ceiling."""
    errors = []
    now = datetime.now(timezone.utc)
    rows, census = collect_runs(episode, combinations, onset, budget, errors, now)
    runs, missing = measure_runs(episode, rows, budget, errors, stages)
    trend_series = {"release": episode["Release"]}
    trend = stage(budget, errors, "trend", stages.trend.analyze, trend_series, runs, *census,
                  stages.trend.choose_bucket((census[1] - census[0]).days), "run_limit" in budget.reasons)
    selection = stage(budget, errors, "cohort selection", select_cohorts, stages, trend, runs, onset)
    # Produce the partial summary from in-memory measurements even after the deadline.
    cohorts, transition, windows = selection or select_cohorts(stages, None, runs, onset)
    for side in SIDES:
        if not cohorts[side]:
            errors.append("No usable runs for the %s cohort" % side)
    parsed = analyze_cohorts(stages, cohorts, episode["BackendName"], output / "runs", budget, errors)
    matrix, mechanisms = stage(budget, errors, "cohort comparison", compare_evidence,
                               stages, cohorts, parsed, episode["matched_rules"], default=([], []))
    suspects, change_candidates = find_suspects(stages, cohorts, parsed, mechanisms, episode["Architecture"],
                                               cache_dir, output / "runs", budget, errors)
    for side in SIDES:
        for run in cohorts[side]:
            run["analyzed"] = run["prow_id"] in parsed[side]
    request = known_issues.build_queries(
        [episode["BackendName"]], keywords=sorted({m["signal"].split(" (", 1)[0] for m in mechanisms}),
        signals=sorted({key for key, component in (("ovs", "networking"), ("etcd", "etcd"))
                        if any(m["component"] == component for m in mechanisms)}))
    request["mechanisms"] = mechanisms
    request["suspects"] = suspects
    request["change_candidates"] = change_candidates
    request["episode"] = episode
    request["cohorts"] = {side: cohorts[side] for side in SIDES}
    state.write_json_atomic(str(output / QUERY_FILE), request, indent=2)
    if not budget.remaining():
        budget.reasons.add("time_limit")
    verdict, summary = verdict_for(episode, cohorts, transition, mechanisms, budget, errors)
    baseline = dict(verdict=verdict, summary=summary, errors=errors)

    jira, jira_errors = jira_handoff.unavailable(), []
    if jira_adapter:
        jira, coverage_errors = stage(budget, jira_errors, "Jira read", read_jira_adapter, request, jira_adapter,
                                      default=(jira, []))
        jira_errors.extend(coverage_errors)
    if not budget.remaining():
        budget.reasons.add("time_limit")

    components = {m["component"] for m in mechanisms}
    result = {
        "schema_version": 1,
        "budget_exhausted": bool(budget.reasons),
        "budget": {"max_runs": budget.max_runs, "sippy_disruption_attempts": budget.attempts,
                   "exhausted": sorted(budget.reasons)},
        "episode": episode,
        "percentile_deltas": percentile_deltas(episode, cohorts),
        "windows": {name: {"start": sippy.rfc3339(bounds[0]), "end": sippy.rfc3339(bounds[1])}
                    for name, bounds in dict(windows, onset=onset, census=census).items()},
        "transition": transition["at"] if transition else None,
        "sample_counts": {"scan": episode["JobRuns"], "scanned": len(rows),
                          "missing_measurement_or_variant": missing,
                          "fetch_failed": sum(run["fetch_failed"] for run in runs),
                          "unreliable": sum(run["liveness_unreliable"] for run in runs),
                          **{side: {"available": cohorts["population"][side]["n"],
                                    "selected": len(cohorts[side]), "analyzed": len(parsed[side])}
                             for side in SIDES}},
        "cohorts": {side: cohorts[side] for side in SIDES},
        "representative_prow_links": {side: [r["url"] for r in cohorts[side] if r["analyzed"]] for side in SIDES},
        "suspects": suspects,
        "grafana_link": handoff.grafana_link(episode, onset, now),
        "suggested_component": next(iter(components)) if len(components) == 1 else None,
        "mechanisms": mechanisms,
    }
    jira_handoff.apply_matches(result, baseline, jira, jira_errors)
    notes = (trend or {}).get("caveats", []) + cohorts["notes"]
    finalization = dict(version=1, baseline=baseline,
                        evidence_digest=jira_handoff.evidence_digest(result, request, baseline, notes))
    state.write_json_atomic(str(output / INVESTIGATION_FILE),
                            {"episode": episode, "variants": variants, "trend": trend, "runs": runs,
                             "cohorts": cohorts, "comparison": matrix, "notes": notes,
                             "jira_finalization": finalization}, indent=2)
    return result, notes


def markdown_text(value):
    """Escape text supplied by the scan or artifacts for Markdown display."""
    return re.sub(r'([\\`*_{}\[\]()#+.!|<>])', r'\\\1', " ".join(str(value).split()))


def report(result, notes):
    """Render the Markdown report from the structured result and original notes."""
    episode = result["episode"]
    line = markdown_text
    out = ["# Disruption regression — %s (%s)" % (line(episode["BackendName"]), line(episode["Release"])),
           "", "**Verdict** %s" % result["verdict"], "", result["summary"], "",
           "[Scoped Grafana dashboard](<%s>)" % result["grafana_link"], "",
           "## Observation windows", ""]
    out += ["- %s — %s to %s" % (key, window["start"], window["end"])
            for key, window in result["windows"].items()]
    out += ["", "## Percentile deltas", ""]
    for entry in result["percentile_deltas"]["scan"]:
        percentile = entry["percentile"]
        sampled = result["percentile_deltas"]["cohorts_seconds"][percentile]
        out.append("- %s · %s · %s days — scan %gs, cohorts %s" %
                   (percentile, entry["baseline"], entry["lookback"], entry["delta_seconds"],
                    ("%gs" % sampled) if sampled is not None else "unavailable"))
    out += ["", "## Cohorts", "",
            "Scanned %d job runs. The scan reported %d samples." %
            (result["sample_counts"]["scanned"], result["sample_counts"]["scan"]), ""]
    missing = result["sample_counts"]["missing_measurement_or_variant"]
    if missing:
        out += ["%d runs lacked an exact backend measurement with the requested MasterNodesUpdated value." % missing,
                ""]
    for side in SIDES:
        counts = result["sample_counts"][side]
        out += ["### %s" % side.capitalize(), "",
                "%d analyzed / %d selected / %d eligible" %
                (counts["analyzed"], counts["selected"], counts["available"]), ""]
        out += ["- [%s](<%s>) — %gs%s" % (r["prow_id"], r["url"], r["seconds"],
                                         "" if r["analyzed"] else " (timeline analysis unavailable)")
                for r in result["cohorts"][side]]
        out.append("")
    out += ["## Mechanisms and change suspects", ""]
    out += ["- %s in %s (%d/%d after, %d/%d before)" %
            (line(m["signal"]), line(m["job"]), m[AFTER]["runs"], m[AFTER]["of"],
             m[BEFORE]["runs"], m[BEFORE]["of"]) for m in result["mechanisms"]]
    if not result["mechanisms"]:
        out.append("No changed mechanism was demonstrated in the available cohorts.")
    out += ["- %s %s" % (line(s["summary"]), "(<%s>)" % s["url"] if s["url"] else "")
            for s in result["suspects"]]
    if result["suggested_component"]:
        out += ["", "Suggested component for triage — %s (ownership unverified)." % result["suggested_component"]]
    out += ["", "## Known issues", "", "Jira search status — %s." % result["known_issues"]["status"]]
    for kind in ("demonstrated", "related"):
        out += ["- [%s](<%s>) · %s — %s" % (i["key"], i["url"], kind, line(i["evidence"]))
                for i in result["known_issues"][kind]]
    out += ["", "## Limits", ""]
    out += ["- Budget limit — %s" % line(reason) for reason in result["budget"]["exhausted"]]
    out += ["- " + line(note) for note in notes + result["errors"]]
    return "\n".join(out).rstrip() + "\n"


def write_outputs(output, result, notes):
    """Stage both renders before replacing either file."""
    report_path = output / REPORT_FILE
    with tempfile.TemporaryDirectory(dir=output) as directory:
        staged = Path(directory)
        (staged / REPORT_FILE).write_text(report(result, notes), encoding="utf-8")
        state.write_json_atomic(str(staged / RESULT_FILE), result, indent=2)
        previous_report = None
        keep_backup = False
        try:
            if report_path.exists():
                mode = report_path.stat().st_mode & 0o777
                with tempfile.NamedTemporaryFile(dir=output, prefix=".previous-report-", delete=False) as backup:
                    previous_report = Path(backup.name)
                    backup.write(report_path.read_bytes())
                previous_report.chmod(mode)
                (staged / REPORT_FILE).chmod(mode)
            os.replace(staged / REPORT_FILE, report_path)
            try:
                os.replace(staged / RESULT_FILE, output / RESULT_FILE)
            except OSError:
                if previous_report is None:
                    report_path.unlink()
                else:
                    try:
                        os.replace(previous_report, report_path)
                    except OSError as error:
                        keep_backup = True
                        raise OSError("could not restore the previous report. Move %s to %s before retrying" %
                                      (previous_report, report_path)) from error
                raise
        finally:
            if previous_report is not None and not keep_backup:
                previous_report.unlink(missing_ok=True)


def investigate_from_args(args, parser):
    """Validate investigation arguments before creating files or calling the stages."""
    try:
        with args.episode.open() as src:
            episode, onset, variants = handoff.load_episode(json.load(src))
        combinations = [dict(variants, **overrides) for overrides in sippy.variant_overrides(variants)]
        stages = load_stages(args.skills_dir or HERE.parent)
        budget = Budget(args.time_limit_seconds, args.max_runs)
        output = args.output_dir.resolve()
        adapter = args.jira_adapter.resolve() if args.jira_adapter else None
        if any((output / name).exists() for name in (RESULT_FILE, REPORT_FILE, INVESTIGATION_FILE, QUERY_FILE)):
            raise ValueError("output directory already contains an investigation; choose a new directory")
    except (OSError, ValueError, OverflowError, sippy.SippyError) as error:
        parser.error(str(error))
    (output / "runs").mkdir(parents=True)
    cache_dir = args.cache_dir or Path(".work/disruption-analysis/cache")
    result, notes = investigate(episode, onset, variants, combinations, stages, output, cache_dir, budget, adapter)
    return output, result, notes


def main(argv=None):
    """Run an investigation or finalize saved results with local Jira matches."""
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--episode", type=Path, help="Sippy Series or normalized V5 handoff JSON")
    mode.add_argument("--finalize", type=Path, help="Existing output directory to update with local Jira matches")
    parser.add_argument("--jira-matches", type=Path, help="Caller-supplied JSON matches for --finalize")
    parser.add_argument("--output-dir", type=Path, help="Directory for this investigation")
    parser.add_argument("--time-limit-seconds", type=float)
    parser.add_argument("--max-runs", type=int, help="Maximum distinct Prow runs across all stages")
    parser.add_argument("--cache-dir", type=Path, help="Cache directory for payload changelogs")
    parser.add_argument("--skills-dir", type=Path, help="Root of the installed disruption skills")
    parser.add_argument("--jira-adapter", type=Path, help="Optional executable providing read-only Jira search")
    args = parser.parse_args(argv)
    required = ("output_dir", "time_limit_seconds", "max_runs")
    if args.finalize is not None:
        if args.jira_matches is None or any(getattr(args, key) is not None
                                            for key in (*required, "cache_dir", "skills_dir", "jira_adapter")):
            parser.error("--finalize requires --jira-matches and takes no investigation options")
        try:
            output = args.finalize.resolve()
            result, notes = jira_handoff.prepare_finalization(output, args.jira_matches)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    else:
        if args.jira_matches is not None:
            parser.error("--jira-matches requires --finalize")
        missing = ["--" + option.replace("_", "-") for option in required if getattr(args, option) is None]
        if missing:
            parser.error("--episode requires " + ", ".join(missing))
    try:
        if args.finalize is None:
            output, result, notes = investigate_from_args(args, parser)
        write_outputs(output, result, notes)
    except OSError as error:
        print("Cannot write investigation output: %s" % error, file=sys.stderr)
        return 1
    print(output / RESULT_FILE)
    return 0


if __name__ == "__main__":
    sys.exit(main())

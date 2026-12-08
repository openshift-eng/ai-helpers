"""Offline integration tests for the unattended W3 entry and its contract."""

import copy
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from jsonschema import Draft202012Validator, FormatChecker, ValidationError

import unattended as w3
from disruption_common.series import DISRUPTION_DASHBOARD_URL, parse_grafana_url

SCHEMA_PATH = Path(__file__).parent / "references" / "result.schema.json"
BACKEND = "openshift-api-http2-service-network-reused-connections"
JOB = "periodic-ci-test-5.0-e2e-azure-ovn"
SIGNAL = "OVSVswitchdLog during disruption (max poll ms)"
START = datetime(2026, 5, 9, tzinfo=timezone.utc)
OLD = "5.0.0-0.nightly-2026-05-08-100000"
NEW = "5.0.0-0.nightly-2026-05-10-100000"
SYNTHETIC_TRT_KEY = "TRT-900000001"
SYNTHETIC_OCPBUGS_KEY = "OCPBUGS-900000003"
SYNTHETIC_JIRA_LINK = f"https://redhat.atlassian.net/browse/{SYNTHETIC_TRT_KEY}"


@pytest.fixture
def episode():
    return {
        "episode_id": "offline-episode",
        "Release": "5.0",
        "BackendName": BACKEND,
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
        "matched_rules": [{"baseline": "prev_ga", "lookback": 7, "percentile": "P95", "delta_seconds": 6.2},
                          {"baseline": "14d", "lookback": 3, "percentile": "P75", "delta_seconds": 2.1}],
        "onset_window": {"start": "2026-05-09T00:00:00Z", "end": "2026-05-10T00:00:00Z"},
    }


@pytest.fixture
def scan_series():
    """A synthetic object with the serialized field names from Sippy's Series."""
    zeros = {"p50": 0, "p75": 0, "p95": 0}
    return {
        "rank": 1, "release": "5.0", "backend_name": BACKEND, "platform": "azure", "architecture": "amd64",
        "topology": "ha", "network": "ovn", "ip_mode": "ipv4", "upgrade_type": "micro",
        "master_nodes_updated": "Y", "feature_set": "default", "report_date": "2026-05-10",
        "relevance": 3, "job_runs": 32, "severity": 2.0,
        "matched_rules": [
            {"rule": "fixture-prev-ga", "baseline": "prev_ga", "lookback_days": 5, "percentile": "P95",
             "threshold_seconds": 3.0, "delta_seconds": 6.2, "hold_reports": 2, "placeholder": True},
            {"rule": "fixture-days-ago", "baseline": "days_ago", "lookback_days": 2, "percentile": "P75",
             "threshold_seconds": 1.0, "delta_seconds": 2.1, "hold_reports": 1},
        ],
        "deltas": [
            {"baseline": baseline, "lookback_days": days, "job_runs": 32, "current": zeros, "delta": zeros,
             "compare": {"release": release, "report_date": report_date, "lookback_days": 3,
                         "job_runs": 30, "values": zeros}}
            for baseline, days, release, report_date in
            (("prev_ga", 5, "4.22", "2026-04-01"), ("days_ago", 2, "5.0", "2026-04-30"))
        ],
        "ranges": [
            {"lookback_days": days, "percentile": percentile, "current": 5, "min": low, "max": high,
             "reports": reports, "within": within}
            for days, percentile, low, high, reports, within in
            ((5, "P95", 0, 10, 12, True), (2, "P75", None, None, 0, None), (5, "P75", 0, 10, 12, True))
        ],
    }


@pytest.fixture
def stages():
    return w3.load_stages(w3.HERE.parent)


def timestamp(offset):
    return w3.sippy.rfc3339(START + timedelta(hours=offset))


def assessment_rows(before=6, after=6):
    return [{"prow_id": str(1000 + n), "job": JOB, "timestamp": timestamp(offset)}
            for n, offset in enumerate([*range(-before, 0), *range(24, 24 + after)])]


def fake_census(rows, requests):
    def fetch(release, filters, limit):
        items = filters["items"]
        requests.append((release, items, limit))
        lower, upper = [item["value"] for item in items if item["columnField"] == "timestamp"]
        return sorted([row for row in rows if lower < row["timestamp"] < upper],
                      key=lambda row: row["timestamp"], reverse=True)[:limit]
    return fetch


def item(source, begin, end, keys, message):
    return {"source": source, "level": "Warning", "from": timestamp(begin), "to": timestamp(end),
            "locator": {"keys": keys}, "message": {"humanMessage": message}}


@pytest.fixture
def sources(episode, stages, monkeypatch):
    rows = assessment_rows()
    requests = []
    disruption = []
    monkeypatch.setattr(w3.sippy, "fetch_runs", fake_census(rows, requests))

    def fetch(ids, *, follow_redirects):
        assert follow_redirects is False
        disruption.append(ids[:])
        measured = []
        for build_id in ids:
            seconds = 12 if int(build_id) >= 1006 else 0
            for backend, value, updated in [(episode["BackendName"], seconds, "Y"),
                                             (episode["BackendName"], 200, "N"),
                                             (episode["BackendName"] + "-other", 99, "N")]:
                measured.append({"job_run_name": build_id, "backend_name": backend,
                                 "disruption_seconds": value, "master_nodes_updated": updated})
        return measured

    def artifacts(job, bid, runs_dir, gather):
        assert job == JOB and gather
        after = int(bid) >= 1006
        directory = Path(runs_dir) / bid
        directory.mkdir()
        timeline = directory / "timeline.json"
        events = [item("Disruption", 1, 2, {"backend-disruption-name": BACKEND + "-other"}, "EOF")]
        if after:
            events += [item("Disruption", 1, 2, {"backend-disruption-name": BACKEND}, "EOF"),
                       item("OVSVswitchdLog", 1, 2, {"node": "node-a"},
                            "Unreasonably long 1200ms poll interval (0ms user, 0ms system)")]
        timeline.write_text(json.dumps(events))
        return {"timeline_files": [str(timeline)], "initial_payload": OLD, "target_payload": NEW if after else OLD}

    def changelog(before, after, *, arch, cache_dir):
        assert (before, after, arch) == (OLD, NEW, "amd64")
        return {"changeLogJson": {"updatedImages": [{"name": "ovn-kubernetes", "commits": [
            {"subject": "OVS change", "pullURL": "https://github.com/example/ovn-kubernetes/pull/1"}]}]}}, None

    monkeypatch.setattr(w3.sippy, "fetch_disruption_batch", fetch)
    monkeypatch.setattr(stages.download, "process_run", artifacts)
    monkeypatch.setattr(stages.payload_prs, "load_changelog", changelog)
    return rows, requests, disruption


def run_cli(episode, tmp_path, *, max_runs=60, seconds=5, adapter=None):
    path = tmp_path / "episode.json"
    path.write_text(json.dumps(episode))
    output = tmp_path / "output"
    args = ["--episode", str(path), "--output-dir", str(output), "--time-limit-seconds", str(seconds),
            "--max-runs", str(max_runs), "--cache-dir", str(tmp_path / "cache")]
    if adapter:
        args += ["--jira-adapter", str(adapter)]
    assert w3.main(args) == 0
    return json.loads((output / "result.json").read_text()), (output / "report.md").read_text()


def validate(result):
    schema = json.loads(SCHEMA_PATH.read_text())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(result)


def test_success_compiles_evidence_without_prompts(episode, sources, tmp_path, capsys):
    rows, requests, disruption = sources
    adapter = tmp_path / "jira-read-fixture"
    adapter.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "request = json.load(sys.stdin)\n"
        "signal = request['mechanisms'][0]['signal']\n"
        "assert request['queries'] and request['suspects']\n"
        "json.dump({'complete': True, 'matches': ["
        f"{{'key': {SYNTHETIC_TRT_KEY!r}, 'classification': 'demonstrated', 'signal': signal, "
        "'evidence': 'Same signature and payload edge', 'accounts_for_change': True, "
        "'suspect_url': request['suspects'][0]['url']}, "
        f"{{'key': {SYNTHETIC_OCPBUGS_KEY!r}, 'classification': 'demonstrated', 'signal': 'different', "
        "'evidence': 'Same probe', 'accounts_for_change': True}]}, sys.stdout)\n")
    adapter.chmod(0o700)

    result, report = run_cli(episode, tmp_path, adapter=adapter)
    validate(result)
    assert capsys.readouterr().out.strip() == str(tmp_path / "output" / "result.json")
    assert result["verdict"] == "explained"
    assert result["budget_exhausted"] is False
    assert result["episode"]["episode_id"] == episode["episode_id"]
    assert result["windows"]["onset"] == episode["onset_window"]
    assert len(disruption) == 1 and len(disruption[0]) == len(rows)
    variants = {item["value"] for _, items, _ in requests for item in items if item["columnField"] == "variants"}
    assert variants == {"Architecture:amd64", "FeatureSet:default", "Network:ovn", "NetworkStack:ipv4",
                        "Platform:azure", "Topology:ha", "Upgrade:micro"}
    assert result["percentile_deltas"]["cohorts_seconds"] == {"P50": 12, "P75": 12, "P95": 12}
    assert len(result["representative_prow_links"]["after"]) == 5
    assert result["suggested_component"] == "networking"
    assert result["mechanisms"][0]["signal"] == SIGNAL
    assert result["suspects"][0]["url"] == "https://github.com/example/ovn-kubernetes/pull/1"
    assert result["jira_link"] == SYNTHETIC_JIRA_LINK
    assert result["known_issues"]["related"][0]["key"] == SYNTHETIC_OCPBUGS_KEY
    assert result["known_issues"]["related"][0]["accounts_for_change"] is False
    assert "disruption-checkpoint" not in report


def test_partial_run_budget_keeps_best_evidence(episode, stages, sources, monkeypatch, tmp_path):
    source = stages.download.process_run

    def missing_one(job, bid, runs_dir, gather):
        if bid == "1010":
            return {"timeline_files": [], "error": "fixture download failure"}
        return source(job, bid, runs_dir, gather)

    monkeypatch.setattr(stages.download, "process_run", missing_one)
    result, _ = run_cli(episode, tmp_path, max_runs=9)
    validate(result)
    assert result["verdict"] == "partially explained"
    assert result["budget_exhausted"] and result["budget"]["exhausted"] == ["run_limit"]
    assert result["sample_counts"]["scanned"] == 9
    assert len({bid for batch in sources[2] for bid in batch}) == 9
    assert any("fixture download failure" in error for error in result["errors"])
    assert len(result["cohorts"]["after"]) > len(result["representative_prow_links"]["after"])
    assert result["known_issues"]["status"] == "unavailable"
    assert "jira_link" not in result


def test_partial_artifact_error_is_logged_once(episode, stages, sources, monkeypatch, tmp_path):
    process_run = stages.download.process_run

    def partial(job, bid, runs_dir, gather):
        artifacts = process_run(job, bid, runs_dir, gather)
        if bid == "1006":
            artifacts["error"] = "fixture download incomplete"
        return artifacts

    monkeypatch.setattr(stages.download, "process_run", partial)
    result, _ = run_cli(episode, tmp_path)
    assert [error for error in result["errors"] if error.startswith("run 1006:")] == [
        "run 1006: excluded from comparison: fixture download incomplete"]
    assert (tmp_path / "output" / "runs" / "1006" / "parsed.json").is_file()
    assert all(not run["analyzed"] for run in result["cohorts"]["after"] if run["prow_id"] == "1006")


@pytest.mark.parametrize("error_type", [TypeError, KeyError, AttributeError, RuntimeError])
def test_stage_does_not_turn_programming_errors_into_operational_failures(error_type):
    errors = []

    def broken():
        raise error_type("fixture programming error")

    with pytest.raises(error_type):
        w3.stage(w3.Budget(5, 1), errors, "fixture", broken)
    assert errors == []


def test_wall_clock_interrupts_artifact_work(episode, stages, sources, monkeypatch, tmp_path):
    calls = []

    def blocked(*args, **kwargs):
        calls.append(args[1])
        time.sleep(5)
        pytest.fail("artifact operation continued after the deadline")

    monkeypatch.setattr(stages.download, "process_run", blocked)
    start = time.monotonic()
    result, _ = run_cli(episode, tmp_path, seconds=0.2)
    assert time.monotonic() - start < 3
    validate(result)
    assert len(calls) == 1
    assert result["budget"]["exhausted"] == ["time_limit"]
    assert result["verdict"] == "unresolved" and result["sample_counts"]["after"]["selected"] == 5


@pytest.mark.parametrize("failure_call", [2, 3], ids=["tie", "next-page"])
def test_census_keeps_completed_page_on_failure(episode, monkeypatch, failure_call):
    episode, onset, variants = w3.handoff.load_episode(episode)
    before = [{"prow_id": str(i + 1), "job": JOB, "timestamp": w3.sippy.rfc3339(START - timedelta(minutes=i + 1))}
              for i in range(500)]
    after = assessment_rows(before=0, after=5)
    fetch = fake_census(before + after, [])
    calls = 0

    def fail_later(*args):
        nonlocal calls
        calls += 1
        if calls == failure_call:
            raise w3.sippy.SippyError("fixture census failure")
        return fetch(*args)

    monkeypatch.setattr(w3.sippy, "fetch_runs", fail_later)
    errors = []
    rows, _ = w3.collect_runs(episode, [variants], onset, w3.Budget(5, 1800), errors, START + timedelta(days=5))
    assert {row["prow_id"] for row in rows} == {row["prow_id"] for row in before + after}
    assert errors == ["Sippy run census: fixture census failure"]


@pytest.mark.parametrize("before_count", [100, 101], ids=["full", "overflow"])
def test_census_confirms_regional_truncation(episode, monkeypatch, before_count):
    episode, onset, variants = w3.handoff.load_episode(episode)
    before = [{"prow_id": str(i + 1), "job": JOB, "timestamp": w3.sippy.rfc3339(START - timedelta(minutes=i + 1))}
              for i in range(before_count)]
    after = assessment_rows(before=0, after=5)
    monkeypatch.setattr(w3.sippy, "fetch_runs", fake_census(before + after, []))
    budget = w3.Budget(5, 300)
    errors = []
    rows, _ = w3.collect_runs(episode, [variants], onset, budget, errors, START + timedelta(days=5))
    assert {row["prow_id"] for row in rows} == {row["prow_id"] for row in before[:100] + after}
    assert budget.reasons == ({"run_limit"} if before_count > 100 else set())
    assert not errors


@pytest.mark.parametrize("limit,expected", [(1, {"1007"}), (2, {"1001", "1007"}), (3, {"1001", "900", "1007"})])
def test_census_small_budgets_reserve_observations(episode, monkeypatch, limit, expected):
    normalized, onset, variants = w3.handoff.load_episode(episode)
    rows = assessment_rows(before=2, after=6)
    rows.append({"prow_id": "900", "job": JOB, "timestamp": timestamp(12)})
    monkeypatch.setattr(w3.sippy, "fetch_runs", fake_census(rows, []))
    found, _ = w3.collect_runs(normalized, [variants], onset, w3.Budget(5, limit), [], START + timedelta(days=5))
    assert {row["prow_id"] for row in found} == expected


def test_census_diagnostics_count_all_skips_and_bound_prow_id_examples(episode, monkeypatch):
    normalized, onset, variants = w3.handoff.load_episode(episode)
    rows = [{"prow_id": pid, "job": "invalid job", "timestamp": timestamp(-i)}
            for i, pid in enumerate(("fixture unexpected data", "7" * 200, *map(str, range(900, 907))), 1)]
    monkeypatch.setattr(w3.sippy, "fetch_runs", fake_census(rows, []))
    errors = []
    found, _ = w3.collect_runs(normalized, [variants], onset, w3.Budget(5, 60), errors, START + timedelta(days=5))
    assert not found
    assert errors == ["Sippy run census: skipped 9 malformed or out-of-window run record(s)"
                      " (Prow IDs, up to 5: 900, 901, 902, 903, 904)"]


def test_measurements_bypass_disk_cache_and_keep_good_batch(episode, stages, sources, monkeypatch, tmp_path):
    def empty_cache(path):
        assert path is None
        return {}

    def unexpected_write(*args):
        pytest.fail("unattended measurement attempted to write the cache")

    monkeypatch.setattr(w3.sippy, "_load_cache", empty_cache)
    monkeypatch.setattr(w3.sippy, "_save_cache", unexpected_write)
    monkeypatch.setattr(w3.sippy, "DISRUPTION_BATCH_SIZE", 6)
    fetch = w3.sippy.fetch_disruption_batch

    def fail_after(ids, *, follow_redirects):
        if all(int(bid) >= 1006 for bid in ids):
            raise w3.sippy.SippyError("fixture measurement failure")
        return fetch(ids, follow_redirects=follow_redirects)

    monkeypatch.setattr(w3.sippy, "fetch_disruption_batch", fail_after)
    result, _ = run_cli(episode, tmp_path)
    validate(result)
    assert result["budget"]["sippy_disruption_attempts"] == 2
    assert result["sample_counts"]["fetch_failed"] == 6
    assert result["sample_counts"]["before"]["available"] == 6


def test_trend_deadline_keeps_measured_cohorts(episode, stages, sources, monkeypatch, tmp_path):
    episode, onset, variants = w3.handoff.load_episode(episode)
    budget = w3.Budget(5, 60)

    def expire(*args):
        budget.deadline = 0
        budget.expire()

    def unexpected_read(*args, **kwargs):
        pytest.fail("external read attempted after the trend deadline")

    monkeypatch.setattr(stages.trend, "analyze", expire)
    monkeypatch.setattr(stages.download, "process_run", unexpected_read)
    monkeypatch.setattr(stages.payload_prs, "load_changelog", unexpected_read)
    monkeypatch.setattr(w3, "read_jira_adapter", unexpected_read)
    result, _ = w3.investigate(episode, onset, variants, [variants], stages, tmp_path, None, budget,
                              jira_adapter=Path("fixture"))
    validate(result)
    assert result["budget"]["exhausted"] == ["time_limit"]
    assert result["percentile_deltas"]["cohorts_seconds"] == {"P50": 12, "P75": 12, "P95": 12}
    for side in ("before", "after"):
        assert result["sample_counts"][side] == {"available": 6, "selected": 5, "analyzed": 0}


def test_three_investigations_count_splits_rate_limit_and_batches(episode, stages, monkeypatch, tmp_path):
    monkeypatch.setattr(w3.sippy, "fetch_runs", fake_census(assessment_rows(), []))
    monkeypatch.setattr(stages.download, "process_run", lambda *args, **kwargs: {
        "timeline_files": [], "error": "quota fixture has no timelines"})
    calls = []
    calls_per_run = []
    monkeypatch.setattr(w3.sippy, "DISRUPTION_BATCH_SIZE", 4)
    monkeypatch.setattr(w3.time, "sleep", lambda _: None)

    def request(url, what, *, follow_redirects):
        assert what == "Sippy disruption API" and not follow_redirects
        ids = parse_qs(urlsplit(url).query)["job_run_names"][0].split(",")
        calls.append(ids)
        if len(ids) > 1:
            raise w3.sippy.SippyError("fixture split", status=414)
        if len(calls) % w3.MAX_DISRUPTION_ATTEMPTS == 3:
            raise w3.sippy.SippyError("fixture retry", status=429, retry_after=1)
        return {"rows": [{"job_run_name": ids[0], "backend_name": BACKEND, "disruption_seconds": 0,
                          "master_nodes_updated": "Y"}]}

    monkeypatch.setattr(w3.sippy, "_get_json", request)
    for n in range(3):
        directory = tmp_path / str(n)
        directory.mkdir()
        result, _ = run_cli(episode, directory)
        validate(result)
        calls_per_run.append(result["budget"]["sippy_disruption_attempts"])
        assert result["budget"]["exhausted"] == ["sippy_request_limit"]
        assert result["sample_counts"]["fetch_failed"] > 0
    assert calls_per_run == [8, 8, 8]
    assert len(calls) == 24 < 25
    assert calls[2] == calls[3]


def test_retry_after_cannot_fit_deadline(episode, sources, monkeypatch, tmp_path):
    calls = []

    def rate_limited(ids, **kwargs):
        calls.append(ids)
        raise w3.sippy.SippyError("fixture retry", status=429, retry_after=10)

    monkeypatch.setattr(w3.sippy, "fetch_disruption_batch", rate_limited)
    result, _ = run_cli(episode, tmp_path, seconds=2)
    validate(result)
    assert len(calls) == 1
    assert result["budget"]["exhausted"] == ["time_limit"]
    assert result["sample_counts"]["fetch_failed"] == len(sources[0])


def test_missing_backend_or_master_update_is_not_history(episode, sources, monkeypatch, tmp_path):
    episode["within_historical_range"] = True
    episode["BackendName"] = "kube-api"
    episode["MasterNodesUpdated"] = "N"

    def wrong_rows(ids, **kwargs):
        return [{"job_run_name": bid, "backend_name": name, "disruption_seconds": 0,
                 "master_nodes_updated": value} for bid in ids
                for name, value in [("kube-api", "Y"), ("kube-api-new-connections", "N")]]

    monkeypatch.setattr(w3.sippy, "fetch_disruption_batch", wrong_rows)
    result, _ = run_cli(episode, tmp_path)
    validate(result)
    assert result["verdict"] == "unresolved"
    assert result["percentile_deltas"]["cohorts_seconds"] == {"P50": None, "P75": None, "P95": None}
    assert result["sample_counts"]["before"]["available"] == 0


def test_historical_range_requires_affirmative_scan_and_adequate_runs(episode, sources, monkeypatch, tmp_path):
    def stable(ids, **kwargs):
        return [{"job_run_name": bid, "backend_name": BACKEND, "disruption_seconds": 0,
                 "master_nodes_updated": "Y"} for bid in ids]

    monkeypatch.setattr(w3.sippy, "fetch_disruption_batch", stable)
    for n, asserted in enumerate((None, True)):
        case = tmp_path / str(n)
        case.mkdir()
        if asserted:
            episode["within_historical_range"] = asserted
        result, _ = run_cli(episode, case)
        validate(result)
        assert result["verdict"] == ("within historical range" if asserted else "unresolved")


def test_jira_timeout_preserves_historical_baseline(episode, sources, monkeypatch, tmp_path):
    episode["within_historical_range"] = True

    def stable(ids, **kwargs):
        return [dict(job_run_name=bid, backend_name=BACKEND, disruption_seconds=0,
                     master_nodes_updated="Y") for bid in ids]

    def timed_out(*args):
        w3.Budget.expire()

    monkeypatch.setattr(w3.sippy, "fetch_disruption_batch", stable)
    monkeypatch.setattr(w3, "read_jira_adapter", timed_out)
    result, _ = run_cli(episode, tmp_path, adapter=tmp_path / "fixture")
    validate(result)
    assert result["verdict"] == "within historical range"
    assert result["budget"]["exhausted"] == ["time_limit"]
    assert result["errors"] == ["Jira read: wall-clock time limit reached"]
    saved = json.loads((tmp_path / "output" / "investigation.json").read_text())
    assert saved["jira_finalization"]["baseline"]["verdict"] == "within historical range"


@pytest.mark.parametrize("bad_timeline", [
    None, {"items": {}}, [None],
    [{"from": "2026-05-10T00:00:00Z", "locator": {"keys": []}}],
    [dict(item("EtcdLeadership", 1, 2, {}, "fixture event"), to=42)],
    [dict(item("Disruption", 1, 2, {"backend-disruption-name": BACKEND}, "EOF"), to=None)],
    [item("Disruption", 1, 2, {"backend-disruption-name": BACKEND}, "EOF"),
     dict(item("CloudMetrics", 1, 2, {}, "fixture warning"), to=timestamp(2).removesuffix("Z"))],
])
def test_malformed_timeline_excludes_only_its_run(episode, stages, sources, monkeypatch, tmp_path, bad_timeline):
    process_run = stages.download.process_run

    def malformed(job, bid, runs_dir, gather):
        artifacts = process_run(job, bid, runs_dir, gather)
        if bid == "1006":
            Path(artifacts["timeline_files"][0]).write_text(json.dumps(bad_timeline))
        return artifacts

    monkeypatch.setattr(stages.download, "process_run", malformed)
    result, report = run_cli(episode, tmp_path)
    validate(result)
    after = {run["prow_id"]: run for run in result["cohorts"]["after"]}
    assert not after["1006"]["analyzed"]
    assert any(run["analyzed"] for run in after.values())
    assert any(error.startswith("run 1006:") and "timeline" in error for error in result["errors"])
    assert "timeline analysis unavailable" in report


def test_nonfinite_cloud_metrics_do_not_enter_saved_evidence(episode, stages, sources, monkeypatch, tmp_path):
    process_run = stages.download.process_run

    def with_metrics(job, bid, runs_dir, gather):
        artifacts = process_run(job, bid, runs_dir, gather)
        if bid == "1006":
            timeline = Path(artifacts["timeline_files"][0])
            items = json.loads(timeline.read_text())
            for value in ("inf", "-inf", "nan", "72.5"):
                items.append(item("CloudMetrics", 1, 2, {"node": "node-a"},
                                  "Average value of %s for metric fixture metric is over the threshold" % value))
            timeline.write_text(json.dumps(items))
        return artifacts

    def strict_json(path):
        return json.loads(path.read_text(), parse_constant=lambda value: pytest.fail("non-finite JSON: " + value))

    monkeypatch.setattr(stages.download, "process_run", with_metrics)
    run_cli(episode, tmp_path)
    output = tmp_path / "output"
    saved = strict_json(output / "runs" / "1006" / "parsed.json")
    for section in ("run_context", "concurrent_events"):
        assert saved[section]["CloudMetrics"]["metrics"] == {"fixture metric": {"count": 1, "max_value": 72.5}}
    strict_json(output / "investigation.json")


def test_grafana_uses_established_keys_and_escapes_values(episode):
    parsed, onset, variants = w3.handoff.load_episode(episode)
    now = START + timedelta(days=4)
    actual = urlsplit(w3.handoff.grafana_link(parsed, onset, now))
    assert actual._replace(query="").geturl() == DISRUPTION_DASHBOARD_URL
    query = parse_qs(actual.query)
    assert {k: v for k, v in query.items() if k not in ("from", "to")} == {
        "orgId": ["1"], "var-percentile": ["P95"], "var-lookback": ["7"], "var-platform": ["azure"],
        "var-backend": [BACKEND], "var-upgrade_type": ["micro"], "var-master_nodes_updated": ["Y"],
        "var-architectures": ["amd64"], "var-topologies": ["ha"], "var-networks": ["ovn"],
        "var-releases": ["5.0"],
    }
    parsed_link = parse_grafana_url(actual.geturl())
    assert parsed_link["backend"] == BACKEND and parsed_link["releases"] == episode["Release"]
    assert int(query["from"][0]) == int((onset[0] - timedelta(days=14)).timestamp() * 1000)
    assert int(query["to"][0]) == int(now.timestamp() * 1000)
    episode.update(BackendName="kube-api &%#+/()", Platform="a,b &c", OS="rhcos10")
    parsed, onset, variants = w3.handoff.load_episode(episode)
    query = parse_qs(urlsplit(w3.handoff.grafana_link(parsed, onset)).query)
    assert query["var-backend"] == [episode["BackendName"]] and query["var-platform"] == [episode["Platform"]]
    assert variants["Platform"] == "a,b &c" and "OS" not in variants
    assert "var-os" not in query
    assert "\\[" in w3.markdown_text("[injected](https://example.com)")


def test_report_date_lag_and_already_adjusted_onset(episode):
    _, explicit, _ = w3.handoff.load_episode(episode)
    assert explicit == w3.handoff.report_window(START + timedelta(days=1), 1)
    episode["onset_window"]["start"] = "2026-05-08T20:00:00-04:00"
    assert w3.handoff.load_episode(episode)[1] == explicit
    del episode["onset_window"]
    _, derived, _ = w3.handoff.load_episode(episode)
    assert derived == (datetime(2026, 5, 3, tzinfo=timezone.utc), explicit[1])


def test_grafana_rule_and_derived_window_are_order_independent(episode):
    del episode["onset_window"]
    episode["matched_rules"].append({"baseline": "14d", "lookback": 7, "percentile": "P50", "delta_seconds": 2.4})
    links = []
    for rules in (episode["matched_rules"], episode["matched_rules"][::-1]):
        parsed, onset, _ = w3.handoff.load_episode(dict(episode, matched_rules=rules))
        links.append(w3.handoff.grafana_link(parsed, onset, START + timedelta(days=30)))
    assert links[0] == links[1]
    query = parse_qs(urlsplit(links[0]).query)
    assert query["var-lookback"] == ["7"] and query["var-percentile"] == ["P95"]
    assert int(query["to"][0]) - int(query["from"][0]) == 35 * 86400 * 1000


def test_series_history_needs_each_matched_lookback_and_percentile(scan_series):
    parsed, _, _ = w3.handoff.load_episode(scan_series)
    assert parsed["within_historical_range"] is False
    scan_series["ranges"][1]["within"] = True
    assert w3.handoff.load_episode(scan_series)[0]["within_historical_range"] is True
    scan_series["ranges"].pop(1)
    assert w3.handoff.load_episode(scan_series)[0]["within_historical_range"] is False


@pytest.mark.parametrize("all_placeholders", [False, True])
@pytest.mark.parametrize("explicit", [False, True])
def test_onset_and_dashboard_prefer_non_placeholder_rules(scan_series, all_placeholders, explicit):
    if all_placeholders:
        scan_series["matched_rules"][1]["placeholder"] = True
    if explicit:
        scan_series["onset_window"] = {"start": "2026-05-08T20:00:00-04:00", "end": "2026-05-10T00:00:00Z"}
    days, percentile = (5, "P95") if all_placeholders else (2, "P75")
    links = []
    for rules in (scan_series["matched_rules"], scan_series["matched_rules"][::-1]):
        normalized, onset, _ = w3.handoff.load_episode(dict(scan_series, matched_rules=rules))
        assert normalized["matched_rules"] == [
            {("lookback" if key == "lookback_days" else key): value for key, value in rule.items()} for rule in rules]
        end = START + timedelta(days=1)
        assert onset == (end - timedelta(days=1 if explicit else days), end)
        url = w3.handoff.grafana_link(normalized, onset, end + timedelta(days=30))
        query = parse_qs(urlsplit(url).query)
        assert (query["var-lookback"], query["var-percentile"]) == ([str(days)], [percentile])
        assert int(query["from"][0]) == int((onset[0] - timedelta(days=14)).timestamp() * 1000)
        links.append(url)
    assert links[0] == links[1]


def test_series_accepts_large_representable_lookbacks(scan_series):
    scan_series["matched_rules"][1]["lookback_days"] = 120
    parsed, onset, _ = w3.handoff.load_episode(scan_series)
    assert onset[1] - onset[0] == timedelta(days=120)
    assert parsed["matched_rules"][1]["lookback"] == 120
    with pytest.raises(ValueError, match="explicit onset_window must span no more than 90 days"):
        w3.handoff.load_episode(dict(scan_series, onset_window={
            "start": onset[0].isoformat(), "end": onset[1].isoformat(),
        }))
    scan_series["matched_rules"][1]["lookback_days"] = 10**12
    with pytest.raises(ValueError, match="lookback_days cannot be represented"):
        w3.handoff.load_episode(scan_series)


def test_series_accepts_distinct_named_rules_with_same_coordinates(scan_series):
    scan_series["matched_rules"].append(dict(scan_series["matched_rules"][0], rule="fixture-another"))
    parsed, _, _ = w3.handoff.load_episode(scan_series)
    assert [rule["rule"] for rule in parsed["matched_rules"]] == [
        "fixture-prev-ga", "fixture-days-ago", "fixture-another"]


def test_analysis_uses_a_detected_transition_inside_onset(episode, stages):
    _, onset, _ = w3.handoff.load_episode(episode)
    rows = [{"prow_id": str(1000 + offset), "job": JOB, "timestamp": timestamp(offset)}
            for offset in range(-12, 36)]
    measurements = {row["prow_id"]: [{"backend_name": BACKEND, "disruption_seconds": 0 if offset < 12 else 12}]
                    for offset, row in zip(range(-12, 36), rows)}
    runs = stages.trend.build_runs(rows, measurements, [BACKEND], exact=True)
    trend = stages.trend.analyze({"release": episode["Release"]}, runs,
                                 START - timedelta(days=1), START + timedelta(days=2), "day", False)
    cohorts, transition, _ = w3.select_cohorts(stages, trend, runs, onset)
    assert transition["at"] == timestamp(12)
    assert all(r["timestamp"] < timestamp(12) for r in cohorts["before"])
    assert all(r["timestamp"] >= timestamp(12) for r in cohorts["after"])


def test_same_release_rule_accepts_no_episode_id_or_compare_release(episode):
    del episode["episode_id"], episode["compare_release"]
    episode["matched_rules"] = [episode["matched_rules"][1]]
    parsed, _, _ = w3.handoff.load_episode(episode)
    assert "episode_id" not in parsed and "compare_release" not in parsed


@pytest.mark.parametrize("field,value", [
    ("Release", "version 5.0"), ("BackendName", ""), ("JobRuns", True), ("Relevance", 14),
    ("ReportDate", "2026-02-30"), ("compare_release", None), ("matched_rules", []),
    ("onset_window", {"start": "2026-05-09", "end": "2026-05-10T00:00:00Z"}),
    ("onset_window", {"start": "2026-05-10T00:00:00Z", "end": "2026-05-09T00:00:00Z"}),
])
def test_invalid_handoff(episode, field, value):
    episode[field] = value
    with pytest.raises(ValueError):
        w3.handoff.load_episode(episode)


@pytest.mark.parametrize("signal_name,component", [
    (SIGNAL, "networking"), ("kube-apiserver rollouts with disruption inside", "apiserver"),
    ("KubeletLog during disruption (events)", "node"), ("PodLog during disruption (events)", "workloads"),
    ("EtcdLog during disruption (events)", "etcd"), ("CloudMetrics azure", None), ("kube-api", None),
])
def test_component_for_signal_maps_mechanisms_to_components(signal_name, component):
    assert w3.component_for_signal(signal_name) == component


@pytest.mark.parametrize("rollout", [False, True], ids=["ovs", "rollout"])
def test_new_overlap_with_unchanged_context_is_not_a_mechanism(episode, stages, rollout):
    cohorts = {side: [{"job": JOB, "prow_id": str(i), "seconds": seconds} for i in ids]
               for side, ids, seconds in (("before", (1, 2), 0), ("after", (3, 4), 12))}
    signal = "kube-apiserver rollouts with disruption inside" if rollout else SIGNAL
    parsed = {"before": {}, "after": {}}
    for side, runs in cohorts.items():
        for run in runs:
            overlap = side == "after"
            if rollout:
                evidence = {"revision_rollouts": [{"operator": "kube-apiserver",
                                                    "episode_indices": [0] if overlap else []}]}
            else:
                ovs = {"OVSVswitchdLog": {"max_poll_interval_ms": 1200}}
                evidence = {"run_context": ovs, "concurrent_events": ovs if overlap else {}}
            parsed[side][run["prow_id"]] = evidence

    matrix, mechanisms = w3.compare_evidence(stages, cohorts, parsed, episode["matched_rules"])
    assert next(row for row in matrix if row["signal"] == signal)["suggested"] == "new"
    assert mechanisms == []


@pytest.mark.parametrize("mode", ["changelog", "fallback", "one-sided"])
def test_suspects_use_job_aligned_images_and_two_sided_commits(stages, monkeypatch, tmp_path, mode):
    cohorts = {"before": [{"job": "job-a", "prow_id": "1", "target_payload": OLD},
                          {"job": "job-b", "prow_id": "2", "target_payload": OLD}],
               "after": [{"job": "job-b", "prow_id": "3", "target_payload": NEW},
                         {"job": "job-a", "prow_id": "4", "target_payload": OLD}]}
    parsed = {side: {r["prow_id"]: {} for r in runs} for side, runs in cohorts.items()}
    mechanisms = [{"job": "job-a", "component": "networking"}, {"job": "job-b", "component": "etcd"}]
    old_images = {"ovn-kubernetes": "old-ovn"}
    if mode != "one-sided":
        old_images["etcd"] = "old-etcd"
    for bid, commits in (("1", {"ovn-kubernetes": "old-ovn"}), ("2", old_images),
                         ("3", {"ovn-kubernetes": "new-ovn", "etcd": "new-etcd"}),
                         ("4", {"ovn-kubernetes": "old-ovn"})):
        path = tmp_path / bid / stages.compare.RELEASEINFO_PATH
        path.parent.mkdir(parents=True)
        tags = [{"name": name, "annotations": {"io.openshift.build.commit.id": commit}}
                for name, commit in commits.items()]
        path.write_text(json.dumps({"references": {"spec": {"tags": tags}}}))

    def changelog(before, after, *, arch, cache_dir):
        assert (before, after, arch) == (OLD, NEW, "amd64")
        updated = [{"name": name, "commits": [{"subject": "fixture change",
                    "pullURL": "https://github.com/example/fixture-%s/pull/1" % name}]}
                   for name in ("ovn-kubernetes", "etcd")] if mode == "changelog" else []
        return {"changeLogJson": {"updatedImages": updated}}, None

    monkeypatch.setattr(stages.payload_prs, "load_changelog", changelog)
    errors = []
    suspects, candidates = w3.find_suspects(stages, cohorts, parsed, mechanisms, "amd64", None, tmp_path,
                                           w3.Budget(5, 60), errors)
    if mode == "one-sided":
        assert suspects == []
        assert errors == ["change suspects for job-b: no before component commit evidence for etcd"]
    else:
        assert [suspect["component"] for suspect in suspects] == ["etcd"]
        assert bool(suspects[0]["url"]) == (mode == "changelog")
        assert not errors
    assert candidates == ([{"job": "job-b", "component": "etcd", "url": suspects[0]["url"]}]
                          if mode == "changelog" else [])


def test_one_pull_request_can_ground_multiple_changed_components(stages, monkeypatch, tmp_path):
    job = "fixture-job"
    cohorts = {"before": [{"job": job, "prow_id": "1", "target_payload": OLD}],
               "after": [{"job": job, "prow_id": "2", "target_payload": NEW}]}
    parsed = {side: {run["prow_id"]: {} for run in rows} for side, rows in cohorts.items()}
    mechanisms = [dict(job=job, component=component) for component in ("networking", "etcd")]
    url = "https://github.com/example/fixture-change/pull/1"
    changelog = {"changeLogJson": {"updatedImages": [
        dict(name=image, commits=[dict(subject="fixture change", pullURL=url)])
        for image in ("etcd", "ovn-kubernetes", "openvswitch")
    ]}}
    monkeypatch.setattr(stages.payload_prs, "load_changelog", lambda *args, **kwargs: (changelog, None))

    suspects, candidates = w3.find_suspects(stages, cohorts, parsed, mechanisms, "amd64", None, tmp_path,
                                           w3.Budget(5, 2), [])

    assert [suspect["url"] for suspect in suspects] == [url]
    assert candidates == [dict(job=job, component=component, url=url) for component in ("etcd", "networking")]


def test_repository_alias_grounds_only_its_job_and_component(stages, monkeypatch, tmp_path):
    cohorts = {side: [dict(job=job, prow_id=str(n + offset), target_payload=payload)
                      for n, job in enumerate(("job-a", "job-b"))]
               for side, offset, payload in (("before", 1, OLD), ("after", 3, NEW))}
    parsed = {side: {run["prow_id"]: {} for run in rows} for side, rows in cohorts.items()}
    mechanisms = [dict(job="job-a", component="networking", signal=SIGNAL),
                  dict(job="job-a", component="etcd", signal="fixture etcd signal"),
                  dict(job="job-b", component="etcd", signal="fixture etcd signal")]
    url = "https://github.com/example/ovn-kubernetes/pull/1"
    changelog = {"changeLogJson": {"updatedImages": [
        dict(name="network-image", path="https://github.com/example/ovn-kubernetes/tree/abc",
             commits=[dict(subject="fixture change", pullURL=url)])
    ]}}
    monkeypatch.setattr(stages.payload_prs, "load_changelog", lambda *args, **kwargs: (changelog, None))
    monkeypatch.setattr(stages.compare, "component_versions", lambda *args: ([], []))
    suspects, candidates = w3.find_suspects(stages, cohorts, parsed, mechanisms, "amd64", None, tmp_path,
                                           w3.Budget(5, 4), [])
    assert suspects == [dict(component="network-image", summary="fixture change", url=url)]
    assert candidates == [dict(job="job-a", component="networking", url=url)]
    request = dict(mechanisms=mechanisms, change_candidates=candidates)
    match = dict(key=SYNTHETIC_TRT_KEY, classification="demonstrated", suspect_url=url,
                 accounts_for_change=True)
    for mechanism, grounded in zip(mechanisms, (True, False, False)):
        jira, _ = w3.jira_handoff.parse_matches(dict(complete=True, matches=[
            dict(match, job=mechanism["job"], signal=mechanism["signal"])]), request)
        assert jira["demonstrated"][0]["accounts_for_change"] is grounded


@pytest.mark.parametrize("failure", ["deadline", "malformed", "invalid-title"])
def test_suspect_lookup_keeps_completed_job(stages, monkeypatch, tmp_path, failure):
    jobs = ("job-a", "job-b", "job-c")
    cohorts = {side: [{"job": job, "prow_id": str(offset + i), "target_payload": payload}
                      for i, job in enumerate(jobs)]
               for side, offset, payload in (("before", 1, OLD), ("after", 4, NEW))}
    parsed = {side: {run["prow_id"]: {} for run in runs} for side, runs in cohorts.items()}
    mechanisms = [{"job": job, "component": component}
                  for job, component in zip(jobs, ("networking", "etcd", "node"))]
    budget = w3.Budget(5, 60)
    calls = []
    pr_url = "https://github.com/example/fixture-ovn/pull/1"
    load_changelog = stages.payload_prs.load_changelog

    def changelog(before, after, *, arch, cache_dir):
        calls.append((before, after))
        if len(calls) == 2:
            if failure == "deadline":
                budget.deadline = 0
                budget.expire()
            if failure == "malformed":
                return load_changelog(before, after, arch=arch, fetch=lambda url: [None])
            return {"changeLogJson": {"updatedImages": [{"name": "etcd", "commits": [
                {"subject": 42, "pullURL": "https://github.com/example/fixture-etcd/pull/1"}]}]}}, None
        if len(calls) == 3:
            assert failure != "deadline", "changelog read attempted after deadline"
            return {"changeLogJson": {"updatedImages": []}}, None
        return {"changeLogJson": {"updatedImages": [{"name": "ovn-kubernetes",
                 "commits": [{"subject": "fixture change", "pullURL": pr_url}]}]}}, None

    monkeypatch.setattr(stages.payload_prs, "load_changelog", changelog)
    monkeypatch.setattr(stages.compare, "component_versions", lambda *args: ([], []))
    errors = []
    suspects, candidates = w3.find_suspects(stages, cohorts, parsed, mechanisms, "amd64", None, tmp_path, budget, errors)
    assert [suspect["url"] for suspect in suspects] == [pr_url]
    assert candidates == [{"job": "job-a", "component": "networking", "url": pr_url}]
    if failure == "deadline":
        assert calls == [(OLD, NEW), (OLD, NEW)]
        assert budget.reasons == {"time_limit"}
        assert errors == ["change suspects for job-b: wall-clock time limit reached"]
    else:
        assert calls == [(OLD, NEW)] * 3
        assert not budget.reasons
        detail = "response" if failure == "malformed" else "commit subject"
        assert errors == ["change suspects for job-b: unexpected changelog " + detail]


def test_schema_rejects_negative_counts_and_invalid_formats(episode, sources, tmp_path):
    result, _ = run_cli(episode, tmp_path)
    validate(result)
    invalid = copy.deepcopy(result)
    invalid["sample_counts"]["before"]["analyzed"] = -1
    schema = Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))
    assert not schema.is_valid(invalid)
    for field, value, format_name in (("transition", "yesterday", "date-time"),
                                      ("grafana_link", "https://example.com/not a URI", "uri")):
        with pytest.raises(ValidationError, match=f"is not a '{format_name}'"):
            validate(dict(result, **{field: value}))


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_finalization_preserves_previous_report_if_result_replace_fails(
        episode, sources, tmp_path, monkeypatch, capsys, rollback_fails):
    result, _ = run_cli(episode, tmp_path)
    output = tmp_path / "output"
    files = [output / "result.json", output / "report.md"]
    before = [path.read_bytes() for path in files]
    matches = tmp_path / "matches.json"
    matches.write_text(json.dumps({"complete": True, "matches": [
        {"key": SYNTHETIC_TRT_KEY, "classification": "demonstrated", "signal": SIGNAL,
         "accounts_for_change": True, "suspect_url": result["suspects"][0]["url"]}]}))
    replace = w3.os.replace

    def fail_result(source, destination):
        if destination == files[0]:
            raise OSError("fixture result swap failure")
        if rollback_fails and destination == files[1] and source.name != "report.md":
            raise OSError("fixture report restore failure")
        replace(source, destination)

    monkeypatch.setattr(w3.os, "replace", fail_result)
    assert w3.main(["--finalize", str(output), "--jira-matches", str(matches)]) == 1
    assert files[0].read_bytes() == before[0]
    diagnostic = capsys.readouterr().err
    assert "Cannot write investigation output" in diagnostic
    backup = list(output.glob(".previous-report-*"))
    if rollback_fails:
        previous, = backup
        assert previous.read_bytes() == before[1]
        assert str(previous) in diagnostic and str(files[1]) in diagnostic
        replace(previous, files[1])
    else:
        assert backup == []
    assert files[1].read_bytes() == before[1]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, *sys.argv[1:]]))

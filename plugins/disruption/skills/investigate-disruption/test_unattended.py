"""Offline integration tests for the unattended W3 entry and its contract."""

import ast
import copy
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from jsonschema import Draft202012Validator, FormatChecker

import unattended as w3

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

    monkeypatch.setattr(w3.sippy, "_fetch_disruption_batch", fetch)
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
        "'evidence': 'Same signature and payload edge', 'accounts_for_change': True}, "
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

    monkeypatch.setattr(w3.sippy, "_fetch_disruption_batch", rate_limited)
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

    monkeypatch.setattr(w3.sippy, "_fetch_disruption_batch", wrong_rows)
    result, _ = run_cli(episode, tmp_path)
    validate(result)
    assert result["verdict"] == "unresolved"
    assert result["percentile_deltas"]["cohorts_seconds"] == {"P50": None, "P75": None, "P95": None}
    assert result["sample_counts"]["before"]["available"] == 0


def test_historical_range_requires_affirmative_scan_and_adequate_runs(episode, sources, monkeypatch, tmp_path):
    def stable(ids, **kwargs):
        return [{"job_run_name": bid, "backend_name": BACKEND, "disruption_seconds": 0,
                 "master_nodes_updated": "Y"} for bid in ids]

    monkeypatch.setattr(w3.sippy, "_fetch_disruption_batch", stable)
    for n, asserted in enumerate((None, True)):
        case = tmp_path / str(n)
        case.mkdir()
        if asserted:
            episode["within_historical_range"] = asserted
        result, _ = run_cli(episode, case)
        validate(result)
        assert result["verdict"] == ("within historical range" if asserted else "unresolved")


def test_grafana_uses_public_fixture_keys_and_escapes_values(episode):
    parsed, onset, variants = w3.handoff.load_episode(episode)
    fixture = (w3.HERE.parent.parent / "tests/test_series.py").read_text()
    # Extract the public fixture without importing its test-only dependencies.
    tree = ast.parse(fixture)
    fixture_link = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "ALERT_LINK" for t in node.targets))
    expected = urlsplit(fixture_link)
    actual = urlsplit(w3.handoff.grafana_link(parsed, onset))
    assert (actual.netloc, actual.path) == (expected.netloc, expected.path)
    assert {k: v for k, v in parse_qs(actual.query).items() if k not in ("from", "to")} == parse_qs(expected.query)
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
def test_suggestions_follow_mechanism(signal_name, component):
    assert w3.component_for_signal(signal_name) == component


def test_schema_rejects_unstructured_result(episode, sources, tmp_path):
    result, _ = run_cli(episode, tmp_path)
    validate(result)
    invalid = copy.deepcopy(result)
    invalid["sample_counts"]["before"]["analyzed"] = -1
    schema = Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))
    assert not schema.is_valid(invalid)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, *sys.argv[1:]]))

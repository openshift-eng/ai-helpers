"""Exercise the documented CLI with mocked HTTP transport and fixture executables."""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from test_unattended import (
    BACKEND, JOB, NEW, OLD, SIGNAL, SYNTHETIC_JIRA_LINK, SYNTHETIC_TRT_KEY,
    assessment_rows, episode, item, scan_series, timestamp, validate,
)

CLI = Path(__file__).with_name("unattended.py").resolve()
SYNTHETIC_RELATED_TRT_KEY = "TRT-900000002"

# Patch the HTTP transport in the fresh CLI process. Unknown requests fail closed.
HTTP_FIXTURE = r"""
import io
import json
import os
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from urllib.request import OpenerDirector

root = Path(os.environ["W3_FIXTURE_DIR"])
mode = os.environ["W3_FIXTURE_MODE"]
data = json.loads((root / "data.json").read_text())
attempts = 0

def open_fixture(self, request, data_arg=None, timeout=None):
    global attempts
    url = request if isinstance(request, str) else request.full_url
    assert data_arg is None and (isinstance(request, str) or request.get_method() == "GET")
    url = urlsplit(url)
    query = parse_qs(url.query)
    with (root / "http.jsonl").open("a") as out:
        print(json.dumps([url.netloc, url.path, query]), file=out)
    if url.netloc == "sippy.dptools.openshift.org" and url.path == "/api/jobs/runs":
        filters = json.loads(query["filter"][0])
        items = filters["items"]
        assert query["release"] == ["5.0"] and query["sort"] == ["desc"]
        assert filters["linkOperator"] == "and"
        variants = [i for i in items if i["columnField"] == "variants"]
        assert all(i["operatorValue"] == "has entry" for i in variants)
        requested = {i["value"] for i in variants}
        if mode not in ("variant-selection", "census-failure"):
            assert requested == set(data["variants"])
        bounds = [i for i in items if i["columnField"] == "timestamp"]
        assert [i["operatorValue"] for i in bounds] == [">", "<"]
        assert len(items) == len(variants) + len(bounds)
        if mode == "census-failure" and "Platform:aws" in requested:
            raise HTTPError(url.geturl(), 503, "fixture census failure", {}, io.BytesIO(b"fixture"))
        lower, upper = [datetime.fromisoformat(i["value"]) for i in bounds]
        result = {"rows": [r for r in reversed(data["runs"])
                           if lower < datetime.fromisoformat(r["timestamp"]) < upper
                           and requested.issubset(r.get("variants", data["variants"]))][:int(query["limit"][0])]}
    elif url.netloc == "sippy.dptools.openshift.org" and url.path == "/api/jobs/runs/disruption":
        attempts += 1
        ids = query["job_run_names"][0].split(",")
        status = None
        if mode == "quota":
            status = 414 if len(ids) > 1 else 429 if attempts == 4 else None
        if mode == "throttled":
            status = 429
        if status:
            raise HTTPError(url.geturl(), status, "fixture",
                            {"Retry-After": "120" if mode == "throttled" else "1"}, io.BytesIO(b"fixture"))
        result = {"rows": [r for r in data["measurements"] if r["job_run_name"] in ids]}
    elif url.netloc == "amd64.ocp.releases.ci.openshift.org":
        old, new = data["payloads"]
        assert url.path == f"/api/v1/releasestream/5.0.0-0.nightly/release/{new}"
        assert query == {"from": [old]}
        result = data["changelog"]
    else:
        raise AssertionError(f"Unexpected read {url.geturl()}")
    return io.BytesIO(json.dumps(result).encode())

OpenerDirector.open = open_fixture
"""

PROCESS_FIXTURE = r"""
import json
import os
import signal
import subprocess
import sys
from pathlib import Path

root = Path(os.environ["W3_FIXTURE_DIR"])
mode = os.environ["W3_FIXTURE_MODE"]
data = json.loads((root / "data.json").read_text())

def block_with_child():
    child = subprocess.Popen([sys.executable, "-c", "import signal; signal.pause()"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    (root / "descendant.pid").write_text(str(child.pid))
    signal.pause()

if Path(sys.argv[0]).name == "jira-read":
    request = json.load(sys.stdin)
    assert request["queries"] and all(q["tool"] == "searchJiraIssuesUsingJql" for q in request["queries"])
    if mode == "jira-timeout":
        block_with_child()
    if mode.startswith("jira-bad-"):
        print("fixture raw adapter stderr", file=sys.stderr)
        if mode == "jira-bad-exit":
            sys.exit(7)
        if mode == "jira-bad-json":
            print("fixture malformed stdout")
        elif mode == "jira-bad-item":
            print('{"complete":true,"matches":[42]}')
        elif mode == "jira-bad-fields":
            print(json.dumps({"complete": True, "matches": [{
                "key": data["jira_keys"]["demonstrated"], "classification": "demonstrated",
                "accounts_for_change": "fixture malformed stdout",
            }]}))
        sys.exit(0)
    if mode == "no-credentials":
        print(json.dumps({"complete": False, "matches": [], "reason": "credentials_unavailable"}))
    else:
        signal_name = request["mechanisms"][0]["signal"]
        assert signal_name == data["mechanism"] and request["suspects"][0]["url"] == data["pr"]
        assert request["cohorts"]["before"][0]["target_payload"].endswith(data["payloads"][0])
        assert request["cohorts"]["after"][0]["target_payload"].endswith(data["payloads"][1])
        print(json.dumps({"complete": True, "matches": [
            {"key": data["jira_keys"]["demonstrated"], "classification": "demonstrated", "signal": signal_name,
             "evidence": "The fixture supplies a verified payload edge and repeated signature.",
             "accounts_for_change": True, "suspect_url": data["pr"]},
            {"key": data["jira_keys"]["related"], "classification": "related", "evidence": "Shares the probe."},
        ]}))
else:
    assert os.environ["CLOUDSDK_AUTH_DISABLE_CREDENTIALS"] == "true"
    assert sys.argv[1] == "storage" and sys.argv[2] in ("ls", "cp")
    action, src = sys.argv[2:4]
    prefix = f"gs://test-platform-results-public/logs/{data['job']}/"
    assert src.startswith(prefix)
    bid, path = src[len(prefix):].split("/", 1)
    with (root / "gcloud.jsonl").open("a") as out:
        print(json.dumps([bid, action, path]), file=out)
    if mode == "gcloud-timeout":
        block_with_child()
    if mode in ("quota", "throttled"):
        sys.exit("fixture: timeline artifacts unavailable")
    if action == "ls":
        assert path == "artifacts/**/e2e-timelines_spyglass_*.json"
        print(prefix + bid + "/artifacts/e2e-fixture/e2e-timelines_spyglass_1.json")
        sys.exit(0)
    assert sys.argv[5:] == ["--no-user-output-enabled"]
    if path == "prowjob.json":
        after = int(bid) >= 1006
        old, new = data["payloads"]
        contents = {"spec": {"pod_spec": {"containers": [{"args": ["--target=e2e-fixture"], "env": [
            {"name": "RELEASE_IMAGE_INITIAL", "value": f"registry.example/release:{old}"},
            {"name": "RELEASE_IMAGE_LATEST", "value": f"registry.example/release:{new if after else old}"},
        ]}]}}}
    elif path == "artifacts/e2e-fixture/e2e-timelines_spyglass_1.json":
        contents = data["timelines"]["after" if int(bid) >= 1006 else "before"]
    else:
        assert path.startswith("artifacts/e2e-fixture/gather-extra/artifacts/")
        assert Path(path).name in ("events.json", "configmaps.json", "releaseinfo.json", "clusterversion.json")
        contents = {"items": []}
    Path(sys.argv[4]).write_text(json.dumps(contents))
"""


@pytest.fixture
def invoke_cli(tmp_path, episode):
    root = tmp_path
    pr = "https://github.com/example/ovn-kubernetes/pull/1"
    rows = assessment_rows()
    timeline = item("Disruption", 1, 2, {"backend-disruption-name": BACKEND}, "EOF")
    unrelated = item("Disruption", 1, 2, {"backend-disruption-name": BACKEND + "-other"}, "EOF")
    ovs = item("OVSVswitchdLog", 1, 2, {"node": "node-a"}, "Unreasonably long 1200ms poll interval")
    (root / "data.json").write_text(json.dumps({
        "job": JOB, "runs": rows, "pr": pr, "mechanism": SIGNAL, "payloads": [OLD, NEW],
        "jira_keys": {"demonstrated": SYNTHETIC_TRT_KEY, "related": SYNTHETIC_RELATED_TRT_KEY},
        "variants": ["Platform:azure", "Architecture:amd64", "Topology:ha", "Network:ovn",
                     "NetworkStack:ipv4", "Upgrade:micro", "FeatureSet:default"],
        "measurements": [{"job_run_name": row["prow_id"], "backend_name": BACKEND,
                          "disruption_seconds": 12 if int(row["prow_id"]) >= 1006 else 0,
                          "master_nodes_updated": "Y"} for row in rows],
        "timelines": {"before": [unrelated], "after": [unrelated, timeline, ovs]},
        "changelog": {"changeLogJson": {
            "from": {"name": OLD}, "to": {"name": NEW}, "updatedImages": [
                {"name": "ovn-kubernetes", "commits": [{"subject": "OVS change", "pullURL": pr}]},
            ],
        }},
    }))
    (root / "wire_fixture.py").write_text(HTTP_FIXTURE)
    # Abort startup if fixture loading fails so no URL can reach a real endpoint.
    (root / "sitecustomize.py").write_text(
        "import os\nimport sys\ntry:\n    import wire_fixture\nexcept Exception as error:\n"
        "    print(error, file=sys.stderr, flush=True)\n    os._exit(99)\n")
    for name in ("gcloud", "jira-read"):
        command = root / name
        command.write_text("#!" + sys.executable + " -S\n" + PROCESS_FIXTURE)
        command.chmod(0o700)
    # Exercise the real batching loop with smaller batches only for the terminal 429 case.
    injection = root / "sitecustomize.py"
    with injection.open("a") as out:
        out.write("if os.environ['W3_FIXTURE_MODE'] == 'throttled':\n"
                  "    sys.path.insert(0, os.environ['W3_LIBRARY'])\n"
                  "    from disruption_common import sippy\n    sippy.DISRUPTION_BATCH_SIZE = 4\n")

    def run(mode, *, seconds=20, max_runs=60, jira=False, expected_exit=0):
        case = root / "episode.json"
        case.write_text(json.dumps(episode))
        args = [sys.executable, str(CLI), "--episode", str(case), "--output-dir", str(root / mode),
                "--time-limit-seconds", str(seconds), "--max-runs", str(max_runs),
                "--cache-dir", str(root / (mode + "-cache"))]
        if jira:
            args += ["--jira-adapter", str(root / "jira-read")]
        env = dict(os.environ, W3_FIXTURE_MODE=mode, W3_FIXTURE_DIR=str(root),
                   W3_LIBRARY=str(CLI.parents[2] / "scripts"), PYTHONPATH=str(root),
                   PATH=str(root) + os.pathsep + os.environ["PATH"])
        process = subprocess.run(args, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                 timeout=seconds + 5)
        assert process.returncode == expected_exit, process.stderr
        if expected_exit:
            return process
        output = Path(process.stdout.strip())
        assert output == root / mode / "result.json", process.stdout
        result = json.loads(output.read_text())
        validate(result)
        return result, output.parent

    return run


def test_documented_cli_reads_real_adapter_contracts(invoke_cli, tmp_path, episode):
    result, directory = invoke_cli("explained", jira=True, max_runs=9)
    assert result["verdict"] == "explained"
    assert result["budget"]["exhausted"] == ["run_limit"] and result["sample_counts"]["scanned"] == 9
    assert result["windows"]["onset"] == episode["onset_window"]
    assert all(r["timestamp"] < timestamp(0) for r in result["cohorts"]["before"])
    assert all(r["timestamp"] >= timestamp(24) for r in result["cohorts"]["after"])
    assert result["known_issues"]["demonstrated"][0]["accounts_for_change"]
    assert result["known_issues"]["related"][0]["key"] == SYNTHETIC_RELATED_TRT_KEY
    assert result["suspects"][0]["url"] == "https://github.com/example/ovn-kubernetes/pull/1"
    assert result["jira_link"] == SYNTHETIC_JIRA_LINK
    assert len(list(directory.glob("runs/*/parsed.json"))) == 8
    scanned = [json.loads(line) for line in (tmp_path / "http.jsonl").read_text().splitlines()]
    assert sum(path.endswith("/runs/disruption") for _, path, _ in scanned) == 1
    assert sum(path.startswith("/api/v1/releasestream/") for _, path, _ in scanned) == 1
    reads = [json.loads(line) for line in (tmp_path / "gcloud.jsonl").read_text().splitlines()]
    assert any(action == "ls" for _, action, _ in reads)
    assert any(path.endswith("/gather-extra/artifacts/releaseinfo.json") for _, _, path in reads)
    report = (directory / "report.md").read_text()
    assert "**Verdict** explained" in report and "disruption-checkpoint" not in report


def test_cli_returns_evidence_when_jira_credentials_are_unavailable(invoke_cli):
    result, _ = invoke_cli("no-credentials", jira=True)
    assert result["verdict"] == "partially explained"
    assert result["known_issues"]["status"] == "unavailable" and "jira_link" not in result
    assert "Jira read credentials unavailable" in result["errors"]
    assert result["suspects"]


@pytest.mark.parametrize("mode,message", [
    ("jira-bad-exit", "read-only Jira adapter exited 7"),
    ("jira-bad-json", "read-only Jira adapter returned invalid JSON"),
    ("jira-bad-item", "each Jira match must be an object"),
    ("jira-bad-fields", "Jira match accounts_for_change must be boolean"),
])
def test_cli_adapter_failures_retain_evidence_without_raw_diagnostics(invoke_cli, mode, message):
    result, directory = invoke_cli(mode, jira=True)
    assert result["verdict"] == "partially explained" and result["suspects"]
    assert result["known_issues"]["status"] == "unavailable"
    assert result["errors"] == ["Jira read: " + message]
    for name in ("result.json", "report.md"):
        assert "fixture raw adapter stderr" not in (directory / name).read_text()
        assert "fixture malformed stdout" not in (directory / name).read_text()


@pytest.mark.parametrize("explicit_onset", [False, True])
def test_documented_cli_accepts_serialized_sippy_series(invoke_cli, episode, scan_series, explicit_onset):
    explicit = episode["onset_window"]
    episode.clear()
    episode.update(scan_series)
    if explicit_onset:
        episode.update(episode_id="fixture-series", onset_window=explicit)
    result, _ = invoke_cli("go-series")
    normalized = result["episode"]
    assert normalized["BackendName"] == BACKEND and normalized["compare_release"] == "4.22"
    assert normalized["within_historical_range"] is False
    assert normalized.get("episode_id") == ("fixture-series" if explicit_onset else None)
    assert normalized["matched_rules"] == result["percentile_deltas"]["scan"] == [
        dict(baseline="prev_ga", lookback=5, percentile="P95", delta_seconds=6.2,
             rule="fixture-prev-ga", threshold_seconds=3.0, hold_reports=2, placeholder=True),
        dict(baseline="days_ago", lookback=2, percentile="P75", delta_seconds=2.1,
             rule="fixture-days-ago", threshold_seconds=1.0, hold_reports=1),
    ]
    onset = explicit if explicit_onset else {"start": "2026-05-08T00:00:00Z", "end": "2026-05-10T00:00:00Z"}
    assert result["windows"]["onset"] == onset
    query = parse_qs(urlsplit(result["grafana_link"]).query)
    assert (query["var-lookback"], query["var-percentile"]) == (["2"], ["P75"])
    start_ms = int(datetime.fromisoformat(onset["start"]).timestamp() * 1000)
    end_ms = int(datetime.fromisoformat(onset["end"]).timestamp() * 1000)
    assert int(query["from"][0]) == start_ms - int(timedelta(days=14).total_seconds() * 1000)
    assert int(query["to"][0]) > end_ms


def test_cli_preserves_empty_series_dimensions_without_broadening_census(invoke_cli, episode, scan_series, tmp_path):
    scan_series.update(ip_mode="", feature_set="", master_nodes_updated="")
    episode.clear()
    episode.update(scan_series)

    result, _ = invoke_cli("empty-series-dimensions")

    assert result["verdict"] == "unresolved"
    assert result["episode"]["IPMode"] == result["episode"]["FeatureSet"] == ""
    assert result["episode"]["MasterNodesUpdated"] == ""
    assert result["sample_counts"]["scanned"] == result["budget"]["sippy_disruption_attempts"] == 0
    assert "Sippy run census: empty scan dimensions prevent exact matching (IPMode, FeatureSet, MasterNodesUpdated)" in (
        result["errors"])
    assert not (tmp_path / "http.jsonl").exists() and not (tmp_path / "gcloud.jsonl").exists()


def offline_finalizer(tmp_path):
    """Invoke the real finalizer with transport and subprocess creation forbidden."""
    startup = tmp_path / "finalize-startup"
    startup.mkdir()
    (startup / "sitecustomize.py").write_text(
        "import socket, subprocess, urllib.request\n"
        "def unexpected(*args, **kwargs):\n"
        "    raise AssertionError('finalization attempted an external operation')\n"
        "def audit(event, args):\n"
        "    if event in ('socket.connect', 'subprocess.Popen', 'os.system'):\n"
        "        unexpected()\n"
        "import sys\n"
        "sys.addaudithook(audit)\n"
        "urllib.request.OpenerDirector.open = unexpected\n")

    def run(output, matches, expected_exit=0):
        env = dict(os.environ, PYTHONPATH=str(startup))
        result = subprocess.run([sys.executable, str(CLI), "--finalize", str(output), "--jira-matches", str(matches)],
                                env=env, capture_output=True, text=True, timeout=10)
        assert result.returncode == expected_exit, result.stderr
        if expected_exit:
            assert result.stdout == "" and "Traceback" not in result.stderr
        else:
            assert result.stdout.strip() == str(output / "result.json")
        return result

    return run


def test_cli_finalizes_local_matches_repeatably_without_external_reads(invoke_cli, tmp_path):
    first, directory = invoke_cli("skipped-jira", max_runs=9)
    assert first["known_issues"]["status"] == "unavailable" and first["verdict"] == "partially explained"
    assert "jira_link" not in first and first["budget"]["exhausted"] == ["run_limit"]
    request = json.loads((directory / "jira-queries.json").read_text())
    candidate, = request["change_candidates"]
    assert candidate["job"] == JOB and candidate["component"] == "networking"
    finalize = offline_finalizer(tmp_path)
    matches = tmp_path / "matches.json"
    raw_evidence = "fixture raw Jira text"
    match = dict(key=SYNTHETIC_TRT_KEY, classification="demonstrated", signal=SIGNAL, job=JOB,
                 evidence=raw_evidence, accounts_for_change=True)
    outputs = [directory / name for name in ("result.json", "report.md", "jira-queries.json", "investigation.json")]
    original = [path.read_bytes() for path in outputs]

    matches.write_text(json.dumps(dict(complete=True, matches=[match])))
    finalize(directory, matches)
    ungrounded = json.loads(outputs[0].read_text())
    assert ungrounded["verdict"] == "partially explained"
    assert ungrounded["known_issues"]["demonstrated"][0]["accounts_for_change"] is False
    unrelated_url = "https://github.com/example/fixture-ovn/pull/1"
    match["suspect_url"] = unrelated_url
    matches.write_text(json.dumps(dict(complete=True, matches=[match])))
    finalize(directory, matches)
    ungrounded = json.loads(outputs[0].read_text())
    assert ungrounded["verdict"] == "partially explained"
    assert ungrounded["known_issues"]["demonstrated"][0]["accounts_for_change"] is False
    match["suspect_url"] = candidate["url"]
    matches.write_text(json.dumps(dict(complete=True, matches=[match])))
    finalize(directory, matches)
    explained = json.loads(outputs[0].read_text())
    validate(explained)
    assert explained["verdict"] == "explained" and explained["jira_link"] == SYNTHETIC_JIRA_LINK
    assert explained["summary"].endswith("The investigation reached a budget limit.")
    assert "**Verdict** explained" in outputs[1].read_text()
    assert explained["summary"] in outputs[1].read_text()
    jira_fields = {"known_issues", "jira_link", "summary", "verdict", "errors"}
    assert all(explained[key] == first[key] for key in first if key not in jira_fields)
    finalized = [path.read_bytes() for path in outputs]
    assert finalized[2:] == original[2:]
    assert all(raw_evidence.encode() not in contents for contents in finalized)
    finalize(directory, matches)
    assert [path.read_bytes() for path in outputs] == finalized

    matches.write_text(json.dumps(dict(complete=False, matches=[], reason="service_unavailable")))
    finalize(directory, matches)
    reset = json.loads(outputs[0].read_text())
    assert reset["verdict"] == first["verdict"] and reset["summary"] == first["summary"]
    assert reset["budget"] == first["budget"] and "jira_link" not in reset
    assert reset["errors"] == first["errors"] + ["Jira read service unavailable"]


def test_cli_finalization_rejects_invalid_matches_and_state_without_mutation(invoke_cli, tmp_path):
    _, directory = invoke_cli("skipped-jira")
    finalize = offline_finalizer(tmp_path)
    matches = tmp_path / "matches.json"
    outputs = [directory / name for name in ("result.json", "report.md", "jira-queries.json", "investigation.json")]
    original = [path.read_bytes() for path in outputs]
    for malformed in ("{ broken", '{"complete": true, "matches": [null]}',
                      '{"complete":false,"matches":[],"reason":[]}',
                      json.dumps({"complete": True, "matches": [
                          {"key": SYNTHETIC_TRT_KEY, "classification": "related", "accounts_for_change": "true"}]})):
        matches.write_text(malformed)
        finalize(directory, matches, expected_exit=2)
        assert [path.read_bytes() for path in outputs] == original
    matches.write_text('{"complete": true, "matches": []}')
    for index, field, invalid in ((0, "budget", []), (2, "mechanisms", {}), (3, "notes", [{}]),
                                  (3, "cohorts", {})):
        data = json.loads(original[index])
        data[field] = invalid
        outputs[index].write_text(json.dumps(data))
        before = [path.read_bytes() for path in outputs]
        finalize(directory, matches, expected_exit=2)
        assert [path.read_bytes() for path in outputs] == before
        outputs[index].write_bytes(original[index])


def test_unattended_cli_analyzes_timelines_with_null_ends(invoke_cli, tmp_path):
    fixture = CLI.parents[2] / "tests" / "fixtures" / "timeline-null-ends.json"
    path = tmp_path / "data.json"
    data = json.loads(path.read_text())
    timeline = json.loads(fixture.read_text())
    for event in timeline["items"]:
        if event["source"] == "Disruption":
            event["locator"]["keys"]["backend-disruption-name"] = BACKEND
    data["timelines"]["after"] = timeline
    path.write_text(json.dumps(data))

    result, output = invoke_cli("null-end-timelines")

    counts = result["sample_counts"]["after"]
    assert counts["analyzed"] == counts["selected"] > 0
    for run in result["cohorts"]["after"]:
        parsed = json.loads((output / "runs" / run["prow_id"] / "parsed.json").read_text())
        assert parsed["summary"]["disruption_count"] == 1


def test_cli_rejects_unrepresentable_series_lookback(invoke_cli, episode, scan_series, tmp_path):
    scan_series["matched_rules"][1]["lookback_days"] = 10**12
    episode.clear()
    episode.update(scan_series)
    process = invoke_cli("unrepresentable", expected_exit=2)
    assert "lookback_days cannot be represented" in process.stderr and "Traceback" not in process.stderr
    assert not (tmp_path / "unrepresentable").exists() and not (tmp_path / "http.jsonl").exists()


def test_cli_reports_local_output_write_failure(invoke_cli, tmp_path):
    (tmp_path / "blocked-output").write_text("fixture file")
    process = invoke_cli("blocked-output", expected_exit=1)
    assert "Cannot write investigation output" in process.stderr and "Traceback" not in process.stderr
    assert not (tmp_path / "http.jsonl").exists()


@pytest.mark.parametrize("platform,network,expected_ids", [
    ("azure", "ovn", {"1000", "1002", "1006", "1008"}),
    ("azure,aws", "ovn,sdn", {"1002", "1003", "1006", "1007", "1008", "1009"}),
], ids=["single", "alternatives"])
def test_cli_selects_exact_variant_combinations(invoke_cli, tmp_path, episode, platform, network, expected_ids):
    episode.update(Platform=platform, Network=network, OS="ignored")
    path = tmp_path / "data.json"
    data = json.loads(path.read_text())
    common = {entry for entry in data["variants"] if not entry.startswith(("Platform:", "Network:", "Topology:"))}
    variants_by_run = [
        {"Platform:azure", "Network:ovn", "Topology:ha", "OS:fixture-a"},
        {"Platform:aws", "Network:sdn", "Topology:ha", "OS:fixture-b"},
        {"Platform:aws", "Platform:azure", "Network:ovn", "Topology:ha", "OS:fixture-b"},
        {"Platform:azure", "Network:sdn", "Topology:ha", "OS:fixture-a"},
        {"Platform:gcp", "Network:ovn", "Topology:ha", "OS:fixture-a"},
        {"Platform:azure", "Network:sdn", "Topology:single", "OS:fixture-b"},
    ]
    for i, run in enumerate(data["runs"]):
        run["variants"] = sorted(common | variants_by_run[i % len(variants_by_run)])
    path.write_text(json.dumps(data))

    result, _ = invoke_cli("variant-selection", max_runs=6)
    assert result["episode"]["Platform"] == platform and result["episode"]["Network"] == network
    assert result["sample_counts"]["scanned"] == len(expected_ids)
    assert result["budget"]["exhausted"] == (["run_limit"] if "," in platform else [])
    assert result["budget"]["sippy_disruption_attempts"] == 1
    calls = [json.loads(line) for line in (tmp_path / "http.jsonl").read_text().splitlines()]
    filters = [json.loads(query["filter"][0])["items"] for _, path, query in calls if path == "/api/jobs/runs"]
    assert {frozenset(i["value"] for i in items if i["columnField"] == "variants") for items in filters} == {
        frozenset(common | {"Platform:" + p, "Network:" + n, "Topology:ha"})
        for p in platform.split(",") for n in network.split(",")
    }
    measured, = [query["job_run_names"][0].split(",") for _, path, query in calls if path.endswith("/disruption")]
    assert set(measured) == expected_ids and len(measured) == len(expected_ids)


def test_cli_counts_master_update_mismatches_once_without_scoring_them(invoke_cli, tmp_path):
    path = tmp_path / "data.json"
    data = json.loads(path.read_text())
    rows = {row["job_run_name"]: row for row in data["measurements"]}
    for bid in ("1000", "1006"):
        rows[bid]["master_nodes_updated"] = "N"
        data["measurements"].append(dict(rows[bid], disruption_seconds=200))
    rows["1001"]["backend_name"] = BACKEND + "-other"
    del rows["1002"]["master_nodes_updated"]
    for bid in ("1003", "1009"):
        data["measurements"].append(dict(rows[bid], master_nodes_updated="N", disruption_seconds=200))
    path.write_text(json.dumps(data))

    result, directory = invoke_cli("master-update")
    counts = result["sample_counts"]
    assert counts["scanned"] == 12 and counts["missing_measurement_or_variant"] == 4
    assert counts["fetch_failed"] == 0 and result["budget"]["sippy_disruption_attempts"] == 1
    assert counts["before"]["available"] == 3 and counts["after"]["available"] == 5
    assert "2 run(s) had no exact backend measurement or no MasterNodesUpdated value" in result["errors"]
    selected = {r["prow_id"]: r["seconds"] for side in ("before", "after") for r in result["cohorts"][side]}
    assert not {"1000", "1001", "1002", "1006"} & selected.keys()
    assert selected["1003"] == 0 and selected["1009"] == 12
    assert "4 runs lacked an exact backend measurement with the requested MasterNodesUpdated value." in (
        directory / "report.md").read_text()


def test_cli_accepts_twenty_variant_combinations(invoke_cli, tmp_path, episode):
    platforms = ("azure", "aws", "gcp", "fixture-a", "fixture-b")
    networks = ("ovn", "sdn", "fixture-c", "fixture-d")
    episode.update(Platform=",".join(platforms), Network=",".join(networks))
    result, directory = invoke_cli("variant-selection")
    assert result["sample_counts"]["scanned"] == 12
    assert result["budget"]["sippy_disruption_attempts"] == 1
    assert (directory / "report.md").is_file()
    calls = [json.loads(line) for line in (tmp_path / "http.jsonl").read_text().splitlines()]
    selectors = [json.loads(query["filter"][0])["items"] for _, path, query in calls if path == "/api/jobs/runs"]
    pairs = {frozenset(i["value"] for i in items if i["value"].startswith(("Platform:", "Network:")))
             for items in selectors}
    assert pairs == {frozenset(("Platform:" + p, "Network:" + n)) for p in platforms for n in networks}


def test_cli_rejects_excess_variant_combinations_without_reads_or_output(invoke_cli, tmp_path, episode):
    episode.update(Platform="azure,aws,gcp", Network="ovn,sdn,fixture-net", Topology="ha,single,fixture-topology")
    process = invoke_cli("variant-selection", jira=True, expected_exit=2)
    assert "27 variant combinations exceeds limit of 20" in process.stderr
    assert not process.stdout
    assert not (tmp_path / "variant-selection").exists()
    assert not (tmp_path / "http.jsonl").exists()
    assert not (tmp_path / "gcloud.jsonl").exists()


def test_cli_keeps_partial_results_when_a_census_query_fails(invoke_cli, episode):
    episode["Platform"] = "azure,aws"
    result, directory = invoke_cli("census-failure")
    assert result["sample_counts"]["scanned"] == 12
    assert result["sample_counts"]["before"]["available"] == result["sample_counts"]["after"]["available"] == 6
    assert result["budget"]["sippy_disruption_attempts"] == 1
    assert any("HTTP 503" in error for error in result["errors"])
    assert "HTTP 503" in (directory / "report.md").read_text()


def test_cli_stops_pending_batches_after_terminal_429(invoke_cli, tmp_path):
    result, _ = invoke_cli("throttled")
    assert result["budget"]["exhausted"] == ["sippy_retry_wait_limit"]
    assert result["budget"]["sippy_disruption_attempts"] == 1
    assert result["sample_counts"]["fetch_failed"] == 12
    assert result["sample_counts"]["missing_measurement_or_variant"] == 0
    assert any("HTTP 429" in error for error in result["errors"])
    calls = [json.loads(line) for line in (tmp_path / "http.jsonl").read_text().splitlines()]
    assert sum(path.endswith("/runs/disruption") for _, path, _ in calls) == 1


def test_cli_counts_splits_and_retries_toward_attempt_cap(invoke_cli, tmp_path):
    result, _ = invoke_cli("quota")
    assert result["budget"]["exhausted"] == ["sippy_request_limit"]
    assert result["budget"]["sippy_disruption_attempts"] == 8
    calls = [json.loads(line)[2]["job_run_names"] for line in (tmp_path / "http.jsonl").read_text().splitlines()
             if json.loads(line)[1].endswith("/runs/disruption")]
    assert len(calls) == 8 and calls[3] == calls[4]


@pytest.mark.skipif(not Path("/proc/self/stat").exists(), reason="checks Linux process state")
@pytest.mark.parametrize("mode,seconds,jira", [("gcloud-timeout", 1, False), ("jira-timeout", 5, True)])
def test_cli_deadline_cancels_external_command_and_descendant(invoke_cli, tmp_path, mode, seconds, jira):
    start = time.monotonic()
    pid_file = tmp_path / "descendant.pid"
    try:
        result, _ = invoke_cli(mode, seconds=seconds, jira=jira, max_runs=6)
        assert time.monotonic() - start < seconds + 4
        assert result["budget"]["exhausted"] == ["run_limit", "time_limit"]
        assert result["verdict"] == ("partially explained" if jira else "unresolved")
        assert pid_file.is_file(), "deadline expired before the adapter started its child"
    finally:
        if pid_file.is_file():
            pid = int(pid_file.read_text())
            path = Path("/proc") / str(pid) / "stat"
            try:
                running = path.read_text().rsplit(") ", 1)[1][0] != "Z"
            except FileNotFoundError:
                running = False
            if running:
                os.kill(pid, signal.SIGKILL)
            assert not running, f"process {pid} survived the investigation deadline"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, *sys.argv[1:]]))

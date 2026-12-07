"""Tests for disruption_common.sippy — windowed paging and disruption lookups."""
import datetime
import email.utils
import http.client
import json
import os
import sys
import urllib.error
from io import BytesIO
from unittest.mock import patch

import pytest

# Run as a script (make test), the package parent is not on sys.path yet.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))

from disruption_common import sippy  # noqa: E402
from disruption_common.sippy import (  # noqa: E402
    SippyError,
    build_sippy_filter,
    collect_runs,
    fetch_disruption_data,
    fetch_disruption_data_with_failures,
    fetch_runs,
    fetch_runs_in_window,
    parse_timestamp,
)

SINCE = datetime.datetime(2026, 9, 28, tzinfo=datetime.timezone.utc)


def _urlopen_returning(data):
    class Response:
        def __enter__(self):
            return BytesIO(json.dumps(data).encode("utf-8"))

        def __exit__(self, *args):
            return False

    return Response()


def _timestamp_filters(filter_dict):
    return [(item["operatorValue"], item["value"])
            for item in filter_dict["items"] if item["columnField"] == "timestamp"]


def test_build_sippy_filter_rfc3339_bounds():
    until = SINCE + datetime.timedelta(days=1)
    f = build_sippy_filter({"Platform": "aws"}, SINCE, until)
    assert f["items"][0]["value"] == "Platform:aws"
    assert _timestamp_filters(f) == [(">", "2026-09-28T00:00:00Z"), ("<", "2026-09-29T00:00:00Z")]


def test_fetch_runs_raises_on_connection_error():
    with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")):
        with pytest.raises(SippyError, match="failed to connect"):
            fetch_runs("5.0", build_sippy_filter({}, SINCE), 10)


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_respects_max_runs(mock_fetch_runs):
    mock_fetch_runs.return_value = [
        {"prow_id": str(i), "timestamp": "2026-10-0%dT00:00:00Z" % (9 - i)} for i in range(3)]
    rows, truncated = fetch_runs_in_window("5.0", {}, SINCE, page_size=3, max_runs=2)
    assert truncated is True
    assert len(rows) == 2


@patch("disruption_common.sippy.fetch_runs")
def test_collect_runs_queries_each_multi_value_combo(mock_fetch_runs):
    def fake_fetch(_release, filter_dict, _limit):
        platform = [i["value"] for i in filter_dict["items"] if i["columnField"] == "variants"][0]
        if platform == "Platform:aws":
            return [{"prow_id": "A", "timestamp": "2026-10-02T00:00:00Z"}]
        return [{"prow_id": "G", "timestamp": "2026-10-03T00:00:00Z"},
                {"prow_id": "A", "timestamp": "2026-10-02T00:00:00Z"}]

    mock_fetch_runs.side_effect = fake_fetch
    rows, _truncated = collect_runs("5.0", {"Platform": "aws,gcp"}, SINCE)
    assert [row["prow_id"] for row in rows] == ["G", "A"]


def test_collect_runs_rejects_too_many_combos():
    variants = {"A": "1,2,3", "B": "1,2,3", "C": "1,2,3"}
    with pytest.raises(SippyError, match="variant combinations"):
        collect_runs("5.0", variants, SINCE)


def test_fetch_disruption_data_keeps_tag_job_and_master_field():
    api = {"rows": [
        {"backend_name": "kube-api-new-connections", "disruption_seconds": 7, "job_run_name": "1",
         "release_tag": "5.0.0-0.nightly-2026-11-03-192557", "job_name": "job-a",
         "master_nodes_updated": "Y"},
        {"backend_name": "kube-api-new-connections", "disruption_seconds": 0, "job_run_name": "2",
         "release_tag": "", "job_name": "job-b"},
    ]}
    with patch("urllib.request.urlopen", return_value=_urlopen_returning(api)):
        result = fetch_disruption_data(["1", "2"])
    assert result["1"] == [{"backend_name": "kube-api-new-connections", "disruption_seconds": 7,
                            "release_tag": "5.0.0-0.nightly-2026-11-03-192557", "job_name": "job-a",
                            "master_nodes_updated": "Y"}]
    assert "master_nodes_updated" not in result["2"][0]


def test_fetch_disruption_data_cache_skips_known_runs_and_empty_results(tmp_path):
    cache = tmp_path / "cache" / "disruption.json"
    cache.parent.mkdir()
    cache.write_text(json.dumps({"1": [{"backend_name": "x", "disruption_seconds": 3}]}))
    api = {"rows": [{"backend_name": "x", "disruption_seconds": 5, "job_run_name": "2"}]}
    with patch.object(sippy, "_fetch_disruption_batch", return_value=api["rows"]) as batch:
        result = fetch_disruption_data(["1", "2", "3"], cache_path=str(cache))
    batch.assert_called_once_with(["2", "3"])
    assert result["1"][0]["disruption_seconds"] == 3
    assert result["2"][0]["disruption_seconds"] == 5
    saved = json.loads(cache.read_text())
    assert set(saved) == {"1", "2"}


def test_fetch_disruption_data_builds_lookup():
    api_response = {
        "rows": [
            {"backend_name": "kube-api-new-connections", "disruption_seconds": 73,
             "job_run_name": "123"},
            {"backend_name": "cache-kube-api-new-connections", "disruption_seconds": 75,
             "job_run_name": "123"},
            {"backend_name": "kube-api-new-connections", "disruption_seconds": 10,
             "job_run_name": "456"},
        ],
    }
    with patch("urllib.request.urlopen",
               return_value=_urlopen_returning(api_response)):
        result = fetch_disruption_data(["123", "456"])

    assert "123" in result
    assert len(result["123"]) == 2
    assert result["123"][0]["disruption_seconds"] == 73
    assert "456" in result
    assert len(result["456"]) == 1


def test_fetch_disruption_data_empty_ids():
    assert fetch_disruption_data([]) == {}


def test_fetch_disruption_data_handles_error():
    with patch("urllib.request.urlopen",
               side_effect=urllib.error.URLError("connection refused")):
        result = fetch_disruption_data(["123"])
    assert result == {}


def test_fetch_disruption_data_keeps_master_nodes_updated():
    api_response = {
        "rows": [
            {"backend_name": "kube-api-new-connections", "disruption_seconds": 12,
             "job_run_name": "123", "master_nodes_updated": "Y"},
            {"backend_name": "kube-api-new-connections", "disruption_seconds": 4,
             "job_run_name": "456", "master_nodes_updated": None},
        ],
    }
    with patch("urllib.request.urlopen",
               return_value=_urlopen_returning(api_response)):
        result = fetch_disruption_data(["123", "456"])
    assert result["123"][0]["master_nodes_updated"] == "Y"
    assert result["456"][0]["master_nodes_updated"] == ""


def test_parse_timestamp_parses_z():
    assert parse_timestamp("2026-08-14T00:01:05Z") == datetime.datetime(
        2026, 8, 14, 0, 1, 5, tzinfo=datetime.timezone.utc
    )


def test_parse_timestamp_handles_missing_and_bad():
    # None, empty string, and unparseable strings all fall back to the epoch sentinel (no raise).
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    assert parse_timestamp(None) == epoch
    assert parse_timestamp("") == epoch
    assert parse_timestamp("not-a-timestamp") == epoch


def test_parse_timestamp_normalizes_offset_to_utc():
    # A non-UTC offset is converted to the equivalent UTC time.
    utc = datetime.datetime(2026, 8, 14, 0, 1, 5, tzinfo=datetime.timezone.utc)
    assert parse_timestamp("2026-08-14T02:01:05+02:00") == parse_timestamp("2026-08-14T00:01:05Z")
    assert parse_timestamp("2026-08-14T02:01:05+02:00") == utc


def test_parse_timestamp_accepts_int_epoch_ms():
    # Integer epoch-milliseconds convert to the matching UTC datetime.
    assert parse_timestamp(1704067200000) == datetime.datetime(
        2024, 1, 1, 0, 0, 0, tzinfo=datetime.timezone.utc
    )
    # Epoch-ms 0 maps to the 1970 epoch.
    assert parse_timestamp(0) == datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)


def test_parse_timestamp_accepts_float_epoch_ms():
    # Float epoch-milliseconds keep sub-second precision (500 ms -> 500000 us).
    assert parse_timestamp(1704067200500.0) == datetime.datetime(
        2024, 1, 1, 0, 0, 0, 500000, tzinfo=datetime.timezone.utc
    )


def test_parse_timestamp_rejects_bool():
    # bool is a subclass of int, but True/False are not epoch-ms values, so they
    # fall through to the epoch sentinel instead of converting as 1/0.
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    assert parse_timestamp(True) == epoch
    assert parse_timestamp(False) == epoch


def test_parse_timestamp_non_finite_or_overflow_returns_epoch():
    # Infinity, NaN, and out-of-range magnitudes fall back to the epoch sentinel
    # rather than raising out of datetime.fromtimestamp.
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
    assert parse_timestamp(float("inf")) == epoch
    assert parse_timestamp(float("-inf")) == epoch
    assert parse_timestamp(float("nan")) == epoch
    assert parse_timestamp(10**1000) == epoch


def test_parse_timestamp_naive_string_is_utc():
    # A string with no Z suffix or offset is interpreted as UTC.
    utc = datetime.datetime(2026, 8, 14, 0, 1, 5, tzinfo=datetime.timezone.utc)
    assert parse_timestamp("2026-08-14T00:01:05") == utc
    assert parse_timestamp("2026-08-14T00:01:05") == parse_timestamp("2026-08-14T00:01:05Z")


def test_build_sippy_filter_timestamp_is_rfc3339():
    since = datetime.datetime(2026, 8, 14, 0, 1, 5, tzinfo=datetime.timezone.utc)
    f = build_sippy_filter({"Platform": "gcp"}, since)
    assert f["items"][0] == {
        "columnField": "variants", "operatorValue": "has entry", "value": "Platform:gcp",
    }
    assert {
        "columnField": "timestamp", "operatorValue": ">", "value": "2026-08-14T00:01:05Z",
    } in f["items"]
    assert f["linkOperator"] == "and"


def test_build_sippy_filter_no_since():
    f = build_sippy_filter({"Platform": "gcp"}, None)
    assert all(item["columnField"] != "timestamp" for item in f["items"])


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_pages_until_short_page_and_dedups(mock_fetch_runs):
    since = datetime.datetime(2026, 9, 28, tzinfo=datetime.timezone.utc)

    def fake_fetch(_release, filter_dict, _limit):
        bounds = _timestamp_filters(filter_dict)
        if ("<", "2026-09-29T12:00:00Z") in bounds:
            return [{"prow_id": "EDGE", "timestamp": "2026-09-28T03:00:00Z"}]
        if ("<", "2026-10-01T00:00:00Z") in bounds:
            return [
                {"prow_id": "MID", "timestamp": "2026-10-01T00:00:00Z"},
                {"prow_id": "OLDER", "timestamp": "2026-09-29T12:00:00Z"},
            ]
        if ("<", "2026-10-05T00:00:00Z") in bounds:
            return [{"prow_id": "MID", "timestamp": "2026-10-01T00:00:00Z"}]
        return [
            {"prow_id": "NEW", "timestamp": "2026-10-05T00:00:00Z"},
            {"prow_id": "MID", "timestamp": "2026-10-01T00:00:00Z"},
        ]

    mock_fetch_runs.side_effect = fake_fetch
    rows, truncated = fetch_runs_in_window(
        "5.0", {"Platform": "aws"}, since, page_size=2, max_runs=5000)
    assert truncated is False
    assert [row["prow_id"] for row in rows] == ["NEW", "MID", "OLDER", "EDGE"]
    filters = [_timestamp_filters(call[0][1]) for call in mock_fetch_runs.call_args_list]
    assert any(("<", "2026-10-01T00:00:00Z") in bounds for bounds in filters)
    assert any(("<", "2026-09-29T12:00:00Z") in bounds for bounds in filters)


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_keeps_equal_timestamps_across_page_boundary(mock_fetch_runs):
    since = datetime.datetime(2026, 9, 28, tzinfo=datetime.timezone.utc)

    def fake_fetch(_release, filter_dict, limit):
        bounds = _timestamp_filters(filter_dict)
        if any(op == "<" and value == "2026-10-02T00:00:00Z" for op, value in bounds):
            return [
                {"prow_id": "TIE-HIGH", "timestamp": "2026-10-01T00:00:00Z"},
                {"prow_id": "TIE-LOW", "timestamp": "2026-10-01T00:00:00Z"},
            ]
        if any(op == "<" and value == "2026-10-01T00:00:00Z" for op, value in bounds):
            return [{"prow_id": "OLDER", "timestamp": "2026-09-30T00:00:00Z"}]
        return [
            {"prow_id": "NEW", "timestamp": "2026-10-02T00:00:00Z"},
            {"prow_id": "TIE-HIGH", "timestamp": "2026-10-01T00:00:00Z"},
        ]

    mock_fetch_runs.side_effect = fake_fetch
    rows, truncated = fetch_runs_in_window(
        "5.0", {"Platform": "aws"}, since, page_size=2, max_runs=5000)
    assert truncated is False
    assert [row["prow_id"] for row in rows] == ["NEW", "TIE-HIGH", "TIE-LOW", "OLDER"]
    tie_calls = [
        call for call in mock_fetch_runs.call_args_list
        if ("<", "2026-10-02T00:00:00Z") in _timestamp_filters(call[0][1])
    ]
    assert tie_calls
    assert tie_calls[0][0][2] > 2


@pytest.mark.parametrize("extra", [None, "tie", "older"])
def test_confirmed_truncation_checks_ties_and_older_runs(extra):
    page = [{"prow_id": "1", "timestamp": "2026-10-02T00:00:00Z"},
            {"prow_id": "2", "timestamp": "2026-10-01T00:00:00Z"}]
    tie = [page[-1]]
    if extra == "tie":
        tie.append({"prow_id": "3", "timestamp": page[-1]["timestamp"]})
    older = [{"prow_id": "3", "timestamp": "2026-09-30T00:00:00Z"}] if extra == "older" else []
    with patch.object(sippy, "fetch_runs", side_effect=[page, tie, older]) as fetch:
        rows, truncated = fetch_runs_in_window("5.0", {}, SINCE, page_size=2, max_runs=2,
                                               confirm_truncation=True)
    assert rows == page
    assert truncated == (extra is not None)
    assert [call.args[2] for call in fetch.call_args_list] == ([2, 2] if extra == "tie" else [2, 2, 1])


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_stops_at_window_start(mock_fetch_runs):
    since = datetime.datetime(2026, 9, 28, tzinfo=datetime.timezone.utc)
    mock_fetch_runs.return_value = [
        {"prow_id": "NEW", "timestamp": "2026-10-05T00:00:00Z"},
        {"prow_id": "AT_START", "timestamp": "2026-09-28T00:00:00Z"},
    ]
    rows, truncated = fetch_runs_in_window(
        "5.0", {"Platform": "aws"}, since, page_size=2, max_runs=5000)
    assert truncated is False
    assert mock_fetch_runs.call_count == 1
    assert [row["prow_id"] for row in rows] == ["NEW", "AT_START"]


def test_parse_timestamp_z_suffix_does_not_need_python_311():
    utc = datetime.timezone.utc
    assert parse_timestamp("2026-08-14T00:01:05.123456Z") == datetime.datetime(2026, 8, 14, 0, 1, 5, 123456, tzinfo=utc)
    assert parse_timestamp("2026-08-14T00:01:05z") == datetime.datetime(2026, 8, 14, 0, 1, 5, tzinfo=utc)


def test_malformed_rows_reach_the_sippy_error_path():
    with patch("urllib.request.urlopen", return_value=_urlopen_returning({"rows": "oops"})):
        with pytest.raises(SippyError, match="unexpected rows type"):
            fetch_runs("5.0", build_sippy_filter({}, SINCE), 10)
    with patch("urllib.request.urlopen", return_value=_urlopen_returning({"rows": ["junk", {"prow_id": "1"}]})):
        assert fetch_runs("5.0", build_sippy_filter({}, SINCE), 10) == [{"prow_id": "1"}]
    with patch("urllib.request.urlopen", return_value=_urlopen_returning({"rows": {"a": 1}})):
        assert fetch_disruption_data(["1"]) == {}


def test_seconds_rejects_booleans_and_non_numeric_values():
    assert sippy._seconds(True) is None
    assert sippy._seconds(False) is None
    assert sippy._seconds(None) is None
    assert sippy._seconds("n/a") is None
    assert sippy._seconds("4") == 4.0
    assert sippy._seconds(3) == 3
    for value in ("NaN", "Infinity", "-inf", float("nan"), float("inf")):
        assert sippy._seconds(value) is None


def test_fetch_disruption_data_drops_non_numeric_seconds():
    api = {"rows": [
        {"backend_name": "a", "disruption_seconds": None, "job_run_name": "1"},
        {"backend_name": "b", "disruption_seconds": "4", "job_run_name": "1"},
        {"backend_name": "c", "disruption_seconds": "n/a", "job_run_name": "1"},
        {"backend_name": "d", "disruption_seconds": True, "job_run_name": "1"},
        {"backend_name": "e", "disruption_seconds": 3, "job_run_name": "1"},
    ]}
    with patch("urllib.request.urlopen", return_value=_urlopen_returning(api)):
        result = fetch_disruption_data(["1"])
    assert [(e["backend_name"], e["disruption_seconds"]) for e in result["1"]] == [("b", 4.0), ("e", 3)]


@pytest.mark.parametrize("error", [TimeoutError("timed out"), http.client.IncompleteRead(b"par")])
def test_read_failures_reach_the_sippy_error_path(error):
    with patch("urllib.request.urlopen", side_effect=error):
        with pytest.raises(SippyError, match="failed to read"):
            fetch_runs("5.0", build_sippy_filter({}, SINCE), 10)
        assert fetch_disruption_data(["1"]) == {}


def test_non_utf8_body_reaches_the_sippy_error_path():
    class Response:
        def __enter__(self):
            return BytesIO(b"\xff\xfe")

        def __exit__(self, *args):
            return False

    with patch("urllib.request.urlopen", return_value=Response()):
        with pytest.raises(SippyError, match="not UTF-8"):
            fetch_runs("5.0", build_sippy_filter({}, SINCE), 10)


def test_cache_write_failure_is_a_warning(tmp_path, capsys):
    cache = tmp_path / "cache" / "disruption.json"
    api = [{"backend_name": "x", "disruption_seconds": 5, "job_run_name": "2"}]
    with patch.object(sippy, "_fetch_disruption_batch", return_value=api), \
            patch.object(sippy, "write_json_atomic", side_effect=PermissionError("read-only")):
        result = fetch_disruption_data(["2"], cache_path=str(cache))
    assert result["2"][0]["disruption_seconds"] == 5
    assert "could not write disruption cache" in capsys.readouterr().err


def _tie_rows(count):
    return [{"prow_id": "TIE-%02d" % i, "timestamp": "2026-10-01T00:00:00Z"} for i in range(count)]


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_keeps_a_tie_larger_than_the_page(mock_fetch_runs):
    ties = _tie_rows(7)

    def fake_fetch(_release, filter_dict, limit):
        bounds = _timestamp_filters(filter_dict)
        if ("<", "2026-10-02T00:00:00Z") in bounds:
            return ties[:limit]
        if ("<", "2026-10-01T00:00:00Z") in bounds:
            return [{"prow_id": "OLDER", "timestamp": "2026-09-30T00:00:00Z"}]
        return [{"prow_id": "NEW", "timestamp": "2026-10-02T00:00:00Z"}, ties[0]]

    mock_fetch_runs.side_effect = fake_fetch
    rows, truncated = fetch_runs_in_window("5.0", {}, SINCE, page_size=2)
    assert truncated is False
    assert [row["prow_id"] for row in rows] == ["NEW"] + [row["prow_id"] for row in ties] + ["OLDER"]
    tie_limits = [call[0][2] for call in mock_fetch_runs.call_args_list
                  if ("<", "2026-10-02T00:00:00Z") in _timestamp_filters(call[0][1])]
    assert tie_limits == [3, 6, 12]


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_widens_a_tie_that_filled_the_first_page(mock_fetch_runs):
    ties = _tie_rows(5)

    def fake_fetch(_release, filter_dict, limit):
        bounds = _timestamp_filters(filter_dict)
        if ("<", "2026-10-01T00:00:00Z") in bounds:
            return [{"prow_id": "OLDER", "timestamp": "2026-09-30T00:00:00Z"}]
        return ties[:limit]

    mock_fetch_runs.side_effect = fake_fetch
    rows, truncated = fetch_runs_in_window("5.0", {}, SINCE, page_size=2)
    assert truncated is False
    assert [row["prow_id"] for row in rows] == [row["prow_id"] for row in ties] + ["OLDER"]


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_marks_truncated_when_a_full_tie_page_has_nothing_new(mock_fetch_runs):
    seen_tie_row = _tie_rows(1)[0]

    def fake_fetch(_release, filter_dict, limit):
        if ("<", "2026-10-02T00:00:00Z") in _timestamp_filters(filter_dict):
            return [seen_tie_row] * limit
        return [{"prow_id": "NEW", "timestamp": "2026-10-02T00:00:00Z"}, seen_tie_row]

    mock_fetch_runs.side_effect = fake_fetch
    rows, truncated = fetch_runs_in_window("5.0", {}, SINCE, page_size=2)
    assert truncated is True
    assert [row["prow_id"] for row in rows] == ["NEW", "TIE-00"]


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_with_a_budget_keeps_the_newest_tied_runs(mock_fetch_runs):
    newer = [{"prow_id": "N%d" % i, "timestamp": "2026-10-02T0%d:00:00Z" % i} for i in range(3, 0, -1)]
    ties = _tie_rows(10)
    older = [{"prow_id": "O%d" % i, "timestamp": "2026-09-30T00:00:00Z"} for i in range(5)]
    everything = newer + ties + older

    def fake_fetch(_release, filter_dict, limit):
        bounds = _timestamp_filters(filter_dict)
        upper = next((parse_timestamp(value) for op, value in bounds if op == "<"), None)
        lower = next((parse_timestamp(value) for op, value in bounds if op == ">"), None)
        matching = [row for row in everything
                    if (upper is None or parse_timestamp(row["timestamp"]) < upper)
                    and (lower is None or parse_timestamp(row["timestamp"]) > lower)]
        return matching[:limit]

    mock_fetch_runs.side_effect = fake_fetch
    rows, truncated = fetch_runs_in_window("5.0", {}, SINCE, page_size=5, max_runs=12)
    assert truncated is True
    assert [row["prow_id"] for row in rows] == [row["prow_id"] for row in newer] + ["TIE-%02d" % i for i in range(9)]


@patch("disruption_common.sippy.fetch_runs")
def test_fetch_runs_in_window_ignores_rows_with_unparseable_timestamps(mock_fetch_runs):
    runs = [{"prow_id": str(i), "timestamp": "2026-10-01T%02d:00:00Z" % (20 - i)} for i in range(10)]
    runs[2]["timestamp"] = ""

    def fake_fetch(_release, filter_dict, limit):
        bounds = _timestamp_filters(filter_dict)
        upper = next((parse_timestamp(value) for op, value in bounds if op == "<"), None)
        lower = next((parse_timestamp(value) for op, value in bounds if op == ">"), None)
        dated = [row for row in runs if row["timestamp"]]
        matching = [row for row in dated
                    if (upper is None or parse_timestamp(row["timestamp"]) < upper)
                    and (lower is None or parse_timestamp(row["timestamp"]) > lower)]
        if upper is None:
            matching = runs
        return matching[:limit]

    mock_fetch_runs.side_effect = fake_fetch
    rows, truncated = fetch_runs_in_window("5.0", {}, SINCE, page_size=3)
    assert truncated is False
    assert [row["prow_id"] for row in rows] == [str(i) for i in range(10)]


@patch("disruption_common.sippy.fetch_runs_in_window")
def test_collect_runs_reports_every_failed_combo(mock_window):
    def fake_window(_release, variants, _since, max_runs=None, progress=None):
        if variants["Platform"] == "aws":
            return [{"prow_id": "A", "timestamp": "2026-10-02T00:00:00Z"}], False
        raise SippyError("HTTP 500 from Sippy runs API: %s down" % variants["Platform"])

    mock_window.side_effect = fake_window
    with pytest.raises(SippyError) as excinfo:
        collect_runs("5.0", {"Platform": "aws,gcp,azure"}, SINCE)
    message = str(excinfo.value)
    assert message.startswith("2 of 3 variant combinations failed")
    assert "Platform=gcp: HTTP 500 from Sippy runs API: gcp down" in message
    assert "Platform=azure: HTTP 500 from Sippy runs API: azure down" in message


def _http_error(code, headers=None, body=b'{"code":429,"message":"Rate limit exceeded."}'):
    return urllib.error.HTTPError("https://sippy/x", code, "error", headers or {}, BytesIO(body))


def _rows_for(ids, seconds=5):
    return [{"backend_name": "x", "disruption_seconds": seconds, "job_run_name": pid} for pid in ids]


class _Sleeper:
    def __init__(self):
        self.delays = []

    def __call__(self, seconds):
        self.delays.append(seconds)


def test_rate_limit_is_retried_with_backoff_and_then_succeeds(capsys):
    sleeper = _Sleeper()
    outcomes = [_http_error(429), _http_error(429), _rows_for(["1"])]

    def fake_batch(ids):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise SippyError("HTTP 429 from Sippy disruption API", status=429)
        return outcome

    with patch.object(sippy, "_fetch_disruption_batch", side_effect=fake_batch):
        lookup, failed = fetch_disruption_data_with_failures(["1"], max_wait=100, sleep=sleeper)
    assert lookup["1"][0]["disruption_seconds"] == 5
    assert failed == []
    assert sleeper.delays == [15, 30]
    assert "rate limit (HTTP 429); retrying in 15s" in capsys.readouterr().err


def test_rate_limit_honors_retry_after_header():
    sleeper = _Sleeper()
    responses = [_http_error(429, {"Retry-After": "7"}), _urlopen_returning({"rows": _rows_for(["1"])})]

    def fake_urlopen(url, timeout=None):
        response = responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        lookup, failed = fetch_disruption_data_with_failures(["1"], max_wait=60, sleep=sleeper)
    assert sleeper.delays == [7]
    assert "1" in lookup and failed == []


def test_rate_limit_gives_up_within_the_wait_budget_and_reports_failed_ids(capsys):
    sleeper = _Sleeper()
    with patch("urllib.request.urlopen", side_effect=lambda url, timeout=None: (_ for _ in ()).throw(
            _http_error(429))):
        lookup, failed = fetch_disruption_data_with_failures(["1", "2"], max_wait=40, sleep=sleeper)
    assert lookup == {}
    assert failed == ["1", "2"]
    assert sum(sleeper.delays) <= 40
    assert sleeper.delays == [15, 25]
    assert "could not fetch disruption data for 2 run(s): HTTP 429" in capsys.readouterr().err


def test_retry_after_longer_than_the_budget_is_not_slept():
    sleeper = _Sleeper()
    with patch.object(sippy, "_fetch_disruption_batch",
                      side_effect=SippyError("HTTP 429", status=429, retry_after=3600)):
        _lookup, failed = fetch_disruption_data_with_failures(["1"], max_wait=90, sleep=sleeper)
    assert sleeper.delays == []
    assert failed == ["1"]


def test_wait_budget_is_shared_across_batches(monkeypatch):
    monkeypatch.setattr(sippy, "DISRUPTION_BATCH_SIZE", 1)
    sleeper = _Sleeper()
    with patch.object(sippy, "_fetch_disruption_batch", side_effect=SippyError("HTTP 429", status=429)):
        _lookup, failed = fetch_disruption_data_with_failures(["1", "2", "3"], max_wait=20, sleep=sleeper)
    assert failed == ["1", "2", "3"]
    assert sum(sleeper.delays) == 20


def test_other_http_errors_are_not_retried():
    sleeper = _Sleeper()
    with patch.object(sippy, "_fetch_disruption_batch", side_effect=SippyError("HTTP 500", status=500)) as batch:
        _lookup, failed = fetch_disruption_data_with_failures(["1"], sleep=sleeper)
    assert batch.call_count == 1 and sleeper.delays == [] and failed == ["1"]


def test_oversized_request_is_split_in_half():
    def fake_batch(ids):
        if len(ids) > 2:
            raise SippyError("HTTP 414", status=414)
        return _rows_for(ids)

    with patch.object(sippy, "_fetch_disruption_batch", side_effect=fake_batch) as batch:
        lookup, failed = fetch_disruption_data_with_failures(["1", "2", "3", "4"])
    assert sorted(lookup) == ["1", "2", "3", "4"] and failed == []
    assert [call[0][0] for call in batch.call_args_list] == [["1", "2", "3", "4"], ["1", "2"], ["3", "4"]]


def test_cache_is_written_after_each_batch_so_a_rerun_fetches_only_what_failed(tmp_path, monkeypatch):
    monkeypatch.setattr(sippy, "DISRUPTION_BATCH_SIZE", 2)
    cache = tmp_path / "disruption.json"
    writes = []
    real_write = sippy.write_json_atomic

    def recording_write(path, data, indent=None):
        writes.append(sorted(data))
        real_write(path, data, indent)

    def first_run(ids):
        if ids == ["3", "4"]:
            raise SippyError("HTTP 429", status=429)
        return _rows_for(ids)

    with patch.object(sippy, "write_json_atomic", side_effect=recording_write), \
            patch.object(sippy, "_fetch_disruption_batch", side_effect=first_run):
        lookup, failed = fetch_disruption_data_with_failures(
            ["1", "2", "3", "4", "5"], cache_path=str(cache), max_wait=0)
    assert failed == ["3", "4"]
    assert sorted(lookup) == ["1", "2", "5"]
    assert writes == [["1", "2"], ["1", "2", "5"]]
    assert set(json.loads(cache.read_text())) == {"1", "2", "5"}
    assert not [p for p in os.listdir(tmp_path) if p.endswith(".tmp")]

    with patch.object(sippy, "_fetch_disruption_batch", side_effect=_rows_for) as batch:
        lookup, failed = fetch_disruption_data_with_failures(
            ["1", "2", "3", "4", "5"], cache_path=str(cache))
    batch.assert_called_once_with(["3", "4"])
    assert sorted(lookup) == ["1", "2", "3", "4", "5"] and failed == []


def test_fetch_disruption_data_keeps_its_dict_contract_when_batches_fail():
    with patch.object(sippy, "_fetch_disruption_batch", side_effect=SippyError("HTTP 429", status=429)):
        assert fetch_disruption_data(["1"], max_wait=0) == {}


def test_disruption_batch_url_keeps_commas_and_batches_are_large():
    seen = []

    def fake_urlopen(url, timeout=None):
        seen.append(url)
        return _urlopen_returning({"rows": []})

    ids = [str(2100000000000000000 + i) for i in range(sippy.DISRUPTION_BATCH_SIZE + 1)]
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        fetch_disruption_data(ids)
    assert len(seen) == 2
    assert "job_run_names=%s,%s," % (ids[0], ids[1]) in seen[0]
    assert len(seen[0]) < 12000


def test_retry_after_seconds_parses_delays_dates_and_reset_headers():
    now = 1_800_000_000.0
    assert sippy._retry_after_seconds({"Retry-After": "12"}, now) == 12
    date = email.utils.formatdate(now + 30, usegmt=True)
    assert sippy._retry_after_seconds({"Retry-After": date}, now) == pytest.approx(30, abs=1)
    assert sippy._retry_after_seconds({"X-RateLimit-Reset": str(int(now + 45))}, now) == 45
    assert sippy._retry_after_seconds({"RateLimit-Reset": "20"}, now) == 20
    assert sippy._retry_after_seconds({"Retry-After": "soon"}, now) is None
    assert sippy._retry_after_seconds({}, now) is None
    assert sippy._retry_after_seconds(None, now) is None


def test_http_error_carries_status_and_retry_after():
    with patch("urllib.request.urlopen", side_effect=_http_error(429, {"Retry-After": "5"})):
        with pytest.raises(SippyError) as excinfo:
            fetch_runs("5.0", build_sippy_filter({}, SINCE), 10)
    assert excinfo.value.status == 429 and excinfo.value.retry_after == 5



def test_fetch_disruption_data_appends_lost_ids_to_failed():
    with patch.object(sippy, "fetch_disruption_data_with_failures",
                      return_value=({"1": []}, ["2", "3"])) as inner:
        failed = []
        assert sippy.fetch_disruption_data(["1", "2", "3"], failed=failed) == {"1": []}

    assert failed == ["2", "3"]
    assert inner.call_args[0][0] == ["1", "2", "3"]



def test_read_failure_without_a_message_names_the_exception():
    with patch("urllib.request.urlopen", side_effect=TimeoutError()):
        with pytest.raises(SippyError, match="failed to read from .*: TimeoutError$"):
            fetch_runs("5.0", build_sippy_filter({}, SINCE), 10)


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))

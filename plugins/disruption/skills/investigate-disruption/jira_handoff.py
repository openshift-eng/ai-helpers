"""Validate caller-supplied Jira matches against a completed investigation."""

import hashlib
import json
import re

import episode
from disruption_common import known_issues

BEFORE, AFTER = SIDES = ("before", "after")
RESULT_FILE = "result.json"
REPORT_FILE = "report.md"
QUERY_FILE = "jira-queries.json"
INVESTIGATION_FILE = "investigation.json"
ISSUE_KEY = re.compile(r"(?:TRT|OCPBUGS)-[1-9][0-9]*")
REASONS = {
    "credentials_unavailable": "Jira read credentials unavailable",
    "service_unavailable": "Jira read service unavailable",
}
BASE_VERDICTS = ("partially explained", "unresolved", "within historical range")
JIRA_FIELDS = {"known_issues", "jira_link", "verdict", "summary", "errors"}


class MatchError(ValueError):
    """A caller or adapter supplied invalid Jira match data."""


def unavailable():
    """Return the result fields for an investigation without Jira results."""
    return {"status": "unavailable", "demonstrated": [], "related": []}


def parse_matches(data, request):
    """Return structured Jira results and bounded diagnostics from a match object."""
    if not isinstance(data, dict) or type(data.get("complete")) is not bool:
        raise MatchError("Jira matches require a boolean complete and a matches array")
    matches = data.get("matches")
    if not isinstance(matches, list):
        raise MatchError("Jira matches require a matches array")
    reason = data.get("reason")
    errors = []
    if reason is not None:
        if not isinstance(reason, str) or reason not in REASONS or data["complete"]:
            raise MatchError("invalid Jira coverage reason")
        errors.append(REASONS[reason])
    result = unavailable()
    result["status"] = "complete" if data["complete"] else "partial" if matches or reason is None else "unavailable"
    candidates = {(row["job"], row["component"], row["url"]) for row in request["change_candidates"]}
    seen = set()
    for item in matches:
        if not isinstance(item, dict):
            raise MatchError("each Jira match must be an object")
        key, classification = item.get("key"), item.get("classification")
        if not isinstance(key, str) or not ISSUE_KEY.fullmatch(key) or key in seen:
            raise MatchError("invalid or duplicate Jira key")
        if classification not in ("demonstrated", "related"):
            raise MatchError("Jira classification must be demonstrated or related")
        seen.add(key)
        for field in ("signal", "job", "suspect_url", "evidence"):
            if field in item and not isinstance(item[field], str):
                raise MatchError("Jira match %s must be a string" % field)
        claimed = item.get("accounts_for_change", False)
        if type(claimed) is not bool:
            raise MatchError("Jira match accounts_for_change must be boolean")
        url = item.get("suspect_url")
        if url is not None and not episode.https_link(url, "github.com"):
            raise MatchError("Jira match suspect_url must be an HTTPS GitHub URL")
        signal_name, job = item.get("signal"), item.get("job")
        mechanisms = [m for m in request["mechanisms"] if m["signal"] == signal_name
                      and (job is None or m["job"] == job)]
        demonstrated = classification == "demonstrated" and len(mechanisms) == 1
        grounded = demonstrated and claimed and (
            mechanisms[0]["job"], mechanisms[0]["component"], url) in candidates
        kind = "demonstrated" if demonstrated else "related"
        evidence = ("Caller classified the issue as related." if classification == "related"
                    else "The issue has no uniquely matching recorded mechanism.")
        if demonstrated:
            evidence = "Caller matched the issue to an observed mechanism."
        if grounded:
            evidence = "Caller linked the observed mechanism to a recorded payload change candidate."
        result[kind].append(dict(key=key, url="https://" + known_issues.CLOUD_ID + "/browse/" + key,
                                 evidence=evidence, signal=signal_name if demonstrated else None,
                                 accounts_for_change=grounded))
    return result, errors


def apply_matches(result, baseline, jira, errors):
    """Replace the Jira-derived fields using the original evidence verdict."""
    verdict, summary = baseline["verdict"], baseline["summary"]
    if any(issue["accounts_for_change"] for issue in jira["demonstrated"]):
        verdict = "explained"
        summary = "A changed mechanism matches a tracked change that accounts for the increase."
    if result["budget_exhausted"]:
        summary += " The investigation reached a budget limit."
    result.update(verdict=verdict, summary=summary, known_issues=jira, errors=baseline["errors"] + errors)
    result.pop("jira_link", None)
    if len(jira["demonstrated"]) == 1:
        result["jira_link"] = jira["demonstrated"][0]["url"]


def evidence_digest(result, request, baseline, notes):
    """Bind the local query and baseline to the immutable result fields across finalizations."""
    evidence = {name: value for name, value in result.items() if name not in JIRA_FIELDS}
    data = json.dumps([evidence, request, baseline, notes], sort_keys=True, allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def read_object(path, label):
    """Read a local JSON object without including its contents in diagnostics."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ValueError("cannot read %s as JSON" % label) from error
    if not isinstance(data, dict):
        raise ValueError("%s must be a JSON object" % label)
    return data


def prepare_finalization(output, matches_path):
    """Load one investigation and return the updated result and original report notes."""
    result = read_object(output / RESULT_FILE, RESULT_FILE)
    request = read_object(output / QUERY_FILE, QUERY_FILE)
    state = read_object(output / INVESTIGATION_FILE, INVESTIGATION_FILE)
    finalization = state.get("jira_finalization")
    if not isinstance(finalization, dict) or type(finalization.get("version")) is not int or finalization["version"] != 1:
        raise ValueError("investigation.json lacks supported Jira finalization state")
    baseline, notes, cohorts = finalization.get("baseline"), state.get("notes"), state.get("cohorts")
    if (not isinstance(baseline, dict) or baseline.get("verdict") not in BASE_VERDICTS
            or not isinstance(baseline.get("summary"), str)
            or not isinstance(baseline.get("errors"), list)
            or not all(isinstance(error, str) for error in baseline["errors"])
            or not isinstance(notes, list) or not all(isinstance(note, str) for note in notes)
            or not isinstance(cohorts, dict)):
        raise ValueError("invalid Jira finalization state")
    if (type(result.get("schema_version")) is not int or result["schema_version"] != 1
            or not isinstance(result.get("known_issues"), dict)
            or not isinstance(result.get("errors"), list)
            or not isinstance(result.get("summary"), str)
            or result.get("verdict") not in (*BASE_VERDICTS, "explained")
            or not isinstance(request.get("mechanisms"), list)
            or not isinstance(request.get("change_candidates"), list)
            or any(request.get(field) != result.get(field) for field in ("episode", "mechanisms", "cohorts", "suspects"))
            or state.get("episode") != result.get("episode")
            or result.get("cohorts") != {side: cohorts.get(side) for side in SIDES}
            or finalization.get("evidence_digest") != evidence_digest(result, request, baseline, notes)):
        raise ValueError("result or Jira query context does not match the recorded investigation")
    if not (output / REPORT_FILE).is_file():
        raise ValueError("the investigation report is missing")
    jira, errors = parse_matches(read_object(matches_path, "Jira matches"), request)
    apply_matches(result, baseline, jira, errors)
    return result, notes

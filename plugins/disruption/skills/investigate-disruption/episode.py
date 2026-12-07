"""Validate the scan handoff and build links from its exact values."""

import math
import re
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlencode, urlsplit

DASHBOARD = "https://grafana-loki.ci.openshift.org/d/gEdw_aLvk/disruption-for-5-0-os-agnostic"
VARIANTS = {
    "Platform": "Platform", "Architecture": "Architecture", "Topology": "Topology",
    "Network": "Network", "IPMode": "NetworkStack", "UpgradeType": "Upgrade",
    "FeatureSet": "FeatureSet",
}
# The alert annotation fixture in tests/test_series.py defines these variable names.
DASHBOARD_FIELDS = {
    "platform": "Platform", "backend": "BackendName", "upgrade_type": "UpgradeType",
    "master_nodes_updated": "MasterNodesUpdated", "architectures": "Architecture",
    "topologies": "Topology", "networks": "Network", "releases": "Release",
}
PERCENTILES = ("P50", "P75", "P95")


def text(value, field):
    if not isinstance(value, str) or not value.strip() or any(ord(c) < 32 for c in value):
        raise ValueError("%s must be a nonempty string without control characters" % field)
    return value


def utc(value):
    """Read a handoff timestamp with an explicit timezone and normalize it to UTC."""
    value = text(value, "onset timestamp")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if parsed.tzinfo is None:
        raise ValueError("onset timestamps must include a UTC offset")
    return parsed.astimezone(timezone.utc)


def https_link(value, host):
    """Allow a plain HTTPS link on the requested host for reports."""
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 or c in '<>\\' for c in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    return value if parts.scheme == "https" and parts.netloc == host and parts.path.startswith("/") else None


def report_window(report_day, lookback):
    """Translate a report day into a lag-adjusted half-open observation window."""
    return report_day - timedelta(days=lookback), report_day


def dashboard_rule(episode):
    """Choose the longest lookback, with the highest percentile on a tie."""
    return max(episode["matched_rules"], key=lambda rule: (rule["lookback"], rule["percentile"]))


def load_episode(raw):
    """Return the normalized handoff, onset bounds, and Sippy variants."""
    if not isinstance(raw, dict):
        raise ValueError("episode must be a JSON object")
    fields = ("Release", "BackendName", "MasterNodesUpdated", *VARIANTS)
    episode = {key: text(raw.get(key), key) for key in fields}
    if not re.fullmatch(r"[0-9]+\.[0-9]+", episode["Release"]):
        raise ValueError("Release must be a major.minor release")
    report_date = text(raw.get("ReportDate"), "ReportDate")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", report_date):
        raise ValueError("ReportDate must be YYYY-MM-DD")
    report_day = datetime.combine(date.fromisoformat(report_date), time.min, timezone.utc)
    episode["ReportDate"] = report_date
    for key in ("Relevance", "JobRuns"):
        value = raw.get(key)
        if type(value) is not int or value < 0 or (key == "Relevance" and value > 10):
            raise ValueError("%s must be an integer in the V5 range" % key)
        episode[key] = value
    for key in ("episode_id", "compare_release"):
        if raw.get(key) is not None:
            episode[key] = text(raw[key], key)
    if "compare_release" in episode and not re.fullmatch(r"[0-9]+\.[0-9]+", episode["compare_release"]):
        raise ValueError("compare_release must be a major.minor release")

    rules = raw.get("matched_rules")
    if not isinstance(rules, list) or not rules:
        raise ValueError("matched_rules must be a nonempty array")
    episode["matched_rules"] = []
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("each matched rule must be an object")
        baseline, lookback, percentile, delta = (rule.get(k) for k in
                                                 ("baseline", "lookback", "percentile", "delta_seconds"))
        if baseline not in ("prev_ga", "14d") or type(lookback) is not int or lookback not in (3, 7):
            raise ValueError("matched rules require baseline prev_ga or 14d and lookback 3 or 7")
        if baseline == "prev_ga" and "compare_release" not in episode:
            raise ValueError("prev_ga matched rules require compare_release")
        if percentile not in PERCENTILES or type(delta) not in (float, int) or not math.isfinite(delta):
            raise ValueError("matched rules require P50, P75, or P95 and finite delta_seconds")
        key = (baseline, lookback, percentile)
        if key in seen:
            raise ValueError("duplicate matched rule for the same baseline, lookback, and percentile")
        seen.add(key)
        episode["matched_rules"].append(dict(baseline=baseline, lookback=lookback, percentile=percentile,
                                              delta_seconds=delta))

    if "onset_window" in raw:
        onset = raw["onset_window"]
        if not isinstance(onset, dict):
            raise ValueError("onset_window must be an object with start and end")
        start, end = utc(onset.get("start")), utc(onset.get("end"))
        if start >= end:
            raise ValueError("onset_window.start must precede onset_window.end")
    else:
        # The last observed day is ReportDate - 1. The exclusive upper bound
        # is midnight on ReportDate, so May 10 covers May 9 for one day.
        days = dashboard_rule(episode)["lookback"]
        start, end = report_window(report_day, days)
    if end - start > timedelta(days=90):
        raise ValueError("onset_window must span no more than 90 days")
    if "within_historical_range" in raw:
        if type(raw["within_historical_range"]) is not bool:
            raise ValueError("within_historical_range must be boolean when supplied")
        episode["within_historical_range"] = raw["within_historical_range"]
    variants = {sippy: episode[column] for column, sippy in VARIANTS.items()}
    return episode, (start, end), variants


def grafana_link(episode, onset):
    """Link to the dashboard with the selected rule and the observation window."""
    rule = dashboard_rule(episode)
    params = {"orgId": 1, "var-percentile": rule["percentile"], "var-lookback": rule["lookback"],
              "from": int(onset[0].timestamp() * 1000), "to": int(onset[1].timestamp() * 1000)}
    params.update({"var-" + name: episode[column] for name, column in DASHBOARD_FIELDS.items()})
    return DASHBOARD + "?" + urlencode(params)

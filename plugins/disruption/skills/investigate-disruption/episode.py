"""Validate the scan handoff and build links from its exact values."""

import math
import re
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlencode, urlsplit

from disruption_common.series import ALERT_LABEL_TO_GRAFANA, DISRUPTION_DASHBOARD_LABELS, DISRUPTION_DASHBOARD_URL

VARIANTS = {
    "Platform": "Platform", "Architecture": "Architecture", "Topology": "Topology",
    "Network": "Network", "IPMode": "NetworkStack", "UpgradeType": "Upgrade",
    "FeatureSet": "FeatureSet",
}
SERIES_DIMENSIONS = (*VARIANTS, "MasterNodesUpdated")
PERCENTILES = ("P50", "P75", "P95")
CENSUS_RADIUS = timedelta(days=7)
DISPLAY_PADDING = timedelta(days=14)
SERIES_FIELDS = {
    "Release": "release", "BackendName": "backend_name", "Platform": "platform",
    "Architecture": "architecture", "Topology": "topology", "Network": "network",
    "IPMode": "ip_mode", "UpgradeType": "upgrade_type", "MasterNodesUpdated": "master_nodes_updated",
    "FeatureSet": "feature_set", "Relevance": "relevance", "JobRuns": "job_runs", "ReportDate": "report_date",
}


def text(value, field):
    """Return the supplied string after checking that it is safe for handoff fields."""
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
    try:
        return report_day - timedelta(days=lookback), report_day
    except OverflowError as error:
        raise ValueError("lookback_days cannot be represented for the report date") from error


def dashboard_rule(episode):
    """Prefer non-placeholder rules, then the longest lookback and highest percentile."""
    return max(episode["matched_rules"],
               key=lambda rule: (not rule.get("placeholder", False), rule["lookback"], rule["percentile"]))


def matched_rules(rules, series, report_day):
    """Validate scan rules and retain their metadata in the result representation."""
    if not isinstance(rules, list) or not rules:
        raise ValueError("matched_rules must be a nonempty array")
    normalized = []
    seen = set()
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("each matched rule must be an object")
        baseline, percentile, delta = (rule.get(k) for k in ("baseline", "percentile", "delta_seconds"))
        lookback = rule.get("lookback_days" if series else "lookback")
        baselines = ("prev_ga", "days_ago") if series else ("prev_ga", "14d", "days_ago")
        if baseline not in baselines or type(lookback) is not int or lookback <= 0:
            raise ValueError("matched rules require a supported baseline and positive integer lookback_days")
        report_window(report_day, lookback)
        if percentile not in PERCENTILES or type(delta) not in (float, int) or not math.isfinite(delta):
            raise ValueError("matched rules require P50, P75, or P95 and finite delta_seconds")
        entry = dict(baseline=baseline, lookback=lookback, percentile=percentile, delta_seconds=delta)
        if series or "rule" in rule:
            entry["rule"] = text(rule.get("rule"), "rule")
        if series or "threshold_seconds" in rule:
            threshold = rule.get("threshold_seconds")
            if type(threshold) not in (int, float) or not math.isfinite(threshold) or threshold < 0:
                raise ValueError("threshold_seconds must be a finite nonnegative number")
            entry["threshold_seconds"] = threshold
        if series or "hold_reports" in rule:
            hold = rule.get("hold_reports")
            if type(hold) is not int or hold < 1:
                raise ValueError("hold_reports must be a positive integer")
            entry["hold_reports"] = hold
        if "placeholder" in rule:
            if type(rule["placeholder"]) is not bool:
                raise ValueError("placeholder must be boolean")
            entry["placeholder"] = rule["placeholder"]
        key = entry.get("rule") if series else (baseline, lookback, percentile)
        if key in seen:
            raise ValueError("duplicate matched rule")
        seen.add(key)
        normalized.append(entry)
    return normalized


def compare_release_for(raw, rules, series):
    """Get the common previous GA release for the matched lookbacks."""
    lookbacks = {rule["lookback"] for rule in rules if rule["baseline"] == "prev_ga"}
    if series and lookbacks:
        deltas = raw.get("deltas")
        if not isinstance(deltas, list) or not all(isinstance(delta, dict) for delta in deltas):
            raise ValueError("prev_ga matched rules require deltas with compare.release")
        releases = {}
        for delta in deltas:
            days = delta.get("lookback_days")
            if delta.get("baseline") != "prev_ga" or type(days) is not int or days not in lookbacks:
                continue
            compare = delta.get("compare")
            if days in releases or not isinstance(compare, dict):
                raise ValueError("each prev_ga lookback requires one delta with compare.release")
            releases[days] = text(compare.get("release"), "prev_ga compare.release")
        if releases.keys() != lookbacks or len(set(releases.values())) != 1:
            raise ValueError("prev_ga matched rules require a common compare.release across matched lookbacks")
        return next(iter(releases.values()))
    value = None if series else raw.get("compare_release")
    if lookbacks or value is not None:
        return text(value, "compare_release")
    return None


def within_history(ranges, rules):
    """Require affirmative history for every matched lookback and percentile."""
    if ranges is None:
        return False
    if not isinstance(ranges, list):
        raise ValueError("ranges must be an array or null")
    by_key = {}
    for item in ranges:
        if not isinstance(item, dict):
            raise ValueError("each range must be an object")
        days, percentile, within = (item.get(k) for k in ("lookback_days", "percentile", "within"))
        if type(days) is not int or days <= 0 or percentile not in PERCENTILES:
            raise ValueError("range requires a positive lookback_days and supported percentile")
        key = (days, percentile)
        if key in by_key or (within is not None and type(within) is not bool):
            raise ValueError("range requires a unique lookback and percentile with boolean or null within")
        by_key[key] = within
    return all(by_key.get((rule["lookback"], rule["percentile"])) is True for rule in rules)


def load_episode(raw):
    """Return the normalized handoff, UTC onset bounds, and exact Sippy variants."""
    if not isinstance(raw, dict):
        raise ValueError("episode must be a JSON object")
    series = "release" in raw
    values = {key: raw.get(source if series else key) for key, source in SERIES_FIELDS.items()}
    episode = {}
    for key, value in values.items():
        if key in ("Relevance", "JobRuns"):
            if type(value) is not int or value < 0 or (key == "Relevance" and value > 10):
                raise ValueError("%s must be an integer in the V5 range" % key)
            episode[key] = value
        elif series and key in SERIES_DIMENSIONS and value == "":
            # Sippy serializes nullable SeriesKey dimensions as empty strings.
            episode[key] = value
        else:
            episode[key] = text(value, SERIES_FIELDS[key] if series else key)
    if not re.fullmatch(r"[0-9]+\.[0-9]+", episode["Release"]):
        raise ValueError("release must be a major.minor release")
    report_date = episode["ReportDate"]
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", report_date):
        raise ValueError("report_date must be YYYY-MM-DD")
    report_day = datetime.combine(date.fromisoformat(report_date), time.min, timezone.utc)
    if raw.get("episode_id") is not None:
        episode["episode_id"] = text(raw["episode_id"], "episode_id")
    rules = matched_rules(raw.get("matched_rules"), series, report_day)
    episode["matched_rules"] = rules
    compare_release = compare_release_for(raw, rules, series)
    if compare_release is not None:
        if not re.fullmatch(r"[0-9]+\.[0-9]+", compare_release):
            raise ValueError("compare release must be a major.minor release")
        episode["compare_release"] = compare_release

    if "onset_window" in raw:
        onset = raw["onset_window"]
        if not isinstance(onset, dict):
            raise ValueError("onset_window must be an object with start and end")
        start, end = utc(onset.get("start")), utc(onset.get("end"))
        if start >= end:
            raise ValueError("onset_window.start must precede onset_window.end")
        if end - start > timedelta(days=90):
            raise ValueError("an explicit onset_window must span no more than 90 days")
    else:
        # The last observed day is ReportDate - 1. The exclusive upper bound
        # is midnight on ReportDate, so May 10 covers May 9 for one day.
        days = dashboard_rule(episode)["lookback"]
        start, end = report_window(report_day, days)
    try:
        start - CENSUS_RADIUS - timedelta(microseconds=1)
        end + CENSUS_RADIUS
    except OverflowError as error:
        raise ValueError("onset and surrounding census dates cannot be represented") from error
    if series:
        episode["within_historical_range"] = within_history(raw.get("ranges"), rules)
    elif "within_historical_range" in raw:
        if type(raw["within_historical_range"]) is not bool:
            raise ValueError("within_historical_range must be boolean when supplied")
        episode["within_historical_range"] = raw["within_historical_range"]
    variants = {sippy: episode[column] for column, sippy in VARIANTS.items()}
    return episode, (start, end), variants


def grafana_link(episode, onset, now=None):
    """Link to the selected rule with display-only context around onset."""
    now = now or datetime.now(timezone.utc)
    start, end = onset
    earliest = datetime.min.replace(tzinfo=timezone.utc)
    latest = datetime.max.replace(tzinfo=timezone.utc)
    report_day = datetime.combine(date.fromisoformat(episode["ReportDate"]), time.min, timezone.utc)
    display_start = max(start, earliest + DISPLAY_PADDING) - DISPLAY_PADDING
    padded_end = min(end, latest - DISPLAY_PADDING) + DISPLAY_PADDING
    display_end = max(end, min(now, max(report_day, padded_end)))
    rule = dashboard_rule(episode)
    params = {"orgId": 1, "var-percentile": rule["percentile"], "var-lookback": rule["lookback"],
              "from": int(display_start.timestamp() * 1000), "to": int(display_end.timestamp() * 1000)}
    labels = {label: episode[field] for field, label in SERIES_FIELDS.items()}
    labels["backend"] = episode["BackendName"]
    params.update({"var-" + ALERT_LABEL_TO_GRAFANA[label]: labels[label] for label in DISRUPTION_DASHBOARD_LABELS})
    return DISRUPTION_DASHBOARD_URL + "?" + urlencode(params)

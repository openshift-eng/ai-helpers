"""Timeline (interval) file loading and backend selection shared by the skills."""
import json
import os
from datetime import datetime

from disruption_common.series import expand_backend_selectors


def backend_matches_filter(backend_name, backend_filter):
    """True when backend_name is one of the exact names backend_filter selects.

    A full connection name matches only itself. A bare base matches only
    `{base}-new-connections` and `{base}-reused-connections`, not localhost,
    http1/http2, service-network, internal-lb, or cache derivatives.
    """
    if not backend_filter:
        return True
    return backend_name in expand_backend_selectors(backend_filter)


def parse_ts(ts_str):
    """Parse an ISO timestamp string to datetime."""
    return datetime.fromisoformat(ts_str.replace("Z", "+00:00"))


def _validate_item(item):
    """Check the interval shape and return the timezone modes it uses."""
    if not isinstance(item, dict):
        raise ValueError("expected an interval object")
    if not isinstance(item.get("from"), str):
        raise ValueError("expected a string from timestamp")
    end = item.get("to")
    if ((end is not None and not isinstance(end, str))
            or any(field in item and not isinstance(item[field], str) for field in ("source", "level"))):
        raise ValueError("invalid interval timestamp, source, or level")
    locator, message = item.get("locator", {}), item.get("message", {})
    if not isinstance(locator, dict) or not isinstance(message, dict):
        raise ValueError("expected locator and message objects")
    keys = locator.get("keys", {})
    if not isinstance(keys, dict) or not all(isinstance(value, str) for value in keys.values()):
        raise ValueError("expected string locator values")
    if any(field in message and not isinstance(message[field], str) for field in ("humanMessage", "reason")):
        raise ValueError("expected message text")
    if (end is None and item.get("source") == "Disruption" and item.get("level") in ("Error", "Warning")
            and keys.get("backend-disruption-name")):
        raise ValueError("expected a string end timestamp for measured disruption")
    try:
        return {parse_ts(timestamp).tzinfo is not None for timestamp in (item["from"], end) if timestamp is not None}
    except ValueError as error:
        raise ValueError("expected ISO interval timestamps") from error


def load_items(paths):
    """Load and merge items from one or more timeline JSON files.

    Items are tagged with a _phase based on file ordering. Timeline files are
    sorted by filename timestamp: with two or more, the first is the upgrade
    phase and the rest are the conformance/e2e-test phase. The file names do
    not say which phase they hold, so a lone file (a non-upgrade job, or an
    upgrade job whose other timeline failed to download) is "unknown".
    """
    sorted_paths = sorted(paths, key=lambda p: os.path.basename(p))
    all_items = []
    timezone_modes = set()
    for idx, path in enumerate(sorted_paths):
        if len(sorted_paths) == 1:
            phase = "unknown"
        else:
            phase = "upgrade" if idx == 0 else "conformance"
        with open(path) as fh:
            data = json.load(fh)
        items = data.get("items", []) if isinstance(data, dict) else data
        if not isinstance(items, list):
            raise ValueError("invalid timeline %s: expected an items array" % os.path.basename(path))
        for index, item in enumerate(items):
            try:
                timezone_modes.update(_validate_item(item))
                if len(timezone_modes) > 1:
                    raise ValueError("mixed timestamps with and without UTC offsets")
            except ValueError as error:
                raise ValueError("invalid timeline %s item %d: %s" % (os.path.basename(path), index, error)) from error
            item["_phase"] = phase
            item["_source_file"] = path
        all_items.extend(items)
    return all_items

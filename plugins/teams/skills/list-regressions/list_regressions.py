#!/usr/bin/env python3
"""
Script to fetch regression data for OpenShift components.

Usage:
    python3 list_regressions.py --view <view> [--components comp1 comp2 ...] [--exclude-components comp1 comp2 ...] [--short]
    python3 list_regressions.py --view <view> --team "Team Name" [--short]
    python3 list_regressions.py --view <view> --test-name "exact test name"
    python3 list_regressions.py --view <view> --test-name-contains "substring"

Example:
    python3 list_regressions.py --view 4.17-main
    python3 list_regressions.py --view 4.21-main --components Monitoring etcd
    python3 list_regressions.py --view 4.21-main --team "API Server"
    python3 list_regressions.py --view 4.21-main --short
    python3 list_regressions.py --view 4.22-main --test-name "[Monitor:kubelet-container-restarts]..."
    python3 list_regressions.py --view 4.22-main --test-name-contains "openshift-machine-config-operator"
"""

import argparse
import os
import json
import re
import sys
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path


def get_team_components(team_name: str) -> list:
    """
    Get the list of components for a given team from team_component_map.json.

    Args:
        team_name: Name of the team (case-sensitive)

    Returns:
        List of component names for the team

    Raises:
        FileNotFoundError: If the mapping file doesn't exist
        KeyError: If the team is not found in the mapping
        ValueError: If the mapping file is invalid
    """
    # Get path to team_component_map.json (relative to this script)
    script_dir = Path(__file__).parent
    plugin_dir = script_dir.parent.parent
    mapping_path = plugin_dir / "team_component_map.json"

    if not mapping_path.exists():
        raise FileNotFoundError(f"Team component mapping file not found at {mapping_path}")

    try:
        with open(mapping_path, 'r') as f:
            mapping_data = json.load(f)
    except json.JSONDecodeError as e:
        raise ValueError(f"Failed to parse team component mapping file: {e}")

    teams = mapping_data.get("teams", {})

    if team_name not in teams:
        available_teams = sorted(teams.keys())
        raise KeyError(f"Team '{team_name}' not found in mapping. Available teams: {', '.join(available_teams)}")

    # Extract components from team object
    team_data = teams[team_name]
    if isinstance(team_data, dict):
        return team_data.get("components", [])
    else:
        # Fallback for old format (simple array)
        return team_data


def calculate_hours_between(start_timestamp: str, end_timestamp: str) -> int:
    """
    Calculate the number of hours between two timestamps, rounded to the nearest hour.
    
    Args:
        start_timestamp: ISO format timestamp string (e.g., "2025-09-26T00:02:51.385944Z")
        end_timestamp: ISO format timestamp string (e.g., "2025-09-27T12:04:24.966914Z")
    
    Returns:
        Number of hours between the timestamps, rounded to the nearest hour
    
    Raises:
        ValueError: If timestamp parsing fails
    """
    start_time = datetime.fromisoformat(start_timestamp.replace('Z', '+00:00'))
    end_time = datetime.fromisoformat(end_timestamp.replace('Z', '+00:00'))
    
    time_diff = end_time - start_time
    return round(time_diff.total_seconds() / 3600)


def extract_release_from_view(view: str) -> str:
    match = re.match(r'(\d+\.\d+)', view)
    if not match:
        raise ValueError(f"Cannot extract release from view name '{view}'. Expected format like '4.22-main'.")
    return match.group(1)


def filter_by_view(data: list, view_name: str) -> list:
    """
    Filter regressions to only those present in the specified view, and replace
    top-level opened/closed fields with view-specific timestamps.

    Args:
        data: List of regression dictionaries
        view_name: View name to filter by (e.g., "4.22-main")

    Returns:
        Filtered list of regressions with view-specific open/closed status
    """
    filtered = []
    for regression in data:
        views = regression.get('views', [])
        matching_view = None
        for v in views:
            if v.get('view_name') == view_name:
                matching_view = v
                break

        if matching_view is None:
            continue

        regression['opened'] = matching_view.get('opened_at', regression.get('opened'))

        closed_at = matching_view.get('closed_at')
        if isinstance(closed_at, dict):
            if closed_at.get('Valid') is True:
                regression['closed'] = closed_at.get('Time')
            else:
                regression['closed'] = None
        elif matching_view.get('active') is True:
            regression['closed'] = None
        else:
            regression['closed'] = closed_at

        filtered.append(regression)

    print(f"Filtered to {len(filtered)} regressions for view: {view_name}", file=sys.stderr)
    return filtered


def fetch_regressions(release: str) -> dict:
    """
    Fetch regression data from the component health API.
    
    Args:
        release: The release version (e.g., "4.17", "4.16")
    
    Returns:
        Dictionary containing the regression data
    
    Raises:
        urllib.error.URLError: If the request fails
    """
    # Construct the base URL
    base_url = f"https://sippy.dptools.openshift.org/api/component_readiness/regressions"
    
    # Build query parameters
    params = [f"release={release}"]
    
    url = f"{base_url}?{'&'.join(params)}"
    
    print(f"Fetching regressions from: {url}", file=sys.stderr)
    
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            if response.status == 200:
                data = json.loads(response.read().decode('utf-8'))
                return data
            else:
                raise Exception(f"HTTP {response.status}: {response.reason}")
    except urllib.error.HTTPError as e:
        print(f"HTTP Error {e.code}: {e.reason}", file=sys.stderr)
        raise
    except urllib.error.URLError as e:
        print(f"URL Error: {e.reason}", file=sys.stderr)
        raise
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        raise


def component_matches(component: str, requested: str) -> bool:
    """
    Check whether a regression's component matches a requested component filter.

    Sippy component names can be hierarchical, using " / " as a separator
    (e.g. "Installer / openshift-installer", "Networking / ovn-kubernetes").
    A requested filter matches (case-insensitively) when it equals:
      - the full component name (e.g. "Installer / openshift-installer"), or
      - any segment of the hierarchy (e.g. "Installer" matches
        "Installer / openshift-installer"; "Networking" matches both
        "Networking / ovn-kubernetes" and "Networking / router").

    Args:
        component: Component name from the regression record
        requested: Component filter provided by the user

    Returns:
        True if the filter matches the component
    """
    component_lower = component.lower()
    requested_lower = requested.lower()

    if component_lower == requested_lower:
        return True

    segments = [segment.strip() for segment in component_lower.split('/')]
    return requested_lower in segments


def filter_by_components(data: list, components: list = None) -> list:
    """
    Filter regression data by component names.

    Component filters are matched hierarchically: requesting "Installer"
    also covers "Installer / openshift-installer"; requesting "Networking"
    covers "Networking / ovn-kubernetes", "Networking / router", etc.

    Args:
        data: List of regression dictionaries
        components: Optional list of component names to filter by
    
    Returns:
        Filtered list of regressions matching the specified components
    """
    # Always filter out regressions with empty component names
    # These are legacy prior to a code change to ensure it is always set.
    filtered = [
        regression for regression in data
        if regression.get('component', '') != ''
    ]
    
    # If no specific components requested, return all non-empty components
    if not components:
        return filtered
    
    # Further filter by specified components (hierarchy-aware matching)
    filtered = [
        regression for regression in filtered
        if any(component_matches(regression.get('component', ''), requested)
               for requested in components)
    ]
    
    print(f"Filtered to {len(filtered)} regressions for components: {', '.join(components)}", 
          file=sys.stderr)
    
    return filtered


def exclude_components(data: list, excluded: list = None) -> tuple[list, dict]:
    """
    Drop regressions whose component matches an excluded component filter.

    Matching is the same as for --components (see component_matches). Call
    this after the view filter, so the per-filter counts reflect the view's
    open/closed state.

    Args:
        data: List of regression dictionaries
        excluded: Optional list of component filters to exclude

    Returns:
        Tuple of (retained regressions, per-filter counts of what was dropped:
        total, open and open_untriaged regressions matching that filter)
    """
    if not excluded:
        return data, {}

    counts = {name: {"total": 0, "open": 0, "open_untriaged": 0} for name in excluded}
    retained = []
    for regression in data:
        matched = [name for name in excluded
                   if component_matches(regression.get('component', ''), name)]
        if not matched:
            retained.append(regression)
            continue
        is_open = regression.get('closed') is None
        for name in matched:
            counts[name]["total"] += 1
            if is_open:
                counts[name]["open"] += 1
                if not regression.get('triages'):
                    counts[name]["open_untriaged"] += 1

    print(f"Excluded {len(data) - len(retained)} regressions for components: {', '.join(excluded)}",
          file=sys.stderr)

    return retained, counts


def filter_by_test_name(data: list, test_name: str = None, test_name_contains: str = None) -> list:
    """
    Filter regression data by test name.

    Args:
        data: List of regression dictionaries
        test_name: Exact test name to match (case-sensitive)
        test_name_contains: Substring to match within test names (case-insensitive)

    Returns:
        Filtered list of regressions matching the test name criteria
    """
    if not test_name and not test_name_contains:
        return data

    filtered = []
    for regression in data:
        reg_test_name = regression.get('test_name', '')
        if test_name and reg_test_name == test_name:
            filtered.append(regression)
        elif test_name_contains and test_name_contains.lower() in reg_test_name.lower():
            filtered.append(regression)

    print(f"Filtered to {len(filtered)} regressions by test name", file=sys.stderr)
    return filtered


def simplify_time_field(value):
    """
    Simplify a single time field from nested structure to timestamp or null.

    Converts from: {"Time": "2025-09-27T12:04:24.966914Z", "Valid": true}
    To either the timestamp string (if Valid is true) or None (if Valid is false).
    Non-dict values are returned as-is.
    """
    if isinstance(value, dict):
        if value.get('Valid') is True:
            return value.get('Time')
        else:
            return None
    return value


def simplify_time_fields(data: list) -> list:
    """
    Simplify time fields in regression data.

    Converts time fields from a nested structure like:
      {"Time": "2025-09-27T12:04:24.966914Z", "Valid": true}
    to either:
      - The timestamp string if Valid is true
      - null if Valid is false

    This applies to fields: 'closed', 'last_failure' on regressions,
    and 'resolved' on triage objects.

    Args:
        data: List of regression dictionaries

    Returns:
        List of regressions with simplified time fields
    """
    time_fields = ['closed', 'last_failure']

    for regression in data:
        for field in time_fields:
            if field in regression:
                regression[field] = simplify_time_field(regression[field])

        # Simplify 'resolved' field on triage objects
        for triage in regression.get('triages', []):
            if 'resolved' in triage:
                triage['resolved'] = simplify_time_field(triage['resolved'])

    return data


def filter_by_date_range(regressions: list, start_date: str = None, end_date: str = None) -> list:
    """
    Filter regressions by date range.
    
    Args:
        regressions: List of regression dictionaries
        start_date: Start date in YYYY-MM-DD format. Filters out regressions closed before this date.
        end_date: End date in YYYY-MM-DD format. Filters out regressions opened after this date.
    
    Returns:
        Filtered list of regressions
        
    Note:
        - If start_date is provided: excludes regressions that were closed before start_date
        - If end_date is provided: excludes regressions that were opened after end_date
        - This allows filtering to a development window (e.g., from development_start to GA)
    """
    if not start_date and not end_date:
        return regressions
    
    filtered = []
    
    for regression in regressions:
        # Skip if opened after end_date
        if end_date and regression.get('opened'):
            opened_date = regression['opened'].split('T')[0]  # Extract YYYY-MM-DD
            if opened_date > end_date:
                continue
        
        # Skip if closed before start_date
        if start_date and regression.get('closed'):
            closed_date = regression['closed'].split('T')[0]  # Extract YYYY-MM-DD
            if closed_date < start_date:
                continue
        
        filtered.append(regression)
    
    return filtered


def remove_unnecessary_fields(regressions: list) -> list:
    """
    Remove unnecessary fields from regressions to reduce response size.
    
    Removes 'links' and 'test_id' fields from each regression object.
    
    Args:
        regressions: List of regression dictionaries
    
    Returns:
        List of regression dictionaries with unnecessary fields removed
    """
    for regression in regressions:
        regression.pop('links', None)
        regression.pop('test_id', None)
        regression.pop('views', None)
    
    return regressions


def exclude_suspected_infra_regressions(regressions: list) -> tuple[list, int]:
    """
    Filter out suspected infrastructure-related mass regressions.
    
    This is an imprecise attempt to filter out mass regressions caused by infrastructure
    issues which the TRT handles via a separate mechanism. These
    mass incidents typically result in many short-lived regressions being opened and
    closed on the same day.
    
    Algorithm:
    1. First pass: Count how many short-lived regressions (closed within 96 hours of opening)
       were closed on each date.
    2. Second pass: Filter out regressions that:
       - Were closed within 96 hours of being opened, AND
       - Were closed on a date where >50 short-lived regressions were closed
    
    Args:
        regressions: List of regression dictionaries
    
    Returns:
        Tuple of (filtered_regressions, count_of_filtered_regressions)
    """
    # First pass: Track count of short-lived regressions closed on each date
    short_lived_closures_by_date = {}
    
    for regression in regressions:
        opened = regression.get('opened')
        closed = regression.get('closed')
        
        # Skip if not closed or missing opened timestamp
        if not closed or not opened:
            continue
        
        try:
            # Calculate how long the regression was open
            hours_open = calculate_hours_between(opened, closed)
            
            # If closed within 96 hours, increment counter for the closed date
            if hours_open <= 96:
                closed_date = closed.split('T')[0]  # Extract YYYY-MM-DD
                short_lived_closures_by_date[closed_date] = short_lived_closures_by_date.get(closed_date, 0) + 1
        except (ValueError, KeyError, TypeError):
            # Skip if timestamp parsing fails
            continue
    
    # Second pass: Filter out suspected infra regressions
    filtered_regressions = []
    filtered_count = 0
    
    for regression in regressions:
        opened = regression.get('opened')
        closed = regression.get('closed')
        
        # Keep open regressions
        if not closed or not opened:
            filtered_regressions.append(regression)
            continue
        
        try:
            # Calculate how long the regression was open
            hours_open = calculate_hours_between(opened, closed)
            closed_date = closed.split('T')[0]  # Extract YYYY-MM-DD
            
            # Filter out if:
            # 1. Was closed within 96 hours, AND
            # 2. More than 50 short-lived regressions were closed on that date
            if hours_open <= 96 and short_lived_closures_by_date.get(closed_date, 0) > 50:
                filtered_count += 1
                continue
            
            # Keep this regression
            filtered_regressions.append(regression)
        except (ValueError, KeyError, TypeError):
            # If timestamp parsing fails, keep the regression
            filtered_regressions.append(regression)
    
    return filtered_regressions, filtered_count


def group_by_component(data: list) -> dict:
    """
    Group regressions by component name and split into open/closed.
    
    Args:
        data: List of regression dictionaries
    
    Returns:
        Dictionary mapping component names to objects containing open and closed regression lists
    """
    components = {}
    
    for regression in data:
        component = regression.get('component', 'Unknown')
        if component not in components:
            components[component] = {
                "open": [],
                "closed": []
            }
        
        # Split based on whether closed field is null
        if regression.get('closed') is None:
            components[component]["open"].append(regression)
        else:
            components[component]["closed"].append(regression)
    
    # Sort component names for consistent output
    return dict(sorted(components.items()))


def calculate_summary(regressions: list, filtered_suspected_infra: int = 0) -> dict:
    """
    Calculate summary statistics for a list of regressions.
    
    Args:
        regressions: List of regression dictionaries
        filtered_suspected_infra: Count of regressions filtered out as suspected infrastructure issues
    
    Returns:
        Dictionary containing summary statistics with nested open/closed totals, triaged counts,
        and average time to triage
    """
    total = 0
    open_total = 0
    open_triaged = 0
    open_triage_times = []
    open_times = []
    closed_total = 0
    closed_triaged = 0
    closed_triage_times = []
    resolve_times = []

    # Get current time for calculating open duration
    current_time = datetime.now(timezone.utc)
    current_time_str = current_time.isoformat().replace('+00:00', 'Z')

    # Single pass through all regressions
    for regression in regressions:
        total += 1
        triages = regression.get('triages', [])
        is_triaged = bool(triages)

        # Calculate time to triage if regression is triaged
        time_to_triage_hrs = None
        if is_triaged and regression.get('opened'):
            try:
                # Find earliest triage timestamp
                earliest_triage_time = min(
                    t['created_at'] for t in triages if t.get('created_at')
                )

                # Calculate difference in hours
                time_to_triage_hrs = calculate_hours_between(
                    regression['opened'],
                    earliest_triage_time
                )
            except (ValueError, KeyError, TypeError):
                # Skip if timestamp parsing fails
                pass

        # It is common for a triage to be reused as new regressions appear, which makes this a very tricky case to calculate time to triage.
        # If you triaged a first round of regressions, then added more 24 hours later, we don't actually know when you triaged them in the db.
        # Treating them as if they were immediately triaged would skew results.
        # Best we can do is ignore these from consideration. They will count as if they got triaged, but we have no idea what to do with the time to triage.
        if regression.get('closed') is None:
            # Open regression
            open_total += 1
            if is_triaged:
                open_triaged += 1
                if time_to_triage_hrs is not None and time_to_triage_hrs > 0:
                    open_triage_times.append(time_to_triage_hrs)

            # Calculate how long regression has been open
            if regression.get('opened'):
                try:
                    time_open_hrs = calculate_hours_between(
                        regression['opened'],
                        current_time_str
                    )
                    # Only include positive time differences
                    if time_open_hrs > 0:
                        open_times.append(time_open_hrs)
                except (ValueError, KeyError, TypeError):
                    # Skip if timestamp parsing fails
                    pass
        else:
            # Closed regression
            closed_total += 1
            if is_triaged:
                closed_triaged += 1
                if time_to_triage_hrs is not None and time_to_triage_hrs > 0:
                    closed_triage_times.append(time_to_triage_hrs)

                # Calculate time to resolve using triage resolved timestamp
                # This measures regression opened -> triage resolved (JIRA bug completed),
                # which is a better indicator of team response time than waiting for
                # the regression to close (bad data rolling off can lag by a week+).
                if regression.get('opened') and triages:
                    try:
                        # Find earliest resolved timestamp among triages
                        resolved_times = [
                            t['resolved'] for t in triages
                            if t.get('resolved')
                        ]
                        if resolved_times:
                            earliest_resolved = min(resolved_times)
                            time_to_resolve_hrs = calculate_hours_between(
                                regression['opened'],
                                earliest_resolved
                            )
                            if time_to_resolve_hrs > 0:
                                resolve_times.append(time_to_resolve_hrs)
                    except (ValueError, KeyError, TypeError):
                        # Skip if timestamp parsing fails
                        pass

    # Calculate averages and maximums
    open_avg_triage_time = round(sum(open_triage_times) / len(open_triage_times)) if open_triage_times else None
    open_max_triage_time = max(open_triage_times) if open_triage_times else None
    open_avg_time = round(sum(open_times) / len(open_times)) if open_times else None
    open_max_time = max(open_times) if open_times else None
    closed_avg_triage_time = round(sum(closed_triage_times) / len(closed_triage_times)) if closed_triage_times else None
    closed_max_triage_time = max(closed_triage_times) if closed_triage_times else None
    resolve_avg_time = round(sum(resolve_times) / len(resolve_times)) if resolve_times else None
    resolve_max_time = max(resolve_times) if resolve_times else None

    # Calculate triage percentages
    total_triaged = open_triaged + closed_triaged
    triage_percentage = round((total_triaged / total * 100), 1) if total > 0 else 0
    open_triage_percentage = round((open_triaged / open_total * 100), 1) if open_total > 0 else 0
    closed_triage_percentage = round((closed_triaged / closed_total * 100), 1) if closed_total > 0 else 0

    # Calculate overall time to triage (combining open and closed)
    all_triage_times = open_triage_times + closed_triage_times
    overall_avg_triage_time = round(sum(all_triage_times) / len(all_triage_times)) if all_triage_times else None
    overall_max_triage_time = max(all_triage_times) if all_triage_times else None

    return {
        "total": total,
        "triaged": total_triaged,
        "triage_percentage": triage_percentage,
        "filtered_suspected_infra_regressions": filtered_suspected_infra,
        "time_to_triage_hrs_avg": overall_avg_triage_time,
        "time_to_triage_hrs_max": overall_max_triage_time,
        "time_to_resolve_hrs_avg": resolve_avg_time,
        "time_to_resolve_hrs_max": resolve_max_time,
        "open": {
            "total": open_total,
            "triaged": open_triaged,
            "triage_percentage": open_triage_percentage,
            "time_to_triage_hrs_avg": open_avg_triage_time,
            "time_to_triage_hrs_max": open_max_triage_time,
            "open_hrs_avg": open_avg_time,
            "open_hrs_max": open_max_time
        },
        "closed": {
            "total": closed_total,
            "triaged": closed_triaged,
            "triage_percentage": closed_triage_percentage,
            "time_to_triage_hrs_avg": closed_avg_triage_time,
            "time_to_triage_hrs_max": closed_max_triage_time,
            "time_to_resolve_hrs_avg": resolve_avg_time,
            "time_to_resolve_hrs_max": resolve_max_time
        }
    }


def add_component_summaries(components: dict) -> dict:
    """
    Add summary statistics to each component object.
    
    Args:
        components: Dictionary mapping component names to objects containing open and closed regression lists
    
    Returns:
        Dictionary with summaries added to each component
    """
    for component, component_data in components.items():
        # Combine open and closed to get all regressions for this component
        all_regressions = component_data["open"] + component_data["closed"]
        component_data["summary"] = calculate_summary(all_regressions)
    
    return components


def format_output(data: dict) -> str:
    """
    Format the regression data for output.

    Args:
        data: Dictionary containing regression data with keys:
            - 'summary': Overall statistics (total, open, closed)
            - 'components': Dictionary mapping component names to objects with:
                - 'summary': Per-component statistics
                - 'open': List of open regression objects
                - 'closed': List of closed regression objects

    Returns:
        Formatted JSON string output
    """
    return json.dumps(data, indent=2)


def main():
    parser = argparse.ArgumentParser(
        description='Fetch regression data for OpenShift components',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # List all regressions for a view
  %(prog)s --view 4.17-main

  # Filter by specific components
  %(prog)s --view 4.21-main --components Monitoring "kube-apiserver"

  # Filter by multiple components
  %(prog)s --view 4.21-main --components Monitoring etcd "kube-apiserver"

  # All components except some (exclusion wins over --components)
  %(prog)s --view 4.21-main --exclude-components "Networking / ovn-kubernetes" Monitoring

  # Short output mode (summaries only, no regression data)
  %(prog)s --view 4.17-main --short

  # Find all regressions for a specific test (across all variants)
  %(prog)s --view 4.22-main --test-name "exact test name here"

  # Find regressions with test names containing a substring
  %(prog)s --view 4.22-main --test-name-contains "openshift-machine-config-operator"
        """
    )

    parser.add_argument(
        '--view',
        type=str,
        required=True,
        help='View name (e.g., "4.22-main", "4.17-main"). Release is derived from this.'
    )
    
    parser.add_argument(
        '--components',
        type=str,
        nargs='+',
        default=None,
        help='Filter by component names (space-separated list, case-insensitive, '
             'hierarchy-aware: "Installer" also matches "Installer / openshift-installer", '
             '"Networking" matches "Networking / ovn-kubernetes", "Networking / router", etc.)'
    )

    parser.add_argument(
        '--exclude-components',
        type=str,
        nargs='+',
        default=None,
        help='Exclude regressions of these components (space-separated list, same matching as '
             '--components). Applied after every other filter; exclusion wins over --components '
             'and --team. The output gains an "excluded_components" object with per-filter counts.'
    )

    parser.add_argument(
        '--team',
        type=str,
        default=None,
        help='Filter by team name (looks up all components for the team). Mutually exclusive with --components.'
    )

    parser.add_argument(
        '--start',
        type=str,
        default=None,
        help='Start date for filtering (YYYY-MM-DD format, e.g., "2022-03-10"). Filters out regressions closed before this date.'
    )
    
    parser.add_argument(
        '--end',
        type=str,
        default=None,
        help='End date for filtering (YYYY-MM-DD format, e.g., "2022-08-10"). Filters out regressions opened after this date.'
    )
    
    parser.add_argument(
        '--test-name',
        type=str,
        default=None,
        help='Filter by exact test name (case-sensitive). Returns only regressions for this specific test across all variants.'
    )

    parser.add_argument(
        '--test-name-contains',
        type=str,
        default=None,
        help='Filter by test name substring (case-insensitive). Returns regressions whose test name contains this string.'
    )

    parser.add_argument(
        '--short',
        action='store_true',
        help='Short output mode: exclude regression data, only include summaries'
    )
    args = parser.parse_args()

    # Validate mutually exclusive arguments
    if args.team and args.components:
        print("Error: --team and --components are mutually exclusive. Use one or the other.", file=sys.stderr)
        return 1

    test_name_filter = args.test_name or args.test_name_contains
    if test_name_filter and (args.team or args.components):
        print("Error: --test-name/--test-name-contains cannot be combined with --team or --components. "
              "Test name filtering searches across all components.", file=sys.stderr)
        return 1

    if args.test_name and args.test_name_contains:
        print("Error: --test-name and --test-name-contains are mutually exclusive. Use one or the other.", file=sys.stderr)
        return 1

    # Extract release from view name
    try:
        release = extract_release_from_view(args.view)
        print(f"Derived release '{release}' from view '{args.view}'", file=sys.stderr)
    except ValueError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 1

    # If team is specified, look up components for that team
    components_to_filter = args.components
    team_name = None
    if args.team:
        try:
            team_name = args.team
            components_to_filter = get_team_components(args.team)
            if not components_to_filter:
                print(f"Error: Team '{args.team}' has no OCPBUGS components mapped.", file=sys.stderr)
                print(f"The team may not exist or has no components assigned.", file=sys.stderr)
                return 1
            print(f"Team '{args.team}' has {len(components_to_filter)} components: {', '.join(components_to_filter)}", file=sys.stderr)
        except (FileNotFoundError, KeyError, ValueError) as e:
            print(f"Error resolving team components: {e}", file=sys.stderr)
            return 1

    try:
        # Fetch regressions using derived release
        regressions = fetch_regressions(release)
        if args.exclude_components and not isinstance(regressions, list):
            # An error payload must not look like an empty, fully excluded inventory.
            print("Error: unexpected response from the regressions API (expected a list).", file=sys.stderr)
            return 1

        # Filter by components (always called to remove empty component names)
        if isinstance(regressions, list):
            regressions = filter_by_components(regressions, components_to_filter)

        # Filter by test name if specified
        if isinstance(regressions, list) and (args.test_name or args.test_name_contains):
            regressions = filter_by_test_name(regressions, args.test_name, args.test_name_contains)

        # Filter by view and apply view-specific open/closed status
        if isinstance(regressions, list):
            regressions = filter_by_view(regressions, args.view)

        # Simplify time field structures (closed, last_failure)
        if isinstance(regressions, list):
            regressions = simplify_time_fields(regressions)

        # Filter by date range (to focus on development window)
        if isinstance(regressions, list):
            regressions = filter_by_date_range(regressions, args.start, args.end)

        # Remove unnecessary fields to reduce response size
        if isinstance(regressions, list):
            regressions = remove_unnecessary_fields(regressions)

        # Filter out suspected infrastructure regressions
        filtered_infra_count = 0
        if isinstance(regressions, list):
            regressions, filtered_infra_count = exclude_suspected_infra_regressions(regressions)
            print(f"Filtered out {filtered_infra_count} suspected infrastructure regressions", 
                  file=sys.stderr)

        # Drop excluded components last, so the counts describe what would otherwise be listed
        excluded_counts = {}
        if isinstance(regressions, list) and args.exclude_components:
            regressions, excluded_counts = exclude_components(regressions, args.exclude_components)

        # Group regressions by component
        if isinstance(regressions, list):
            components = group_by_component(regressions)
        else:
            components = {}

        # Add summaries to each component
        if isinstance(components, dict):
            components = add_component_summaries(components)

        # Calculate overall summary statistics from all regressions
        all_regressions = []
        for comp_data in components.values():
            all_regressions.extend(comp_data["open"])
            all_regressions.extend(comp_data["closed"])
        
        overall_summary = calculate_summary(all_regressions, filtered_infra_count)

        # Construct output with summary and components
        # If --team is specified, include both team summary and per-component breakdown
        if team_name:
            components_short = {}
            for component_name, component_data in components.items():
                components_short[component_name] = {
                    "summary": component_data["summary"]
                }
            output_data = {
                "team": team_name,
                "summary": overall_summary,
                "components": components_short
            }
        # If --short flag is specified, remove regression data from components
        elif args.short:
            # Create a copy of components with only summaries
            components_short = {}
            for component_name, component_data in components.items():
                components_short[component_name] = {
                    "summary": component_data["summary"]
                }
            output_data = {
                "summary": overall_summary,
                "components": components_short
            }
        else:
            output_data = {
                "summary": overall_summary,
                "components": components
            }

        if args.exclude_components:
            output_data["excluded_components"] = excluded_counts

        # Format and print output
        output = format_output(output_data)
        print(output)

        return 0
    
    except Exception as e:
        print(f"Failed to fetch regressions: {e}", file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())


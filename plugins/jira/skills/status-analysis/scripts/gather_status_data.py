#!/usr/bin/env python3
"""
Status Data Gatherer for Weekly Status Updates

This script uses asyncio to efficiently gather Jira issue data and GitHub PR data
for the weekly status update workflow. It fetches data in parallel with proper
rate limiting and outputs structured JSON files for LLM processing.

Environment Variables:
    JIRA_URL: Base URL for JIRA instance (default: https://redhat.atlassian.net)
    JIRA_API_TOKEN: Your Atlassian API token (required)
    JIRA_USERNAME: Your Atlassian account email (required)
    GITHUB_TOKEN: GitHub personal access token with repo scope (required)
    GITHUB_GRAPHQL_BATCH_SIZE: PRs per GraphQL request (default: 10)
    GITHUB_RETRY_ATTEMPTS: Attempts for transient GitHub errors (default: 3)
    GITHUB_RETRY_DELAY_SECONDS: Base delay between retries (default: 5)
    GITHUB_MAX_CONCURRENT_REQUESTS: Parallel GitHub requests (default: 5)

Usage:
    python3 gather_status_data.py --project OCPSTRAT --component "Control Plane"
    python3 gather_status_data.py --project OCPSTRAT --days 7 --verbose
    python3 gather_status_data.py --project OCPSTRAT --output-dir .work/weekly-status --debug

Output:
    Creates a directory with:
    - manifest.json: Processing config and issue list
    - issues/OCPSTRAT-1234.json: Per-issue data with descendants and PRs
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import subprocess
import sys
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, date, timezone
from pathlib import Path
from typing import Optional, List, Dict, Any, Set, Callable, AsyncIterator, Tuple
from urllib.parse import urlparse

from adf import adf_to_text as _adf_to_text


# Configure logging
logger = logging.getLogger(__name__)


def setup_logging(verbose: bool = False, debug: bool = False) -> None:
    """Configure logging with appropriate level and format."""
    if debug:
        level = logging.DEBUG
    elif verbose:
        level = logging.INFO
    else:
        level = logging.WARNING

    # Create formatter
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S"
    )

    # Configure handler for stderr
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    root_logger.addHandler(handler)

    # Reduce noise from aiohttp/urllib3
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)


# Try to import aiohttp, fall back to requests if not available
try:
    import aiohttp
    HAS_AIOHTTP = True
except ImportError:
    HAS_AIOHTTP = False
    logger.warning("aiohttp not available. Install with: pip install aiohttp")
    logger.warning("Falling back to synchronous requests (slower)")
    try:
        import requests
    except ImportError:
        logger.error("Either aiohttp or requests is required")
        sys.exit(1)


# =============================================================================
# Constants
# =============================================================================

# Jira rate limiting (conservative for Red Hat Jira)
JIRA_REQUEST_DELAY_SECONDS = 0.3  # 300ms between requests (increased from 200ms)
JIRA_MAX_CONCURRENT_REQUESTS = 2  # Max 2 parallel requests (reduced from 3)
JIRA_BATCH_SIZE = 40  # Max tickets per JQL query
JIRA_CHANGELOG_DELAY_SECONDS = 0.5  # Extra delay for changelog API (more rate-limited)
JIRA_PAGE_RETRY_ATTEMPTS = 3  # Attempts for a single paginated-list page
JIRA_PAGE_RETRY_DELAY_SECONDS = 5  # Base delay between page retries (scaled by attempt)
JIRA_LIST_RESTART_ATTEMPTS = 3  # Whole-list restarts when offsets shift mid-fetch

def _env_positive_int(name: str, default: int) -> int:
    """Read a positive-integer tuning override from the environment.

    Invalid or non-positive values fall back to the default with a
    warning, so a bad override cannot silently disable retries or
    concurrency.
    """
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value <= 0:
        print(
            f"Warning: ignoring invalid {name}={raw!r}; using {default}",
            file=sys.stderr,
        )
        return default
    return value


# GitHub rate limiting. Each knob can be overridden from the environment;
# callers such as Herald use that to tune a gather without editing this file.
GITHUB_MAX_CONCURRENT_REQUESTS = _env_positive_int("GITHUB_MAX_CONCURRENT_REQUESTS", 5)
GITHUB_GRAPHQL_BATCH_SIZE = _env_positive_int("GITHUB_GRAPHQL_BATCH_SIZE", 10)
GITHUB_RETRY_ATTEMPTS = _env_positive_int("GITHUB_RETRY_ATTEMPTS", 3)
GITHUB_RETRY_DELAY_SECONDS = _env_positive_int("GITHUB_RETRY_DELAY_SECONDS", 5)
GITHUB_ACTIVITY_PAGE_SIZE = 30  # Commits/reviews per GraphQL connection page
GITHUB_ACTIVITY_MAX_PAGES = 10  # Extra pages fetched per connection (bounded)


# =============================================================================
# Data Models
# =============================================================================

@dataclass
class DateRange:
    start: date
    end: date

    def contains(self, dt: datetime) -> bool:
        """Check if a datetime falls within this range (compared in UTC).

        Offset-bearing timestamps are converted to UTC first so window
        membership does not depend on each source's timezone; naive
        datetimes are treated as UTC (matching parse_iso_datetime).
        """
        if dt is None:
            return False
        if isinstance(dt, datetime) and dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        d = dt.date() if isinstance(dt, datetime) else dt
        return self.start <= d <= self.end

    def to_dict(self) -> Dict[str, str]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat()}


@dataclass
class GatherConfig:
    project: str
    jira_url: str
    jira_token: str
    jira_username: str
    github_token: str
    output_dir: Path
    date_range: DateRange
    component: Optional[str] = None
    label: Optional[str] = None
    status_summary_field: str = "customfield_10814"
    assignees: List[str] = field(default_factory=list)
    excluded_assignees: List[str] = field(default_factory=list)
    issue_keys: List[str] = field(default_factory=list)
    jql: Optional[str] = None


@dataclass
class PRRef:
    """Reference to a GitHub PR extracted from Jira."""
    owner: str
    repo: str
    number: int
    url: str
    found_in_issues: Set[str] = field(default_factory=set)

    @classmethod
    def from_url(cls, url: str) -> Optional["PRRef"]:
        """Parse a GitHub PR URL into a PRRef."""
        match = re.match(
            r"https?://github\.com/([^/]+)/([^/]+)/pull[s]?/(\d+)",
            url
        )
        if match:
            return cls(
                owner=match.group(1),
                repo=match.group(2),
                number=int(match.group(3)),
                url=url
            )
        return None

    @property
    def identity(self) -> Tuple[str, str, int]:
        """Canonical identity of the referenced PR."""
        return (self.owner, self.repo, self.number)


def _note_pr_ref(
    pr_refs_map: Dict[Tuple[str, str, int], PRRef],
    url: str,
    issue_key: str,
) -> Optional[bool]:
    """Record a PR URL against the issue it was found in.

    Refs are keyed by (owner, repo, number) so URL spelling variants
    of the same PR (http vs https, /pull vs /pulls) coalesce into one
    entry instead of emitting that PR's events twice per issue.
    Returns True when a new ref was created, False when the URL merged
    into an existing ref, and None when the URL is not a GitHub PR.
    """
    ref = PRRef.from_url(url)
    if not ref:
        return None
    created = ref.identity not in pr_refs_map
    if created:
        pr_refs_map[ref.identity] = ref
    pr_refs_map[ref.identity].found_in_issues.add(issue_key)
    return created


def parse_iso_datetime(date_str: Optional[str]) -> Optional[datetime]:
    """Parse an ISO-8601 timestamp, normalizing to UTC.

    Naive timestamps are assumed to be UTC; offset-bearing ones are
    converted. Returns None when the string is missing or unparseable.
    """
    if not date_str:
        return None
    try:
        parsed = datetime.fromisoformat(date_str.replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


# Sentinel that sorts unparseable/missing event timestamps last.
_EVENT_SORT_LAST = datetime.max.replace(tzinfo=timezone.utc)


def _normalize_timestamp(value: Optional[str]) -> Optional[str]:
    """Normalize a timestamp string to UTC ISO-8601 with a Z suffix.

    Returns the original value unchanged when it cannot be parsed, so
    malformed data stays visible to consumers instead of vanishing.
    """
    parsed = parse_iso_datetime(value)
    if parsed is None:
        return value
    return parsed.isoformat().replace("+00:00", "Z")


def _is_status_summary_item(item: Dict[str, Any]) -> bool:
    """Check whether a changelog item is a status summary field change."""
    field_name = (item.get("field") or "").lower()
    return "status" in field_name and "summary" in field_name


def _scan_last_status_summary_update(changelog: List[Dict[str, Any]]) -> Optional[str]:
    """Find the newest status-summary change in an oldest-first changelog."""
    for entry in reversed(changelog):
        if any(_is_status_summary_item(item) for item in entry.get("items", [])):
            return entry.get("created")
    return None


def _name_tokens(*values: Optional[str]) -> Set[str]:
    """Split identifiers into lowercase alphanumeric tokens."""
    tokens: Set[str] = set()
    for value in values:
        if value:
            tokens.update(t for t in re.split(r"[^a-z0-9]+", value.lower()) if t)
    return tokens


# GitHub App accounts carry this explicit marker, e.g.
# coderabbitai[bot] or 41898282+github-actions[bot]@users.noreply.github.com.
_BOT_MARKER_RE = re.compile(r"\[bot\]", re.IGNORECASE)

# Whole tokens that identify an automation *account* when they appear
# in a login or email (openshift-merge-bot, jenkins-ci, bot@redhat.com).
_BOT_IDENTITY_TOKENS = {"bot", "robot", "automation", "jenkins"}

# Display names that are automation identities in their entirety. A
# display name is a person's name, so a lone token must not classify it
# as automated: "Alice Jenkins" is a human, "Jenkins CI" is not.
_KNOWN_BOT_NAMES = {
    "automation for jira",
    "ci bot",
    "dependabot",
    "github",
    "github actions",
    "github-actions",
    "jenkins",
    "jenkins ci",
    "jenkins-ci",
    "jira automation",
    "k8s-ci-robot",
    "openshift ci robot",
    "openshift merge robot",
    "openshift-ci-robot",
    "openshift-merge-bot",
    "openshift-merge-robot",
}


def _normalized_name(value: Optional[str]) -> str:
    """Normalize a display name for exact automation-identity matching."""
    return " ".join((value or "").lower().split())


def _is_github_bot(
    login: Optional[str] = None,
    name: Optional[str] = None,
    email: Optional[str] = None,
) -> bool:
    """Heuristically detect GitHub bot identities.

    A login or email is an account identifier, so an explicit `[bot]`
    marker or a whole automation token (openshift-merge-bot,
    jenkins-ci, bot@...) there is conclusive; a `[bot]` marker in a
    display name is also explicit. Otherwise a display name is a
    person's name, so it only matches known automation identities;
    token-matching it would flag humans such as "Alice Jenkins".
    Substring matches (e.g. 'abotkin') never count. Personal privacy
    addresses (12345+alice@users.noreply.github.com) belong to human
    accounts and are not bot markers either.
    """
    if any(
        value and _BOT_MARKER_RE.search(value)
        for value in (login, name, email)
    ):
        return True
    if _name_tokens(login, email) & _BOT_IDENTITY_TOKENS:
        return True
    return _normalized_name(name) in _KNOWN_BOT_NAMES


# Jira-side automation identities: the product's own integrations
# (GitHub, Jira Automation) and CI hooks in addition to the generic
# bot markers.
_JIRA_BOT_TOKENS = _BOT_IDENTITY_TOKENS | {"jira", "github"}


def _is_jira_bot(
    name: Optional[str] = None, email: Optional[str] = None
) -> bool:
    """Heuristically detect automation-authored Jira comments.

    Like `_is_github_bot`, an email is an account identifier and may
    carry an explicit `[bot]` marker or an automation token (bot,
    robot, automation, jenkins, jira, github); a `[bot]` marker in the
    display name is explicit too. Otherwise a display name must be a
    known automation identity in full, so "Alice Jenkins" stays human.
    GitHub personal privacy addresses (alice@users.noreply.github.com)
    belong to human accounts and are exempt from the 'github' token.
    """
    if any(
        value and _BOT_MARKER_RE.search(value) for value in (name, email)
    ):
        return True
    if email and email.lower().endswith("@users.noreply.github.com"):
        # A personal GitHub privacy address: a human's account, not the
        # GitHub integration identity.
        email = None
    if _name_tokens(email) & _JIRA_BOT_TOKENS:
        return True
    return _normalized_name(name) in _KNOWN_BOT_NAMES


class _ListChangedDuringPagination(RuntimeError):
    """A paginated list shifted while it was being read.

    Jira offsets are positional, so an insertion or deletion mid-walk
    shifts every later offset. The accumulated pages are then a mixed
    snapshot that can contain a deleted entry and omit a surviving one;
    callers restart the whole walk from a fresh probe rather than
    presenting that as complete.
    """


# =============================================================================
# Jira Client
# =============================================================================

class JiraClient:
    """Async Jira REST API client with batch support and rate limiting."""

    # Fields to fetch for status analysis
    ISSUE_FIELDS = (
        "summary,status,assignee,description,comment,updated,created,"
        "issuetype,priority,labels,issuelinks"
    )

    def __init__(self, base_url: str, token: str, username: str = ""):
        if not username:
            raise ValueError(
                "JIRA_USERNAME (Atlassian account email) is required for Basic auth.\n"
                "Set JIRA_USERNAME environment variable."
            )
        parsed = urlparse(base_url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError(
                "JIRA_URL must be an https URL to avoid sending credentials in plaintext."
            )
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.username = username
        self.session: Optional[aiohttp.ClientSession] = None
        self.semaphore = asyncio.Semaphore(JIRA_MAX_CONCURRENT_REQUESTS)
        self.request_count = 0

    def _get_headers(self) -> Dict[str, str]:
        """Get authentication headers using Basic auth for Atlassian Cloud."""
        import base64
        credentials = base64.b64encode(f"{self.username}:{self.token}".encode()).decode()
        return {
            "Authorization": f"Basic {credentials}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    async def _fetch_json(
        self,
        url: str,
        method: str = "GET",
        json_body: Optional[Dict[str, Any]] = None,
        retry_count: int = 0,
    ) -> Optional[Dict[str, Any]]:
        """Fetch JSON with rate limiting and error handling.

        Args:
            url: The URL to fetch.
            method: HTTP method ("GET" or "POST").
            json_body: JSON body for POST requests.
            retry_count: Current retry attempt for rate-limit handling (max 5).
        """
        for attempt in range(retry_count, 6):
            async with self.semaphore:
                await asyncio.sleep(JIRA_REQUEST_DELAY_SECONDS)
                self.request_count += 1

                # Log the request at debug level
                logger.debug(f"Jira {method} request #{self.request_count}: {url[:100]}...")

                if HAS_AIOHTTP and self.session:
                    try:
                        if method == "POST":
                            req_ctx = self.session.post(url, headers=self._get_headers(), json=json_body)
                        else:
                            req_ctx = self.session.get(url, headers=self._get_headers())
                        async with req_ctx as resp:
                            if resp.status == 200:
                                logger.debug(f"Jira request #{self.request_count} succeeded")
                                return await resp.json()
                            elif resp.status == 401:
                                raise ValueError(
                                    "Jira authentication failed (401). "
                                    "Check JIRA_API_TOKEN and JIRA_USERNAME."
                                )
                            elif resp.status == 404:
                                logger.debug(f"Jira request #{self.request_count} returned 404")
                                return None
                            elif resp.status == 429:
                                if attempt >= 5:
                                    logger.error("Rate limited by Jira! Max retries (5) exceeded.")
                                    return None
                                logger.warning(f"Rate limited by Jira! Waiting 30 seconds... (retry {attempt + 1}/5)")
                                # Fall through to sleep outside semaphore
                            else:
                                text = await resp.text()
                                logger.warning(f"Jira API returned {resp.status}: {text[:200]}")
                                return None
                    except ValueError:
                        raise
                    except Exception as e:
                        logger.error(f"Error fetching {url}: {e}")
                        return None
                else:
                    # Synchronous fallback
                    try:
                        if method == "POST":
                            response = requests.post(url, headers=self._get_headers(), json=json_body, timeout=30)
                        else:
                            response = requests.get(url, headers=self._get_headers(), timeout=30)
                        if response.status_code == 200:
                            logger.debug(f"Jira request #{self.request_count} succeeded")
                            return response.json()
                        elif response.status_code == 401:
                            raise ValueError(
                                "Jira authentication failed (401). "
                                "Check JIRA_API_TOKEN and JIRA_USERNAME."
                            )
                        elif response.status_code == 429:
                            if attempt >= 5:
                                logger.error("Rate limited by Jira! Max retries (5) exceeded.")
                                return None
                            logger.warning(f"Rate limited by Jira! Waiting 30 seconds... (retry {attempt + 1}/5)")
                            # Fall through to sleep outside semaphore
                        else:
                            logger.warning(f"Jira API returned {response.status_code}")
                            return None
                    except ValueError:
                        raise
                    except Exception as e:
                        logger.error(f"Error fetching {url}: {e}")
                        return None

            # Sleep outside semaphore for rate-limit retries
            await asyncio.sleep(30)

        return None

    async def _fetch_json_with_retry(
        self, url: str, context: str
    ) -> Dict[str, Any]:
        """Fetch one page of a paginated list, retrying transient failures.

        A failed page mid-pagination would otherwise truncate the list
        while the gather still reports it as complete, silently
        dropping in-window data. `_fetch_json` already absorbs rate
        limits; this adds a bounded retry for other transient failures
        and fails loud when the page is genuinely unavailable, so an
        incomplete result can never pass as complete.
        """
        for attempt in range(1, JIRA_PAGE_RETRY_ATTEMPTS + 1):
            page = await self._fetch_json(url)
            if page is not None:
                return page
            if attempt < JIRA_PAGE_RETRY_ATTEMPTS:
                delay = JIRA_PAGE_RETRY_DELAY_SECONDS * attempt
                logger.warning(
                    f"{context}: page fetch failed "
                    f"(attempt {attempt}/{JIRA_PAGE_RETRY_ATTEMPTS}), "
                    f"retrying in {delay}s"
                )
                await asyncio.sleep(delay)
        raise RuntimeError(
            f"{context}: pagination failed at {url} after "
            f"{JIRA_PAGE_RETRY_ATTEMPTS} attempts; an incomplete list "
            f"would be reported as complete"
        )

    async def search_issues(
        self,
        jql: str,
        fields: str,
        expand: Optional[str] = None,
        max_results: int = 100,
    ) -> List[Dict[str, Any]]:
        """Search for issues using JQL via POST /rest/api/3/search/jql (cursor pagination)."""
        all_issues: List[Dict[str, Any]] = []
        next_page_token: Optional[str] = None
        remaining = max_results

        while True:
            page_size = min(remaining, 100)
            body: Dict[str, Any] = {
                "jql": jql,
                "maxResults": page_size,
                "fields": [f.strip() for f in fields.split(",")],
            }
            if expand:
                body["expand"] = [e.strip() for e in expand.split(",")]
            if next_page_token:
                body["nextPageToken"] = next_page_token

            url = f"{self.base_url}/rest/api/3/search/jql"
            result = await self._fetch_json(url, method="POST", json_body=body)
            if result is None:
                raise RuntimeError(
                    f"Jira search failed for JQL {jql!r} "
                    f"(collected {len(all_issues)} issues before failure)"
                )

            issues = result.get("issues", [])
            if not issues:
                break
            all_issues.extend(issues)
            remaining -= len(issues)

            next_page_token = result.get("nextPageToken")
            if not next_page_token or remaining <= 0:
                break

        return all_issues

    async def fetch_issues_batch(
        self,
        issue_keys: List[str],
        fields: str,
        expand: Optional[str] = None,
    ) -> Dict[str, Dict[str, Any]]:
        """Fetch multiple issues using batch JQL: key in (KEY1, KEY2, ...)"""
        if not issue_keys:
            logger.debug("No issue keys to fetch")
            return {}

        results = {}
        total_batches = (len(issue_keys) + JIRA_BATCH_SIZE - 1) // JIRA_BATCH_SIZE
        logger.info(f"Fetching {len(issue_keys)} issues in {total_batches} batch(es)")

        # Process in batches
        for i in range(0, len(issue_keys), JIRA_BATCH_SIZE):
            batch = issue_keys[i : i + JIRA_BATCH_SIZE]
            batch_num = i // JIRA_BATCH_SIZE + 1

            logger.info(f"  Batch {batch_num}/{total_batches}: {len(batch)} issues")
            logger.debug(f"  Batch keys: {batch[:5]}{'...' if len(batch) > 5 else ''}")

            # Build batch JQL
            keys_str = ",".join(batch)
            jql = f"key in ({keys_str})"

            issues = await self.search_issues(jql, fields, expand, max_results=len(batch) + 10)
            logger.debug(f"  Batch {batch_num} returned {len(issues)} issues")

            for issue in issues:
                results[issue["key"]] = issue

        logger.info(f"Fetched {len(results)} issues total")
        return results

    async def get_issue_comments(self, issue_key: str) -> List[Dict[str, Any]]:
        """Fetch every comment of an issue, oldest-first.

        The search endpoint embeds only the first page of comments
        (~20) in each issue; this pages through
        /rest/api/3/issue/{key}/comment until the list is complete.
        Page fetches use the same bounded-retry, fail-loud policy as
        changelog pagination: a truncated comment list must never pass
        as complete.

        Jira paginates by offset, so a comment added or deleted during
        the pass shifts every later offset; continuing would include a
        deleted comment and omit a surviving one. When a page reports a
        different `total`, discard the pass and restart from offset
        zero, bounded. A list that never stabilises raises instead of
        returning a mixed snapshot.
        """
        for attempt in range(1, JIRA_LIST_RESTART_ATTEMPTS + 1):
            comments: List[Dict[str, Any]] = []
            start_at = 0
            expected_total: Optional[int] = None
            while True:
                page = await self._fetch_json_with_retry(
                    f"{self.base_url}/rest/api/3/issue/{issue_key}/comment"
                    f"?startAt={start_at}&maxResults=100",
                    f"Comments for {issue_key}",
                )
                values = page.get("comments") or []
                total = page.get("total")
                if expected_total is None:
                    expected_total = total
                elif total is not None and total != expected_total:
                    logger.warning(
                        f"Comments for {issue_key} changed during "
                        f"pagination (total {expected_total} -> {total}), "
                        f"restarting from offset 0 "
                        f"(attempt {attempt}/{JIRA_LIST_RESTART_ATTEMPTS})"
                    )
                    break
                comments.extend(values)
                if (
                    page.get("isLast")
                    or not values
                    or (total is not None and len(comments) >= total)
                ):
                    return comments
                start_at += len(values)
        raise RuntimeError(
            f"Comments for {issue_key} kept changing during pagination "
            f"after {JIRA_LIST_RESTART_ATTEMPTS} attempts; an incomplete "
            f"list would be reported as complete"
        )

    async def get_issue_changelog(
        self,
        issue_key: str,
        max_results: int = 100,
        not_older_than: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Get changelog entries for an issue, oldest-first.

        Jira returns changelog oldest-first with at most 100 entries per
        page and no ordering control, so issues with more than one page of
        history would otherwise expose only their oldest entries. This
        fetches the first page for `total`, jumps to the newest page, and
        walks backward while pages may still overlap `not_older_than`
        (the boundary-crossing page is kept). Issues with a single page
        of history cost exactly one request.

        If the changelog shifts during the walk (an entry is added or
        removed, so a requested offset no longer holds what it did), the
        walk is restarted from a fresh probe, bounded; a changelog that
        never stabilises raises rather than passing a mixed snapshot as
        complete.
        """
        for attempt in range(1, JIRA_LIST_RESTART_ATTEMPTS + 1):
            try:
                pages = await self._fetch_changelog_pages(
                    issue_key, max_results, not_older_than
                )
            except _ListChangedDuringPagination as exc:
                logger.warning(
                    f"{exc}; restarting from a fresh probe "
                    f"(attempt {attempt}/{JIRA_LIST_RESTART_ATTEMPTS})"
                )
                continue
            # Pages arrive newest-first, each oldest-first internally;
            # reverse the page order to yield a globally oldest-first
            # changelog.
            return [entry for page in reversed(pages) for entry in page]
        raise RuntimeError(
            f"Changelog for {issue_key} kept changing during pagination "
            f"after {JIRA_LIST_RESTART_ATTEMPTS} attempts; an incomplete "
            f"changelog would be reported as complete"
        )

    async def _iter_changelog_pages(
        self,
        issue_key: str,
        max_results: int = 100,
        not_older_than: Optional[datetime] = None,
    ) -> AsyncIterator[List[Dict[str, Any]]]:
        """Yield changelog pages covering recent history, newest first.

        Pages are yielded newest-first; each page is oldest-first
        internally, as returned by Jira. Backward pagination stops once a
        page starts before `not_older_than` (when given) — earlier pages
        cannot hold newer entries because Jira sorts oldest-first.

        `_ListChangedDuringPagination` is raised when a response
        contradicts the `total`/offsets the walk was built on; the
        caller must not treat already-yielded pages as a complete
        changelog.
        """
        # Extra delay for changelog API which is more rate-limited
        await asyncio.sleep(JIRA_CHANGELOG_DELAY_SECONDS)
        base_url = f"{self.base_url}/rest/api/3/issue/{issue_key}/changelog"
        first = await self._fetch_json_with_retry(
            f"{base_url}?maxResults={max_results}&startAt=0",
            f"Changelog for {issue_key}",
        )
        if not first:
            return
        total = first.get("total") or 0
        # Jira caps the changelog page size (100) and reports the size it
        # actually served in `maxResults`. Size the single-page shortcut
        # and the backward offsets from that effective size: using a
        # larger requested size would return only the first capped page
        # and skip the entries between it and the tail.
        page_size = min(max_results, first.get("maxResults") or max_results)
        if first.get("isLast", True) or total <= page_size:
            yield first.get("values") or []
            return

        # Index of the oldest entry not yet fetched. Each backward request
        # is sized to the remaining span so pages never overlap (a fixed
        # page size would overlap whenever `total % page_size != 0`).
        remaining_start = total
        expect_last = True  # the tail-jump page should be the last page
        while remaining_start > 0:
            fetch_start = max(0, remaining_start - page_size)
            fetch_len = remaining_start - fetch_start
            page = await self._fetch_json_with_retry(
                f"{base_url}?maxResults={fetch_len}&startAt={fetch_start}",
                f"Changelog for {issue_key}",
            )
            values = page.get("values") or []
            restated_total = page.get("total")
            # A request with startAt < total never yields an empty page
            # unless the changelog shrank since `total` was read, which
            # shifts every offset already fetched.
            if not values:
                raise _ListChangedDuringPagination(
                    f"changelog for {issue_key} returned no entries at "
                    f"offset {fetch_start} (total is now {restated_total})"
                )
            if restated_total is not None and restated_total != total:
                if expect_last and restated_total > total:
                    # The changelog grew since `total` was read; re-jump
                    # to the new tail (`total` is restated in every
                    # response).
                    total = restated_total
                    remaining_start = total
                    continue
                # Entries were added or removed mid-walk; offsets that
                # have already been yielded are no longer trustworthy.
                raise _ListChangedDuringPagination(
                    f"changelog for {issue_key} changed during "
                    f"pagination (total {total} -> {restated_total})"
                )
            expect_last = False
            yield values
            remaining_start = fetch_start
            oldest = parse_iso_datetime(values[0].get("created"))
            if (
                not_older_than is not None
                and oldest is not None
                and oldest < not_older_than
            ):
                break

    async def _fetch_changelog_pages(
        self,
        issue_key: str,
        max_results: int = 100,
        not_older_than: Optional[datetime] = None,
    ) -> List[List[Dict[str, Any]]]:
        """Collect all changelog pages (see _iter_changelog_pages)."""
        return [
            page
            async for page in self._iter_changelog_pages(
                issue_key, max_results, not_older_than
            )
        ]

    async def find_last_change_matching(
        self,
        issue_key: str,
        item_match: Callable[[Dict[str, Any]], bool],
        max_results: int = 100,
    ) -> Optional[str]:
        """Find the newest changelog entry with an item matching `item_match`.

        Jira returns changelog oldest-first, so this jumps to the newest
        page and walks backward, stopping at the first match. Pages are
        consumed as they arrive, so a match on a recent page does not pay
        for the rest of the history. Returns the entry's `created`
        timestamp, or None if no entry matches. A changelog that shifts
        mid-walk is rescanned from the start, bounded.
        """
        for attempt in range(1, JIRA_LIST_RESTART_ATTEMPTS + 1):
            try:
                async for page in self._iter_changelog_pages(
                    issue_key, max_results, None
                ):
                    for entry in reversed(page):  # newest-first within the page
                        if any(
                            item_match(item)
                            for item in entry.get("items", [])
                        ):
                            return entry.get("created")
                return None
            except _ListChangedDuringPagination as exc:
                logger.warning(
                    f"{exc}; rescanning "
                    f"(attempt {attempt}/{JIRA_LIST_RESTART_ATTEMPTS})"
                )
        raise RuntimeError(
            f"Changelog for {issue_key} kept changing during pagination "
            f"after {JIRA_LIST_RESTART_ATTEMPTS} attempts"
        )

    async def fetch_changelogs_batch(
        self,
        issue_keys: List[str],
        not_older_than: Optional[datetime] = None,
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch changelogs for multiple issues, bounded by `not_older_than`."""
        if not issue_keys:
            logger.debug("No issue keys for changelog fetch")
            return {}

        results = {}
        total_batches = (len(issue_keys) + JIRA_BATCH_SIZE - 1) // JIRA_BATCH_SIZE
        logger.info(f"Fetching changelogs for {len(issue_keys)} issues in {total_batches} batch(es)")

        # Create tasks for all changelogs
        async def fetch_one(key: str):
            changelog = await self.get_issue_changelog(key, not_older_than=not_older_than)
            logger.debug(f"  Changelog for {key}: {len(changelog)} entries")
            return key, changelog

        # Process in batches to respect rate limits
        for i in range(0, len(issue_keys), JIRA_BATCH_SIZE):
            batch = issue_keys[i : i + JIRA_BATCH_SIZE]
            batch_num = i // JIRA_BATCH_SIZE + 1

            logger.info(f"  Changelog batch {batch_num}/{total_batches}: {len(batch)} issues")

            tasks = [fetch_one(key) for key in batch]
            batch_results = await asyncio.gather(*tasks, return_exceptions=True)

            success_count = 0
            for result in batch_results:
                if isinstance(result, tuple):
                    key, changelog = result
                    results[key] = changelog
                    success_count += 1
                elif isinstance(result, Exception):
                    logger.warning(f"  Changelog fetch failed: {result}")

            logger.debug(f"  Batch {batch_num} completed: {success_count}/{len(batch)} succeeded")

        logger.info(f"Fetched changelogs for {len(results)} issues")
        return results

    async def get_issue_remote_links(self, issue_key: str) -> List[Dict[str, Any]]:
        """Get remote links (external links like GitHub PRs) for an issue."""
        url = f"{self.base_url}/rest/api/3/issue/{issue_key}/remotelink"
        result = await self._fetch_json(url)
        return result if isinstance(result, list) else []

    async def fetch_remote_links_batch(
        self, issue_keys: List[str]
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch remote links for multiple issues (typically root issues only)."""
        if not issue_keys:
            logger.debug("No issue keys for remote links fetch")
            return {}

        results = {}
        logger.info(f"Fetching remote links for {len(issue_keys)} root issues")

        async def fetch_one(key: str):
            links = await self.get_issue_remote_links(key)
            if links:
                logger.debug(f"  Remote links for {key}: {len(links)} links")
            return key, links

        tasks = [fetch_one(key) for key in issue_keys]
        batch_results = await asyncio.gather(*tasks, return_exceptions=True)

        for result in batch_results:
            if isinstance(result, tuple):
                key, links = result
                results[key] = links
            elif isinstance(result, Exception):
                logger.warning(f"  Remote links fetch failed: {result}")

        links_found = sum(len(v) for v in results.values())
        logger.info(f"Fetched {links_found} remote links from {len(results)} issues")
        return results


# =============================================================================
# GitHub GraphQL Client
# =============================================================================

class GitHubClient:
    """Async GitHub GraphQL API client for fetching PR data."""

    GRAPHQL_URL = "https://api.github.com/graphql"

    def __init__(self, token: str):
        self.token = token
        self.session: Optional[aiohttp.ClientSession] = None
        self.semaphore = asyncio.Semaphore(GITHUB_MAX_CONCURRENT_REQUESTS)

    def _get_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }

    def _escape_graphql_string(self, s: str) -> str:
        """Escape a string for use in GraphQL query."""
        # Escape backslashes first, then quotes
        return s.replace("\\", "\\\\").replace('"', '\\"')

    def _build_pr_query(self, pr_refs: List[PRRef]) -> str:
        """Build a GraphQL query to fetch multiple PRs."""
        query_parts = []
        for i, ref in enumerate(pr_refs):
            owner = self._escape_graphql_string(ref.owner)
            repo = self._escape_graphql_string(ref.repo)
            query_parts.append(f"""
                pr{i}: repository(owner: "{owner}", name: "{repo}") {{
                    pullRequest(number: {ref.number}) {{
                        number
                        title
                        state
                        isDraft
                        url
                        createdAt
                        updatedAt
                        mergedAt
                        mergedBy {{ login ... on User {{ name }} }}
                        additions
                        deletions
                        changedFiles
                        reviewDecision
                        reviews(last: {GITHUB_ACTIVITY_PAGE_SIZE}) {{
                            pageInfo {{ hasPreviousPage startCursor }}
                            nodes {{
                                author {{ login ... on User {{ name }} }}
                                state
                                body
                                submittedAt
                            }}
                        }}
                        reviewThreads(last: 50) {{
                            nodes {{
                                isResolved
                                comments(first: 5) {{
                                    nodes {{
                                        author {{ login ... on User {{ name }} }}
                                        body
                                        createdAt
                                        path
                                        line
                                    }}
                                }}
                            }}
                        }}
                        commits(last: {GITHUB_ACTIVITY_PAGE_SIZE}) {{
                            pageInfo {{ hasPreviousPage startCursor }}
                            nodes {{
                                commit {{
                                    oid
                                    messageHeadline
                                    committedDate
                                    author {{ email name }}
                                }}
                            }}
                        }}
                        files(first: 50) {{
                            nodes {{
                                path
                                additions
                                deletions
                            }}
                        }}
                    }}
                }}
            """)

        return "query { " + " ".join(query_parts) + " }"

    async def _post_graphql(
        self, session, query: str, context: str = "GraphQL request"
    ) -> Optional[Dict[str, Any]]:
        """POST one GraphQL query with the batch path's retry policy.

        Transient errors (502/503/504, timeouts) are retried a bounded
        number of times; permanent failures give up and return None so
        callers can mark the affected data incomplete instead of
        reporting it as complete.
        """
        for attempt in range(1, GITHUB_RETRY_ATTEMPTS + 1):
            async with self.semaphore:
                try:
                    if HAS_AIOHTTP:
                        async with session.post(
                            self.GRAPHQL_URL,
                            headers=self._get_headers(),
                            json={"query": query},
                            timeout=aiohttp.ClientTimeout(total=60),
                        ) as resp:
                            if resp.status in (502, 503, 504):
                                error = f"GitHub API error {resp.status}"
                            elif resp.status != 200:
                                text = await resp.text()
                                logger.error(
                                    f"{context}: GitHub API error "
                                    f"{resp.status}: {text[:500]}"
                                )
                                return None
                            else:
                                return await resp.json()
                    else:
                        response = requests.post(
                            self.GRAPHQL_URL,
                            headers=self._get_headers(),
                            json={"query": query},
                            timeout=60,
                        )
                        if response.status_code in (502, 503, 504):
                            error = f"GitHub API error {response.status_code}"
                        elif response.status_code != 200:
                            logger.error(
                                f"{context}: GitHub API error "
                                f"{response.status_code}"
                            )
                            return None
                        else:
                            return response.json()
                except asyncio.TimeoutError:
                    error = "Request timeout"
                except Exception as e:
                    logger.error(f"{context}: {e}")
                    return None
            if attempt < GITHUB_RETRY_ATTEMPTS:
                delay = GITHUB_RETRY_DELAY_SECONDS * attempt
                logger.warning(
                    f"{context}: {error}, retrying in {delay}s "
                    f"(attempt {attempt}/{GITHUB_RETRY_ATTEMPTS})"
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    f"{context}: {error}, giving up after "
                    f"{GITHUB_RETRY_ATTEMPTS} attempts"
                )
        return None

    def _build_pr_activity_query(
        self, ref: PRRef, connection: str, cursor: str
    ) -> str:
        """Build a query for one older page of a PR's activity.

        The batch query asks for the newest page of `commits` and
        `reviews`; this walks backwards with `before` when that page
        does not reach the reporting window.
        """
        owner = self._escape_graphql_string(ref.owner)
        repo = self._escape_graphql_string(ref.repo)
        escaped_cursor = self._escape_graphql_string(cursor)
        if connection == "commits":
            selection = f"""
                commits(last: {GITHUB_ACTIVITY_PAGE_SIZE}, before: "{escaped_cursor}") {{
                    pageInfo {{ hasPreviousPage startCursor }}
                    nodes {{
                        commit {{
                            oid
                            messageHeadline
                            committedDate
                            author {{ email name }}
                        }}
                    }}
                }}"""
        else:
            selection = f"""
                reviews(last: {GITHUB_ACTIVITY_PAGE_SIZE}, before: "{escaped_cursor}") {{
                    pageInfo {{ hasPreviousPage startCursor }}
                    nodes {{
                        author {{ login ... on User {{ name }} }}
                        state
                        body
                        submittedAt
                    }}
                }}"""
        return f"""query {{
            repository(owner: "{owner}", name: "{repo}") {{
                pullRequest(number: {ref.number}) {{
                    {selection}
                }}
            }}
        }}"""

    def _oldest_activity_timestamp(
        self, connection: str, nodes: List[Dict[str, Any]]
    ) -> Optional[datetime]:
        """Timestamp of the oldest commit/review in `nodes`.

        Connections are ordered oldest-first internally (the batch
        query takes the `last` page), so the minimum is the point from
        which the next older page continues.
        """
        timestamps = []
        for node in nodes:
            if connection == "commits":
                value = (node.get("commit") or {}).get("committedDate")
            else:
                value = node.get("submittedAt")
            parsed = parse_iso_datetime(value)
            if parsed is not None:
                timestamps.append(parsed)
        return min(timestamps) if timestamps else None

    async def _extend_pr_activity(
        self,
        session,
        ref: PRRef,
        pr_data: Dict[str, Any],
        not_older_than: datetime,
    ) -> None:
        """Page a PR's commits and reviews back to the window start.

        The batch query carries the newest 30 records of each
        connection; a long-running PR can have older in-window records
        beyond that page, which the date filter cannot recover. Records
        the walk could not collect (bound reached or a request failed)
        are marked incomplete on the PR so the timeline is not reported
        as complete.
        """
        complete: Dict[str, bool] = {}
        for connection in ("commits", "reviews"):
            complete[connection] = await self._extend_pr_connection(
                session, ref, connection, pr_data, not_older_than
            )
        pr_data["activity_complete"] = complete

    async def _extend_pr_connection(
        self,
        session,
        ref: PRRef,
        connection: str,
        pr_data: Dict[str, Any],
        not_older_than: datetime,
    ) -> bool:
        """Fetch older pages of one connection until it covers the window.

        Returns True when the connection was walked past the window (or
        exhausted) and False when the bounded walk stopped first.
        """
        conn = pr_data.get(connection) or {}
        nodes = list(conn.get("nodes") or [])
        page_info = conn.get("pageInfo") or {}
        pages_fetched = 0
        while page_info.get("hasPreviousPage"):
            if pages_fetched >= GITHUB_ACTIVITY_MAX_PAGES:
                logger.warning(
                    f"{ref.url}: {connection} still had older pages after "
                    f"{GITHUB_ACTIVITY_MAX_PAGES} extra page(s); "
                    f"in-window activity may be missing"
                )
                return False
            oldest = self._oldest_activity_timestamp(connection, nodes)
            if oldest is not None and oldest < not_older_than:
                break
            cursor = page_info.get("startCursor")
            if not cursor:
                return False
            response = await self._post_graphql(
                session,
                self._build_pr_activity_query(ref, connection, cursor),
                context=f"{connection} for {ref.url}",
            )
            if response is None:
                logger.warning(
                    f"{ref.url}: failed to fetch older {connection}; "
                    f"in-window activity may be missing"
                )
                return False
            try:
                next_conn = (
                    response["data"]["repository"]["pullRequest"][connection]
                )
            except (KeyError, TypeError):
                logger.warning(
                    f"{ref.url}: unexpected GraphQL response for older "
                    f"{connection}; in-window activity may be missing"
                )
                return False
            older_nodes = next_conn.get("nodes") or []
            if not older_nodes:
                break
            nodes = list(older_nodes) + nodes
            page_info = next_conn.get("pageInfo") or {}
            pages_fetched += 1
        if conn:
            conn["nodes"] = nodes
            conn["pageInfo"] = page_info
            pr_data[connection] = conn
        else:
            pr_data[connection] = {"nodes": nodes, "pageInfo": page_info}
        return True

    async def get_prs_batch(
        self,
        session: aiohttp.ClientSession,
        pr_refs: List[PRRef],
        not_older_than: Optional[datetime] = None,
    ) -> Tuple[Dict[str, Dict[str, Any]], List[str]]:
        """Fetch multiple PRs using GraphQL batching with retry logic.

        Returns the PR data keyed by URL and the URLs of PRs whose batch
        could not be fetched at all, so callers can mark the affected
        issues incomplete instead of reporting them as complete.

        When `not_older_than` is given, page each PR's commits and
        reviews backwards until they cover the reporting window (see
        `_extend_pr_activity`).
        """
        if not pr_refs:
            logger.debug("No PR refs to fetch")
            return {}, []

        results = {}
        missing_urls: List[str] = []
        total_batches = (len(pr_refs) + GITHUB_GRAPHQL_BATCH_SIZE - 1) // GITHUB_GRAPHQL_BATCH_SIZE
        logger.info(f"Fetching {len(pr_refs)} PRs in {total_batches} GraphQL batch(es)")

        # Process in batches
        for batch_start in range(0, len(pr_refs), GITHUB_GRAPHQL_BATCH_SIZE):
            batch = pr_refs[batch_start : batch_start + GITHUB_GRAPHQL_BATCH_SIZE]
            batch_num = batch_start // GITHUB_GRAPHQL_BATCH_SIZE + 1

            logger.info(f"  GitHub batch {batch_num}/{total_batches}: {len(batch)} PRs")
            logger.debug(f"  PR URLs: {[r.url for r in batch[:3]]}{'...' if len(batch) > 3 else ''}")

            query = self._build_pr_query(batch)
            logger.debug(f"  GraphQL query length: {len(query)} chars")

            # Retry logic lives in _post_graphql.
            data = await self._post_graphql(
                session, query, context=f"PR batch {batch_num}"
            )

            # _post_graphql returns None when it gives up (e.g. repeated
            # 502s) so the affected PRs are reported as missing rather
            # than crashing the whole run.
            if not isinstance(data, dict):
                logger.warning(
                    f"  PR batch {batch_num}: no usable GraphQL response; "
                    f"skipping {len(batch)} PRs"
                )
                missing_urls.extend(ref.url for ref in batch)
                continue

            if "errors" in data:
                logger.warning(f"GraphQL errors: {data['errors'][:2]}")

            if "data" not in data:
                logger.warning("No 'data' in GraphQL response")
                continue

            batch_success = 0
            for i, ref in enumerate(batch):
                key = f"pr{i}"
                if key in data["data"] and data["data"][key]:
                    pr_data = data["data"][key].get("pullRequest")
                    if pr_data:
                        results[ref.url] = pr_data
                        batch_success += 1
                        logger.debug(f"    PR #{ref.number}: {pr_data.get('state')} - {pr_data.get('title', '')[:50]}")
                    else:
                        logger.debug(f"    PR #{ref.number}: not found (possibly deleted)")
                else:
                    logger.debug(f"    PR #{ref.number}: repo not found or no access")

            logger.debug(f"  Batch {batch_num} completed: {batch_success}/{len(batch)} PRs fetched")

            if not_older_than is not None:
                for ref in batch:
                    pr_data = results.get(ref.url)
                    if pr_data:
                        await self._extend_pr_activity(
                            session, ref, pr_data, not_older_than
                        )


        if missing_urls:
            logger.warning(
                f"Fetched {len(results)} PRs total; "
                f"{len(missing_urls)} could not be fetched"
            )
        else:
            logger.info(f"Fetched {len(results)} PRs total")
        return results, missing_urls


# =============================================================================
# Data Gatherer
# =============================================================================

class StatusDataGatherer:
    """Orchestrates data gathering from Jira and GitHub."""

    # GitHub PR URL pattern
    PR_PATTERN = re.compile(r"https?://github\.com/[^/]+/[^/]+/pull[s]?/\d+")

    def __init__(self, config: GatherConfig):
        self.config = config
        self.jira = JiraClient(config.jira_url, config.jira_token, config.jira_username)
        self.github = GitHubClient(config.github_token)

    def _build_root_jql(self) -> str:
        """Build JQL to find root issues.

        Explicit issue keys win, then a caller-supplied --jql (used verbatim,
        replacing every built-in filter), then the assembled default query.
        """
        if self.config.issue_keys:
            key_list = ", ".join(self.config.issue_keys)
            return f"key IN ({key_list}) ORDER BY rank ASC"

        if self.config.jql:
            return self.config.jql

        parts = [
            f'project = "{self.config.project}"',
            "status != Closed",
            'status != "Release Pending"',
        ]

        if self.config.component:
            parts.append(f'component = "{self.config.component}"')

        if self.config.label:
            parts.append(f'labels = "{self.config.label}"')

        if self.config.assignees:
            assignee_list = ", ".join(f'"{a}"' for a in self.config.assignees)
            parts.append(f"assignee IN ({assignee_list})")

        if self.config.excluded_assignees:
            excluded_list = ", ".join(f'"{a}"' for a in self.config.excluded_assignees)
            parts.append(f"assignee NOT IN ({excluded_list})")

        return " AND ".join(parts) + " ORDER BY rank ASC"

    def _extract_pr_urls(self, text) -> Set[str]:
        """Extract GitHub PR URLs from text or ADF content."""
        if not text:
            return set()
        if isinstance(text, dict):
            text = _adf_to_text(text)
        return set(self.PR_PATTERN.findall(text))

    async def _expand_truncated_comments(self, root_issues: List[Dict]) -> None:
        """Replace capped embedded comment arrays with the full lists.

        Jira's search endpoint embeds only the first page of comments
        (~20) per issue. In-window comments past that cap would
        silently produce no jira_comment events (and escape PR-URL
        extraction), so when the embedded page reports a larger
        total, fetch the complete list from the comment endpoint.
        """
        for issue in root_issues:
            comment_field = (issue.get("fields") or {}).get("comment") or {}
            embedded = comment_field.get("comments") or []
            total = comment_field.get("total")
            if total is None or total <= len(embedded):
                continue
            issue_key = issue["key"]
            logger.debug(
                f"  {issue_key}: {len(embedded)}/{total} embedded comments, "
                f"fetching full list"
            )
            full = await self.jira.get_issue_comments(issue_key)
            if len(full) >= len(embedded):
                comment_field["comments"] = full

    def _parse_datetime(self, date_str: Optional[str]) -> Optional[datetime]:
        """Parse ISO datetime string, normalized to UTC."""
        return parse_iso_datetime(date_str)

    def _filter_changelog_to_range(
        self, changelog: List[Dict], date_range: DateRange
    ) -> List[Dict]:
        """Filter changelog entries to date range."""
        filtered = []
        for entry in changelog:
            created = self._parse_datetime(entry.get("created"))
            if created and date_range.contains(created):
                author = entry.get("author", {})
                filtered.append({
                    "date": entry.get("created"),
                    "author": author.get("emailAddress"),
                    "author_name": (
                        author.get("displayName") or author.get("emailAddress") or "Unknown"
                    ),
                    "items": [
                        {
                            "field": item.get("field"),
                            "from": item.get("fromString"),
                            "to": item.get("toString"),
                        }
                        for item in entry.get("items", [])
                    ],
                })
        return filtered

    def _filter_comments_to_range(
        self, comments: List[Dict], date_range: DateRange
    ) -> List[Dict]:
        """Filter comments to date range and mark bots."""
        filtered = []

        for comment in comments:
            created = self._parse_datetime(comment.get("created"))
            if not created or not date_range.contains(created):
                continue

            author = comment.get("author", {})
            # Token-based automation check: substring matching would
            # drop human commenters like "Mary Abbott" ('bot' in
            # 'abbott') — see _is_jira_bot.
            is_bot = _is_jira_bot(
                name=author.get("displayName"), email=author.get("emailAddress")
            )

            filtered.append({
                "author": author.get("emailAddress") or author.get("displayName", "Unknown"),
                "author_name": author.get("displayName", "Unknown"),
                "author_email": author.get("emailAddress"),
                "date": comment.get("created"),
                "body": _adf_to_text(comment.get("body", "")),
                "is_bot": is_bot,
            })

        return filtered

    def _filter_pr_to_range(
        self, pr_data: Dict[str, Any], date_range: DateRange
    ) -> Dict[str, Any]:
        """Filter PR data to date range and add activity summary."""
        # Filter reviews
        reviews_in_range = []
        for review in (pr_data.get("reviews", {}).get("nodes") or []):
            submitted = self._parse_datetime(review.get("submittedAt"))
            if submitted and date_range.contains(submitted):
                author_obj = review.get("author") or {}
                reviews_in_range.append({
                    "author": author_obj.get("login", "Unknown"),
                    "author_name": author_obj.get("name") or author_obj.get("login", "Unknown"),
                    "is_bot": _is_github_bot(
                        login=author_obj.get("login"), name=author_obj.get("name")
                    ),
                    "state": review.get("state"),
                    "body": (review.get("body") or "")[:500],
                    "submitted_at": review.get("submittedAt"),
                })

        # Filter commits
        commits_in_range = []
        for node in (pr_data.get("commits", {}).get("nodes") or []):
            commit = node.get("commit", {})
            committed = self._parse_datetime(commit.get("committedDate"))
            if committed and date_range.contains(committed):
                commit_author = commit.get("author") or {}
                commits_in_range.append({
                    "sha": (commit.get("oid") or "")[:7],
                    "message": commit.get("messageHeadline", ""),
                    "date": commit.get("committedDate"),
                    "author": commit_author.get("email", "Unknown"),
                    "author_name": commit_author.get("name") or commit_author.get("email", "Unknown"),
                    "is_bot": _is_github_bot(
                        name=commit_author.get("name"), email=commit_author.get("email")
                    ),
                })

        # Filter review comments
        review_comments_in_range = []
        for thread in (pr_data.get("reviewThreads", {}).get("nodes") or []):
            for comment in (thread.get("comments", {}).get("nodes") or []):
                created = self._parse_datetime(comment.get("createdAt"))
                if created and date_range.contains(created):
                    comment_author = comment.get("author") or {}
                    review_comments_in_range.append({
                        "author": comment_author.get("login", "Unknown"),
                        "author_name": comment_author.get("name") or comment_author.get("login", "Unknown"),
                        "path": comment.get("path"),
                        "line": comment.get("line"),
                        "body": (comment.get("body") or "")[:300],
                        "created_at": comment.get("createdAt"),
                    })

        # Files changed summary
        files = pr_data.get("files", {}).get("nodes") or []
        files_changed = {
            "total": pr_data.get("changedFiles", len(files)),
            "additions": pr_data.get("additions", 0),
            "deletions": pr_data.get("deletions", 0),
            "files": [
                {
                    "path": f.get("path", ""),
                    "additions": f.get("additions", 0),
                    "deletions": f.get("deletions", 0),
                }
                for f in files[:20]
            ],
        }

        merged_by = pr_data.get("mergedBy") or {}

        return {
            "url": pr_data.get("url"),
            "number": pr_data.get("number"),
            "title": pr_data.get("title"),
            "state": pr_data.get("state"),
            "is_draft": pr_data.get("isDraft", False),
            "review_decision": pr_data.get("reviewDecision"),
            "merged_by": merged_by.get("login"),
            "merged_by_name": merged_by.get("name") or merged_by.get("login", "Unknown"),
            "dates": {
                "created_at": pr_data.get("createdAt"),
                "updated_at": pr_data.get("updatedAt"),
                "merged_at": pr_data.get("mergedAt"),
            },
            "files_changed": files_changed,
            "reviews_in_range": reviews_in_range,
            "commits_in_range": commits_in_range,
            "review_comments_in_range": review_comments_in_range,
            # Per-connection flag: False when older pages could not be
            # walked back to the window start, so in-window activity may
            # be missing from the events timeline.
            "activity_complete": pr_data.get("activity_complete", {}),
            "activity_summary": {
                "commits_in_range": len(commits_in_range),
                "reviews_in_range": len(reviews_in_range),
                "review_comments_in_range": len(review_comments_in_range),
            },
        }

    def _build_events_in_range(
        self,
        changelog_in_range: List[Dict],
        comments_in_range: List[Dict],
        issue_prs: List[Dict],
        date_range: Optional[DateRange] = None,
    ) -> List[Dict]:
        """Assemble dated in-window events from Jira and GitHub sources.

        Each event carries its own `occurred_at` timestamp, normalized to
        UTC ISO-8601, so downstream consumers can treat it as evidence of
        when the activity happened; events are sorted chronologically.
        """
        events: List[Dict] = []

        for entry in changelog_in_range:
            # Comment additions get their own jira_comment events (with
            # full text and bot filtering), so drop them here; changelog
            # comment items would only duplicate those events.
            items = [
                item for item in entry.get("items", [])
                if (item.get("field") or "").lower() != "comment"
            ]
            # Only status changes are transitions. Changelog entries also
            # record link/label/rank/assignee churn, which is not
            # evidence of meaningful activity and would drown the
            # timeline (and inflate downstream significance checks).
            if not any((item.get("field") or "").lower() == "status" for item in items):
                continue
            events.append({
                "type": "jira_transition",
                "occurred_at": _normalize_timestamp(entry.get("date")),
                "author": entry.get("author_name") or entry.get("author") or "Unknown",
                "author_email": entry.get("author"),
                "changes": items,
            })

        for comment in comments_in_range:
            if comment.get("is_bot"):
                continue
            events.append({
                "type": "jira_comment",
                "occurred_at": _normalize_timestamp(comment.get("date")),
                "author": comment.get("author_name"),
                "author_email": comment.get("author_email"),
                "text": comment.get("body"),
            })

        for pr in issue_prs:
            owner = pr.get("owner")
            repo = pr.get("repo")
            number = pr.get("number")
            if not (owner and repo and number):
                continue
            pr_label = f"{owner}/{repo}#{number}"
            # A merge whose only in-window activity is the merge itself
            # must still count as activity; without this event such PRs
            # yield no events and the week is dropped entirely. Kept even
            # when a merge bot performed it — the merge is the evidence,
            # the actor is incidental.
            merged_at = (pr.get("dates") or {}).get("merged_at")
            if (
                merged_at
                and date_range is not None
                and date_range.contains(self._parse_datetime(merged_at))
            ):
                events.append({
                    "type": "github_merge",
                    "occurred_at": _normalize_timestamp(merged_at),
                    "author": pr.get("merged_by_name"),
                    "author_login": pr.get("merged_by"),
                    "pr": pr_label,
                    "pr_url": pr.get("url"),
                })
            for review in pr.get("reviews_in_range", []):
                if review.get("is_bot"):
                    continue
                events.append({
                    "type": "github_review",
                    "occurred_at": _normalize_timestamp(review.get("submitted_at")),
                    "author": review.get("author_name"),
                    "author_login": review.get("author"),
                    "pr": pr_label,
                    "pr_url": pr.get("url"),
                    "state": review.get("state"),
                    "body": review.get("body"),
                })
            for commit in pr.get("commits_in_range", []):
                if commit.get("is_bot"):
                    continue
                events.append({
                    "type": "github_commit",
                    "occurred_at": _normalize_timestamp(commit.get("date")),
                    "author": commit.get("author_name"),
                    "author_email": commit.get("author"),
                    "pr": pr_label,
                    "pr_url": pr.get("url"),
                    "sha": commit.get("sha"),
                    "message": commit.get("message"),
                })

        # Sort by parsed instants: raw strings from different sources mix
        # formats (fractional seconds, +0000 vs Z) that do not sort
        # lexicographically. Unparseable timestamps sort last.
        events.sort(
            key=lambda e: parse_iso_datetime(e.get("occurred_at")) or _EVENT_SORT_LAST
        )
        return events

    async def _fetch_changelogs_complete(
        self,
        issue_keys: List[str],
        not_older_than: Optional[datetime],
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Fetch changelogs, retrying keys the batch dropped on failure.

        `fetch_changelogs_batch` logs and omits an issue whose changelog
        keeps raising, which would silently drop that issue's transition
        history. Retry the missing issues individually; a persistent
        failure propagates instead of producing a report with missing
        events.
        """
        changelogs = await self.jira.fetch_changelogs_batch(
            issue_keys, not_older_than=not_older_than
        )
        missing = [key for key in issue_keys if key not in changelogs]
        if missing:
            logger.warning(
                f"Changelog fetch dropped {len(missing)} issue(s); "
                f"retrying individually: {', '.join(missing)}"
            )
            for key in missing:
                changelogs[key] = await self.jira.get_issue_changelog(
                    key, not_older_than=not_older_than
                )
        return changelogs

    async def gather(self) -> Dict[str, Any]:
        """Main gathering method."""
        start_time = datetime.now()
        logger.info(f"Starting data gather at {start_time.isoformat()}")
        logger.debug(f"Config: project={self.config.project}, component={self.config.component}")
        logger.debug(f"Date range: {self.config.date_range.start} to {self.config.date_range.end}")

        if HAS_AIOHTTP:
            logger.debug("Using aiohttp for async HTTP requests")
            async with aiohttp.ClientSession() as session:
                self.jira.session = session
                return await self._gather_internal(session)
        else:
            logger.debug("Using requests for sync HTTP requests")
            return await self._gather_internal(None)

    async def _gather_internal(self, session: Optional[aiohttp.ClientSession]) -> Dict[str, Any]:
        """Internal gathering logic."""
        start_time = datetime.now()

        # Step 1: Find root issues
        logger.info("Step 1/8: Fetching root issues")
        jql = self._build_root_jql()
        logger.debug(f"JQL query: {jql}")

        root_issues = await self.jira.search_issues(
            jql=jql,
            fields=f"{self.jira.ISSUE_FIELDS},{self.config.status_summary_field}",
            max_results=100,
        )
        logger.info(f"  Found {len(root_issues)} root issues")
        for issue in root_issues:
            logger.debug(f"    {issue['key']}: {issue.get('fields', {}).get('summary', '')[:60]}")

        if not root_issues:
            logger.warning("No root issues found. Check JQL query and permissions.")
            return self._build_manifest([], {}, {}, {}, start_time)

        # The search results embed only the first ~20 comments per issue;
        # expand truncated ones before anything reads them.
        await self._expand_truncated_comments(root_issues)

        # Step 2: Get descendants for all root issues (iterative BFS to handle multi-level hierarchy)
        logger.info("Step 2/8: Fetching descendants")
        all_descendant_keys: Dict[str, List[str]] = {}

        for issue in root_issues:
            issue_key = issue["key"]
            logger.debug(f"  Fetching descendants of {issue_key}")
            descendant_keys: List[str] = []
            queue = deque([issue_key])
            visited = {issue_key}
            while queue:
                current_key = queue.popleft()
                child_jql = f"parent = {current_key}"
                children = await self.jira.search_issues(
                    jql=child_jql,
                    fields="key",
                    max_results=1000,
                )
                for child in children:
                    child_key = child["key"]
                    if child_key not in visited:
                        visited.add(child_key)
                        descendant_keys.append(child_key)
                        queue.append(child_key)
            all_descendant_keys[issue_key] = descendant_keys
            logger.debug(f"    {issue_key} has {len(descendant_keys)} descendants")

        total_descendants = sum(len(v) for v in all_descendant_keys.values())
        logger.info(f"  Found {total_descendants} total descendants across {len(root_issues)} root issues")

        # Step 3: Batch fetch all descendant details
        logger.info("Step 3/8: Fetching descendant details")
        all_keys = []
        for keys in all_descendant_keys.values():
            all_keys.extend(keys)
        unique_keys = list(set(all_keys))
        logger.debug(f"  {len(unique_keys)} unique descendant keys to fetch")

        descendant_data = await self.jira.fetch_issues_batch(
            unique_keys,
            fields=self.jira.ISSUE_FIELDS,
        )

        # Step 4: Fetch changelogs for root Jira issues
        logger.info("Step 4/8: Fetching changelogs for root Jira issues")
        root_keys = [issue["key"] for issue in root_issues]
        # Bound changelog fetches to the window, padded by one day:
        # timestamps carry their own UTC offsets, so an entry dated within
        # the window locally can sit before UTC midnight of its start.
        window_start = datetime.combine(
            self.config.date_range.start - timedelta(days=1),
            datetime.min.time(),
            tzinfo=timezone.utc,
        )
        changelogs = await self._fetch_changelogs_complete(
            root_keys, not_older_than=window_start
        )
        # Last status-summary change per issue: scan the fetched history
        # first; only issues whose summary was last touched before it pay
        # for a targeted backward walk.
        last_status_updates: Dict[str, Optional[str]] = {}
        for key in root_keys:
            found = _scan_last_status_summary_update(changelogs.get(key, []))
            if found is None:
                found = await self.jira.find_last_change_matching(
                    key, _is_status_summary_item
                )
            last_status_updates[key] = found

        # Step 5: Fetch remote links for root Jira issues (PRs roll up to parent)
        logger.info("Step 5/8: Fetching remote links for root Jira issues")
        remote_links = await self.jira.fetch_remote_links_batch(root_keys)

        # Step 6: Extract PR URLs from all issues, comments, and remote links
        logger.info("Step 6/8: Extracting PR URLs from issues, comments, and remote links")
        # Keyed by PR identity, so URL spelling variants of the same PR
        # coalesce instead of duplicating its events per issue.
        pr_refs_map: Dict[Tuple[str, str, int], PRRef] = {}

        for issue in root_issues:
            issue_key = issue["key"]
            fields = issue.get("fields", {})

            # From description
            desc_urls = self._extract_pr_urls(fields.get("description", ""))
            for url in desc_urls:
                if _note_pr_ref(pr_refs_map, url, issue_key):
                    logger.debug(f"    Found PR in {issue_key} description: {url}")

            # From comments
            comments = fields.get("comment", {}).get("comments", [])
            for comment in comments:
                comment_urls = self._extract_pr_urls(comment.get("body", ""))
                for url in comment_urls:
                    if _note_pr_ref(pr_refs_map, url, issue_key):
                        logger.debug(f"    Found PR in {issue_key} comment: {url}")

        # From descendants
        desc_pr_count = 0
        for parent_key, child_keys in all_descendant_keys.items():
            for child_key in child_keys:
                if child_key not in descendant_data:
                    continue
                child = descendant_data[child_key]
                child_fields = child.get("fields", {})

                for url in self._extract_pr_urls(child_fields.get("description", "")):
                    if _note_pr_ref(pr_refs_map, url, parent_key):
                        desc_pr_count += 1

                for comment in child_fields.get("comment", {}).get("comments", []):
                    for url in self._extract_pr_urls(comment.get("body", "")):
                        if _note_pr_ref(pr_refs_map, url, parent_key):
                            desc_pr_count += 1

        # From remote links (only PRs that reference a descendant issue key)
        remote_link_pr_count = 0
        for issue_key, links in remote_links.items():
            # Get descendant keys for this root issue
            desc_keys = set(all_descendant_keys.get(issue_key, []))
            for link in links:
                obj = link.get("object", {})
                url = obj.get("url", "")
                title = obj.get("title", "")
                if url and self.PR_PATTERN.fullmatch(url):
                    # Check if the PR title references a descendant issue
                    references_descendant = any(desc_key in title for desc_key in desc_keys)
                    if references_descendant:
                        if _note_pr_ref(pr_refs_map, url, issue_key):
                            remote_link_pr_count += 1
                            logger.debug(f"    Found PR in {issue_key} remote link: {url}")

        logger.info(f"  Found {len(pr_refs_map)} unique PRs ({desc_pr_count} from descendants, {remote_link_pr_count} from remote links)")

        # Step 7: Fetch PR data from GitHub
        logger.info("Step 7/8: Fetching PR data from GitHub")
        if session and pr_refs_map:
            # The window's membership is date-based in UTC, so page PR
            # activity back to UTC midnight of the first day.
            window_start = datetime(
                self.config.date_range.start.year,
                self.config.date_range.start.month,
                self.config.date_range.start.day,
                tzinfo=timezone.utc,
            )
            pr_data_map, missing_pr_urls = await self.github.get_prs_batch(
                session,
                list(pr_refs_map.values()),
                not_older_than=window_start,
            )
        else:
            pr_data_map = {}
            missing_pr_urls = []
            if not session:
                logger.warning("  No aiohttp session - skipping GitHub PR fetch")
            elif not pr_refs_map:
                logger.debug("  No PR URLs found - nothing to fetch")
        logger.info(f"  Fetched data for {len(pr_data_map)} PRs")

        # Step 8: Build output
        logger.info("Step 8/8: Building output files")
        manifest = self._build_manifest(
            root_issues,
            all_descendant_keys,
            descendant_data,
            changelogs,
            start_time,
            pr_refs_map,
            pr_data_map,
            last_status_updates,
            missing_pr_urls=missing_pr_urls,
        )

        duration = (datetime.now() - start_time).total_seconds()
        logger.info(f"Data gathering complete in {duration:.1f}s")
        logger.info(f"Total Jira API requests: {self.jira.request_count}")

        return manifest

    def _build_manifest(
        self,
        root_issues: List[Dict],
        all_descendant_keys: Dict[str, List[str]],
        descendant_data: Dict[str, Dict],
        changelogs: Dict[str, List[Dict]],
        start_time: datetime,
        pr_refs_map: Optional[Dict[Tuple[str, str, int], PRRef]] = None,
        pr_data_map: Optional[Dict[str, Dict]] = None,
        last_status_updates: Optional[Dict[str, Optional[str]]] = None,
        missing_pr_urls: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Build manifest and per-issue files."""
        pr_refs_map = pr_refs_map or {}
        pr_data_map = pr_data_map or {}
        missing_pr_urls = set(missing_pr_urls or [])

        output_dir = self.config.output_dir
        issues_dir = output_dir / "issues"
        logger.debug(f"Creating output directory: {output_dir}")
        issues_dir.mkdir(parents=True, exist_ok=True)

        issue_entries = []
        total_prs = 0

        for issue in root_issues:
            issue_key = issue["key"]
            fields = issue.get("fields", {})

            # Get descendant keys for this issue
            desc_keys = all_descendant_keys.get(issue_key, [])

            # Process descendants
            descendants_data = {
                "total": len(desc_keys),
                "by_status": {},
                "updated_in_range": [],
            }

            for desc_key in desc_keys:
                if desc_key not in descendant_data:
                    continue
                desc = descendant_data[desc_key]
                desc_fields = desc.get("fields", {})
                status = desc_fields.get("status", {}).get("name", "Unknown")
                descendants_data["by_status"][status] = descendants_data["by_status"].get(status, 0) + 1

                # Check if updated in range
                updated = self._parse_datetime(desc_fields.get("updated"))
                if updated and self.config.date_range.contains(updated):
                    descendants_data["updated_in_range"].append({
                        "key": desc_key,
                        "summary": desc_fields.get("summary", ""),
                        "status": status,
                        "updated": desc_fields.get("updated"),
                    })

            # Calculate completion
            completed_statuses = {"Done", "Closed", "Resolved", "Release Pending", "Verified"}
            completed = sum(
                count for status, count in descendants_data["by_status"].items()
                if status in completed_statuses
            )
            if descendants_data["total"] > 0:
                descendants_data["completion_pct"] = round(
                    100 * completed / descendants_data["total"], 1
                )
            else:
                descendants_data["completion_pct"] = 0

            # Filter changelog to range
            issue_changelog = changelogs.get(issue_key, [])
            changelog_in_range = self._filter_changelog_to_range(
                issue_changelog, self.config.date_range
            )

            # Find last status summary update (precomputed in gather();
            # falls back to scanning the fetched changelog)
            if last_status_updates is not None:
                last_status_update = last_status_updates.get(issue_key)
            else:
                last_status_update = _scan_last_status_summary_update(issue_changelog)

            # Filter comments
            comments = fields.get("comment", {}).get("comments", [])
            comments_in_range = self._filter_comments_to_range(
                comments, self.config.date_range
            )

            # Get PRs for this issue
            issue_prs = []
            for ref in pr_refs_map.values():
                if issue_key in ref.found_in_issues:
                    if ref.url in pr_data_map:
                        filtered_pr = self._filter_pr_to_range(
                            pr_data_map[ref.url], self.config.date_range
                        )
                        # Carry the ref's identity (owner/repo/number) on
                        # the PR itself: the Jira-scraped URL that keys the
                        # maps can differ from GitHub's canonical
                        # pr_data["url"] (http vs https, /pulls/), so URL
                        # matching would silently drop the PR's events.
                        filtered_pr["owner"] = ref.owner
                        filtered_pr["repo"] = ref.repo
                        if not filtered_pr.get("number"):
                            filtered_pr["number"] = ref.number
                        filtered_pr["found_in_descendants"] = [
                            k for k in ref.found_in_issues if k != issue_key
                        ]
                        issue_prs.append(filtered_pr)
                        total_prs += 1

            # A linked PR whose batch never returned (exhausted retries)
            # is absent from pr_data_map entirely; record it so neither
            # this issue nor its timeline passes as complete.
            missing_for_issue = sorted(
                ref.url
                for ref in pr_refs_map.values()
                if issue_key in ref.found_in_issues
                and ref.url in missing_pr_urls
            )

            events_in_window = self._build_events_in_range(
                changelog_in_range, comments_in_range, issue_prs,
                self.config.date_range
            )
            # A PR whose older activity pages could not be collected makes
            # the issue's timeline potentially incomplete; say so rather
            # than presenting it as the full picture.
            activity_complete = all(
                all((pr.get("activity_complete") or {}).values())
                for pr in issue_prs
            )
            events_in_window_complete = activity_complete and not missing_for_issue
            if not activity_complete:
                logger.warning(
                    f"  {issue_key}: PR activity incomplete for one or "
                    f"more linked PRs; events_in_window may miss older "
                    f"in-window commits or reviews"
                )
            if missing_for_issue:
                logger.warning(
                    f"  {issue_key}: {len(missing_for_issue)} linked PR(s) "
                    f"could not be fetched; their activity is missing from "
                    f"events_in_window"
                )

            # Build issue data
            assignee = fields.get("assignee") or {}
            labels = [label for label in fields.get("labels", []) if isinstance(label, str)]
            issue_data = {
                "issue": {
                    "key": issue_key,
                    "summary": fields.get("summary", ""),
                    "status": fields.get("status", {}).get("name", "Unknown"),
                    "assignee": {
                        "email": assignee.get("emailAddress"),
                        "name": assignee.get("displayName"),
                    },
                    "labels": labels,
                    "current_status_summary": fields.get(self.config.status_summary_field),
                    "last_status_summary_update": last_status_update,
                },
                "descendants": descendants_data,
                "changelog_in_range": changelog_in_range,
                "comments_in_range": comments_in_range,
                "prs": issue_prs,
                "missing_prs": missing_for_issue,
                "events_in_window": events_in_window,
                "events_in_window_complete": events_in_window_complete,
            }

            # Write issue file
            issue_file = issues_dir / f"{issue_key}.json"
            with open(issue_file, "w") as f:
                json.dump(issue_data, f, indent=2)
            logger.debug(f"  Wrote {issue_file}")

            issue_entries.append({
                "key": issue_key,
                "summary": fields.get("summary", ""),
                "assignee": assignee.get("emailAddress"),
                "status": fields.get("status", {}).get("name", "Unknown"),
                "descendants_count": len(desc_keys),
                "prs_count": len(issue_prs),
                "missing_prs_count": len(missing_for_issue),
            })
            logger.debug(f"  {issue_key}: {len(desc_keys)} descendants, {len(issue_prs)} PRs, {len(changelog_in_range)} changelog entries, {len(comments_in_range)} comments")

        # Calculate duration
        duration = (datetime.now() - start_time).total_seconds()

        # Build manifest
        manifest = {
            "generated_at": datetime.now().isoformat(),
            "config": {
                "project": self.config.project,
                "component": self.config.component,
                "label": self.config.label,
                "jql": self.config.jql,
                "date_range": self.config.date_range.to_dict(),
                "status_summary_field": self.config.status_summary_field,
            },
            "issues": issue_entries,
            "stats": {
                "total_issues": len(root_issues),
                "total_descendants": sum(len(v) for v in all_descendant_keys.values()),
                "total_prs": total_prs,
                "total_missing_prs": len(missing_pr_urls),
                "jira_requests": self.jira.request_count,
                "fetch_duration_seconds": round(duration, 2),
            },
        }

        # Write manifest
        manifest_file = output_dir / "manifest.json"
        with open(manifest_file, "w") as f:
            json.dump(manifest, f, indent=2)
        logger.debug(f"Wrote manifest to {manifest_file}")
        logger.info(f"Output: {len(issue_entries)} issue files + manifest.json")

        return manifest


# =============================================================================
# CLI
# =============================================================================

def get_env_var(name: str, default: Optional[str] = None, required: bool = True, alternatives: Optional[List[str]] = None) -> Optional[str]:
    """Get environment variable, with optional alternative names."""
    value = os.environ.get(name, default)

    # Try alternatives if primary not found
    if not value and alternatives:
        for alt in alternatives:
            value = os.environ.get(alt)
            if value:
                logger.debug(f"Using {alt} instead of {name}")
                break

    if required and not value:
        alt_msg = f" (or {', '.join(alternatives)})" if alternatives else ""
        print(f"Error: Environment variable {name}{alt_msg} is not set", file=sys.stderr)
        sys.exit(1)
    return value


def get_github_token() -> str:
    """Get GitHub token from environment or gh CLI."""
    # Try environment first
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        logger.debug("Using GITHUB_TOKEN from environment")
        return token

    # Fall back to gh CLI
    try:
        result = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            check=True,
        )
        token = result.stdout.strip()
        if token:
            logger.debug("Using token from 'gh auth token'")
            return token
    except subprocess.CalledProcessError as e:
        logger.warning(f"Failed to get token from gh CLI: {e}")
    except FileNotFoundError:
        logger.warning("gh CLI not found")

    print("Error: GITHUB_TOKEN not set and 'gh auth token' failed", file=sys.stderr)
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="Gather Jira and GitHub data for weekly status updates",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --project OCPSTRAT
  %(prog)s --project OCPSTRAT --component "Control Plane" --verbose
  %(prog)s --project OCPSTRAT --days 14 --output-dir .work/status --debug

Environment Variables:
  JIRA_URL              Jira server URL (default: https://redhat.atlassian.net)
  JIRA_API_TOKEN        Atlassian API token (required)
  JIRA_USERNAME         Atlassian account email (required)
  GITHUB_TOKEN          GitHub personal access token (required)
        """,
    )

    parser.add_argument("--project", help="Jira project key (e.g., OCPSTRAT); required unless --jql or --issue is given")
    parser.add_argument("--component", help="Filter by component name")
    parser.add_argument("--label", help="Filter by label")
    parser.add_argument("--days", type=int, default=7, help="Number of days to look back (default: 7)")
    parser.add_argument("--start-date", help="Start date (YYYY-MM-DD), overrides --days")
    parser.add_argument("--end-date", help="End date (YYYY-MM-DD), defaults to today")
    parser.add_argument("--output-dir", default=".work/weekly-status", help="Output directory")
    parser.add_argument("--status-field", default="customfield_10814", help="Status Summary field ID")
    parser.add_argument("--assignee", action="append", dest="assignees", help="Filter by assignee")
    parser.add_argument("--exclude-assignee", action="append", dest="excluded_assignees", help="Exclude assignee")
    parser.add_argument("--jql",
                        help="Custom JQL selecting root issues; used verbatim and overrides "
                             "--project/--component/--label/--assignee/--exclude-assignee")
    parser.add_argument("--issue", action="append", dest="issue_keys",
                        help="Fetch specific issue keys only (bypasses project/component/label/jql filters)")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable verbose output (INFO level)")
    parser.add_argument("--debug", action="store_true", help="Enable debug output (DEBUG level)")

    args = parser.parse_args()

    if not (args.project or args.jql or args.issue_keys):
        parser.error("one of --project, --jql, or --issue is required")

    # Setup logging based on verbosity flags
    setup_logging(verbose=args.verbose, debug=args.debug)

    # Calculate date range
    if args.end_date:
        end_date = date.fromisoformat(args.end_date)
    else:
        end_date = date.today()

    if args.start_date:
        start_date = date.fromisoformat(args.start_date)
    else:
        start_date = end_date - timedelta(days=args.days)

    # Build output directory with date
    output_dir = Path(args.output_dir) / end_date.isoformat()

    # Get credentials
    jira_url = get_env_var("JIRA_URL", default="https://redhat.atlassian.net", required=False)
    jira_token = get_env_var("JIRA_API_TOKEN")
    jira_username = get_env_var("JIRA_USERNAME", required=True)
    github_token = get_github_token()

    config = GatherConfig(
        project=args.project,
        component=args.component,
        label=args.label,
        jira_url=jira_url,
        jira_token=jira_token,
        jira_username=jira_username,
        github_token=github_token,
        output_dir=output_dir,
        date_range=DateRange(start=start_date, end=end_date),
        status_summary_field=args.status_field,
        assignees=args.assignees or [],
        excluded_assignees=args.excluded_assignees or [],
        issue_keys=args.issue_keys or [],
        jql=args.jql,
    )

    # Always print header to stderr (regardless of log level)
    print("=" * 60, file=sys.stderr)
    print("Status Data Gatherer", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    print(f"Project: {config.project}", file=sys.stderr)
    print(f"Component: {config.component or 'All'}", file=sys.stderr)
    print(f"Date range: {start_date} to {end_date}", file=sys.stderr)
    print(f"Output: {output_dir}", file=sys.stderr)
    print(f"Mode: {'async (aiohttp)' if HAS_AIOHTTP else 'sync (requests)'}", file=sys.stderr)
    print(f"Log level: {'DEBUG' if args.debug else 'INFO' if args.verbose else 'WARNING'}", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    print("", file=sys.stderr)

    logger.debug(f"Full config: project={config.project}, component={config.component}, "
                 f"label={config.label}, jql={config.jql}, assignees={config.assignees}, "
                 f"excluded={config.excluded_assignees}")

    gatherer = StatusDataGatherer(config)
    manifest = asyncio.run(gatherer.gather())

    # Always print summary to stderr
    print("", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    print("Summary", file=sys.stderr)
    print("=" * 60, file=sys.stderr)
    print(f"Issues: {manifest['stats']['total_issues']}", file=sys.stderr)
    print(f"Descendants: {manifest['stats']['total_descendants']}", file=sys.stderr)
    print(f"PRs: {manifest['stats']['total_prs']}", file=sys.stderr)
    print(f"Jira requests: {manifest['stats']['jira_requests']}", file=sys.stderr)
    print(f"Duration: {manifest['stats']['fetch_duration_seconds']}s", file=sys.stderr)
    print(f"Output: {output_dir}", file=sys.stderr)
    print("=" * 60, file=sys.stderr)

    # Output manifest to stdout for piping
    print(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    main()

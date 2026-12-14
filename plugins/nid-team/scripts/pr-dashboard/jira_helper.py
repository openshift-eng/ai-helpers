#!/usr/bin/env python3
"""Headless Jira REST helper for NI&D PR dashboard sync.

Supports two environment-driven authentication modes so dashboard scripts can
run unattended in CI containers without the interactive `acli` CLI:

1. Service account (OAuth 2.0 client_credentials), selected whenever
   JIRA_CLIENT_ID or JIRA_CLIENT_SECRET is set. Uses JIRA_CLOUD_ID (defaults to
   Red Hat Jira Cloud ID) against https://api.atlassian.com/ex/jira/<cloud-id>.
   Short-lived access tokens are optionally cached in JIRA_TOKEN_CACHE_FILE
   (mode 0600) so a sync run exchanges credentials once instead of per issue.
2. API token (Basic auth), selected when JIRA_API_TOKEN is set along with
   JIRA_USERNAME, JIRA_USER, or JIRA_EMAIL against JIRA_URL / JIRA_BASE_URL
   (defaults to https://redhat.atlassian.net).

Credentials and bearer tokens are never echoed to stdout or stderr.
"""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

DEFAULT_CLOUD_ID = "2b9e35e3-6bd3-4cec-b838-f4249ee02432"
DEFAULT_SITE_URL = "https://redhat.atlassian.net"
DEFAULT_OAUTH_TOKEN_URL = "https://auth.atlassian.com/oauth/token"
DEFAULT_OAUTH_GATEWAY_URL = "https://api.atlassian.com/ex/jira"
PREFLIGHT_ISSUE_KEY = "OCPBUGS-86709"
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")
TIMEOUT = 30
EXPIRY_MARGIN = 60


class JiraHelperError(Exception):
    """Raised when Jira authentication or an API request fails."""


def is_enabled(env=None):
    """Return True when headless Jira environment variables are configured."""
    env = os.environ if env is None else env
    return bool(
        env.get("JIRA_CLIENT_ID", "").strip()
        or env.get("JIRA_CLIENT_SECRET", "").strip()
        or env.get("JIRA_API_TOKEN", "").strip()
    )


def _oauth_error_code(http_error):
    try:
        code = json.loads(http_error.read().decode("utf-8")).get("error")
    except (AttributeError, OSError, ValueError):
        return ""
    if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,40}", code):
        return f" ({code})"
    return ""


def _read_cached_token(cache_path):
    if not cache_path or not os.path.isfile(cache_path):
        return None
    try:
        with open(cache_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        token = data.get("access_token")
        expires_at = float(data.get("expires_at") or 0)
        if token and time.time() < expires_at - EXPIRY_MARGIN:
            return token
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_cached_token(cache_path, token, expires_at):
    if not cache_path:
        return
    try:
        fd = os.open(cache_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"access_token": token, "expires_at": expires_at}, f)
    except OSError:
        pass


def _fetch_oauth_token(client_id, client_secret, token_url, cache_path=None):
    cached = _read_cached_token(cache_path)
    if cached:
        return cached

    body = urllib.parse.urlencode({
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }).encode("utf-8")
    req = urllib.request.Request(token_url, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise JiraHelperError(
            f"Jira service-account token request failed: HTTP {e.code}{_oauth_error_code(e)}"
        ) from None
    except urllib.error.URLError as e:
        raise JiraHelperError(f"Jira service-account token request failed: {e.reason}") from None
    except ValueError:
        raise JiraHelperError("Jira service-account token response was not valid JSON") from None

    token = data.get("access_token") if isinstance(data, dict) else None
    if not token:
        raise JiraHelperError("Jira service-account token response had no access_token")
    try:
        expires_in = float(data.get("expires_in") or 3600)
    except (TypeError, ValueError):
        expires_in = 3600.0
    _write_cached_token(cache_path, token, time.time() + expires_in)
    return token


class JiraClient:
    """Minimal authenticated Jira Cloud REST v3 client."""

    def __init__(self, base_url, auth_header_fn):
        self.base_url = base_url.rstrip("/")
        self._auth_header_fn = auth_header_fn

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        client_id = env.get("JIRA_CLIENT_ID", "").strip()
        client_secret = env.get("JIRA_CLIENT_SECRET", "").strip()

        if client_id or client_secret:
            missing = [
                name for name, val in (
                    ("JIRA_CLIENT_ID", client_id),
                    ("JIRA_CLIENT_SECRET", client_secret),
                )
                if not val
            ]
            if missing:
                raise JiraHelperError(
                    "Jira service-account auth requires both JIRA_CLIENT_ID and "
                    f"JIRA_CLIENT_SECRET; missing: {', '.join(missing)}"
                )
            raw_cloud_id = env.get("JIRA_CLOUD_ID", "").strip() or DEFAULT_CLOUD_ID
            try:
                cloud_id = str(uuid.UUID(raw_cloud_id))
            except ValueError:
                raise JiraHelperError("JIRA_CLOUD_ID must be a valid UUID") from None
            gateway = env.get("NID_JIRA_OAUTH_GATEWAY_URL", DEFAULT_OAUTH_GATEWAY_URL).rstrip("/")
            token_url = env.get("NID_JIRA_OAUTH_TOKEN_URL", DEFAULT_OAUTH_TOKEN_URL)
            cache_path = env.get("JIRA_TOKEN_CACHE_FILE", "").strip() or None
            return cls(
                f"{gateway}/{cloud_id}",
                lambda: "Bearer " + _fetch_oauth_token(
                    client_id, client_secret, token_url, cache_path
                ),
            )

        token = env.get("JIRA_API_TOKEN", "").strip()
        username = (
            env.get("JIRA_USERNAME")
            or env.get("JIRA_USER")
            or env.get("JIRA_EMAIL")
            or ""
        ).strip()
        missing = [
            name for name, val in (
                ("JIRA_USERNAME (or JIRA_USER/JIRA_EMAIL)", username),
                ("JIRA_API_TOKEN", token),
            )
            if not val
        ]
        if missing:
            raise JiraHelperError(f"Jira API-token auth missing: {', '.join(missing)}")
        explicit_url = (env.get("JIRA_URL") or env.get("JIRA_BASE_URL") or "").strip()
        raw_cloud_id = env.get("JIRA_CLOUD_ID", "").strip()
        if explicit_url:
            site_url = explicit_url
        elif raw_cloud_id:
            # Scoped Atlassian API tokens authenticate with Basic auth against the
            # api.atlassian.com gateway rather than the tenant site URL.
            try:
                cloud_id = str(uuid.UUID(raw_cloud_id))
            except ValueError:
                raise JiraHelperError("JIRA_CLOUD_ID must be a valid UUID") from None
            gateway = env.get("NID_JIRA_OAUTH_GATEWAY_URL", DEFAULT_OAUTH_GATEWAY_URL).rstrip("/")
            site_url = f"{gateway}/{cloud_id}"
        else:
            site_url = DEFAULT_SITE_URL
        basic = base64.b64encode(f"{username}:{token}".encode("utf-8")).decode("ascii")
        return cls(site_url, lambda: f"Basic {basic}")

    def get_json(self, path):
        url = f"{self.base_url}/{path.lstrip('/')}"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", self._auth_header_fn())
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as e:
            raise JiraHelperError(f"Jira GET {path.split('?')[0]} failed: HTTP {e.code}") from None
        except urllib.error.URLError as e:
            raise JiraHelperError(f"Jira request failed: {e.reason}") from None
        except ValueError:
            raise JiraHelperError("Jira response was not valid JSON") from None

    def view_issue(self, key, fields=None):
        if not ISSUE_KEY_RE.match(key):
            raise JiraHelperError(f"Invalid Jira issue key: {key}")
        path = f"/rest/api/3/issue/{urllib.parse.quote(key)}"
        if fields:
            path += "?" + urllib.parse.urlencode({"fields": fields})
        return self.get_json(path)

    def search_keys(self, jql, limit=500):
        keys = []
        next_token = None
        seen_tokens = set()
        empty_pages = 0
        max_empty_pages = 20
        while len(keys) < limit:
            page_size = min(100, limit - len(keys))
            params = {
                "jql": jql,
                "maxResults": str(page_size),
                "fields": "key",
            }
            if next_token:
                params["nextPageToken"] = next_token
            data = self.get_json("/rest/api/3/search/jql?" + urllib.parse.urlencode(params))
            issues = data.get("issues") or []
            if issues:
                empty_pages = 0
                for issue in issues:
                    key = issue.get("key")
                    if key:
                        keys.append(key)
            else:
                empty_pages += 1
            next_token = data.get("nextPageToken")
            if not next_token or data.get("isLast", False):
                break
            if next_token in seen_tokens or empty_pages >= max_empty_pages:
                raise JiraHelperError("Jira search pagination stalled without reaching last page")
            seen_tokens.add(next_token)
        return keys[:limit]


def main(argv=None):
    parser = argparse.ArgumentParser(description="Headless Jira helper for NI&D PR dashboard")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("enabled", help="Exit 0 when headless Jira env vars are set")
    sub.add_parser("preflight", help="Verify Jira credentials and OCPBUGS read access")

    view_p = sub.add_parser("view", help="Fetch an issue as JSON")
    view_p.add_argument("key", help="Issue key (e.g. OCPBUGS-12345)")
    view_p.add_argument("--fields", default="", help="Comma-separated field list")

    search_p = sub.add_parser("search-keys", help="Run JQL search and print issue keys")
    search_p.add_argument("--jql", required=True, help="JQL query string")
    search_p.add_argument("--limit", type=int, default=500, help="Maximum keys to return")

    args = parser.parse_args(argv)
    if args.cmd == "enabled":
        return 0 if is_enabled() else 1

    try:
        client = JiraClient.from_env()
        if args.cmd == "preflight":
            issue = client.view_issue(PREFLIGHT_ISSUE_KEY, fields="labels")
            if not issue.get("key"):
                raise JiraHelperError(f"Unexpected response for {PREFLIGHT_ISSUE_KEY}")
            return 0
        if args.cmd == "view":
            print(json.dumps(client.view_issue(args.key, fields=args.fields or None)))
            return 0
        if args.cmd == "search-keys":
            for key in client.search_keys(args.jql, limit=max(1, args.limit)):
                print(key)
            return 0
    except JiraHelperError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

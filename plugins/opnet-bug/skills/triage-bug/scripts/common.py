"""Shared helpers for the opnet-bug triage scripts: team config, Jira access, bot marker."""

import hashlib
import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(SCRIPTS_DIR, "..", "team.json")
sys.path.insert(0, os.path.join(SCRIPTS_DIR, "..", "..", "..", "..", "ci", "scripts"))

TIMEOUT = 60
ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9]+-[0-9]+$")
STATES = ("complete", "waiting")
MARKER_RE = re.compile(r"opnet-ai-triage/v1 state=(complete|waiting) fingerprint=([0-9a-f]{16})")


class TriageError(Exception):
    """A triage step cannot continue."""


def marker(state, fingerprint):
    return "opnet-ai-triage/v1 state=%s fingerprint=%s" % (state, fingerprint)


def load_config(path=None):
    with open(path or DEFAULT_CONFIG, encoding="utf-8") as f:
        config = json.load(f)
    for key in ("base_jql", "done_label", "components"):
        if not config.get(key):
            raise TriageError("team config is missing '%s'" % key)
    if config.setdefault("comment_visibility", "restricted") not in ("public", "restricted"):
        raise TriageError("team config 'comment_visibility' must be 'public' or 'restricted'")
    if is_restricted(config) and not config.get("visibility_group"):
        raise TriageError("team config is missing 'visibility_group'")
    return config


def is_restricted(config):
    """Whether triage comments are restricted to visibility_group (the default) or public."""
    return config.get("comment_visibility", "restricted") == "restricted"


def _quote(value):
    return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"')


def build_jql(config, issue_key=None):
    """The team's filter, narrowed to its components and to bugs the bot has not finished."""
    components = ", ".join(_quote(c["name"]) for c in config["components"])
    types = ", ".join(_quote(t) for t in config.get("issue_types") or ["Bug"])
    label = _quote(config["done_label"])
    jql = "(%s) AND issuetype in (%s) AND component in (%s) AND (labels is EMPTY OR labels != %s)" % (
        config["base_jql"], types, components, label)
    if issue_key:
        jql = "key = %s AND %s" % (issue_key, jql)
    return jql


def _write_error_detail(http_error):
    try:
        body = json.loads(http_error.read().decode("utf-8"))
    except (ValueError, OSError):
        return ""
    messages = list(body.get("errorMessages") or [])
    messages += ["%s: %s" % kv for kv in sorted((body.get("errors") or {}).items())]
    return (" (%s)" % "; ".join(messages)[:500]) if messages else ""


class Jira:
    """Minimal Jira REST client on top of the ci plugin's jira_auth credentials."""

    def __init__(self, auth=None):
        if auth is None:
            import jira_auth
            try:
                auth = jira_auth.resolve()
            except jira_auth.JiraAuthError as e:
                raise TriageError(str(e))
        self.auth = auth
        self._account_id = None

    def request(self, method, path, body=None, raw=False):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.auth.url(path), data=data, method=method)
        req.add_header("Authorization", self.auth.authorization())
        req.add_header("Accept", "*/*" if raw else "application/json")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as e:
            # Response bodies of reads can quote issue content; report the status only. A rejected
            # write is explained by Jira's validation messages, which describe our own request.
            detail = _write_error_detail(e) if method in ("POST", "PUT") and e.code in (400, 403) else ""
            raise TriageError("Jira %s %s failed: HTTP %d%s" % (method, path.split("?")[0], e.code, detail))
        except urllib.error.URLError as e:
            raise TriageError("Jira %s %s failed: %s" % (method, path.split("?")[0], e.reason))
        except (OSError, http.client.HTTPException) as e:
            # Timeouts and truncated bodies while reading the response.
            raise TriageError("Jira %s %s failed: %s" % (method, path.split("?")[0], type(e).__name__))
        if raw:
            return payload
        try:
            return json.loads(payload.decode("utf-8")) if payload else None
        except ValueError:
            raise TriageError("Jira %s %s returned a response that is not JSON" % (method, path.split("?")[0]))

    def account_id(self):
        if self._account_id is None:
            self._account_id = self.request("GET", "/rest/api/3/myself")["accountId"]
        return self._account_id

    def search(self, jql, fields, limit=None):
        issues, token = [], None
        while True:
            body = {"jql": jql, "fields": fields, "maxResults": 100}
            if token:
                body["nextPageToken"] = token
            page = self.request("POST", "/rest/api/3/search/jql", body)
            issues.extend(page.get("issues", []))
            token = page.get("nextPageToken")
            if not token or (limit and len(issues) >= limit):
                return issues[:limit] if limit else issues

    def comments(self, key):
        comments, start = [], 0
        while True:
            page = self.request(
                "GET", "/rest/api/3/issue/%s/comment?startAt=%d&maxResults=100" % (key, start))
            comments.extend(page.get("comments", []))
            start += len(page.get("comments", []))
            if not page.get("comments") or start >= page.get("total", 0):
                return comments


def adf_text(node):
    """Plain text of an ADF node, enough for reading and for finding the bot marker."""
    if isinstance(node, list):
        return "".join(adf_text(n) for n in node)
    if not isinstance(node, dict):
        return ""
    kind = node.get("type")
    if kind == "text":
        return node.get("text", "")
    if kind == "mention":
        return node.get("attrs", {}).get("text", "@user")
    if kind == "hardBreak":
        return "\n"
    if kind in ("inlineCard", "blockCard"):
        return node.get("attrs", {}).get("url", "")
    text = adf_text(node.get("content", []))
    if kind in ("paragraph", "heading", "codeBlock", "listItem", "tableRow", "rule"):
        text += "\n"
    return text


def bot_marker(comments, bot_account_id):
    """(state, fingerprint, comment_id) of the bot's latest triage comment, or None."""
    for comment in reversed(comments):
        if comment.get("author", {}).get("accountId") != bot_account_id:
            continue
        # The footer is the last node, so its marker is the last match; analysis text cannot override it.
        matches = MARKER_RE.findall(adf_text(comment.get("body")))
        if matches:
            return matches[-1][0], matches[-1][1], comment["id"]
    return None


FINGERPRINT_FIELDS = ["description", "environment", "versions", "attachment"]


def fingerprint(fields, comments, bot_account_id):
    """Hash of the human-provided material: description, environment, versions, attachments, non-bot comments."""
    material = {
        "description": fields.get("description"),
        "environment": fields.get("environment"),
        "versions": sorted(v.get("name", "") for v in fields.get("versions") or []),
        "attachments": sorted(a["id"] for a in fields.get("attachment") or []),
        "comments": [[c["id"], c.get("updated")] for c in comments
                     if c.get("author", {}).get("accountId") != bot_account_id],
    }
    return hashlib.sha256(json.dumps(material, sort_keys=True).encode("utf-8")).hexdigest()[:16]
